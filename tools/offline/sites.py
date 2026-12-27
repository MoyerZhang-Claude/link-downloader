"""链接、各网站和合集。"""
import io
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from testkit import needs, needs_program, BRIDGE, PROGRAMS
from app import core
from .support import _Server, core_settings
from . import _TMP


class ExtractUrlsTest(unittest.TestCase):
    def test_parentheses(self):
        cases = {
            '看 https://example.com/wiki/movie_(cut) 不错': 'https://example.com/wiki/movie_(cut)',
            '(见 https://a.com/x)。': 'https://a.com/x',
            'https://a.com/x).': 'https://a.com/x',
            'https://a.com/movie_(cut)).': 'https://a.com/movie_(cut)',
            '链接：https://www.bilibili.com/video/BV1xx411c7mD?p=2!': 'https://www.bilibili.com/video/BV1xx411c7mD?p=2',
            '看[https://b23.tv/abc](https://b23.tv/abc)。': 'https://b23.tv/abc',           # 从 AI 的对话里复制的
            '[2024] https://a.com/x[1](2)': 'https://a.com/x[1',
        }
        for text, want in cases.items():
            self.assertEqual(core.extract_urls(text), [want], text)

    def test_bare_bv_id(self):
        """单独复制的 BV 号补成 B站 视频链接；链接里的 BV 号、长串里碰巧的一截不算"""
        v = 'https://www.bilibili.com/video/BV1xx411c7mD'
        cases = {
            'BV1xx411c7mD': [v],
            '【毛骨悚然】BV1xx411c7mD，好看': [v],
            '看这个 BV1xx411c7mD 和 https://b23.tv/abc': [v, 'https://b23.tv/abc'],
            'https://www.bilibili.com/video/BV1xx411c7mD?p=2 BV1xx411c7mD': [v + '?p=2'],
            'BV1xx411c7mD BV1xx411c7mD': [v],
            'xBV1xx411c7mD': [],                 # 前面紧挨着字母
            'BV1xx411c7mDx': [],                 # 太长
            'bv1xx411c7mD': [],                  # 小写开头不是 BV 号
            'BV2xx411c7mD': [],                  # 不是 BV1 开头
        }
        for text, want in cases.items():
            self.assertEqual(core.extract_urls(text), want, text)


class UnwrapLinksTest(unittest.TestCase):
    """迅雷链接、只有特征码的磁力，先还原成普通链接"""
    H = '08ada5a7a6183aae1e09d831df6748d566095a10'

    @staticmethod
    def thunder(s, enc='utf-8'):
        import base64
        return 'thunder://' + base64.b64encode(b'AA' + s.encode(enc) + b'ZZ').decode()

    def test_wrapped(self):
        self.assertEqual(core.unwrap_links('下载 ' + self.thunder('magnet:?xt=urn:btih:' + self.H)).strip(),
                         '下载  magnet:?xt=urn:btih:' + self.H)
        self.assertEqual(core.extract_urls(core.unwrap_links(self.thunder('http://a.com/电影 第1集.mp4', 'gbk'))),
                         ['http://a.com/%E7%94%B5%E5%BD%B1%20%E7%AC%AC1%E9%9B%86.mp4'])
        for bad in ('thunder://abcd', 'thunder://不是'):
            self.assertEqual(core.unwrap_links(bad), bad)

    def test_bare_hash(self):
        full = 'magnet:?xt=urn:btih:' + self.H
        for s in (self.H, f'  {self.H} ', f'特征码：{self.H}', f'magnet：？xt=urn:btih:{self.H}', f'urn:btih:{self.H}'):
            self.assertEqual(core.unwrap_links(s).strip(), full, s)
        self.assertEqual(core.unwrap_links('BCW2LJ5GDA5K4HQJ3AY56Z2I2VTASWQQ'), 'magnet:?xt=urn:btih:BCW2LJ5GDA5K4HQJ3AY56Z2I2VTASWQQ')
        # 不是磁力的：句子里的提交号、网址里的、普通英文；自动看剪贴板时连单独的 40 位也不认
        for s in (f'见提交 {self.H} 的改动', f'https://github.com/a/b/commit/{self.H}', 'abcdefghijklmnopqrstuvwxyzabcdef',
                  full + '&dn=Sintel&tr=udp%3A%2F%2Fa.org%3A6969', 'https://pan.baidu.com/s/1QwErTyUiOpAsDfGhJkLzX?pwd=ab12'):
            self.assertEqual(core.unwrap_links(s), s)
        self.assertEqual(core.unwrap_links(self.H, bare=False), self.H)

    def test_unsupported(self):
        self.assertIn('ed2k', core.no_link_reason('ed2k://|file|a.avi|1|' + self.H[:32] + '|/'))
        self.assertIn('FTP', core.no_link_reason(self.thunder('ftp://a:b@c.com/x.rmvb')))
        self.assertEqual(core.no_link_reason('随便一句话'), '')


@needs('yt_dlp')
class DouyinLiveTest(unittest.TestCase):
    """抖音图文：网页版源码里找出实况图，和分享接口给的图片按编号对上"""
    PAGE = ('<script>self.__pace_f.push([1,"7:[{\\"awemeId\\":\\"123\\",\\"images\\":[{\\"uri\\":\\"p/a\\",\\"video\\":null},")])</script>'
            '<script>self.__pace_f.push([1,"{\\"uri\\":\\"p/b\\",\\"video\\":{\\"uri\\":\\"v0200fg\\",\\"duration\\":2900,'
            '\\"playAddr\\":[{\\"src\\":\\"https://v26-web.douyinvod.com/x\\"}]}}]}]"])</script>')

    def test_find_and_merge(self):
        page = self.PAGE.replace('")])', '"])')
        ex = core.yt().extractors
        self.assertEqual(ex.douyin_lives(page), {'p/b': {'video_id': 'v0200fg', 'duration': 2.9, 'url': 'https://v26-web.douyinvod.com/x'}})
        self.assertEqual(ex.douyin_lives(None), {})
        images = [{'uri': u, 'url_list': [f'https://p.com/{u}.jpeg'], 'width': 100, 'height': 50} for u in ('p/a', 'p/b')]
        asked = []

        def fetch(url, marks):
            asked.append((url, all(m in page for m in marks)))
            return page
        with core.new_ydl({'quiet': True}) as ydl:
            ie = ex.DouyinShareIE(ydl)
            with mock.patch.object(ex, 'page_fetch', fetch), mock.patch.object(ex, '_page_fails', 0):
                got = ie._images('123', images)
        self.assertEqual(asked, [('https://www.douyin.com/note/123', True)])
        self.assertEqual([bool(i.get('live')) for i in got], [False, True])
        info = ex.gallery_info({'id': '123', 'title': 'x'}, got)
        self.assertIn('1 段实况', core.gallery_summary(info))
        for pref, ratio in (('compat', '1080p'), ('best', 'default')):      # 看重兼容用 H.264，否则用原片；另一种做备用
            urls = core.gallery_files(info, True, None, pref)[2][1]
            self.assertTrue(urls[0].endswith('ratio=' + ratio) and 'video_id=v0200fg' in urls[0], urls)
            self.assertEqual(len(urls), 3)

    def test_give_up(self):
        """拿不到网页：照常只有图片；连着两次就歇半小时再试（软件可能在托盘里开好几天，不能一直不试）"""
        ex, n = core.yt().extractors, []
        images = [{'uri': 'p/a', 'url_list': ['https://p.com/a.jpeg']}]

        def fetch(url, marks):
            n.append(1)
            raise RuntimeError('浏览器打不开')
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ex, 'page_fetch', fetch), mock.patch.object(ex, '_page_fails', 0), \
                mock.patch.object(ex, '_page_again', 0.0):
            ie = ex.DouyinShareIE(ydl)
            for _ in range(4):
                self.assertEqual(len(ie._images('123', images)), 1)
            self.assertEqual(len(n), 2)
            ex._page_again -= 1801
            ie._images('123', images)
            self.assertEqual(len(n), 3)


@needs('yt_dlp')
class DouyinEmptyPageTest(unittest.TestCase):
    """抖音分享页：常常先给几个没有数据的空页面，要多试几次；真的没有时说实话"""
    EMPTY = '<script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":{"isSpider":false}}}</script>'
    DATA = '<script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":{"videoInfoRes":%s}}}</script>'
    pace = None

    def fetch(self, pages):
        ex, asked = core.yt().extractors, []

        def page(_self, url, *a, **k):
            asked.append(url)
            return pages[min(len(asked), len(pages)) - 1]
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ex.DouyinShareIE, '_download_webpage', page), mock.patch.object(ex.time, 'sleep'), \
                mock.patch.object(ex, '_douyin_visitor', {}), mock.patch.object(ex, '_douyin_pace', self.pace or ex._Pace(20, 4)):
            try:
                return ex.DouyinShareIE(ydl)._fetch_item('123'), len(asked)
            except Exception as e:  # noqa: BLE001
                return core.friendly_error(e)[0], len(asked)

    def test_retry(self):
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'
        self.assertEqual(self.fetch([self.EMPTY] * 5 + [good]), ({'aweme_id': '123'}, 6))
        msg, n = self.fetch([self.EMPTY])
        self.assertEqual(n, 8)
        self.assertIn('没有给出作品数据', msg)
        self.assertNotIn('已删除', msg)
        # 抖音明确说了没有这个作品：马上停，说原因
        self.assertEqual(self.fetch([self.EMPTY, self.DATA % '{"item_list":[],"filter_list":[{"detail_msg":"因作品权限或已被删除，无法观看"}]}']),
                         ('抖音未返回作品数据：因作品权限或已被删除，无法观看', 2))
        # 要求输验证码：马上停，别再请求
        msg, n = self.fetch(['<html><head><title>验证码中间页</title>'])
        self.assertEqual(n, 1)
        self.assertIn('人机验证', msg)

    def test_keep_visitor_id(self):
        """抖音第一次只发访客编号、不给数据：留着它，以后的作品（每次都是新的会话）请求一次就有"""
        ex, sent = core.yt().extractors, []
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'

        def page(ie, url, *a, **k):
            got = ie._get_cookies(url).get('ttwid')
            sent.append(got.value if got else '')
            ie._set_cookie('.iesdouyin.com', 'ttwid', got.value if got else '1%7Cabc%3D')
            return good if got else self.EMPTY
        with mock.patch.object(ex.DouyinShareIE, '_download_webpage', page), mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)), \
                mock.patch.object(ex, '_douyin_visitor', {}):
            for _ in range(3):
                with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
                    self.assertEqual(ex.DouyinShareIE(ydl)._fetch_item('123'), {'aweme_id': '123'})
        self.assertEqual(sent, ['', '1%7Cabc%3D', '1%7Cabc%3D', '1%7Cabc%3D'])

    def test_stale_visitor_id(self):
        """留着的访客编号失效了（带着它一直没有数据）：自己换一个新的，不能一直解析不了"""
        ex, sent = core.yt().extractors, []
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'

        def page(ie, url, *a, **k):
            got = ie._get_cookies(url).get('ttwid')
            sent.append(got.value if got else '')
            if not got:
                ie._set_cookie('.iesdouyin.com', 'ttwid', 'new')
            return good if got and got.value == 'new' else self.EMPTY
        with mock.patch.object(ex.DouyinShareIE, '_download_webpage', page), mock.patch.object(ex.time, 'sleep'), \
                mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)), mock.patch.object(ex, '_douyin_visitor', {'ttwid': 'old'}), \
                core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            self.assertEqual(ex.DouyinShareIE(ydl)._fetch_item('123'), {'aweme_id': '123'})
            self.assertEqual(ex._douyin_visitor, {'ttwid': 'new'})
        self.assertEqual(sent, ['old'] * 4 + ['', 'new'])

    def test_short_link(self):
        """短链接转过去的那一页就有数据：不再请求第二次；不是作品的链接说清楚"""
        ex, asked = core.yt().extractors, []
        good = self.DATA % '{"item_list":[{"aweme_id":"123","desc":"标题","images":[{"uri":"a","url_list":["https://p.com/a.jpeg"]}]}]}'
        to = {'a': ('https://www.iesdouyin.com/share/note/123/?region=CN', good), 'b': ('https://www.iesdouyin.com/share/video/123/', self.EMPTY),
              'c': ('https://www.iesdouyin.com/share/user/MS4wLj', '<html></html>'),
              'd': ('https://www.iesdouyin.com/share/mix/detail/77/', '<html></html>'),
              'e': ('https://www.douyin.com/', '<html></html>'), 'f': ('https://www.douyin.com/article/7', '<html></html>')}

        def opened(_ie, url, *a, **k):
            asked.append(url)
            return to[url[-1]][1], types.SimpleNamespace(url=to[url[-1]][0])

        def again(_ie, url, *a, **k):
            asked.append(url)
            return good
        with mock.patch.object(ex.DouyinShareIE, '_download_webpage_handle', opened), mock.patch.object(ex.DouyinShareIE, '_download_webpage', again), \
                mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)), mock.patch.object(ex, '_douyin_visitor', {}), mock.patch.object(ex, 'page_fetch', None), \
                core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            ie = ex.DouyinShareIE(ydl)
            self.assertEqual(ie._real_extract('https://v.douyin.com/a')['id'], '123')
            self.assertEqual(len(asked), 1)
            self.assertEqual(ie._real_extract('https://v.douyin.com/b')['title'], '标题')
            self.assertEqual(len(asked), 3)
            self.assertEqual(ie._real_extract('https://v.douyin.com/c')['ie_key'], 'DouyinUser')
            self.assertEqual(ie._real_extract('https://v.douyin.com/d')['ie_key'], 'DouyinMix')
            for code, word in (('e', '分享链接打不开'), ('f', '不是作品')):         # 失效的转到首页
                with self.assertRaisesRegex(Exception, word):
                    ie._real_extract('https://v.douyin.com/' + code)

    def test_selected_work(self):
        from app import explain
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        ex = core.yt().extractors
        author = 'https://www.douyin.com/user/example'
        video = 'https://www.douyin.com/video/123'
        link = 'https://v.douyin.com/demo/'
        wrong = dict(aweme_id='111', desc='其他作品')
        target = dict(aweme_id='123', desc='目标作品')
        body = self.DATA % json.dumps(dict(item_list=[wrong, target]))
        self.assertEqual(explain.page_kind(author), '')
        self.assertFalse(ex.DouyinShareIE.suitable(author))
        self.assertFalse(ex.DouyinShareIE.suitable(author + '?aweme_id=123wrong'))
        self.assertIsNone(ex.DouyinShareIE.work_id(link + '?from=/video/111'))
        self.assertEqual(ex.DouyinShareIE.work_id(author + '?from=/video/111&modal_id=123'), '123')
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ex, '_douyin_items', {}), mock.patch.object(ex, '_douyin_visitor', {}), \
                mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)), mock.patch.object(b, '_core', core):
            ie = ex.DouyinShareIE(ydl)
            ie._extract_formats = lambda aid, _: [{'format_id': aid}]
            ie._download_webpage = mock.Mock(return_value=body)
            for url in [video, author + '?tab=post&modal_id=123', author + '?aweme_id=123',
                        'https://m.douyin.com/user/example?modal_id=123']:
                with self.subTest(url=url):
                    self.assertEqual(explain.page_kind(url), '')
                    self.assertTrue(ie.suitable(url))
                    text = f'复制打开抖音，看看这条作品 {url} 。'
                    self.assertEqual(core.extract_urls(text), [url])
                    self.assertEqual(json.loads(b.extract_urls(text)), [url])
                    ie._download_webpage_handle = mock.Mock(return_value=(body, types.SimpleNamespace(url=url)))
                    for entry in (url, link):
                        info = ie._real_extract(entry)
                        self.assertEqual((info['id'], info['title'], info['webpage_url']), ('123', '目标作品', video))
            with self.subTest('返回了其他视频'):
                only_other = self.DATA % json.dumps(dict(item_list=[wrong]))
                with self.assertRaisesRegex(ex.ExtractorError, '作品编号'):
                    ie._fetch_item('123', only_other)
            for landing in (author, 'https://www.iesdouyin.com/share/playlet/detail/99/'):
                ie._download_webpage_handle = mock.Mock(return_value=(body, types.SimpleNamespace(url=landing)))
                if landing == author:
                    self.assertEqual(ie._real_extract(link)['ie_key'], 'DouyinUser')
                else:
                    self.assertEqual(ie._real_extract(link)['ie_key'], 'DouyinMix')

    def test_pace(self):
        """请求分享页：先放行一批，之后隔几秒一个；碰到验证页以后一阵子里不再请求"""
        ex = core.yt().extractors
        now, slept = [1000.0], []

        def sleep(sec):
            slept.append(round(sec, 3))
            now[0] += sec
        with mock.patch.object(ex.time, 'monotonic', lambda: now[0]), mock.patch.object(ex.time, 'sleep', sleep):
            pace = ex._Pace(5, 4)
            for _ in range(8):
                pace.wait()
            self.assertEqual(slept, [4, 4, 4])
            now[0] += 12                        # 歇了一会儿：攒下几次，又能连着来
            for _ in range(4):
                pace.wait()
            self.assertEqual(slept, [4, 4, 4, 4])
        self.pace = ex._Pace(20, 4)
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'
        self.assertEqual(self.fetch(['<title>验证码中间页</title>'])[1], 1)
        msg, n = self.fetch([good])
        self.assertEqual(n, 0)
        self.assertIn('人机验证', msg)
        self.pace.blocked -= ex._Pace.REST
        self.assertEqual(self.fetch([good])[1], 1)

    def test_queue(self):
        """抖音单独排队，别的网站不用等；卡片移除了就不解析；没料到的错误也要有结果"""
        ex = core.yt().extractors
        now, sharp = time.time(), {'width': 2160, 'height': 3840}
        with mock.patch.dict(ex._douyin_items, {'7': (now, {'aweme_id': '7', 'video': {'width': 1080, 'height': 1920}}), '8': (now, {'aweme_id': '8', 'video': sharp}),
                                                '9': (now, {'aweme_id': '9', 'video': sharp, 'images': [{}]})}, clear=True):
            # 合集里数据已经有了的不用排；原片比 1080p 清楚的还要一个一个去看作品的网页，也得排，不然别的网站跟着等
            for fetch, want in ((None, [False, False, False]), (lambda *a: None, [False, True, False])):
                with mock.patch.object(ex, 'page_fetch', fetch):
                    self.assertEqual([core.needs_queue(f'https://www.douyin.com/video/{n}') for n in (7, 8, 9)], want)
            self.assertEqual([core.needs_queue(u) for u in (
                'https://v.douyin.com/AbCdEfGhIjK/', 'https://www.douyin.com/video/123', 'https://www.douyin.com/user/a?modal_id=123',
                'https://www.douyin.com/video/7', 'https://www.douyin.com/collection/123', 'https://www.bilibili.com/video/BV1GJ411x7h7')],
                [True, True, True, False, False, False])
        hold, seen, done = threading.Event(), [], threading.Semaphore(0)

        def run(_self, url, on_result, on_error, *a):
            seen.append(url)
            if 'douyin' in url:
                hold.wait(10)
            if 'bad' in url:
                raise ValueError('没料到')
            on_result(url, None)
        parser, errors, texts, gone = core.Parser(core_settings, lambda *a: None), [], [], set()

        def add(url):
            parser.submit(url, lambda *a: done.release(), lambda u, msg, raw: (errors.append((u, msg)), done.release()),
                          on_status=lambda u, t: texts.append((u[-1], t)), wanted=lambda: url not in gone)
        with mock.patch.object(core.Parser, '_run', run):
            dy = [f'https://www.douyin.com/video/{i}' for i in range(1, 7)]
            for u in dy + ['https://a.com/1', 'https://a.com/bad']:
                add(u)
            self.assertTrue(done.acquire(timeout=5) and done.acquire(timeout=5))        # 抖音还卡着，别的已经好了
            self.assertEqual([u for u, _ in errors], ['https://a.com/bad'])
            gone.update(dy[3:])
            hold.set()
            for _ in range(3):
                self.assertTrue(done.acquire(timeout=5))
            parser.slow.shutdown()
        self.assertEqual([u for u in seen if 'douyin' in u], dy[:3])
        self.assertEqual([t for k, t in texts if k == '1' and t != ''], ['排队中（抖音不能解析得太快）'])
        self.assertEqual(texts[-1], ('3', ''))

    def test_known_items(self):
        """合集列表里已经有视频的全部信息：公开免费的直接用，不再请求分享页"""
        ex = core.yt().extractors

        def item(aid, **kw):
            return {'aweme_id': aid, 'desc': '第一集', 'author': {'nickname': '作者', 'avatar': 'x' * 9999}, 'statistics': {'digg_count': 5},
                    'series_paid_info': {'series_paid_status': 0, 'item_price': 0}, 'status': {'is_delete': False, 'private_status': 0},
                    'video': {'play_addr': {'uri': 'v0200', 'url_list': []}, 'width': 1440, 'height': 1080, 'bit_rate': ['x'] * 99}, **kw}
        with mock.patch.dict(ex._douyin_items, clear=True):
            for a in (item('1'), item('2', series_paid_info={'series_paid_status': 1, 'item_price': 990}), item('3', status={'private_status': 1}),
                      item('4', is_charge_series=1), item('5', video={'vid': 'v2800'}), item('6', video={}, images=[{'uri': 'p/a', 'url_list': ['https://p/a.jpeg']}])):
                ex._keep_douyin_item(a)
            self.assertEqual(sorted(ex._douyin_items), ['1', '6'])
            self.assertLess(len(json.dumps(ex._douyin_items['1'][1])), 600)
            with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                    mock.patch.object(ex.DouyinShareIE, '_download_webpage', side_effect=AssertionError('不该请求分享页')):
                got = ex.DouyinShareIE(ydl)._fetch_item('1')
                self.assertEqual((got['author'], got['video']['play_addr']['uri']), ({'nickname': '作者'}, 'v0200'))
                with mock.patch.object(ex.time, 'time', return_value=time.time() + 7 * 3600), self.assertRaises(AssertionError):
                    ex.DouyinShareIE(ydl)._fetch_item('1')          # 放太久：图片地址可能过期了，重新去取

    def test_mp4_info_range(self):
        """画面信息不在文件开头 64 KB 里时，还要取哪一段"""
        rng = core.yt().extractors.mp4_info_range

        def box(kind, n, size=None):
            return struct.pack('>I4s', size or n, kind) + b'\0' * (n - 8)
        ftyp = box(b'ftyp', 32)
        self.assertEqual(rng(ftyp + box(b'moov', 65536 - 32, 209951), 20644366), (65536, 209982))      # 声音的表很长
        self.assertEqual(rng(ftyp + box(b'free', 8) + box(b'mdat', 1000, 5000), 9040), (5040, 9039))      # moov 在最后
        self.assertIsNone(rng(ftyp + box(b'moov', 500) + box(b'mdat', 100, 5000), 9999))
        self.assertIsNone(rng(ftyp + box(b'mdat', 100, 5000), 5032))        # 后面没有了
        self.assertIsNone(rng(b'\0' * 64, 1000))
        self.assertIsNone(rng(b'', None))

    def test_cover(self):
        """封面取最好的一张：作者传的原图 > 没裁过的截图 > 裁成 300×400 的；会动的不要"""
        pick = core.yt().extractors.DouyinShareIE._cover
        img = lambda uri, url: {'uri': uri, 'url_list': [url]}        # noqa: E731
        small, big, moving, shot = 'https://p/a~c5_300x400.jpeg', 'https://p/obj/a', 'https://p/obj/m', 'https://p/o~tplv-dy-360p.jpeg'
        self.assertEqual(pick({'cover': img('a', small), 'dynamic_cover': img('a', big), 'origin_cover': img('o', shot)}), big)
        self.assertEqual(pick({'cover': img('a', small), 'dynamic_cover': img('m', moving), 'origin_cover': img('o', shot)}), shot)
        self.assertEqual(pick({'cover': img('a', 'https://p/a~540.webp'), 'dynamic_cover': img('m', moving), 'origin_cover': img('o', shot)}), 'https://p/a~540.webp')
        self.assertEqual(pick({'cover': img('a', small)}), small)
        self.assertEqual(pick({'origin_cover': img('o', shot)}), shot)
        self.assertIsNone(pick({}))

    def test_batch_probe_recovers_original(self):
        import io
        ex = core.yt().extractors
        ie = ex.DouyinShareIE(mock.Mock(params={}))
        made = []
        source = dict(width=3840, height=2160, play_addr={'uri': 'v'})
        frames = [b'<html>not media</html>', b'', b'good']

        class Reply(io.BytesIO):
            status = 206
            url = 'https://media.invalid/orig.mp4'
            headers = {'Content-Range': 'bytes 0-65535/300000'}
            limited = False

            def read(self, count=-1):
                self.limited = 0 < count <= 65536
                return super().read(count)

        def request(req, *args, **kw):
            if 'ratio=default' in req.url:
                data = frames.pop(0)
            elif '1080p' in req.url:
                data = b'low'
            else:
                return False
            r = Reply((b'\0\0\0\x18ftypisom' + data).ljust(65536, b' ') if data in (b'good', b'low') else data)
            made.append(r)
            return r

        with mock.patch.object(ie, '_request_webpage', request), mock.patch.object(ex, 'probe_mp4_header',
                lambda data: (3840, 2160, 'h265') if b'good' in data else (1920, 1080, 'h264')):
            got = ie._extract_formats('1', source)
        self.assertEqual([(f['format_id'], f['height']) for f in got], [('1080p', 1080), ('original', 2160)])
        self.assertTrue(all(r.closed and r.limited for r in made))
        self.assertEqual(got[-1]['vd_verified_url'], Reply.url)

    def test_original_reply_is_a_lower_rendition(self):
        import io
        ex = core.yt().extractors
        ie = ex.DouyinShareIE(mock.Mock(params={}))
        def request(req, *args, **kw):
            if 'ratio=default' not in req.url:
                return False
            resp = io.BytesIO(b'0000ftyp' + answers.pop(0))
            resp.status, resp.headers, resp.url = 200, {'Content-Length': '10'}, 'https://media.invalid/file'
            return resp
        source = dict(width=3840, height=2160, play_addr={'uri': 'v'})
        with mock.patch.object(ie, '_request_webpage', request), mock.patch.object(ex, 'probe_mp4_header',
                lambda data: (3840, 2160, 'h265') if data.endswith(b'hi') else (1920, 1080, 'h264')):
            answers = [b'lo', b'hi']
            f, = ie._extract_formats('1', source)
            self.assertEqual(f['height'], 2160)
            answers = [b'lo', b'lo']
            f, = ie._extract_formats('1', source)
            self.assertEqual(f['height'], 1080)
            self.assertFalse(f['format_note'])
            self.assertIn('原画未确认', core.build_options({'formats': [f]})[0].label)


    def test_default_does_not_keep_wrong_address(self):
        ex = core.yt().extractors
        ie = ex.DouyinShareIE()
        ie._probe = lambda aid, url, ratio, side: (8, b'x', None) if ratio in ('1080p', 'default') else (None, b'', None)
        with mock.patch.object(ex, 'probe_mp4_header', return_value=(1920, 1080, 'h264')):
            f, = ie._extract_formats('1', dict(play_addr={'uri': 'v'}))
        self.assertIn('ratio=default', f['url'])

    def test_no_more_requests_when_blocked(self):
        ex = core.yt().extractors
        pace = ex._Pace(1, 4)
        pace.wait()
        with self.assertRaises(ex.ExtractorError):
            pace.captcha(found=True)
        with mock.patch.object(ex.time, 'sleep') as wait, self.assertRaises(ex.ExtractorError):
            pace.wait()
        wait.assert_not_called()


    def test_which_is_original(self):
        """ratio=default 比别的档都好才叫「原画」（实测有的视频给的是 720p 的省流量版）"""
        ex = core.yt().extractors
        small, mid, big = (1440, 1080, 'h264', 45 << 20), (960, 720, 'h264', 30 << 20), (1440, 1080, 'h264', 494 << 20)

        def rows(**by_ratio):
            with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                    mock.patch.object(ex.DouyinShareIE, '_probe', lambda _s, _a, _u, ratio, _side: (lambda v: (v[3], v[:3], None) if v else (None, b'', None))(by_ratio.get('r' + ratio))), \
                    mock.patch.object(ex, 'probe_mp4_header', lambda head: head):
                return [(f['format_id'], f['format_note']) for f in ex.DouyinShareIE(ydl)._extract_formats('1', {'play_addr': {'uri': 'v'}})]
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=big), [('720p', None), ('1080p', None), ('original', '原画')])
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=small), [('720p', None), ('original', '原画')])      # 同一个文件
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=(960, 720, 'h265', 15 << 20)), [('720p', None), ('1080p', None), ('default', None)])
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=(1440, 1080, 'h265', 15 << 20)), [('720p', None), ('1080p', None), ('default', None)])
        self.assertEqual(rows(rdefault=mid), [('original', '原画')])

    def test_original_is_separate(self):
        """「原画」和同分辨率的网页版各列一行"""
        fmt = {'ext': 'mp4', 'vcodec': 'h264', 'acodec': 'aac', 'width': 1440, 'height': 1080}
        info = {'duration': 230, 'extractor_key': 'DouyinShare', 'formats': [
            {**fmt, 'format_id': '720p', 'url': 'a', 'width': 960, 'height': 720, 'filesize': 32 << 20},
            {**fmt, 'format_id': '1080p', 'url': 'b', 'filesize': 43 << 20}, {**fmt, 'format_id': 'original', 'format_note': '原画', 'url': 'c', 'filesize': 494 << 20}]}
        self.assertEqual([o.format for o in core.build_options(info) if o.kind == 'video'], ['original', '1080p', '720p'])


def _gear(w, h, fps, codec, rate, kind='mp4', **kw):
    """抖音网页请求到的详情里的一档（字段照着真的写，2026-12-25）。codec：0 是 H.264，1 是 H.265，2 是 H.266"""
    name = f'{min(w, h)}-{fps}-{codec}-{rate}-{kind}'
    return {'gear_name': name, 'format': kind, 'FPS': fps, 'is_h265': codec, 'is_bytevc1': codec, 'bit_rate': rate, 'HDR_type': '', 'HDR_bit': '',
            'play_addr': {'uri': 'v', 'width': w, 'height': h, 'data_size': rate * 10, 'url_list': [
                f'https://v5.example.invalid/{name}/a?mime_type=video_mp4', f'https://v9.example.invalid/{name}/b?mime_type=video_mp4',
                f'https://www.douyin.com/aweme/v1/play/?video_id=v&file_id={name}&sign=s']}, **kw}


@needs('yt_dlp')
class DouyinDetailTest(unittest.TestCase):
    """分享页最高只给 1080p：更高的写在作品网页自己请求到的详情里"""
    GEARS = [_gear(3840, 2160, 60, 1, 4000), _gear(3840, 2160, 60, 1, 4100, 'dash'), _gear(3840, 2160, 60, 2, 4200), _gear(2560, 1440, 60, 1, 2600),
             _gear(1920, 1080, 30, 1, 1900), _gear(1920, 1080, 30, 1, 1800), _gear(1024, 576, 30, 0, 1700), _gear(1280, 720, 30, 1, 1300)]

    def setUp(self):
        from app import douyin_comments, douyin_detail
        self.ex, self.dd, self.dc = core.yt().extractors, douyin_detail, douyin_comments
        self.tabs, self.got, self.captcha, self.away = [], [], '', 0
        test, clock = self, types.SimpleNamespace(now=1000.0)

        class Tab:
            def __init__(self, url, cookies, watch):
                self.url, self.cookies, self.watch, self.closed, self.got = url, cookies, watch, 0, list(test.got)
                test.tabs.append(self)

            def next(self, timeout):
                clock.now += timeout + test.away            # away：手机切出去，整个软件被停住了几秒
                test.away = 0
                return self.got.pop(0) if self.got else None

            def readPosts(self, _key, js):
                return test.captcha

            def closePosts(self, _key):
                self.closed += 1
        self.clock = clock
        pace = self.ex._Pace(6, 4)
        pace.wait = mock.Mock()
        for p in (mock.patch.object(douyin_comments, 'open_tab', Tab), mock.patch.object(self.ex, '_douyin_pace', pace),
                  mock.patch.object(self.ex, 'page_fetch', lambda *a: None),
                  mock.patch.multiple(douyin_detail, _seen={}, _fails=0, _again=0.0, time=types.SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))):
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def detail(gears, aid='812', duration=82034, **video):
        return (f'https://www-hj.douyin.com/aweme/v1/web/aweme/detail/?aweme_id={aid}', 200,
                json.dumps({'status_code': 0, 'aweme_detail': {'aweme_id': aid, 'video': {'duration': duration, 'bit_rate': gears, **video}}}))

    def parse(self, share=((720, 'h264', 1000),), source=(3840, 2160), real=None, dead=(), want=()):
        """分享页给 share 这几档、作者传的是 source 时，解析出来的格式。real：某一档的地址里其实是什么；dead：打不开的域名；want：重新解析，原来选的是哪几档"""
        ex = self.ex
        rows, asked = dict(zip(('720p', '1080p', 'default'), share)), []

        def probe(_self, aid, url, name, side=0, **kw):
            asked.append(url)
            if 'snssdk' in url:
                side, codec, size = rows.get(name) or (0, '', 0)
                return (size, (side * 16 // 9, side, codec), None) if side else (None, b'', None)
            if any(d in url for d in dead):
                return None, b'', None
            g = next(g for g in self.GEARS if g['gear_name'] in url)
            a = g['play_addr']
            return (real or {}).get(name) or (a['data_size'], (a['width'], a['height'], 'h265' if g['is_h265'] else 'h264'), 'https://cdn.example.invalid/x')
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger(), 'vd_want': want}) as ydl, mock.patch.object(ex.DouyinShareIE, '_probe', probe), \
                mock.patch.object(ex, 'probe_mp4_header', lambda head: head), mock.patch.object(ex, 'page_fetch', lambda *a: None):
            self.asked = asked
            return ex.DouyinShareIE(ydl)._extract_formats('812', {'width': source[0], 'height': source[1], 'duration': 82034, 'play_addr': {'uri': 'v'}})

    def test_more_than_the_share_page(self):
        """只补比分享页更高的。没有声音的、H.266 的不要；同样大小、帧率、编码的留码率最高的。补上了就不再说「原画未确认」"""
        self.got = [None, self.detail([_gear(7680, 4320, 60, 1, 9000)], aid='999'), self.detail(self.GEARS)]       # 先来的是推荐的别的作品
        out = self.parse()
        self.assertEqual([(f['format_id'], f['filesize'], f.get('fps')) for f in out],
                         [('720p', 1000, None), ('1080p-h265', 19000, 30), ('1440p60-h265', 26000, 60), ('2160p60-h265', 40000, 60)])
        top = out[-1]
        self.assertIn('/aweme/v1/play/', top['url'])                # 带签名的入口：直接的地址过几个小时就失效
        self.assertEqual((top['vd_verified_url'], top['quality'], top['http_headers']), ('https://cdn.example.invalid/x', 2160, self.ex.DouyinShareIE._HEADERS))
        self.assertFalse(any(f.get('vd_unconfirmed') for f in out))
        labels = [o.label for o in core.build_options({'formats': out, 'extractor_key': 'DouyinShare', 'duration': 82}) if o.kind == 'video']
        self.assertEqual([x.split(' · ')[:2] for x in labels], [['2160p60', 'H.265'], ['1440p60', 'H.265'], ['1080p', 'H.265'], ['720p', 'H.264']])
        tab, = self.tabs
        self.assertEqual((tab.url, tab.cookies, tab.closed), ('https://www.douyin.com/video/812', (), 1))       # 不带登录
        self.parse()                                                # 重试、刷新下载地址：不用再打开网页
        self.assertEqual(len(self.tabs), 1)
        self.clock.now += self.dd._KEEP + 1
        self.parse()
        self.assertEqual(len(self.tabs), 2)

    def test_only_when_needed(self):
        """分享页给到作者传的那么清楚了、电脑上关掉了开关的：不打开网页"""
        self.got = [self.detail(self.GEARS)]
        self.assertEqual([f['format_id'] for f in self.parse(((720, 'h264', 1000), (1080, 'h264', 2000)), source=(1920, 1080))], ['720p', '1080p'])
        self.assertEqual(self.tabs, [])
        self.assertEqual([f['format_id'] for f in self.parse(((720, 'h264', 1000), (1080, 'h264', 2000)))], ['720p', '1080p', '1440p60-h265', '2160p60-h265'])
        self.assertEqual(len(self.tabs), 1)

    def test_checked_one_by_one(self):
        """核实过才列：大小、画面和写的不一样的不要，一个地址打不开换一个"""
        self.got = [self.detail(self.GEARS)]
        out = self.parse(real={'2160p60-h265': (39999, (3840, 2160, 'h265'), None), '1440p60-h265': (26000, (2560, 1440, None), None)}, dead=['/aweme/v1/play/'])
        self.assertEqual([f['format_id'] for f in out], ['720p', '1080p-h265'])
        self.assertIn('v5.example.invalid', out[-1]['url'])
        self.assertTrue(out[-1]['vd_unconfirmed'])
        self.assertLessEqual(len(self.asked), 4 + 3 * 2)

    def test_not_given(self):
        """网页不给、是别的作品、加密的：照旧列分享页给的，不报错。连着两次没拿到，半小时里不再打开"""
        def look(*got):
            self.got = list(got)
            return [f['format_id'] for f in self.parse()], len(self.tabs)
        url = self.detail([])[0]
        self.assertEqual(look((url, 200, '')), (['720p'], 1))
        self.assertEqual(look((url, 200, '{"status_code":8}')), (['720p'], 2))
        self.assertEqual(look(self.detail(self.GEARS)), (['720p'], 2))
        self.clock.now += self.dd._REST + 1
        self.assertEqual(look((url, 200, None), self.detail(self.GEARS, aid='999')), (['720p'], 3))      # 一直没有等到这个作品的
        self.assertEqual(look(self.detail(self.GEARS))[1], 4)                                       # 中间成功过一次，前面的不算了
        for i, row in enumerate((self.detail(self.GEARS, duration=80000), self.detail(self.GEARS, is_drm_source=True), self.detail([])), 5):
            self.dd._seen.clear()
            self.assertEqual(look(row), (['720p'], i))
        self.assertTrue(all(t.closed for t in self.tabs))

    def test_captcha_rests_at_once(self):
        """碰到人机验证：马上停下，半小时里不再打开；分享页那边照常解析"""
        self.captcha = 'yes'
        self.assertEqual([f['format_id'] for f in self.parse()], ['720p'])
        self.captcha, self.got = '', [self.detail(self.GEARS)]
        self.assertEqual([f['format_id'] for f in self.parse()], ['720p'])
        self.assertEqual((len(self.tabs), self.ex._douyin_pace.blocked), (1, 0))
        with mock.patch.object(self.dc, 'open_tab', side_effect=OSError('没有浏览器')):
            self.dd._again = 0
            self.assertEqual([f['format_id'] for f in self.parse()], ['720p'])

    def test_entry_asks_to_verify(self):
        """核实更高的几档时，网页给的播放入口要人机验证：只是这个入口不能用，换直接的地址。分享页给的照样列，别的作品也不用跟着歇"""
        ex, asked = self.ex, []
        self.got = [self.detail(self.GEARS)]

        class Reply(io.BytesIO):
            def __init__(self, url, body, size=99):
                super().__init__(body)
                self.url, self.status, self.headers = url, 200, {'Content-Length': str(size)}

        def net(_self, req, *a, **k):
            url = req.url
            asked.append(url)
            if 'www.douyin.com' in url:
                return Reply(url, '<title>验证码中间页</title>'.encode())
            if 'snssdk' in url:
                w, h, codec, size = {'720p': (1280, 720, 'h264', 1000), '1080p': (1920, 1080, 'h264', 2000)}.get(re.search(r'ratio=(\w+)', url)[1]) or (0, 0, '', 0)
                return size and Reply(url, b'....ftyp' + json.dumps([w, h, codec]).encode(), size)
            g = next(g['play_addr'] for g in self.GEARS if g['gear_name'] in url)
            return Reply(url, b'....ftyp' + json.dumps([g['width'], g['height'], 'h265']).encode(), g['data_size'])
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, mock.patch.object(ex.DouyinShareIE, '_request_webpage', net), \
                mock.patch.object(ex, 'probe_mp4_header', lambda head: json.loads(head[8:]) if head[4:8] == b'ftyp' else (0, 0, None)), \
                mock.patch.object(ex, 'page_fetch', lambda *a: None):
            out = ex.DouyinShareIE(ydl)._extract_formats('812', {'width': 3840, 'height': 2160, 'duration': 82034, 'play_addr': {'uri': 'v'}})
        self.assertEqual([f['format_id'] for f in out], ['720p', '1080p', '1440p60-h265', '2160p60-h265'])
        self.assertTrue(all('v5.example.invalid' in f['url'] for f in out[2:]))
        self.assertEqual(ex._douyin_pace.blocked, 0)
        entry = [u for u in asked if 'www.douyin.com' in u]
        self.assertEqual((len(entry), 1 <= len(entry) <= 2), (len(set(entry)), True))       # 要验证了就不再问同一个
        self.assertEqual((self.dd.higher('999', 82, 720), len(self.tabs)), ([], 1))         # 半小时里不再打开网页

    def test_gear_picked_before(self):
        """地址过期、重开软件后重新解析，分享页这次给得更清楚：原来选的那一档照样去网页拿，不然怎么重试都说没有"""
        def ids(**kw):
            return [f['format_id'] for f in self.parse(((720, 'h264', 1000), (1080, 'h264', 2000), (2160, 'h265', 50000)), **kw)]
        self.got = [self.detail(self.GEARS)]
        for want in ((), ['1080p'], ['original']):          # 分享页给的那几档：不用打开网页
            self.assertEqual((ids(want=want), self.tabs), (['720p', '1080p', 'original'], []))
        self.assertEqual(ids(want=['1440p60-h265']), ['720p', '1080p', 'original', '1440p60-h265'])
        self.assertEqual((ids(want=['1080p-h265']), len(self.tabs)), (['720p', '1080p', 'original', '1080p-h265'], 1))

    def test_in_the_background(self):
        """手机上粘贴完就切回抖音，整个软件被系统停住：停住的那段不算等过的时间，回来以后照样拿到"""
        self.got, self.away = [None, self.detail(self.GEARS)], 40
        self.assertEqual(self.parse()[-1]['format_id'], '2160p60-h265')

    def test_not_shown_on_the_web(self):
        """网页说了这个作品不给看：马上就停，不白等，也不算网页没给（连着两次没给，别的作品要歇半小时）"""
        url = self.detail([])[0]
        for i in range(1, 4):
            self.dd._seen.clear()
            self.got, start = [(url, 200, '{"status_code":0,"aweme_detail":null,"filter_detail":{"aweme_id":"812","filter_reason":"x"}}')], self.clock.now
            self.assertEqual([f['format_id'] for f in self.parse()], ['720p'])
            self.assertEqual((len(self.tabs), self.clock.now - start < 2), (i, True))
        self.got, start = [(url, 200, '{"status_code":0,"aweme_detail":null}')], self.clock.now          # 没说为什么的，算没拿到
        self.dd._seen.clear()
        self.assertEqual(([f['format_id'] for f in self.parse()], self.clock.now - start < 2, self.dd._fails), (['720p'], True, 1))

    def test_nothing_from_the_share_page(self):
        """分享页的播放入口都打不开：网页给的照样能用"""
        self.got = [self.detail(self.GEARS)]
        self.assertEqual([f['format_id'] for f in self.parse(share=())], ['576p-h264', '720p-h265', '1080p-h265', '1440p60-h265', '2160p60-h265'])


@needs('yt_dlp')
class WeixinChannelsTest(unittest.TestCase):
    """视频号：分享链接 → 元宝给观看凭证 → 播放网页的接口给视频地址"""
    LINK = 'https://weixin.qq.com/sph/AbCdEf123'
    PLAY = 'https://channels.weixin.qq.com/finder-preview/pages/feed?entry_card_type=48&token=TOKEN%2B1&eid=export%2FabcDEF'
    FEED = {'description': '第一行\n第二行 #话题', 'createtime': 1795313226, 'favCountFmt': '2.9万', 'likeCountFmt': '3115',
            'commentCountFmt': '10万+', 'coverUrl': 'https://finder.video.qq.com/cover', 'picInfo': [],
            'h264VideoInfo': {'videoUrl': 'https://finder.video.qq.com/v?c=264'}, 'h265VideoInfo': {'videoUrl': 'https://finder.video.qq.com/v?c=265'}}

    @staticmethod
    def head(codec):
        import struct
        mvhd = b'\0\0\0\x6cmvhd' + bytes(4) + struct.pack('>IIII', 0, 0, 1000, 14397)
        tkhd = b'\0\0\0\x5ctkhd' + bytes(40) + struct.pack('>ii', 0x10000, 0) + bytes(28) + struct.pack('>II', 576 << 16, 1024 << 16)
        return mvhd + tkhd + b'\0\0\0\x60stsd' + bytes(8) + b'\0\0\0\x50' + codec

    def run_ie(self, url=LINK, feed=None, token='x', yuanbao=None, codecs=('h264', 'h265')):
        asked = []

        def download_json(ie, url, video_id, note=None, data=None, headers=None, **kw):
            body = json.loads(data)
            asked.append((url, body, headers))
            if 'yuanbao' in url:
                return yuanbao if yuanbao is not None else {'code': 0, 'data': {'playable_url': self.PLAY}}
            return {'data': {'authorInfo': {'nickname': '作者'}, 'feedInfo': self.FEED if feed is None else feed}, 'errCode': 0}

        def request_webpage(ie, url, video_id, note=None, errnote=None, fatal=True, headers=None, **kw):
            codec = 'h' + url[-3:]
            if codec not in codecs:
                return False
            return types.SimpleNamespace(headers={'Content-Range': 'bytes 0-65535/1084591'},
                                         read=lambda n: self.head({'h264': b'avc1', 'h265': b'hvc1'}[codec]))
        ex = core.yt().extractors
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            ie = ex.WeixinChannelsIE(ydl)
            if token:
                ie._set_cookie('.tencent.com', 'hy_token', token)
            with mock.patch.object(ex.WeixinChannelsIE, '_download_json', download_json), \
                    mock.patch.object(ex.WeixinChannelsIE, '_request_webpage', request_webpage):
                return ie._real_extract(url), asked

    def test_video(self):
        info, asked = self.run_ie()
        self.assertEqual(asked[0][1], {'type': 'video_channel_url', 'url': self.LINK, 'scene': 1})
        self.assertEqual(asked[1][1], {'baseReq': {'generalToken': 'TOKEN+1'}, 'exportId': 'export/abcDEF'})
        self.assertTrue(asked[1][2]['Referer'].startswith('https://channels.weixin.qq.com/'))       # 不带来源页就是 401
        self.assertEqual((info['title'], info['uploader'], info['like_count'], info['comment_count'], info['duration'], info['webpage_url']),
                         ('第一行 第二行 #话题', '作者', 29000, 100000, 14.397, self.LINK))
        self.assertEqual([(f['format_id'], f['width'], f['height'], f['vcodec'], f['filesize']) for f in info['formats']],
                         [('h264', 576, 1024, 'h264', 1084591), ('h265', 576, 1024, 'h265', 1084591)])
        # 换一个人分享（短码不同）：还是同一个视频
        self.assertEqual(self.run_ie('https://channels.weixin.qq.com/finder-preview/pages/sph?id=ZZZ999')[0]['id'], info['id'])
        # 元宝给的播放网页地址直接粘贴：不用再问元宝，也不用登录
        info, asked = self.run_ie(self.PLAY, token='')
        self.assertEqual(len(asked), 1)
        self.assertEqual([f['format_id'] for f in self.run_ie(codecs=('h264',))[0]['formats']], ['h264'])       # H.265 列了地址却没有文件

    def test_pictures(self):
        info, _ = self.run_ie(feed={'mediaType': 2, 'description': '', 'picInfo': [{'url': 'https://finder.video.qq.com/1'}, {'url': 'https://finder.video.qq.com/2'}]})
        self.assertEqual((len(info['vd_gallery']), info['title']), (2, '作者的作品'))

    def test_errors(self):
        from app import site_login
        for kw, login, word in (({'token': ''}, True, '第一次解析'), ({'yuanbao': {'error': {'code': '20000'}}}, True, '过期'),
                                ({'yuanbao': {'code': 9, 'msg': '请求太频繁'}}, False, '请求太频繁'),
                                ({'yuanbao': {'data': {'playable_url': ''}}}, False, '没有找到'), ({'feed': {}}, False, '没有返回'),
                                ({'url': 'https://channels.weixin.qq.com/web/pages/feed?eid=export/x'}, False, '复制链接')):
            with self.assertRaises(Exception) as cm:
                self.run_ie(**kw)
            self.assertIn(word, str(cm.exception))
            self.assertEqual(core.needs_login(str(cm.exception)), login, kw)
        self.assertEqual(site_login.for_url(self.LINK).key, 'tencent.com')
        self.assertNotEqual((site_login.for_url('https://weixin.qq.com/') or site_login.SITES[0]).key, 'tencent.com')


@needs('yt_dlp')
class PlatformNameTest(unittest.TestCase):
    def test_names_match_extractors(self):
        """平台名按解析器的名字查：错一个大小写，卡片上就是英文内部名，颜色、分区、「评论」标签也都没有了（番剧就这样错过）"""
        from yt_dlp.extractor import list_extractor_classes
        from app.core.links import PLATFORM_NAMES
        core.yt()
        keys = {ie.ie_key() for ie in list_extractor_classes()}
        real = {k.lower(): k for k in keys}
        self.assertEqual({k: real[k.lower()] for k in PLATFORM_NAMES if k not in keys and k.lower() in real}, {})
        for key, name in (('BiliBiliBangumi', 'B站番剧'), ('BilibiliCheese', 'B站'), ('BilibiliAudio', 'B站'), ('Iqiyi', '爱奇艺')):
            self.assertEqual(core.platform_name({'extractor_key': key}), name)


@needs('yt_dlp')
class CaptionTest(unittest.TestCase):
    """作品的文案：标题合成一行，简介照作者写的样子留着换行（「复制文案」用的就是它）"""

    def info(self, ie, url, page):
        ie = getattr(core.yt().extractors, ie)
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ie, '_download_webpage', lambda _ie, link, *_a, **_k: page(getattr(link, 'url', link))), \
                mock.patch.object(ie, '_download_webpage_handle', lambda _ie, link, *_a, **_k: (page(link), types.SimpleNamespace(url=link))):
            return ydl.extract_info(url, download=False)

    def test_kuaishou(self):
        text = '第一行\n\n第二行 #旅行'
        photo = {'caption': text + '\n', 'photoId': '3xtest', 'photoUrl': 'https://x/v.mp4', 'mainMvUrls': [{'url': 'https://x/v.mp4'}]}
        pc = 'window.__APOLLO_STATE__=' + json.dumps({'defaultClient': {'VisionVideoDetailPhoto:3xtest': photo}}) + ';'
        phone = 'window.INIT_STATE = ' + json.dumps({'a': {'photo': photo}}) + ';'
        for name, page in (('电脑网页', lambda url: pc), ('手机分享页', lambda url: phone if 'gifshow' in url else '{"result":2}')):
            with self.subTest(name):
                got = self.info('KuaishouShareIE', 'https://www.kuaishou.com/short-video/3xtest', page)
                self.assertEqual((got['title'], got['description']), ('第一行 第二行 #旅行', text))

    def test_xiaohongshu(self):
        """网页里的话题写成「#旅行[话题]#」：App 里看到的只有「#旅行」"""
        note = {'title': '', 'desc': '第一行\n第二行 #旅行[话题]# #好吃的 店[话题]#完 #a[话题]#', 'type': 'normal', 'user': {'nickname': '作者'},
                'imageList': [{'urlDefault': 'https://sns-webpic-qc.xhscdn.com/1/2/abc!nd', 'width': 10, 'height': 10}]}
        note_id = '65f0' * 6
        page = 'window.__INITIAL_STATE__=' + json.dumps({'note': {'noteDetailMap': {note_id: {'note': note}}}}) + ';'
        got = self.info('XiaoHongShuNoteIE', f'https://www.xiaohongshu.com/explore/{note_id}?xsec_token=x', lambda _url: page)
        self.assertEqual((got['title'], got['description']),
                         ('第一行 第二行 #旅行 #好吃的 店 完 #a', '第一行\n第二行 #旅行 #好吃的 店 完 #a'))


@needs('yt_dlp')
class QishuiTest(unittest.TestCase):
    """汽水音乐：分享网页里的歌曲数据 → 音频、歌词、封面。免费的歌是整首，要会员的只有一段试听"""
    SHORT = 'https://qishui.douyin.com/s/AbCdEf12/'
    PAGE = 'https://music.douyin.com/qishui/share/track?track_id=7000000000000000123'
    SONG = {'hasCopyright': True, 'status_code': 0, 'track_id': '7000000000000000123', 'kid': '', 'encrypt': False,
            'url': 'https://v1-luna.douyinvod.com/a/video/tos/x/?br=126&mime_type=audio_mp4', 'duration': 200.5, 'previewStart': 0, 'previewEnd': 200.5,
            'trackName': '测试 的歌', 'artistName': '甲 / 乙', 'coverURL': 'https://p3-luna.douyinpic.com/img/tos-cn-v/abc~c5_375x375.jpg',
            'trackInfo': {'duration': 200500, 'artists': [{'name': '甲'}, {'name': '乙'}], 'album': {'name': '专辑'},
                          'bit_rates': [{'br': 68000, 'size': 1700000}, {'br': 132000, 'size': 3300000}, {'br': 260000, 'size': 6600000}],
                          'preview': {'bit_rates': [{'br': 68400, 'size': 510000}, {'br': 132400, 'size': 990000}]}},
            'lyrics': {'lyricType': 'krc', 'sentences': [
                {'startMs': 0, 'endMs': 3000, 'text': '作曲：甲'}, {'startMs': 61234, 'endMs': 65000, 'text': '第一句'},
                {'startMs': 65000, 'endMs': 65500, 'text': '  '}, {'startMs': 100000, 'endMs': 104000, 'text': '第二句'}]}}

    @staticmethod
    def page(song):
        return ('<html><script>window._SSR_DATA = {"a":1}</script><script>_ROUTER_DATA = '
                + json.dumps({'loaderData': {'track_layout': None, 'track_page': {'audioWithLyricsOption': song}}}, ensure_ascii=False)
                + ';</script></html>')

    def run_ie(self, link=SHORT, final=PAGE + '&sec_sharer_id=SECRET', html=None, **changes):
        song, asked = {**self.SONG, **changes}, []

        def page(ie, url, video_id, note=None, headers=None, **kw):
            asked.append(url)
            return self.page(song) if html is None else html, types.SimpleNamespace(url=final)
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(core.yt().extractors.QishuiTrackIE, '_download_webpage_handle', page):
            return ydl.extract_info(link, download=False), asked

    def test_links(self):
        ex = core.yt().extractors
        for url in (self.SHORT, self.PAGE, self.PAGE + '&x=1', 'https://music.douyin.com/qishui/share/playlist?playlist_id=1'):
            self.assertEqual([ie.__name__ for ie in ex.CUSTOM_EXTRACTORS if ie.suitable(url)], ['QishuiTrackIE'], url)
        for url in ('https://qishui.douyin.com/', 'https://music.douyin.com/', 'https://v.douyin.com/AbCdEf12/', 'https://qishui.douyin.com.evil.cn/s/AbC/'):
            self.assertFalse(ex.QishuiTrackIE.suitable(url), url)
        self.assertEqual(core.extract_urls(f'《测试的歌》@汽水音乐 {self.SHORT}'), [self.SHORT])

    def test_whole_song(self):
        info, asked = self.run_ie()
        self.assertEqual(asked, [self.SHORT])                           # 短链接转到的那一页就有数据，不用再请求一次
        self.assertEqual((info['id'], info['title'], info['uploader'], info['duration'], info['webpage_url']),
                         ('7000000000000000123', '测试 的歌 - 甲、乙', '甲、乙', 200.5, self.PAGE))      # 分享者的编号不留下
        self.assertEqual(info['thumbnail'], 'https://p3-luna.douyinpic.com/img/tos-cn-v/abc~c5_1080x1080.jpg')
        self.assertEqual(core.platform_name(info), '汽水音乐')
        self.assertEqual([o.label for o in core.build_options(info)], ['仅音频 · AAC · 132 kbps · M4A · 3.1 MB', '仅音频 · 转为 MP3'])
        for mode in ('zh_orig', 'zh', 'all'):
            self.assertEqual(core.pick_subtitles(info, mode), (['歌词'], []))
        self.assertEqual((core.subs_label(['歌词']), core.subs_label(['简中', '英文'])), ('歌词', '字幕 简中/英文'))
        self.assertEqual(info['subtitles']['歌词'][0]['ext'], 'lrc')
        self.assertEqual(info['subtitles']['歌词'][0]['data'],
                         '[ti:测试 的歌]\n[ar:甲、乙]\n[al:专辑]\n[00:00.00]作曲：甲\n[01:01.23]第一句\n[01:40.00]第二句\n')
        _, asked = self.run_ie(self.PAGE + '&sec_sharer_id=SECRET')
        self.assertEqual(asked, [self.PAGE])

    def test_preview_only(self):
        """要会员的歌：网页给的是中间一段。名字和选项里都写明，歌词从这一段的开头算"""
        info, _ = self.run_ie(previewStart=60, previewEnd=120)
        self.assertEqual((info['title'], info['duration']), ('测试 的歌 - 甲、乙（试听片段）', 60))
        self.assertEqual(core.preview_note(info), '这首歌要会员才能听整首，下载下来只有一段试听：1:00（整首 3:20）')
        self.assertEqual(core.preview_note(self.run_ie()[0]), '')
        self.assertEqual([o.label for o in core.build_options(info)],
                         ['仅音频 · 试听 1:00 / 整首 3:20 · AAC · 132 kbps · M4A · 967 KB', '仅音频 · 试听 1:00 / 整首 3:20 · 转为 MP3'])
        lines = ['[00:01.23]第一句', '[00:40.00]第二句']
        self.assertEqual(info['subtitles']['歌词'][0]['data'].splitlines()[3:], lines)
        same, _ = self.run_ie(previewStart=60, previewEnd=120, duration=None)       # 整首多长写在两个地方，少一个也不能把试听当成整首
        self.assertEqual((same['title'], same['subtitles']), (info['title'], info['subtitles']))
        rows = [{'startMs': 1000, 'text': '前面的'}, {'startMs': 61234, 'text': '第一句'}, {'startMs': 100000, 'text': '第二句'}, {'startMs': 130000, 'text': '后面的'}]
        info, _ = self.run_ie(previewStart=60, previewEnd=120, lyrics={'sentences': rows})             # 没写到哪里结束的歌词也要
        self.assertEqual(info['subtitles']['歌词'][0]['data'].splitlines()[3:], lines)

    def test_phone_saves_the_lyrics(self):
        """手机版：只存歌曲也要存歌词（以前只有下视频才去下字幕，解析结果上写着「歌词」，却从来不会存）。别的「仅音频」照旧不存字幕"""
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        song, _ = self.run_ie()
        video = {'id': 'v', 'title': 't', 'extractor_key': 'Test', 'webpage_url': 'https://media.example.invalid/v', 'duration': 9,
                 'formats': [{'format_id': 'a', 'url': 'https://media.example.invalid/a', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a.40.2'}],
                 'subtitles': {'zh': [{'ext': 'srt', 'data': '1\n00:00:00,000 --> 00:00:01,000\n字\n'}]}}

        def stream(_info, _opt, out, *_a, **_k):
            path = os.path.join(out, 'audio.m4a')
            with open(path, 'wb') as f:
                f.write(b'x')
            return [path], []
        cb = mock.Mock(is_cancelled=lambda: False)
        for info, want, langs in ((song, True, ['歌词']), (song, False, []), (video, True, [])):
            with self.subTest(info['id'], want=want), mock.patch.object(b, '_core', core), mock.patch.object(b, '_download_option', stream):
                r = b._video_result(info, 'unused', None, core._Logger(), probe=False)
                self.addCleanup(b.release_result, r['key'])
                out = tempfile.mkdtemp(dir=_TMP)
                got = json.loads(b.download(r['key'], r['options'][0]['choice'], out, cb, want))
                self.assertEqual([(s['lang'], s['ext']) for s in got['subs']], [(n, 'lrc') for n in langs], got)
                for s in got['subs']:
                    with open(s['path'], encoding='utf-8') as f:
                        self.assertIn('[01:01.23]第一句', f.read())

    def test_what_goes_into_the_file(self):
        """写进歌曲文件的歌名、歌词。没有名字的歌写「汽水音乐_编号」；抖音视频的配乐也有歌名、歌手，那不是这个文件的"""
        from app import song_tags
        words = {'lyrics': '[00:00.00]作曲：甲\n[01:01.23]第一句\n[01:40.00]第二句\n'}
        whole = {'title': '测试 的歌', 'artist': '甲、乙', 'album': '专辑'}
        bare = dict(lyrics={}, trackInfo=None, artistName='-', trackName='')
        for name, changes, want in (('整首', {}, whole | words),
                                    ('试听', dict(previewStart=60, previewEnd=120), whole | {'title': '测试 的歌（试听片段）', 'lyrics': '[00:01.23]第一句\n[00:40.00]第二句\n'}),
                                    ('什么都没写', bare, {'title': '汽水音乐_7000000000000000123'}),
                                    ('夹着别的字符', dict(trackName='歌\0名\x1f'), whole | words | {'title': '歌名'})):
            with self.subTest(name):
                info, _ = self.run_ie(**changes)
                self.assertEqual(song_tags.of(info), want)
                self.assertEqual(song_tags.of(dict(info, extractor_key='DouyinShare')), {})

    def test_no_lyrics_or_names(self):
        info, _ = self.run_ie(lyrics={}, trackInfo=None, artistName='-', trackName='')
        self.assertEqual((info['title'], info.get('subtitles') or {}), ('汽水音乐_7000000000000000123', {}))
        self.assertEqual([o.label for o in core.build_options(info)][1], '仅音频 · 转为 MP3')           # 大小、码率没写也照常能下

    WAYS = (('整首还是整首', {}, {}, True), ('试听还是试听', dict(previewStart=60, previewEnd=120), dict(previewStart=60, previewEnd=120), True),
            ('整首变试听', {}, dict(previewStart=60, previewEnd=120), False), ('试听变整首', dict(previewStart=60, previewEnd=120), {}, False))

    def test_refreshed_song_is_still_the_same(self):
        """地址过期重新解析，网页这次给的是试听（或者反过来）：不能顶着原来的名字存下来"""
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        man = core.DownloadManager(core_settings, lambda t: None, lambda *a: None)
        cb = mock.Mock(is_cancelled=lambda: False)
        for name, was, now, same in self.WAYS:
            info, fresh = self.run_ie(**was)[0], self.run_ie(**now)[0]
            opts = core.build_options(info)
            task = core.DownloadTask(types.SimpleNamespace(info=info, title=info['title'], options=opts), opts[0], _TMP)
            with mock.patch.object(b, '_core', core):
                r = b._video_result(dict(info), 'unused', None, core._Logger(), probe=False)
                self.addCleanup(b.release_result, r['key'])
                opt = b.results.video(r['key'])[1][0]
            for where, again in (('电脑', lambda: man._reparse(task, info, core._Logger())), ('手机', lambda: b._refresh_info(r['key'], opt, cb, True))):
                with self.subTest(name, where=where), mock.patch.object(core, 'extract', lambda *a, **k: dict(fresh)), \
                        mock.patch.object(core, 'ensure_js_runtime', lambda *a, **k: None), mock.patch.object(b, '_core', core):
                    if same:
                        self.assertEqual(again()['title'], info['title'])
                    else:
                        with self.assertRaisesRegex(Exception, '长度变了'):
                            again()

    def test_not_treated_as_douyin(self):
        """分享网页在抖音的域名下面，可是不用排抖音的队、不用登录抖音，首页也不能说成抖音的"""
        from app import explain, login_check
        urls = (self.SHORT, self.PAGE, 'https://v.douyin.com/AbCdEf12/', 'https://www.douyin.com/video/123')
        with mock.patch.dict(sys.modules):
            sys.modules.pop('app.extractors', None)                     # 刚打开软件，解析内核还没加载
            self.assertEqual([core.needs_queue(u) for u in urls], [False, False, True, True])
        core.yt()
        self.assertEqual([core.needs_queue(u) for u in urls], [False, False, True, True])
        self.assertEqual([login_check.key_of(u) for u in urls], ['', '', 'douyin.com', 'douyin.com'])
        for raw in ('HTTP Error 403: Forbidden', 'HTTP Error 401: Unauthorized', 'please log in'):
            msg, raw = core.friendly_error(Exception(f'[QishuiTrack] 1: Unable to download webpage: {raw}'), self.PAGE)
            w = explain.explain(self.PAGE, msg, raw, core_settings(), check=lambda *a, **k: self.fail('问了登录'))
            self.assertEqual((w.act, w.site), ('', ''), w)
            for url in (self.PAGE, self.SHORT):
                self.assertNotIn('登录', core.friendly_error(Exception(raw), url)[0])       # 没有登录的地方，别叫人去登录
        for url in ('https://qishui.douyin.com/', 'https://music.douyin.com/'):
            self.assertRegex(explain.wrong_page(url).text, '汽水音乐的首页.*一首歌')
            self.assertNotIn('视频', explain.nothing_found(url, core_settings()).text)
        self.assertIn('抖音的首页', explain.wrong_page('https://www.douyin.com/').text)

    def test_preview_is_not_the_song(self):
        """下过试听，后来能下整首了：不能说「已经下载过了」"""
        self.assertEqual([[o.tag for o in core.build_options(self.run_ie(**kw)[0])] for kw in ({}, dict(previewStart=60, previewEnd=120))],
                         [['音频', 'MP3'], ['试听', '试听 MP3']])

    def test_errors(self):
        gone = dict(status_code=1000091, hasCopyright=False, url='', trackName='-', artistName='-')
        for kw, word in ((gone, '听不了'), ({'encrypt': True}, '加了密'), ({'kid': 'abc'}, '加了密'), ({'html': '<html></html>'}, '过一会儿再试'),
                         ({'final': 'https://music.douyin.com/qishui/share/playlist?playlist_id=1'}, '单曲'), ({'final': self.SHORT, 'html': '{"message":"404 not found"}'}, '打不开'), ({'final': self.SHORT, 'html': '{}'}, '过一会儿再试'), ({'final': 'https://music.douyin.com/', 'html': ''}, '打不开'),
                         ({'track_id': '7000000000000000999'}, '过一会儿再试')):
            with self.assertRaises(Exception) as cm:
                self.run_ie(**kw)
            msg, raw = core.friendly_error(cm.exception, self.SHORT)
            self.assertIn(word, msg, kw)
            self.assertFalse(core.needs_login(raw), raw)            # 网页上没有登录，别叫人去登录

@needs('yt_dlp', 'mutagen')
@needs_program('ffmpeg')
class SongTagsTest(unittest.TestCase):
    """歌名、歌手、专辑、歌词写在歌曲文件里面（app/song_tags.py）：电脑版、手机版各下一遍自制的歌，读出来核对。声音不能动"""
    LINES = '[00:00.00]作曲：甲\n[01:01.23]第一句\n[01:40.00]第二句\n'

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=_TMP)
        self.saved = os.path.join(self.dir, 'saved')
        os.mkdir(self.saved)
        for args in (('sine=duration=2', '-c:a', 'aac', '-movflags', '+faststart', 'a.m4a'), ('color=size=64x64', '-frames:v', '1', 'c.jpg')):
            subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-f', 'lavfi', '-i', *args], cwd=self.dir, check=True)
        self.asked = []

        def serve(h, n):
            self.asked.append(h.path)
            with open(os.path.join(self.dir, h.path[1:]), 'rb') as f:
                body = f.read()
            h.send_response(200)
            h.send_header('Content-Length', str(len(body)))
            h.end_headers()
            h.wfile.write(body)
        srv = _Server(serve)
        self.addCleanup(srv.close)
        self.info, _ = QishuiTest().run_ie()
        self.info['formats'][0]['url'] = f'http://127.0.0.1:{srv.port}/a.m4a'
        self.info['thumbnail'] = f'http://127.0.0.1:{srv.port}/c.jpg'
        self.info['thumbnails'] = [{'url': self.info['thumbnail']}]

    def sound(self, path):
        """声音数据的校验值，不管文件里还写了什么"""
        return subprocess.check_output([PROGRAMS['ffmpeg'], '-v', 'error', '-i', path, '-map', '0:a', '-c', 'copy', '-f', 'md5', '-'])

    @staticmethod
    def read(path):
        if path.endswith('.mp3'):
            from mutagen.id3 import ID3
            tags = ID3(path)
            return tags.version[:2], [tags[k].text[0] for k in ('TIT2', 'TPE1', 'TALB')], [x.text for x in tags.getall('USLT')], len(tags.getall('APIC'))
        from mutagen.mp4 import MP4
        tags = MP4(path).tags
        return 'mp4', [tags[k][0] for k in ('\xa9nam', '\xa9ART', '\xa9alb')], tags['\xa9lyr'], len(tags.get('covr', []))

    def download(self, convert='', cover=True, section=None):
        settings, logs = core_settings(), []
        settings.embed_cover = cover
        man = core.DownloadManager(lambda: settings, lambda t: None, lambda level, msg, *a: logs.append(msg))
        opt = next(o for o in core.build_options(self.info) if o.convert == convert)
        task = core.DownloadTask(core.ParsedVideo(self.info['webpage_url'], self.info, self.info['title'], '汽水音乐', 1, '', [opt]), opt, self.saved)
        task.save_subs, task.section = False, section           # 歌词不另存，也要写进文件
        man._download(task)
        self.assertEqual(task.status, core.DONE, (task.error, task.error_raw))
        return task, logs

    def test_desktop(self):
        for convert, kind in (('', 'mp4'), ('mp3', (2, 3))):
            for cover in (True, False):
                with self.subTest(convert or 'm4a', cover=cover):
                    task, _ = self.download(convert, cover)
                    self.assertEqual(self.read(task.filepath), (kind, ['测试 的歌', '甲、乙', '专辑'], [self.LINES], int(cover)))
                    self.assertEqual((task.note, os.listdir(self.saved)), ('', [os.path.basename(task.filepath)]))
                    if not convert:
                        self.assertEqual(self.sound(task.filepath), self.sound(os.path.join(self.dir, 'a.m4a')))
                    os.remove(task.filepath)

    def test_in_pieces(self):
        """分成一段一段的 M4A，每段里写着声音在文件的哪里：前面写进歌词、嵌进封面，每一段的位置都要跟着改，不然放几秒以后全是杂音"""
        source = os.path.join(self.dir, 'pieces.m4a')
        subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-i', 'a.m4a', '-c', 'copy', '-movflags', 'frag_keyframe+empty_moov',
                        '-frag_duration', '300000', source], cwd=self.dir, check=True)
        with open(source, 'rb') as f:
            self.assertGreater(f.read().count(b'moof'), 3)
        self.info['formats'][0]['url'] = self.info['formats'][0]['url'].replace('a.m4a', 'pieces.m4a')
        for cover in (True, False):
            with self.subTest(cover=cover):
                task, _ = self.download(cover=cover)
                self.assertEqual(self.read(task.filepath), ('mp4', ['测试 的歌', '甲、乙', '专辑'], [self.LINES], int(cover)))
                self.assertEqual(self.sound(task.filepath), self.sound(source))
                os.remove(task.filepath)

    def test_part_of_a_song(self):
        """只下一段：歌词的时间是从整首的开头算的，对不上，不写。别的照写"""
        task, _ = self.download(section=(0.5, 1.5))
        from mutagen.mp4 import MP4
        tags = MP4(task.filepath).tags
        self.assertEqual((tags['\xa9nam'], tags['\xa9ART'], tags.get('\xa9lyr'), len(tags['covr'])), (['测试 的歌'], ['甲、乙'], None, 1))

    def test_disk_full(self):
        """写不进去：歌照样存下来，和下到的一模一样，不留半截文件；卡片上说一声"""
        from app import song_tags
        real, left = os.replace, []

        def full(src, dst):
            if not os.path.basename(src).startswith('tmp'):
                return real(src, dst)
            left.append(src)                # 写好的那一份，换上去之前
            raise OSError(28, '磁盘满了')
        with mock.patch.object(os, 'replace', full):
            task, logs = self.download(cover=False)
        self.assertEqual([os.path.exists(p) for p in left], [False])
        with open(task.filepath, 'rb') as f, open(os.path.join(self.dir, 'a.m4a'), 'rb') as src:
            self.assertEqual(f.read(), src.read())
        self.assertEqual((task.note, os.listdir(self.saved)), (song_tags.FAILED, [os.path.basename(task.filepath)]))
        self.assertTrue([x for x in logs if '磁盘满了' in x], logs)

    def test_phone(self):
        """手机版：存进手机时出了错，点「重试」接着用已经下好的这一份，不能当成被人动过的"""
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        cb = mock.Mock(is_cancelled=lambda: False)
        with mock.patch.object(b, '_core', core):
            r = b._video_result(self.info, 'unused', None, core._Logger(), probe=False)
            self.addCleanup(b.release_result, r['key'])
            out = os.path.join(self.dir, 'job')
            os.mkdir(out)
            with open(os.path.join(out, '.job-owner'), 'wb') as f:
                f.write(b'our job')
            for again in (False, True):
                with self.subTest(again=again):
                    self.asked.clear()
                    got = json.loads(b.download(r['key'], r['options'][0]['choice'], out, cb, False))
                    self.assertEqual((got.get('error'), got.get('note')), (None, ''), got)
                    path, = got['files']
                    self.assertEqual(self.read(path), ('mp4', ['测试 的歌', '甲、乙', '专辑'], [self.LINES], 0))
                    self.assertEqual(self.sound(path), self.sound(os.path.join(self.dir, 'a.m4a')))
                    self.assertEqual(bool(self.asked), not again)
            with open(path, 'ab') as f:         # 真被动过的照样不认
                f.write(b'x')
            self.assertTrue(json.loads(b.download(r['key'], r['options'][0]['choice'], out, cb, False)).get('restart'))


class XiaoHongShuLinkTest(unittest.TestCase):
    """小红书 App 分享出来的短链接换过域名（xhslink.com → xhslink.cn）：都要认，不然会一路跳到登录页，报「暂不支持这个网站」"""

    def test_short_links(self):
        from app.extractors import XiaoHongShuNoteIE as IE
        note = '65f0a1b2c3d4e5f607182930'
        for url in ('https://xhslink.com/AbCdEf', 'http://xhslink.com/a/AbCdEfGh', 'https://xhslink.cn/o/AbCdEfGhIjK', 'https://www.xhslink.cn/m/Ab-Cd_1',
                    f'https://www.xiaohongshu.com/explore/{note}', f'https://www.xiaohongshu.com/discovery/item/{note}?xsec_token=x'):
            self.assertTrue(IE.suitable(url), url)
        for url in ('https://xhslink.com/', 'https://xhslink.cn.evil.com/o/a', 'https://xhslink.net/o/a', 'https://www.xiaohongshu.com/explore'):
            self.assertFalse(IE.suitable(url), url)


@needs('yt_dlp')
class ShareLinkTest(unittest.TestCase):
    """手机上复制的链接：App 里「分享 → 复制链接」给的短链，还有手机网页的网址"""
    W, BV = 'https://www.bilibili.com/', 'BV1xx411c7mD'
    NOTE = '65f0a1b2c3d4e5f607182930'

    @staticmethod
    def timed_out(url):
        ex, error = core.yt().extractors, OSError('Read timed out')
        error.request = types.SimpleNamespace(url=url)
        return ex.ExtractorError('Unable to download webpage: Read timed out', cause=ex.TransportError(cause=error))

    def run_ie(self, name, url, to='', status=200, stuck='', page=None, body=b'{"code":-404}'):
        """短链 url 转到 to，那里回 body。stuck：转到那里就一直不回话；page(网址)：再打开别的网页回什么。self.waits：每次肯等几秒"""
        ex, waits = core.yt().extractors, []
        self.waits = waits

        def opened(_ie, link, *_a, expected_status=None, **_k):
            waits.append(link.extensions['timeout'])
            if status >= 400 and not (expected_status and expected_status(status)):
                raise ex.ExtractorError(f'HTTP Error {status}')
            if stuck:
                raise self.timed_out(stuck)
            return types.SimpleNamespace(url=to, status=status, read=lambda _size: body)

        def read(_ie, link, *_a, fatal=True, **_k):
            waits.append(getattr(link, 'extensions', {}).get('timeout'))
            return page(getattr(link, 'url', link))
        ie = getattr(ex, name + 'IE')
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, mock.patch.object(ie, '_request_webpage', opened), \
                mock.patch.object(ie, '_download_webpage', read), \
                mock.patch.object(ie, '_download_webpage_handle', lambda _ie, link, *_a, **_k: (page(link), types.SimpleNamespace(url=link))):
            return ydl.get_info_extractor(ie.ie_key())._real_extract(url)

    def test_bilibili(self):
        """手机网页、番剧网页前面多一段语言的：内核不认，换成它认的。短链先看转到哪里"""
        ie, W, BV = core.yt().extractors.BilibiliShareIE, self.W, self.BV
        for url, to, want in ((f'https://m.bilibili.com/video/{BV}?p=2&share_source=copy', '', f'video/{BV}?p=2&share_source=copy'),
                              ('https://m.bilibili.com/bangumi/play/ep101#top', '', 'bangumi/play/ep101'), (W + 'zh-Hans/bangumi/play/ep101', '', 'bangumi/play/ep101'),
                              ('https://bilibili.com/en/bangumi/play/ss5?a=1', '', 'bangumi/play/ss5?a=1'), ('https://m.bilibili.com/zh-Hant/bangumi/media/md7', '', 'bangumi/media/md7'),
                              (f'{W}s/video/{BV}', '', f'video/{BV}'), ('https://b23.tv/AbCdEf', f'{W}video/{BV}?p=3', f'video/{BV}?p=3'),
                              ('https://www.b23.tv/ep101', W + 'en/bangumi/play/ep101', 'bangumi/play/ep101'), ('http://bili2233.cn/AbC', f'https://m.bilibili.com/video/{BV}', f'video/{BV}'),
                              ('https://b23.tv/AbC', W + 'opus/998', 'opus/998'),
                              *((f'https://m.bilibili.com/{p}', '', p) for p in ('cheese/play/ep1', 'audio/au1', f'festival/2026?bvid={BV}', f'list/ml1?bvid={BV}', f'medialist/play/ml1/{BV}'))):
            with self.subTest(url):
                self.assertTrue(ie.suitable(url))
                self.assertEqual(self.run_ie('BilibiliShare', url, to)['url'], W + want)
                self.assertFalse(ie.suitable(W + want))              # 再认一次就没完没了了
        self.assertEqual(self.run_ie('BilibiliShare', 'https://b23.tv/AbC', 'https://live.bilibili.com/6')['url'], 'https://live.bilibili.com/6')
        for url in (f'{W}video/{BV}', f'https://bilibili.com/video/{BV}', 'https://m.bilibili.com/opus/1', 'https://m.bilibili.com/dynamic/1', W, 'https://m.bilibili.com/',
                    'https://b23.tv/', 'https://b23.tv.evil.com/a', 'https://space.bilibili.com/1', 'https://live.bilibili.com/h5/6'):
            self.assertFalse(ie.suitable(url), url)
        from app import bili_lists
        self.assertEqual(bili_lists.match('https://m.bilibili.com/space/123?from=search'), {'type': 'space', 'mid': '123'})

    def test_bilibili_sent_back(self):
        """换成内核认的写法，B站 又转回带语言的那一种：换过一次就停，不来回转个没完"""
        import io
        from yt_dlp.networking import Response
        asked, W = [], self.W

        def answer(self, req):
            url = getattr(req, 'url', req)
            asked.append(url)
            return Response(io.BytesIO(b'<html><title>x</title></html>'), url if '/zh-Hans/' in url else url.replace(W, W + 'zh-Hans/'), {'Content-Type': 'text/html'})
        with mock.patch.object(core.yt().YoutubeDL, 'urlopen', answer):
            for url in (f'{W}video/{self.BV}', f'https://m.bilibili.com/video/{self.BV}', 'https://m.bilibili.com/festival/abc'):
                asked.clear()
                with self.subTest(url), core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, self.assertRaisesRegex(Exception, 'Unsupported URL'):
                    ydl.extract_info(url, download=False)
                self.assertLess(len(asked), 10, url)

    def test_dead(self):
        """短链失效了、没复制完整：网站转到首页，或者原地说没有，不报错。以前说成「网站改版了」「网络连接失败」"""
        from app import explain
        home, login = 'https://www.xiaohongshu.com/explore', 'https://www.xiaohongshu.com/login?redirectPath=https%3A%2F%2Fwww.xiaohongshu.com%2F'
        for name, url, kw in (('BilibiliShare', 'https://b23.tv/AbC', {'to': 'https://b23.tv/AbC'}), ('BilibiliShare', 'https://b23.tv/AbC', {'to': 'https://b23.tv/AbC', 'status': 404}),
                              ('BilibiliShare', 'https://bili2233.cn/AbC', {'to': 'https://bili2233.cn/AbC'}), ('BilibiliShare', 'https://www.b23.tv/AbC', {'to': 'https://www.b23.tv/AbC'}),
                              ('KuaishouShare', 'https://v.kuaishouapp.com/s/AbC', {'to': 'https://www.kuaishou.com/new-reco'}), ('KuaishouShare', 'https://www.kuaishou.com/f/AbC', {'to': 'https://www.kuaishou.com/new-reco'}),
                              ('XiaoHongShuNote', 'http://xhslink.cn/o/AbC', {'to': home}), ('XiaoHongShuNote', 'http://xhslink.com/a/AbC', {'to': login + 'explore'}),
                              ('BilibiliShare', 'https://bili2233.cn/AbC', {'to': self.W}), ('XiaoHongShuNote', 'http://xhslink.com/a/AbC', {'to': home}),
                              ('XiaoHongShuNote', 'http://xhslink.com/a/AbC', {'stuck': home}), ('KuaishouShare', 'https://v.kuaishou.com/AbC', {'to': 'https://www.kuaishou.com/new-reco'}),
                              ('KuaishouShare', 'https://v.kuaishou.com/AbC', {'stuck': 'https://kuaishou.com/'})):
            with self.subTest(url, **kw), self.assertRaisesRegex(Exception, explain.DEAD_SHARE):
                self.run_ie(name, url, **kw)
        for name, url, kw, word in (('BilibiliShare', 'https://b23.tv/AbC', {'to': 'https://b23.tv/AbC', 'status': 502}, 'HTTP Error 502'),
                                    ('BilibiliShare', 'http://b23.tv/AbC', {'stuck': 'https://b23.tv/AbC/'}, 'Read timed out'),            # 只换成 https、多一个斜杠，不算转走了
                                    ('BilibiliShare', 'http://b23.tv/AbC', {'to': 'https://b23.tv/AbC/', 'body': b'{"code":-500}'}, '这次没有转到作品'),
                                    ('BilibiliShare', 'https://b23.tv/AbC', {'to': 'https://b23.tv/AbC', 'body': b'{"code":-500}'}, '这次没有转到作品'),            # 不是「没有」，是一时出错
                                    ('KuaishouShare', 'http://v.kuaishou.com/AbC', {'stuck': 'https://v.kuaishou.com/AbC/'}, 'Read timed out'),        # 短链自己就连不上：是网络的问题
                                    ('KuaishouShare', 'https://v.kuaishou.com/AbC', {'stuck': 'http://v.kuaishouapp.com/DefGhi'}, 'Read timed out'),            # 停在中间那一跳，也是
                                    ('BilibiliShare', 'https://b23.tv/AbC', {'stuck': self.W + 'video/' + self.BV}, 'Read timed out'),
                                    ('KuaishouShare', 'https://v.kuaishou.com/AbC', {'to': 'https://www.kuaishou.com/profile/3x'}, '快手的个人主页.*打开想下载的那个视频'),
                                    ('KuaishouShare', 'https://v.kuaishou.com/AbC', {'stuck': 'https://www.kuaishou.com/profile/3x'}, '快手的个人主页'),          # 主页打不开也知道是主页
                                    ('XiaoHongShuNote', 'http://xhslink.com/a/AbC', {'to': login + 'user%2Fprofile%2F' + self.NOTE}, '小红书的个人主页'),
                                    ('KuaishouShare', 'https://v.kuaishou.com/AbC', {'to': 'https://www.kuaishou.com/samecity/1'}, '不是作品'),
                                    ('XiaoHongShuNote', 'http://xhslink.com/a/AbC', {'to': f'https://www.xiaohongshu.com/user/profile/{self.NOTE}?a=1'}, '小红书的个人主页'),
                                    ('XiaoHongShuNote', 'http://xhslink.com/a/AbC', {'to': 'https://www.xiaohongshu.com/404?x=1'}, '笔记已删除')):
            with self.subTest(url, **kw), self.assertRaisesRegex(Exception, word):
                self.run_ie(name, url, **kw)

    def test_xiaohongshu_login(self):
        """转到登录页、验证页的，笔记的地址编了码跟在后面：说要登录，不说「网站改版了」「笔记已删除」"""
        for page in ('login', 'website-login/captcha'):
            to = f'https://www.xiaohongshu.com/{page}?redirectPath=https%3A%2F%2Fwww.xiaohongshu.com%2Fdiscovery%2Fitem%2F{self.NOTE}'
            with self.assertRaises(Exception) as got:
                self.run_ie('XiaoHongShuNote', 'http://xhslink.com/a/AbC', to, page=lambda url: '')
            self.assertTrue(core.needs_login(str(got.exception)), got.exception)
        with self.assertRaisesRegex(Exception, '小红书不让访问：IP存在风险，请切换'):            # 登录了也没用的，不叫人去登录
            self.run_ie('XiaoHongShuNote', 'http://xhslink.com/a/AbC', to.replace('/captcha?', '/error?error_msg=IP%E5%AD%98%E5%9C%A8%E9%A3%8E%E9%99%A9%EF%BC%8C%E8%AF%B7%E5%88%87%E6%8D%A2&'), page=lambda url: '')

    def test_kuaishou_from_abroad(self):
        """网络出口在国外：短链转到的电脑网页一直不回话，手机分享页也常常连不上，多试几次"""
        photo = {'caption': '标题', 'photoId': '3xtest', 'mainMvUrls': [{'url': 'https://x/v.mp4'}]}

        def page(url):
            asked.append(url)
            if url != phone:
                return False                    # 电脑网页打不开
            if asked.count(phone) < good:
                raise self.timed_out(url)
            return 'window.INIT_STATE = ' + json.dumps({'a': {'photo': photo}}) + ';'
        pc, phone = 'https://www.kuaishou.com/short-video/3xtest', 'https://m.gifshow.com/fw/photo/3xtest'
        for good in (1, 3):
            asked = []
            self.assertEqual(self.run_ie('KuaishouShare', 'https://v.kuaishou.com/AbC', stuck=pc + '?a=1', page=page)['title'], '标题')
            self.assertEqual((asked, self.waits), ([phone] * good, [8] * (good + 1)))
        good, asked = 4, []
        with self.assertRaisesRegex(Exception, 'timed out'):
            self.run_ie('KuaishouShare', pc, page=page)
        self.assertEqual((asked, self.waits), ([pc] + [phone] * 3, [8] * 4))
        with self.assertRaisesRegex(Exception, 'timed out'):            # 短链自己那一跳也多试（电脑网页版分享的 kuaishou.com/f/…）
            self.run_ie('KuaishouShare', 'https://www.kuaishou.com/f/AbC', stuck='https://www.kuaishou.com/f/AbC')
        self.assertEqual(self.waits, [8] * 3)
        for url in ('https://v.m.chenzhongtech.com/fw/photo/3xtest?a=1', 'https://m.kuaishou.com/fw/long-video/3xtest', phone):         # 网址里有编号：不用先打开它
            good, asked = 2, []
            self.assertTrue(core.yt().extractors.KuaishouShareIE.suitable(url))
            self.assertEqual(self.run_ie('KuaishouShare', url, stuck=url, page=page)['title'], '标题')
            self.assertEqual(asked, [pc, phone, phone])

        def refused(url):
            asked.append(url)
            raise core.yt().extractors.ExtractorError(why, cause=OSError(why))
        for why in ('HTTP Error 403: Forbidden', 'Failed to establish a new connection: [WinError 10061]'):         # 网站不让看、代理没开：不连着再问
            asked = []
            with self.assertRaises(Exception) as got:
                self.run_ie('KuaishouShare', 'https://v.kuaishou.com/AbC', stuck=pc, page=refused)
            self.assertIn(why, str(got.exception))
            self.assertEqual(asked, [phone])

    def test_where_it_got_stuck(self):
        """真的走一遍：短链转到的那一页不回话、不让看、连都连不上，都说得出停在哪里"""
        import socket
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            closed = f'http://127.0.0.1:{s.getsockname()[1]}/video/3'            # 等会儿没有人听

        def serve(h, _n):
            to = {'/short': '/video/1', '/short2': '/video/2', '/short3': closed}.get(h.path)
            if h.path == '/video/1':
                time.sleep(1.5)
                return
            h.send_response(302 if to else 403)
            if to:
                h.send_header('Location', to)
            h.send_header('Content-Length', '0')
            h.end_headers()
        ex, srv, video = core.yt().extractors, _Server(serve), (r'/video/',)
        self.addCleanup(srv.close)
        at = f'http://127.0.0.1:{srv.port}'
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            ie = ydl.get_info_extractor('KuaishouShare')
            for path, to in (('/short', at + '/video/1'), ('/short2', at + '/video/2'), ('/short3', closed)):
                self.assertEqual(ex._open_share(ie, at + path, timeout=0.4, halfway=video), (to, False))
            for path, halfway in (('/short', ()), ('/short', (r'/photo/',)), ('/video/1', video)):
                with self.assertRaisesRegex(Exception, 'timed out'):
                    ex._open_share(ie, at + path, timeout=0.4, halfway=halfway)


@needs('yt_dlp')
class BiliOwnNameTest(unittest.TestCase):
    """开着代理、出口在国外时，B站 把「自称浏览器」的一律拦下（412），报自己的名字就给看。解析走内核，评论、合集、列表走自己的会话，两边都要认"""

    def setUp(self):
        from app import bilibili
        self.asked, self.refuse = [], lambda path, own: not own

        def serve(h, _n):
            own = h.headers.get('User-Agent') == bilibili.OWN_NAME
            path = h.path.split('?')[0]
            self.asked.append((path, '自己' if own else '浏览器'))
            code = 302 if path == '/short' else 412 if self.refuse(path, own) else 200
            h.send_response(code)
            if code == 302:
                h.send_header('Location', '/video/1')
            h.send_header('Content-Length', '0')
            h.end_headers()
        srv = _Server(serve)
        self.at = f'http://127.0.0.1:{srv.port}'
        self.addCleanup(srv.close)
        for name, value in (('is_bilibili', lambda host: host == '127.0.0.1'), ('_own_name', threading.Event()), ('_settled', {}), ('load_cookies', lambda: [])):
            patch = mock.patch.object(bilibili, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.bilibili = bilibili

    def kernel(self, path):
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            try:
                return ydl.urlopen(self.at + path).status
            except Exception as e:  # noqa: BLE001
                return e.status

    def session(self, path):
        return self.bilibili._session_with_cookies().get(self.at + path, timeout=10).status_code

    def each(self):
        for ask in (self.kernel, self.session):
            self.asked.clear()
            self.bilibili._own_name.clear()
            self.bilibili._settled.clear()
            with self.subTest(ask.__name__):
                yield ask

    def test_fake_browser_is_refused(self):
        for ask in self.each():
            self.assertEqual((ask('/video/1'), self.asked), (200, [('/video/1', '浏览器'), ('/video/1', '自己')]))
            self.assertEqual((ask('/video/2'), self.asked[2:]), (200, [('/video/2', '自己')]))          # 记住了，不用再被拦一次

    def test_short_link(self):
        for ask in self.each():
            self.assertEqual(ask('/short'), 200)
            self.assertEqual(self.asked[-1], ('/video/1', '自己'))

    def test_one_session(self):
        """同一个会话接着问别的接口，也直接报自己的名字"""
        s = self.bilibili._session_with_cookies()
        self.assertEqual([s.get(self.at + p, timeout=10).status_code for p in ('/x/view', '/y/main')], [200, 200])
        self.assertEqual(self.asked, [('/x/view', '浏览器'), ('/x/view', '自己'), ('/y/main', '自己')])

    def test_really_too_often(self):
        """刚才还给、问多了才拦的：不换名字接着要，照样停下来"""
        for ask in self.each():
            self.refuse = lambda path, own: False
            self.assertEqual(ask('/video/1'), 200)
            self.refuse = lambda path, own: not own
            self.assertEqual(ask('/video/2'), 412)
            self.assertEqual(self.asked, [('/video/1', '浏览器'), ('/video/2', '浏览器')])
            self.assertEqual(ask('/short'), 412)                    # 短链转到的那一页也算
            self.assertEqual(self.asked[2:], [('/short', '浏览器'), ('/video/1', '浏览器')])

    def test_refused_either_way(self):
        self.refuse = lambda path, own: True
        for ask in self.each():
            self.assertEqual((ask('/video/1'), self.asked), (412, [('/video/1', '浏览器'), ('/video/1', '自己')]))
            self.assertFalse(self.bilibili._own_name.is_set())
            self.assertEqual((ask('/video/2'), self.asked[2:]), (412, [('/video/2', '浏览器')]))         # 报了名字也不给：十分钟里不再换着问
            self.bilibili._own_name.set()
            self.assertEqual((ask('/video/3'), self.asked[3:]), (412, [('/video/3', '自己')]))

    def test_uploads_need_a_login(self):
        """UP 主的投稿列表，没登录时报什么名字都不给：不多问"""
        s = self.bilibili._session_with_cookies()
        for login, names in (({}, ['浏览器']), ({'SESSDATA': 'x'}, ['浏览器', '自己'])):
            self.asked.clear()
            s.get(self.at + '/x/space/wbi/arc/search?mid=1', cookies=login, timeout=10)
            self.assertEqual([name for _path, name in self.asked], names)

    def test_other_sites(self):
        self.bilibili.is_bilibili = lambda host: False
        for ask in self.each():
            self.assertEqual((ask('/video/1'), self.asked), (412, [('/video/1', '浏览器')]))
            self.bilibili._own_name.set()               # B站 要报名字，不关别的网站的事（抖音评论的图片也用那个会话下载）
            self.assertEqual((ask('/video/1'), self.asked[1:]), (412, [('/video/1', '浏览器')]))


class BiliHostTest(unittest.TestCase):
    def test_hosts(self):
        from app import bilibili
        for host, yes in (('www.bilibili.com', True), ('api.bilibili.com', True), ('b23.tv', True), ('bili2233.cn', True), ('upos-sz-mirrorcos.bilivideo.com', False),
                          ('i0.hdslb.com', False), ('notbilibili.com', False), ('bilibili.com.evil.cn', False), ('', False), (None, False)):
            self.assertEqual(bilibili.is_bilibili(host), yes, host)


class TelegramRoutingTest(unittest.TestCase):
    """Telegram 链接交给 Telegram 部分（不交给视频解析）；文件夹名、卡片的键。"""

    def test_private_choices_and_images(self):
        from app import tg
        a = tg.link_key({'token': 'aa'})
        self.assertNotEqual(a, tg.link_key({'token': 'bb'}))
        self.assertNotEqual(a, tg.link_key({'username': 'aa'}))
        self.assertFalse(tg.is_tg_url(a))
        self.assertFalse(tg.has_tg_link(a))
        self.assertEqual('私聊', tg.peer_label('private'))
        self.assertEqual('图片', tg.KIND_NAMES['photo'])
        self.assertEqual('动图', tg.KIND_NAMES['gif'])
        self.assertEqual('1280×960', tg.item_meta({'kind': 'photo', 'width': 1280, 'height': 960}))
        self.assertEqual('480×640', tg.item_meta({'kind': 'file', 'mime': 'image/webp', 'width': 480, 'height': 640}))

    def test_tg_urls(self):
        from app import tg as tg_ui
        for u in ('https://t.me/zsygr222', 'https://t.me/zsygr222/3894', 't.me/s/durov/1', 'https://telegram.me/x_y',
                  'https://t.me/+AbCdEfGhIjKl', 'https://t.me/joinchat/AbCdEfGhIjKl', 'https://t.me/c/123/45'):
            self.assertTrue(tg_ui.is_tg_url(u), u)
        for u in ('https://t.me/addstickers/abc', 'https://t.me/share/url?url=x', 'https://www.youtube.com/watch?v=1',
                  'https://example.com/t.me/x'):
            self.assertFalse(tg_ui.is_tg_url(u), u)
        self.assertTrue(tg_ui.has_tg_link('这是频道：https://t.me/zsygr222（51w订阅者）'))
        self.assertFalse(tg_ui.has_tg_link('https://b23.tv/abc'))
        # 粘贴的整段文字里，Telegram 链接不能被当成视频链接去解析
        urls = [u for u in core.extract_urls('看 https://t.me/zsygr222/3894 和 https://b23.tv/abc') if not tg_ui.is_tg_url(u)]
        self.assertEqual(urls, ['https://b23.tv/abc'])

    def test_keys_and_dir_names(self):
        from app import tg as tg_ui
        self.assertEqual(tg_ui.link_key({'username': 'ZsyGR222'}), 'u:zsygr222/0')
        self.assertEqual(tg_ui.link_key({'username': 'a', 'post': 5}), 'u:a/5')
        self.assertEqual(tg_ui.link_key({'channel': 42}), 'c:42/0')
        self.assertEqual(tg_ui.safe_dir_name('a/b:c*?.'), 'a b c')
        self.assertEqual(tg_ui.safe_dir_name('CON'), '_CON')
        self.assertEqual(tg_ui.safe_dir_name(''), 'Telegram 频道')
        self.assertEqual(len(tg_ui.safe_dir_name('长' * 100)), 60)

    def test_history_has_telegram_section(self):
        from app import history
        h = history.History(os.path.join(_TMP, 'tg-history.db'))
        names = {s['name'] for s in h.sections() if s.get('builtin')}
        self.assertIn('Telegram', names)
        h.add_parse(history.PAN, 'tg:123', '某频道', 'Telegram', '', 'https://t.me/x', '视频 3', 3, 0)
        sec = next(s for s in h.sections() if s.get('platform') == 'telegram')
        self.assertTrue(any(r['pkey'] == 'tg:123' for r in h.parses(section=sec['id'])))
        # 从 2.5.x（数据库版本 4，没有 Telegram 分区）升级：打开时补上
        h.conn.execute("DELETE FROM sections WHERE platform='telegram'")
        h.conn.execute('PRAGMA user_version=4')
        h.conn.commit()
        h.conn.close()
        h = history.History(os.path.join(_TMP, 'tg-history.db'))
        self.assertTrue(any(s.get('platform') == 'telegram' for s in h.sections()))
        h.conn.close()


def core_pan_url(url):
    from app import pan
    return pan.is_pan_url(url)


class BiliSeasonPagesTest(unittest.TestCase):
    """B站 合集里某一集有分P时展开（1-8）"""

    def test_expand_multi_page_episode(self):
        from app import collection
        eps = [
            {'bvid': 'BV1aaaaaaaaa', 'title': '第一集', 'arc': {'duration': 60}, 'pages': [{'page': 1, 'part': 'x', 'duration': 60}]},
            {'bvid': 'BV1bbbbbbbbb', 'title': '第二集', 'pages': [{'page': 1, 'part': '上', 'duration': 30},
                                                                {'page': 2, 'part': '下', 'duration': 40}]},
        ]
        entries = collection._season_entries(eps)
        self.assertEqual([e['id'] for e in entries], ['BV1aaaaaaaaa', 'BV1bbbbbbbbb_p1', 'BV1bbbbbbbbb_p2'])
        self.assertNotIn('group', entries[0])
        self.assertEqual(entries[2]['group'], '第二集')
        self.assertEqual((entries[2]['no'], entries[2]['p']), (2, 2))
        self.assertEqual(entries[2]['url'], 'https://www.bilibili.com/video/BV1bbbbbbbbb/?p=2')
        col = {'kind': '合集', 'entries': entries, 'current': 2, 'episodes': 2}
        self.assertEqual(collection.position(col), '2/2 · P2')
        col['current'] = 0
        self.assertEqual(collection.position(col), '1/2')
        col['current'] = -1
        self.assertEqual(collection.position(col), '2 个')

    def test_page_from_short_link(self):
        from app import collection
        self.assertEqual(collection._page_of('https://b23.tv/abc', {'id': 'BV1MAaP6zEtP_p4'}), '4')
        self.assertEqual(collection._page_of('https://b23.tv/abc', {'webpage_url': 'https://www.bilibili.com/video/BV1/?p=3'}), '3')
        self.assertEqual(collection._page_of('https://www.bilibili.com/video/BV1/?p=2', {'id': 'BV1_p9'}), '2')
        self.assertEqual(collection._page_of('https://b23.tv/abc', {}), '1')


@needs('yt_dlp')
class DouyinPostsTest(unittest.TestCase):
    HOME = 'https://www.douyin.com/user/fake_writer'

    def setUp(self):
        self.ex = core.yt().extractors
        self.enterContext(mock.patch.object(self.ex, '_douyin_pace', self.ex._Pace(20, 4)))

    def test_urls(self):
        from app import explain
        self.assertIsNone(explain.wrong_page(self.HOME))
        ie = self.ex.DouyinUserIE
        for url in [self.HOME, self.HOME + '?tab=post', 'https://www.iesdouyin.com/share/user/fake_writer/?from=share']:
            self.assertTrue(ie.suitable(url))
            self.assertTrue(core.needs_queue(url))
            self.assertEqual(core.extract_urls('分享作者主页 ' + url + ' 。'), [url])
        for url in [self.HOME + '?modal_id=812', self.HOME + '?aweme_id=bad', self.HOME + '/likes',
                    self.HOME.replace('www.', 'other.'), 'https://www.douyin.com/video/812']:
            self.assertFalse(ie.suitable(url))

    @staticmethod
    def row(i, image=False):
        return dict(id=str(i), author='fake_writer', title='作品 ' + str(i), image=image,
                    cover='https://img.example.invalid/a.jpg', duration=12100, time=1704067200)

    def test_pages_and_stop(self):
        from app import collection, douyin_posts as posts
        first = dict(name='作者', total=8, more=True, items=[self.row(1), self.row(2, True), self.row(1)])
        following = dict(more=True, items=[self.row(2), self.row(3), dict(self.row(4), author='someone_else')])
        blocked = dict(block='verify', items=[])
        with mock.patch.object(posts, 'read', side_effect=[first, following, blocked]) as read:
            col = self.home()
            self.assertEqual(col['platform'], '抖音')
            self.assertEqual(col['title'], '作者')
            self.assertIn('2 / 8', collection.summary(col))
            a, b = col['entries']
            self.assertEqual((a['id'], a['duration'], a['date']), ('1', 12.1, '2024-01-01'))
            self.assertTrue(a['thumbnail'].startswith('https://'))
            self.assertEqual(b['url'], 'https://www.douyin.com/note/2')
            self.assertTrue(b['image'])
            self.assertIsNone(b['duration'])
            src, state = col['sources'][0], col['posts']
            self.assertEqual(state['next'], 2)
            seen = {a['url'], b['url']}
            rows, page = collection.post_page(src, state, seen)
            self.assertEqual([r['id'] for r in rows], ['3'])
            self.assertEqual((len(seen), state['next'], len(col['entries'])), (2, 2, 2))
            seen.add(rows[0]['url'])
            rows, end = collection.post_page(src, page, seen)
            self.assertEqual((rows, end['next']), ([], 0))
            self.assertIn('验证', end['note'])
            self.assertEqual(collection.post_page(src, end, seen), ([], end))
            self.assertEqual(read.call_count, 3)

    def home(self):
        from app import collection
        opts = dict(quiet=True, extract_flat='in_playlist', logger=core._Logger())
        info = core.extract(opts, self.HOME)
        return collection.from_playlist(info)

    def test_incomplete_empty_private_and_login(self):
        from app import douyin_posts as posts
        for payload, expected in [(dict(items=[], more=False), '没有公开作品'),
                                  (dict(items=[], block='login'), '登录'),
                                  (dict(items=[], block='private'), '私密')]:
            with mock.patch.object(posts, 'read', return_value=payload):
                with self.assertRaisesRegex(Exception, expected):
                    self.home()
        for block, expected in [('login', '登录'), ('', '公开'), ('limit', '频繁')]:
            with mock.patch.object(posts, 'read', return_value=dict(items=[self.row(1)], total=9, block=block, more=False)):
                col = self.home()
                self.assertEqual(col['posts']['next'], 0)
                self.assertIn(expected, col['posts']['note'])
                self.assertEqual(len(col['entries']), 1)

    def test_repeated_page_stops(self):
        from app import collection, douyin_posts as posts
        with mock.patch.object(posts, 'read', return_value=dict(items=[self.row(1)], total=9, more=True)):
            col = self.home()
            rows, page = collection.post_page(col['sources'][0], col['posts'], {col['entries'][0]['url']})
            self.assertFalse(rows)
            self.assertEqual(page['next'], 0)
            self.assertIn('没有新作品', page['note'])

    def test_android_sheet_and_continue(self):
        from app import douyin_posts as posts
        sys.path.insert(0, BRIDGE)
        import android_bridge as bridge
        import parse_results
        payload = dict(name='作者', items=[self.row(6, True)], more=True)
        with mock.patch.object(posts, 'read', side_effect=[payload, dict(items=[self.row(7)], more=False)]), \
                mock.patch.object(bridge, '_core', core), mock.patch.object(bridge, '_settings', core_settings):
            opts = dict(quiet=True, extract_flat='in_playlist', logger=core._Logger())
            info = core.extract(opts, self.HOME)
            sheet = bridge._playlist_result(info, self.HOME, None, None)['playlist']
            self.addCleanup(parse_results.release_result, sheet['key'])
            self.assertEqual(sheet['posts']['next'], 2)
            self.assertTrue(sheet['entries'][0]['image'])
            result = json.loads(bridge.collection_more(sheet['key'], sheet['source'], json.dumps(sheet['posts']),
                                                       sheet['entries'][0]['url']))
            self.assertEqual(result['entries'][0]['id'], '7')
            self.assertEqual(result['posts']['next'], 0)
            self.assertEqual(len(sheet['entries']), 1)

    def test_late_result_replayed(self):
        self._replay(True)

    def test_frozen_in_background(self):
        """手机切到后台，软件和网页一起停住：回来接着等，停住的那段不算。网页真的不给了，还是等 22 秒就停"""
        from app import douyin_posts as posts
        now, frozen, ready = [0.0], {}, {}

        class Phone:
            openPosts, closePosts = mock.Mock(return_value=True), mock.Mock()

            def readPosts(_self, key, js):
                n = int(js.split('const n = ')[1].split(',')[0])
                if n in frozen:
                    now[0] += frozen.pop(n)
                    return ''
                if now[0] < ready.setdefault(n, now[0] + 2) or n > 5:
                    return ''
                return json.dumps(dict(items=[self.row(n * 10 + i) for i in range(9)], more=True))

        def run(**stops):
            now[0] = 0.0
            ready.clear(), frozen.update({int(k[1:]): v for k, v in stops.items()})
            clock = types.SimpleNamespace(monotonic=lambda: now[0], time=lambda: 1700000000, sleep=lambda s: now.__setitem__(0, now[0] + s))
            with mock.patch.multiple(posts, phone=Phone(), time=clock), mock.patch.object(self.ex._douyin_pace, 'wait'), \
                    mock.patch.object(posts.threading, 'Timer'):
                rows, state = posts.first('fake_writer', {})
                seen, spent = {r['url'] for r in rows}, 0
                while state['next']:
                    spent = -now[0]
                    more, state = posts.more('fake_writer', state, seen)
                    seen |= {r['url'] for r in more}
                    spent += now[0]
                return len(seen), state['note'], round(spent)
        end = posts._MESSAGES['timeout']
        for stops in ({}, dict(p1=60), dict(p3=25), dict(p2=60, p4=600)):
            self.assertEqual(run(**stops), (45, end, 22), stops)

    @needs('PySide6')
    def test_dialog_stop_continue_and_choose_mixed(self):
        import os
        import time
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QPixmap
        from PySide6.QtWidgets import QApplication, QWidget
        import shiboken6
        from app import douyin_posts as posts
        from app.episode_dialog import EpisodeDialog
        app = QApplication.instance() or QApplication([])
        parent = QWidget()
        parent.thumbs = mock.Mock()
        parent.thumbs.get.return_value = QPixmap(36, 36)
        self.addCleanup(shiboken6.delete, parent)
        with mock.patch.object(posts, 'read', return_value=dict(items=[self.row(1), self.row(2)], more=True)):
            col = self.home()
        def page(source, state, seen):
            return posts._parse(source['uid'], state['session'], state['next'], dict(items=[self.row(3, True)]), seen)
        dlg = EpisodeDialog(col, parent=parent, post_loader=page)
        dlg.show()
        app.processEvents()
        self.assertFalse(dlg.list.item(0).icon().isNull())
        dlg._toggle(dlg.list.item(1))
        dlg.all_posts.click()
        dlg.stop.click()
        self.assertEqual(len(dlg.entries), 2)
        dlg.more.click()
        end = time.monotonic() + 3
        while dlg._reading and time.monotonic() < end:
            app.processEvents()
            time.sleep(.01)
        self.assertEqual(len(dlg.entries), 3)
        self.assertEqual(dlg.list.item(1).checkState(), Qt.Checked)
        self.assertIn('图文', dlg.list.item(2).text())
        dlg._toggle(dlg.list.item(2))
        dlg.ok.click()
        self.assertEqual([e['id'] for e in dlg.selected], ['2', '3'])

    def test_late_final_page_replayed(self):
        self._replay(False)

    def _replay(self, more):
        from app import douyin_posts as posts
        tab = mock.Mock()
        tab.readPosts.side_effect = [json.dumps(dict(items=[self.row(i)], more=i == 1 or more)) for i in (1, 2)]
        with mock.patch.object(posts, 'phone', tab):
            rows, first = posts.first('fake_writer', {})
            self.addCleanup(posts._close, first['session'])
            seen = {rows[0]['url']}
            ignored = posts.more('fake_writer', first, seen)
            self.assertEqual(posts.more('fake_writer', first, seen), ignored)
            self.assertEqual(tab.readPosts.call_count, 2)
            self.assertEqual(first['next'], 2)
            if not more:
                tab.closePosts.assert_called_once()
        # 手机上开的也是电脑版网页；没有显示出来的网页组件慢慢滚是不会动的，要直接跳
        self.assertEqual(tab.openPosts.call_args.args, (first['session'], 'https://www.douyin.com/user/fake_writer', posts.OBSERVE, ''))
        self.assertIn("behavior:'instant'", tab.readPosts.call_args.args[1])
        self.assertEqual(posts.glide(), 'smooth')


@needs('yt_dlp')
class DouyinMixTest(unittest.TestCase):
    """抖音合集 / 短剧（3-4）：模拟接口返回，不联网"""

    def _ie(self, pages):
        from app.extractors import DouyinMixIE
        import yt_dlp
        ie = DouyinMixIE(yt_dlp.YoutubeDL({'quiet': True}))
        calls = []

        def fake_json(url, vid, note=None, headers=None, query=None, fatal=True, **kw):
            calls.append((url, dict(query or {})))
            if url.endswith('/mix/detail/'):
                return {'mix_info': {'mix_name': '求生之路版', 'desc': '简介', 'author': {'nickname': '作者'},
                                     'statis': {'updated_to_episode': 3}}}
            if url.endswith('/playlet/detail/'):
                return {'playlet_info': {'playlet_name': '合集 · 丝丝小课堂', 'total_episode': 2}}
            return pages[int((query or {}).get('cursor', 0))]
        ie._download_json = fake_json
        return ie, calls

    def test_mix_pages(self):
        a = lambda i, d=1000: {'aweme_id': str(i), 'desc': f'第{i}个\n #标签', 'duration': d}  # noqa: E731
        pages = {0: {'aweme_list': [a(11), a(12)], 'cursor': 2, 'has_more': 1,
                     'item_id_to_episode': '{"11": 1, "12": 2}'},
                 2: {'aweme_list': [a(12), a(13, 0)], 'cursor': 4, 'has_more': 0, 'item_id_to_episode': '{"13": 3}'}}
        ie, calls = self._ie(pages)
        info = ie._real_extract('https://www.iesdouyin.com/share/mix/detail/76/?schema_type=24')
        self.assertEqual((info['_type'], info['title'], info['vd_kind'], info['uploader']), ('playlist', '求生之路版', '合集', '作者'))
        es = info['entries']
        self.assertEqual([e['id'] for e in es], ['11', '12', '13'])            # 翻页时重复的那个只留一次
        self.assertEqual([e['episode_number'] for e in es], [1, 2, 3])
        self.assertEqual(es[0]['url'], 'https://www.douyin.com/video/11')
        self.assertEqual((es[0]['title'], es[0]['duration']), ('第11个 #标签', 1.0))
        self.assertIsNone(es[2]['duration'])
        self.assertEqual([q.get('cursor') for u, q in calls if 'mix/aweme' in u], [0, 2])
        from app import collection
        col = collection.from_playlist(info)
        self.assertEqual((col['kind'], col['uploader'], [e.get('no') for e in col['entries']]), ('合集', '作者', [1, 2, 3]))

    def test_playlet_and_cursor_guard(self):
        pages = {0: {'aweme_list': [{'aweme_id': '5', 'desc': 'x', 'playlet_info': {'statis': {'current_episode': 1}}}],
                     'cursor': 0, 'has_more': True}}       # 游标不前进：不能死循环
        ie, calls = self._ie(pages)
        info = ie._real_extract('https://www.iesdouyin.com/share/playlet/detail/99/')
        self.assertEqual((info['title'], info['vd_kind'], len(info['entries'])), ('丝丝小课堂', '短剧', 1))
        self.assertEqual(info['entries'][0]['episode_number'], 1)
        self.assertEqual(len([u for u, q in calls if 'item/list' in u]), 1)

    def drama(self):
        from app import collection
        items = [dict(aweme_id=str(700 + n), desc='同一文案', playlet_info={'statis': {'current_episode': n}})
                 for n in (85, 1, 84)]
        ie, _ = self._ie({0: {'aweme_list': items}})
        pl = ie._real_extract('https://www.iesdouyin.com/share/playlet/detail/99/')
        pl['playlist_count'] = 85
        return collection.from_playlist(pl)

    def test_playlet_titles(self):
        from app import collection
        col = self.drama()
        self.assertEqual([e['title'] for e in col['entries']], ['第85集 同一文案', '第01集 同一文案', '第84集 同一文案'])
        self.assertEqual(col['episodes'], 85)
        self.assertEqual(collection.playlet_title('某剧 第84集 特别篇', 84, 85), '第84集 某剧 特别篇')
        self.assertEqual(collection.playlet_title('第2集 大结局', 2, 105), '第002集 大结局')
        self.assertLess(collection.playlet_title('剧', 2, 85), collection.playlet_title('剧', 10, 85))
        sparse = [dict(id=str(i), url=f'https://www.douyin.com/video/{i}', title='剧', episode_number=i)
                  for i in (2, 10, 102)]
        entries = collection.from_playlist(dict(vd_kind='短剧', entries=sparse))['entries']
        self.assertEqual([e['title'] for e in entries], ['第002集 剧', '第010集 剧', '第102集 剧'])
        for kind, no in [('合集', 7), ('短剧', 0), ('短剧', None), ('播放列表', 99)]:
            entry = dict(id='701', title='原文', url='https://www.douyin.com/video/701', episode_number=no)
            e, = collection.from_playlist(dict(vd_kind=kind, entries=[entry]))['entries']
            self.assertNotIn('playlet', e)
            self.assertEqual(e['title'], '原文')

    def test_single_playlet(self):
        from app.extractors import DouyinShareIE
        import yt_dlp
        ie = DouyinShareIE(yt_dlp.YoutubeDL({'quiet': True}))
        ie._extract_formats = lambda *a: []
        for aid, no, expected in [('701', 1, '第01集 原文'), ('789', 1, '原文'), ('701', None, '原文')]:
            ie._fetch_item = lambda *_: dict(aweme_id=aid, desc='原文', playlet_info={
                'statis': {'current_episode': no}, 'total_episode': 85})
            self.assertEqual(ie._real_extract('https://www.douyin.com/video/701')['title'], expected)

    @needs('PySide6')
    def test_choose_playlet(self):
        from app import results_page as page
        col = self.drama()
        for auto, indices in [(True, (2, 0)), (False, (1,))]:
            host = mock.Mock(rows={}, fresh=False)
            host._submit_urls = types.MethodType(page.ResultsPage._submit_urls, host)
            def new(url, at):
                host.rows[at] = page.ResultRow(at, url)
                return at
            host._new_row = new
            with mock.patch.object(page, 'EpisodeDialog') as dlg, mock.patch.object(page, 'QTimer'):
                dlg.return_value.selected = [col['entries'][i] for i in indices]
                dlg.return_value.auto_download = auto
                page.ResultsPage._choose_episodes(host, col)
            self.assertEqual(len(host.rows), len(indices))
            for token, row in host.rows.items():
                aid = row.url.split('/')[-1]
                info = dict(id=aid, title='同一文案', webpage_url=row.url, extractor_key='DouyinShare')
                video = core.ParsedVideo(row.url, info, info['title'], '抖音', 1, '', [])
                page.ResultsPage._on_parsed(host, token, video)
                expected = f'第{int(aid) - 700:02}集 同一文案'
                self.assertEqual((video.title, video.info['title']), (expected, expected))
                self.assertEqual(host._record_parse.call_args.args[2], expected)
            self.assertEqual(host._download_row.call_count, len(indices) if auto else 0)

    def test_phone_playlet(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        import parse_results
        from app.history import History
        h = History(':memory:')
        self.addCleanup(h.conn.close)
        e = self.drama()['entries'][2]
        info = dict(id=e['id'], title='同一文案', webpage_url=e['url'], extractor_key='DouyinShare',
                    formats=[dict(format_id='v', url='http://127.0.0.1:9/v', ext='mp4', vcodec='avc1', height=720)])
        with mock.patch.object(b, '_core', core), mock.patch.object(b, '_history', h), \
                mock.patch.object(b, '_settings', core_settings), mock.patch.object(core, 'extract', return_value=info):
            hint = json.dumps(e.get('playlet') or {})
            r = json.loads(b.parse(e['url'], False, None, hint))
            self.addCleanup(parse_results.release_result, r['key'])
            self.assertEqual(r['title'], '第84集 同一文案')
            self.assertEqual(parse_results.video(r['key'])[0]['title'], r['title'])
            self.assertEqual(h.parses()[0]['title'], r['title'])
            b.history_add(r['key'], r['options'][0]['choice'], 'content://test/84', 100)
            self.assertEqual(h.recent()[0]['title'], r['title'])
            info['id'] = '785'
            self.assertIn('error', json.loads(b.parse(e['url'], False, None, hint)))

    def test_empty_mix(self):
        from yt_dlp.utils import ExtractorError
        ie, _ = self._ie({0: {'aweme_list': [], 'has_more': 0}})
        with self.assertRaises(ExtractorError):
            ie._real_extract('https://www.douyin.com/collection/76')

    def test_urls(self):
        from app.extractors import DouyinMixIE, DouyinShareIE
        self.assertTrue(DouyinMixIE.suitable('https://www.iesdouyin.com/share/mix/detail/7617836893459204122/?a=1'))
        self.assertTrue(DouyinMixIE.suitable('https://www.iesdouyin.com/share/playlet/detail/7672675170637350912/'))
        self.assertTrue(DouyinMixIE.suitable('https://www.douyin.com/collection/7617836893459204122'))
        self.assertFalse(DouyinMixIE.suitable('https://www.douyin.com/video/7585423646034873642'))
        self.assertTrue(DouyinShareIE.suitable('https://www.douyin.com/video/7585423646034873642'))

    def test_video_in_mix_chip(self):
        from app import collection
        info = {'extractor_key': 'DouyinShare', 'id': '12',
                'douyin_mix': {'id': '76', 'title': '求生之路版', 'no': 2, 'total': 120}}
        col = collection.probe(info, 'https://v.douyin.com/x/', None)
        self.assertEqual((col['kind'], col['entries'], col['lazy']),
                         ('合集', None, 'https://www.iesdouyin.com/share/mix/detail/76/'))
        self.assertEqual(collection.position(col), '2/120')
        # 点「选集」时才读整个合集，读完按 ID 找到当前这集
        flat = {'title': '求生之路版', 'vd_kind': '合集',
                'entries': [{'url': f'https://www.douyin.com/video/{i}', 'id': str(i), 'episode_number': i - 10}
                            for i in (11, 12, 13)]}
        collection.load_lazy(col, lambda u: flat)
        self.assertEqual((col['current'], collection.position(col)), (1, '2/120'))
        self.assertIsNone(collection.probe({'extractor_key': 'DouyinShare', 'id': '1'}, 'u', None))
        self.assertEqual(collection.position({'kind': '频道视频', 'entries': None}), '')


class AndroidMultiVideoTest(unittest.TestCase):
    """手机版：一个链接里有好几个完整的视频（一条推文里的几个视频 / 动图）要直接变成几个解析结果，
    不能再弹出一个点了也解析不出来的选集；YouTube 播放列表这种只有地址的照旧弹选集"""

    def test_full_entries_become_videos(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b

        class _Ydl:
            @staticmethod
            def sanitize_info(info, remove=False):
                return dict(info)

        class _Core:
            @staticmethod
            def yt():
                return type('yt', (), {'YoutubeDL': _Ydl})

            @staticmethod
            def platform_name(info):
                return 'YouTube'

        saved = (b._core, b._video_result)
        b._core = _Core
        b._video_result = lambda info, url, s, logger, probe=True: {'key': info['id'], 'probe': probe}
        try:
            tweet = {'title': '推文', 'entries': [
                {'id': 'a', 'url': 'https://video.twimg.com/tweet_video/a.mp4', 'formats': [{'ext': 'mp4'}]},
                {'id': 'b', 'url': 'https://video.twimg.com/tweet_video/b.mp4', 'formats': [{'ext': 'mp4'}]},
                None]}
            r = b._playlist_result(tweet, 'https://x.com/u/status/1', None, None)
            self.assertEqual([v['key'] for v in r['videos']], ['a', 'b'])
            self.assertFalse(any(v['probe'] for v in r['videos']))     # 每个视频不再去查所属合集
            self.assertNotIn('playlist', r)
            flat = {'title': '播放列表', 'entries': [
                {'_type': 'url', 'id': 'v1', 'url': 'https://www.youtube.com/watch?v=v1', 'ie_key': 'Youtube'},
                {'_type': 'url', 'id': 'v2', 'url': 'https://www.youtube.com/watch?v=v2', 'ie_key': 'Youtube'}]}
            r = b._playlist_result(flat, 'https://www.youtube.com/playlist?list=x', None, None)
            self.assertNotIn('videos', r)
            self.assertEqual([e['url'] for e in r['playlist']['entries']],
                             ['https://www.youtube.com/watch?v=v1', 'https://www.youtube.com/watch?v=v2'])
            self.assertIn('error', b._playlist_result({'entries': []}, 'u', None, None))
        finally:
            b._core, b._video_result = saved
