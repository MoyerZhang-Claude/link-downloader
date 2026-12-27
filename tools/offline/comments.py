"""评论抓取、回复和导出。"""
import base64
import contextlib
import csv
import errno
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock

from app import comments
from testkit import BRIDGE, PROGRAMS, needs, needs_program, unplugged
from . import _TMP
from .support import _Server, core_settings


def _reply(rpid, name='用户', text='评论', pinned=False):
    return {'rpid': rpid, 'mid': rpid * 10, 'member': {'uname': name}, 'content': {'message': text},
            'like': 1, 'ctime': 1700000000 + rpid}


def _fetcher(pages, opts=None, fail_on=None):
    """不联网的评论抓取器：pages 是每次请求主评论接口返回的 data；fail_on = 第几次请求抛限流"""
    o = opts or comments.Options(formats=('csv',), images=False, avatars=False, sub_mode='none')
    o.out_root = tempfile.mkdtemp(dir=_TMP)
    f = comments.Fetcher.__new__(comments.Fetcher)
    f.opts, f.progress, f.cancel, f.logged_in, f._mixin = o, (lambda d: None), threading.Event(), True, 'x'
    f._state = {}
    f._buvid = lambda: None
    f.resolve = lambda url: {'aid': 1, 'reply_total': 100, 'owner_mid': 0, 'title': '测试视频'}
    calls = [0]

    def get(path, params, sign=False):
        calls[0] += 1
        if fail_on and calls[0] == fail_on:
            raise comments.CommentError('B站限制了访问频率，请过一会儿再试')
        return pages[min(calls[0], len(pages)) - 1]
    f._get = get
    return f


def _page(replies, end=False, tops=()):
    return {'cursor': {'is_end': end, 'pagination_reply': {'next_offset': 'next'}, 'all_count': 100},
            'replies': replies, 'top_replies': list(tops)}


class CommentFetchTest(unittest.TestCase):
    def test_stop_between_pages_keeps_fetched(self):
        f = _fetcher([_page([_reply(1), _reply(2)])])

        def stop():                       # 翻页间点了「停止」
            f.cancel.set()
            raise comments.Canceled()
        f._pause = stop
        r = f.fetch('https://www.bilibili.com/video/BV1xx411c7mD')
        self.assertEqual(r.n_main, 2)
        self.assertEqual(r.stopped, '已停止')
        self.assertTrue(os.path.isfile(r.files['csv']))

    def test_rate_limited_on_later_page_keeps_fetched(self):
        f = _fetcher([_page([_reply(1), _reply(2)]), _page([_reply(3)])], fail_on=2)
        f._pause = lambda: None
        r = f.fetch('https://www.bilibili.com/video/BV1xx411c7mD')
        self.assertEqual(r.n_main, 2)
        self.assertIn('限制', r.stopped)

    def test_stop_before_any_comment_says_stopped(self):
        f = _fetcher([_page([])])

        def get(*a, **k):
            f.cancel.set()
            raise comments.Canceled()
        f._get = get
        with self.assertRaises(comments.CommentError) as cm:
            f.fetch('https://www.bilibili.com/video/BV1xx411c7mD')
        self.assertIn('已停止', str(cm.exception))

    def test_pinned_counts_toward_limit(self):
        o = comments.Options(formats=('csv',), images=False, avatars=False, sub_mode='none', max_main=1)
        f = _fetcher([_page([_reply(2)], tops=[_reply(1)])], opts=o)
        f._pause = lambda: None
        r = f.fetch('https://www.bilibili.com/video/BV1xx411c7mD')
        self.assertEqual(r.n_main, 1)
        self.assertTrue(r.comments[0]['pinned'])


class CsvTest(unittest.TestCase):
    def test_formula_like_text_is_neutralized(self):
        names = ['-阿伟-', '=_=', '+1', '@某人', '普通用户']
        res = comments.Result(meta={'title': 't'}, comments=[], options=comments.Options())
        for i, n in enumerate(names, 1):
            c = comments.Fetcher._norm(_reply(i, name=n, text=n), 0)
            res.comments.append(c)
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'c.csv')
        comments.write_csv(res, path)
        with open(path, encoding='utf-8-sig', newline='') as f:
            rows = list(csv.reader(f))[1:]
        got = [r[2] for r in rows]
        self.assertEqual(got[:4], ['\t' + n for n in names[:4]])
        self.assertEqual(got[4], '普通用户')
        for r, n in zip(rows, names):
            self.assertEqual(r[10].lstrip('\t'), n)        # 内容列也处理了，去掉前缀后和原文一样


class BangumiCommentTest(unittest.TestCase):
    """番剧的某一集：B站这个接口的数据放在 result 里，不像别的放在 data 里。预告、花絮在 section 里"""
    SEASON = {'code': 0, 'message': 'success', 'result': {
        'episodes': [{'id': 101, 'aid': 11, 'share_copy': '《片名》第1话 开头 '}, {'id': 102, 'aid': 12}],
        'section': [{'title': '预告', 'episodes': [{'id': 201, 'aid': 21, 'share_copy': None}]}, {'title': '没有内容', 'episodes': None}]}}

    def resolve(self, url, key='aid'):
        def get(url, params=None, **_k):
            asked.append((url.rsplit('/', 1)[-1], params))
            if url.endswith('/season'):
                return SimpleNamespace(status_code=200, json=lambda: self.SEASON)
            if url.endswith('/view'):
                return SimpleNamespace(status_code=200, json=lambda: {'code': 0, 'data': {'aid': params['aid'], 'bvid': 'BV1xx411c7mD', 'title': '第 1 话'}})
            return SimpleNamespace(url='https://www.bilibili.com/' + url.rsplit('/', 1)[-1].replace('_', '/'))
        asked = []
        f = comments.Fetcher(comments.Options(), settings=core_settings())
        f.s = SimpleNamespace(get=get, cookies=[])
        try:
            return f.resolve(url)[key], asked
        except comments.CommentError as e:
            return str(e), asked

    def test_episode(self):
        for url, aid in (('https://www.bilibili.com/bangumi/play/ep101', 11), ('https://m.bilibili.com/bangumi/play/ep102?share=1', 12),
                         ('https://www.bilibili.com/bangumi/play/ep201', 21), ('https://b23.tv/bangumi_play_ep102', 12)):
            with self.subTest(url):
                got, asked = self.resolve(url)
                self.assertEqual((got, asked[-1]), (aid, ('view', {'aid': aid})))
        self.assertEqual(self.resolve('https://www.bilibili.com/bangumi/play/ep999')[0], '没找到这一集')

    def test_named_after_the_show(self):
        """文件名用番剧的名字加第几话：投稿自己的标题常常只有「第 1 话」。没有给的照旧"""
        for ep, title in ((101, '《片名》第1话 开头'), (102, '第 1 话'), (201, '第 1 话')):
            self.assertEqual(self.resolve(f'https://www.bilibili.com/bangumi/play/ep{ep}', 'title')[0], title)
        self.assertEqual(self.resolve('https://www.bilibili.com/video/av11', 'title')[0], '第 1 话')           # 普通视频

    def test_course_is_not_an_episode(self):
        """课程也写成 ep 加数字，编号是另一套。当成番剧去问，会抓到别的视频的评论"""
        url = 'https://www.bilibili.com/cheese/play/ep101'
        for u in (url, 'https://example.org/podcast/ep101-title', 'https://example.org/av11/'):         # 别的网站的网址里也会有这样的字
            self.assertFalse(comments.supported(u), u)
        for u in ('https://www.bilibili.com/s/video/av11', 'https://m.bilibili.com/zh-Hans/bangumi/play/ep101'):
            self.assertTrue(comments.supported(u), u)
        for u in (url, 'https://b23.tv/cheese_play_ep101', 'https://example.org/podcast/ep101-title'):
            got, asked = self.resolve(u)
            self.assertIn('抓不了评论', got)
            self.assertNotIn('season', [a for a, _ in asked])


class CommentRepliesTest(unittest.TestCase):
    def test_stop_inside_a_thread_keeps_its_replies(self):
        """楼中楼抓到一半停止：这一层已经抓到的回复也要保留（以前整层丢掉）"""
        o = comments.Options(formats=('csv',), images=False, avatars=False, sub_mode='all')
        main = dict(_reply(1), rcount=50)
        f = _fetcher([_page([main], end=True)], opts=o)
        main_get, calls = f._get, [0]

        def get(path, params, sign=False):
            if path != '/x/v2/reply/reply':
                return main_get(path, params, sign)
            calls[0] += 1
            if calls[0] == 2:                 # 第二页回复之前点了「停止」
                f.cancel.set()
                raise comments.Canceled()
            return {'replies': [dict(_reply(100 + i), root=1, parent=1) for i in range(20)]}
        f._get = get
        f._pause = lambda: None
        r = f.fetch('https://www.bilibili.com/video/BV1xx411c7mD')
        self.assertEqual((r.n_main, r.n_sub, r.stopped), (1, 20, '已停止'))


class CommentPlaceTest(unittest.TestCase):
    """抓完要存的时候，盘被拔了、满了：抓了半天的不能丢，文字先存到电脑上，说清楚存在哪"""
    def setUp(self):
        home = tempfile.mkdtemp(dir=_TMP)
        self.disk, self.spare = os.path.join(home, 'disk'), os.path.join(home, 'spare')
        os.mkdir(self.disk)
        self.o = comments.Options(formats=('csv', 'html'), images=True, avatars=False, out_root=os.path.join(self.disk, '评论'))
        rows = [comments.Fetcher._norm(_reply(i), 0) for i in range(3)]
        rows[0]['pics'] = [{'url': 'https://a/1.jpg', 'w': 1, 'h': 1, 'kb': 1}]
        self.result = comments.Result({'title': '标题', 'owner': '作者', 'url': 'https://a/'}, rows, self.o)

    def finish(self, media=None, **k):
        f = comments.Fetcher(self.o, settings=core_settings(), **k)
        f._media = media or (lambda *_a: None)
        return f._finish(self.result)

    def check(self, r):
        self.assertEqual(os.path.dirname(r.out_dir), self.spare)
        with open(r.files['csv'], encoding='utf-8-sig', newline='') as f:
            self.assertEqual(len(list(csv.reader(f))), 4)
        self.assertTrue(os.path.isfile(r.files['html']))
        self.assertIn(self.spare, ''.join(r.notes))
        self.assertEqual((r.n_pics, r.media), (0, {}))

    def test_unplugged_at_the_end(self):
        with unplugged(self.disk):
            self.check(self.finish(spare=self.spare))

    def test_full_while_saving_pictures(self):
        def media(result, _dir):
            result.comments[0]['pics'][0]['local'] = 'images/1.jpg'
            result.media['https://a/1.jpg'] = 'images/1.jpg'
            raise OSError(28, 'No space left on device')
        self.check(self.finish(media, spare=self.spare))

    def test_other_errors(self):
        """没有备用的地方（手机版）、不是存文件的事：照原样报"""
        import requests

        def media(*_a):
            raise requests.ConnectionError()
        with self.assertRaises(requests.ConnectionError):
            self.finish(media, spare=self.spare)
        with unplugged(self.disk), self.assertRaises(OSError):
            self.finish()
        self.assertFalse(os.path.exists(self.spare))


class ProxyTest(unittest.TestCase):
    def test_own_proxy_wins(self):
        """软件里填了代理：Windows 开着系统代理也走填的那个；没填的照旧跟着系统走"""
        from app import bili_lists, gdrive
        ours, system = 'http://127.0.0.1:9', 'http://127.0.0.1:8'
        o = comments.Options()
        with mock.patch('requests.sessions.get_environ_proxies', lambda *_a, **_k: {'http': system, 'https': system}):
            for proxy, want in ((ours, ours), (f' {ours} ', ours), ('', system), (None, system)):
                drive = gdrive.Drive.__new__(gdrive.Drive)
                drive.get_proxy = lambda proxy=proxy: proxy
                for name, s in (('评论', comments.Fetcher(o, proxy).s), ('收藏夹', bili_lists._session(proxy)), ('云盘', drive.session())):
                    with self.subTest(name, proxy=proxy):
                        self.assertEqual(s.merge_environment_settings('https://example.com/', {}, None, None, None)['proxies']['https'], want)


class CommentStuckTest(unittest.TestCase):
    """网络卡住、请求没有回音时点停止、退出软件：马上去存已经抓到的。请求自己超时要 10 到 20 秒，退出最多只等 8 秒"""
    BILI, SHORT, YT = 'https://www.bilibili.com/video/BV1xx411c7mD', 'https://b23.tv/abc1234', 'https://www.youtube.com/watch?v=aaaaaaaaaaa'
    NONE = 0, '已停止，还没抓到评论'

    def hang(self):
        """卡在这儿，等一下就点停止"""
        threading.Timer(0.3, self.cancel.set).start()
        self.gate.wait(8)

    def fetch(self, url, key='', max_main=0):
        """抓一遍，返回 (存下几条主评论, 软件怎么说)"""
        self.gate, self.cancel, start = threading.Event(), threading.Event(), time.monotonic()
        o = comments.Options(formats=('csv',), images=False, avatars=False, sub_mode='all', max_main=max_main, out_root=tempfile.mkdtemp(dir=_TMP))
        f = comments.Fetcher(o, cancel=self.cancel, settings=core_settings(), yt_key=key)
        f._pause = lambda: None
        try:
            r = f.fetch(url)
            with open(r.files['csv'], encoding='utf-8-sig', newline='') as file:
                got = len(list(csv.reader(file))) - 1, r.stopped
        except comments.CommentError as e:
            got = 0, str(e)
        finally:
            took = time.monotonic() - start
            self.gate.set()
        self.assertLess(took, 5)
        return got

    def test_every_request(self):
        import requests
        pic = 'https://i.example.invalid/{}.png'.format
        answers = {'/spi': {'data': {'b_3': 'x'}}, '/view': {'data': {'aid': 1, 'bvid': self.BILI[-12:], 'title': '标题'}},
                   '/nav': {'data': {'wbi_img': {'img_url': pic('a' * 32), 'sub_url': pic('b' * 32)}}},
                   '/main': {'data': _page([dict(_reply(1), rcount=50), _reply(2)])}, '/videos': {'items': [{'snippet': {'title': '标题'}}]},
                   '/commentThreads': {'items': [{'snippet': {'totalReplyCount': 50, 'topLevelComment': {'id': 'A', 'snippet': {'textOriginal': '好'}}}}],
                                       'nextPageToken': '2'}}

        class Session(requests.Session):
            def get(_me, url, **_k):
                path = url[url.rindex('/'):]
                asked.append(path)
                if path == stuck and asked.count(path) == nth:
                    self.hang()
                    raise requests.ReadTimeout()
                return SimpleNamespace(status_code=200, json=lambda: answers[path])
        for url, stuck, nth, kw, want in (
                (self.BILI, '/spi', 1, {}, self.NONE), (self.SHORT, '/abc1234', 1, {}, self.NONE), (self.BILI, '/view', 1, {}, self.NONE),
                (self.BILI, '/nav', 1, {}, self.NONE), (self.BILI, '/main', 1, {}, self.NONE), (self.BILI, '/main', 2, {}, (2, '已停止')),
                (self.BILI, '/reply', 1, {'max_main': 2}, (2, '已停止')), (self.YT, '/videos', 1, {'key': 'x'}, self.NONE),
                (self.YT, '/commentThreads', 1, {'key': 'x'}, self.NONE), (self.YT, '/commentThreads', 2, {'key': 'x'}, (1, '已停止')),
                (self.YT, '/comments', 1, {'key': 'x', 'max_main': 1}, (1, '已停止'))):
            with self.subTest(stuck=stuck, nth=nth), mock.patch.object(requests, 'Session', Session):
                asked = []
                self.assertEqual(self.fetch(url, **kw), want)
                self.assertEqual(asked[-1], stuck)

    def test_douyin_first_step(self):
        """抖音头一步（打开短链接、作品页）没有回音：一样马上停，说的是还没抓到，不说网络有问题"""
        from app import douyin_comments, webpage

        def work(_url, _st):
            self.hang()
            raise comments.CommentError('网络连接失败：请检查网络或代理设置')
        for url in ('https://www.douyin.com/video/812', 'https://v.douyin.com/abc1234/'):
            with self.subTest(url=url), mock.patch.object(douyin_comments, '_work', work), mock.patch.object(webpage, 'available', lambda: True):
                self.assertEqual(self.fetch(url), self.NONE)

    @needs('yt_dlp')
    def test_yt_dlp(self):
        """YouTube 不填密钥走 yt-dlp：没有回音、给了一半就不动，都一样。头一次用要先下载 Deno，那时候也能停"""
        from app import core
        core.yt()
        from yt_dlp.extractor.common import InfoExtractor

        def serve(h, _n):
            body = json.dumps([{'id': h.path[1:], 'parent': 'root', 'text': '好', 'author': '@a'}]).encode()
            if h.path == stuck and not half:
                self.hang()
            h.send_response(200)
            h.send_header('Content-Length', str(len(body)))
            h.end_headers()
            h.wfile.write(body[:9])
            if h.path == stuck and half:
                self.hang()
            h.wfile.write(body[9:])
        srv = _Server(serve)
        self.addCleanup(srv.close)

        class YoutubeIE(InfoExtractor):             # 占住 YouTube 的位置：网页、每页评论都问自己的服务器要
            _VALID_URL = r'https://www\.youtube\.com/watch\?v=(?P<id>.+)'

            def page(me, name):
                return me._download_json(f'http://127.0.0.1:{srv.port}/{name}', 'x')

            def _real_extract(me, _url):
                me.page('watch')
                return {'id': 'x', 'title': '标题', 'url': 'https://v.example.invalid/x.mp4', '__post_extractor': me.extract_comments()}

            def _get_comments(me):
                for n in range(1, 9):
                    yield from me.page(n)

        def new_ydl(opts, real=core.new_ydl):
            ydl = real(opts)
            ydl.add_info_extractor(YoutubeIE())
            return ydl
        for stuck, half, want in (('Deno', False, self.NONE), ('/watch', False, self.NONE), ('/1', False, self.NONE),
                                  ('/3', False, (2, '已停止')), ('/3', True, (2, '已停止'))):
            with self.subTest(stuck=stuck, half=half), \
                    mock.patch.multiple(core, new_ydl=new_ydl, ensure_js_runtime=lambda *_a: stuck == 'Deno' and self.hang()):
                self.assertEqual(self.fetch(self.YT), want)


class CommentPictureTest(unittest.TestCase):
    """评论里的图片存成什么样"""
    PNG, JPG, HEIC = b'\x89PNG\r\n\x1a\n' + b'0' * 99, b'\xff\xd8\xff\xe0' + b'0' * 99, b'\0\0\0\x18ftypheic' + b'0' * 99

    def save(self, pics, site, quality='compressed', to_jpg=None):
        """存一遍图片。site：网址 → 内容，没有的打不开。返回 (每张存成的后缀，没存下来是空的；要过哪些网址)"""
        import requests
        asked, now = [], [0.0]

        @contextlib.contextmanager
        def get(url, timeout, **_k):
            asked.append(url)
            if url not in site:
                now[0] += timeout / 6               # 六张一起下
                raise requests.ReadTimeout()
            yield SimpleNamespace(raise_for_status=lambda: None, iter_content=lambda n: iter([site[url]]))
        f = _fetcher([], comments.Options(images=True, avatars=False, image_quality=quality))
        f.s, f.to_jpg, f.out = SimpleNamespace(get=get), to_jpg, tempfile.mkdtemp(dir=_TMP)
        c = comments.Fetcher.blank(pics=[{'w': 9, 'h': 9, **p} for p in pics])
        r = comments.Result(meta={'cover': ''}, comments=[c], options=f.opts)
        with mock.patch.object(comments, 'time', SimpleNamespace(monotonic=lambda: now[0])):
            f._media(r, f.out)
        for p in c['pics']:
            self.assertEqual(bool(p['local']), os.path.isfile(os.path.join(f.out, p['local'])))
        self.f, self.r = f, r
        return [os.path.splitext(p['local'])[1] for p in c['pics']], asked

    def test_named_by_content(self):
        """网址里的后缀不一定对（抖音的都写 .image），也不一定是后缀"""
        site = {'https://a.example/1.image': self.PNG, 'https://a.example/2.png': self.JPG, 'https://a.example/3.webp': b'?', 'https://a.example/4.jpg:large': b'?'}
        self.assertEqual(self.save([{'url': u} for u in site], site)[0], ['.png', '.jpg', '.webp', '.jpg'])

    def test_several_addresses(self):
        pic = {'url': 'https://a.example/1', 'urls': ['https://a.example/1', 'https://b.example/1', 'https://a.example/1']}
        self.assertEqual(self.save([pic], {'https://b.example/1': self.JPG}), (['.jpg'], pic['urls'][:2]))
        self.assertEqual(self.save([pic], {}), ([''], pic['urls']))
        self.assertEqual(self.save([{'url': 'https://a.example/1'}], {}), ([''], ['https://a.example/1']))
        for bad in (b'', b'<!DOCTYPE html><html></html>'):          # 说是成功了，给的却不是图片：换下一个地址，都不行就不存，不留一张打不开的
            with self.subTest(bad=bad):
                kw = {'to_jpg': lambda data, _width: data}          # 抖音的
                self.assertEqual(self.save([pic], {'https://a.example/1': bad, 'https://b.example/1': self.JPG}, **kw), (['.jpg'], pic['urls'][:2]))
                self.assertEqual(self.save([pic], dict.fromkeys(pic['urls'], bad), **kw), ([''], pic['urls']))

    def test_server_not_answering(self):
        """图片服务器一直不出数据：连着十几张都这样就不再等，剩下的不要了，并且说一声。中间有能下的就接着下"""
        # 一张一张来：几个线程抢着走，假的时钟和谁先存完对不上，电脑忙的时候结果会变
        self.enterContext(mock.patch.object(comments, 'ThreadPoolExecutor', lambda _n: ThreadPoolExecutor(1)))
        pics = [{'url': f'https://a.example/{i}'} for i in range(60)]
        got, asked = self.save(pics, {})
        self.assertEqual(got, [''] * 60)
        self.assertLess(len(asked), 30)
        self.assertRegex(self.r.notes[0], '60 张.*没有下到')
        site = {f'https://a.example/{i}': self.JPG for i in range(0, 60, 5)}
        self.assertEqual(sum(map(bool, self.save(pics, site)[0])), 12)
        self.assertRegex(self.r.notes[0], '48 张.*没有下到')
        self.save(pics[:1], {pics[0]['url']: self.JPG})
        self.assertEqual(self.r.notes, [])

    def test_no_room(self):
        """存储空间不够了：直说，不当成网站没给，也不换地址再下。不留半张"""
        @contextlib.contextmanager
        def full(path, mode):
            with open(path, mode) as f:
                f.write(b'half')
                yield SimpleNamespace(write=mock.Mock(side_effect=OSError(errno.ENOSPC, 'No space left on device')))
        self.enterContext(mock.patch.object(comments, 'ThreadPoolExecutor', lambda _n: ThreadPoolExecutor(1)))
        self.enterContext(mock.patch.object(comments, 'open', full, create=True))
        pics = [{'url': f'https://a.example/{i}', 'urls': [f'https://a.example/{i}', f'https://b.example/{i}']} for i in range(30)]
        got, asked = self.save(pics, {p['url']: self.JPG for p in pics})
        self.assertEqual((got, len(asked), self.r.notes), ([''] * 30, 1, ['有 30 张图片没有存下来：存储空间不够了']))
        self.assertEqual(os.listdir(os.path.join(self.f.out, '图片')), [])

    def test_stop_while_a_server_hangs(self):
        """点停止、退出软件时，有的图片服务器正好不出声：一张要等 25 秒，不陪它等。已经存好的照样算"""
        gate = threading.Event()
        self.addCleanup(gate.set)

        @contextlib.contextmanager
        def get(url, timeout, **_k):
            if url.endswith('2'):
                gate.wait(20)
            else:
                threading.Timer(0.3, f.cancel.set).start()
            yield SimpleNamespace(raise_for_status=lambda: None, iter_content=lambda n: iter([self.JPG]))
        f = _fetcher([], comments.Options(images=True, avatars=False))
        f.s, f.to_jpg = SimpleNamespace(get=get), None
        c = comments.Fetcher.blank(pics=[{'url': f'https://a.example/{i}', 'w': 9, 'h': 9} for i in (1, 2)])
        r = comments.Result(meta={'cover': ''}, comments=[c], options=f.opts)
        start = time.monotonic()
        f._media(r, tempfile.mkdtemp(dir=_TMP))
        self.assertLess(time.monotonic() - start, 6)
        self.assertEqual(([bool(p['local']) for p in c['pics']], r.stopped, r.notes), ([True, False], '已停止', []))

    def test_moving_pictures_stay_moving(self):
        """抖音的动图、会动的 WebP：选了压缩也不转成 JPG，转了就不动了"""
        webp = lambda flags: b'RIFF\0\0\0\0WEBPVP8X\x0a\0\0\0' + bytes([flags]) + b'0' * (300 << 10)
        for data, ext in ((b'GIF89a' + b'0' * (300 << 10), '.gif'), (webp(2), '.webp'), (webp(0), '.jpg')):
            with self.subTest(head=data[:21]):
                url = 'https://a.example/1.image'
                self.assertEqual(self.save([{'url': url, 'urls': [url]}], {url: data}, to_jpg=lambda *_: self.JPG)[0], [ext])

    def test_heic_and_smaller(self):
        """HEIC 浏览器不认，一定要转；大图选了压缩才缩小，缩完反而大的留原来的；转不了的不留一个打不开的文件"""
        big, calls = self.PNG + b'0' * (300 << 10), []

        def to_jpg(data, width):
            calls.append((len(data), width))
            return self.JPG

        def broken(_data, _width):
            raise RuntimeError('ffmpeg 退出码 1')
        for data, quality, fn, ext, want in [(self.HEIC, 'original', to_jpg, '.jpg', [(len(self.HEIC), 0)]), (self.HEIC, 'compressed', to_jpg, '.jpg', [(len(self.HEIC), 1080)]),
                                             (self.HEIC, 'original', broken, '', []), (self.HEIC, 'original', None, '.heic', []),
                                             (big, 'original', to_jpg, '.png', []), (big, 'compressed', to_jpg, '.jpg', [(len(big), 1080)]),
                                             (big, 'compressed', broken, '.png', []), (big, 'compressed', lambda d, w: d + b'0', '.png', []),
                                             (self.PNG, 'compressed', to_jpg, '.png', [])]:
            with self.subTest(size=len(data), quality=quality):
                calls.clear()
                pic = {'url': 'https://a.example/1.image', 'urls': ['https://a.example/1.image']}
                self.assertEqual(self.save([pic], {pic['url']: data}, quality, fn)[0], [ext])
                self.assertEqual(calls, want)

    @needs_program('ffmpeg')
    def test_really_smaller(self):
        from app import douyin_comments
        from app.config import exe_name, ffmpeg_dir
        ff = os.path.join(ffmpeg_dir() or '', exe_name('ffmpeg'))
        for w, h, width in ((1600, 1201, 1080), (640, 480, 640)):
            png = subprocess.run([ff, '-v', 'error', '-f', 'lavfi', '-i', f'testsrc=s={w}x{h}', '-frames:v', '1', '-c:v', 'png', '-f', 'image2pipe', '-'],
                                 capture_output=True, check=True).stdout
            jpg = douyin_comments._to_jpg(png, 1080)
            self.assertEqual(jpg[:3], b'\xff\xd8\xff')
            at = jpg.index(b'\xff\xc0')
            self.assertEqual(int.from_bytes(jpg[at + 7:at + 9]), width)
        with self.assertRaises(RuntimeError):
            douyin_comments._to_jpg(b'not a picture')


class CsvDisplayTest(unittest.TestCase):
    def test_floor_numbers_and_long_ids_stay_text(self):
        """Excel 会把楼层号「1-1」认成日期、16 位 UID 丢精度：CSV 里都按文字写"""
        main = comments.Fetcher._norm(dict(_reply(1), mid=3546123456789012), 0)
        main['replies'].append(comments.Fetcher._norm(dict(_reply(2), root=1, parent=1), 0))
        res = comments.Result(meta={'title': 't'}, comments=[main], options=comments.Options())
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'c.csv')
        comments.write_csv(res, path)
        with open(path, encoding='utf-8-sig', newline='') as f:
            rows = list(csv.reader(f))[1:]
        self.assertEqual(rows[0][3], '\t3546123456789012')
        self.assertEqual(rows[1][0], '\t1-1')
        self.assertEqual(rows[0][0], '1')


class YoutubeCommentTest(unittest.TestCase):
    def test_nested_replies_are_kept_and_linked(self):
        """回复别人回复的那种（parent 是回复的 ID）要归到主评论这一层，并认出回复的是哪一条"""
        raw = [{'id': 'A', 'parent': 'root', 'text': '主评论', 'author': '@a'},
               {'id': 'A.1', 'parent': 'A', 'text': '第一条回复', 'author': '@b'},
               {'id': 'A.2', 'parent': 'A.1', 'text': ' @b  回复 b', 'author': '@c'},
               {'id': 'A.3', 'parent': 'A', 'text': '@c 谢谢', 'author': '@b'},
               {'id': 'B', 'parent': 'root', 'text': '另一条', 'author': '@d', '_time_text': '3 days ago (edited)'}]
        mains = comments.Fetcher._yt_assemble(raw, comments.Options(sub_mode='all'))
        self.assertEqual([len(c['replies']) for c in mains], [3, 0])
        a2, a3 = mains[0]['replies'][1], mains[0]['replies'][2]
        self.assertEqual((a2['reply_to'], a2['parent'], a2['text']), ('b', 'A.1', '回复 b'))
        self.assertEqual((a3['reply_to'], a3['parent']), ('c', 'A.2'))
        self.assertEqual(a2['dialog'], a3['dialog'])          # 来回的回复串成同一段对话
        self.assertEqual(mains[1]['ago'], '3 天前（编辑过）')
        none = comments.Fetcher._yt_assemble(raw, comments.Options(sub_mode='none'))
        self.assertEqual(sum(len(c['replies']) for c in none), 0)

    def test_same_video_same_key(self):
        yt = ['https://www.youtube.com/watch?v=jNQXAC9IVRw', 'https://youtu.be/jNQXAC9IVRw?t=3',
              'https://m.youtube.com/watch?feature=share&v=jNQXAC9IVRw', 'https://www.youtube.com/shorts/jNQXAC9IVRw']
        self.assertEqual({comments.video_key(u) for u in yt}, {'yt:jNQXAC9IVRw'})
        self.assertEqual(comments.video_key('https://www.bilibili.com/video/BV13NWo6zE8B/?p=1'),
                         comments.video_key('看这个 BV13NWo6zE8B'))
        self.assertEqual(comments.platform_of('https://b23.tv/27ti8QK'), 'bili')
        self.assertEqual(comments.platform_of('https://example.com/a'), '')


def _dy(cid, **kw):
    """抖音网页拿到的一条评论（只写用得到的）"""
    return {'cid': str(cid), 'text': f'第 {cid} 条', 'create_time': 1700000000 + cid, 'digg_count': cid, 'reply_comment_total': 0, 'label_type': 0,
            'user': {'nickname': f'用户{cid}', 'sec_uid': f'u{cid}', 'avatar_thumb': {'url_list': [f'https://p.example.invalid/{cid}.jpeg']}}, **kw}


class _Tab:
    """假的后台网页：next 按顺序给出网页请求到的，None 是「这会儿没有新的」。每问一次，假的时钟走半秒。
    under：哪条主评论下面还能点出什么来，真的按下去了才给"""
    LOST = object()         # 网页要到了，内容没留住
    LIST = 'https://www-hj.douyin.com/aweme/v1/web/comment/list/?aweme_id={}&cursor={}'
    REPLY = 'https://www-hj.douyin.com/aweme/v1/web/comment/list/reply/?item_id=812&comment_id={}'

    def __init__(self, *got, captcha=False, under=()):
        self.got, self.captcha, self.now, self.scrolled, self.closed = list(got), captcha, 0.0, 0, 0
        self.under, self.pressed, self.looks, self.covered = {str(k): list(v) for k, v in dict(under).items()}, [], 0, False

    @classmethod
    def under_page(cls, *rows, more=0):
        return json.dumps({'status_code': 0, 'comments': list(rows) or None, 'has_more': more, 'total': 9})

    def press(self, x, y, width, height):
        self.pressed.append(str(x))
        got = self.under[str(x)].pop(0)
        if got is not None:
            self.got.append((self.REPLY.format(x), 200, None if got is self.LOST else got))

    @classmethod
    def page(cls, *rows, at=0, more=1, total=100, aid='812'):
        """从第 at 条开始的一页，下一页从 at + 10 开始"""
        return cls.raw(json.dumps({'status_code': 0, 'comments': list(rows) or None, 'cursor': at + 10, 'has_more': more, 'total': total}), at=at, aid=aid)

    @classmethod
    def raw(cls, body, status=200, at=0, aid='812'):
        return cls.LIST.format(aid, at), status, body

    def next(self, timeout):
        self.now += timeout
        return self.got.pop(0) if self.got else None

    def readPosts(self, _key, js):
        if 'captcha' in js:
            return 'yes' if self.captcha else ''
        if 'tooltip_' in js:                    # 要点哪一层：先滚过去，下一次看才停稳了能点
            cid = json.loads(js.rpartition('(')[2].rstrip(')'))
            self.looks += 1
            return json.dumps([int(cid), 5, 750, 485, self.looks % 2 == 0 and not self.covered] if self.under.get(cid) else None)
        self.scrolled += 1

    def closePosts(self, _key):
        self.closed += 1


@needs('yt_dlp')
class DouyinCommentTest(unittest.TestCase):
    URL = 'https://www.douyin.com/video/812'

    def setUp(self):
        from app import core, douyin_comments, extractors, webpage
        self.dc, self.core, self.web = douyin_comments, core, webpage
        self.pace = extractors._Pace(20, 4)
        self.enterContext(mock.patch.object(extractors, '_douyin_pace', self.pace))
        self.enterContext(mock.patch.object(webpage, 'available', lambda: True))

    def run_tab(self, tab, login=True, total=100, **opts):
        """不开浏览器、不联网地走一遍完整流程"""
        o = comments.Options(**{'formats': ('csv',), 'images': False, 'avatars': False, 'sub_mode': 'none', **opts})
        o.out_root = tempfile.mkdtemp(dir=_TMP)
        self.f = f = comments.Fetcher(o)
        meta = {'platform': '抖音', 'video_id': '812', 'title': '标题', 'owner': '作者', 'cover': '', 'reply_total': total, 'url': self.URL}
        cookie = SimpleNamespace(name='sessionid', value='x' if login else '')
        clock = SimpleNamespace(monotonic=lambda: tab.now, time=lambda: 1700000000)

        def nap(sec):                           # 停几秒的，只走假的时钟
            tab.now += sec
            if f.cancel.is_set():
                raise comments.Canceled
        with mock.patch.object(self.dc, '_work', lambda url, st: (dict(meta), [cookie])), mock.patch.object(self.dc, 'time', clock), \
                mock.patch.object(self.web, 'PostsTab', lambda *a, **k: tab), mock.patch.object(f, '_sleep', nap):
            return f.fetch(self.URL)

    def test_reads_to_the_end(self):
        """网页自己连着给两页就都收下，停下来了才往下滚；重复的只算一次，说没有更多了就结束"""
        reply = _dy(3, reply_comment_total=7)
        tab = _Tab(_Tab.page(_dy(1), _dy(2)), _Tab.page(_dy(2), reply, at=10), *[None] * 8, _Tab.page(_dy(4), at=20, more=0))
        r = self.run_tab(tab)
        self.assertEqual([c['id'] for c in r.comments], ['1', '2', '3', '4'])
        self.assertEqual((r.stopped, tab.scrolled, tab.closed, tab.pressed), ('', 1, 1, []))       # 选了不要楼中楼：一层都不点
        self.assertEqual(len(r.notes), 1)
        self.assertIn('100 条评论', r.notes[0])              # 抖音说有 100 条，实际只给了这些
        with open(r.files['csv'], encoding='utf-8-sig', newline='') as f:
            head, first = list(csv.reader(f))[:2]
        self.assertIn('作者赞过', head)
        self.assertNotIn('UP主点赞', head)
        self.assertEqual((first[2], first[4], first[10]), ('用户1', '', '第 1 条'))

    def test_note_starts_in_the_middle(self):
        """图文的网页先要第 20 条往后的一页，点开「评论」以后才从头要。按从第几条开始排好，后面那页说没有更多了也不能就此结束"""
        late, first = _Tab.page(_dy(5), _dy(6), at=20, more=0), [_Tab.page(_dy(1), _dy(2)), _Tab.page(_dy(3), at=10)]

        def ids(*got, **kw):
            self.tab = _Tab(*got)
            r = self.run_tab(self.tab, **kw)
            return [c['id'] for c in r.comments], r.stopped, self.tab.scrolled
        self.assertEqual(ids(late, *[None] * 8, *first, _Tab.page(_dy(5), at=20), _Tab.page(_dy(6), at=30, more=0)), (['1', '2', '3', '5', '6'], '', 1))
        self.assertEqual(ids(late, *first, max_main=2)[0], ['1', '2'])
        why = self.dc._WHY['stale'].format('', ' 设置 → 网络与登录 ')
        self.assertEqual(ids(late, *first), (['1', '2', '3', '5', '6'], why, 4))         # 没翻到底就停了：先给的那页也留着
        self.assertEqual(ids(late), (['5', '6'], why, 4))

    def test_enough(self):
        tab = _Tab(_Tab.page(_dy(1), _dy(2), _dy(3)))
        r = self.run_tab(tab, max_main=2)
        self.assertEqual((r.n_main, r.stopped, r.notes, tab.scrolled, tab.closed), (2, '', [], 0, 1))

    def test_same_comments_forever(self):
        """一直说还有，给的却全是重复的：不能没完没了"""
        for tab in (_Tab(*[_Tab.page(_dy(1))] * 50), _Tab(*[_Tab.page(_dy(1), at=i * 10) for i in range(50)])):
            self.assertEqual((self.run_tab(tab).n_main, len(tab.got)), (1, 29))

    def test_empty_pages_in_between(self):
        """抖音一页常常只给一两条，连着好几页一条都没有：位置还在往后走就接着翻，不能当成到底了"""
        r = self.run_tab(_Tab(_Tab.page(_dy(1)), *[_Tab.page(at=i * 10) for i in range(1, 9)], _Tab.page(_dy(2), at=90, more=0)))
        self.assertEqual([c['id'] for c in r.comments], ['1', '2'])

    def test_lost_page(self):
        """中间一页的内容没留住：只少那几条，后面的照收（实测过一次：卡在缺的地方，109 条只收了 33 条，还说到底了）"""
        r = self.run_tab(_Tab(_Tab.page(_dy(1)), _Tab.raw(None, at=10), *[_Tab.page(_dy(i), at=i * 10, more=int(i < 9)) for i in range(2, 10)]))
        self.assertEqual([c['id'] for c in r.comments], list('123456789'))
        self.assertEqual(r.stopped, '')
        # 没留住的正好是从头那一页：后面的照样按顺序收，够了就停（以前一直等它，「前 4 条」会翻到底）
        tab = _Tab(_Tab.raw(None), *[_Tab.page(_dy(i), at=i * 10) for i in range(1, 30)])
        r = self.run_tab(tab, max_main=4)
        self.assertEqual(([c['id'] for c in r.comments], len(tab.got)), (list('1234'), 25))

    def test_refused(self):
        """抖音不给了：第一页就这样要说原因，后面才这样就留下已经拿到的。碰到限制，别的抖音链接也先歇一歇"""
        for body, status, why, rest in [('', 200, '空白', True), ('{"status_code":0}', 200, '空白', True), ('<html>', 200, '空白', True),
                                        ('', 429, '频繁', True), ('', 403, '验证', True), ('', 401, '登录', False),
                                        ('{"status_code":2154}', 200, '验证', True), ('{"status_code":8,"status_msg":"用户未登录"}', 200, '登录', False),
                                        ('{"status_code":5,"status_msg":"操作太频繁"}', 200, '频繁', True), ('{"status_code":5}', 200, '没有给出', False)]:
            with self.subTest(body=body, status=status):
                self.pace.blocked = 0
                with self.assertRaisesRegex(comments.CommentError, why) as e:
                    self.run_tab(_Tab(_Tab.raw(body, status)))
                self.assertEqual((self.pace.blocked > 0, e.exception.need_login), (rest, why == '登录'))
                self.pace.blocked = 0
                tab = _Tab(_Tab.page(_dy(1)), _Tab.raw(body, status, at=10), _Tab.page(_dy(2), at=10))
                r = self.run_tab(tab, login=False)
                self.assertEqual((r.n_main, tab.closed, r.need_login), (1, 1, why == '登录'))
                self.assertRegex(r.stopped, why)
                self.assertEqual('后面的' in r.stopped, why == '登录')        # 已经有一些了，不能说成一条都不给看
                self.assertTrue(os.path.isfile(r.files['csv']))

    def test_captcha_and_silence(self):
        with self.assertRaisesRegex(comments.CommentError, '人机验证'):
            self.run_tab(_Tab(captcha=True))
        self.assertGreater(self.pace.blocked, 0)
        self.pace.blocked = 0
        # 网页不出声：滚几次还是没有就停。没登录的多半是要登录
        for login, why in ((True, '没有继续给'), (False, '登录')):
            tab = _Tab(_Tab.page(_dy(1)))
            r = self.run_tab(tab, login=login)
            self.assertRegex(r.stopped, why)
            self.assertEqual((r.n_main, tab.scrolled), (1, 4))

    def test_whose_login(self):
        """没登录的、登录过期的，抖音只给看十来条：说清楚去哪登录，再标出来（手机上靠它给登录按钮）。
        登录好好的、抓了几百条才停，和登录没关系：不能叫人重新登录"""
        for login, n, need in ((True, 300, False), (True, 20, True), (True, 10, True), (True, 0, True), (False, 10, True), (False, 0, True)):
            with self.subTest(login=login, n=n):
                try:
                    r = self.run_tab(_Tab(*[_Tab.page(*map(_dy, range(i, i + 10)), at=i) for i in range(0, n, 10)]), login=login, total=999)
                    self.assertEqual(r.n_main, n)
                    why = r.stopped
                except comments.CommentError as e:
                    r, why = e, str(e)
                self.assertEqual((r.need_login, '登录抖音再抓' in why, '重新登录' in why, '设置 → 网络与登录' in why),
                                 (need, need and not login, need and login, need))

    def test_all_of_them(self):
        """一共就十来条、都拿到了，网页却还说有：不是没给全，别叫人去登录"""
        for login in (True, False):
            r = self.run_tab(_Tab(_Tab.page(*map(_dy, range(9)), _dy(9, reply_comment_total=2), total=12)), login=login, total=12)
            self.assertEqual((r.n_main, r.stopped, r.need_login, r.notes), (10, '', False, []))

    def test_replies(self):
        """一层一层点开，点到这一层没有更多了再点下一层。回复从早到晚排，写明回复的是谁，来回的串成一段对话"""
        a, b, c, d = (_dy(n, reply_to_reply_id='0') for n in (11, 12, 13, 14))
        c.update(reply_to_reply_id='11', reply_to_username='用户11', label_type=1)
        d.update(reply_to_reply_id='13', reply_to_username='用户13')
        under = {1: [_Tab.under_page(b, d, a, more=1), _Tab.under_page(c, a)], 3: [_Tab.under_page(_dy(31, reply_to_reply_id='0'))]}
        page = _Tab.page(_dy(1, reply_comment_total=4), _dy(2), _dy(3, reply_comment_total=1), more=0, total=8)
        tab = _Tab(page, under=under)
        r = self.run_tab(tab, sub_mode='all', total=8)
        top = r.comments[0]
        self.assertEqual((tab.pressed, tab.scrolled, r.stopped, r.notes), (['1', '1', '3'], 0, '', []))
        self.assertEqual([[x['id'] for x in t['replies']] for t in r.comments], [['11', '12', '13', '14'], [], ['31']])
        self.assertEqual([(x['parent'], x['reply_to'], x['dialog'], x['root']) for x in top['replies']],
                         [('1', '', '11', '1'), ('1', '', '12', '1'), ('11', '用户11', '11', '1'), ('13', '用户13', '11', '1')])
        self.assertEqual((top['rcount'], top['up_reply'], r.comments[2]['up_reply'], r.n_sub), (4, True, False, 5))
        with open(r.files['csv'], encoding='utf-8-sig', newline='') as f:
            self.assertEqual([x[1] for x in csv.reader(f)][1:], ['主评论', *['楼中楼'] * 4, '主评论', '主评论', '楼中楼'])
        self.assertGreater(tab.now, 3 * self.dc._REST[0])            # 每点一下都停一停
        # 每层最多几条：够了就不再点「展开更多」，多给的不要
        tab = _Tab(page, under=under)
        r = self.run_tab(tab, sub_mode='limit', sub_limit=2, total=8)
        self.assertEqual((tab.pressed, [len(t['replies']) for t in r.comments], r.notes), (['1', '3'], [2, 0, 1], []))

    def test_replies_refused(self):
        """回复那边不给了：已经拿到的都留着，说清楚为什么。一层没有动静就看下一层，连着三层都没有才停"""
        mains = _Tab.page(*[_dy(i, reply_comment_total=3) for i in range(1, 6)], more=0, total=20)
        good = _Tab.under_page(_dy(11), _dy(12), _dy(13))
        r = self.run_tab(_Tab(mains, under={1: [good], 2: [None], 3: [good], 4: [None], 5: [good]}), sub_mode='all', total=20)
        self.assertEqual(([len(t['replies']) for t in r.comments], r.stopped, r.need_login), ([3, 0, 3, 0, 3], '', False))
        self.assertIn('标着 15 条回复，抖音的网页给了 9 条', r.notes[0])
        r = self.run_tab(_Tab(mains, under={1: [good], 2: [None], 3: [None], 4: [None], 5: [good]}), sub_mode='all', total=20)
        self.assertEqual(([len(t['replies']) for t in r.comments], r.stopped, r.notes), ([3, 0, 0, 0, 0], self.dc._WHY['replies'], []))
        self.assertEqual(self.pace.blocked, 0)
        for body, why, rest in (('', '空白', True), ('{"status_code":2154}', '验证', True), ('{"status_code":8}', '登录', False)):
            with self.subTest(body=body):
                self.pace.blocked = 0
                tab = _Tab(mains, under={1: [good], 2: [body], 3: [good]})
                r = self.run_tab(tab, sub_mode='all', total=20)
                self.assertEqual(([len(t['replies']) for t in r.comments], tab.pressed, tab.closed), ([3, 0, 0, 0, 0], ['1', '2'], 1))
                self.assertRegex(r.stopped, why)
                self.assertEqual((self.pace.blocked > 0, r.need_login), (rest, why == '登录'))
        self.pace.blocked = 0
        # 没登录的点了只会弹出登录窗口：不点
        for more in (1, 0):
            tab = _Tab(_Tab.page(_dy(1, reply_comment_total=3), more=more), under={1: [good]})
            r = self.run_tab(tab, login=False, sub_mode='all', total=4 if more == 0 else 100)
            self.assertEqual((tab.pressed, r.n_main, r.need_login), ([], 1, True))
        self.assertEqual(r.notes[0], '这些评论下面标着 3 条回复，抖音要登录才给看')
        # 点开得晚，主评论还没翻完就来了一批回复：不能混进主评论，也不能让翻页停下
        late = _Tab.REPLY.format(1), 200, _Tab.under_page(_dy(11), more=0)
        r = self.run_tab(_Tab(_Tab.page(_dy(1)), late, (late[0], 200, ''), _Tab.page(_dy(2), at=10, more=0)), sub_mode='all')
        self.assertEqual(([c['id'] for c in r.comments], r.stopped), (['1', '2'], ''))

    def test_small_and_logged_in(self):
        """一共十来条、有几条被折叠了，网页给完还一直说还有：不能当成登录过期、一层回复都不看。点了都没有动静才是"""
        page = _Tab.page(*[_dy(i, reply_comment_total=2 if i in (3, 7, 9) else 0) for i in range(1, 13)], total=22)
        r = self.run_tab(_Tab(page, under={i: [_Tab.under_page(_dy(i * 10), _dy(i * 10 + 1))] for i in (3, 7, 9)}), sub_mode='all', total=22)
        self.assertEqual((r.n_main, r.n_sub, r.stopped, r.need_login), (12, 6, self.dc._WHY['timeout'], False))
        for deaf in ((3, 7, 9), (3, 7)):
            tab = _Tab(page, under={i: [None] for i in deaf})
            r = self.run_tab(tab, sub_mode='all', total=22)
            self.assertEqual((r.n_main, r.n_sub, tab.pressed, r.need_login), (12, 0, list(map(str, deaf)), True))
            self.assertIn('重新登录', r.stopped)

    def test_gaps_in_replies(self):
        """一层里有一批没留住、是空的，网页却说还有：只少那几条，后面的接着点。连着几批都是空的才算到底。
        批与批之间有重复的，按去掉重复以后的条数算够没够"""
        def some(*ids, more=1):
            return _Tab.under_page(*map(_dy, ids), more=more)

        def run(*batches, n=6):
            tab = _Tab(_Tab.page(_dy(1, reply_comment_total=n), _dy(2, reply_comment_total=1), more=0, total=n + 3), under={1: batches, 2: [some(21, more=0)]})
            r = self.run_tab(tab, sub_mode='all', total=n + 3)
            self.assertEqual((len(r.comments[1]['replies']), r.stopped), (1, ''))
            return [int(x['id']) for x in r.comments[0]['replies']], tab.pressed.count('1')
        for gap in (_Tab.LOST, some()):
            self.assertEqual(run(some(11, 12), gap, some(15), some(16, more=0)), ([11, 12, 15, 16], 4))
        self.assertEqual(run(some(11), *[some()] * 9), ([11], 4))
        self.assertEqual(run(some(11, 12, 13), some(11, 12, 13, 14), some(14, 15, 16, more=0)), ([11, 12, 13, 14, 15, 16], 3))

    def test_nothing_to_press(self):
        """网页上没有「展开」、一直被弹窗挡着：不能几百条一条一条白等，说的也不能是「被删掉、折叠的」"""
        page = _Tab.page(*[_dy(i, reply_comment_total=5) for i in range(1, 101)], more=0, total=600)
        for covered in (False, True):
            tab = _Tab(page, under={i: [_Tab.under_page(_dy(i * 1000))] for i in range(1, 101)} if covered else ())
            tab.covered = covered
            r = self.run_tab(tab, sub_mode='all', total=600)
            self.assertEqual((r.n_main, tab.pressed, r.stopped, r.need_login), (100, [], self.dc._WHY['replies'], False))
            self.assertLess(tab.now, 40)
        # 就一两条没有「展开」的，多半是那几条回复被删了
        r = self.run_tab(_Tab(_Tab.page(_dy(1, reply_comment_total=1), _dy(2), more=0, total=3)), sub_mode='all', total=3)
        self.assertEqual((r.stopped, r.need_login), ('', False))
        self.assertIn('标着 1 条回复，抖音的网页给了 0 条', r.notes[0])

    def test_stop_inside_replies(self):
        """看回复的时候点了停止、网页关了：主评论和已经点开的都留着"""
        mains = _Tab.page(_dy(1, reply_comment_total=1), _dy(2, reply_comment_total=1), more=0)
        for stop, why in ((lambda tab: self.f.cancel.set(), '已停止'), (lambda tab: 1 / 0, '后台的网页中途关了')):
            tab = _Tab(mains, under={1: [_Tab.under_page(_dy(11))], 2: [_Tab.under_page(_dy(21))]})
            press = tab.press

            def once(*at, tab=tab, press=press, stop=stop):
                if tab.pressed:
                    stop(tab)
                press(*at)
            tab.press = once
            r = self.run_tab(tab, sub_mode='all')
            self.assertEqual((r.n_main, r.n_sub, r.stopped, tab.closed), (2, 1, why, 1))

    def test_main_comments_short_but_replies_go_on(self):
        """登录好好的、主评论翻了几百条才没动静：回复照样看"""
        rows = [_dy(i, reply_comment_total=int(i == 3)) for i in range(40)]
        tab = _Tab(_Tab.page(*rows, total=999), under={3: [_Tab.under_page(_dy(311))]})
        r = self.run_tab(tab, sub_mode='all', total=999)
        self.assertEqual((r.n_main, r.n_sub, r.stopped), (40, 1, self.dc._WHY['timeout']))

    def test_stop(self):
        tab = _Tab(_Tab.page(_dy(1)))
        real = tab.next

        def stop(timeout):
            got = real(timeout)
            if not got:
                self.f.cancel.set()
            return got
        tab.next = stop
        r = self.run_tab(tab)
        self.assertEqual((r.n_main, r.stopped, tab.closed), (1, '已停止', 1))
        # 还没打开网页就点了停止：不用再去打开
        with mock.patch.object(self.dc, '_work', lambda url, st: self.f.cancel.set() or ({'video_id': '812', 'reply_total': 9, 'url': url}, [])), \
                mock.patch.object(self.web, 'PostsTab') as opened, self.assertRaisesRegex(comments.CommentError, '已停止'):
            self.f.cancel.clear()
            self.f.fetch(self.URL)
        opened.assert_not_called()

    def test_nothing_to_read(self):
        tab = _Tab(_Tab.page(more=0, total=5))
        with self.assertRaisesRegex(comments.CommentError, '5 条评论，但网页没有给'):
            self.run_tab(tab, total=5)
        tab = _Tab()
        with self.assertRaisesRegex(comments.CommentError, '还没有评论'):
            self.run_tab(tab, total=0)
        self.assertEqual(tab.now, 0)                        # 本来就没有评论的，不用打开网页去等
        with mock.patch.object(self.web, 'available', lambda: False), self.assertRaisesRegex(comments.CommentError, '浏览器'):
            self.run_tab(_Tab())

    def test_one_at_a_time(self):
        with self.dc._busy, self.assertRaisesRegex(comments.CommentError, '另一个'):
            self.run_tab(_Tab(_Tab.page(_dy(1), more=0)))
        self.assertEqual(self.run_tab(_Tab(_Tab.page(_dy(1), more=0))).n_main, 1)

    def test_other_requests(self):
        """网页同时在要别的作品的评论、表情表：别的作品的不要，表情拿来换掉文字里的 [微笑]"""
        faces = json.dumps({'emoji_list': [{'display_name': '[微笑]', 'emoji_url': {'url_list': ['https://p.example.invalid/s.png']}}, {'display_name': '[坏]'}, 1]})
        lost = _Tab.raw(None)           # 内容没留住：不是抖音不给
        tab = _Tab(_Tab.page(_dy(9), aid='99', more=0), lost, _Tab.page(_dy(1, text='好[微笑][没有这个]')), None,
                   ('https://www.douyin.com/aweme/v1/web/emoji/list?a=1', 200, faces), _Tab.page(_dy(2), at=10, more=0))
        r = self.run_tab(tab)
        self.assertEqual([(c['id'], c['emotes']) for c in r.comments], [('1', {'[微笑]': 'https://p.example.invalid/s.png'}), ('2', {})])
        for bad in ('', 'null', '[]', '{"emoji_list":null}', None):
            self.assertEqual(self.dc._emoji(bad), {})

    def test_fields(self):
        emoji = {'[微笑]': 'https://p.example.invalid/s.png'}
        c = self.dc._comment(_dy(1, text='好[微笑][别的]', label_type=1, stick_position=1, ip_label='广东', is_author_digged=True, reply_comment_total=4), emoji)
        self.assertEqual((c['up'], c['pinned'], c['up_like'], c['ip'], c['rcount'], c['emotes'], c['level']), (True, True, True, '广东', 4, emoji, None))
        c = self.dc._comment({'cid': 5, 'user': None, 'image_list': None, 'sticker': None}, {})      # 注销的用户、语音评论
        self.assertEqual((c['id'], c['name'], c['avatar'], c['pics']), ('5', '', '', []))
        self.assertIn('没有文字', c['text'])
        image = {'origin_url': {'url_list': ['https://a.example/1', None, 'https://b.example/1'], 'width': 3, 'height': 4}, 'medium_url': {'url_list': ['https://c.example/1']}}
        c = self.dc._comment({'cid': 6, 'text': '', 'image_list': [image, {'medium_url': image['medium_url']}, {}, None], 'sticker': {'static_url': {'url_list': ['https://d.example/1']}}}, {})
        self.assertEqual([p['urls'] for p in c['pics']], [['https://a.example/1', 'https://b.example/1', 'https://a.example/1'], ['https://c.example/1'] * 2, ['https://d.example/1'] * 2])
        self.assertEqual((c['text'], c['pics'][0]['w']), ('', 3))

    def test_links(self):
        for url, key in [('https://www.douyin.com/video/812', 'dy:812'), ('https://www.douyin.com/note/812?x=1', 'dy:812'),
                         ('https://www.iesdouyin.com/share/video/812/?a=b', 'dy:812'), ('https://m.douyin.com/share/slides/812', 'dy:812'),
                         ('https://www.douyin.com/user/abc?modal_id=812', 'dy:812'), ('https://www.douyin.com/jingxuan?a=1&modal_id=812', 'dy:812'),
                         ('https://v.douyin.com/a-B_1/', 'https://v.douyin.com/a-B_1/')]:
            with self.subTest(url):
                self.assertEqual((comments.platform_of(url), comments.video_key(url)), ('douyin', key))
        for url in ('https://www.douyin.com/user/abc', 'https://www.douyin.com/collection/812', 'https://live.douyin.com/812', 'https://qishui.douyin.com/s/abc/'):
            self.assertFalse(comments.supported(url), url)


class _Phone:
    """假的手机网页组件（PageFetcher）。got：网页请求到的，和 _Tab 一样写；deaf：第几次去取时网页没有回话；under：点了哪条主评论才有的回复"""
    def __init__(self, *got, opens=True, deaf=(), captcha=False, under=(), mute=0):
        self.under, self.pressed, self.spot, self.mute = dict(under), [], '', mute
        self.seen, self.opens, self.deaf, self.captcha = [[f'1-{i}', *x] for i, x in enumerate(got)], opens, deaf, captcha
        self.now, self.asked, self.scrolls, self.closed, self.opened = 0.0, 0, [], [], None

    def openPosts(self, key, url, observer, login):
        self.key, self.opened = key, (url, login)
        return self.opens

    def readPosts(self, key, js):
        assert key == self.key
        if 'captcha' in js:
            return 'yes' if self.captcha else ''
        if 'tooltip_' in js:
            self.mute -= 1
            self.spot = json.loads(js.rpartition('(')[2].rstrip(')'))
            return '' if self.mute >= 0 else json.dumps([320, 400, 1280, 800, True] if self.spot in self.under else None)
        if '__ldSeen' not in js:
            self.scrolls.append(js)
            return ''
        self.asked += 1
        if self.seen and self.seen[0][0] == json.loads(js[js.rindex('(') + 1:-1]):
            self.seen.pop(0)
        return json.dumps(self.seen[0]) if self.seen and self.asked not in self.deaf else ''

    def pressPosts(self, key, x, y):
        self.pressed.append((key == self.key, x, y))
        self.seen.append([f'r{self.spot}', _Tab.REPLY.format(self.spot), 200, self.under.pop(self.spot)])

    def closePosts(self, key):
        self.closed.append(key)

    def sleep(self, sec):
        self.now += sec


def _cookie(name, value='1', domain='.douyin.com', **kw):
    c = http.cookiejar.Cookie(0, name, value, None, False, domain, domain.startswith('.'), True, '/', True, True, None, True, None, None, {})
    vars(c).update(kw)
    return c


@needs('yt_dlp')
class DouyinPhoneTest(unittest.TestCase):
    """手机版抓抖音的评论：网页是系统的网页组件，别的和电脑版是同一份代码"""

    def run_phone(self, phone, cookies=(), images=(), **opts):
        from app import douyin_comments as dc, douyin_posts, extractors
        o = comments.Options(**{'formats': ('html',), 'images': False, 'avatars': False, 'embed': True, **opts})
        o.out_root = tempfile.mkdtemp(dir=_TMP)
        meta = {'platform': '抖音', 'video_id': '812', 'title': '标题', 'owner': '作者', 'cover': '', 'reply_total': 100, 'url': DouyinCommentTest.URL}
        clock = SimpleNamespace(monotonic=lambda: phone.now, time=lambda: 1700000000, sleep=phone.sleep)
        with mock.patch.object(dc, '_work', lambda url, st: (meta, list(cookies))), mock.patch.object(dc, 'time', clock), \
                mock.patch.multiple(douyin_posts, phone=phone, time=clock), mock.patch.object(extractors, '_douyin_pace', extractors._Pace(20, 4)), \
                mock.patch.object(comments.Fetcher, '_sleep', lambda _self, sec: phone.sleep(sec)):
            return comments.Fetcher(o).fetch(DouyinCommentTest.URL)

    def test_whole_way(self):
        """一份一份取，先后不乱；网页一时没有回话，那一份下次还在，不会少也不会重"""
        faces = json.dumps({'emoji_list': [{'display_name': '[微笑]', 'emoji_url': {'url_list': ['https://p.example.invalid/s.png']}}]})
        got = [('https://www.douyin.com/aweme/v1/web/emoji/list?a=1', 200, faces), _Tab.page(_dy(1, text='好[微笑]')), _Tab.page(_dy(2), at=10),
               _Tab.page(_dy(3), at=20, more=0)]
        for deaf in ((), (1, 3, 4)):
            phone = _Phone(*got, deaf=deaf)
            r = self.run_phone(phone)
            self.assertEqual(([c['id'] for c in r.comments], r.stopped), (['1', '2', '3'], ''))
            self.assertEqual(r.comments[0]['emotes'], {'[微笑]': 'https://p.example.invalid/s.png'})
            self.assertEqual((phone.opened, phone.closed), ((DouyinCommentTest.URL, ''), [phone.key]))
        self.assertEqual(os.listdir(r.out_dir), ['评论.html'])

    def test_replies(self):
        """回复要真的用手指点开：告诉网页组件点在整个窗口的什么位置（网页里的一格和屏幕上的一格不一样大）"""
        for mute in (0, 3):             # 问在哪里的时候网页一时没有回话：再问，不能当成没有要点的
            phone = _Phone(_Tab.page(_dy(1, reply_comment_total=2), _dy(2), more=0, total=4), under={'1': _Tab.under_page(_dy(11), _dy(12))}, mute=mute)
            r = self.run_phone(phone, [_cookie('sessionid', 'x')], sub_mode='all')
            self.assertEqual(([[x['id'] for x in c['replies']] for c in r.comments], r.stopped, phone.pressed), ([['11', '12'], []], '', [(True, .25, .5)]))

    def test_replies_in_the_background(self):
        """点开一层以后切出去，整个软件被系统停住四十秒，回来以后那一批才到：停住的那段不算等过的时间"""
        class Away(_Phone):
            late, naps = [], 0

            def pressPosts(self, key, x, y):
                super().pressPosts(key, x, y)
                self.late, self.naps = [self.seen.pop()], 0

            def sleep(self, sec):
                if sec and self.late:
                    self.naps += 1
                    sec += 40 * (self.naps == 1)
                    if self.naps == 4:
                        self.seen += self.late
                        self.late = []
                super().sleep(sec)
        phone = Away(_Tab.page(*[_dy(i, reply_comment_total=1) for i in (1, 2, 3)], more=0, total=6), under={str(i): _Tab.under_page(_dy(i * 10)) for i in (1, 2, 3)})
        r = self.run_phone(phone, [_cookie('sessionid', 'x')], sub_mode='all')
        self.assertEqual(([[x['id'] for x in c['replies']] for c in r.comments], r.stopped, r.notes), ([['10'], ['20'], ['30']], '', []))

    def screen(self, out):
        """抓的结果是 out（或者出了 out 这种错）时，手机界面从 Python 那边拿到什么"""
        sys.path.insert(0, BRIDGE)
        self.addCleanup(sys.path.remove, BRIDGE)
        import android_bridge as b
        phone = SimpleNamespace(on_progress=lambda s: None, is_cancelled=lambda: False)
        with mock.patch.object(comments.Fetcher, 'fetch', side_effect=[out]):
            return json.loads(b.comments_fetch(DouyinCommentTest.URL, '', _TMP, phone))

    def test_told_to_log_in(self):
        """抓到了一些、一条都没抓到，都要带上是不是因为登录：手机上只看这个标记给不给登录按钮"""
        for need in (True, False):
            self.assertEqual(self.screen(comments.Result({}, [], None, need_login=need))['need_login'], need)
            self.assertEqual(self.screen(comments.CommentError('没有评论', need_login=need)), {'error': '没有评论', 'need_login': need})

    def test_phone_is_full(self):
        """存储满了要直说，不能叫人去检查网络"""
        self.assertEqual(self.screen(OSError(errno.ENOSPC, 'No space left on device'))['error'], '手机的存储空间不够，清理一些空间再试')
        self.assertIn('网络连接失败', self.screen(OSError(errno.ENETUNREACH, 'Network is unreachable'))['error'])
        with mock.patch.object(os, 'makedirs', side_effect=OSError(errno.ENOSPC, 'No space left on device')):        # 一开始就满了，连文件夹都建不了
            self.assertIn('存储空间不够', self.screen(None)['error'])

    def test_pictures_inside(self):
        """图片嵌进网页：一段一段写，不占几倍的内存；放不下的只留网上的地址，说一声有几张"""
        folder, media, whole = tempfile.mkdtemp(dir=_TMP), {}, {}
        os.mkdir(os.path.join(folder, '图片'))
        for i in range(6):
            media[f'https://p.example.invalid/{i}'] = rel = f'图片/{i}.jpg'
            whole[rel] = os.urandom(1 << 20) * 4 + b'x' * i          # 长短不是 3 的倍数，一段一段接起来也要对
            with open(os.path.join(folder, rel), 'wb') as f:
                f.write(whole[rel])
        media['https://p.example.invalid/lost'] = '图片/没有.jpg'

        def write(room):
            c = comments.Fetcher.blank(id='1', uid='u', name='用户🌸', avatar='', text='好看',
                                       pics=[{'url': u, 'w': 1, 'h': 1, 'kb': 0, 'local': rel} for u, rel in media.items()])
            r = comments.Result(meta={'title': 'A</script>B', 'owner': '', 'url': ''}, comments=[c], options=comments.Options(embed=True), fetched_at=0)
            r.media, path = media, os.path.join(folder, '评论.html')
            tracemalloc.start()
            with mock.patch.object(comments, 'MAX_EMBED', room << 20):
                comments.write_html(r, path)
            self.assertLess(tracemalloc.get_traced_memory()[1], 8 << 20)
            tracemalloc.stop()
            with open(path, encoding='utf-8') as f:
                page = f.read()
            self.assertNotRegex(page, '%%[A-Z]+%%')
            data = json.loads(re.search(r'<script type="application/json" id="data">(.+?)</script>', page)[1])
            self.assertEqual(([p['src'] for p in data['comments'][0]['pics']], data['notes']), (list(media.values()), r.notes))
            return {p: base64.b64decode(b) for p, b in re.findall('<script type="text/plain" class="media" data-p="(.+?)">data:image/jpeg;base64,(.+?)</script>', page)}, r.notes
        self.assertEqual(write(99), (whole, []))
        some, notes = write(13)
        self.assertEqual(some, {k: whole[k] for k in list(whole)[:3]})
        self.assertRegex(' '.join(notes), '有 3 张没有放进网页')

    def test_which_go_inside(self):
        """图片太多、放不下时：封面、头像、表情先放，评论里的图片按评论的先后。几张一起下，谁先下完谁在前，照那个先后的话每次挤掉的都不一样。
        说有几张没放进去，只数「图片」文件夹里有的"""
        folder, media = tempfile.mkdtemp(dir=_TMP), {}

        def add(kind, name, size=10):
            url, rel = f'https://p.example.invalid/{name}', f'{kind}/{name}.webp'
            os.makedirs(os.path.join(folder, kind), exist_ok=True)
            with open(os.path.join(folder, rel), 'wb') as f:
                f.write(b'x' * size)
            media[url] = rel
            return url
        cover, rows = add('图片', 'cover'), [comments.Fetcher.blank(
            avatar=add('头像', f'a{i}'), emotes={'[笑]': add('表情', f'e{i}')}, pics=[{'url': add('图片', f'p{i}', 1000), 'w': 1, 'h': 1}]) for i in range(5)]
        mains = [{**rows[0], 'replies': rows[1:3]}, *rows[3:]]
        small = ['图片/cover.webp', *(f'{k}/{n}{i}.webp' for i in range(5) for k, n in (('头像', 'a'), ('表情', 'e')))]
        for room, inside, left in ((9999, small + [f'图片/p{i}.webp' for i in range(5)], 0), (3200, small + [f'图片/p{i}.webp' for i in range(3)], 2), (45, small[:4], 5)):
            for urls in (list(media), list(media)[::-1], sorted(media, key=lambda u: u[::-1])):
                with self.subTest(room=room, first=urls[0]):
                    r = comments.Result(meta={'title': '', 'owner': '', 'url': '', 'cover': cover}, comments=mains, options=comments.Options(embed=True), media={u: media[u] for u in urls})
                    with mock.patch.object(comments, 'MAX_EMBED', room):
                        comments.write_html(r, os.path.join(folder, '评论.html'))
                    with open(os.path.join(folder, '评论.html'), encoding='utf-8') as f:
                        self.assertEqual(re.findall('class="media" data-p="(.+?)"', f.read()), inside)
                    self.assertEqual([int(re.search('有 (.+?) 张没有放进网页', n)[1]) for n in r.notes], [left] * bool(left))

    @needs_program('node')
    def test_page_without_pictures(self):
        """表情、封面、头像没有放进网页（手机），或者网页单独发给了别人（电脑）：表情换回文字，封面收起来，头像用名字的第一个字，不留破图"""
        c = comments.Fetcher.blank(id='1', name='小明', avatar='头', text='好[笑]吧', emotes={'[笑]': '笑'}, pics=[])
        r = comments.Result(meta={'title': '标题', 'owner': '', 'url': '', 'cover': '封'}, comments=[c], options=comments.Options(), media={'头': '头像/1.webp', '笑': '表情/1.webp', '封': '图片/1.webp'})
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), '评论.html')
        comments.write_html(r, path)
        with open(path, encoding='utf-8') as f:
            page = f.read()
        js = r'''
          globalThis.Node = class {
            constructor(tag) { Object.assign(this, {tag, kids: [], on: {}, style: {setProperty() {}}, classList: {add() {}, remove() {}, toggle() {}}}); }
            append(...a) { for (const k of a) { if (k instanceof Node) k.box = this; this.kids.push(k); } }
            replaceWith(k) { this.box.kids.splice(this.box.kids.indexOf(this), 1, k); }
            remove() { this.box.kids.splice(this.box.kids.indexOf(this), 1); }
            addEventListener(k, f) { this.on[k] = f; }
            setAttribute(k, v) { this[k] = v; }
            removeAttribute() {}
            querySelector() { return new Node(); }
            getBoundingClientRect() { return {top: 9999}; }
            get lastChild() { return new Node(); }
            get childNodes() { return this.kids; }
            get textContent() { return this.kids.map(k => k instanceof Node ? k.textContent : k).join(''); }
            set textContent(t) { this.kids = [t]; }
          };
          const ids = {}, at = id => ids[id] = ids[id] || new Node(id);
          at('data').textContent = DATA;
          Object.assign(globalThis, {window: globalThis, location: {}, innerHeight: 800, addEventListener() {}, requestAnimationFrame() {}, getComputedStyle: () => ({}),
            document: {getElementById: at, querySelector: () => new Node(), querySelectorAll: () => [], createElement: tag => new Node(tag), createDocumentFragment: () => new Node(), documentElement: new Node()}});
          SCRIPT
          const pics = n => n instanceof Node ? n.tag === 'img' ? [n] : n.kids.flatMap(pics) : [];
          const all = () => [...pics(at('top')), ...pics(at('list'))], had = all().map(n => n.src);
          all().forEach(n => n.on.error && n.on.error.call(n));
          console.log(JSON.stringify([had, all().map(n => n.src), at('list').textContent]));'''
        js = js.replace('DATA', json.dumps(re.search('id="data">(.+?)</script>', page)[1])).replace('SCRIPT', re.findall('<script>(.+?)</script>', page, re.S)[-1])
        got = subprocess.run([PROGRAMS['node'], '-'], input=js, capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(got.returncode, 0, got.stderr[-600:])
        had, left, text = json.loads(got.stdout)
        self.assertEqual((sorted(had), left), (sorted(r.media.values()), []))
        self.assertRegex(text, '^小.*好\\[笑\\]吧')

    def test_scroll(self):
        """没有显示出来的网页组件，慢慢滚是不会动的（2026-12-22 红米上试出来的）：要直接跳过去"""
        phone = _Phone(_Tab.page(_dy(1)))
        r = self.run_phone(phone, [_cookie('sessionid')])
        self.assertEqual((len(phone.scrolls), r.n_main), (4, 1))
        self.assertRegex(r.stopped, '没有继续给')
        for js in phone.scrolls:
            self.assertIn("behavior: 'instant'", js)
            self.assertNotIn('smooth', js)
            self.assertTrue(js.endswith('(400)'))
        with self.assertRaisesRegex(comments.CommentError, '人机验证'):
            self.run_phone(_Phone(captcha=True))
        with self.assertRaisesRegex(comments.CommentError, '网站登录信息'):        # 说的是手机上登录的地方
            self.run_phone(_Phone())
        phone = _Phone(opens=False)
        with self.assertRaisesRegex(comments.CommentError, 'WebView'):
            self.run_phone(phone)
        self.assertEqual(phone.asked, 0)

    def test_login(self):
        """软件里存的登录交给网页组件：表示登录的那条排最前，别的网站的、没有名字的不给；没登录就什么都不给"""
        rows = [_cookie('a', 'x=y'), _cookie('b', domain='www.douyin.com', secure=False, expires=1700000060), _cookie('abc', None), _cookie('c', ''),
                _cookie('d', domain='.example.com'), _cookie('__ac_nonce', 'old'), _cookie('msToken', 'old'),        # 后两样网站随时换新的
                _cookie('sessionid', 's', _rest={'HttpOnly': None})]
        phone = _Phone(_Tab.page(_dy(1), more=0))
        self.run_phone(phone, rows)
        self.assertEqual(phone.opened[1].split('\n'), ['sessionid=s; Path=/; Domain=.douyin.com; Secure; HttpOnly', 'a=x=y; Path=/; Domain=.douyin.com; Secure',
                                                       'b=1; Path=/; Max-Age=60'])
        phone = _Phone(_Tab.page(_dy(1), more=0))
        self.run_phone(phone, rows[:-1])
        self.assertEqual(phone.opened[1], '')

    def test_pictures(self):
        """苹果手机拍的图（HEIC）交给手机自己转；转不了的说一声少了几张"""
        from app import douyin_comments as dc, douyin_posts
        phone = _Phone()

        def to_jpeg(src, dest, width):
            with open(src, 'rb') as f:
                phone.asked = f.read(), width
            if phone.asked[0] == b'bad':
                return False
            with open(dest, 'wb') as f:
                f.write(b'jpg')
            return True
        phone.toJpeg = to_jpeg
        with mock.patch.object(douyin_posts, 'phone', phone):
            self.assertEqual((dc._to_jpg(b'heic', 1080), phone.asked), (b'jpg', (b'heic', 1080)))
            with self.assertRaises(OSError):
                dc._to_jpg(b'bad')

    @needs_program('node')
    def test_scripts_in_the_page(self):
        """放进网页里的脚本：网页自己请求到的评论抄一份，网页照样拿到它要的；取走一份、确认了才扔"""
        from app import douyin_comments as dc
        js = 'const list = "https://www-hj.douyin.com%s?cursor=";' % dc._LIST + r'''
          globalThis.window = globalThis; globalThis.top = globalThis; globalThis.self = globalThis;
          globalThis.location = {href: 'https://www.douyin.com/video/812'};
          let sent = 0;
          globalThis.XMLHttpRequest = class { addEventListener(_, f) { this.f = f }
            send(...a) { sent++; this.args = a; this.f(); return 'sent' } };
          globalThis.fetch = async url => { if (url === 'bad') throw Error('x'); return new Response('{"f":1}', {status: 201}) };
          const real = Response.prototype; Object.defineProperty(real, 'url', {get() { return list + 'f' }});
          OBSERVE; OBSERVE;
          const xhr = (url, kind, body) => { const x = new XMLHttpRequest(); Object.assign(x, {responseURL: url, status: 200, responseType: kind, responseText: body, response: body}); return x.send('a', 1) };
          (async () => {
            const out = [xhr(list + 1, '', 'one'), xhr('https://www.douyin.com/aweme/v1/web/other/', '', 'no'), xhr('https://evil.example/aweme/v1/web/comment/list/', '', 'no'),
              xhr('', '', 'no'), xhr(list + 2, 'json', {a: 1}), xhr(list + 3, 'blob', {}), sent];
            out.push((await (await fetch('x')).text()), await fetch('bad').catch(e => e.message));
            await new Promise(r => setTimeout(r, 20));
            let got = '';
            for (let i = 0; i < 7; i++) { const s = eval(TAKE.replace('%s', JSON.stringify(i === 1 ? '' : got))); out.push(s && JSON.parse(s).slice(1)); if (s) got = JSON.parse(s)[0] }
            console.log(JSON.stringify(out));
          })();'''.replace('OBSERVE', dc.OBSERVE.replace('__WATCH__', json.dumps(dc._WATCH))).replace('TAKE', json.dumps(dc.TAKE))
        r = subprocess.run([PROGRAMS['node'], '-e', js], capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr[-600:])
        url = 'https://www-hj.douyin.com' + dc._LIST + '?cursor='
        self.assertEqual(json.loads(r.stdout), ['sent'] * 6 + [6, '{"f":1}', 'x', [url + '1', 200, 'one'], [url + '1', 200, 'one'], [url + '2', 200, '{"a":1}'],
                                                                [url + '3', 200, None], [url + 'f', 201, '{"f":1}'], '', ''])


class PostsTabTest(unittest.TestCase):
    """后台网页（抖音主页、评论）：假的浏览器连接，不开浏览器"""

    def tab(self, cookies=(), watch=('/comment/list/',), body=None):
        from app import webpage
        sent, handlers = [], {}

        def call(method, params=None, session=None, timeout=15):
            sent.append((method, params))
            if method == 'Storage.setCookies' and any(c['name'].startswith('__Host-') and 'domain' in c for c in params['cookies']):
                raise webpage.browser.BrowserError(f'{method}: Invalid cookie fields')
            if method == 'Network.getResponseBody':
                if body is None:
                    raise webpage.browser.BrowserError('没了')
                return body
            return {'browserContextId': 'c', 'targetId': 't', 'sessionId': 's'}
        cdp = SimpleNamespace(call=call, on=handlers.__setitem__, off=lambda name, fn: handlers.pop(name, None), closed=False)
        with mock.patch.object(webpage, '_get', lambda: SimpleNamespace(cdp=cdp)):
            tab = webpage.PostsTab('https://www.douyin.com/video/812', cookies, watch=watch)
        self.addCleanup(webpage._posts.discard, tab.context)
        return tab, sent, handlers

    def test_cookie_without_name(self):
        """#70：没有名字的 Cookie（网站只写了内容）。存下来再读是 name=内容、value=None，照样交给浏览器的话整批都会被退回"""
        _, sent, _ = self.tab([_cookie('a'), _cookie('abc', None), _cookie('', 'def'), _cookie('', ''), _cookie('b', ''), _cookie('no', '1', '.example.com')])
        rows = next(p['cookies'] for m, p in sent if m == 'Storage.setCookies')
        self.assertEqual([(c['name'], c['value']) for c in rows], [('a', '1'), ('', 'abc'), ('', 'def'), ('b', '')])
        _, sent, _ = self.tab([])
        self.assertNotIn('Storage.setCookies', [m for m, _ in sent])

    def test_one_bad_cookie(self):
        """有一条不合规矩，浏览器会把整批都退回来：改成一条一条放，只少那一条"""
        _, sent, _ = self.tab([_cookie('a'), _cookie('__Host-坏'), _cookie('b')])
        rows = [[c['name'] for c in p['cookies']] for m, p in sent if m == 'Storage.setCookies']
        self.assertEqual(rows, [['a', '__Host-坏', 'b'], ['a'], ['__Host-坏'], ['b']])
        self.assertEqual(sent[-1][0], 'Page.navigate')

    def test_watch(self):
        """只收想看的接口，翻页前那个空的探路请求（Preflight）不算；内容没留住是 None，不能当成空白"""
        def feed(tab, on, rid, url, kind='XHR', session='s'):
            on['Network.responseReceived']({'requestId': rid, 'type': kind, 'response': {'url': url, 'status': 200}}, session)
            on['Network.loadingFinished']({'requestId': rid}, session)
        url = 'https://www-hj.douyin.com/aweme/v1/web/comment/list/?cursor=10'
        text = {'body': base64.b64encode('内容'.encode()).decode(), 'base64Encoded': True}
        for body, want in ((text, '内容'), ({'body': 'x'}, 'x'), (None, None)):
            tab, _, on = self.tab(body=body)
            feed(tab, on, '1', url, 'Preflight')
            feed(tab, on, '2', 'https://www.douyin.com/aweme/v1/web/user/?a=/comment/list/')
            feed(tab, on, '3', url, session='别的网页')
            feed(tab, on, '4', url, 'Fetch')
            self.assertEqual(tab.next(0), (url, 200, want))
            self.assertIsNone(tab.next(0))
            tab.closePosts('')
            self.assertEqual(on, {})

    def test_browser_gone(self):
        from app import browser
        tab, _, _ = self.tab()
        tab.cdp.closed = True
        with self.assertRaises(browser.BrowserError):
            tab.next(0)
