"""Android 的 Pixiv 登录、解析及文件交接。全部使用临时目录与模拟响应。"""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from testkit import BRIDGE, needs
from app import core
from . import _TMP


@needs('yt_dlp')
class PixivAndroidTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, BRIDGE)
        self.addCleanup(sys.path.remove, BRIDGE)
        import android_bridge as b
        import bridge_login
        import parse_results
        from app import pixiv, pixiv_lists, pixiv_novel
        self.b, self.login, self.results = b, bridge_login, parse_results
        self.pixiv, self.lists, self.novel = pixiv, pixiv_lists, pixiv_novel
        self.folder = self.enterContext(tempfile.TemporaryDirectory(dir=_TMP))
        self.history = mock.Mock()
        self.history.lookup.return_value = []
        self.enterContext(mock.patch.object(b, '_core', core))
        self.enterContext(mock.patch.object(b, '_history', self.history))
        self.enterContext(mock.patch.object(core, 'folder_cookies', return_value=[]))
        self.enterContext(mock.patch.object(core, 'extract', side_effect=AssertionError('不应转交通用解析器')))
        self.urlopen = self.enterContext(mock.patch.object(core.yt().YoutubeDL, 'urlopen', side_effect=AssertionError('不得联网')))
        self.client_type = self.enterContext(mock.patch.object(pixiv, 'PixivClient'))
        self.enterContext(mock.patch.object(pixiv_lists, 'PixivClient', self.client_type))
        self.client = self.client_type.return_value.__enter__.return_value
        self.client.uid = '99001122'
        self.enterContext(mock.patch.object(pixiv, '_current_user', side_effect=lambda ydl: self.client.uid))
        self.responses = {}
        self.client.get.side_effect = lambda path, params=None: self.responses[path]
        self.cb = mock.Mock()
        self.cb.is_cancelled.return_value = False

    def parse(self, url):
        parsed = json.loads(self.b.parse(url))
        self.assertNotIn('error', parsed)
        self.assertNotIn(self.client.uid, json.dumps(parsed))
        self.addCleanup(self.results.release_result, parsed['key'])
        return parsed

    def download(self, parsed, pick=''):
        return json.loads(self.b.download(parsed['key'], parsed['options'][0]['choice'], self.folder, self.cb, True, pick))

    def sign_out(self, site='pixiv.net'):
        with mock.patch.object(self.login, '_clear', return_value='{}'):
            self.login.cookies_clear(site)

    def test_web_login_verifies_only_the_candidate_before_overwriting(self):
        candidate = json.dumps({'pixiv.net': {'PHPSESSID': 'candidate-only', 'tracking': 'unneeded'}})
        saved = self.enterContext(mock.patch.object(self.login, '_save_site'))
        self.enterContext(mock.patch.object(self.login, 'cookies_status', return_value='{"sites":[]}'))
        verify = self.enterContext(mock.patch.object(self.pixiv, 'verify_login'))
        for failure in (self.pixiv.PixivLoginRequired('未登录'), OSError('candidate-only')):
            verify.side_effect = failure
            result = json.loads(self.b.site_cookies_save('pixiv.net', candidate))
            self.assertIn('error', result)
            self.assertNotIn('candidate-only', result['error'])
            saved.assert_not_called()
        verify.side_effect = None
        verify.return_value = self.client.uid
        result = json.loads(self.b.site_cookies_save('pixiv.net', candidate))
        self.assertNotIn('error', result)
        self.assertNotIn(self.client.uid, str(result))
        jar = verify.call_args.args[0].cookiejar
        self.assertEqual([(c.name, c.value) for c in jar], [('PHPSESSID', 'candidate-only')])
        self.assertEqual(saved.call_count, 1)
        site, cookies = saved.call_args.args
        self.assertEqual(site, 'pixiv.net')
        self.assertEqual([(c.name, c.domain, c.secure) for c in cookies], [('PHPSESSID', '.pixiv.net', True)])

    def test_missing_login_stays_in_the_site_login_flow(self):
        self.client_type.return_value.__enter__.side_effect = self.pixiv.PixivLoginRequired('请登录')
        result = json.loads(self.b.parse('https://www.pixiv.net/artworks/321'))
        self.assertIn(result['act'], ('login', 'again'))
        self.assertEqual(result['site'], 'pixiv.net')
        self.assertNotIn('raw', result)

    def test_stale_or_wrong_domain_login_cannot_replace_a_newer_session(self):
        saved = self.enterContext(mock.patch.object(self.login, '_save_site'))
        self.enterContext(mock.patch.object(self.login, '_store_revision', 3))
        def changed(_):
            self.login._store_revision += 1
            return self.client.uid
        with mock.patch.object(self.pixiv, 'verify_login', side_effect=changed) as verify:
            wrong = self.b.site_cookies_save('pixiv.net', '{"other.invalid":{"PHPSESSID":"wrong"}}')
            self.assertIn('error', json.loads(wrong))
            verify.assert_not_called()
            older = self.b.site_cookies_save('pixiv.net', '{"pixiv.net":{"PHPSESSID":"older"}}')
            self.assertIn('error', json.loads(older))
            saved.assert_not_called()

    def test_real_login_parser_requires_the_site_to_confirm_the_current_user(self):
        from yt_dlp.networking import Response
        candidate = '{"pixiv.net":{"PHPSESSID":"987654_fake"}}'
        saved = self.enterContext(mock.patch.object(self.login, '_save_site'))
        self.enterContext(mock.patch.object(self.login, 'cookies_status', return_value='{"sites":[]}'))
        responses = iter([{'isLoggedIn': False}, {'isLoggedIn': True,
                         'serverSerializedPreloadedState': {'userData': {'self': {'id': self.client.uid}}}}])

        def fake_page(request):
            self.assertEqual(request.url, 'https://www.pixiv.net/')
            data = json.dumps({'props': {'pageProps': next(responses)}})
            html = f'<script id="__NEXT_DATA__">{data}</script>'.encode()
            return Response(io.BytesIO(html), request.url, {})

        self.urlopen.side_effect = fake_page
        self.assertIn('error', json.loads(self.b.site_cookies_save('pixiv.net', candidate)))
        saved.assert_not_called()
        result = json.loads(self.b.site_cookies_save('pixiv.net', candidate))
        self.assertTrue(result['verified'])
        self.assertNotIn(self.client.uid, str(result))
        saved.assert_called_once()

    def author(self, suffix=''):
        self.responses['/ajax/user/123'] = {'userId': '123', 'name': '创作者'}
        row = dict(id='321', title='漫画', userId='123', pageCount=3, illustType=1)
        self.responses['/ajax/user/123/profile/all'] = {'illusts': {'321': None}, 'pickup': [dict(row, type='manga')]}
        self.responses['/ajax/user/123/profile/illusts'] = {'works': {'321': row}}
        self.responses['/ajax/user/123/illusts/bookmarks'] = {
            'total': 2, 'works': [dict(id='111', title='示例收藏', url='https://i.pximg.net/abc.jpg')]}
        parsed = json.loads(self.b.parse('https://www.pixiv.net/users/123' + suffix))['playlist']
        self.addCleanup(self.results.release_result, parsed['key'])
        return parsed

    def test_profile_lists_do_not_expose_another_users_private_source(self):
        parsed = self.author('/illustrations')
        self.assertNotIn(self.client.uid, json.dumps(parsed))
        self.assertEqual(parsed['source'], 'pixiv:123:works')
        self.assertIn('3 页', parsed['entries'][0]['date'])
        self.assertNotIn('pixiv:123:private', str(parsed))
        self.assertIn('error', json.loads(self.b.collection_switch(parsed['key'], 'pixiv:123:private')))
        featured = json.loads(self.b.collection_switch(parsed['key'], 'pixiv:123:featured'))
        self.assertEqual(featured['entries'][0]['id'], '321')
        public = json.loads(self.b.collection_switch(parsed['key'], 'pixiv:123:bookmarks'))
        self.assertEqual(self.client.get.call_args.args[1]['rest'], 'show')
        self.assertIn('thumbnail', public['entries'][0])
        self.assertEqual(self.results.collection(parsed['key'])['source'], 'pixiv:123:works')

    def test_private_source_is_neither_recorded_nor_reused(self):
        self.client.uid = '123'
        parsed = self.author('/bookmarks/artworks?rest=hide')
        source = parsed['source']
        self.assertEqual(source, 'pixiv:123:private')
        self.assertEqual(self.client.get.call_args.args[1]['rest'], 'hide')
        row = parsed['entries'][0]
        self.assertNotIn('thumbnail', row)
        self.assertTrue(row['private'])
        self.history.add_parse.assert_not_called()
        self.assertNotIn(row['title'], str(self.results.collection(parsed['key'])))
        cursor = json.dumps(parsed['posts'])
        more = json.loads(self.b.collection_more(parsed['key'], source, cursor, row['url']))
        self.assertEqual(self.client.get.call_args.args[1]['offset'], 1)
        self.assertEqual(more['entries'], [])
        self.assertEqual(more['posts']['next'], 0)
        self.client.get.reset_mock()
        self.client.uid = '234'
        for key in ('pixiv:999:private', source):
            for reply in (self.b.collection_more(parsed['key'], key, cursor, ''),
                          self.b.collection_switch(parsed['key'], key)):
                result = json.loads(reply)
                self.assertIn('error', result)
                self.assertEqual(bool(result.get('login_changed')), key == source)
        self.client.get.assert_not_called()

    def test_private_novel_bookmark_uses_single_chapter_and_leaves_no_parse_record(self):
        self.client.uid = '123'
        self.responses['/ajax/user/123/novels/bookmarks'] = {
            'total': 1, 'works': [dict(id='456', userId='777', title='私密单章', seriesId='999')]}
        parsed = self.author('/bookmarks/novels?rest=hide')
        self.assertEqual(parsed['source'], 'pixiv:123:novels:private')
        self.assertEqual(self.client.get.call_args.args[1]['rest'], 'hide')
        row, = parsed['entries']
        self.assertTrue(row['private'])
        self.assertEqual(row['url'], 'https://www.pixiv.net/novel/show.php?id=456')
        self.assertNotIn('私密单章', str(self.results.collection(parsed['key'])))
        self.responses['/ajax/novel/456'] = dict(id='456', title='私密单章', content='正文',
                                               seriesNavData={'seriesId': '999'})
        self.responses['/ajax/novel/series/999'] = dict(id='999', title='整本', publishedContentCount=1,
                                                      cover={'urls': {'480mw': 'https://i.pximg.net/cover.jpg'}})
        self.responses['/ajax/novel/series/999/content_titles'] = [dict(id='456')]
        with mock.patch.object(self.pixiv, 'verify_login', return_value=self.client.uid):
            ticket = json.loads(self.b.pixiv_verify_private(parsed['key'], parsed['source']))['ticket']
        chapter = json.loads(self.b.parse(row['url'], False, None, '', ticket))
        self.addCleanup(self.results.release_result, chapter['key'])
        series = json.loads(self.b.parse(chapter['series_url'], True, None, '', ticket))
        self.addCleanup(self.results.release_result, series['key'])
        self.assertEqual(series['thumbnail'], '')
        self.assertNotIn(ticket, str(series))
        self.history.add_parse.assert_not_called()
        self.client.uid = '234'
        self.assertTrue(json.loads(self.b.parse(chapter['series_url'], True, None, '', ticket))['login_changed'])
        blocked = json.loads(self.b.collection_switch(parsed['key'], parsed['source']))
        self.assertTrue(blocked['login_changed'])

    def test_private_requests_distinguish_network_errors_from_login_changes(self):
        self.client.uid = '123'
        parsed = self.author('/bookmarks/artworks?rest=hide')
        def read_page():
            return json.loads(self.b.collection_more(parsed['key'], parsed['source'], json.dumps(parsed['posts']), ''))

        with mock.patch.object(self.lists, 'post_page', side_effect=self.pixiv.PixivError('网络超时')):
            result = read_page()
            self.assertFalse(result.get('login_changed'))
            self.assertIn('网络超时', result['error'])
        self.assertTrue(read_page()['entries'])

        def late(*args):
            self.sign_out()
            return [{'title': '旧账号收藏'}], {}

        with mock.patch.object(self.lists, 'post_page', side_effect=late):
            result = read_page()
            self.assertTrue(result.get('login_changed'))
            self.assertNotIn('entries', result)

    def test_late_parse_after_sign_out_does_not_record_history(self):
        def resolve(*args):
            self.sign_out()
            return dict(kind='Pixiv 主页', platform='Pixiv', entries=[], title='旧账号')
        with mock.patch.object(self.lists, 'collection', side_effect=resolve):
            result = json.loads(self.b.parse('https://www.pixiv.net/users/123'))
        self.assertIn('error', result)
        self.history.add_parse.assert_not_called()

    def test_private_pick_checks_account_before_submission_and_does_not_record_parse(self):
        self.client.uid = '123'
        parsed = self.author('/bookmarks/artworks?rest=hide')
        verify = self.enterContext(mock.patch.object(self.pixiv, 'verify_login', return_value='123'))
        def submit(source):
            return json.loads(self.b.pixiv_verify_private(parsed['key'], source))
        self.assertIn('error', submit('pixiv:123:works'))
        verify.assert_not_called()
        verify.return_value = '234'
        self.assertTrue(submit(parsed['source'])['login_changed'])
        verify.return_value = '123'
        approved = submit(parsed['source'])
        verify.assert_called_with(self.client.ydl)
        self.assertEqual(verify.call_count, 2)
        ticket = approved['ticket']
        self.assertTrue(ticket)

        url = parsed['entries'][0]['url']
        self.responses['/ajax/illust/111'] = dict(title='示例收藏', id='111', pageCount=1, illustType=0)
        self.responses['/ajax/illust/111/pages'] = [
            dict(urls=dict(original='https://i.pximg.net/img-original/img/2020/01/01/00/00/00/111_p0.jpg'))]
        def parse_private():
            return json.loads(self.b.parse(url, False, None, '', ticket))
        result = parse_private()
        self.addCleanup(self.results.release_result, result['key'])
        self.assertNotIn(ticket, str(result))
        self.history.add_parse.assert_not_called()
        self.b.history_add(result['key'], result['options'][0]['choice'], 'file:///1.jpg', 1, '',
                           '[{"role":"image","number":1}]')
        self.history.add_record.assert_called_once()
        self.assertNotIn(ticket, str(self.history.add_record.call_args))

        self.client.uid = '234'
        self.assertTrue(parse_private()['login_changed'])
        self.client.uid = '123'
        self.sign_out()
        self.assertTrue(parse_private()['login_changed'])
        self.history.add_parse.assert_not_called()
        self.parse(url)
        self.history.add_parse.assert_called_once()

    def artwork(self, count=1):
        self.responses['/ajax/illust/321'] = dict(title='同名作品', id='321', pageCount=count, illustType=1)
        self.responses['/ajax/illust/321/pages'] = [
            dict(urls=dict(original=f'https://i.pximg.net/img-original/img/2020/01/01/00/00/00/321_p{i}.jpg'))
            for i in range(count)]
        return self.parse('https://www.pixiv.net/artworks/321')

    def test_gallery_pick_preserves_original_indices_and_referer(self):
        from yt_dlp.networking import Response
        def fetch(request):
            self.assertEqual(request.headers['Referer'], 'https://www.pixiv.net/')
            self.assertNotIn('Cookie', request.headers)
            payload = b'\xff\xd8\xff\xe0' + request.url.encode()
            return Response(io.BytesIO(payload), request.url, {'Content-Type': 'image/jpeg'})

        self.client.ydl.urlopen.side_effect = fetch
        parsed = self.artwork(12)
        result = self.download(parsed, '12,2')
        self.assertEqual(result['numbers'], [2, 12])
        self.assertEqual(result['count'], 12)
        self.assertEqual(result['pixiv_id'], '321')
        self.assertEqual(self.b.video_resume_token(parsed['key'], parsed['options'][0]['choice']), '')
        self.assertEqual(result['tag'], '选页 · 2/12 张')
        self.assertEqual(parsed['options'][0]['tag'], '原图 · 12 张')
        for path, page in zip(result['files'], [1, 11]):
            self.assertTrue(Path(path).read_bytes().endswith(f'321_p{page}.jpg'.encode()))
        self.assertEqual(self.download(self.artwork())['pixiv_id'], '321')

    def test_gallery_history_matches_saved_pages_not_just_the_original_choice(self):
        parsed = self.artwork(59)
        choice = parsed['options'][0]['choice']
        for numbers, expected in (([1, 3, 11], '选页 · 3/59 张'), (range(1, 60), '原图 · 59 张')):
            files = [{'role': 'image', 'number': i, 'uri': f'file:///{i}.jpg'} for i in numbers]
            self.b.history_add(parsed['key'], choice, files[0]['uri'], 123, '', json.dumps(files))
            self.assertEqual(self.history.add_record.call_args.args[5], expected)
        self.assertEqual(parsed['options'][0]['tag'], '原图 · 59 张')

    def test_page_mismatch_and_non_image_replies_are_never_published(self):
        parsed = self.artwork(2)
        for pick in ('0', '3', '1,1', 'bad'):
            self.assertIn('error', self.download(parsed, pick))
        self.client.ydl.urlopen.assert_not_called()
        from yt_dlp.networking import Response
        self.client.ydl.urlopen.side_effect = lambda req: Response(io.BytesIO(b'not an image'), req.url, {})
        self.assertIn('error', self.download(parsed))
        self.assertEqual(os.listdir(self.folder), [])

    def test_download_rejects_different_user_or_untrusted_image_host(self):
        with mock.patch.object(core, 'fetch_file') as fetch:
            parsed = self.artwork()
            self.client.uid = '8811'
            self.assertIn('error', self.download(parsed))
            parsed = self.artwork()
            self.results.video(parsed['key'])[0]['vd_gallery'][0]['url'] = 'https://i.pximg.net.invalid/path.jpg'
            self.assertIn('error', self.download(parsed))
            fetch.assert_not_called()

    def book(self):
        self.responses['/ajax/novel/345'] = dict(title='一篇小说', id='345', content='正文', seriesNavData={'seriesId': '456'})
        return self.parse('https://www.pixiv.net/novel/show.php?id=345')

    def test_novel_txt_uses_whole_book_path_without_video_processing(self):
        parsed = self.book()
        self.assertEqual(parsed['options'][0]['kind'], 'text')
        self.assertEqual(parsed['options'][0]['tag'], 'TXT')
        self.assertEqual(parsed['series_url'], 'https://www.pixiv.net/novel/series/456')

        def write(client, info, file, *, progress, should_stop):
            self.assertIs(client, self.client)
            self.assertFalse(should_stop())
            file.write('第一章\n正文'.encode())
            progress(1, 1)
            return []

        with mock.patch.object(self.novel, 'write_txt', side_effect=write):
            result = self.download(parsed)
        self.assertEqual(result['ext'], 'txt')
        self.assertFalse(result['cover'])
        self.assertEqual(result['subs'], [])
        self.assertEqual(len(result['files']), 1)
        self.assertEqual(Path(result['files'][0]).read_text(encoding='utf8'), '第一章\n正文')
        self.assertEqual(self.b.video_resume_token(parsed['key'], parsed['options'][0]['choice']), '')

    def test_whole_series_uses_published_order_and_skips_locked_chapters(self):
        self.responses['/ajax/novel/series/456'] = dict(title='一部小说', id='456', publishedContentCount=3)
        self.responses['/ajax/novel/series/456/content_titles'] = [
            dict(id='7', order=2), dict(id='8', order=3, title='-----', available=False), dict(id='9', order=1)]
        for number, content in (('7', '第二段正文'), ('9', '第一段正文')):
            self.responses[f'/ajax/novel/{number}'] = dict(title='章节', id=number, content=content,
                                                            seriesNavData={'seriesId': '456'})
        parsed = self.parse('https://www.pixiv.net/novel/series/456')
        self.assertNotIn('series_url', parsed)
        self.assertIn('能看 2 章，共 3 章', parsed['novel'])
        self.assertIn('1 章当前账号看不了', parsed['notice'])
        self.assertNotIn('正文', str(parsed))
        result = self.download(parsed)
        self.assertEqual(len(result['files']), 1)
        self.assertEqual((result['tag'], result['note']), ('TXT · 2 章（共 3 章）', '第 3 章当前账号看不了，已跳过'))
        self.assertEqual(self.saved(parsed), 'TXT · 2 章（共 3 章）')
        file = Path(result['files'][0])
        text = file.read_text(encoding='utf-8')
        self.assertLess(text.index('第一段正文'), text.index('第二段正文'))
        self.responses['/ajax/novel/7']['userId'] = self.responses['/ajax/novel/series/456']['userId'] = '1'
        self.assertIn('error', self.download(parsed))       # 第一章不是这位作者的：不能交付，也不留半本
        self.assertEqual(os.listdir(self.folder), [file.name])
        self.assertEqual(file.read_text(encoding='utf-8'), text)
        self.responses['/ajax/novel/9']['userId'] = '1'
        self.responses['/ajax/novel/7']['isPaid'] = True
        result = self.download(parsed)
        self.assertEqual((result['tag'], result['note']), ('TXT · 1 章（共 3 章）', '第 2～3 章当前账号看不了，已跳过'))
        self.assertNotIn('第二段正文', Path(result['files'][0]).read_text(encoding='utf-8'))
        # 记录和卡片都按这一次存下来的写，不然下次「全部下载」又当成没下过
        self.assertEqual(self.saved(parsed), 'TXT · 1 章（共 3 章）')
        self.assertEqual(result['label'], '能看的 1 章 TXT')
        self.assertIn('能看 1 章，共 3 章', result['novel'])
        self.assertIn('2 章当前账号看不了', result['notice'])

    def saved(self, parsed):
        """存进手机以后，下载记录里写的清晰度"""
        self.b.history_add(parsed['key'], parsed['options'][0]['choice'], 'content://media/7', 9)
        return self.history.add_record.call_args.args[5]

    def test_new_chapter_is_not_covered_by_an_older_download(self):
        for n in (6, 7):
            self.responses['/ajax/novel/series/456'] = dict(title='一部小说', id='456', publishedContentCount=n)
            self.responses['/ajax/novel/series/456/content_titles'] = [dict(id=str(i), order=i) for i in range(1, n + 1)]
            parsed = self.parse('https://www.pixiv.net/novel/series/456')
            self.assertEqual(parsed['options'][0]['tag'], f'TXT · {n} 章')

    def test_incomplete_text_is_never_published(self):
        parsed = self.book()

        def interrupted(client, info, file, **_):
            file.write(b'partial')
            raise InterruptedError

        with mock.patch.object(self.novel, 'write_txt', side_effect=interrupted):
            result = self.download(parsed)
        self.assertTrue(result.get('cancelled'))
        self.assertNotIn('files', result)
        self.assertEqual(os.listdir(self.folder), [])

    def test_logout_during_download_rejects_old_files_only_for_the_changed_site(self):
        parsed = self.book()
        stopped = []
        def write(client, info, file, *, progress, should_stop):
            self.sign_out('bilibili.com')
            stopped.append(should_stop())
            file.write(b'text')
            self.sign_out()
            stopped.append(should_stop())

        with mock.patch.object(self.novel, 'write_txt', side_effect=write):
            result = self.download(parsed)
        self.assertEqual(stopped, [False, True])
        self.assertTrue(result['login_changed'])
        self.assertTrue(self.client_type.call_args.kwargs['should_stop']())
        self.assertNotIn('files', result)
        self.assertEqual(os.listdir(self.folder), [])

        from yt_dlp.networking import Response
        def late_image(req):
            self.sign_out()
            return Response(io.BytesIO(b'\xff\xd8\xff\xe0data'), req.url, {})

        self.client.ydl.urlopen.side_effect = late_image
        result = self.download(self.artwork())
        self.assertTrue(result['login_changed'])
        self.assertNotIn('files', result)
