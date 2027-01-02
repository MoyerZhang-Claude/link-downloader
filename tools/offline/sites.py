"""链接、各网站和合集。"""
import io
import itertools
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

    def test_watermarked_downloads_never_replace_clean_pictures(self):
        ex = core.yt().extractors
        base = 'https://p.example/a~tplv-dy-lqen-new'
        jpg, webp = (base + f':1080:1920:q80.{ext}?sign=watermark' for ext in ('jpeg', 'webp'))
        marked = base + '-water:1080:1920:author:q80.'
        source = {'url_list': [webp, jpg, marked + 'jpeg'], 'origin_url_list': [base + '-watermark.jpg'],
                  'download_url_list': [marked + 'webp', marked + 'jpeg'],
                  'video': {'play_addr': {'url_list': ['https://v.example/live.mp4']}}}
        info = ex.gallery_info({'id': '1', 'title': '图文'}, [ex.DouyinShareIE()._image(source)])
        self.assertEqual(info['thumbnail'], jpg)
        self.assertEqual(core.gallery_items(info)[0]['thumb'], webp)
        self.assertEqual(core.gallery_files(info)[0][1], [jpg, webp])
        self.assertEqual(core.gallery_files(info, compressed=True)[0][1], [webp])
        self.assertEqual(core.gallery_files(info)[1][1], ['https://v.example/live.mp4'])
        for extra in ('https://p.example/w.jpg?watermark=1', 'https://p.example/w.jpg?watermark=true',
                      'https://[bad/img.jpg'):
            with self.subTest(url=extra):
                plain = 'https://p.example/clean.jpg?watermark=0'
                item = ex.DouyinShareIE()._image({'url_list': [plain], 'download_url_list': [extra]})
                self.assertEqual([item['url'], *item['alt_urls']], [plain])

    def test_warn_before_saving_watermarked_pictures_and_motion_covers(self):
        ex = core.yt().extractors
        image = ex.DouyinShareIE()._image
        marked = 'https://p.example/a-water:1080:1920:q80.jpg'
        clean = 'https://p.example/b.jpg?sign=watermark'
        live = {'play_addr': {'url_list': ['https://v.example/live.mp4']}}
        info = ex.gallery_info({'extractor_key': 'DouyinShare'}, [
            image({'url_list': [marked]}),
            image({'url_list': [clean], 'download_url_list': [marked]}),
            image({'url_list': ['https://p.example/c.webp?watermark=1'], 'video': live}),
        ])
        self.assertEqual(core.preview_note(info), '第 1、3 张图片未找到无水印版本，动态照片封面也可能带水印。')
        self.assertEqual(core.gallery_files(info)[0][1], [marked])

    def test_watermark_note_checks_backups_and_limits_page_numbers(self):
        marked = 'https://p.example/a.jpg?water_mark=true'
        clean = 'https://p.example/a.jpg?watermark=0'
        info = {'extractor_key': 'DouyinShare', 'vd_gallery': [{'url': marked, 'alt_urls': [clean]}]}
        self.assertEqual(core.preview_note(info), '')
        info['vd_gallery'] = [{'url': marked}] * 6
        self.assertEqual(core.preview_note(info), '有 6 张图片未找到无水印版本。')
        info['extractor_key'] = 'Other'
        self.assertEqual(core.preview_note(info), '')

    def test_restored_pictures_keep_page_numbers_and_prefer_clean_alternates(self):
        marked = 'https://p.example/a~tplv-dy-lqen-new-water:1080:1920:author:q80.'
        jpg, webp = 'https://p.example/b.jpg', 'https://p.example/b.webp'
        old = {'url': marked + 'jpg', 'alt_urls': [jpg, marked + 'webp', webp], 'thumb': marked + 'webp',
               'compressed': {'url': marked + 'webp', 'ext': 'webp', 'alt_urls': [webp]}}
        info = {'extractor_key': 'DouyinShare', 'vd_gallery': [{'url': marked + 'jpg'}, old]}
        jobs = core.gallery_files(info)
        self.assertEqual([(i, urls) for i, urls, *_ in jobs], [(1, [marked + 'jpg']), (2, [jpg, webp])])
        preview = core.gallery_items(info)[1]
        self.assertEqual((preview['url'], preview['thumb']), (jpg, webp))
        self.assertEqual(core.gallery_files(info, pick=(2,), compressed=True)[0][1], [webp])
        old['compressed']['alt_urls'] = []
        self.assertEqual(core.gallery_files(info, pick=(2,), compressed=True), jobs[1:])
        self.assertEqual(core.gallery_files({**info, 'extractor_key': 'Other'})[1][1][0], marked + 'jpg')

    def test_clean_video_precedes_watermarked_entry_and_live_backups(self):
        ex = core.yt().extractors
        ie = ex.DouyinShareIE(mock.Mock(params={}))
        clean = 'https://v.example/clip.mp4?sign=watermark'
        marked = 'https://aweme.snssdk.com/aweme/v1/playwm/?video_id=123'
        video = {'play_addr': {'url_list': [marked, clean]}}
        self.assertEqual(ie._extract_formats('123', video)[0]['url'], clean)
        still = 'https://p.example/a.jpg'
        first = ie._image({'url_list': [still], 'video': video})
        self.assertEqual(first['live']['url'], clean)
        old = {'url': still, 'live': {'url': clean, 'alt_urls': [marked]}}
        self.assertEqual(core.gallery_files({'extractor_key': 'DouyinShare', 'vd_gallery': [old]})[1][1], [clean])
        self.assertEqual(ie._extract_formats('123', {'play_addr': {'url_list': [marked]}})[0]['url'],
                         'https://aweme.snssdk.com/aweme/v1/play/?video_id=123')

    def test_explicit_video_watermark_is_only_used_without_a_clean_version(self):
        clean = dict(format_id='play', url='https://v.example/play', width=720, height=1280, ext='mp4')
        marked = dict(clean, format_id='download', width=1080, height=1920, format_note='Download video, watermarked')

        def choices(*formats):
            return [opt.format for opt in core.build_options({'formats': formats}) if opt.kind == 'video']
        self.assertEqual(choices(marked, clean), ['play'])
        self.assertEqual(choices(marked), ['download'])
        self.assertEqual(choices(marked, dict(clean, format_note='No watermark')), ['play'])
        self.assertEqual(choices(dict(marked, acodec='none'), dict(clean, acodec='none')), ['play'])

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
        """请求分享页：先放行一批，之后隔几秒一个，每次不一样长；碰到验证页以后一阵子里不再请求"""
        ex = core.yt().extractors
        now, slept, vary = [1000.0], [], ex.random.uniform
        self.assertTrue(all(3 < 4 * vary(.8, 1.5) < 6.1 for _ in range(50)))
        self.enterContext(mock.patch.object(ex.random, 'uniform', lambda a, b: 1))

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

    def test_queue_during_preload(self):
        # 首次打开就粘贴一批，预加载刚把模块放进 sys.modules，还没有执行完提取器的代码。
        from app import pacing
        url = 'https://www.douyin.com/video/123'
        with mock.patch.dict(sys.modules, {'app.extractors': types.ModuleType('app.extractors')}), mock.patch.object(pacing, '_lines', {}):
            self.assertEqual(pacing.turn(url, pacing.DOUYIN, 12, 30), 0)
            self.assertGreater(pacing.turn(url, pacing.DOUYIN, 12, 30), 0)
            self.assertTrue(core.needs_queue(url))
            self.assertFalse(core.at_hand(url))
            core.try_now([url])
            core.moved()
            self.assertFalse(pacing._lines)

    def test_queue(self):
        """抖音单独排队，别的网站不用等；卡片移除了就不解析；没料到的错误也要有结果"""
        ex = core.yt().extractors
        now, sharp = time.time(), {'width': 2160, 'height': 3840}
        with mock.patch.dict(ex._douyin_items, {'7': (now, {'aweme_id': '7', 'video': {'width': 1080, 'height': 1920}}), '8': (now, {'aweme_id': '8', 'video': sharp}),
                                                '9': (now, {'aweme_id': '9', 'video': sharp, 'images': [{}]})}, clear=True):
            # 合集里数据已经有了的不用排；原片比 1080p 清楚的还要一个一个去看作品的网页，也得排，不然别的网站跟着等。
            # 图文也是：每个都要打开网页看有没有实况图。连着没看成、正歇着的不用
            for fetch, again, want in ((None, 0, [False, False, False]), (lambda *a: None, 0, [False, True, True]), (lambda *a: None, 9e9, [False, True, False])):
                with mock.patch.object(ex, 'page_fetch', fetch), mock.patch.object(ex, '_page_again', again):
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

    def test_many_at_once(self):
        """一次解析很多个：同一个网站的一个一个来，隔的时间有长有短，隔十几个多停一会儿；单个的、别的网站的不用等"""
        from app import pacing
        ex = core.yt().extractors
        now = [1000.0]
        self.enterContext(mock.patch.multiple(pacing, _lines={}, time=types.SimpleNamespace(monotonic=lambda: now[0])))
        self.enterContext(mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)))
        dy = [f'https://www.douyin.com/video/{i}' for i in range(80)]
        other = [f'https://www.bilibili.com/video/BV{i}' for i in range(30)]
        self.assertEqual(pacing.plan([dy[0]], 9), [('', 0)])                        # 就一个：设置里写了间隔也不等
        self.assertEqual(pacing.plan(['https://v.douyin.com/a/', other[0]], 9), [('', 0)] * 2)
        self.assertEqual(set(pacing.plan(dy[:5] + other, 0)), {('', 0)})            # 抖音五个以内、别的网站：不写间隔就和以前一样
        self.assertEqual(set(pacing.plan(dy[:6] + other, 0)), {('douyin.com', 6), ('', 0)})
        self.assertEqual(set(pacing.plan(['https://v.douyin.com/a/', 'https://www.iesdouyin.com/share/video/1/', *other], 4)), {('douyin.com', 2), ('bilibili.com', 30)})
        gaps = [pacing.gap('douyin.com', n, 0) for n in (5, 6, 20, 40, 80, 500)]
        self.assertEqual((gaps, gaps[0], gaps[-1]), (sorted(gaps), 0, 10))          # 越多越慢，最多平均十秒一个

        def starts(site, many, seconds, urls):
            out = []
            for u in urls:
                while (left := pacing.turn(u, site, many, seconds)) > 0:
                    now[0] += left
                out.append(now[0])
            return [b - a for a, b in zip(out, out[1:])]
        for site, many, seconds, each in (('douyin.com', 80, 0, 10), ('bilibili.com', 30, 3, 3), ('douyin.com', 80, 20, 20)):
            with self.subTest(site, seconds=seconds):
                pacing._lines.clear()
                got = starts(site, many, seconds, dy * 5)
                usual, longer = [x for x in got if x <= each * 1.4], [x for x in got if x > each * 1.4]
                self.assertTrue(all(x >= each * .6 - 1e-6 for x in got))
                self.assertGreater(len({round(x, 2) for x in usual}), len(usual) // 4)
                self.assertTrue(each * .9 < sum(usual) / len(usual) < each * 1.1)
                self.assertTrue(len(got) / 20 - 2 <= len(longer) <= len(got) / 12 + 2)
                self.assertLess(max(got), each * 5.5)
        pacing._lines.clear()                               # 排着队时把间隔改短：已经定好的那一次也照新的来
        self.assertEqual(pacing.turn(dy[7], 'bilibili.com', 30, 60), 0)
        self.assertGreater(pacing.turn(dy[7], 'bilibili.com', 30, 60), 30)
        self.assertLess(pacing.turn(dy[7], 'bilibili.com', 30, 3), 3 * 5.5)
        self.assertEqual(pacing.turn(dy[7], 'bilibili.com', 30, 0), 0)
        # 抖音正要人机验证：还要去问分享页的反正会失败，不让用户看着它们隔几秒失败一个；合集里已经有数据的照样慢慢来
        pacing._lines.clear()
        ex._douyin_pace.blocked = time.monotonic() + 60
        with mock.patch.dict(ex._douyin_items, {'7': (time.time(), {'aweme_id': '7'})}, clear=True):
            self.assertEqual([pacing.turn(u, 'douyin.com', 80, 0) for u in dy[1:5]], [0] * 4)
            self.assertEqual([pacing.turn(dy[1], 'douyin.com', 80, 0, n) for n in (0, 1)], [0, 1])       # 可是也一次只去一个：没成的话，后面的马上停住
            pacing.turn(dy[7], 'douyin.com', 80, 0)
            self.assertGreater(pacing.turn(dy[7], 'douyin.com', 80, 0), 0)
        ex._douyin_pace.blocked = 0
        for many, burst in ((20, 24), (21, 12), (6, 24)):       # 几十个一起来的，播放入口一开始就放得慢；十来个的不用陪着等
            pacing.turn(dy[1], 'douyin.com', many, 0)
            self.assertEqual(ex._entry_pace.burst, burst)
        # 前一集带来了后面几集的数据：这几集不用打开网页，走快一点；设置里写了几秒的照写的来
        sharp = {'aweme_id': '7', 'video': {'width': 2160, 'height': 3840}}
        with mock.patch.dict(ex._douyin_items, {'7': (time.time(), sharp)}, clear=True), mock.patch.object(ex, 'page_fetch', lambda *a: None), \
                mock.patch.multiple(ex.importlib.import_module('app.douyin_detail'), _seen={}, _again=0.0, _why='', _fails=0, _none=False) as _:
            dd = sys.modules['app.douyin_detail']

            def each(seconds):
                pacing._lines.clear()
                got = sorted(starts('douyin.com', 80, seconds, [dy[7]] * 60))
                return got[len(got) // 2]

            def busy(seconds, site='douyin.com'):               # 前面正在解析的有这么多个时，能不能现在就开始
                return [n for n in range(5) if not pacing._lines.clear() and pacing.turn(dy[7], site, 80, seconds, n) == 0]
            self.assertTrue(8 < each(0) < 12)
            self.assertEqual((busy(0), busy(9), busy(9, 'bilibili.com')), ([0], [0], [0]))      # 要打开网页的，等前一个完了再开始
            dd._seen['7'] = time.time(), 82, [], False
            self.assertEqual((busy(0), busy(9)), ([0, 1, 2], [0]))      # 要用的都有了：可以同时来三个，网络慢的时候不用一个等一个
            self.assertTrue(2 < each(0) < 4)
            self.assertTrue(16 < each(20) < 24)
            dd._seen.clear()
            dd.rest()                                       # 要人机验证了：不会再打开网页，也不用等那么久
            self.assertTrue(2 < each(0) < 4)
            pacing._lines.clear()
            dd._fails = 2
            dd.rest('timeout', 45)                          # 一时没给的：等它歇完，后面的才有机会
            self.assertTrue(40 < pacing.turn(dy[7], 'douyin.com', 80, 0) <= 45)
            dd._fails = 3                                   # 等过一次还是没有：不再陪着等
            self.assertEqual(pacing.turn(dy[7], 'douyin.com', 80, 0), 0)
            dd._fails, dd._again, dd._none = 0, 0.0, True   # 没有浏览器：不会打开网页
            self.assertTrue(2 < each(0) < 4)

    def test_pause_during_interval(self):
        """等待间隔时暂停就停，不能继续发请求，也不能把下一张卡一起停掉。"""
        from app import bili_lists, fastdl, pacing
        pace, stop = core.yt().extractors._Pace(6, 4), threading.Event()
        pace.next = time.monotonic() + 30
        with mock.patch('time.sleep', side_effect=lambda _s: stop.set()) as sleep, pacing.parsing(stop.is_set):
            with self.assertRaises(fastdl.Cancelled):
                pace.wait()
            self.assertLessEqual(sleep.call_args.args[0], .2)
            stop.clear()
            session = mock.Mock()
            session.get.side_effect = TimeoutError
            with self.assertRaises(fastdl.Cancelled):
                bili_lists._get(session, '/列表', {})
            self.assertEqual(session.get.call_count, 1)
        pacing.check()

    def test_line(self):
        """电脑上一次加很多个：一个完了才轮下一个，卡片上写着前面还有几个；移除了的不占时间；没料到的错误不会卡住后面的"""
        from app import pacing
        seen, texts, got, lock, busy, gone = [], {}, threading.Semaphore(0), threading.Lock(), [], {'3'}

        def run(_self, url, on_result, on_error, *a):
            self.assertTrue(lock.acquire(blocking=False), '同时解析了两个')
            time.sleep(.02)
            lock.release()
            if url == '4':
                raise ValueError('没料到')
            seen.append(url)
            on_result(url, None)
        parser = core.Parser(core_settings, lambda *a: None)
        waits = iter([0, 0, .03, 0, 0, 0, 0, 0, 0])
        with mock.patch.object(core.Parser, '_run', run), mock.patch.object(pacing, 'turn', lambda url, site, many, seconds, busy: 1 if busy else next(waits)):
            for i in range(7):
                parser.submit(str(i), lambda *a: got.release(), lambda u, *a: (busy.append(u), got.release()), on_status=lambda u, t: texts.setdefault(u, []).append(t),
                              wanted=lambda u=str(i): u not in gone, line=('a.com', 7))
            for _ in range(6):
                self.assertTrue(got.acquire(timeout=5))
            for _ in range(100):
                if not parser._lines:
                    break
                time.sleep(.02)
            self.assertEqual((seen, busy, parser._lines), (['0', '1', '2', '5', '6'], ['4'], {}))
            self.assertTrue(texts['6'][0].startswith('排队中，前面还有 '), texts['6'])
            self.assertIn('1 秒后开始解析', texts['2'] + texts['1'])
            self.assertTrue(all(t[-1] == '' for u, t in texts.items() if u != '3'), texts)
            waits = iter([0])
            parser.submit('8', lambda *a: got.release(), None, line=('a.com', 7))       # 排完了再来的，照样有人管
            self.assertTrue(got.acquire(timeout=5))

    def test_line_together(self):
        """不用打开网页的可以同时解析几个；有一个完了马上轮到下一个，不用等满一秒"""
        from app import pacing
        began, hold, got, texts = [], threading.Semaphore(0), threading.Semaphore(0), {}

        def run(_self, url, on_result, *a):
            began.append(url)
            hold.acquire(timeout=5)
            on_result(url, None)
        parser = core.Parser(core_settings, lambda *a: None)

        def until(done):
            for _ in range(200):
                if done():
                    return True
                time.sleep(.004)

        # 先把五条都排好，再测三个名额。否则第一条可能先跑，队列暂时空了会等一秒才再看
        ready = threading.Event()

        def turn(url, site, many, seconds, busy):
            ready.wait(timeout=5)
            return int(busy > 2)

        with mock.patch.object(core.Parser, '_run', run), mock.patch.object(pacing, 'turn', turn):
            for i in range(5):
                parser.submit(str(i), lambda *a: got.release(), None, on_status=texts.__setitem__, line=('a.com', 5))
            ready.set()
            self.assertTrue(until(lambda: len(began) == 3 and texts.get('4') == '排队中，前面还有 4 个'), (began, texts))
            self.assertEqual((sorted(began), texts['3']), (['0', '1', '2'], '排队中，前面还有 3 个'))
            for n in (4, 5):
                hold.release()
                self.assertTrue(until(lambda: len(began) == n), began)          # noqa: B023
            # 队里没有人在等了，可是最后三个还没完：这时候又加进来的也得等，不能另起一队马上开始
            time.sleep(.05)
            parser.submit('5', lambda *a: got.release(), None, on_status=texts.__setitem__, line=('a.com', 5))
            self.assertFalse(until(lambda: len(began) > 5), began)
            self.assertEqual('排队中，前面还有 3 个' if texts['5'][-3] == '3' else '排队中，前面还有 1 个', texts['5'])
            hold.release()
            self.assertTrue(until(lambda: len(began) == 6), began)
            for _ in range(3):
                hold.release()
            for _ in range(6):
                self.assertTrue(got.acquire(timeout=5))
            self.assertTrue(until(lambda: not parser._lines))
        self.assertEqual((began[3:], set(texts.values())), (['3', '4', '5'], {''}))

    def test_known_items(self):
        """合集列表里已经有视频的全部信息：公开免费的直接用，不再请求分享页"""
        ex = core.yt().extractors

        def item(aid, **kw):
            return {'aweme_id': aid, 'desc': '第一集', 'author': {'nickname': '作者', 'avatar': 'x' * 9999}, 'statistics': {'digg_count': 5},
                    'series_paid_info': {'series_paid_status': 0, 'item_price': 0}, 'status': {'is_delete': False, 'private_status': 0},
                    'video': {'play_addr': {'uri': 'v0200', 'url_list': []}, 'width': 1440, 'height': 1080, 'bit_rate': ['x'] * 99}, **kw}
        with mock.patch.dict(ex._douyin_items, clear=True), mock.patch.dict(ex._douyin_paid, clear=True):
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

    def test_marked_as_preview(self):
        """合集里九成都标着「试看」（is_preview），其实不收费：自己写明了不收费的照样记，不用每集再去问一次分享页。
        收费的、没写清楚的照旧去问"""
        ex = core.yt().extractors
        a = {'desc': '第一集', 'is_preview': 1, 'series_paid_info': {'series_paid_status': 0, 'item_price': 0}, 'series_info': {'is_charge_series': 0},
             'entertainment_video_paid_way': {'paid_ways': [], 'paid_type': 0, 'enable_use_new_ent_data': False}, 'status': {'private_status': 0, 'part_see': 0},
             'mix_info': {'mix_id': '7', 'is_iaa': 0, 'paid_episodes': None},
             'video': {'width': 3840, 'height': 2160, 'play_addr': {'uri': 'v0200', 'url_list': []}}}
        rows = [{}, {'series_paid_info': None}, {'series_paid_info': {'series_paid_status': 1, 'item_price': 990}}, {'entertainment_video_paid_way': None},
                {'entertainment_video_paid_way': {'paid_ways': []}}, {'entertainment_video_paid_way': {'paid_type': 3}}, {'is_charge_series': 1},
                {'series_info': {'is_charge_series': 1}}, {'status': {'part_see': 1}}, {'video': {}},
                {'series_info': None}, {'series_paid_info': {'别的': 0}}, {'series_paid_info': {'series_paid_status': 0, 'item_price': None}},
                {'series_paid_info': '0'}, {'entertainment_video_paid_way': [0]},           # 换了写法的：不猜，也不能报错，不然整个合集都读不出来
                {'is_preview': 0, 'series_info': {'is_charge_series': 1}},
                *({'series_info': {'is_charge_series': 0, **x}} for x in ({'is_iaa': 1}, {'paid_episodes': [5, 6]}, {'series_paid_type_list': [1]})),        # 看广告解锁的、只有几集收费的
                {'mix_info': {'is_iaa': 1}}, {'mix_info': {'paid_episodes': [5]}}, {'entertainment_video_paid_way': {'paid_type': 0, 'paid_ways': [2]}}]
        with mock.patch.dict(ex._douyin_items, clear=True), mock.patch.dict(ex._douyin_paid, clear=True):
            self.assertEqual([ex._keep_douyin_item({**a, 'aweme_id': str(i), **kw}) for i, kw in enumerate(rows)], [True] + [False] * 21)
            self.assertTrue(ex._keep_douyin_item({'aweme_id': '99', 'is_preview': 0, 'video': a['video']}))         # 没标「试看」的，没写收不收费也照旧记
            self.assertEqual([*ex._douyin_items], ['0', '99'])

    def test_mp4_info_range(self):
        """画面信息不在文件开头 64 KB 里时，还要取哪一段"""
        rng = core.yt().extractors.mp4_info_range

        def box(kind, n, size=None):
            return struct.pack('>I4s', size or n, kind) + b'\0' * (n - 8)
        ftyp = box(b'ftyp', 32)
        self.assertEqual(rng(ftyp + box(b'moov', 65536 - 32, 209951), 20644366), (65536, 209982))      # 声音的表很长
        self.assertEqual(rng(ftyp + box(b'free', 8) + box(b'mdat', 1000, 5000), 9040), (5040, 9039))      # moov 在最后
        for most, end in [((), 65536 + (1 << 20)), ((1 << 23,), 32 + 3000000)]:         # 很长的视频：只看长宽的取 1 MB，AI 助手要整个
            self.assertEqual(rng(ftyp + box(b'moov', 65536 - 32, 3000000), 90000000, *most), (65536, end - 1))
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

    def test_servers_that_mind_the_source(self):
        """播放入口转去的下载服务器，有的看到来源（Referer）就回 403（真的碰到过：720p、原画都没拿到，写成「原画未确认」），有的没有它才回 403。
        都要拿得到；入口每一档只问一次；下载时先用哪个地址，请求头就照那一台的写。走的是真的下载通道，只有最里面联网的那一层是假的"""
        from app import douyin_source
        from yt_dlp.networking import Response
        from yt_dlp.networking.exceptions import HTTPError
        ex = core.yt().extractors
        lands, asked = {'540p': ('v5-a', 576), '720p': ('v96-hcc', 720), '1080p': ('v26-web', 1080), 'default': ('v96-hcc', 2160)}, []
        minds = {'v96-hcc': True, 'v26-web': False}             # 带着来源的不给、没有来源的不给

        def send(req):
            ratio = re.search(r'ratio=(\w+)|douyinvod.com/(\w+)', req.url)
            ratio, sent = ratio[1] or ratio[2], 'Referer' in req.headers
            server, side = lands[ratio]
            at, first = f'https://{server}.douyinvod.com/{ratio}', req.headers['Range'] == 'bytes=0-65535'
            asked.append((ratio, req.url.split('/')[2].partition('.')[0], sent, first))
            if minds.get(server) is sent:
                raise HTTPError(Response(io.BytesIO(), at, {}, 403))
            body = b'....ftyp' if first else str(side).encode()
            return Response(io.BytesIO(body), at, {'Content-Range': f'bytes 0-7/{side}' if first else f'bytes 100-199/{side}'}, 206)
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, mock.patch.dict(douyin_source._wants, clear=True), mock.patch.object(ex, 'mp4_info_range', lambda *_a: (100, 199)), \
                mock.patch.object(ex, 'probe_mp4_header', lambda head: (int(head[8:]) * 16 // 9, int(head[8:]), 'h264') if head[8:] else (0, 0, None)):
            ydl._request_director.send = send
            got = ex.DouyinShareIE(ydl)._extract_formats('1', dict(width=3840, height=2160, play_addr={'uri': 'v'}))
        self.assertEqual([(f['format_id'], f['height'], 'Referer' in f['http_headers']) for f in got],
                         [('540p', 576, False), ('720p', 720, False), ('1080p', 1080, True), ('original', 2160, False)])
        self.assertEqual(asked, [('540p', 'aweme', False, True), ('540p', 'v5-a', False, False), ('720p', 'aweme', False, True), ('720p', 'v96-hcc', False, False),
                                 ('1080p', 'aweme', False, True), ('1080p', 'v26-web', True, True), ('1080p', 'v26-web', True, False), ('default', 'aweme', False, True), ('default', 'v96-hcc', False, False)])

    def test_missing_one_is_asked_once(self):
        """播放入口自己说没有这一档（404，没有转走），再问也一样：付费的短剧每一集原来要白问九次。它转去的下载服务器说没有的照旧再问，会换一台"""
        from app import explain
        from yt_dlp.networking import Response
        from yt_dlp.networking.exceptions import HTTPError
        ex = core.yt().extractors
        for at, times in (('', [1, 1, 1, 1]), ('https://v5-a.douyinvod.com/1', [2, 2, 2, 3])):
            asked = []

            def send(req):
                asked.append(re.search(r'ratio=(\w+)', req.url)[1])
                raise HTTPError(Response(io.BytesIO(), at or req.url, {}, 404))
            with self.subTest(at), core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, mock.patch.object(ex, 'page_fetch', None):
                ydl._request_director.send = send
                with self.assertRaises(ex.ExtractorError) as said:
                    ex.DouyinShareIE(ydl)._extract_formats('1', dict(width=3840, height=2160, play_addr={'uri': 'v'}))
                self.assertEqual([asked.count(x) for x in ('540p', '720p', '1080p', 'default')], times)
                self.assertIn(explain.NO_FILE, str(said.exception))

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
        ie._probe = lambda aid, url, ratio, side, **_k: (8, b'x', None) if ratio in ('1080p', 'default') else (None, b'', None)
        with mock.patch.object(ex, 'probe_mp4_header', return_value=(1920, 1080, 'h264')):
            f, = ie._extract_formats('1', dict(play_addr={'uri': 'v'}))
        self.assertIn('ratio=default', f['url'])

    def test_no_more_requests_when_blocked(self):
        ex = core.yt().extractors
        pace = ex._Pace(1, 4)
        pace.wait()
        with self.assertRaises(ex.ExtractorError):
            pace.captcha('https://www.iesdouyin.com/share/video/1/')
        with mock.patch.object(ex.time, 'sleep') as wait, self.assertRaises(ex.ExtractorError):
            pace.wait()
        wait.assert_not_called()


    def test_which_is_original(self):
        """ratio=default 比别的档都好才叫「原画」（实测有的视频给的是 720p 的省流量版）"""
        ex = core.yt().extractors
        small, mid, big = (1440, 1080, 'h264', 45 << 20), (960, 720, 'h264', 30 << 20), (1440, 1080, 'h264', 494 << 20)

        def rows(**by_ratio):
            with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                    mock.patch.object(ex.DouyinShareIE, '_probe', lambda _s, _a, _u, ratio, _side, **_k: (lambda v: (v[3], v[:3], None) if v else (None, b'', None))(by_ratio.get('r' + ratio))), \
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


def _episode(n, where, free=5):
    """一部短剧的第 n 集，前 free 集免费。付费的那几集，抖音每个地方写的都不一样（字段照真的写，2026-12-27；编号、名字是假的）。
    where：短剧、合集是两种列表；要买、看广告是作品自己的网页，同一集先后两次打开给的"""
    paid = n > free
    a = {'aweme_id': str(700 + n), 'desc': '同一文案', 'author': {'nickname': '作者'}, 'status': {'is_delete': False, 'private_status': 0},
         'video': {'width': 1080, 'height': 1922, 'duration': 51177}}
    if where == '短剧':             # 免费的也没有播放编号；status 拼成了 tatus
        a.update(is_charge_series=int(paid), series_paid_info={'item_price': 10 * paid, 'series_paid_tatus': int(paid)}, **({'pay_method': 4, 'charge_info': {'watch_period': 7}} if paid else {}),
                 playlet_info={'statis': {'current_episode': n}, 'total_episode': 8, 'charge_info': {'charge_episodes': [*range(free + 1, 9)], 'limit_free_episode': None}})
        return a
    a['video']['play_addr'] = {'uri': 'v' + a['aweme_id'], 'url_list': []}
    a.update(series_paid_info={'item_price': 0, 'series_paid_status': 0}, series_info={'is_charge_series': int(where == '要买')},         # 说的是整部剧，免费的那几集也写着 1
             entertainment_video_paid_way={'paid_ways': [], 'paid_type': 0}, entertainment_product_info={'market_info': {'limit_free': {'in_free': False}}},
             mix_info={'mix_id': '76', 'mix_name': '自制短剧', 'statis': {'current_episode': n}})
    if paid:
        a['entertainment_product_info']['is_charge_video_origin'] = True
        if where == '合集':         # 别的地方都写着不收费，给的是一段 3 秒的「请前往抖音 App 观看」
            a['video'].update(duration=3055, play_addr={'uri': 'v' + a['aweme_id'], 'width': 540, 'height': 960, 'data_size': 66458, 'url_list': ['https://v5.example.invalid/tip']})
        elif where == '要买':
            a.update(charge_info={'is_charge_content': True, 'has_paid': False, 'mask_text': '购买后可看'}, entertainment_video_paid_way={'paid_type': 1, 'paid_ways': [{'paid_way': 1, 'type': 1}]})
        else:
            a['entertainment_video_paid_way'] = {'paid_type': 6, 'paid_ways': [{'paid_way': 7, 'type': 1}]}
    return a


@needs('yt_dlp')
class DouyinDetailTest(unittest.TestCase):
    """分享页最高只给 1080p：更高的写在作品网页自己请求到的详情里"""
    GEARS = [_gear(3840, 2160, 60, 1, 4000), _gear(3840, 2160, 60, 1, 4100, 'dash'), _gear(3840, 2160, 60, 2, 4200), _gear(2560, 1440, 60, 1, 2600),
             _gear(1920, 1080, 30, 1, 1900), _gear(1920, 1080, 30, 1, 1800), _gear(1024, 576, 30, 0, 1700), _gear(1280, 720, 30, 1, 1300)]

    def setUp(self):
        from app import douyin_comments, douyin_detail
        self.ex, self.dd, self.dc = core.yt().extractors, douyin_detail, douyin_comments
        self.tabs, self.got, self.captcha, self.away, self.really_open = [], [], '', 0, douyin_comments.open_tab
        test, clock = self, types.SimpleNamespace(now=1000.0)

        class Tab:
            def __init__(self, url, cookies, watch):
                self.url, self.cookies, self.watch, self.closed, self.got = url, cookies, watch, 0, list(test.got)
                test.tabs.append(self)

            def next(self, timeout):
                watch = self.watch
                clock.now += timeout + test.away            # away：手机切出去，整个软件被停住了几秒
                test.away = 0
                got = self.got.pop(0) if self.got else None
                return got if got and got[0].partition('?')[0].endswith(watch) else None           # 真的浏览器只转告要看的那几种请求（webpage.py）

            def readPosts(self, _key, js):
                return test.captcha

            def closePosts(self, _key):
                self.closed += 1
        self.clock = clock
        pace = self.ex._Pace(6, 4)
        pace.wait = mock.Mock()
        for p in (mock.patch.object(douyin_comments, 'open_tab', Tab), mock.patch.object(self.ex, '_douyin_pace', pace),
                  mock.patch.object(self.ex, 'page_fetch', lambda *a: None), mock.patch.object(self.ex, '_entry_pace', self.ex._Pace(99, 0)),
                  mock.patch.multiple(douyin_detail, _seen={}, _told={}, _fails=0, _again=0.0, _why='', _none=False, _asked=0.0, time=types.SimpleNamespace(
                      monotonic=lambda: clock.now, time=lambda: clock.now, sleep=lambda s: setattr(clock, 'now', clock.now + s)))):
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def detail(gears, aid='812', duration=82034, mix=None, **video):
        return (f'https://www-hj.douyin.com/aweme/v1/web/aweme/detail/?aweme_id={aid}', 200,
                json.dumps({'status_code': 0, 'aweme_detail': {'aweme_id': aid, 'mix_info': mix, 'video': {'duration': duration, 'bit_rate': gears, **video}}}))

    @staticmethod
    def list_of(gears, *aids, path='series', **video):
        return (f'https://www-hj.douyin.com/aweme/v1/web/{path}/aweme/?cursor=39&count=6', 200, json.dumps({'status_code': 0, 'aweme_list': [
            {'aweme_id': a, 'video': {'duration': 82034, 'bit_rate': gears, **video}} for a in aids]}))

    def parse(self, share=((720, 'h264', 1000),), source=(3840, 2160), real=None, dead=(), want=(), aid='812', more=False):
        """分享页给 share 这几档、作者传的是 source 时，解析出来的格式。real：某一档的地址里其实是什么；dead：打不开的域名；want：重新解析，原来选的是哪几档；
        more：一口气解析很多个"""
        ex = self.ex
        rows, asked = share if isinstance(share, dict) else dict(zip(('720p', '1080p', 'default'), share)), []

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
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger(), 'vd_want': dict.fromkeys(want), 'vd_more': more}) as ydl, mock.patch.object(ex.DouyinShareIE, '_probe', probe), \
                mock.patch.object(ex, 'probe_mp4_header', lambda head: head), mock.patch.object(ex, 'page_fetch', lambda *a: None):
            self.asked, self.ie = asked, ex.DouyinShareIE(ydl)
            return self.ie._extract_formats(aid, {'width': source[0], 'height': source[1], 'duration': 82034, 'play_addr': {'uri': 'v'}})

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
        self.assertFalse(out[-1]['vd_all_there_is'])            # 网页里明明列着更高的，只是对不上：不能说抖音只给到这档
        self.assertLessEqual(len(self.asked), 4 + 3 * 2)

    def test_not_given(self):
        """网页不给、是别的作品、加密的：照旧列分享页给的，不报错。连着没拿到的，歇一会儿再开网页，越歇越久"""
        def look(*got):
            self.got = list(got)
            return [f['format_id'] for f in self.parse()], len(self.tabs)
        url = self.detail([])[0]
        self.assertEqual(look((url, 200, '')), (['720p'], 1))
        self.assertEqual(look((url, 200, '{"status_code":8}')), (['720p'], 2))
        self.assertEqual(look(self.detail(self.GEARS)), (['720p'], 2))
        self.clock.now += 61
        self.assertEqual(look((url, 200, None), self.detail(self.GEARS, aid='999')), (['720p'], 3))      # 一直没有等到这个作品的
        self.clock.now += 61
        self.assertEqual(look(self.detail(self.GEARS)), (['720p'], 3))
        self.clock.now += 61
        self.assertEqual(look(self.detail(self.GEARS))[1], 4)                                       # 中间成功过一次，前面的不算了
        for i, row in enumerate((self.detail(self.GEARS, duration=80000), self.detail(self.GEARS, is_drm_source=True), self.detail([])), 5):
            self.dd._seen.clear()
            self.assertEqual(look(row), (['720p'], i))
        self.assertTrue(all(t.closed for t in self.tabs))

    def test_neighbours(self):
        """合集里的作品，网页还会自己去要从这一集起的几集，也带着完整的各档：一口气解析很多集时等它一下，记下来，后面几集不用再打开网页"""
        ids = lambda aid, **kw: [f['format_id'] for f in self.parse(aid=aid, **kw)]         # noqa: E731
        full = ['720p', '1080p-h265', '1440p60-h265', '2160p60-h265']
        mine, rest = self.detail(self.GEARS, mix={'mix_id': '1'}), self.list_of(self.GEARS, '812', '813', '814', '815', '816', '817')
        self.got = [mine, None, None, rest]
        self.assertEqual([ids(str(n), more=True) for n in range(812, 818)], [full] * 6)
        self.assertEqual(len(self.tabs), 1)
        self.dd._seen.clear()                                       # 列表先到，里面就有这一集：只多等几秒它自己的详情，没来就用列表里的
        self.got, start = [rest], self.clock.now
        self.assertEqual((ids('814', more=True), ids('817', more=True), len(self.tabs), self.clock.now - start < 5), (full, full, 2, True))
        for path in ('mix', 'series'):
            self.dd._seen.clear()
            self.got = [mine, self.list_of(self.GEARS, '812', '813', path=path)]
            ids('812', more=True)
            self.assertEqual(sorted(self.dd._seen), ['812', '813'])
        self.dd._seen.clear()                                       # 只解析一个的、不在合集里的：拿到就走，不多等
        for more, first in ((False, mine), (True, self.detail(self.GEARS))):
            self.dd._seen.clear()
            self.got, start = [first, None, None, rest], self.clock.now
            self.assertEqual((ids('812', more=more), self.clock.now - start < 1, len(self.dd._seen)), (full, True, 1))
        self.dd._seen.clear()                                       # 列表一直不来：最多多等几秒，这一集的照样有
        self.got, start = [mine], self.clock.now
        self.assertEqual((ids('812', more=True), self.clock.now - start < 5), (full, True))
        low, full_list = self.list_of(self.GEARS[-1:], '812', '813'), self.list_of(self.GEARS, '812', '813')
        for more, before in itertools.product((False, True), repeat=2):         # 列表里没有更高的，是来看它自己的详情的：列表先到，也接着等
            for got, opened in (([low, None, mine, low], True), ([full_list, None, mine], True), ([full_list], False)):         # 列表里就写着更高的：最多多等几秒
                self.dd._seen.clear()
                if before:
                    self.dd.keep(json.loads(low[2])['aweme_list'][0])
                self.got, start = got, self.clock.now
                gears, why = self.dd.higher('812', 82, 720, more=more, part=True)
                self.assertEqual(([g['format_id'] for g in gears][-1:], why, self.dd.known('812')[3], self.clock.now - start < 5), (['2160p60-h265'], '', 2 * opened, True))
        empty = self.detail([], mix={'mix_id': '1'})                # 它自己的详情里一档能用的都没有，列表里有低的：不能算成它自己说的
        self.dd._seen.clear()
        self.got = [empty, low]
        self.assertEqual((self.dd.higher('812', 82, 720, more=True, part=True), self.dd.listed('812', 82, 720, part=True)), (([], ''), False))
        self.dd._seen.clear()                                       # 列表里写的长短对不上，不是同一个片子：写得再清楚也不算，要看它自己的网页
        self.dd.keep({**json.loads(full_list[2])['aweme_list'][0], 'video': {'duration': 9000, 'bit_rate': self.GEARS}})
        self.got, tabs = [mine], len(self.tabs)
        self.assertEqual((self.dd.higher('812', 82, 720)[1], len(self.tabs) - tabs, self.dd.known('812')[1]), ('', 1, 82.034))
        self.got = [mine, full_list]                                # 它自己说过最高是哪一档，列表里也是：换成新的地址，照样算它自己说的
        self.dd._seen.clear()
        self.dd.higher('812', 82, 720, more=True)
        self.assertTrue(self.dd.listed('812', 82, 2160, part=True))
        self.dd._seen.clear()                                       # 列表里没有写各档的、加密的不能当成「没有更高的」
        self.got = [mine, self.list_of([], '813')]
        ids('812', more=True)
        self.assertEqual(list(self.dd._seen), ['812'])
        self.assertTrue(all(t.closed for t in self.tabs))

    def test_says_why(self):
        """原片更清楚却没查到的，要说得出是为什么、能不能再查；网页说了就这么多的，再查也没用"""
        def look(*got, **kw):
            nonlocal said
            self.got, self.dd._again = list(got), 0
            self.dd._seen.clear()
            out = self.parse(**kw)
            said = core.build_options({'formats': out, 'extractor_key': 'DouyinShare', 'duration': 82})[0].label.split(' · ')[1]
            return out[-1].get('vd_unconfirmed'), core.unseen({'formats': out, 'vd_source_side': 2160})
        url, said = self.detail([])[0], ''
        self.assertEqual((look((url, 200, '')), said), (('timeout', 'timeout'), '原画未确认'))
        self.assertEqual((look(self.detail([_gear(1280, 720, 30, 0, 900)])), said), ((True, ''), '抖音只给到这档'))
        self.assertEqual((look(self.detail(self.GEARS, duration=60000)), said), ((True, ''), '原画未确认'))         # 长短对不上，不敢用：里面有 4K，不能说成只给到这档
        self.assertEqual((look(self.detail(self.GEARS)), said), ((None, ''), 'H.265'))
        self.assertEqual(look(self.detail(self.GEARS), dead=['example.invalid', 'www.douyin.com']), ('timeout', 'timeout'))         # 给了，一个都打不开
        self.captcha = 'yes'
        self.assertEqual(look(), ('verify', 'verify'))
        self.captcha, self.got = '', [self.detail(self.GEARS)]
        self.assertEqual(self.parse()[-1]['vd_unconfirmed'], 'verify')                      # 歇着的时候也是这个原因
        note = core.preview_note({'formats': self.parse(), 'vd_source_side': 2160})
        self.assertIn('4K', note)
        self.assertIn('人机验证', note)
        self.assertEqual(core.preview_note({'formats': [{'vd_unconfirmed': True}], 'vd_source_side': 2160}), '')
        # 用户自己点了再查（换了网络、过了一阵子）：不用等歇完
        self.ex._douyin_pace.blocked = self.clock.now + 60
        self.ex.try_now()
        self.assertEqual((self.parse()[-1]['format_id'], self.ex._douyin_pace.blocked), ('2160p60-h265', 0))

    def test_some_not_reached(self):
        """最清楚的那一档没连上、低一点的连上了：也是没查到，再查一次可能就有。连上了、内容和写的不一样的，再查也一样"""
        def top(**kw):
            self.dd._seen.clear()
            self.got = [self.detail(self.GEARS)]
            out = self.parse(**kw)[-1]
            return out['format_id'], out.get('vd_unconfirmed')
        self.assertEqual(top(dead=['2160-60-1-4000-']), ('1440p60-h265', 'timeout'))
        self.assertEqual(top(dead=['1440-60-1-2600-']), ('2160p60-h265', None))
        self.assertEqual(top(real={'2160p60-h265': (39999, (3840, 2160, 'h265'), None)}), ('1440p60-h265', True))

    def test_a_few_lines_more(self):
        """画面高 1088 的（编码要凑成 16 的倍数）就是 1080p：分享页给的已经是最清楚的，不用打开网页，也不能说没查到"""
        out = self.parse(((720, 'h264', 1000), (1080, 'h264', 2000)), source=(1920, 1088))
        self.assertEqual(([f['format_id'] for f in out], [f.get('vd_unconfirmed') for f in out], self.tabs), (['720p', '1080p'], [None] * 2, []))

    def test_a_few_lines_less(self):
        """剪辑软件凑出来的 1072、1066、716：比 1080、720 小一点点，手里那份就是原片。不能当成没查全：多开网页、写「原画未确认」、不自动下载"""
        for w, h in ((1920, 1072), (1896, 1066), (1072, 1920), (1280, 716)):
            with self.subTest(w=w, h=h):
                side = min(w, h)
                out = self.parse(((540, 'h264', 1000), (side, 'h264', 2000), (side, 'h264', 90000)), source=(w, h))
                self.assertEqual(([f['format_id'] for f in out], out[-1]['format_note'], [f.get('vd_unconfirmed') for f in out], self.tabs),
                                 (['720p', '1080p', 'original'], '原画', [None] * 3, []))
        # 真的没查全时，说的还是平常的叫法
        info = {'vd_source_side': 1072, 'formats': [{'vd_unconfirmed': 'timeout'}]}
        self.assertIn('作者传的是 1080P，', core.preview_note(info))

    def test_second_look_got_less(self):
        """「再查一次」还是没查全：最高的低了，或者一样高、原来有的 60 帧、HDR、原画那一行没了，就是比原来少。多了 60 帧的不算少。手机的 ParseLinesTest 里是同一张表"""
        def opts(tags):
            return [core.QualityOption('', t, t, 'video' if t[0].isdigit() or t[0] == '原' else 'audio', int(''.join(x for x in t.split('p')[0] if x.isdigit()) or 0)) for t in tags.split()]
        for old, new, less in (('1080p 720p 音频', '720p 音频', True), ('1080p 720p', '1080p', False), ('720p', '1080p 720p', False),
                               ('1080p60 1080pHDR 1080p', '1080p 720p', True), ('1080p60 1080p', '1080p', True), ('1080pHDR 1080p', '1080p60 1080p', True),
                               ('1080p', '1080p60', False), ('1080p', '1080pHDR', True), ('1080pHDR 1080p', '1080p60HDR 1080p', False),
                               ('原画1080p 1080p', '1080p', True), ('1080p60 720p60', '1080p60 720p', False), ('1080p', '音频', True), ('音频', '1080p', False)):
            self.assertEqual(core.got_less(opts(old), opts(new)), less, (old, new))
        # 设置里关掉了 HDR 再查：原来的 HDR 那几行不算，不能因为少了它就留着旧的。别的照旧
        for old, new, less in (('1080pHDR 1080p', '1080p 720p', False), ('1440pHDR 1080p', '1080p', False), ('1080p60HDR 1080p60 1080p', '1080p', True),
                               ('1080pHDR', '720p 音频', False), ('1080pHDR 1080p', '720p', True)):
            self.assertEqual(core.got_less(opts(old), opts(new), False), less, (old, new, '关掉了 HDR'))

    def test_paused_while_checking_formats(self):
        """作品页把几档画质交给其他线程核实时，也要能收到这张卡片的暂停信号。"""
        from app import fastdl, pacing
        stopped = threading.Event()

        class Probes(dict):
            def get(self, _):
                stopped.set()
                pacing.check()
        self.got = [self.detail(self.GEARS)]
        with pacing.parsing(stopped.is_set), self.assertRaises(fastdl.Cancelled):
            self.parse(real=Probes(check=True))
        self.assertTrue(stopped.is_set())

    def test_paused_closes_tab(self):
        """打开作品页时卡片移除或暂停，关掉这一个网页，不记成网站超时。"""
        from app import fastdl, pacing
        with pacing.parsing(lambda: bool(self.tabs)), self.assertRaises(fastdl.Cancelled):
            self.dd.visit('812')
        self.assertEqual((self.tabs[0].closed, self.dd._fails, self.dd.resting()), (1, 0, 0))

    def test_line_waits_once(self):
        """一口气解析很多个，网页一直打不开（网站不给、网络不通）：排着的只陪着等一次，不能越等越久。先给分享页的，写明没查到；歇够了再试一次网页"""
        self.got, waits = [(self.detail([])[0], 200, '')], []
        for i in range(20):
            waits.append(round(self.dd.resting()))
            self.clock.now += self.dd.resting() + 5
            self.dd.keep({'aweme_id': str(812 + i), 'video': {'duration': 82034, 'bit_rate': self.GEARS[6:7]}})           # 列表里只写着低的：歇着的时候也不能当成「就这么多」
            self.assertEqual(self.parse(aid=str(812 + i), more=True)[-1]['vd_unconfirmed'], 'timeout')
        self.assertEqual(waits, [0, 60] + [0] * 18)
        self.assertEqual(len(self.tabs), 3)
        self.clock.now += 120
        self.got = [self.detail(self.GEARS, aid='900')]
        self.assertEqual((self.parse(aid='900', more=True)[-1]['format_id'], self.dd._fails), ('2160p60-h265', 0))

    def test_no_browser(self):
        """没有浏览器、手机的网页组件太旧：查不了，再查也一样。不说「没查到」（不然要自动下载的一直等着），也不用陪着排队"""
        known = {'812': (time.time(), {'aweme_id': '812', 'video': {'width': 2160, 'height': 3840}})}
        link = 'https://www.douyin.com/video/812'
        with mock.patch.dict(self.ex._douyin_items, known, clear=True), mock.patch('app.browser.find_browser', lambda *a: (None, '')), \
                mock.patch.object(self.dc, 'open_tab', self.really_open):
            self.assertTrue(self.ex.needs_queue(link))
            for _ in range(3):
                out = self.parse(more=True)
                self.assertEqual((out[-1]['vd_unconfirmed'], core.unseen({'formats': out, 'vd_source_side': 2160})), (True, ''))
                self.assertIn('原画未确认', core.build_options({'formats': out})[0].label)        # 没去看过，不能说成抖音只给到这里
            self.assertEqual((self.dd._fails, self.dd.resting(), self.ex.needs_queue(link)), (0, 0, False))
            for old, why in ((True, True), (False, 'timeout')):     # 手机：网页组件太旧的才是查不了，一时打不开的不是
                phone = mock.Mock(**{'openPosts.return_value': False, 'tooOld.return_value': old})
                with mock.patch.object(self.dc.douyin_posts, 'phone', phone):
                    self.assertEqual(self.parse()[-1]['vd_unconfirmed'], why)
        self.got = [self.detail(self.GEARS)]                        # 后来装上了
        self.assertEqual((self.parse()[-1]['format_id'], self.dd._none), ('2160p60-h265', False))

    def test_share_page_wants_captcha(self):
        """分享页正要人机验证：不去打开作品的网页，原因照实说，不算网页没给（算的话后面的要陪着歇）"""
        self.ex._douyin_pace.blocked = self.clock.now + 60
        self.ex._douyin_pace.wait.side_effect = self.ex._Captcha('抖音要求人机验证', expected=True)
        self.got = [self.detail(self.GEARS)]
        for _ in range(3):
            self.assertEqual(self.parse(more=True)[-1]['vd_unconfirmed'], 'verify')
        self.assertEqual((self.dd._fails, self.dd.resting(), self.tabs), (0, 0, []))

    def test_asked_again(self):
        """网页给了地址，却一个都打不开：用户点「再查一次」，还打不开就重新打开网页，不能一直拿着那几个旧的"""
        self.got, dead = [self.detail(self.GEARS)], ['example.invalid', 'www.douyin.com']
        self.assertEqual((self.parse(dead=dead)[-1]['vd_unconfirmed'], len(self.tabs)), ('timeout', 1))
        self.clock.now += 20
        real = self.dc.open_tab

        def tab(*a):
            dead.clear()
            return real(*a)
        with mock.patch.object(self.dc, 'open_tab', tab):
            self.assertEqual((self.parse(dead=dead)[-1]['vd_unconfirmed'], len(self.tabs)), ('timeout', 1))      # 自己重试的，不反复开网页
            self.ex.try_now()
            self.assertEqual((self.parse(dead=dead)[-1]['format_id'], len(self.tabs)), ('2160p60-h265', 2))

    def test_retry_elsewhere(self):
        """重试别的网站的卡片：抖音正要人机验证的，照样歇着；里面有抖音的才不歇。两端一样"""
        self.enterContext(mock.patch.object(sys, 'path', [BRIDGE, *sys.path]))
        import android_bridge as b
        self.enterContext(mock.patch.object(b, '_core', core))
        other, ours = ['https://www.youtube.com/watch?v=1'], ['https://www.youtube.com/watch?v=1', 'https://v.douyin.com/abc/']
        for ask in (core.try_now, lambda urls: b.try_now(json.dumps(urls))):
            self.dd.rest()
            ask(other)
            self.assertTrue(self.dd.shut())
            ask(ours)
            self.assertFalse(self.dd.shut())

    def test_wanted_is_known(self):
        """下到一半重新解析：播放入口这次给到了原片那么清楚，原来选的那一档早先记着、还打得开：接着用，不为它打开网页（正要人机验证的话，好好的任务就停了）"""
        self.dd.keep(json.loads(self.list_of([_gear(1920, 1080, 30, 1, 1900)], '812')[2])['aweme_list'][0])
        self.captcha = 'yes'
        entry = {'1080p': (1080, 'h264', 25000), 'default': (2160, 'h265', 99000)}
        self.assertEqual([f['format_id'] for f in self.parse(entry, want=('1080p-h265',))], ['1080p', 'original', '1080p-h265'])
        self.assertEqual((self.tabs, self.ie._shut), ([], False))
        self.assertEqual([f['format_id'] for f in self.parse(entry, want=('1440p60-h265',))], ['1080p', 'original'])         # 真的没记着的，才去看；看不成，记着是因为要验证
        self.assertEqual((len(self.tabs), self.ie._shut), (1, True))

    def test_too_old_to_keep(self):
        """合在一起记的，按最早给的那一档算时间：地址过几个小时就失效，不能靠新来的一直续下去。同一档里小的那份只用来看它是几帧，不连累大的"""
        def tell(gear):
            self.dd.keep({'aweme_id': '812', 'video': {'duration': 82034, 'bit_rate': [gear]}})
        tell(self.GEARS[0])
        self.clock.now += 5000
        tell(self.GEARS[6])
        self.assertEqual([g['format_id'] for g in self.dd.known('812')[2]], ['576p-h264', '2160p60-h265'])
        self.clock.now += 5000
        self.assertIsNone(self.dd.known('812'))
        tell({**self.GEARS[6], 'play_addr': {**self.GEARS[6]['play_addr'], 'data_size': 7}})
        self.clock.now += 5000
        tell(self.GEARS[6])
        self.clock.now += 5000
        _, _, gears, _ = self.dd.known('812') or [()] * 4
        self.assertEqual(len(gears), 2)

    def test_smaller_file_of_the_same_row(self):
        """同一档里小的那份顶不了大的：大的地址过期了，要去换新的。一样清楚、只是编码不一样的顶得了"""
        big, small, other = self.dd._gears({'bit_rate': [_gear(1920, 1080, 60, *x) for x in ((1, 3000), (1, 1900), (0, 900))]})
        self.assertEqual([self.dd.covered(g, [o]) for g, o in ((big, small), (small, big), (big, big), (big, other))], [False, True, True, True])

    def test_labels_are_kept(self):
        """同一份文件，一处写着是 60 帧、HDR，一处没写：写过的都算，先来后到都一样；地址用后来的。忘掉了、过期了，再给一次也还知道（中间先来了别的几档也一样）"""
        def tell(where, *said):
            for more in said:
                g = _gear(1920, 1080, 0, 1, 1900)
                self.dd.keep({'aweme_id': '812', 'video': {'duration': 82034, 'bit_rate': [{**g, **more, 'play_addr': {**g['play_addr'], 'url_list': [f'https://{where}.example.invalid/x']}}]}})
            g, = [g for g in self.dd.known('812')[2] if g['width'] == 1920]
            return g['format_id'], g['fps'], g['dynamic_range'], g['urls'][0][8:11], self.dd.frames('812') == {self.dd.which(g): 60}
        for said in (({'FPS': 60, 'HDR_type': '10'}, {}), ({}, {'FPS': 60, 'HDR_bit': '10'}), ({'FPS': 60}, {'HDR_type': '10'}), ({'HDR_type': '10'}, {'FPS': 60})):
            for memory in self.dd._seen, self.dd._told:
                memory.clear()
            self.assertEqual(tell('new', *said), ('1080p60-h265-hdr', 60, 'HDR10', 'new', True))
            for gone in (lambda: self.dd._seen.clear(), lambda: setattr(self.clock, 'now', self.clock.now + 9999)):
                gone()
                self.dd.keep({'aweme_id': '812', 'video': {'duration': 82034, 'bit_rate': [_gear(1280, 720, 0, 0, 0.5)]}})
                self.assertEqual(tell('now', {}), ('1080p60-h265-hdr', 60, 'HDR10', 'now', True))

    def test_late_detail(self):
        """列表先到、写的不够用（或者是别的作品的），它自己的详情过了七秒才来：等得到"""
        for first in (self.list_of(self.GEARS[6:7], '812'), self.list_of(self.GEARS, '999')):
            self.dd._seen.clear()
            self.got = [first, *[None] * 13, self.detail(self.GEARS)]
            self.assertEqual(self.parse()[-1]['format_id'], '2160p60-h265')

    def test_series_waits_too(self):
        """短剧和合集一样，等它一下：后面几集不用再打开网页"""
        url, code, body = self.detail(self.GEARS)
        body = json.loads(body)
        body['aweme_detail']['series_info'] = {'series_id': '1'}
        self.got = [(url, code, json.dumps(body)), None, None, self.list_of(self.GEARS, '812', '813')]
        self.assertEqual([self.parse(aid=a, more=True)[-1]['format_id'] for a in ('812', '813')], ['2160p60-h265'] * 2)
        self.assertEqual(len(self.tabs), 1)

    def test_captcha_while_waiting_for_the_rest(self):
        """它自己的详情拿到了，等后面几集时弹出验证：这一个照样解析成，后面的不再去撞。用户这时候已经做完了的，照样去开"""
        for done in (False, True):
            self.dd._seen.clear()
            self.dd._again = 0
            self.got, self.captcha = [self.detail(self.GEARS, mix={'mix_id': '1'})], 'yes'
            with mock.patch('app.human_check.refused', lambda *_a, done=done: not done):
                self.assertEqual(self.parse(more=True)[-1]['format_id'], '2160p60-h265')
            self.assertEqual(self.dd.shut(), not done)

    def test_one_page_at_a_time(self):
        """几个作品同时来看：同一时候只开着一个网页"""
        most, real, self.got = [], self.dc.open_tab, [self.detail(self.GEARS, aid=n) for n in '1234']

        def slow(*a):
            most.append(1 + sum(not t.closed for t in self.tabs))
            tab = real(*a)
            time.sleep(.05)
            return tab
        with mock.patch.object(self.dc, 'open_tab', slow):
            jobs = [threading.Thread(target=t, args=a) for t, a in ((self.dd.higher, ('1', 82, 1080)), (self.dd.higher, ('2', 82, 1080)), (self.dd.visit, ('3',)), (self.dd.visit, ('4',)))]
            [j.start() for j in jobs]
            [j.join() for j in jobs]
        self.assertEqual((len(most), max(most)), (4, 1))

    def test_who_waits(self):
        """抖音的网页歇着的时候谁陪着等：要人机验证的不等（要很久，马上去说原因）；信息都有、不用打开网页的也不等；没有浏览器的不用排"""
        now, link = time.time(), 'https://www.douyin.com/video/'
        self.dd.rest()
        self.assertEqual(self.ex.resting(link + '999'), 0)
        self.dd.rest('timeout', 30)
        with mock.patch.dict(self.ex._douyin_items, {n: (now, {'aweme_id': n, 'video': {'width': w, 'height': h}}) for n, w, h in (('7', 1080, 1920), ('8', 2160, 3840))}):
            self.assertEqual([round(self.ex.resting(link + n)) for n in ('7', '8', '999')], [0, 30, 30])
            self.dd._again = 0
            with mock.patch.object(self.dc, 'open_tab', side_effect=self.dc.NoPage('没有')):
                self.dd.higher('8', 82, 1080)
            self.assertFalse(self.ex.needs_queue(link + '8'))
        self.dd._fails = 5
        self.dd.rest('timeout', 900)
        self.dd.wake()                  # 用户自己点了再试：从头算，后面的也还陪着等一次
        self.assertEqual((self.dd.resting(), self.dd._fails), (0, 0))

    def test_list_says_less(self):
        """合集列表里写的各档比作品自己的详情少：留着详情的"""
        few = [_gear(1280, 720, 30, 0, 900)]
        self.got = [self.detail(self.GEARS, mix={'mix_id': '1'}), self.list_of(few, '812', '813')]
        self.assertEqual(self.parse(more=True)[-1]['format_id'], '2160p60-h265')
        self.assertEqual(sorted(self.dd._seen), ['812', '813'])

    def test_batch_tries_twice(self):
        """一口气解析很多个：一时没拿到，隔几秒再开一次网页，不能就这么少了几档；单个的不让人多等。碰到人机验证绝不再试"""
        blank = self.detail([])[0], 200, ''
        opened = []

        def tab(url, cookies, watch):
            self.got = [blank] if not opened else [self.detail(self.GEARS)]
            opened.append(url)
            return real(url, cookies, watch)
        real = self.dc.open_tab
        with mock.patch.object(self.dc, 'open_tab', tab):
            self.assertEqual((self.parse()[-1]['format_id'], len(opened)), ('720p', 1))
            opened.clear()
            self.dd._fails = 0
            self.assertEqual((self.parse(more=True)[-1]['format_id'], len(opened)), ('2160p60-h265', 2))
        self.dd._seen.clear()
        self.captcha, self.got, n = 'yes', [], len(self.tabs)
        self.assertEqual((self.parse(more=True)[-1]['format_id'], len(self.tabs) - n), ('720p', 1))

    def test_page_names_the_paid_ones(self):
        """作品的网页带来了后面几集：写着付费的一起记下，不用再一集一集打开网页去看"""
        rows = [_episode(n, '看广告') for n in range(4, 9)]
        self.got = [self.detail(self.GEARS, aid='706', mix={'mix_id': '76'}), (self.list_of([], '1')[0], 200, json.dumps({'status_code': 0, 'aweme_list': rows}))]
        with mock.patch.dict(self.ex._douyin_items, clear=True), mock.patch.dict(self.ex._douyin_paid, clear=True):
            self.parse(aid='706', more=True)
            self.assertEqual([self.ex.paid(f'https://www.douyin.com/video/{n}') for n in range(704, 709)], [False, False, True, True, True])

    def test_batch_leaves_the_entry_alone(self):
        """一口气解析很多个：核实各档用直接的地址，不去碰会要人机验证的播放入口；记下来的照样是入口（直接的地址过几个小时就失效）"""
        self.got = [self.detail(self.GEARS)]
        top = self.parse(more=True)[-1]
        self.assertFalse([u for u in self.asked if '/aweme/v1/play/' in u and 'snssdk' not in u])
        self.assertIn('/aweme/v1/play/', top['url'])
        self.assertEqual(top['vd_verified_url'], 'https://cdn.example.invalid/x')
        self.assertEqual(self.parse(more=True, dead=['v5.example.invalid'])[-1]['format_id'], '2160p60-h265')      # 直接的打不开，才去问入口
        self.assertTrue([u for u in self.asked if 'www.douyin.com' in u])

    # 网页也给了 H.264 的；播放入口给的就是同样的文件
    BOTH = [_gear(1280, 720, 30, 0, 1500), _gear(1920, 1080, 30, 0, 2500)]
    ENTRY = {'540p': (576, 'h264', 17000), '720p': (720, 'h264', 15000), '1080p': (1080, 'h264', 25000)}

    def ratios(self):
        return [re.search(r'ratio=(\w+)', u)[1] for u in self.asked if 'snssdk' in u]

    def test_batch_is_the_same(self):
        """一口气解析很多个，列出来的和只解析一个时一样，编号也一样：以后重新解析才接得上。作品网页给的低档不拿来用，播放入口不一定有；
        同一档有 30 帧、60 帧的，也说不准播放入口给的是哪一份"""
        fast = _gear(1280, 720, 60, 0, 1600)
        for gears, entry in (([*self.GEARS, *self.BOTH], self.ENTRY), (self.GEARS, {'720p': (720, 'h264', 15000)}), ([fast, *self.BOTH], self.ENTRY)):
            self.GEARS = gears
            self.dd._seen.clear()
            self.got = [self.detail(gears, mix={'mix_id': '1'}), self.list_of(gears, '812', '813')]
            self.parse(entry, more=True)
            what = lambda out: [{k: v for k, v in f.items() if k != 'vd_verified_url'} for f in out]         # noqa: E731
            one, out = (what(self.parse(entry, aid='813', more=more)) for more in (False, True))
            self.assertEqual((out, self.ratios()), (one, ['540p', '720p', '1080p', 'default']))

    def test_batch_keeps_every_kind(self):
        """播放入口最高只给 720p，网页里的 1080p 有好几种（H.264、60 帧、H.265）：一口气解析很多个，也都要列，和只解析一个时一样"""
        self.GEARS = [_gear(1280, 720, 30, 0, 1500), _gear(1920, 1080, 30, 0, 2500), _gear(1920, 1080, 60, 0, 2700), _gear(1920, 1080, 60, 1, 2600)]
        self.got = [self.detail(self.GEARS)]
        kinds = lambda **kw: [(f['format_id'], f['height'], f['filesize']) for f in self.parse(((720, 'h264', 15000),) * 3, (1920, 1080), **kw)]        # noqa: E731
        one = kinds()
        self.assertEqual([x[0] for x in one], ['default', '1080p-h264', '1080p60-h264', '1080p60-h265'])
        self.assertEqual(kinds(more=True), one)

    def test_batch_still_picks_the_original(self):
        """作者传的是 1080p 60 帧：一口气解析很多个，默认选的也还是原画，不是网页压过的那一份"""
        self.GEARS = [_gear(1280, 720, 30, 0, 1500), _gear(1280, 720, 60, 0, 1600), _gear(1920, 1080, 60, 0, 2700)]
        self.got = [self.detail(self.GEARS)]
        share = {'720p': (720, 'h264', 15000), '1080p': (1080, 'h264', 27000), 'default': (1080, 'h264', 90000)}
        self.parse(share, (3840, 2160))
        out = self.parse(share, (1920, 1080), more=True)
        self.assertEqual((self.ratios(), [f['format_id'] for f in out]), (['540p', '720p', '1080p', 'default'], ['720p', '1080p', 'original']))
        self.assertIn('原画', core.build_options({'formats': out, 'extractor_key': 'DouyinShare', 'duration': 82})[0].label)

    def test_wanted_one_needs_verify(self):
        """接着下一半的，原来选的那一档只有作品的网页才给，网页正要人机验证：记下来，任务上才有「去验证」，不能只说没拿到"""
        share = {'720p': (720, 'h264', 1000), 'default': (1080, 'h264', 50000)}
        self.captcha = 'yes'
        for want, shut in (('1080p-h265', True), ('720p', False)):
            self.assertEqual(([f['format_id'] for f in self.parse(share, (1920, 1080), want=[want])], self.ie._shut), (['720p', 'original'], shut))
        self.captcha, self.dd._again = '', 0
        self.got = [self.detail([])]                    # 网页说没有这一档：不是验证的事
        self.assertEqual(([f['format_id'] for f in self.parse(share, (1920, 1080), want=['1080p-h265'])], self.ie._shut), (['720p', 'original'], False))

    def test_pictures_do_not_wait_for_videos(self):
        """作品的网页一时没给视频的各档，歇着：图文要看的是另一种网页，不陪着等"""
        now, sharp = time.time(), {'width': 2160, 'height': 3840}
        self.dd.rest('timeout', 30)
        with mock.patch.dict(self.ex._douyin_items, {'8': (now, {'aweme_id': '8', 'video': sharp}), '9': (now, {'aweme_id': '9', 'video': sharp, 'images': [{}]})}):
            self.assertEqual([round(self.ex.resting(f'https://www.douyin.com/video/{n}')) for n in (8, 9)], [30, 0])

    def test_original_is_the_same_file(self):
        """播放入口给的「原片」就是网页里的某一档：只列一行，记成原片的入口"""
        self.GEARS = [_gear(1280, 720, 30, 0, 1500), _gear(1024, 576, 30, 0, 900)]
        self.got = [self.detail(self.GEARS)]
        self.parse(source=(3840, 2160), more=True)
        out = self.parse(((0, '', 0), (0, '', 0), (720, 'h264', 15000)), source=(1280, 720), more=True)
        self.assertEqual([(f['format_id'], f['format_note'], f['height']) for f in out], [('original', '原画', 720)])
        self.assertIn('ratio=default', out[-1]['url'])

    def test_list_has_the_lowest_one(self):
        """合集列表里每一集本来就带着一份 H.264：一口气解析很多个时也不用再问播放入口。比例特别的认不准是哪一档，照旧去问"""
        def low(w, h, urls=('https://v5.example.invalid/576-30-0-1700-mp4/a',), more=True):
            self.asked = []
            video = {'width': 3840, 'height': 2160, 'duration': 82034, 'play_addr': {'uri': 'v', 'width': w, 'height': h, 'data_size': 17000, 'url_list': [
                'https://api-play.amemv.com/aweme/v1/play/?video_id=v', *urls]}}

            def probe(_self, _aid, url, name, _side=0, **kw):
                self.asked.append(url)
                side, codec, size = {'540p': (576, 'h264', 17000), 'default': (2160, 'h265', 90000)}.get(name) or (0, '', 0)
                return (size, (w, h, codec) if 'v5' in url else (side * 16 // 9, side, codec), 'https://cdn.example.invalid/x') if side else (None, b'', None)
            with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger(), 'vd_more': more}) as ydl, mock.patch.object(self.ex, 'page_fetch', None), \
                    mock.patch.object(self.ex.DouyinShareIE, '_probe', probe), mock.patch.object(self.ex, 'probe_mp4_header', lambda head: head):
                return [(f['format_id'], f['url'].partition('video_id=')[2], f['vd_verified_url']) for f in self.ex.DouyinShareIE(ydl)._extract_formats('812', video)]
        both = [('540p', 'v&ratio=540p&line=0', 'https://cdn.example.invalid/x'), ('original', 'v&ratio=default&line=0', 'https://cdn.example.invalid/x')]
        self.assertEqual((low(1024, 576), self.ratios()), (both, ['720p', '1080p', 'default']))
        for w, h, kw in ((1024, 576, dict(more=False)), (1024, 576, dict(urls=())), (1280, 576, {}), (1024, 436, {})):
            with self.subTest(w=w, h=h, **kw):
                self.assertEqual((low(w, h, **kw), self.ratios()), (both, ['540p', '720p', '1080p', 'default']))

    def test_one_address_of_each_kind(self):
        """记下来的地址：带签名的入口一个，直接的一个。合集列表里先写两个直接的、再写两个入口，以前两个直接的都丢了"""
        g = _gear(1280, 720, 30, 1, 1300)
        urls = ['https://v11.example.invalid/a', 'https://v5.example.invalid/a', 'https://api-play.amemv.com/aweme/v1/play/?a', 'https://api.amemv.com/aweme/v1/play/?a']
        for have, want in ((urls, [urls[2], urls[0]]), (urls[:2], urls[:2]), (urls[2:], urls[2:]), (urls[1:3], [urls[2], urls[1]]), (['http://v5.example.invalid/a'], None)):
            g['play_addr']['url_list'] = have
            self.assertEqual([x['urls'] for x in self.dd._gears({'bit_rate': [g]})], [want] if want else [])

    def test_kept_too_long(self):
        """早先记下的地址已经失效：忘掉它，重新打开一次网页，不能说成没有"""
        self.got = [self.detail(self.GEARS)]
        self.parse()
        self.clock.now += 3000
        self.assertEqual((self.parse()[-1]['format_id'], len(self.tabs)), ('2160p60-h265', 1))
        with mock.patch.object(self.dd, '_KEEP', 9000):
            real = self.dc.open_tab

            def tab(*a):
                dead.clear()
                return real(*a)
            dead = ['example.invalid', 'www.douyin.com']
            with mock.patch.object(self.dc, 'open_tab', tab):
                self.assertEqual((self.parse(dead=dead)[-1]['format_id'], len(self.tabs)), ('2160p60-h265', 2))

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
        self.assertEqual((self.dd.higher('999', 82, 720), len(self.tabs)), (([], 'verify'), 1))         # 半小时里不再打开网页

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
                                    ('KuaishouShare', 'https://v.kuaishou.com/AbC', {'to': 'https://www.kuaishou.com/user/3x'}, '快手的个人主页.*打开想下载的那个视频'),
                                    ('KuaishouShare', 'https://v.kuaishou.com/AbC', {'stuck': 'https://www.kuaishou.com/user/3x'}, '快手的个人主页'),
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

    def test_filename_episode_keeps_source_order_and_group(self):
        from app import collection, bili_lists
        pages = [{'bvid': 'BV1aaaaaaaaa', 'title': '开场'},
                 {'bvid': 'BV1bbbbbbbbb', 'title': '正片', 'pages': [{'page': 1}, {'page': 2}]}]
        entries = collection._season_entries(pages)
        self.assertEqual([e.get('episode') for e in entries], ['第01集', '第02集 P01', '第02集 P02'])
        for kind in ('合集', '系列', '收藏夹'):
            src = {'key': 'x', 'kind': kind}
            with mock.patch.object(bili_lists, 'load', return_value=[{'url': 'a'}, {'url': 'b'}]):
                col = bili_lists._with_entries({'kind': 'UP 主'}, src, None)
            self.assertEqual(col['entries'][1].get('episode'), '第02集' if kind != '收藏夹' else None)

    def test_many_parts_do_not_change_other_episode_widths(self):
        from app import collection
        pages = [{'bvid': 'BV1aaaaaaaaa'}, {'bvid': 'BV1bbbbbbbbb', 'pages': [{'page': n} for n in range(1, 102)]}]
        entries = collection._season_entries(pages)
        self.assertEqual([entries[i]['episode'] for i in (0, 1, -1)], ['第01集', '第02集 P001', '第02集 P101'])
        self.assertEqual([e['episode'] for e in entries], sorted(e['episode'] for e in entries))

    def test_playlist_selection_uses_original_number(self):
        from app import collection
        from app.task_files import episode_heading
        self.assertEqual(episode_heading('微积分 p02 1.2 函数', 'P02'), 'P02 微积分 1.2 函数')
        self.assertEqual(episode_heading('第03集 旅行', '第03集'), '第03集 旅行')
        self.assertEqual(episode_heading('第3集', '第03集'), '第03集')
        self.assertEqual(episode_heading('标题', ''), '标题')
        source = {'playlist_count': 103, 'entries': [
            {'url': 'https://example.com/a', 'episode_number': 17, 'playlist_index': 4},
            {'url': 'https://example.com/b', 'playlist_index': 23},
            {'url': 'https://example.com/c'}]}
        rows = collection.from_playlist(source)['entries']
        self.assertEqual([e.get('episode') for e in rows], ['第017集', '第023集', '第003集'])
        self.assertEqual(collection.paid_part([{**rows[1], 'paid': True}]), '有 1 个')
        self.assertEqual(collection.from_playlist({'entries': [None, *source['entries']]})['entries'][-1]['episode'], '第04集')
        for kind in ('抖音主页', '频道视频', '收藏夹'):
            self.assertTrue(all(not e.get('episode') for e in collection.from_playlist(source, kind)['entries']))
        self.assertFalse(collection.from_playlist(source, '短剧')['entries'][2].get('episode'))

    def test_old_lists_are_numbered_when_reopened(self):
        from app.result_store import open_list
        old = dict(kind='播放列表', entries=[dict(url='a'), dict(url='b', no=9)])
        self.assertEqual([e.get('episode') for e in open_list(old)['entries']], ['第01集', '第09集'])
        old = dict(kind='UP 主', source='season:1:2', sources=[dict(key='season:1:2', kind='合集')], entries=[dict(url='a')])
        self.assertEqual(open_list(old)['entries'][0].get('episode'), '第01集')

    @needs('PySide6')
    @needs('yt_dlp')
    def test_selected_episode_reaches_task_and_restored_card(self):
        from app import collection, results_page as page
        from app.kept_results import KeptResults
        from app.config import Settings
        sheet = collection.from_playlist({'entries': [
            {'url': f'https://example.com/{i}', 'title': '旅行'} for i in range(1, 8)]})
        host = mock.Mock(rows={}, fresh=False, settings=Settings(filename_template='custom:episode,title'))
        host._submit_urls = types.MethodType(page.ResultsPage._submit_urls, host)
        host._new_row = lambda url, at: host.rows.setdefault(at, page.ResultRow(at, url)).token
        with mock.patch.object(page, 'EpisodeDialog') as dlg, mock.patch.object(page, 'QTimer'):
            dlg.return_value.selected, dlg.return_value.auto_download = [sheet['entries'][5]], False
            page.ResultsPage._choose_episodes(host, sheet)
        row = host.rows[0]
        info = dict(id='6', title='旅行', webpage_url=row.url, extractor_key='Youtube',
                    formats=[dict(format_id='v', url='http://127.0.0.1:9/v', ext='mp4', vcodec='avc1', height=720)])
        video = core.Parser._make(row.url, info, host.settings)
        video.cached = 1
        page.ResultsPage._on_parsed(host, 0, video)
        head = KeptResults._kept_head(row)
        body = {'info': info, 'locked': '', 'col': None}
        restored = KeptResults._kept_card(host, 's', head, body)[2]
        with core.new_ydl(core.base_options(host.settings, core._Logger())) as ydl:
            for v in (row.video, restored):
                task = core.DownloadTask(v, v.options[0], _TMP)
                tmpl = core.DownloadManager._outtmpl(task, host.settings)
                name = ydl.prepare_filename({**info, 'ext': 'mp4'}, outtmpl=tmpl)
                self.assertEqual(os.path.basename(name), '第06集_旅行.mp4')
        self.assertNotIn('episode', info)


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

    def test_reserved_self_never_opens_a_public_profile(self):
        from app import douyin_posts as posts
        ex = self.ex
        with mock.patch.object(posts, 'first', return_value=([], {})) as read, mock.patch.object(ex, '_look_around'), \
                mock.patch.object(ex.human_check, 'sent'), core.yt().YoutubeDL({'quiet': True}, auto_init=False) as ydl:
            for url in ('https://www.douyin.com/user/self', 'https://www.douyin.com/user/self?showTab=favorite_collection',
                        'https://www.iesdouyin.com/share/user/SeLf/?from=share'):
                self.assertTrue(ex.DouyinUserIE.suitable(url))  # 由专属提取器解释，不让通用解析器接手
                with self.assertRaisesRegex(ex.ExtractorError, '我的抖音收藏夹'):
                    ex.DouyinUserIE(ydl)._real_extract(url)
                with mock.patch.object(ex.DouyinShareIE, '_land', return_value=(None, '<html>', url)), \
                        self.assertRaisesRegex(ex.ExtractorError, '我的抖音收藏夹'):
                    ex.DouyinShareIE(ydl)._real_extract('https://v.douyin.com/test')
            read.assert_not_called()
            self.assertEqual(ex.DouyinUserIE.canonical('https://www.douyin.com/user/self_writer'),
                             'https://www.douyin.com/user/self_writer')
            self.assertEqual(ex.DouyinShareIE.work_id('https://www.douyin.com/user/self?modal_id=765'), '765')

    @needs_program('node')
    def test_self_redirect_or_changed_author_never_reads_private_dom(self):
        from app import douyin_posts as posts
        js = r"""
        global.location = {hostname:'www.douyin.com', pathname:'/user/self', origin:'https://www.douyin.com'};
        global.self = global.top = global.window = global;
        global.performance = {now:()=>9000};
        global.XMLHttpRequest = class { send() {} };
        let reads=0;
        const root={innerText:'',querySelectorAll(){
          reads++;
          return [{href:'https://www.douyin.com/video/123',innerText:'个人作品',querySelector:()=>null}];
        }};
        global.document={title:'',body:{innerText:''},querySelector:q=>q.includes('post-list')?root:null};
        OBSERVE;
        const poll=()=>JSON.parse(POLL || '{}');
        const armed=!!window.__ldPosts, redirected=poll();
        delete window.__ldPosts;
        location.pathname='/user/SeLf/';
        const dom=poll();
        location.pathname='/user/another';
        window.__ldPosts={uid:'another',pages:[]};
        const wrong=poll();
        location.pathname='/user/self';
        window.__ldPosts={uid:'writer',pages:[{items:[{id:'3'}],at:0}]};
        const jumped=poll();
        console.log(JSON.stringify({armed,reads,redirected,dom,wrong,jumped}));
        """.replace('OBSERVE', posts.OBSERVE).replace('POLL', posts._page_script('writer', 1))
        out = subprocess.run([PROGRAMS['node'], '-'], input=js, capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertEqual((data['armed'], data['reads']), (False, 0))
        for key in ('redirected', 'dom', 'jumped'):
            self.assertEqual(data[key], {'block': 'self'})
        self.assertEqual(data['wrong'], {'block': 'expired'})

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

    def test_profile_collections_and_avatar(self):
        from app import douyin_posts as posts
        avatar = 'https://p3.douyinpic.com/test-thumbnail'
        mixes = [dict(route='mix', id='77', title='教学', count=6), dict(route='mix', id='77', title='重复'),
                 dict(route='playlet', id='55', title='短剧 · 一天', count=9), dict(route='mix', id='../bad', title='错误')]
        page = dict(name='作者', items=[self.row(1)], collections=mixes, avatar=avatar)
        with mock.patch.object(posts, 'read', return_value=page):
            info = core.extract(dict(quiet=True, extract_flat='in_playlist', logger=core._Logger()), self.HOME)
        self.assertEqual(info.get('vd_avatar'), avatar)
        self.assertEqual([(s['key'], s['label'], s['count']) for s in info['vd_sources']],
                         [('dymix:77', '合集 · 教学', 6), ('dyplaylet:55', '短剧 · 一天', 9)])
        for bad in ('javascript:alert(1)', 'https://127.0.0.1/a', 'https://douyinpic.com@bad.invalid/a',
                    'https://douyinpic.com.invalid/a', 'https://[bad'):
            with mock.patch.object(posts, 'read', return_value=dict(page, avatar=bad)):
                info = core.extract(dict(quiet=True, extract_flat='in_playlist', logger=core._Logger()), self.HOME)
            self.assertFalse(info.get('vd_avatar'))

    def test_same_mix_and_series_appear_once_in_profile(self):
        from app import douyin_posts as posts
        rows = [dict(route='mix', id='12', title='教学', count=20), dict(route='mix', id='34', title='教学', count=9),
                dict(route='playlet', id='12', title='合集 · 教学', type=10, count=20),
                dict(route='playlet', id='59', title='节目', type=10, count=41)]
        for mixes in (rows, list(reversed(rows))):
            with mock.patch.object(posts, 'read', return_value=dict(items=[self.row(1)], collections=mixes)):
                info = core.extract(dict(quiet=True, extract_flat='in_playlist', logger=core._Logger()), self.HOME)
            self.assertEqual(sorted((s['key'], s['label']) for s in info['vd_sources']),
                             [('dymix:34', '合集 · 教学'), ('dyplaylet:12', '合集 · 教学'), ('dyplaylet:59', '合集 · 节目')])

    def test_new_collections_travel_with_their_page(self):
        from app import douyin_posts as posts
        cursor = {'next': 2, 'total': 66, 'session': 'fake'}
        mix = dict(route='mix', id='43', title='专题', count=12)
        with mock.patch.object(posts, 'read', return_value=dict(items=[self.row(8)], collections=[mix, mix], more=True)):
            rows, second = posts.more('fake_writer', cursor, set())
        self.assertEqual(rows[0]['id'], '8')
        self.assertEqual(second.get('sources'), [dict(key='dymix:43', kind='合集', title='专题', label='合集 · 专题', count=12)])
        self.assertNotIn('sources', cursor)

    @needs_program('node')
    def test_profile_reads_only_authors_lists(self):
        from app import douyin_posts as posts
        js = r"""
        global.location = {hostname:'www.douyin.com', pathname:'/user/writer'};
        global.self = global.top = global.window = global;
        global.document = {title:'', body:{innerText:''}, querySelector: () => null};
        global.performance = {now: () => 8000};
        global.XMLHttpRequest = class {
          addEventListener(name, fn) { this.read = fn; }
          send() {}
        };
        OBSERVE;
        function give(path, data, who='writer') {
          const x = new XMLHttpRequest();
          x.responseURL = 'https://www-hj.douyin.com/aweme/v1/web/' + path + '/?sec_user_id=' + who;
          Object.assign(x, {status:200, responseType:'json', response:{status_code:0, ...data}});
          x.send(); x.read();
        }
        const user = {sec_uid:'writer', nickname:'作者', aweme_count:8, avatar_thumb:{url_list:['https://p3.douyinpic.com/author']}};
        give('user/profile/other', {user});
        give('user/profile/other', {user:{sec_uid:'other',nickname:'不相干',avatar_medium:{url_list:['https://p3.douyinpic.com/other']}}}, 'other');
        give('aweme/post', {aweme_list:[
          {author:user, aweme_id:'21', mix_info:{mix_id:'7',mix_name:'演示',statis:{updated_to_episode:8}}},
          {author:user, aweme_id:'22', series_info:{series_id:'18',series_name:'合集 · 教学',series_type:10,stats:{total_episode:14}}},
          {author:user, aweme_id:'26', mix_info:{mix_id:'29',mix_name:'同步',statis:{updated_to_episode:5}},
            series_info:{series_id:'29',series_type:10}},
          {author:user, aweme_id:'27', video:{bit_rate:[{format:'mp4'}]},
            series_info:{series_id:'63',series_name:'不相干的系列',author:{sec_uid:'other'},stats:{total_episode:5}}},
          {author:user, aweme_id:'28', video:{bit_rate:[{format:'mp4'}]},
            playlet_info:{playlet_id:'64',playlet_name:'不相干的短剧',author:{sec_uid:'other'}},
            mix_info:{mix_id:'65',mix_name:'不相干的合集',author:{sec_uid:'other'}}},
          {author:{sec_uid:'other'}, aweme_id:'23', mix_info:{mix_id:'66',mix_name:'不相干'}},
          {author:user, status:{private_status:1}, aweme_id:'24', mix_info:{mix_id:'67',mix_name:'隐藏'}},
          {author:user, status:{part_see:true}, aweme_id:'25', mix_info:{mix_id:'61',mix_name:'部分可见'}}
        ]});
        __ldPosts.pages[0].at = 0;
        const first = POLL;
        console.log(first);
        """.replace('OBSERVE', posts.OBSERVE).replace('POLL', posts._page_script('writer', 1))
        out = subprocess.run([PROGRAMS['node'], '-'], input=js, capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        page = json.loads(out.stdout)
        self.assertEqual((page['name'], page.get('avatar')), ('作者', 'https://p3.douyinpic.com/author'))
        self.assertEqual([(m['id'], m['count']) for m in page['collections']], [('7', 8), ('18', 14), ('29', 5)])
        self.assertEqual((page['collections'][2]['title'], page['collections'][2]['route']), ('同步', 'playlet'))
        self.assertNotIn('不相干', out.stdout)
        self.assertNotIn('隐藏', out.stdout)

    @needs_program('node')
    def test_profile_reports_changed_and_late_sources_once(self):
        from app import douyin_lists, douyin_posts as posts
        js = r"""
        global.location = {hostname:'www.douyin.com', pathname:'/user/writer'};
        global.self = global.top = global.window = global;
        global.document = {title:'', body:{innerText:''}, querySelector:()=>null};
        global.XMLHttpRequest = class {
          addEventListener(name, fn) { this.read = fn; }
          send() {}
        };
        OBSERVE;
        const author = {sec_uid:'writer'}, mix_info={mix_id:'7',mix_name:'旧名称'};
        const series_info={series_id:'7',series_name:'短剧 · 八集',series_type:1,stats:{total_episode:8},author};
        const late={series_id:'9',series_name:'合集 · 课程',series_type:10,stats:{total_episode:4},author};
        function post(id, item) {
          __ldPosts.accept({has_more:1,aweme_list:[{author,aweme_id:id,...item}]});
          __ldPosts.pages.at(-1).at=0;
        }
        function poll(pageNumber) { return JSON.parse(POLL); }
        post('10', {mix_info});
        const first = poll(1);
        post('11', {mix_info,series_info});
        // 网站提前拿到了作品第二页，随后才收到目录，界面此时还没取第二页。
        const x = new XMLHttpRequest();
        x.responseURL = 'https://www.douyin.com/aweme/v1/web/series/list/?sec_user_id=writer';
        Object.assign(x, {status:200,responseType:'json',response:{status_code:0,series_infos:[late]}});
        x.send(); x.read();
        const second=poll(2), replay=poll(2);
        post('12', {series_info:late});
        const third=poll(3);
        // 从目录回到作品时，重复的页面仍可能更新已有目录的集数。
        __ldPosts.replay = new Set(['12']);
        post('12', {series_info:{...late,stats:{total_episode:5}}});
        post('13', {mix_info,series_info});
        console.log(JSON.stringify([first,second,replay,third,poll(4)]));
        """.replace('OBSERVE', posts.OBSERVE).replace('POLL', posts._page_script('writer', 'pageNumber'))
        out = subprocess.run([PROGRAMS['node'], '-'], input=js, capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        pages = json.loads(out.stdout)
        self.assertEqual(pages[-1]['items'][0]['id'], '13')
        first, second, replay, third, fourth = [douyin_lists.profile_sources(page) for page in pages]
        self.assertEqual([s['key'] for s in first], ['dymix:7'])
        self.assertEqual([(s['key'], s['kind'], s['count']) for s in second],
                         [('dyplaylet:7', '短剧', 8), ('dyplaylet:9', '合集', 4)])
        self.assertEqual(second, replay)
        self.assertEqual(third, [])
        self.assertEqual([(s['key'], s['count']) for s in fourth], [('dyplaylet:9', 5)])

    @needs_program('node')
    def test_profile_checks_visible_tabs_then_restores_works(self):
        from app import douyin_posts as posts
        js = r"""
        global.location = {hostname:'www.douyin.com', pathname:'/user/writer'};
        global.self = global.top = global.window = global;
        let time = 0, cover = false;
        Date.now = () => time;
        global.performance = {now: () => time};
        global.getComputedStyle = () => ({visibility:'visible'});
        global.XMLHttpRequest = class {
          addEventListener(name, fn) { this.read = fn; }
          send() {}
        };
        OBSERVE;
        function give(path, data, who='writer') {
          const x = new XMLHttpRequest();
          x.responseURL = 'https://www.douyin.com/aweme/v1/web/' + path + '/?sec_user_id=' + who;
          Object.assign(x, {status:200, responseType:'json', response:{status_code:0, ...data}});
          x.send(); x.read();
        }
        const author = {sec_uid:'writer',nickname:'作者',aweme_count:16,mix_count:2,series_count:1};
        const works = () => {
          // 作品栏会提前载入第二页。切回作品时网页又拉取相同的两页。
          for (const id of ['21','22']) give('aweme/post', {has_more:1,aweme_list:[{aweme_id:id,author}]});
        };
        const actions = [], labels = ['作品','合集','短剧'], menu={innerText:labels.join('\n')};
        const tabs = labels.map((innerText,i) => ({
          innerText, parentElement:{parentElement:{parentElement:menu}}, closest:()=>null,
          getClientRects:()=>[{}], getBoundingClientRect:()=>({left:i,top:0,width:0,height:0}),
          contains(x){return this===x},
          click(){
            actions.push(innerText);
            if(i===0) works();
            if(i===1) {
              give('mix/list', {mix_infos:[{mix_id:'999',mix_name:'另一人'}]}, 'other');
              give('mix/list', {mix_infos:[{mix_id:'43',mix_name:'主题一'}, {mix_id:'45',mix_name:'主题二'}]});
            }
            if(i===2) give('series/list', {series_infos:[{series_id:'46',series_name:'短剧 · 演示',series_type:1}]});
          }
        }));
        menu.children = tabs;
        global.document = {title:'',body:{innerText:''}, querySelector:()=>null,querySelectorAll:()=>tabs,
          elementFromPoint:index=>cover===true || cover==='loading' && time<5000 || cover==='return' && index===0 && time<5500 ? {} : tabs[index]};
        works();
        let result;
        const poll=()=>POLL;
        for (let i=0; i<14 && !result; i++){
          time+=1000;
          if(i===1) give('user/profile/other', {user:author});
          result=poll();
        }
        console.log(JSON.stringify({actions, page:JSON.parse(result), pages:__ldPosts.pages.length}));
        """.replace('OBSERVE', posts.OBSERVE).replace('POLL', posts._page_script('writer', 1))
        for covered in (False, True, 'loading', 'return'):
            test = js.replace('cover = false', 'cover = ' + json.dumps(covered))
            out = subprocess.run([PROGRAMS['node'], '-'], input=test, capture_output=True, encoding='utf-8', timeout=30)
            self.assertEqual(out.returncode, 0, out.stderr)
            result = json.loads(out.stdout)
            self.assertEqual(result['actions'], [] if covered is True else ['合集', '短剧', '作品'], covered)
            self.assertEqual(result['pages'], 2)
            self.assertEqual([x['id'] for x in result['page']['collections']], [] if covered is True else ['43', '45', '46'])
            self.assertTrue(result['page']['more'])

    def test_open_collection_keeps_posts_and_episode_numbers(self):
        from app import douyin_posts as posts, douyin_lists
        with mock.patch.object(posts, 'read', return_value=dict(name='作者', items=[self.row(1)], more=True)):
            col = self.home()
        home = col['sources'][0]
        home.update(post_entries=col['entries'], posts=col['posts'])
        before = col['entries'], col['posts']
        src = dict(key='dyplaylet:55', kind='短剧', label='短剧 · 一天', title='一天', count=110)
        col['sources'].append(src)
        flat = dict(id='55', vd_kind='短剧', playlist_count=110,
                    entries=[dict(id='123', title='标题', episode_number=7, url='https://www.douyin.com/video/123'),
                             dict(id='456', title='付费', episode_number=8, vd_paid=True, url='https://www.douyin.com/video/456')])
        with mock.patch.object(core.Parser, '_flat', return_value=flat) as get:
            chosen = douyin_lists.switch(col, src['key'], core_settings())
            self.assertEqual(get.call_args.args[0], 'https://www.iesdouyin.com/share/playlet/detail/55/')
            self.assertEqual((chosen[0]['episode'], chosen[1]['paid']), ('第007集', True))
            self.assertIsNone(col.get('posts'))
            self.assertEqual(col['source'], src['key'])
            douyin_lists.switch(col, home['key'], core_settings())
            self.assertEqual((col['entries'], col['posts']), before)
            self.assertEqual(get.call_count, 1)
            with self.assertRaises(RuntimeError):
                douyin_lists.switch(col, 'dyplaylet:42', core_settings())
            self.assertEqual(get.call_count, 1)

    @staticmethod
    def full(aid, **kw):
        """作者主页的列表里，一个视频原来的样子（只写用得到的，加上几个用不到的）"""
        def addr(w, h, size, name):
            return dict(uri='v' + aid, width=w, height=h, data_size=size, url_list=[
                f'https://cdn.example.invalid/{name}', f'https://www.douyin.com/aweme/v1/play/?video_id=v{aid}&file_id={name}', 'https://b.example.invalid/' + name])
        return dict(dict(aweme_id=aid, desc='作品 ' + aid, create_time=1704067200, author=dict(sec_uid='fake_writer', nickname='作者', signature='x' * 999),
                         statistics=dict(digg_count=5, play_count=0), status=dict(is_delete=False, private_status=0), is_charge_series=False, text_extra=['x' * 999],
                         mix_info=dict(mix_id='77', mix_name='合集', statis=dict(current_episode=3), extra='x' * 999),
                         video=dict(width=3840, height=2160, duration=82034, play_addr=addr(1280, 720, 1000, 'd'), cover=dict(uri='c', url_list=['https://img.example.invalid/c']),
                                    big_thumbs=['x' * 999], bit_rate=[
                                        dict(format='mp4', FPS=60, bit_rate=9000, is_bytevc1=1, gear_name='x' * 99, play_addr=addr(3840, 2160, 9000, '4k')),
                                        dict(format='dash', FPS=60, bit_rate=9100, is_bytevc1=1, play_addr=addr(3840, 2160, 9100, 'dash'))])), **kw)

    @needs_program('node')
    def test_blocked_before_turning(self):
        """往下翻之前网页就已经说要验证：说一声是早先的事，不算这一次问出去的。滚下去以后才拦着的，算这一次"""
        from app import douyin_posts as posts
        js = r"""global.location = {hostname: 'www.douyin.com', pathname: '/user/fake_writer'};
          global.window = global;
          global.performance = {now: () => 9000};
          global.getComputedStyle = () => ({visibility: 'visible', overflowY: 'visible'});
          const root = {lastElementChild: {}, innerText: '', scrollHeight: 9, clientHeight: 1, querySelectorAll: () => []};
          global.document = {title: '主页 - 抖音', body: {innerText: ''}, scrollingElement: {scrollHeight: 9, scrollTo() {}},
            querySelector: s => /post-list/.test(s) ? root : null};
          const old = {items: [{id: '1'}], more: true, at: 0};
          const poll = () => { const got = POLL; return got && JSON.parse(got); };
          window.__ldPosts = {pages: [old], name: '', total: 0, moved: 1, block: 'verify'};
          const before = poll();
          window.__ldPosts = {pages: [old], name: '', total: 0, moved: 1};
          const first = poll();
          window.__ldPosts.block = 'verify';
          const after = poll();
          console.log(JSON.stringify([before.block, before.early, first, after.block, after.early]));""".replace('POLL', posts._page_script('fake_writer', 2))
        out = subprocess.run([PROGRAMS['node'], '-'], input=js, capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual((out.stderr, json.loads(out.stdout or '0')), ('', ['verify', True, '', 'verify', False]))

    @needs_program('node')
    def test_list_has_everything(self):
        """主页的列表里就有每个视频的全部信息和各档：记下来，解析时不用再问分享页、不用打开作品的网页。图文、要付费的、别人的不记"""
        from app import douyin_detail, douyin_posts as posts
        rows = [self.full('1'), self.full('2', images=[dict(url_list=['https://img.example.invalid/2'])]), self.full('3', is_charge_series=True),
                self.full('4', author=dict(sec_uid='someone_else')), self.full('5', video=dict(width=1080, height=1920, duration=9000)),
                self.full('6', is_preview=1, series_info=dict(is_charge_series=0, desc='x' * 999), series_paid_info=dict(series_paid_status=0, item_price=0),
                          entertainment_video_paid_way=dict(paid_type=0))]
        some = dict(is_iaa=1), dict(paid_episodes=[4]), dict(series_paid_type_list=[1])        # 「试看」的，合集里有几集要收费：哪一处写着都认得出
        rows += [{**rows[-1], 'aweme_id': str(10 + i), where: {**rows[-1][where], **said}} for i, (where, said) in enumerate(
            (where, said) for where in ('mix_info', 'series_info') for said in some)]
        rows += [self.full('7', entertainment_product_info=dict(is_charge_video_origin=True, extra='x' * 999)), self.full('8', video={}, charge_info=dict(is_charge_content=True, extra='x' * 999)),
                 self.full('9', entertainment_product_info=dict(is_charge_video_origin=True, market_info=dict(limit_free=dict(in_free=True))))]       # 正在限时免费
        js = r"""const data = DATA;
          global.location = {hostname: 'www.douyin.com', pathname: '/user/fake_writer'};
          global.self = global.top = global.window = global;
          let sent;
          global.XMLHttpRequest = function() {};
          XMLHttpRequest.prototype.send = function() {};
          XMLHttpRequest.prototype.addEventListener = function(name, fn) { sent = fn; };
          OBSERVE;
          const x = new XMLHttpRequest();
          x.responseURL = 'https://www-hj.douyin.com/aweme/v1/web/aweme/post/?sec_user_id=fake_writer';
          x.status = 200;
          x.responseText = JSON.stringify({status_code: 0, has_more: 1, aweme_list: data});
          x.send();
          sent.call(x);
          console.log(JSON.stringify(window.__ldPosts.pages[0]));""".replace('DATA', json.dumps(rows)).replace('OBSERVE', posts.OBSERVE)
        out = subprocess.run([PROGRAMS['node'], '-'], input=js, capture_output=True, encoding='utf-8', timeout=30)         # 写在命令行里会超长
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn('x' * 99, out.stdout)
        with mock.patch.dict(self.ex._douyin_items, clear=True), mock.patch.dict(self.ex._douyin_paid, clear=True), mock.patch.dict(douyin_detail._seen, clear=True), \
                mock.patch.object(posts, 'read', return_value=dict(json.loads(out.stdout), name='作者')):
            entries = self.home()['entries']
            self.assertEqual([e['id'] for e in entries][:5], ['1', '2', '3', '5', '6'])
            self.assertEqual([e['id'] for e in entries if 'paid' in e], ['3', '7', '8'])
            self.assertEqual([e['id'] for e in posts._rows('fake_writer', json.loads(out.stdout), set()) if 'paid' in e], ['3', '7', '8'])         # 往下翻的不经过 from_playlist
            self.assertEqual((sorted(self.ex._douyin_items), sorted(douyin_detail._seen)), (['1', '6'], ['1', '6']))         # 标着「试看」、写明了不收费的也记
            item = self.ex._known_douyin_item('1')
            self.assertEqual([item['video']['play_addr'][k] for k in ('width', 'height', 'data_size')], [1280, 720, 1000])         # 有大小的，才不用再问播放入口
            self.assertEqual((item['video']['play_addr']['uri'], item['mix_info']['mix_id'], item['author']['nickname']), ('v1', '77', '作者'))
            self.assertEqual([g['format_id'] for g in douyin_detail.known('1')[2]], ['2160p60-h265'])
            self.assertIn('/aweme/v1/play/', douyin_detail.known('1')[2][0]['urls'][0])
            with mock.patch.object(self.ex, 'page_fetch', lambda *a: None):
                self.assertFalse(core.needs_queue('https://www.douyin.com/video/1'))
        # 网页换了写法：列表照样能用
        with mock.patch.dict(self.ex._douyin_items, clear=True), mock.patch.object(posts, 'read', return_value=dict(
                items=[dict(self.row(1), raw=dict(aweme_id='1', video=['x'])), dict(self.row(2), raw='x')], more=False)):
            self.assertEqual([e['id'] for e in self.home()['entries']], ['1', '2'])
            self.assertFalse(self.ex._douyin_items)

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
        # 只有要人机验证的，别的抖音链接才跟着歇：说太频繁、空白的，排着解析的不能被说成要验证、整批停住
        for block, rests in (('limit', False), ('blank', False), ('verify', True)):
            with mock.patch.object(posts, 'read', return_value=dict(items=[self.row(1)], block=block)), mock.patch.object(self.ex, '_douyin_pace', self.ex._Pace(20, 0)):
                self.home()
                self.assertEqual(self.ex._douyin_pace.blocked > 0, rests, block)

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
class DouyinFavoritesTest(unittest.TestCase):
    def setUp(self):
        from app import douyin_posts as posts, douyin_lists
        from .support import _cookie
        self.api = douyin_lists
        self.settings = core_settings()
        self.phone = mock.Mock()
        self.cookies = [_cookie('sessionid', 'first_test_login', '.douyin.com')]
        self.enterContext(mock.patch.object(posts, 'phone', self.phone))
        self.enterContext(mock.patch.object(core, 'folder_cookies', side_effect=lambda: list(self.cookies)))
        self.enterContext(mock.patch.object(core.yt().extractors, '_douyin_pace', core.yt().extractors._Pace(20, 0)))
        self.first = dict(key='dyfav:all', more=True, items=[dict(id='1', title='视频'), dict(id='2', title='相册', image=True)],
                          folders=[dict(id='91', title='音乐', count=3), dict(id='92', title='学习', count=5),
                                   dict(id='../', title='非法'), dict(id='91', title='重复')])

    def read(self, *pages):
        self.phone.readPosts.side_effect = [json.dumps(p) for p in (self.first, *pages)]
        col = self.api.mine(self.settings)
        self.addCleanup(self.api.close, col)
        return col

    def test_login_required_before_opening(self):
        self.cookies.clear()
        with self.assertRaisesRegex(RuntimeError, '登录'):
            self.api.mine(self.settings)
        self.phone.openPosts.assert_not_called()

    def test_verification_is_local_and_does_not_rewrite_login(self):
        with mock.patch.object(core, 'new_ydl', side_effect=AssertionError('不应为了核对本地登录打开下载会话')):
            col = self.read()
            self.assertTrue(self.api.verify_mine(col, self.settings))
        self.phone.openPosts.assert_called_once()
        self.phone.readPosts.assert_called_once()

    def test_cached_favorites_require_same_webview_account(self):
        col = self.read()
        self.phone.verifyFavoriteLogin.return_value = False
        with self.assertRaises(self.api.LoginRequired):
            self.api.verify_mine(col, self.settings)
        self.phone.closePosts.assert_called_once()
        self.phone.readPosts.assert_called_once()

    def test_conflicting_host_and_parent_login_rejected_before_requests(self):
        from .support import _cookie
        self.cookies.append(_cookie('sessionid', 'another_test_login', 'www.douyin.com'))
        with self.assertRaisesRegex(self.api.LoginRequired, '多个|不一致'):
            self.api.mine(self.settings)
        self.phone.openPosts.assert_not_called()
        self.cookies[1].value = self.cookies[0].value
        col = self.read()
        self.assertTrue(self.api.verify_mine(col, self.settings))
        self.cookies[1].value = 'different'
        with self.assertRaises(self.api.LoginRequired):
            self.api.verify_mine(col, self.settings)
        self.phone.closePosts.assert_called_once()

    def test_browser_error_keeps_login_and_page_private(self):
        self.phone.readPosts.side_effect = RuntimeError('不应回显的网页内容')
        with self.assertRaises(RuntimeError) as failure:
            self.api.mine(self.settings)
        self.assertNotIn('不应回显', str(failure.exception))
        self.phone.closePosts.assert_called_once()

    def test_folders_paging_and_no_login_in_results(self):
        col = self.read(dict(key='dyfolder:92', items=[dict(id='26', title='课程', fee={'is_charge_series': True})], more=True),
                        dict(key='dyfolder:92', items=[dict(id='26'), dict(id='27', title='公开课')], more=False))
        self.assertTrue(col['private'])
        self.assertEqual((col['platform'], col['source']), ('抖音', 'dyfav:all'))
        self.assertEqual(col['sources'][0]['kind'], '视频')
        self.assertIn('showTab=favorite_collection', self.phone.openPosts.call_args.args[1])
        self.assertEqual([s['key'] for s in col['sources']], ['dyfav:all', 'dyfolder:91', 'dyfolder:92'])
        self.assertEqual([r['url'] for r in col['entries']], ['https://www.douyin.com/video/1', 'https://www.douyin.com/note/2'])
        self.assertNotIn('first_test_login', json.dumps(col))
        selected = self.api.switch(col, 'dyfolder:92', self.settings)
        self.assertEqual((selected[0]['id'], selected[0]['paid']), ('26', True))
        self.assertNotIn('private', selected[0])
        page = col['posts']
        src = col['sources'][2]
        rows, cursor = self.api.post_page(src, page, {selected[0]['url']})
        self.assertEqual(([r['id'] for r in rows], cursor['next']), (['27'], 0))
        self.assertEqual(self.api.post_page(src, page, {selected[0]['url']}), (rows, cursor))
        self.assertEqual(self.phone.readPosts.call_count, 3)
        self.assertEqual(page['next'], 2)
        self.assertTrue(self.api.verify_mine(col, self.settings))

    def test_switched_settings_checked_before_a_new_folder_request(self):
        from .support import _cookie
        col = self.read(dict(key='dyfolder:91', items=[dict(id='9')]))
        changed = core_settings()
        changed.cookie_mode = 'browser'
        with mock.patch.object(core, 'browser_mode_cookies', return_value=[_cookie('sessionid', 'other', 'www.douyin.com')]):
            with self.assertRaises(self.api.LoginRequired):
                self.api.switch(col, 'dyfolder:91', changed)
        self.assertEqual(self.phone.readPosts.call_count, 1)

    def test_category_rows_keep_music_text_only_and_official_collection_links(self):
        self.first['categories'] = ['music', 'mix', 'series', 'unknown', 'music']
        music = dict(id='123', title='示例曲', subtitle='示例人', play_url='https://example.test/never.mp3')
        col = self.read(dict(key='dyfav:music', items=[music], more=True),
                        dict(key='dyfav:music', items=[music, dict(id='456', title='另一首')], more=False),
                        dict(key='dyfav:mix', items=[dict(id='987', title='播放列表', subtitle='作者'), dict(id='../')]),
                        dict(key='dyfav:series', items=[dict(id='654', title='短剧 · 连续剧')]))
        self.assertEqual([s['kind'] for s in col['sources']], ['视频', '收藏夹', '收藏夹', '音乐', '合集', '短剧'])
        rows = self.api.switch(col, 'dyfav:music', self.settings)
        self.assertEqual(rows, [dict(id='123', title='示例曲', subtitle='示例人', metadata_only=True, url='')])
        page, _ = self.api.post_page(col['sources'][3], col['posts'], {'123'})
        self.assertEqual([r['id'] for r in page], ['456'])
        for key, path, title in [('dyfav:mix', 'mix/detail/987/', '播放列表'), ('dyfav:series', 'playlet/detail/654/', '连续剧')]:
            rows = self.api.switch(col, key, self.settings)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['title'], title)
            self.assertEqual(rows[0]['url'], 'https://www.iesdouyin.com/share/' + path)
            self.assertTrue(core.yt().extractors.DouyinMixIE.suitable(rows[0]['url']))
            self.assertFalse(rows[0].get('metadata_only'))
            self.assertNotIn('private', rows[0])

    def test_different_login_or_closed_discards_results(self):
        col = self.read()
        self.cookies[0].value = 'second_test_login'
        with self.assertRaisesRegex(RuntimeError, '登录'):
            self.api.verify_mine(col, self.settings)
        self.phone.closePosts.assert_called_once()
        with self.assertRaises(RuntimeError):
            self.api.switch(col, 'dyfolder:91', self.settings)
        self.assertEqual(self.phone.readPosts.call_count, 1)

    def test_closing_prevents_late_page(self):
        col = self.read()
        src, cursor = col['sources'][0], col['posts']
        self.api.close(col)
        self.api.close(col)
        self.phone.closePosts.assert_called_once()
        with self.assertRaises(RuntimeError):
            self.api.post_page(src, cursor, set())
        self.assertEqual(self.phone.readPosts.call_count, 1)

    def test_close_drops_private_cache_even_if_webview_is_gone(self):
        col = self.read()
        page = self.api._session(col['session'])
        self.phone.closePosts.side_effect = RuntimeError('不可回显的网页状态')
        self.api.close(col)
        self.assertFalse(page.mark or page.pages or page.sources)
        with self.assertRaises(self.api.LoginRequired):
            self.api.verify_mine(col, self.settings)

    def test_folder_cannot_reuse_another_cursor(self):
        col = self.read(dict(key='dyfolder:91', items=[dict(id='26')]))
        with self.assertRaisesRegex(RuntimeError, '收藏夹'):
            self.api.post_page(col['sources'][1], col['posts'], set())
        self.assertEqual(self.phone.readPosts.call_count, 1)

    def test_stale_response_must_not_escape(self):
        col = self.read()
        def switch_login(*_args):
            self.cookies.clear()
            return json.dumps(dict(key='dyfolder:91', items=[dict(id='24')]))
        self.phone.readPosts.side_effect = switch_login
        with self.assertRaisesRegex(RuntimeError, '登录'):
            self.api.switch(col, 'dyfolder:91', self.settings)
        self.assertEqual(col['source'], 'dyfav:all')
        self.phone.closePosts.assert_called_once()

    def test_private_entries_do_not_prime_the_shared_detail_cache(self):
        ex = core.yt().extractors
        self.first['items'] = [dict(id='19', raw=self.__class__.__name__, fee={'is_charge_series': True})]
        with mock.patch.dict(ex._douyin_paid, clear=True), mock.patch.dict(ex._douyin_items, clear=True):
            col = self.read()
            self.assertTrue(col['entries'][0]['paid'])
            self.assertFalse(ex._known_paid('19'))
            self.assertIsNone(ex._known_douyin_item('19'))

    def test_folder_switch_after_paging_and_back(self):
        col = self.read(dict(key='dyfav:all', items=[dict(id='3')], more=False),
                        dict(key='dyfolder:91', items=[dict(id='8')], more=False))
        self.api.post_page(col['sources'][0], col['posts'], {r['url'] for r in col['entries']})
        self.api.switch(col, 'dyfolder:91', self.settings)
        self.assertEqual([r['id'] for r in self.api.switch(col, 'dyfav:all', self.settings)], ['1', '2'])
        self.assertEqual(self.phone.readPosts.call_count, 3)

    @needs_program('node')
    def test_favorite_menu_switches_only_visible_readonly_tabs(self):
        js = r"""
        global.location = {hostname:'www.douyin.com', pathname:'/user/self'};
        global.self = global.top = global.window = global;
        global.performance = {now: () => 14000};
        global.XMLHttpRequest = class {
          addEventListener(name, fn) { this.read = fn; }
          send() {}
        };
        const log = [];
        const group = (...names) => {
          const parent = {children:[]};
          parent.children = names.map(text => ({
            innerText:text, parentElement:parent,
            getAttribute:() => text===names[0]?'true':'false',
            getClientRects:() => [1], getBoundingClientRect:()=>({top:1, left:1, width:5, height:5}),
            closest:()=>null, contains(other){return other===this}, click(){log.push(text)}
          }));
          return parent.children;
        };
        const tabs=[...group('收藏', '作品', '喜欢'), ...group('视频','收藏夹','音乐','合集','短剧')];
        global.innerHeight=1024;
        global.getComputedStyle=()=>({visibility:'visible'});
        global.document={title:'', body:{innerText:''}, querySelector:()=>null,querySelectorAll:()=>tabs,
          elementFromPoint:()=>null};
        OBSERVE;
        function give(path, data) {
          const x=new XMLHttpRequest();
          Object.assign(x, {responseURL:'https://www.douyin.com/aweme/v1/web/'+path+'/',
            status:200, responseType:'json', response:{status_code:0,...data}});
          x.send(); x.read();
        }
        give('aweme/listcollection', {aweme_list:[{aweme_id:'10'}]});
        const blocked=READ;
        const never=log.length;
        document.elementFromPoint=()=>tabs[4];
        const still=READ;
        give('collects/list', {collects_list:[]});
        const ready=READ;
        give('series/collections', {series_infos:null,series_info:{}});
        const empty=DRAMA;
        document.body.innerText='请完成人机验证';
        const stop=READ;
        console.log(JSON.stringify([log, never, blocked, still, ready, empty, stop]));
        """
        poll = self.api.FAVORITE_PAGE.replace('__PAGE__', '1')
        js = js.replace('OBSERVE', self.api.FAVORITES).replace('READ', poll.replace('__KEY__', '"dyfav:all"'))
        js = js.replace('DRAMA', poll.replace('__KEY__', '"dyfav:series"'))
        out = subprocess.run([PROGRAMS['node'], '-'], input=js, capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        log, never, blocked, still, ready, empty, stop = json.loads(out.stdout)
        self.assertEqual((log, never, blocked, still), (['收藏夹'], 0, '', ''))
        self.assertEqual(set(json.loads(ready)['categories']), {'all', 'folder', 'music', 'mix', 'series'})
        self.assertEqual(json.loads(empty)['items'], [])
        self.assertEqual(json.loads(stop), dict(block='verify'))

    @needs_program('node')
    def test_favorites_only_read_the_selected_collection(self):
        js = r"""
        global.location = {hostname:'www.douyin.com', pathname:'/user/self'};
        global.self = global.top = global.window = global;
        global.document = {title:'', body:{innerText:''}, querySelector: () => null,querySelectorAll: () => []};
        global.performance = {now: () => 14000};
        global.XMLHttpRequest = class {
          addEventListener(name, fn) { this.read = fn; }
          send() {}
        };
        OBSERVE;
        function give(path, data, suffix='', host='www-hj.douyin.com', body=null) {
          const x = new XMLHttpRequest();
          x.responseURL = 'https://' + host + '/aweme/v1/web/' + path + '/?' + suffix;
          Object.assign(x, {status:200, responseType:'json', response:{status_code:0, ...data}});
          x.send(body); x.read();
        }
        give('collects/list', {collects_list:[{collects_id:'91',collects_name:'学习',total_number:2},
          {collects_id:9007199254740999,collects_id_str:'9007199254740999',collects_name:'阅读',total_number:3}]});
        give('aweme/listcollection', {aweme_list:[{aweme_id:'31',desc:'全部作品'}],has_more:1});
        give('aweme/listcollection', {aweme_list:[{aweme_id:'32',desc:'第二页'}]},'','www.douyin.com','count=20&cursor=20');
        give('aweme/listcollection', {aweme_list:[{aweme_id:'33',desc:'重复游标'}]},'','www.douyin.com','count=20&cursor=20');
        give('aweme/favorite', {aweme_list:[{aweme_id:'34',desc:'喜欢不是收藏'}]});
        give('collects/video/list', {aweme_list:[{aweme_id:'41',desc:'别的分类'}]}, 'collects_id=92');
        give('collects/video/list', {aweme_list:[{aweme_id:'42',desc:'错误网站'}]}, 'collects_id=91','douyin.com.invalid');
        give('collects/video/list', {aweme_list:[{aweme_id:'43',desc:'摘录',images:[{url_list:[]}]},
          {aweme_id:'44',desc:'已隐藏',status:{private_status:1}}]}, 'collects_id=91');
        give('music/listcollection', {mc_list:[{music:{id_str:'15',title:'标注',author:'作者',play_url:'never'}}]});
        give('mix/listcollection', {mix_infos:[{mix_id:'19',mix_name:'班级',author:{nickname:'教师'}}]});
        give('series/collections', {series_infos:[{series_id:'60',series_name:'专场'}]});
        const all=FIRST;
        const page=SECOND;
        const folder=FOLDER;
        const music=SONGS;
        const mix=MIXES;
        const series=SERIES;
        global.location.pathname='/user/other';
        const gone=FIRST;
        console.log(JSON.stringify([all,folder,gone,page,music,mix,series]));
        """
        poll = self.api.FAVORITE_PAGE.replace('__PAGE__', '1')
        js = js.replace('OBSERVE', self.api.FAVORITES).replace('FIRST', poll.replace('__KEY__', '"dyfav:all"'))
        js = js.replace('FOLDER', poll.replace('__KEY__', '"dyfolder:91"'))
        js = js.replace('SECOND', self.api.FAVORITE_PAGE.replace('__KEY__', '"dyfav:all"').replace('__PAGE__', '2'))
        for keyword, category in [('SONGS', 'music'), ('MIXES', 'mix'), ('SERIES', 'series')]:
            js = js.replace(keyword, poll.replace('__KEY__', '"dyfav:' + category + '"'))
        out = subprocess.run([PROGRAMS['node'], '-'], input=js, capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        all_items, folder, gone, page, music, mix, series = [json.loads(x or '{}') for x in json.loads(out.stdout)]
        self.assertEqual([x['id'] for x in all_items['items']], ['31'])
        self.assertEqual([x['id'] for x in folder['items']], ['43'])
        self.assertTrue(folder['items'][0]['image'])
        self.assertEqual([x['id'] for x in all_items['folders']], ['91', '9007199254740999'])
        self.assertEqual([x['id'] for x in page['items']], ['32'])
        self.assertEqual(music['items'], [dict(id='15', title='标注', subtitle='作者')])
        self.assertEqual(mix['items'], [dict(id='19', title='班级', subtitle='教师')])
        self.assertEqual(series['items'][0]['id'], '60')
        self.assertFalse(gone.get('items'))


@needs('yt_dlp')
class DouyinMixTest(unittest.TestCase):
    """抖音合集 / 短剧（3-4）：模拟接口返回，不联网"""

    def _ie(self, pages, playlet_name='短剧 · 丝丝小课堂'):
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
                return {'playlet_info': {'playlet_name': playlet_name, 'total_episode': 2}} if playlet_name else {}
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
        for name, kind in (('合集 · 丝丝小课堂', '合集'), ('短剧 · 丝丝小课堂', '短剧')):
            with self.subTest(name=name):
                ie, calls = self._ie(pages, name)
                info = ie._real_extract('https://www.iesdouyin.com/share/playlet/detail/99/')
                self.assertEqual((info['title'], info['vd_kind'], len(info['entries'])), ('丝丝小课堂', kind, 1))
                self.assertEqual(info['entries'][0]['episode_number'], 1)
                self.assertEqual(len([u for u, q in calls if 'item/list' in u]), 1)

    def test_playlet_title_from_matching_episode(self):
        items = [{'aweme_id': aid, 'playlet_info': {'playlet_id': pid, 'playlet_name': name, 'type': 10,
                                                     'statis': {'current_episode': 3}, 'total_episode': 26}}
                 for aid, pid, name in [('1', '98', '短剧 · 其他系列'), ('2', '99', '合集 · 第一课')]]
        ie, _ = self._ie({0: {'aweme_list': items}}, '')
        info = ie._real_extract('https://www.iesdouyin.com/share/playlet/detail/99/')
        self.assertEqual((info['title'], info['vd_kind'], info['playlist_count']), ('第一课', '合集', 26))
        self.assertEqual([e['id'] for e in info['entries']], ['2'])

    def test_playlet_type_also_works_without_a_name(self):
        rows = [dict(aweme_id='702', playlet_info=dict(playlet_id='99', type=10, total_episode=26))]
        ie, _ = self._ie({0: {'aweme_list': rows}}, '')
        info = ie._real_extract(self.LINKS['短剧'])
        self.assertEqual((info['vd_kind'], info['playlist_count']), ('合集', 26))

    def test_mix_keeps_unique_public_items_from_selected_list(self):
        rows = [dict(aweme_id='21', mix_info={'mix_id':'76'}), dict(aweme_id=21), dict(aweme_id='../77'),
                dict(aweme_id='32', mix_info={'mix_id':'91'}), dict(aweme_id='40', status={'private_status': 1}),
                dict(aweme_id='44', status={'part_see': True}), dict(aweme_id='55')]
        ie, _ = self._ie({0: {'aweme_list': rows}})
        info = ie._real_extract(self.LINKS['合集'])
        self.assertEqual([e['id'] for e in info['entries']], ['21', '55'])

    def drama(self):
        from app import collection
        items = [dict(aweme_id=str(700 + n), desc='同一文案', playlet_info={'statis': {'current_episode': n}})
                 for n in (85, 1, 84)]
        ie, _ = self._ie({0: {'aweme_list': items}})
        pl = ie._real_extract('https://www.iesdouyin.com/share/playlet/detail/99/')
        pl['playlist_count'] = 85
        return collection.from_playlist(pl)

    LINKS = {'短剧': 'https://www.iesdouyin.com/share/playlet/detail/99/', '合集': 'https://www.iesdouyin.com/share/mix/detail/76/'}

    def series(self, where, free=5):
        from app import collection
        rows = [_episode(n, where, free) for n in range(1, 9)]
        ie, _ = self._ie({0: {'aweme_list': rows, 'item_id_to_episode': json.dumps({a['aweme_id']: n for n, a in enumerate(rows, 1)})}})
        return collection.from_playlist(ie._real_extract(self.LINKS[where]))

    def test_paid_episodes(self):
        """短剧里付费的那几集：两种列表都认得出来，标着，说得出是第几集。真的去解析，一次也不问抖音，不用排队，抖音拦着时也不跟着停。原来说「没有找到这个页面（404）」"""
        from app import collection, explain, pacing
        ex, never = core.yt().extractors, mock.Mock(side_effect=AssertionError('不该去问'))
        for where in self.LINKS:
            with self.subTest(where), mock.patch.dict(ex._douyin_items, clear=True), mock.patch.dict(ex._douyin_paid, clear=True), \
                    mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 0)), mock.patch.dict(pacing._lines, clear=True):
                col = self.series(where)
                self.assertEqual([e.get('paid') for e in col['entries']], [None] * 5 + [True] * 3)
                self.assertEqual([e['duration'] for e in col['entries']], [51.177] * 5 + [None] * 3)            # 合集里写的 3 秒，不是这一集有多长
                self.assertEqual((collection.paid_part(col['entries']), collection.summary(col)), ('第 6～8 集', '8 个视频，3 个要付费'))
                self.assertEqual(sorted(ex._douyin_items), [] if where == '短剧' else [str(n) for n in range(701, 706)])        # 那段 3 秒的不能当成这一集
                url = col['entries'][-1]['url']
                ex._douyin_pace.blocked = ex._douyin_pace.entry = time.monotonic() + 60
                self.assertEqual((core.needs_queue(url), ex.shut(url), core.at_hand(url)), (False, False, True))
                self.assertEqual(([pacing.turn(url, 'douyin.com', 73, 5, busy) for busy in (0, 2, 3)], pacing._lines), ([0, 0, 1], {}))        # 设了隔几秒的也不等，可是不能几十个一起开始
                with mock.patch.multiple(ex.DouyinShareIE, _download_webpage=never, _download_webpage_handle=never, _request_webpage=never), \
                        core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, self.assertRaises(ex.ExtractorError) as said:
                    ydl.get_info_extractor('DouyinShare')._real_extract(url)
                self.assertIn(explain.PAID, str(said.exception))
                ex._douyin_pace.blocked = ex._douyin_pace.entry = 0
                # 照最近一次写的算：改成免费了、正在限时免费的，照常去解析。短剧的列表里写的是哪几集免
                soon, some = _episode(8, '合集'), _episode(8, '短剧')
                soon['entertainment_product_info']['market_info']['limit_free']['in_free'] = True
                some['playlet_info']['charge_info']['limit_free_episode'] = [7, 8]
                for a, kept in ((_episode(8, '合集', 8), True), (soon, False), (some, False)):
                    ex._note_paid(_episode(8, where))
                    self.assertEqual((ex.paid(url), ex._keep_douyin_item(a), ex.paid(url)), (True, kept, False))
                for other in ([7], [], {'8': 1}, '8'):          # 免的是别的几集；换了写法的不猜
                    some['playlet_info']['charge_info']['limit_free_episode'] = other
                    self.assertEqual((ex._note_paid(some), ex.paid(url)), (True, True), other)
                self.assertFalse(collection.paid_part(self.series(where, 8)['entries']))

    def test_which_are_charged(self):
        """付费的四种写法都认得出来，免费的一个也不能认错（标错了没办法勾）。没见过的写法不猜，也不能报错"""
        ex = core.yt().extractors
        for where in ('短剧', '合集', '要买', '看广告'):
            self.assertEqual([ex.charged(_episode(n, where)) for n in range(1, 9)], [False] * 5 + [True] * 3, where)
        for odd in ({}, {'series_paid_info': '1'}, {'charge_info': None}, {'charge_info': {'is_charge_content': False}}, {'entertainment_product_info': [1]}, {'entertainment_product_info': {}}):
            self.assertFalse(ex.charged({'aweme_id': '1', **odd}), odd)

    def test_paid_part(self):
        """哪几集要付费，怎么写。手机上是 PaidPartTest.kt，同一张表"""
        from app import collection
        for nos, want in (([], ''), ([6], '第 6 集'), ([*range(6, 74)], '第 6～73 集'), ([3, 8, 7, 9, 3], '第 3、7～9 集'), ([1, 3, 5, 7], '第 1、3、5、7 集'), ([1, 3, 5, 7, 9], '有 5 个'),
                          ([None, 4], '有 2 个'), ([None], '有 1 个')):
            self.assertEqual(collection.paid_part([{'no': 99}, *({'no': n, 'paid': True} for n in nos)]), want, nos)
        self.assertEqual(collection.paid_part(None), '')

    @needs('PySide6')
    def test_paid_cannot_be_picked(self):
        """选集窗口：全选、反选、双击、搜出来再全选，都选不到付费的；标题说得出是第几集，「付费」写在标题前面，标题再长也看得见"""
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        import shiboken6
        from app.episode_dialog import NEED_PAY, EpisodeDialog
        self.app = QApplication.instance() or QApplication([])
        ex = core.yt().extractors
        with mock.patch.dict(ex._douyin_items, clear=True), mock.patch.dict(ex._douyin_paid, clear=True):
            cols = [self.series(where) for where in self.LINKS]
        for col in cols:
            d = EpisodeDialog(col)
            self.addCleanup(shiboken6.delete, d)
            free = [e['id'] for e in col['entries'][:5]]
            for act in (lambda: d._set_all(True), lambda: (d._set_all(False), d._invert()), lambda: (d.search.setText('同一'), d._set_all(True), d.search.clear())):
                act()
                self.assertEqual([e['id'] for e in d._checked()], free)
            self.assertEqual(d.head.text().splitlines()[1], '第 6～8 集' + NEED_PAY)
            for n in (6, 7, 8):
                item = d.list.item(n - 1)
                self.assertEqual(item.text(), f'付费　第{n:02d}集 同一文案')
                d.search.setText(f'第{n:02d}集')
                self.assertFalse(item.isHidden())
                d._toggle(item)
                self.assertEqual([e['id'] for e in d._checked()], free)
                d._set_all(True)
                self.assertEqual([e['id'] for e in d._checked()], free)
                d.search.clear()
            self.assertNotIn('付费', d.list.item(4).text())

    @needs('PySide6')
    def test_says_what_was_left_out(self):
        """加入解析以后也说一声哪几集没有加；没有付费的不多说"""
        from app import results_page as page
        ex = core.yt().extractors
        with mock.patch.dict(ex._douyin_items, clear=True), mock.patch.dict(ex._douyin_paid, clear=True):
            cols = [self.series('短剧'), self.series('短剧', 8)]
        for col, want in zip(cols, ('已加入 5 个视频，解析完自动下载。第 6～8 集是付费内容，跳过了', '已加入 5 个视频，解析完自动下载')):
            host = mock.Mock(rows={})
            host._submit_urls.return_value = 5
            with mock.patch.object(page, 'EpisodeDialog') as dlg:
                dlg.return_value.selected, dlg.return_value.auto_download = col['entries'][:5], True
                page.ResultsPage._choose_episodes(host, col)
            host.notify.assert_called_once_with(want, 'ok')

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

    def test_single_selects_matching_playlet(self):
        from app.extractors import DouyinShareIE
        import yt_dlp
        ie = DouyinShareIE(yt_dlp.YoutubeDL({'quiet': True}))
        ie._extract_formats = lambda *a: []
        for name, kind, title in [('合集 · 课程', '合集', '原文'), ('短剧 · 课程', '短剧', '第02集 原文')]:
            ie._fetch_item = lambda *_: dict(aweme_id='701', desc='原文', mix_info={'mix_id': '8'},
                                             playlet_info={'playlet_id': '92', 'playlet_name': name, 'total_episode': 26,
                                                           'statis': {'current_episode': 2}})
            item = ie._real_extract('https://www.douyin.com/video/701')
            self.assertEqual(item['title'], title)
            self.assertEqual(item['douyin_mix'], dict(route='playlet', kind=kind, title='课程', no=2, total=26, id='92'))
        for bad in ('0', '../43', None):
            ie._fetch_item = lambda *_: dict(aweme_id='701', desc='原文', mix_info={'mix_id': '8'},
                                             playlet_info={'playlet_id': bad, 'total_episode': 26})
            item = ie._real_extract('https://www.douyin.com/video/701')
            self.assertEqual([item['douyin_mix'].get(k) for k in ('id', 'route', 'kind')], ['8', 'mix', '合集'])
        for aid, mid in [('701', '../1'), ('702', '8')]:
            ie._fetch_item = lambda *_: dict(aweme_id=aid, desc='原文', mix_info={'mix_id':mid})
            self.assertNotIn('douyin_mix', ie._real_extract('https://www.douyin.com/video/701'))

    @needs('PySide6')
    def test_choose_playlet(self):
        from app import results_page as page
        col = self.drama()
        for auto, indices in [(True, (2, 0)), (False, (1,))]:
            from app.history_page import HistoryPage
            host = mock.Mock(rows={}, fresh=False)
            host._wait_for_history = types.MethodType(HistoryPage._wait_for_history, host)
            host._submit_urls = types.MethodType(page.ResultsPage._submit_urls, host)
            host._held.return_value = False
            def new(url, at):
                host.rows[at] = row = page.ResultRow(at, url)
                row.pending_render = False          # 画好了的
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


class SeveralVideosTest(unittest.TestCase):
    """一个链接里有好几个完整的视频（一条推文里的几个）：一个一张卡片"""

    def test_mixed_list_preserves_source_numbers(self):
        parser = core.Parser(core_settings, lambda *a: None)
        for pool in (parser.pool, parser.quick, parser.slow):
            self.addCleanup(pool.shutdown)
        first = {'_type': 'url', 'url': 'https://a.invalid/1'}
        info = {'_type': 'playlist', 'title': '列表', 'entries': [
            first, None, {'id': '3', 'title': '第三集', 'url': 'https://a.invalid/3.mp4', 'ext': 'mp4',
                          'height': 720, 'vcodec': 'h264', 'acodec': 'aac'},
            dict(first, url='https://a.invalid/4'), dict(first, url='https://a.invalid/5', playlist_index=17)]}
        with mock.patch.multiple(core, extract=lambda *_a: info, ensure_js_runtime=lambda *_a: None):
            videos, lists = [], []
            parser._run('https://a.invalid/list', lambda _url, v: videos.append(v.info['id']),
                        lambda _url, msg, _raw: self.fail(msg), lambda _url, col: lists.append(col))
        self.assertEqual(videos, ['3'])
        self.assertEqual([e['episode'] for e in lists[0]['entries']], ['第01集', '第04集', '第17集'])
        self.assertNotIn('playlist_index', first)

    def test_only_hdr(self):
        """关着「显示 HDR / 杜比视界版本」：只有 HDR 的那个不列，别的照样列；全都只有 HDR 的照实说，和手机一样。原来写成「默认」，点了下的就是 HDR"""
        settings = core_settings()
        settings.show_hdr = False
        parser = core.Parser(lambda: settings, lambda *a: None)
        for kinds, want in ((('SDR', 'HDR10'), (['0'], [])), (('HDR10', 'SDR'), (['1'], [])), (('HDR10', 'HDR10'), ([], [core.HDR_ONLY_MSG])),
                            (('HDR10',), ([], [core.HDR_ONLY_MSG])), (('SDR',), (['0'], []))):
            info = {'_type': 'playlist', 'id': 'p', 'title': 't', 'entries': [{'id': str(i), 'title': 't', 'formats': [
                {'format_id': '1', 'url': f'https://a.invalid/{i}.mp4', 'ext': 'mp4', 'width': 1920, 'height': 1080, 'vcodec': 'h264', 'acodec': 'aac', 'dynamic_range': dr}]} for i, dr in enumerate(kinds)]}
            got, said = [], []
            if len(kinds) == 1:             # 链接里就这一个，不是一串
                info = {**info['entries'][0], 'webpage_url': 'https://a.invalid/post/1'}
            with self.subTest(kinds), mock.patch.multiple(core, extract=lambda *_a: info, ensure_js_runtime=lambda *_a: None):
                parser._run('https://a.invalid/post/1', lambda _url, video: got.append(video.info['id']), lambda _url, msg, _raw: said.append(msg), None)
                self.assertEqual((got, said), want)


@needs('yt_dlp')
class SeveralLinksTest(unittest.TestCase):
    """后面还有没有别的要解析（vd_more）：有的话，抖音那边每个作品少问几次播放入口、没拿到的隔几秒再试。
    一次加进来很多个、排着队的算，从合集、主页里勾的也算；单独粘贴一个的不算。软件传没传对，两端都看"""

    URL, INFO = 'https://a.invalid/1', {'id': '1', 'title': 't', 'webpage_url': 'https://a.invalid/1', 'formats': [
        {'format_id': '1', 'url': 'https://a.invalid/1.mp4', 'ext': 'mp4', 'width': 1920, 'height': 1080, 'vcodec': 'h264', 'acodec': 'aac'}]}

    def test_computer(self):
        for line, probe, want in ((None, True, False), (('', 0), True, False), (('douyin.com', 80), True, True), (None, False, True), (('douyin.com', 80), False, True)):
            told, done = [], threading.Event()
            parser = core.Parser(core_settings, lambda *a: None)
            with self.subTest(line=line, probe=probe), mock.patch.multiple(core, extract=lambda opts, *_a: (told.append(opts['vd_more']), dict(self.INFO))[1], ensure_js_runtime=lambda *_a: None), \
                    mock.patch('app.collection.probe', return_value=None), mock.patch('app.pacing.turn', return_value=0):
                parser.submit(self.URL, lambda *_a: done.set(), lambda *_a: done.set(), probe=probe, line=line)
                self.assertTrue(done.wait(10))
                self.assertEqual(told, [want])

    def test_phone(self):
        self.enterContext(mock.patch.object(sys, 'path', [BRIDGE, *sys.path]))
        import android_bridge as b
        for more, probe, want in ((False, True, False), (True, True, True), (False, False, True), (True, False, True)):
            told = []
            with self.subTest(more=more, probe=probe), mock.patch.multiple(b, _core=core, _video_result=lambda *_a, **_k: {}), mock.patch.multiple(
                    core, extract=lambda opts, *_a, **_k: (told.append(opts['vd_more']), dict(self.INFO))[1]):
                self.assertEqual(json.loads(b.parse(self.URL, probe, None, '', '', more)), {})
                self.assertEqual(told, [want])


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
            flat['entries'][1:1] = [None, tweet['entries'][0]]
            r = b._playlist_result(flat, 'https://www.youtube.com/playlist?list=x', None, None)
            self.assertEqual([e['episode'] for e in r['playlist']['entries']], ['第01集', '第04集'])
            home = dict(flat, extractor_key='YoutubeTab', webpage_url='https://www.youtube.com/@example/videos')
            r = b._playlist_result(home, home['webpage_url'], None, None)
            self.assertEqual(r['playlist']['kind'], '频道视频')
            self.assertFalse(any('episode' in e for e in r['playlist']['entries']))
            self.assertIn('error', b._playlist_result({'entries': []}, 'u', None, None))
        finally:
            b._core, b._video_result = saved
