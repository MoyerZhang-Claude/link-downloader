"""解析过的链接留一份，再解析时直接用（app/parse_cache.py，两端共用）。
界面上的在 test_gui_smoke.py、ParseCacheTest.kt；手机桥的那一半也在这里。"""
import copy
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from testkit import BRIDGE, needs
from app import collection, core, explain, fastdl, login_check, parse_cache
from app.history import video_key
from app.parse_cache import ParseCache, link_key
from . import _TMP
from .support import _cookie, core_settings

HOUR, DAY = 3600, 86400
BILI, DOUYIN, TUBE = 'https://www.bilibili.com/video/BV1xx411c7mD', 'https://www.douyin.com/video/7000000000000000001', 'https://www.youtube.com/watch?v=aaaaaaaaaaa'


def _info(url=DOUYIN, key='DouyinShare', at='', **more):
    """at：视频的地址。抖音的平时是播放入口，不过期；封面的地址管十四天"""
    at = at or ('https://aweme.snssdk.com/aweme/v1/play/?video_id=1&ratio=1080p' if key == 'DouyinShare' else 'https://cdn.example/1.mp4?sign=1')
    return {'id': '1', 'title': '标题 😀', 'extractor_key': key, 'webpage_url': url, 'cookies': 'sessionid=secret',
            'thumbnail': f'https://p3.example/1.jpeg?lk3s=1&x-expires={int(time.time()) + 14 * DAY}&x-signature=a', 'formats': [
                {'format_id': 'v', 'url': at, 'ext': 'mp4', 'vcodec': 'avc1', 'acodec': 'mp4a', 'height': 1080, 'width': 1920, 'cookies': 'sessionid=secret'}], **more}


class LinkKeyTest(unittest.TestCase):
    def test_same_work(self):
        """分享、打开的方式不一样，多出来的统计参数：去掉了是同一个"""
        for plain, *others in (
                (BILI, BILI + '/', BILI + '/?spm_id_from=333.1007.tianma.1-1-1.click&vd_source=abc', BILI + '?share_source=copy_web&share_medium=android&unique_k=x&ts=1700000000'),
                (BILI + '?p=2', BILI + '/?p=2&vd_source=abc', BILI + '?share_source=copy_web&p=2'),
                (TUBE, TUBE + '&si=abc&feature=shared', 'HTTPS://WWW.YouTube.com/watch?si=x&v=aaaaaaaaaaa', TUBE + '&utm_source=chatgpt.com'),
                ('https://youtu.be/aaaaaaaaaaa', 'https://youtu.be/aaaaaaaaaaa?si=abc'),
                ('https://x.com/a/status/1', 'https://x.com/a/status/1?s=20&t=abc', ' https://x.com/a/status/1 '),
                ('https://www.tiktok.com/@a/video/1', 'https://www.tiktok.com/@a/video/1?is_from_webapp=1&sender_device=pc', 'https://www.tiktok.com/@a/video/1?_r=1&_t=abc'),
                ('https://www.instagram.com/reel/abc', 'https://www.instagram.com/reel/abc/?igsh=xyz'),
                ('https://v.douyin.com/abc', 'https://v.douyin.com/abc/'),
                ('https://b23.tv/abc?p=2', 'https://b23.tv/abc/?share_medium=android&p=2&share_source=copy_link'),
                ('https://example.com/a?id=3', 'https://example.com/a?utm_source=x&id=3&utm_medium=y&fbclid=z')):
            for other in others:
                with self.subTest(other):
                    self.assertEqual(link_key(plain), link_key(other))

    def test_different_works(self):
        """拿不准的一律算两个：多解析一次没关系，认错了会下错东西"""
        for one, two in (
                ('https://music.163.com/#/song?id=1', 'https://music.163.com/#/song?id=2'),         # 作品写在 # 后面的网站
                (BILI + '?p=1', BILI + '?p=2'), (BILI, BILI + '?p=2'), (BILI, BILI.replace('mD', 'md')),
                ('https://b23.tv/abc?p=2', 'https://b23.tv/abc?p=3'), ('https://bili2233.cn/abc', 'https://bili2233.cn/abc?p=2'),
                (TUBE, TUBE.replace('aaaaaaaaaaa', 'aaaaaaaaaaA')), (TUBE, TUBE + '&list=PL1'),
                ('https://example.com/play?from=1', 'https://example.com/play?from=2'),             # 别的网站里这几个字不一定是统计用的
                ('https://example.com/play?t=1&s=1', 'https://example.com/play?t=2&s=1'),
                ('https://example.com/a?n=%C4%E3', 'https://example.com/a?n=%BA%C3'),               # 不是 UTF-8 的编码，不能先解开再比
                ('https://example.com/a', 'https://example.com/a/'), ('https://example.com/a', 'https://example.com/A'),
                ('https://example.com/a', 'http://example.com/a'), ('https://example.com/a', 'https://example.com:8443/a'),
                ('https://example.com/a?b', 'https://example.com/a?b='),
                # 复制时 & 变成了 &amp;、编号少了一截：后面的参数一个也不能去掉，不然谁和谁都一样
                ('https://www.youtube.com/watch?app=desktop&amp;v=aaaaaaaaaaa', 'https://www.youtube.com/watch?app=desktop&amp;v=bbbbbbbbbbb'),
                ('https://www.youtube.com/watch?x=1', 'https://www.youtube.com/watch?x=2'), ('https://youtu.be/feed?x=1', 'https://youtu.be/feed?x=2')):
            with self.subTest(two):
                self.assertNotEqual(link_key(one), link_key(two))
        self.assertEqual(link_key('https://[bad/1'), 'https://[bad/1')


class ParseCacheTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'parsed.db')
        self.minutes, self.now, self.logins = 1440, time.time(), {}
        self.enterContext(mock.patch.object(parse_cache, 'time', mock.Mock(time=lambda: self.now)))

    def open(self):
        cache = ParseCache(self.path, lambda: self.minutes, lambda: self.logins)
        self.addCleanup(cache.close)
        cache.load()
        return cache

    def again(self, cache):
        """关掉软件再打开"""
        cache.close()
        return self.open()

    def test_comes_back(self):
        """存下的，关掉再打开也还在；哪一刻解析的跟着回来。没存过的不建文件，问有没有时不碰磁盘"""
        cache = self.open()
        self.assertEqual((cache.has(DOUYIN), cache.get(DOUYIN), cache.sweep(), cache.forget('douyin.com'), os.path.exists(self.path)), (False, None, None, None, False))
        col = {'kind': '合集', 'title': '某合集', 'current': 0, 'entries': None, 'lazy': 'https://www.douyin.com/collection/1'}
        self.assertTrue(cache.put('https://v.douyin.com/abc/', [(_info(), '4K')], col))
        was, self.now = self.now, self.now + 3600
        cache = self.again(cache)
        with mock.patch.object(cache, '_open', side_effect=AssertionError('界面线程不能碰磁盘')):
            self.assertTrue(cache.has('https://v.douyin.com/abc/'))
            self.assertFalse(cache.has('https://v.douyin.com/abd/'))
        got = cache.get('https://v.douyin.com/abc/')
        self.assertEqual((got.at, got.col, got.videos[0][0]['title'], got.videos[0][1]), (was, col, '标题 😀', '4K'))
        self.assertIsNot(got.videos[0][0], cache.get('https://v.douyin.com/abc/').videos[0][0])        # 每次都是新的一份，界面改了不影响存着的
        with open(self.path, 'rb') as f:
            self.assertNotIn(b'secret', f.read())
        self.assertNotIn('secret', json.dumps(got.videos))

    def test_same_work_from_another_link(self):
        """短链接解析过的，从选集里勾、从历史记录里点（都是作品自己的地址），认得到；又解析了一次的用新的"""
        cache = self.open()
        cache.put('https://v.douyin.com/abc/', [(_info(), '')])
        self.assertTrue(cache.has(DOUYIN) and cache.has(DOUYIN, probe=False))
        self.now += 60
        cache.put(DOUYIN, [(_info(title='新的'), '')])
        self.assertEqual(cache.get(DOUYIN).videos[0][0]['title'], '新的')
        self.assertEqual(self.again(cache).count(), 2)
        cache.put(DOUYIN + '/', [(_info(title='更新的'), '')])
        self.assertEqual((cache.count(), cache.get(DOUYIN).videos[0][0]['title']), (2, '更新的'))
        self.assertEqual(cache.get('https://v.douyin.com/abc/').videos[0][0]['title'], '更新的')        # 再贴原来的短链接，也是新的那份

    def test_collection_belongs_to_the_link(self):
        """贴的链接带着播放列表，挂的就是那个播放列表。单独贴这个视频时不能把它带出来；从选集里勾的不看所属合集，照样能用"""
        cache = self.open()
        cache.put(TUBE + '&list=PL1', [(_info(TUBE, 'Youtube'), '')], {'kind': '播放列表', 'title': 'PL1', 'entries': [{'url': TUBE}]})
        self.assertEqual((cache.has(TUBE + '&list=PL1'), cache.has(TUBE), cache.has(TUBE, probe=False)), (True, False, True))
        self.assertIsNone(cache.get(TUBE, probe=False).col)
        cache.put('https://youtu.be/aaaaaaaaaaa?si=x', [(_info(TUBE, 'Youtube'), '')], {'kind': '频道视频', 'title': '频道', 'entries': None})
        self.assertEqual(cache.get(TUBE).col['title'], '频道')

    def test_playlist_keeps_its_own_collection(self):
        """先贴带播放列表的链接，再贴同一视频的短链接。重新打开后，两种选集各用各的。"""
        cache, url = self.open(), TUBE + '&list=PL1'
        cache.put(url, [(_info(TUBE, 'Youtube'), '')], {'kind': '播放列表', 'title': 'PL1', 'entries': [{'url': TUBE}]})
        self.now += 60
        cache.put('https://youtu.be/aaaaaaaaaaa', [(_info(TUBE, 'Youtube', title='新版'), '')], {'kind': '频道视频', 'title': '频道', 'entries': None})
        cache = self.again(cache)
        self.assertEqual(cache.get(url + '&si=abc').col['title'], 'PL1')
        self.assertEqual(cache.get(TUBE).col['title'], '频道')
        self.assertEqual(cache.get(url, probe=False).videos[0][0]['title'], '新版')

    def test_unprobed_playlist_cannot_borrow_channel(self):
        """没查到指定的播放列表，下次粘贴要重新查。从选集里勾的不需要这一步。"""
        cache, url = self.open(), TUBE + '&list=PL1'
        cache.put(TUBE, [(_info(TUBE, 'Youtube'), '')], {'kind': '频道视频', 'title': '频道', 'entries': None})
        cache.put(url, [(_info(TUBE, 'Youtube'), '')], probe=False)
        self.assertFalse(cache.has(url))
        self.assertIsNone(cache.get(url))
        self.assertTrue(cache.has(url, probe=False))

    def test_without_collection(self):
        """从选集里勾的，解析时没查所属的合集。B站、YouTube 要另外去问，直接贴链接时不能用它；抖音的就写在作品里，别的网站没有合集，照样能用：
        一整个合集解析完，第二天从历史记录里点一个，不该再去问抖音"""
        cache = self.open()
        for url, key in ((BILI, 'BiliBili'), (TUBE, 'Youtube')):
            cache.put(url, [(_info(url, key), '')], probe=False)
            self.assertEqual((cache.has(url), cache.get(url), cache.has(url, probe=False)), (False, None, True), url)
        cache.put(DOUYIN, [(_info(douyin_mix={'id': '9', 'title': '某合集', 'no': 2, 'total': 84}), '')], probe=False)
        self.assertEqual((cache.get(DOUYIN).col['title'], cache.get(DOUYIN).col['no'], cache.get(DOUYIN, probe=False).col), ('某合集', 2, None))
        note = 'https://www.xiaohongshu.com/explore/' + '1' * 24
        cache.put(note, [(_info(note, 'XiaoHongShuNote'), '')], probe=False)
        self.assertEqual((cache.has(note), cache.get(note).col), (True, None))

    def test_other_sites_work_is_not_mixed(self):
        """网页里嵌着别的网站的视频：标题常常是这个网页自己的，直接贴那个视频时不用它。一个链接里好几个视频的、没有专门解析器的，也只认原来的链接"""
        cache = self.open()
        page = 'https://news.example.com/1'
        cache.put(page, [(_info(TUBE, 'Youtube'), '')])
        cache.put('https://x.com/a/status/1', [(_info('https://x.com/a/status/2', 'Twitter'), ''), (_info('https://x.com/a/status/2', 'Twitter'), '')])
        cache.put('https://example.com/1', [(_info('https://example.com/2', 'Generic'), '')])
        self.assertTrue(cache.has(page) and cache.has('https://x.com/a/status/1') and cache.has('https://example.com/1'))
        self.assertFalse(cache.has(TUBE, probe=False) or cache.has('https://x.com/a/status/2', probe=False) or cache.has('https://example.com/2', probe=False))
        self.assertEqual(len(cache.get('https://x.com/a/status/1').videos), 2)
        cache.forget('youtube.com')         # 视频是 YouTube 的：换了 YouTube 账号，网页上的这一份也不算数
        self.assertFalse(cache.has(page))

    def test_cleaned_on_time(self):
        """过了设置里定的时间就不用了，清的时候文件里也不留；改短了马上照新的来；「不留」的不存"""
        cache = self.open()
        cache.put(DOUYIN, [(_info(), '')])
        self.now += DAY - 1
        cache.put(BILI, [(_info(BILI, 'BiliBili'), '')])
        self.assertTrue(cache.has(DOUYIN))
        self.now += 2
        self.assertEqual((cache.has(DOUYIN), cache.get(DOUYIN), cache.count()), (False, None, 2))
        cache.sweep()
        self.assertEqual((cache.count(), cache.has(BILI)), (1, True))
        with mock.patch.object(cache, '_open', side_effect=AssertionError('没有要清的，不碰磁盘')):
            cache.sweep()
        self.minutes = 5
        self.now += 301
        self.assertFalse(cache.has(BILI))
        self.assertEqual(self.again(cache).count(), 0)
        size = os.path.getsize(self.path)
        self.minutes = 0
        self.assertFalse(cache.put(DOUYIN, [(_info(), '')]) or cache.has(DOUYIN))
        self.assertLessEqual(size, 16384)

    def test_just_published(self):
        """刚发布的视频，更清楚的几档常常要过几个小时网站才转好：最多只留一小时"""
        cache = self.open()
        cache.put(TUBE, [(_info(TUBE, 'Youtube', timestamp=self.now - 600), '')])
        cache.put(BILI, [(_info(BILI, 'BiliBili', timestamp=self.now - 2 * DAY), '')])
        self.now += 3500
        self.assertTrue(cache.has(TUBE) and cache.has(BILI))
        self.now += 200
        self.assertEqual((cache.has(TUBE), cache.has(BILI)), (False, True))

    def test_motion_source_expires_before_its_cover(self):
        cache = self.open()
        post = 'https://www.kuaishou.com/short-video/3xalbum'
        for key in ('url', 'h264'):
            clip = {'url': 'https://files.example/clip.mp4'}
            clip[key] = 'https://files.example/motion.mp4?x-expires=' + str(int(self.now) + HOUR)
            info = _info(post, 'KuaishouShare', thumbnail=None, formats=[], vd_gallery=[
                {'url': 'https://files.example/cover.jpg', 'live': clip}])
            self.assertTrue(cache.put(post, [(info, '')]))
            self.assertTrue(cache.has(post))
            self.now += HOUR + 1
            self.assertFalse(cache.has(post), key)

    def test_compressed_gallery_expires_separately_from_thumbnails(self):
        cache = self.open()
        note = 'https://www.xiaohongshu.com/explore/' + 'b' * 24
        source = 'https://p.example/photo.jpg'
        small = 'https://p.example/photo.webp?x-expires=' + str(int(self.now) + HOUR)
        info = _info(note, 'XiaoHongShuNote', thumbnail=None, formats=[], vd_gallery=[
            {'url': source, 'thumb': 'https://p.example/thumb.jpg',
             'compressed': {'url': small, 'ext': 'webp', 'http_headers': {'Cookie': 'secret'}}}])
        self.assertTrue(cache.put(note, [(info, '')]))
        restored = self.again(cache)
        saved = restored.get(note).videos[0][0]
        self.assertNotIn('secret', json.dumps(saved))
        self.assertEqual(core.gallery_files(saved, compressed=True)[0][1], [small])
        self.assertEqual(core.gallery_files(saved)[0][1], [source])
        self.now += HOUR + 1
        self.assertFalse(restored.has(note))

    def test_pictures_run_out(self):
        """图片的地址过期了，卡片上是空白、选图片时也看不到：到那时候就重新解析。写着时间的照它，抖音、小红书没写的当成只管六小时"""
        cache, pics = self.open(), lambda tail: {'formats': [], 'vd_gallery': [{'url': 'https://p.example/1.jpg' + tail, 'thumb': 'https://p.example/1.webp' + tail}]}
        note, ends = 'https://www.xiaohongshu.com/explore/' + 'a' * 24, int(self.now) + 2 * HOUR
        for n, (url, key, more, hours) in enumerate((
                ('https://www.douyin.com/note/1', 'DouyinShare', pics('') | {'thumbnail': None}, 6), (note, 'XiaoHongShuNote', pics('') | {'thumbnail': None}, 6),
                ('https://www.douyin.com/note/2', 'DouyinShare', pics(f'?x-expires={ends}'), 2), ('https://www.instagram.com/p/abc', 'Instagram', pics(f'?stp=1&oe={ends:X}'), 2),
                ('https://weibo.com/1/abc', 'Weibo', pics('') | {'thumbnail': None}, 24))):
            with self.subTest(url):
                self.now += n
                self.assertTrue(cache.put(url, [(_info(url, key, **more), '')]))
                was, self.now = self.now, self.now + hours * HOUR - 60
                self.assertTrue(cache.has(url))
                self.now += 120
                self.assertFalse(cache.has(url))
                self.now = was

    def test_direct_douyin_address(self):
        """抖音视频给的不是播放入口、是只管三个多小时的地址：过期以前就重新解析，不等到下载时才去问"""
        cache = self.open()
        cache.put(DOUYIN, [(_info(at='https://v26-colds.douyinvod.com/0/1/video/?a=1'), '')])
        self.now += 2 * HOUR
        self.assertTrue(cache.has(DOUYIN))
        self.now += HOUR
        self.assertFalse(cache.has(DOUYIN))

    def test_page_with_several_videos(self):
        """帖子、网页里的好几个视频，过一会儿可能又添了一个：最多留一小时。推文这类发出来就不变的不管"""
        cache = self.open()
        for url in ('https://bbs.example.com/1', 'https://x.com/a/status/1'):
            cache.put(url, [(_info(url, 'Twitter', id=n), '') for n in '12'])
        self.now += 2 * HOUR
        self.assertEqual((cache.has('https://bbs.example.com/1'), cache.has('https://x.com/a/status/1')), (False, True))

    def test_download_right_away(self):
        """解析完要自动下载的：视频地址已经过期、马上要过期的不能用，不然一批都在下载时各自重新解析，中间没有间隔。只是看看的照样能用"""
        cache, ends = self.open(), int(self.now) + 2 * HOUR
        for url, key, at in ((BILI, 'BiliBili', f'https://upos.example/1.m4s?e=1&deadline={ends}'), (TUBE, 'Youtube', f'https://r1.example/videoplayback?expire={ends}&ei=1'),
                             ('https://vimeo.com/1', 'Vimeo', f'https://a.example/expire/{ends}/ei/1/index.m3u8'), ('https://example.com/1', 'Example', 'https://cdn.example/1.mp4'), (DOUYIN, 'DouyinShare', '')):
            cache.put(url, [(_info(url, key, at), '')])
        tiktok = 'https://www.tiktok.com/@a/video/1'            # 它的地址要带着当时的 Cookie 才给，Cookie 不留：没到时间也当成过期了
        cache.put(tiktok, [(_info(tiktok, 'TikTok', f'https://v16.example/1.mp4?expire={ends}'), '')])
        self.assertEqual((cache.has(tiktok), cache.has(tiktok, fresh=True)), (True, False))
        urls = (BILI, TUBE, 'https://vimeo.com/1', 'https://example.com/1', DOUYIN)
        self.assertEqual([cache.has(u, fresh=True) for u in urls], [True] * 5)
        self.now += 2 * HOUR - 300
        cache = self.again(cache)
        self.assertEqual([cache.has(u, fresh=True) for u in urls], [False] * 4 + [True])           # 抖音的播放入口不过期
        self.assertEqual([cache.has(u) for u in urls], [True] * 5)
        self.assertEqual((cache.get(BILI, fresh=True), cache.get(BILI).videos[0][0]['id']), (None, '1'))

    def test_new_version(self):
        """软件、解析内核换了版本：以前的都不要了，以前没解析全的也许正是新版修好的。版本没变的留着"""
        cache = self.open()
        cache.put(DOUYIN, [(_info(), '')])
        self.assertEqual(self.again(cache).count(), 1)
        with mock.patch.object(parse_cache, 'APP_VERSION', '99.0'):
            cache = self.again(cache)
            self.assertEqual(cache.count(), 0)
            self.assertTrue(cache.put(DOUYIN, [(_info(), '')]))
            with mock.patch('app.core_update.loaded_version', return_value='2099.01.01'):
                self.assertEqual(self.again(cache).count(), 0)

    def test_another_login(self):
        """解析时是哪份登录，取的时候要一样：登录、退出、换账号不管是从哪里换的，那个网站的都重新解析。别的网站的不动"""
        cache = self.open()
        self.logins = {'douyin.com': 7}
        for url, key in ((DOUYIN, 'DouyinShare'), (BILI, 'BiliBili')):
            cache.put(url, [(_info(url, key), '')])
        self.logins = {'douyin.com': 7, 'x.com': 1}
        cache = self.again(cache)
        self.assertTrue(cache.get(DOUYIN) and cache.get(BILI))
        self.logins = {'douyin.com': 8, 'x.com': 1}
        self.assertEqual((cache.get(DOUYIN), cache.has(DOUYIN), cache.get(BILI).videos[0][1]), (None, False, ''))
        cache.sweep()
        self.assertEqual(self.again(cache).count(), 1)
        self.logins = {}                        # 退出了，本机的登录还没删完，这时候开始解析的：回来时已经退出了
        since, self.logins = (cache.mark, {'bilibili.com': 5}), {}
        cache.put(BILI, [(_info(BILI, 'BiliBili', title='会员看的'), '')], since=since)
        self.assertIsNone(cache.get(BILI))

    def test_clock_moved_back(self):
        """电脑、手机的时间先是错的、后来改对了：存的时候在「以后」的不能永远留着"""
        cache = self.open()
        cache.put(DOUYIN, [(_info(), '')])
        self.now -= 30 * DAY
        self.assertFalse(cache.has(DOUYIN))
        cache.sweep()
        self.assertEqual(cache.count(), 0)

    def test_login_changed(self):
        """登录、退出、换账号：这个网站的马上就不算数了，别的不动；清空是全部。随后文件里也删掉"""
        cache = self.open()
        for url, key in ((DOUYIN, 'DouyinShare'), (BILI, 'BiliBili'), (TUBE, 'Youtube')):
            cache.put(url, [(_info(url, key), '')])
        cache.put('https://b23.tv/abc', [(_info(BILI, 'BiliBili'), '')])
        with mock.patch.object(cache, '_open', side_effect=AssertionError('界面线程不能碰磁盘')):
            cache.forget('bilibili.com')
        self.assertEqual([cache.has(u) for u in (BILI, 'https://b23.tv/abc', DOUYIN, TUBE)], [False, False, True, True])
        cache.sweep()
        cache = self.again(cache)
        self.assertEqual((cache.count(), cache.has(BILI)), (2, False))
        cache.drop(DOUYIN + '/')                # 网站说作品没有了、用户从历史里删了：只去掉这一个
        self.assertEqual((cache.has(DOUYIN), cache.has(TUBE)), (False, True))
        cache.forget()
        cache.sweep()
        self.assertEqual(self.again(cache).count(), 0)

    def test_login_changed_while_parsing(self):
        """登录变以前就开始解析的，读回来的还是原来那个账号看得到的：卡片照样用，不留给下次"""
        cache = self.open()
        since = cache.begin()
        cache.forget('douyin.com')
        self.assertFalse(cache.put(DOUYIN, [(_info(), '')], since=since) or cache.has(DOUYIN))
        self.assertTrue(cache.put(DOUYIN, [(_info(), '')], since=cache.begin()))
        packed = cache.pack(DOUYIN, [(_info(title='正要存的'), '')])
        cache.forget('douyin.com')
        self.assertFalse(cache.save(packed) or cache.has(DOUYIN))

    def test_not_deleted_yet(self):
        """不要了的，盘正忙没删成：过一会儿再删，软件重开也不会又冒出来。这时候又解析了一次的是新的，不能跟着删"""
        cache = self.open()
        for url, key in ((DOUYIN, 'DouyinShare'), (TUBE, 'Youtube')):
            cache.put(url, [(_info(url, key), '')])
        cache.forget()
        with mock.patch.object(cache, '_open', side_effect=sqlite3.OperationalError('database is locked')), self.assertLogs('app.result_store', 'WARNING'):
            cache.sweep()
        cache.put(TUBE, [(_info(TUBE, 'Youtube', title='新的'), '')])
        cache.sweep()
        cache = self.again(cache)
        self.assertEqual((cache.count(), cache.get(TUBE).videos[0][0]['title']), (1, '新的'))

    def test_deleting_does_not_block(self):
        """后台正在删、盘很慢：界面线程照样问得到有没有、照样能作废，不用等它"""
        cache, deleting, go = self.open(), threading.Event(), threading.Event()
        cache.put(DOUYIN, [(_info(), '')])
        cache.put(TUBE, [(_info(TUBE, 'Youtube'), '')])
        cache.drop(DOUYIN)
        real = cache._open

        class Slow:
            def __init__(self, db):
                self.db = db
                self.__enter__, self.__exit__ = db.__enter__, db.__exit__

            def __enter__(self):
                self.db.__enter__()
                return self

            def __exit__(self, *why):
                return self.db.__exit__(*why)

            def executemany(self, *args):
                deleting.set()
                go.wait(10)
                return self.db.executemany(*args)
        with mock.patch.object(cache, '_open', lambda: Slow(real())):
            work = threading.Thread(target=cache.sweep, daemon=True)
            work.start()
            self.assertTrue(deleting.wait(10))
            asked = threading.Thread(target=lambda: (cache.has(TUBE), cache.forget('youtube.com')), daemon=True)
            asked.start()
            asked.join(5)
            self.assertFalse(asked.is_alive())
            go.set()
            work.join(10)
        cache.sweep()                           # 删到一半又作废的，下一次照样删
        self.assertEqual(self.again(cache).count(), 0)

    def test_not_kept(self):
        """过一会儿就不一样的、没查全的、和账号有关的都不留，下次重新解析"""
        cache = self.open()
        half = _info()
        half['formats'][0]['vd_unconfirmed'] = 'verify'
        for why, url, info in (
                ('网址里带着账号密码', 'https://me:pass@example.com/a.mp4', _info()), ('正在直播', TUBE, _info(TUBE, 'Youtube', is_live=True)),
                ('还没开播', TUBE, _info(TUBE, 'Youtube', live_status='is_upcoming')), ('刚播完，还在转码', TUBE, _info(TUBE, 'Youtube', live_status='post_live')),
                ('更高的清晰度没查到', DOUYIN, half), ('从网页里找到的', 'https://example.com/1', _info(id='sniff_1')),
                ('内核说给得不全', TUBE, _info(TUBE, 'Youtube', vd_partial=True)), ('贴的是主页，碰巧抓到一个视频', 'https://x.com/abc', _info(TUBE, 'Youtube')),
                ('小说会接着更新', 'https://www.pixiv.net/novel/show.php?id=1', _info('https://www.pixiv.net/novel/show.php?id=1', 'Pixiv', vd_novel={'chapters': []}))):
            with self.subTest(why):
                self.assertFalse(cache.put(url, [(info, '')]))
        private = {'kind': '收藏夹', 'title': '悄悄看', 'source': 'a', 'sources': [{'key': 'a', 'kind': '收藏夹', 'private': True}], 'entries': []}
        self.assertFalse(cache.put(BILI, [(_info(BILI, 'BiliBili'), '')], private))
        self.assertFalse(cache.put(DOUYIN, []))
        self.assertFalse(os.path.exists(self.path))

    def test_never_too_big(self):
        """占得太多了，从最早的开始清"""
        cache = self.open()
        with mock.patch.object(parse_cache, 'MOST', 5000):
            for n in range(4):
                self.now += 1
                cache.put(f'https://example.com/{n}', [(_info(f'https://example.com/{n}', 'Example', description=os.urandom(1500).hex()), '')])
            cache.sweep()
        self.assertEqual([cache.has(f'https://example.com/{n}') for n in range(4)], [False, False, True, True])

    def test_trouble_is_only_a_miss(self):
        """文件坏了、盘满了、存着的一份读不出来：当成没存过，照常解析，不报错"""
        with open(self.path, 'wb') as f:
            f.write(b'not a database' * 400)
        with self.assertLogs('app.result_store', 'WARNING'):
            cache = self.open()
        self.assertTrue(cache.put(DOUYIN, [(_info(), '')]) and cache.has(DOUYIN))
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE works SET body=x'00'")
        db.close()
        self.assertIsNone(cache.get(DOUYIN))
        self.assertFalse(cache.has(DOUYIN))
        with mock.patch.object(cache, '_open', side_effect=sqlite3.OperationalError('database or disk is full')), self.assertLogs('app.result_store', 'WARNING'):
            self.assertFalse(cache.put(BILI, [(_info(BILI, 'BiliBili'), '')]))
        self.assertFalse(cache.has(BILI))
        for name, more in {'不认得的东西': {'odd': object()}, '封面是数字': {'thumbnail': 5}, '图片是一串字': {'vd_gallery': 'x'}, **ODD}.items():
            with self.subTest(name), self.assertLogs('app.parse_cache', 'ERROR'):
                self.assertFalse(cache.put(BILI, [(_info(BILI, 'BiliBili', **more), '')]))
                self.assertFalse(cache.has(BILI))
        with self.subTest('链接里有存不了的字'):
            self.assertFalse(cache.put('https://example.com/a?q=\ud800', [(_info(BILI, 'BiliBili'), '')]))


# 网站给的东西样子不对，这一份存不下来：只是没有留着，这一次解析好的照样能用
ODD = {'时间是文字': {'timestamp': '2026'}, '图片地址是一串': {'vd_gallery': [{'url': ['https://a.invalid/1.jpg']}]}}


def _work(n=1, dr='SDR', **more):
    return {'id': str(n), 'title': f'标题 {n}', 'extractor_key': 'DouyinShare', 'webpage_url': f'https://www.douyin.com/video/{n}', 'formats': [
        {'format_id': codec, 'url': f'https://a.invalid/{n}-{codec}.mp4', 'ext': 'mp4', 'width': 1920, 'height': 1080, 'vcodec': codec, 'acodec': 'aac', 'tbr': tbr, 'dynamic_range': dr}
        for codec, tbr in (('h264', 3000), ('hevc', 2000))], **more}


@needs('yt_dlp')
class ParserCacheTest(unittest.TestCase):
    """电脑版：解析好了留一份，再解析同一个链接直接拿来用"""

    def setUp(self):
        self.settings = core_settings()
        self.cache = ParseCache(os.path.join(tempfile.mkdtemp(dir=_TMP), 'parsed.db'), lambda: 1440)
        self.addCleanup(self.cache.close)
        self.parser = core.Parser(lambda: self.settings, lambda *a: None)
        self.parser.cache = self.cache

    def parse(self, info, url=DOUYIN, col=None, probe=True, **kw):
        got, said, lists = [], [], []
        with mock.patch.multiple(core, extract=lambda *_a: copy.deepcopy(info), ensure_js_runtime=lambda *_a: None), mock.patch('app.collection.probe', return_value=col):
            self.parser._run(url, lambda _u, v: got.append(v), lambda _u, msg, _raw: said.append(msg), lambda _u, c: lists.append(c), probe, **kw)
        return got, said, lists

    def recall(self, *urls, **kw):
        got, done = [], threading.Event()
        for url in urls or (DOUYIN,):
            self.parser.recall(url, lambda _u, v: got.append(v), lambda: got.append(None), **kw)
        self.parser.quick.submit(done.set)
        self.assertTrue(done.wait(10))
        return got

    def test_second_time(self):
        """第二次和第一次给的一样，不去问网站。卡片拿到以后改过的（换成短剧的标题）不影响留着的；清晰度按现在的设置重新列"""
        self.assertEqual(self.recall(), [None])
        [video], _, _ = self.parse(_work(), col={'kind': '合集', 'title': '某合集', 'entries': None})
        self.assertFalse(video.cached)
        video.info['title'], options = '短剧 第 3 集', [o.label for o in video.options]
        video.info['formats'].clear()
        with mock.patch.object(core, 'extract', side_effect=AssertionError('不该去问网站')):
            [again] = self.recall()
        self.assertEqual((again.title, again.info['title'], [o.label for o in again.options], again.collection['title'], again.url), ('标题 1', '标题 1', options, '某合集', DOUYIN))
        self.assertAlmostEqual(again.cached, time.time(), delta=30)
        self.settings.codec_preference = 'h265'
        self.assertNotEqual([o.format for o in self.recall()[0].options], [o.format for o in again.options])
        self.assertIsNone(self.recall(DOUYIN, probe=False)[0].collection)          # 从选集里勾的，不显示所属的合集
        self.assertEqual(self.recall(DOUYIN, wanted=lambda: False), [])

    def test_several_in_one_link(self):
        """一条推文里好几个视频：一次都给，先后不变。关着「显示 HDR」、又只有 HDR 的不给；后来打开了，留着的里面也有它"""
        url, info = 'https://x.com/a/status/1', {'_type': 'playlist', 'id': 'p', 'title': 't', 'entries': [_work(1), _work(2, 'HDR10'), _work(3)]}
        self.settings.show_hdr = False
        self.assertEqual([v.info['id'] for v in self.parse(info, url)[0]], ['1', '3'])
        self.assertEqual([v.info['id'] for v in self.recall(url)], ['1', '3'])
        self.settings.show_hdr = True
        self.assertEqual([v.info['id'] for v in self.recall(url)], ['1', '2', '3'])

    def test_cannot_be_kept(self):
        """存不下来的，这一次照样解析得出来，不能连累它"""
        for name, more in ODD.items():
            with self.subTest(name), self.assertLogs('app.parse_cache', 'ERROR'):
                got, said, _ = self.parse(_work(**more))
                self.assertEqual((len(got), said, self.cache.count()), (1, [], 0))

    def test_only_hdr(self):
        """正好把「显示 HDR」关了、一个能给的都没有：照常去解析，由那边说清楚"""
        self.parse(_work(dr='HDR10'))
        self.settings.show_hdr = False
        self.assertEqual(self.recall(), [None])
        self.cache.forget()
        self.assertEqual((self.parse(_work(dr='HDR10'))[1], self.cache.count()), ([core.HDR_ONLY_MSG], 0))

    def test_not_kept(self):
        """从网页里找到的、私密收藏里的、卡片已经移除了的不留；还要弹出选集的，每次重新读"""
        refs = {'_type': 'playlist', 'id': 'p', 'title': 't', 'entries': [_work(1), {'_type': 'url', 'url': 'https://a.invalid/2', 'id': '2', 'title': '2'}]}
        for why, info, kw in (('从网页里找到的', _work(), {'extra': {'headers': {}, 'title': 't'}}), ('私密收藏', _work(), {'private': True}),
                              ('移除了', _work(), {'wanted': lambda: False}), ('有选集', refs, {})):
            with self.subTest(why):
                self.assertEqual((len(self.parse(info, **kw)[0]), self.cache.count()), (1, 0))

    def test_collection_not_looked_up(self):
        """所属合集这次没查成（网络不稳）：再粘贴这个链接时重新解析，不能一直少一个「选集」；从选集里勾的用不着它，照样能用"""
        [video], _, _ = self.parse({**_work(), 'extractor_key': 'BiliBili', 'webpage_url': BILI}, BILI, col=False)
        self.assertIsNone(video.collection)
        self.assertEqual((self.cache.has(BILI), self.cache.has(BILI, probe=False)), (False, True))

    def test_work_is_gone(self):
        """又解析了一次，网站说作品没有了：以前留着的那一份也不能再拿来用。网络不通、要人机验证之类的不算"""
        self.parse(_work())
        for why, raw, stays in ((explain.Why('没解析成', act=explain.VERIFY), '', True), (explain.Why('网站不让访问（403）'), 'HTTP Error 403: Forbidden', True),
                                (explain.Why('没有找到这个页面（404）'), 'HTTP Error 404: Not Found', False)):
            done = threading.Event()
            with mock.patch.multiple(core, extract=mock.Mock(side_effect=ValueError(raw)), ensure_js_runtime=lambda *_a: None), mock.patch('app.explain.explain', return_value=why):
                self.parser.submit(DOUYIN, None, lambda *_a: done.set())
                self.assertTrue(done.wait(10))
            with self.subTest(why.head):
                self.assertEqual(self.cache.has(DOUYIN), stays)

    def test_only_this_card(self):
        """一条推文好几个视频、好几张卡片，重新解析其中一张：只给这一张的，别的卡片都在。留着的那一份还是全的"""
        url, info = 'https://x.com/a/status/1', {'_type': 'playlist', 'id': 'p', 'title': 't', 'entries': [_work(1), _work(2), _work(3)]}
        videos, _, _ = self.parse(info, url)
        again, _, _ = self.parse(info, url, only=video_key(videos[1].info))
        self.assertEqual([v.info['id'] for v in again], ['2'])
        self.assertEqual([v.info['id'] for v in self.recall(url)], ['1', '2', '3'])
        self.assertEqual(len(self.parse(info, url, only='早就没有了')[0]), 3)
        self.settings.show_hdr = False          # 正好只有 HDR、又把「显示 HDR」关了：说清楚，不能一直停在正在解析
        info['entries'][1] = _work(2, 'HDR10')
        self.assertEqual(self.parse(info, url, only=video_key(videos[1].info))[:2], ([], [core.HDR_ONLY_MSG]))

    def test_old_episode_list(self):
        """用的是一个多小时以前的结果，合集里也许又多了几集：打开选集以前重新查一次，没查成的照旧用原来的"""
        col = {'kind': '合集', 'title': '某合集', 'current': 0, 'entries': [{'url': BILI, 'id': 'a'}], 'episodes': 1}
        self.parse(_work(), col=col)
        [video] = self.recall()
        self.assertFalse(collection.outdated(video.collection) or collection.outdated(col))
        video.collection['read'] -= 2 * HOUR
        self.assertTrue(collection.outdated(video.collection))
        for found, episodes in ((False, 1), ({**col, 'entries': col['entries'] * 2, 'episodes': 2}, 2)):
            video.collection['read'] -= 2 * HOUR
            with self.subTest(episodes), mock.patch('app.collection.probe', return_value=found) as probe:
                collection.renew(video.collection, video.info, None)
                self.assertEqual((video.collection['episodes'], len(video.collection['entries']), probe.call_args[0][1]), (episodes, episodes, DOUYIN))
        self.assertFalse(collection.outdated(video.collection))

    def test_looks_again_quickly(self):
        """打开选集以前重新查一次：手里已经有一份了，连不上的（忘了开代理）马上算了，不反复试。第一次读的照常多试几次"""
        with mock.patch.object(core, 'new_ydl') as ydl:
            for quick, want in ((False, (20, 2)), (True, (8, 0))):
                core.Parser._flat(TUBE, core_settings(), quick)
                self.assertEqual(tuple(ydl.call_args[0][0][k] for k in ('socket_timeout', 'extractor_retries')), want)

    def test_open_episodes_twice(self):
        """抖音合集、YouTube 频道里有哪些视频，点「选集」时才去读。是早先解析的也一样：关掉再点还弹得出来；隔久了重新读，没读成的还是原来那些"""
        tube = {'id': '1', 'extractor_key': 'Youtube', 'channel_id': 'UC' + 'x' * 22, 'channel': '某频道', 'webpage_url': TUBE}
        for info, url in ((_work(douyin_mix={'id': '7', 'title': '某合集', 'no': 2, 'total': 2}), DOUYIN), (tube, TUBE)):
            asked = []

            def flat(link, total=2):
                asked.append(link)
                if not total:
                    raise OSError('断网')
                return {'entries': [{'url': f'https://a.invalid/{n}', 'id': str(n), 'title': str(n)} for n in range(total)]}

            def click(total):
                """两端点「选集」都是这么做的（_open_collection、collection_entries）。total：网站上这时候有几个"""
                read = lambda link: flat(link, total)           # noqa: E731
                if collection.outdated(col):
                    collection.renew(col, info, read)
                elif col['entries'] is None:
                    collection.load_lazy(col, read)
                return len(col['entries']), col['current']
            col = collection.kept(collection.probe(info, url, None), time.time() - 2 * HOUR, url)
            with self.subTest(url):
                self.assertIsNone(col['entries'])
                self.assertEqual((click(2), click(2), len(asked)), ((2, 1), (2, 1), 1))
                col['read'] -= 2 * HOUR
                self.assertEqual((click(0), click(3), click(4), len(asked)), ((2, 1), (3, 1), (3, 1), 3))
        fresh = collection.probe(info, url, None)
        self.assertFalse(collection.load_lazy(fresh, flat).get('read'))         # 刚解析好的没有这个记号，存着的卡片照旧

    def test_login_changed_somewhere_else(self):
        """登录是从别处变的（放了 cookies.txt、换了浏览器来源），界面不知道：读的时候看出来了，照常去解析"""
        marks = {}
        self.cache._logins = lambda: marks
        self.parse(_work())
        self.assertEqual(self.recall()[0].title, '标题 1')
        marks['douyin.com'] = 3
        self.assertTrue(self.cache.has(DOUYIN))
        self.assertEqual(self.recall(), [None])

    def test_does_not_wait_for_others(self):
        """别的正在慢慢解析：有留着的马上就给，先后和加进来的一样"""
        urls = [f'https://www.douyin.com/video/{n}' for n in range(1, 6)]
        for n, url in enumerate(urls, 1):
            self.parse(_work(n), url)
        hold = threading.Event()
        self.addCleanup(hold.set)
        for _ in range(9):
            self.parser.pool.submit(hold.wait, 20)
        self.assertEqual([v.info['id'] for v in self.recall(*urls)], ['1', '2', '3', '4', '5'])

    def test_unreadable(self):
        """存着的对不上了（换了版本）：当成没有，照常去解析"""
        self.parse(_work())
        with mock.patch.object(core.Parser, '_make', side_effect=KeyError('formats')):
            self.assertEqual(self.recall(), [None])


@needs('yt_dlp')
class PhoneTest(unittest.TestCase):
    """手机版：解析好了留一份，再解析同一个链接直接拿来用（bridge_results.recall）。哪几个能用由 Kotlin 说（ParseCacheTest.kt）"""

    def setUp(self):
        self.enterContext(mock.patch.object(sys, 'path', [BRIDGE, *sys.path]))
        import android_bridge as b
        from app.history import History
        from app.result_store import ResultStore
        self.b, self.box, self.logins, self.col, self.keys = b, tempfile.mkdtemp(dir=_TMP), {}, None, []
        self.cache, history = self.open(), History(':memory:')
        self.enterContext(mock.patch.multiple(b, _core=core, _plain_error=core.friendly_error, _print=mock.Mock(), _history=history, _parsed=self.cache,
                                              _kept=ResultStore(os.path.join(self.box, 'results.db')), _keep_parsed=1440))
        self.addCleanup(history.conn.close)
        self.addCleanup(lambda: b._kept.close())
        self.users = dict(b.results._users)

    def tearDown(self):
        for key in self.keys:
            self.b.release_result(key)
        self.assertEqual(self.b.results._users, self.users)         # 没有落下没人归还的

    def open(self):
        cache = ParseCache(os.path.join(self.box, 'parsed.db'), lambda: self.b._keep_parsed or 0, lambda: self.logins)
        self.addCleanup(cache.close)
        return cache

    def use(self, text):
        got = json.loads(text or 'null')
        self.keys += [one['key'] for one in (got or {}).get('videos') or [got or {}] if 'key' in one]
        return got

    def parse(self, answer, url=DOUYIN, *args):
        """真的去问网站。answer：网站给的，或者报什么错"""
        with mock.patch.object(core, 'extract', side_effect=answer if isinstance(answer, Exception) else lambda *_a, **_k: copy.deepcopy(answer)), \
                mock.patch('app.collection.probe', return_value=self.col):
            return self.use(self.b.parse(url, *args))

    def recall(self, url=DOUYIN, *args):
        never = AssertionError('不该去问网站')
        with mock.patch.object(core, 'extract', side_effect=never), mock.patch('app.collection.probe', side_effect=never):
            return self.use(self.b.recall(url, *args))

    def test_second_time(self):
        """第二次给的和第一次一样，多写着是什么时候解析的；清晰度按现在的设置重新列。解析记录还是那一条"""
        self.assertIsNone(self.recall())
        self.col = {'kind': '合集', 'title': '某合集', 'current': -1, 'entries': None, 'no': 2, 'episodes': 9, 'lazy': 'https://a.invalid/mix'}
        first = self.parse(_work())
        again = self.recall()
        self.assertAlmostEqual(again['cached'], time.time(), delta=60)
        self.assertEqual({**again, 'key': '', 'cached': 0}, {**first, 'key': '', 'cached': 0})
        self.assertEqual((again['collection']['pos'], self.b._history.parse_count()), ('2/9', 1))
        self.assertGreaterEqual(self.b.results.selection(again['key'], again['options'][0]['choice'])[2], 0)
        self.assertIsNone(self.recall(DOUYIN, False)['collection'])                 # 从选集里勾的，不显示所属的合集
        with mock.patch.object(self.b, '_codec_pref', 'h265'):
            self.assertNotEqual([o['choice'] for o in self.recall()['options']], [o['choice'] for o in first['options']])

    def test_cannot_be_kept(self):
        """存不下来的，这一次照样解析得出来，不能连累它"""
        for name, more in ODD.items():
            with self.subTest(name), self.assertLogs('app.parse_cache', 'ERROR'):
                self.assertTrue(self.parse(_work(**more)).get('options'))
                self.assertEqual(self.cache.count(), 0)

    def test_plan(self):
        """一批里有几个是留着的：先后、个数不变，它们不占排队的位置；说好马上下载的、要排队慢慢问的，视频地址过期了的不算。没说可以用的（再查一次、重新解析、私密收藏）不看"""
        from app import pacing
        urls = [f'https://www.douyin.com/video/{n}' for n in range(1, 13)]
        for n in (2, 5):
            self.parse(_work(n), urls[n - 1])
        plan = lambda some, reuse: json.loads(self.b.plan_batch(json.dumps(some), json.dumps(reuse)))         # noqa: E731
        every = [[i, True, False] for i in range(12)]
        rows, rest = plan(urls, every), pacing.plan(urls[:10], 0)
        self.assertEqual([row[3] for row in rows], [2 if i in (1, 4) else 0 for i in range(12)])
        self.assertEqual([tuple(row[:3]) for i, row in enumerate(rows) if i not in (1, 4)], [(*line, 'douyin.com') for line in rest])
        self.assertEqual(rows[1][:3], ['douyin.com', 12, 'douyin.com'])             # 正好读不出来：照整批的去排
        self.assertEqual([row[3] for row in plan(urls, every[2:])], [2 if i == 4 else 0 for i in range(12)])
        self.assertEqual([row[3] for row in plan(urls, [])], [0] * 12)
        self.assertEqual([plan([urls[1]], [[0, True, auto]])[0] for auto in (False, True)], [['', 0, 'douyin.com', 1], ['', 0, 'douyin.com', 2]])
        later = time.time() + 2 * HOUR
        with mock.patch.object(parse_cache, 'time', mock.Mock(time=lambda: later)):
            self.assertEqual([row[3] for row in plan(urls, every)], [0] * 12)
            self.assertEqual([plan([urls[1]], [[0, True, auto]])[0][3] for auto in (False, True)], [1, 0])

    def test_not_there_after_all(self):
        """名单上说有，去拿的时候没有了（登录变了、到时间了、读不出来）：说没有，照常去解析，不报错"""
        self.parse(_work())
        self.logins['douyin.com'] = 5
        self.assertEqual(json.loads(self.b.plan_batch(json.dumps([DOUYIN]), '[[0, true, false]]'))[0][3], 1)
        self.assertIsNone(self.recall())
        self.parse(_work())
        with mock.patch.object(self.b, '_phone_options', side_effect=KeyError('formats')):
            self.assertEqual(self.b.recall(DOUYIN), '')
        with mock.patch('bridge_parse._video_card', side_effect=KeyError('formats')):         # 登记好了才出错：由 Python 归还（tearDown）
            self.assertEqual(self.b.recall(DOUYIN), '')

    def test_episode_title(self):
        """从短剧选集里勾的，卡片上用选集里的标题；留着的是网站给的原样，单独贴这一集还是它自己的标题。编号对不上的不用，照常去解析"""
        mine = json.dumps({'id': '1', 'title': '第03集 选集里的标题'})
        self.assertEqual(self.parse(_work(), DOUYIN, False, None, mine)['title'], '第03集 选集里的标题')
        self.assertEqual([self.recall(DOUYIN, False, False, *playlet)['title'] for playlet in ((), (mine,))], ['标题 1', '第03集 选集里的标题'])
        self.assertIsNone(self.recall(DOUYIN, False, False, json.dumps({'id': '2', 'title': '别的一集'})))
        self.assertEqual(self.recall()['title'], '标题 1')

    def test_several_in_one_link(self):
        """一条推文里好几个视频：一次都给，先后不变。关着「显示 HDR」、又只有 HDR 的不给；一个能给的都没有，照常去解析，由那边说清楚"""
        url, info = 'https://x.com/a/status/1', {'_type': 'playlist', 'id': 'p', 'title': 't', 'entries': [_work(1), _work(2, 'HDR10'), _work(3)]}
        with mock.patch.object(self.b, '_show_hdr', False):
            self.assertEqual([v['title'] for v in self.parse(info, url)['videos']], ['标题 1', '标题 3'])
            got = self.recall(url)
            self.assertEqual(([v['title'] for v in got['videos']], got['cached']), (['标题 1', '标题 3'], got['videos'][0]['cached']))
        self.assertEqual([v['title'] for v in self.recall(url)['videos']], ['标题 1', '标题 2', '标题 3'])
        self.parse(_work(4, 'HDR10'), 'https://www.douyin.com/video/4')
        with mock.patch.object(self.b, '_show_hdr', False):
            self.assertIsNone(self.recall('https://www.douyin.com/video/4'))

    def test_not_kept(self):
        """Pixiv 私密收藏里勾的不留；所属合集没查成的，再贴这个链接时重新解析；还要弹出选集的每次都重新读"""
        import bridge_parse
        art = 'https://www.pixiv.net/artworks/1'

        def read(url, _private, keep):
            keep([(_info(url, 'PixivWork'), '')])
            return {'title': '图'}
        with mock.patch.object(bridge_parse, '_pixiv_result', read):
            for private, kept in (('ticket', 0), ('', 1)):
                self.b.parse(art, True, None, '', private)
                self.assertEqual(self.cache.count(), kept, private)
        self.col = False
        self.assertIsNone(self.parse({**_work(), 'extractor_key': 'BiliBili', 'webpage_url': BILI}, BILI)['collection'])
        self.assertEqual((self.cache.has(BILI), self.cache.has(BILI, probe=False)), (False, True))
        refs = {'_type': 'playlist', 'id': 'p', 'title': 't', 'entries': [_work(1), {'_type': 'url', 'url': 'https://a.invalid/2', 'id': '2', 'title': '2'}]}
        self.assertEqual(sorted(self.parse(refs, 'https://x.com/a/status/2')), ['playlist', 'videos'])
        self.assertFalse(self.cache.has('https://x.com/a/status/2'))

    def test_work_is_gone(self):
        """又解析了一次、下载时又去问了一次，网站说作品没有了：留着的那一份也不能再用。要人机验证、不让访问之类的不算。下载时重新拿到地址的，留着的也过期了"""
        captcha, gone = ValueError('抖音要求人机验证（这个网络解析得太频繁了）：过一个小时左右，或者换一个网络再试'), ValueError('HTTP Error 404: Not Found')
        for name, error, stays in (('人机验证', captcha, True), ('没有了', gone, False)):
            with self.subTest(name):
                self.parse(_work())
                self.assertTrue(self.parse(error)['error'])
                self.assertEqual(self.cache.has(DOUYIN), stays)
        for name, error, stays in (('人机验证', captcha, True), ('没有了', gone, False), ('拿到了新地址', None, False)):
            card = self.parse(_work())
            opt = self.b.results.video(card['key'])[1][0]
            with self.subTest('下载时', name=name), mock.patch.object(core, 'extract', side_effect=error, return_value=_work()):
                self.assertEqual(bool(self.b._refresh_info(card['key'], opt, types.SimpleNamespace(is_cancelled=lambda: False))), error is None)
                self.assertEqual(self.cache.has(DOUYIN), stays)

    def test_deleted_from_history(self):
        """单删、勾选、全部清空都只动历史。再贴时仍可直接读，换登录和设置里的清空照旧生效。"""
        works = {n: f'https://www.douyin.com/video/{n}' for n in (1, 2, 3)}
        for n, url in works.items():
            self.parse(_work(n), url)
        ids = {r['url']: r['id'] for r in self.b._history.parses()}
        self.b.parse_delete(ids[works[1]])
        self.b.history_delete_selected('parses', 'video', -1, '', json.dumps([ids[works[2]]]))
        self.b.parse_clear()
        self.assertEqual(self.b._history.parse_count(), 0)
        self.assertEqual([self.cache.has(url) for url in works.values()], [True] * 3)
        for url in works.values():
            self.assertGreater(self.recall(url)['cached'], 0)
        self.assertEqual(self.b._history.parse_count(), 3)
        self.cache.put(BILI, [(_info(BILI, 'BiliBili'), '')])
        self.b.forget_parsed('bilibili.com')
        self.assertEqual((self.cache.has(BILI), self.cache.has(works[2])), (False, True))
        self.b.forget_parsed()
        self.assertEqual((self.cache.count(), self.open().count()), (0, 0))
        with mock.patch.object(self.b, '_parsed', None):            # 正在打开软件，还没准备好
            self.b.drop_parsed([DOUYIN])

    def test_two_works_survive_clear_and_restart(self):
        """抖音短链和 Pixiv 分享链接。清空、关闭再打开，两条都不请求网站，登录变更只清受影响的。"""
        short, pix = 'https://v.douyin.com/example/', 'https://www.pixiv.net/artworks/12345'
        self.parse(_work(), short)
        gallery = _work(12345, extractor_key='Pixiv', webpage_url=pix,
                        vd_gallery=[{'url': 'https://i.invalid/001.jpg'}, {'url': 'https://i.invalid/002.jpg'}])
        with mock.patch('app.pixiv.PixivClient'), mock.patch('app.pixiv.resolve', return_value=gallery):
            self.assertNotIn('error', self.parse(gallery, pix))
        self.assertEqual(self.b._history.parse_count(), 2)
        self.b.parse_clear()
        self.cache.close()
        self.cache = self.b._parsed = self.open()
        self.cache.load()
        self.assertEqual(self.b._history.parse_count(), 0)
        for link in (short, pix):
            self.assertGreater(self.recall(link)['cached'], 0)
        self.assertEqual(self.b._history.parse_count(), 2)
        self.b.forget_parsed('pixiv.net')
        self.assertIsNone(self.recall(pix))
        self.assertIsNotNone(self.recall(short))

    def test_how_long(self):
        """刚打开时先告诉它留多久，这才去看上次留下了哪些：选了 7 天的，不能先照 1 天清掉一批。改短了马上清；「不留」是都不留；不认得的当成默认"""
        from app.config import Settings
        self.cache.put(DOUYIN, [(_info(), '')])
        self.cache.close()
        later, real = 3 * DAY, time.time
        with mock.patch.object(parse_cache, 'time', mock.Mock(time=lambda: real() + later)), mock.patch.multiple(self.b, _parsed=self.open(), _keep_parsed=None):
            for minutes, left in ((10080, 1), (4320, 0)):
                self.b.set_keep_parsed(minutes)
                self.assertEqual((self.b._keep_parsed, self.b._parsed.count()), (minutes, left))
            self.b.set_keep_parsed(7)
            self.assertEqual(self.b._keep_parsed, Settings.keep_parsed)
            self.b.set_keep_parsed(0)
            self.assertIsNone(self.parse(_work()) and self.recall())

    def test_opened_days_later(self):
        """两天没打开：首页还能找回来的只剩标题和链接，一条推文里的几个视频只留一张。天天打开、切到过后台的，没动过卡片也不清"""
        path, tweet = os.path.join(self.box, 'results.db'), 'https://x.com/a/status/1'
        cards = [('c1', tweet), ('c2', tweet), ('c3', DOUYIN)]
        for n, (sid, url) in enumerate(cards):
            self.b.keep_result(sid, json.dumps({'url': url, 'state': 'ok', 'title': f'标题 {n}'}), True, self.parse(_work(n + 1), url)['key'])
        self.b.keep_order(json.dumps([sid for sid, _ in cards]), '[]')

        def reopen(days):
            self.b._kept.close()
            os.utime(path, (time.time() - days * DAY,) * 2)
            self.b._kept = type(self.b._kept)(path)
            return json.loads(self.b.kept_ids())
        self.assertEqual(reopen(.9), [['c1', 'c2', 'c3'], []])
        self.assertLess(time.time() - os.path.getmtime(path), 60)                       # 打开过就算用到了
        os.utime(path, (1, 1))
        self.b.kept_leave()
        self.assertLess(time.time() - os.path.getmtime(path), 60)
        self.assertIn('result', self.kept('c3'))
        self.assertEqual(reopen(2), [['c1', 'c3'], []])
        self.assertEqual([self.kept(sid) for sid in ('c1', 'c3')], [{'head': {'url': url, 'state': 'wait', 'title': title}} for url, title in ((tweet, '标题 0'), (DOUYIN, '标题 2'))])

    def test_still_running(self):
        """上次是 23 小时以前用的，这次解析好以后划掉，下载还在后台跑、软件没有退出：两小时后再打开，照刚才用过算，不清。真隔了两天的照样清"""
        path, now = os.path.join(self.box, 'results.db'), time.time()
        self.b.keep_result('c1', json.dumps({'url': DOUYIN, 'state': 'ok', 'title': '标题'}), True, self.parse(_work())['key'])
        self.b.keep_order('["c1"]', '[]')
        self.b._kept.close()
        os.utime(path, (now - 23 * HOUR,) * 2)
        self.b._kept = type(self.b._kept)(path)
        self.b.kept_ids()
        for left, opened, there in ((now, now + 2 * HOUR, True), (now, now + 2 * DAY, False)):
            os.utime(path, (left,) * 2)
            with mock.patch('app.result_store.time', mock.Mock(time=lambda: opened)):       # noqa: B023
                self.b.kept_ids()
            with self.subTest(hours=(opened - left) // HOUR):
                self.assertEqual('result' in self.kept('c1'), there)

    def test_address_expired(self):
        """用着早先的解析结果，下载时地址过期了：两端都认得，去重新解析。多半回 403，也有回 400、401 的；太频繁、超时、服务器出错的不是过期"""
        for pattern in (core.DownloadManager._EXPIRED_RE, self.b._EXPIRED_RE):
            got = [code for code in (400, 401, 403, 404, 408, 410, 412, 416, 429, 451, 500, 503) if pattern.search(f'ERROR: unable to download video data: HTTP Error {code}: x')]
            self.assertEqual(got, [400, 401, 403, 404, 410, 412, 451])
            self.assertFalse(pattern.search('certificate has expired'))

    def test_another_account(self):
        """认不出是哪个账号的网站（快手、知乎），重新登录、导入登录信息、退出以后，那个网站以前解析的不算了。别的网站的不动"""
        import bridge_login
        ks = 'https://www.kuaishou.com/short-video/3xabc'
        with mock.patch.object(core, 'COOKIE_DIR', self.box):
            for what in (lambda: bridge_login.site_cookies_save('kuaishou.com', json.dumps({'kuaishou.com': {'a': '1'}})), lambda: bridge_login.cookies_clear('kuaishou.com')):
                self.cache.put(ks, [(_info(ks, 'KuaishouShare', 'https://cdn.example/1.mp4'), '')])
                self.parse(_work())
                self.assertNotIn('error', json.loads(what()))
                self.assertEqual((self.cache.has(ks), self.cache.has(DOUYIN)), (False, True))

    def kept(self, sid):
        got = json.loads(self.b.kept_open(sid))
        self.use(json.dumps(got.get('result')))
        return got

    def test_old_episode_list(self):
        """用的是一个多小时以前的结果，合集里也许又多了几集：打开选集以前重新查一次，没查成的照旧用原来的"""
        self.col = {'kind': '合集', 'title': '某合集', 'current': 0, 'entries': [{'url': BILI, 'id': 'a', 'title': 'a'}], 'episodes': 1}
        self.parse(_work())
        key = self.recall()['key']
        count = lambda: len(json.loads(self.b.collection_entries(key))['entries'])         # noqa: E731
        self.assertEqual(count(), 1)
        self.b.results.collection(key)['read'] -= 2 * HOUR
        for found, want in ((False, 1), ({**self.col, 'entries': self.col['entries'] * 2, 'episodes': 2}, 2)):
            with mock.patch('app.collection.probe', return_value=found):
                self.assertEqual(count(), want)
        self.b.results.collection(key)['read'] -= 2 * HOUR
        with mock.patch('app.collection.probe', lambda _info, url, flat: flat(url) and None), mock.patch.object(core.Parser, '_flat', return_value={}) as flat:
            self.assertEqual((count(), flat.call_args[0][2]), (2, True))            # 连不上的不反复试

    def test_only_mine(self):
        """选集里哪几个来源只有自己看得到（稍后再看、私密收藏夹）：卡片的标题不能留在手机上，Kotlin 要认得出来"""
        sources = [{'key': 'up:1', 'label': '投稿'}, {'key': 'watchlater', 'label': '稍后再看'}, {'key': 'fav:1', 'kind': '收藏夹', 'private': True}, {'key': 'fav:2', 'kind': '收藏夹', 'private': False}]
        sheet = self.b._list_sheet({'kind': 'UP 主', 'title': 't', 'entries': [], 'source': 'up:1', 'sources': sources})
        self.keys.append(sheet['key'])
        self.assertEqual([s['secret'] for s in sheet['sources']], [False, True, True, False])


class ProbeTest(unittest.TestCase):
    def test_failure_is_not_none(self):
        """没有所属的合集和没查成，要分得清：没查成的下次再查"""
        info = {'extractor_key': 'BiliBili', 'id': 'BV1xx411c7mD', 'webpage_url': BILI}
        for answer, want in (({'data': {'pages': [{}]}}, None), ({'code': -412, 'message': '请求被拦截'}, False), (OSError('超时'), False)):
            get = mock.Mock(side_effect=answer) if isinstance(answer, Exception) else mock.Mock(return_value=mock.Mock(json=lambda a=answer: a))
            with self.subTest(want), mock.patch('app.bilibili._session_with_cookies', return_value=mock.Mock(get=get)):
                self.assertIs(collection.probe(info, BILI, None), want)


class LoginMarksTest(unittest.TestCase):
    def test_marks(self):
        """登录、退出、换账号，数字就变；别的 Cookie 变了不算。认不出登录是哪一条的网站，只看有没有"""
        one, two = _cookie('sessionid', '1', '.douyin.com'), _cookie('sessionid', '2', '.douyin.com')
        other, unknown = _cookie('ttwid', '9', '.douyin.com'), _cookie('sid', '1', 'www.example.co.uk')
        first = login_check.marks([one, other, unknown])
        self.assertEqual((set(first), first['example.co.uk']), ({'douyin.com', 'example.co.uk'}, 1))
        self.assertEqual(login_check.marks([one])['douyin.com'], first['douyin.com'])
        self.assertNotEqual(login_check.marks([two])['douyin.com'], first['douyin.com'])
        self.assertEqual(login_check.marks([other]), {})

    def test_everything_sent_when_parsing(self):
        """软件里登录的、从浏览器读的、自己选的 cookies.txt，解析时会带上哪些，就看哪些"""
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'cookies.txt')
        with open(path, 'w', encoding='utf-8') as f:
            f.write('.x.com\tTRUE\t/\tTRUE\t0\tauth_token\tabc\n')
        with mock.patch.multiple(core, folder_cookies=lambda: [_cookie('SESSDATA', '1', '.bilibili.com')], browser_mode_cookies=lambda name: [_cookie('vimeo', name, '.vimeo.com')]):
            for mode, want in (('none', {'bilibili.com'}), ('browser', {'bilibili.com', 'vimeo.com'}), ('file', {'bilibili.com', 'x.com'})):
                settings = core_settings()
                settings.cookie_mode, settings.cookie_browser, settings.cookie_file = mode, 'firefox', path
                with self.subTest(mode):
                    self.assertEqual(set(core.login_marks(settings)), want)
            settings.cookie_file = path + '没有这个文件'
            self.assertEqual(set(core.login_marks(settings)), {'bilibili.com'})


class PassingTest(unittest.TestCase):
    def test_passing(self):
        """没解析成，是一时的（留着的还能用），还是这个作品看不了了"""
        for head, raw, act, want in (
                ('网络连接失败：请检查网络或代理设置', 'timed out', '', True), ('抖音要求人机验证', '', explain.VERIFY, True), ('抖音要求人机验证（见作品网页）', '抖音要求人机验证', '', True),
                ('请求太频繁，网站暂时不让访问（429）', 'HTTP Error 429: Too Many Requests', '', True), ('网站的服务器出错了', 'HTTP Error 502: Bad Gateway', '', True),
                ('没有解析出来', 'Unable to extract initial state', '', True), ('这个地区看不了', 'not available in your country', '', True),
                ('没有找到这个页面（404）', 'HTTP Error 404: Not Found', '', False), ('这个视频看不了', 'Video unavailable', '', False), ('视频为私密内容', 'Private video', '', False),
                ('作品已经删除', '作品已经删除', '', False)):
            with self.subTest(head):
                self.assertEqual(explain.passing(explain.Why(head, act=act), raw), want)
        self.assertFalse(explain.passing(explain.Why('链接不对', dead=True), 'timed out'))
        for body, want in (('IP存在风险，请切换可靠网络环境后重试。', True), ('当前笔记暂时无法浏览。', False)):           # 小红书说这个网络有风险：不是笔记没了
            self.assertEqual(explain.passing(explain.Why('小红书不让访问', body), '小红书不让访问：' + body), want)


@needs('yt_dlp')
class PartialTest(unittest.TestCase):
    """这次没查全的，info 上记一笔：照样能用，不留给下次"""

    def test_core_says_so(self):
        """内核只警告一句就丢掉几档、只给一段试看的"""
        info = {'id': '1', 'title': 't', 'extractor_key': 'Youtube', 'formats': [{'format_id': '18', 'url': 'https://a.invalid/1.mp4', 'ext': 'mp4'}]}
        several = {'_type': 'playlist', 'id': 'p', 'entries': [info, info]}
        for words, want in (('aaa: n challenge solving failed: Some formats may be missing. Ensure you have', True), ('This is a supporter-only video, only the preview will be extracted: x', True),
                            ('Only preview format is available, you have to become a premium member', True), ('Some web_safari client formats have been skipped as they are missing a URL', False)):
            for given in (info, several):
                def answer(ydl, *_a, **_k):
                    ydl.report_warning(words)
                    return copy.deepcopy(given)
                with self.subTest(words, kind=given.get('_type')), mock.patch('yt_dlp.YoutubeDL.YoutubeDL.extract_info', answer):
                    got = core.extract(core.base_options(core_settings(), core._Logger()), TUBE)
                    self.assertEqual([bool(one.get('vd_partial')) for one in got.get('entries') or [got]], [want] * (2 if given is several else 1))

    def test_live_photos_not_seen(self):
        """抖音图文有没有实况图，要打开作品的网页才知道：这次没打开、正歇着的算没查全。设置里关着的、看过了没有的不算"""
        ex = core.yt().extractors
        item = {'aweme_id': '1', 'desc': '图文', 'images': [{'uri': 'p/a', 'url_list': ['https://p.com/a.jpeg']}]}
        broken = mock.Mock(side_effect=RuntimeError('浏览器打不开'))
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            for fetch, resting, want in ((broken, 0, True), (broken, 1e12, True), (lambda *_a: '<html></html>', 0, False), (None, 0, False)):
                ie = ex.DouyinShareIE(ydl)
                with self.subTest(resting=resting, want=want), mock.patch.multiple(ex, page_fetch=fetch, _page_again=resting, _page_fails=0), \
                        mock.patch.object(ie, '_fetch_item', return_value=item), mock.patch.object(ie, '_music', return_value=None):
                    self.assertEqual(bool(ie._real_extract('https://www.douyin.com/note/7000000000000000001').get('vd_partial')), want)

    def test_picture_address_expired(self):
        """图片的地址过期，服务器回的是一个网页：和视频一样算过期，两端都会重新解析一次再下"""
        page = mock.Mock(headers={'Content-Type': 'text/html; charset=utf-8'})
        with self.assertRaises(fastdl.DownloadFailed) as e:
            core.fetch_file(mock.Mock(urlopen=lambda _r: page, vd_gallery_files=False, vd_pixiv_images=False), ['https://p.example/1.jpg'], {}, os.path.join(tempfile.mkdtemp(dir=_TMP), '1.jpg'))
        self.assertRegex(str(e.exception), core.DownloadManager._EXPIRED_RE)


class HistoryTest(unittest.TestCase):
    def test_many_at_once(self):
        """一下子来很多条：先记着，叫一次 commit 才一起写进文件；界面上马上看得到"""
        from app.history import History
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'history.db')
        history, file = History(path), sqlite3.connect(path)
        self.addCleanup(file.close)
        self.addCleanup(history.conn.close)
        count = lambda: (history.parse_count(), file.execute('SELECT COUNT(*) FROM parses').fetchone()[0])         # noqa: E731
        for n in range(3):
            history.add_parse('video', f'k{n}', '标题', '抖音', '', f'https://www.douyin.com/video/{n}', '', soon=True)
        self.assertEqual(count(), (3, 0))
        history.commit()
        self.assertEqual(count(), (3, 3))
        history.add_parse('video', 'k3', '标题', '抖音', '', 'https://www.douyin.com/video/3')
        self.assertEqual(count(), (4, 4))

    def test_deleted_from_history(self):
        """删解析记录不触发缓存失效，包括单删、多选和全部清空。"""
        from app.history import History
        history = History(os.path.join(tempfile.mkdtemp(dir=_TMP), 'history.db'))
        self.addCleanup(history.conn.close)
        for n in range(1, 6):
            history.add_parse('video', f'k{n}', f'标题 {n}', '抖音', '', f'https://www.douyin.com/video/{n}', '')
        rows = {r['url'][-1]: r['id'] for r in history.parses()}
        history.delete_parse(rows['1'])
        self.assertEqual(history.parse_count(), 4)
        history.delete_selected('parses', 'video', None, '', [rows['2'], rows['3']])
        self.assertEqual(history.parse_count(), 2)
        history.clear_parses()
        self.assertEqual(history.parse_count(), 0)
