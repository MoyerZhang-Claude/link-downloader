"""Pixiv 登录、原图及任务恢复。只使用合成响应，不访问真实的用户、文件和站点。"""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import core, pixiv, pixiv_novel, task_store
from testkit import needs
from . import _TMP


def _login(uid='789'):
    props = {'isLoggedIn': True, 'serverSerializedPreloadedState': json.dumps({'userData': {'self': {'id': uid}}})}
    return '<script id="__NEXT_DATA__">' + json.dumps({'props': {'pageProps': props}}) + '</script>'


def _page(index, work='123'):
    origin = f'https://i.pximg.net/img-original/img/2026/11/05/10/09/08/{work}-abc123_p{index}.jpg'
    return dict(urls=dict(original=origin, small=f'https://i.pximg.net/thumb/{index}.jpg'), width=1200, height=900)


class PixivWebTest(unittest.TestCase):
    def setUp(self):
        self.ydl = Mock()
        self.ydl.cookiejar.get_cookie_header.return_value = 'lang=zh; PHPSESSID=222_synthetic_session'
        self.enterContext(patch.object(pixiv, '_verified', None))

    def test_recognizes_only_individual_works_and_supported_novels(self):
        for path in ('/artworks/123?src=app', '/zh-cn/artworks/123/', '/en/i/123', '/member_illust.php?illust_id=123'):
            self.assertEqual(('artwork', '123'), pixiv.match(pixiv.SITE + path))
        for path in ('/i/0', '/artworks/001', '/users/123', '/i/123/4', '/novel/show.php?id=123&id=456',
                     '@other.invalid/i/123', '.other.invalid/artworks/123', '/member_illust.php?illust_id=4&illust_id=3'):
            self.assertIsNone(pixiv.match(pixiv.SITE + path))
        self.assertEqual(('novel', '123'), pixiv.match(pixiv.SITE + '/novel/show.php?id=123'))
        self.assertEqual(('series', '123'), pixiv.match(pixiv.SITE + '/en/novel/series/123?src=share'))

    def test_login_uses_only_server_identity_and_expires_with_session(self):
        with patch.object(pixiv, '_read', side_effect=[_login(), _login('456'), _login('456')]) as read, \
                patch.object(pixiv.time, 'monotonic', return_value=100) as clock:
            self.assertEqual('789', pixiv._current_user(self.ydl))
            self.assertEqual('789', pixiv._current_user(self.ydl))
            self.assertEqual(1, read.call_count)
            self.assertNotIn('synthetic_session', str(pixiv._verified))
            self.ydl.cookiejar.get_cookie_header.return_value = 'PHPSESSID=another'
            self.assertEqual('456', pixiv._current_user(self.ydl))
            clock.return_value = 146
            self.assertEqual('456', pixiv._current_user(self.ydl))
            self.assertEqual(3, read.call_count)
            for cookies in ('', 'PHPSESSID=', 'PHPSESSID=one; PHPSESSID=two', 'OTHER=PHPSESSID=wrong'):
                self.ydl.cookiejar.get_cookie_header.return_value = cookies
                with self.assertRaises(pixiv.PixivLoginRequired):
                    pixiv._current_user(self.ydl)
            self.assertEqual(3, read.call_count)

    def test_legacy_login_guest_and_unrelated_page(self):
        with patch.object(pixiv, '_read', return_value='<meta name="global-data" content="{&quot;userData&quot;:{&quot;userId&quot;:41}}">'):
            self.assertEqual('41', pixiv.verify_login(self.ydl))
        with patch.object(pixiv, '_read', return_value=_login().replace('true', 'false')):
            with self.assertRaises(pixiv.PixivLoginRequired):
                pixiv.verify_login(self.ydl)
        with patch.object(pixiv, '_read', return_value='<a href="/users/789">others</a>'):
            with self.assertRaises(pixiv.PixivError):
                pixiv.verify_login(self.ydl)

    def client(self):
        client = pixiv.PixivClient()
        client.ydl, client.uid, client._sig = self.ydl, '789', pixiv._signature(self.ydl)
        return client

    def test_private_bookmarks_fail_closed_before_any_unrequested_read(self):
        client = self.client()
        own = '/ajax/user/789/illusts/bookmarks'
        with patch.object(pixiv, '_read', return_value=_login('999')) as read:
            for path, params in (('/ajax/user/456/illusts/bookmarks', {'rest': 'hide'}),
                                 ('/ajax/user/456/novels/bookmarks', {'rest': 'hide'}),
                                 ('/ajax/user/789/other/bookmarks', {'rest': 'hide'}),
                                 (own, {'rest': ['hide', 'show']}), (own, [('rest', 'hide'), ('rest', 'show')]),
                                 ('https://other.invalid/', {}), ('/ajax/illust/../user', {})):
                with self.assertRaises(pixiv.PixivError):
                    client.get(path, params)
            read.assert_not_called()
            with self.assertRaises(pixiv.PixivLoginRequired):
                client.get(own, {'rest': 'hide'})
            read.assert_called_once_with(self.ydl, '/')
        for path in (own, '/ajax/user/789/novels/bookmarks'):
            with patch.object(pixiv, '_read', side_effect=[_login(), '{"error":false,"body":{"works":[]}}']) as read:
                self.assertEqual({'works': []}, client.get(path, {'rest': 'hide'}))
                self.assertEqual(2, read.call_count)

    def test_changed_session_or_response_error_never_publishes_data(self):
        client = self.client()

        def changed(*_):
            self.ydl.cookiejar.get_cookie_header.return_value = 'PHPSESSID=other'
            return '{"error":false,"body":"sensitive value"}'

        with patch.object(pixiv, '_read', side_effect=changed) as read:
            for _ in range(2):
                with self.assertRaises(pixiv.PixivLoginRequired):
                    client.get('/ajax/illust/123')
            self.assertEqual(1, read.call_count)
        client = self.client()
        for body in ('not json', 'null', '{"error":true,"message":"private text"}',
                     '{"error":true,"message":"login required private text"}'):
            with patch.object(pixiv, '_read', return_value=body), self.assertRaises(pixiv.PixivError) as caught:
                client.get('/ajax/illust/123')
            self.assertNotIn('private text', str(caught.exception))

    @needs('yt_dlp')
    def test_slow_short_reads_untrusted_redirect_and_size_limit(self):
        from yt_dlp.networking import Response

        class Short(io.BytesIO):
            def read(self, size=-1):
                return super().read(min(17, size))

        data = _login().encode()
        self.ydl.urlopen.return_value = Response(Short(data), pixiv.REFERER, {})
        self.assertEqual('789', pixiv.verify_login(self.ydl))
        req = self.ydl.urlopen.call_args.args[0]
        self.assertEqual(pixiv.REFERER, req.headers['Referer'])
        self.assertNotIn('Cookie', req.headers)
        for url, error in (('https://accounts.pixiv.net/login', pixiv.PixivLoginRequired),
                           ('https://other.invalid/', pixiv.PixivError), ('http://www.pixiv.net/', pixiv.PixivError)):
            self.ydl.urlopen.return_value = Response(Short(data), url, {})
            with self.assertRaises(error):
                pixiv.verify_login(self.ydl)
        self.ydl.urlopen.return_value = Response(Short(data), pixiv.REFERER, {})
        with patch.object(pixiv, '_MAX', len(data) - 1), self.assertRaisesRegex(pixiv.PixivError, '过大'):
            pixiv.verify_login(self.ydl)

    @needs('yt_dlp')
    def test_http_errors_classified_and_redacted(self):
        from yt_dlp.networking import Response
        from yt_dlp.networking.exceptions import HTTPError
        for code, expected in [(401, '登录'), (403, '无法查看'), (404, '无法查看'), (429, '频繁'), (502, '502')]:
            response = Response(io.BytesIO(b'sensitive'), pixiv.REFERER + '?q=sensitive', {}, status=code)
            self.ydl.urlopen.side_effect = HTTPError(response)
            with self.assertRaisesRegex(pixiv.PixivError, expected) as caught:
                pixiv._read(self.ydl, '/')
            self.assertNotIn('sensitive', str(caught.exception))
            self.assertTrue(response.closed)
            self.assertNotIsInstance(caught.exception, pixiv.PixivUnavailable)      # 首页打不开，不是哪一篇看不了

    @needs('yt_dlp')
    def test_only_a_missing_work_counts_as_unavailable(self):
        # 小说系列遇到「看不了」会跳过那一章：被拦下、限速、网站出错都不能算进来
        from yt_dlp.networking import Response
        from yt_dlp.networking.exceptions import HTTPError, TransportError
        client = self.client()
        for code, skip in ((404, True), (401, False), (403, False), (429, False), (500, False), (503, False)):
            self.ydl.urlopen.side_effect = HTTPError(Response(io.BytesIO(b'{"error":true,"body":[]}'), pixiv.REFERER, {}, status=code))
            with self.subTest(code=code), self.assertRaises(pixiv.PixivError) as caught:
                client.get('/ajax/novel/7')
            self.assertEqual(skip, isinstance(caught.exception, pixiv.PixivUnavailable))
        self.ydl.urlopen.side_effect = TransportError('offline')
        with self.assertRaises(pixiv.PixivError) as caught:
            client.get('/ajax/novel/7')
        self.assertNotIsInstance(caught.exception, pixiv.PixivUnavailable)
        with patch.object(pixiv, '_read', return_value='{"error":true,"message":""}'), self.assertRaises(pixiv.PixivError) as caught:
            client.get('/ajax/novel/7')
        self.assertNotIsInstance(caught.exception, pixiv.PixivUnavailable)

    def test_login_check_never_uses_the_remembered_result(self):
        client = self.client()
        with patch.object(pixiv, '_read', side_effect=[_login(), _login(), _login('456'), _login()]) as read:
            self.assertEqual('789', pixiv._current_user(self.ydl))
            client.check_login()
            with self.assertRaises(pixiv.PixivLoginRequired):
                client.check_login()
            self.assertEqual(3, read.call_count)


@needs('yt_dlp')
class PixivWorksTest(unittest.TestCase):
    def setUp(self):
        self.client = Mock(uid='789')
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_TMP)))
        self.data = dict(id='123', title='四季', userName='作者', userId='456', illustType=1, pageCount=3,
                         description='第一行<br>第二行 &amp; 结尾<script>不展示</script>',
                         tags=dict(tags=[{'tag': '山'}, {'tag': ' 山 '}, {'tag': '水'}, 42]))
        self.pages = [_page(i) for i in range(3)]
        self.client.get.side_effect = {'/ajax/illust/123': self.data, '/ajax/illust/123/pages': self.pages}.__getitem__

    def work(self):
        return pixiv.resolve(self.client, ('artwork', '123'))

    def test_titles_tags_and_real_page_numbers_even_for_a_single_picture(self):
        info = self.work()
        self.assertEqual(('789', ['山', '水'], '第一行\n第二行 & 结尾'),
                         (info['vd_pixiv_uid'], info['tags'], info['description']))
        self.assertEqual('原图 · 3 张', core.build_options(info)[0].tag)
        self.assertEqual([_page(i)['urls']['small'] for i in range(3)], [item['thumb'] for item in core.gallery_items(info)])
        ydl = Mock()
        ydl.prepare_filename.return_value = str(self.temp / 'example.jpg')
        for pick in (None, (3, 1), (2,)):
            paths, dest = core.gallery_paths(ydl, info, info['title'], 'template', core.gallery_files(info, pick=pick))
            self.assertEqual(self.temp / '四季 [Pixiv 123]', Path(dest))
            self.assertEqual([f'{i:03d}.jpg' for i in sorted(pick or [1, 2, 3])], [Path(s).name for s in paths])
        self.data.update(pageCount=1, illustType=0, tags=['水', '水', ''])
        self.pages[:] = self.pages[:1]
        single = self.work()
        paths, dest = core.gallery_paths(ydl, single, '四季', 'template', core.gallery_files(single))
        self.assertEqual([str(Path(dest) / '001.jpg')], paths)
        self.assertEqual(['水'], single['tags'])

    def test_incomplete_swapped_locked_and_non_image_items_are_rejected(self):
        for values in (dict(id='333'), dict(pageCount=4), dict(pageCount=True), dict(isMasked=True),
                       dict(isPaid=True), dict(isLocked=True), dict(illustType=2), dict(illustType=False)):
            with patch.dict(self.data, values), self.assertRaises(pixiv.PixivError):
                self.work()
        source = self.pages[1]['urls']
        img = source['original']
        for value in (None, img.replace('https:', 'http:'), img.replace('pximg.net', 'pximg.net.other.invalid'),
                      img.replace('123-', '124-'), img.replace('_p1', '_p0'), img.replace('jpg', 'exe'),
                      img.replace('pximg.net', 'pximg.net@other.invalid'), img.replace('/img/', '/../')):
            with patch.dict(source, original=value), self.assertRaises(pixiv.PixivError):
                self.work()

    def test_recheck_before_writing_repairs_headers_and_rejects_foreign_pages(self):
        info, ydl = self.work(), Mock()
        jobs = core.gallery_files(info)
        with patch.object(pixiv, '_current_user', return_value='789'):
            jobs[0][2].update(Cookie='synthetic', Authorization='secret')
            valid = pixiv.checked_pages(ydl, info, jobs)
            self.assertTrue(ydl.vd_pixiv_images)
            self.assertEqual({'Referer': pixiv.REFERER}, valid[0][2])
            with self.assertRaises(pixiv.PixivError):
                pixiv.checked_pages(ydl, info, [(2, jobs[0][1], {}, 'jpg', False)])
            with self.assertRaises(pixiv.PixivError):
                pixiv.checked_pages(ydl, dict(info, id='456'), jobs)
        with patch.object(pixiv, '_current_user', return_value='1'), self.assertRaises(pixiv.PixivLoginRequired):
            pixiv.checked_pages(ydl, info, jobs)

    def test_truncated_or_invalid_file_never_replaces_a_good_page(self):
        from yt_dlp.networking import Response
        url = self.pages[0]['urls']['original']
        path = self.temp / '001.jpg'
        path.write_bytes(b'keep')
        data = b'\xff\xd8\xff' + b'\0' * 25 + b'\xff\xd9'
        ydl = Mock(vd_pixiv_images=True, vd_gallery_files=True)
        for final, size, payload in ((url, '500', data), (url, '5', b'error'), (url, '0', b''),
                                     ('https://i.pximg.net/placeholder.jpg', str(len(data)), data)):
            seen = []
            ydl.urlopen.return_value = Response(io.BytesIO(payload), final, {'Content-Length': size})
            with self.assertRaises(pixiv.PixivError):
                core.fetch_file(ydl, [url], {}, str(path), on_bytes=seen.append)
            self.assertEqual(0, sum(seen))
            self.assertEqual([path], list(self.temp.iterdir()))
            self.assertEqual(b'keep', path.read_bytes())
        ydl.urlopen.return_value = Response(io.BytesIO(data), url, {'Content-Length': str(len(data))})
        self.assertEqual((len(data), str(path)), core.fetch_file(ydl, [url], {}, str(path)))
        self.assertEqual(data, path.read_bytes())

    def test_snapshot_roundtrip_keeps_account_and_scope_not_secrets_or_body(self):
        work = self.work()
        work['vd_gallery'][0]['http_headers']['Cookie'] = 'synthetic-secret'
        novel = dict(id='novel-9', title='章节', extractor_key='PixivNovel', vd_pixiv_uid='789',
                     webpage_url=pixiv.SITE + '/novel/show.php?id=9', vd_novel=dict(kind='novel', id='9', series_id='8',
                     count=1, content='synthetic-body', cookies='synthetic-secret'))
        series = dict(novel, id='series-8', webpage_url=pixiv.SITE + '/novel/series/8',
                      vd_novel=dict(kind='series', id='8', count=6, is_concluded=False))
        self.assertEqual(pixiv_novel.series_url(novel), series['webpage_url'])
        self.assertEqual('', pixiv_novel.series_url(series))
        self.assertEqual('单章 TXT', core.build_options(novel)[0].label)
        self.assertEqual('TXT · 6 章', core.build_options(series)[0].tag)
        for status in (core.PAUSED, core.FAILED):
            for info in (work, novel, series):
                options = core.build_options(info)
                video = core.ParsedVideo(info['webpage_url'], info, info['title'], 'Pixiv', 0, '作者', options)
                task = core.DownloadTask(video, options[0], str(self.temp))
                task.status = status
                task.pick = (1, 3) if info is work else None
                snapshot = json.loads(json.dumps(task_store._snapshot([task]), ensure_ascii=False))
                self.assertNotIn('synthetic-', str(snapshot))
                with patch.object(task_store.config, 'read_json', return_value=snapshot):
                    restored, = task_store.load()
                self.assertEqual('789', restored.video.info['vd_pixiv_uid'])
                self.assertFalse(restored.refresh_source)
                self.assertEqual(status, restored.status)
                self.assertEqual(task.pick, restored.pick)
                if info is work:
                    self.assertEqual([1, 3], [j[0] for j in core.gallery_files(restored.video.info, pick=restored.pick)])
                else:
                    self.assertTrue(core.is_novel(restored.video.info))
                    self.assertEqual(info['vd_novel']['count'], restored.video.info['vd_novel']['count'])
