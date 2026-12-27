"""Pixiv 主页和选集。全部通过内存中的客户端回答，不访问真实账号。"""
import copy
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app import pixiv_lists as lists
from testkit import needs


class PixivListsTest(unittest.TestCase):
    HOME = 'https://www.pixiv.net/users/12'

    def setUp(self):
        self.profile = {'illusts': {'7': None, '10': None}, 'manga': {'8': None}, 'novels': [], 'pickup': [],
                        'bookmarkCount': {'public': {'illust': 3}, 'private': {'illust': 11}}}
        self.books = {}
        self.bookmarks = {'show': [], 'hide': []}
        self.novel_marks = {'show': [], 'hide': []}
        self.client = Mock(uid='31')
        self.client.get.side_effect = self.get
        self.open = self.enterContext(patch.object(lists, 'PixivClient', side_effect=lambda _: nullcontext(self.client)))

    @staticmethod
    def art(i, **extra):
        return dict(id=str(i), title=f'作品 {i}', url=f'https://i.pximg.net/c/250x250/img/{i}.jpg',
                    createDate='2026-12-24T00:12:00+09:00', pageCount=3, **extra)

    def get(self, path, params=None):
        if path == '/ajax/user/12':
            return {'name': '作者', 'userId': '12'}
        if path == '/ajax/user/12/profile/all':
            return self.profile
        if path == '/ajax/user/12/profile/illusts':
            return {'works': {i: self.art(i, illustType=int(i == '8')) for i in reversed(params['ids[]'])}}
        if path == '/ajax/user/12/profile/novels':
            return {'works': {i: self.books[i] for i in reversed(params['ids[]'])}}
        if path in ('/ajax/user/12/illusts/bookmarks', '/ajax/user/12/novels/bookmarks'):
            marks = self.novel_marks if '/novels/' in path else self.bookmarks
            raw = marks[params['rest']]
            off = params['offset']
            return {'works': raw[off:off + params['limit']], 'total': len(raw)}
        self.fail(f'意外的请求 {path}')

    def source(self, col, tab):
        return next(s for s in col['sources'] if s['key'] == f'pixiv:12:{tab}')

    def test_recognize_profile_tabs_only(self):
        for prefix in ('', '/en', '/zh-cn', '/zh-tw', '/ja'):
            for path, tab in [('', 'works'), ('/illustrations', 'works'), ('/manga', 'works'), ('/artworks', 'works'),
                              ('/bookmarks/artworks', 'bookmarks'), ('/bookmarks/novels', 'novels:bookmarks'),
                              ('/novels', 'novels')]:
                url = f'https://www.pixiv.net{prefix}/users/12{path}/?p=3&lang=en#start'
                self.assertEqual(lists.match(url), {'uid': '12', 'tab': tab})
        self.assertEqual(lists.match('https://pixiv.net/users/12/bookmarks/artworks?rest=hide')['tab'], 'private')
        for url in ('https://www.pixiv.net.evil.example/users/12', 'https://www.pixiv.net@bad.example/users/12',
                    'https://bad.example@www.pixiv.net/users/12', 'https://www.pixiv.net/artworks/12',
                    'https://www.pixiv.net/novel/show.php?id=12', 'https://www.pixiv.net/novel/series/12',
                    'https://www.pixiv.net/users/0', self.HOME + '/following', self.HOME + '/bookmarks/novels/other',
                    self.HOME + 'xx', 'file://www.pixiv.net/users/12', 'https://[invalid'):
            self.assertIsNone(lists.match(url), url)

    def test_primary_and_featured_are_separate(self):
        self.profile['pickup'] = [self.art(7, illustType=0), self.art(8, illustType=1),
                                  self.art(10, type='fanbox'), self.art(7), self.art(40, illustType=2)]
        settings = object()
        col = lists.collection(lists.match(self.HOME), settings)
        self.open.assert_called_once_with(settings)
        self.assertEqual((col['title'], col['kind'], col['platform']), ('作者', 'Pixiv 主页', 'Pixiv'))
        self.assertEqual([e['id'] for e in col['entries']], ['10', '8', '7'])
        self.assertTrue(all(e['image'] and e['thumbnail'].startswith('https://i.pximg.net/') for e in col['entries']))
        self.assertEqual(col['entries'][0]['url'], 'https://www.pixiv.net/artworks/10')
        self.assertEqual(col['posts']['next'], 0)
        self.assertEqual(self.source(col, 'bookmarks')['count'], 0)  # 主页摘要不一定是真实数量
        self.assertFalse(any(s.get('private') for s in col['sources']))
        picked = lists.switch(col, 'pixiv:12:featured')
        self.assertEqual([r['id'] for r in picked], ['7', '8'])
        self.assertEqual(picked[0]['url'], 'https://www.pixiv.net/artworks/7')
        self.assertIn('动图', col['posts']['note'])
        self.assertEqual([r['id'] for r in lists.switch(col, 'pixiv:12:works')], ['10', '8', '7'])
        self.assertFalse(any('bookmarks' in c.args[0] or '/ajax/illust/' in c.args[0]
                             for c in self.client.get.call_args_list))

    def test_no_featured_does_not_invent_a_list_of_recent_works(self):
        col = lists.collection(lists.match(self.HOME))
        self.assertEqual(lists.switch(col, 'pixiv:12:featured'), [])
        self.assertIn('精选', col['posts']['note'])

    def test_featured_links_must_point_at_the_same_pixiv_work(self):
        self.profile['pickup'] = [self.art(10, type='work', contentUrl='https://www.pixiv.net/en/artworks/10'),
                                  self.art(8, type='work', contentUrl='https://example.com/artworks/8'),
                                  self.art(7, type='work', contentUrl='https://www.pixiv.net/artworks/15')]
        col = lists.collection(lists.match(self.HOME + '/featured'))
        self.assertEqual([e['id'] for e in col['entries']], ['10'])

    def test_paging_orders_by_numeric_id_retries_without_advancing_and_exceeds_1000(self):
        self.profile['illusts'] = dict.fromkeys(map(str, range(1, 1028)))
        col = lists.collection(lists.match(self.HOME))
        src = self.source(col, 'works')
        entries, state = list(col['entries']), col['posts']
        self.assertEqual((len(entries), state['total'], state['next']), (48, 1027, 2))
        self.assertNotIn('ids', state)
        snapshot = copy.deepcopy(col)
        self.client.get.side_effect = lists.PixivError('中断')
        with self.assertRaisesRegex(lists.PixivError, '中断'):
            lists.post_page(src, state, {e['url'] for e in entries})
        self.assertEqual(col, snapshot)
        self.client.get.side_effect = self.get
        for _ in range(30):
            if not state['next']:
                break
            page, state = lists.post_page(src, state, {e['url'] for e in entries})
            entries.extend(page)
        self.assertEqual([e['id'] for e in entries], list(map(str, range(1027, 0, -1))))
        self.assertEqual(state['next'], 0)
        self.client.get.reset_mock()
        self.assertEqual(lists.post_page(src, state, set()), ([], state))
        self.client.get.assert_not_called()

    def test_private_requires_same_verified_account_on_open_switch_and_more(self):
        req = lists.match(self.HOME + '/bookmarks/artworks?rest=hide')
        with self.assertRaisesRegex(lists.PixivError, '自己|本人'):
            lists.collection(req)
        self.client.get.assert_not_called()
        other = lists.collection(lists.match(self.HOME))
        with self.assertRaises(lists.PixivError):
            lists.switch(other, 'pixiv:12:private')
        self.client.uid = '12'
        self.bookmarks['hide'] = [self.art(i) for i in range(1, 51)]
        col = lists.collection(req)
        self.assertTrue(col['private'])
        self.assertEqual(col['source'], 'pixiv:12:private')
        self.assertTrue(all(e.get('private') and not e.get('thumbnail') for e in col['entries']))
        src = self.source(col, 'private')
        self.assertNotIn('post_entries', src)
        self.assertNotIn('作品 1', str(col['sources']))
        state = col['posts']
        self.assertEqual(state['next'], 2)
        lists.switch(col, 'pixiv:12:works')
        self.assertFalse(col['private'])
        self.client.get.reset_mock()
        self.client.uid = '999'
        with self.assertRaisesRegex(lists.PixivError, '账号'):
            lists.switch(col, 'pixiv:12:private')
        with self.assertRaisesRegex(lists.PixivError, '账号'):
            lists.post_page(src, state, set())
        self.client.get.assert_not_called()

    def test_public_bookmarks_keep_server_order_and_advance_over_hidden_rows(self):
        self.bookmarks['show'] = ([self.art(100, userId='99'), self.art(100), self.art(99, isMasked=True),
                                   self.art(98, illustType=2), {'id': 'invalid'}, None]
                                  + [self.art(i) for i in range(1, 47)])
        col = lists.collection(lists.match(self.HOME + '/bookmarks/artworks'))
        self.assertEqual(self.source(col, 'bookmarks')['count'], len(self.bookmarks['show']))
        self.assertEqual(col['entries'][0]['id'], '100')
        self.assertEqual(col['posts']['offset'], 48)
        self.assertIn('动图', col['posts']['note'])
        page, state = lists.post_page(self.source(col, 'bookmarks'), col['posts'], {e['url'] for e in col['entries']})
        self.assertEqual([e['id'] for e in page], ['43', '44', '45', '46'])
        self.assertEqual(state['next'], 0)
        for call in self.client.get.call_args_list:
            if 'bookmarks' in call.args[0]:
                self.assertEqual(call.args[1]['rest'], 'show')

    def test_novel_bookmarks_keep_individual_chapters_even_in_the_same_series(self):
        self.novel_marks['show'] = [dict(id=str(n), title=f'章 {n}', userId='99', seriesId='412') for n in range(1, 51)]
        self.novel_marks['show'][2]['isPaid'] = True
        self.novel_marks['show'][3]['isMasked'] = True
        self.novel_marks['hide'] = [dict(id='300', title='不可读')]
        col = lists.collection(lists.match(self.HOME + '/bookmarks/novels'))
        self.assertEqual(col['source'], 'pixiv:12:novels:bookmarks')
        self.assertFalse(col['private'])
        self.assertNotIn('不可读', str(col))
        self.assertEqual([e['title'] for e in col['entries'][:3]], ['章 1', '章 2', '章 5'])
        rows, state = lists.post_page(self.source(col, 'novels:bookmarks'), col['posts'], {r['url'] for r in col['entries']})
        self.assertEqual([e['id'] for e in rows], ['49', '50'])
        self.assertEqual(state['next'], 0)
        self.assertTrue(all(not r['image'] and r['url'].endswith('/novel/show.php?id=' + r['id'])
                            for r in col['entries'] + rows))
        self.assertEqual([c.args[1]['rest'] for c in self.client.get.call_args_list if 'bookmarks' in c.args[0]],
                         ['show', 'show'])

    def test_private_bookmarked_novels_require_current_owner_and_do_not_cache(self):
        private = lists.match(self.HOME + '/bookmarks/novels?rest=hide')
        with self.assertRaisesRegex(lists.PixivError, '自己'):
            lists.collection(private)
        self.client.get.assert_not_called()
        self.client.uid = '12'
        self.novel_marks['hide'] = [dict(id='95', title='临时选择', url='https://i.pximg.net/95.jpg')]
        col = lists.collection(private)
        src = self.source(col, 'novels:private')
        self.assertTrue(col['private'] and col['entries'][0]['private'])
        self.assertNotIn('thumbnail', col['entries'][0])
        self.assertEqual(self.client.get.call_args.args[1]['rest'], 'hide')
        with patch('app.pixiv.verify_login', return_value='12'):
            self.assertEqual(lists.verify_private(src), '12')
        lists.switch(col, 'pixiv:12:private')
        self.assertNotIn('临时选择', str(col))
        self.client.uid = '22'
        self.client.get.reset_mock()
        with self.assertRaises(lists.PixivLoginRequired):
            lists.switch(col, 'pixiv:12:novels:private')
        self.client.get.assert_not_called()

    def test_bookmarks_without_a_total_do_not_loop_on_repeated_rows(self):
        self.bookmarks['show'] = [self.art(i) for i in range(1, 49)]
        col = lists.collection(lists.match(self.HOME + '/bookmarks/artworks'))
        self.client.get.side_effect = lambda *args: {'works': self.bookmarks['show']}
        page, state = lists.post_page(self.source(col, 'bookmarks'), {'next': 2, 'offset': 48},
                                      {r['url'] for r in col['entries']})
        self.assertEqual(page, [])
        self.assertEqual(state['next'], 0)

    def test_explicit_empty_novels_does_not_select_illustrations(self):
        col = lists.collection(lists.match(self.HOME + '/novels'))
        self.assertEqual((col['source'], col['entries']), ('pixiv:12:novels', []))
        self.assertIn('小说', col['posts']['note'])

    def test_bad_rows_do_not_add_an_unrequested_work_or_third_party_thumbnail(self):
        def answer(path, params=None):
            if path.endswith('profile/illusts'):
                return {'works': {'10': dict(self.art(10), url='https://i.pximg.net.invalid.test/cover.jpg'),
                                  '8': self.art(8, userId='99'), '7': self.art(6), '25': self.art(25)}}
            return self.get(path, params)
        self.client.get.side_effect = answer
        col = lists.collection(lists.match(self.HOME))
        self.assertEqual([e['id'] for e in col['entries']], ['10'])
        self.assertFalse(col['entries'][0].get('thumbnail'))

    def test_novel_series_are_selected_once_across_pages(self):
        self.books = {str(i): {'id': str(i), 'title': f'第{i}章', 'seriesId': '13'} for i in range(1, 51)}
        self.books['51'] = {'id': '51', 'title': '单篇'}
        self.profile.update(novels=dict.fromkeys(self.books), novelSeries=[{'id': '13', 'title': '全书', 'publishedContentCount': 50}])
        col = lists.collection(lists.match(self.HOME + '/novels'))
        self.assertEqual(col['source'], 'pixiv:12:novels')
        entries, state = list(col['entries']), col['posts']
        self.assertFalse(any(e['image'] for e in entries))
        while state['next']:
            extra, state = lists.post_page(self.source(col, 'novels'), state, {e['url'] for e in entries})
            entries.extend(extra)
        self.assertCountEqual([e['url'] for e in entries], [
            'https://www.pixiv.net/novel/series/13', 'https://www.pixiv.net/novel/show.php?id=51'])
        self.assertEqual(state['total'], 2)
        self.assertTrue(any('全书' in e['title'] for e in entries))

    def test_only_series_and_partial_or_paid_novels(self):
        self.profile['novelSeries'] = [{'id': str(i), 'title': f'书 {i}'} for i in range(1, 53)]
        col = lists.collection(lists.match(self.HOME + '/novels'))
        self.assertEqual(len(col['entries']), 48)
        page, end = lists.post_page(self.source(col, 'novels'), col['posts'], {e['url'] for e in col['entries']})
        self.assertEqual((len(page), end['total'], end['next']), (4, 52, 0))
        self.books = {'1': {'id': '1', 'series': {'id': '22', 'title': '书 22'}},
                      '2': {'id': '2', 'title': '试看', 'isSample': True},
                      '3': {'id': '3', 'title': '付费', 'isFree': False}}
        self.profile.update(novels=dict.fromkeys(self.books), novelSeries=[{'id': '22', 'title': '书 22'}])
        col = lists.collection(lists.match(self.HOME + '/novels'))
        self.assertEqual([e['url'] for e in col['entries']], ['https://www.pixiv.net/novel/series/22'])

    def test_featured_can_be_paged_and_restricted_works_are_not_advertised(self):
        self.profile['pickup'] = [self.art(i, illustType=0) for i in range(1, 53)]
        self.profile['pickup'] += [self.art(60, illustType=1, restrict=1), self.art(61, illustType=0, isDeleted=True)]
        col = lists.collection(lists.match(self.HOME + '/featured'))
        self.assertEqual(len(col['entries']), 48)
        self.assertEqual(col['posts']['offset'], 48)
        from app import collection
        self.assertIn('精选', collection.summary(col))
        page, end = collection.post_page(self.source(col, 'featured'), col['posts'], {e['url'] for e in col['entries']})
        self.assertEqual([e['id'] for e in page], ['49', '50', '51', '52'])
        self.assertEqual(end['next'], 0)

    def test_desktop_parser_dispatch_and_login_action(self):
        from app import core, explain, pixiv
        settings = SimpleNamespace(codec_preference='compat', show_hdr=False)
        parser = core.Parser(lambda: settings, Mock())
        self.addCleanup(parser.pool.shutdown)
        self.addCleanup(parser.slow.shutdown)
        result, error, expand = Mock(), Mock(), Mock()
        self.enterContext(patch.object(core, 'extract', side_effect=AssertionError('不能回退到视频解析器')))
        self.enterContext(patch.object(core, 'base_options', side_effect=AssertionError('不应走通用解析')))
        self.enterContext(patch.object(core, 'ensure_js_runtime'))
        fresh = self.enterContext(patch.object(core, 'site_cookies_fresh'))
        pixiv_client = self.enterContext(patch.object(pixiv, 'PixivClient', return_value=nullcontext(self.client)))
        resolve = self.enterContext(patch.object(pixiv, 'resolve', return_value={'id': '1', 'title': '作品'}))
        self.enterContext(patch.object(pixiv, 'match', side_effect=lambda url: ('artwork', '1') if '/artworks/' in url else None))
        self.enterContext(patch.object(core, 'login_saved', return_value=False))
        parser._run(self.HOME, result, error, expand)
        self.assertEqual(expand.call_args.args[1]['source'], 'pixiv:12:works')
        page = 'https://www.pixiv.net/artworks/1'
        parser._run(page, result, error, expand)
        self.assertEqual(result.call_args.args[1].title, '作品')
        fresh.assert_called_with(page, parser.log)
        pixiv_client.assert_called_with(settings, should_stop=None)
        resolve.assert_called_with(self.client, ('artwork', '1'))
        error.assert_not_called()
        with patch.object(parser.pool, 'submit', side_effect=lambda cb: cb()):
            for url in (self.HOME, page):
                error.reset_mock()
                self.open.side_effect = pixiv_client.side_effect = pixiv.PixivLoginRequired('请登录 Pixiv')
                parser.submit(url, result, error, expand)
                error.assert_called_once()
                why = error.call_args.args[1]
                self.assertEqual((why.site, why.act), ('pixiv.net', explain.LOGIN))

    @needs('yt_dlp')
    def test_selected_works_reach_gallery_and_novel_resolvers(self):
        from app import core, pixiv
        self.books = {'5': {'id': '5', 'title': '单篇'}, '6': {'id': '6', 'title': '章节', 'seriesId': '3'}}
        self.profile.update(novels=dict.fromkeys(self.books), novelSeries=[{'id': '3', 'title': '小说', 'publishedContentCount': 1}])
        col = lists.collection(lists.match(self.HOME))
        selected = [col['entries'][0], *lists.switch(col, 'pixiv:12:novels')]
        data = {'/ajax/illust/10': self.art(10, illustType=1, userId='12'),
                '/ajax/illust/10/pages': [{'urls': {'original': f'https://i.pximg.net/img-original/img/2026/01/10_p{i}.png'}}
                                          for i in range(3)],
                '/ajax/novel/5': {'id': '5', 'title': '单篇', 'content': '只供读取的单篇正文'},
                '/ajax/novel/series/3': self.profile['novelSeries'][0],
                '/ajax/novel/series/3/content_titles': [{'id': '6'}]}
        self.client.get.side_effect = lambda path, params=None: data[path]
        self.enterContext(patch.object(pixiv, 'PixivClient', return_value=nullcontext(self.client)))
        self.enterContext(patch.object(core, 'site_cookies_fresh'))
        parser = core.Parser(lambda: SimpleNamespace(codec_preference='compat', show_hdr=False), Mock())
        self.addCleanup(parser.pool.shutdown)
        self.addCleanup(parser.slow.shutdown)
        parsed = {}
        for entry in selected:
            parser._run(entry['url'], parsed.__setitem__, lambda _u, why, raw: self.fail(str(why)), None, probe=False)
        gallery = parsed['https://www.pixiv.net/artworks/10']
        self.assertEqual((gallery.platform, gallery.options[0].kind), ('Pixiv', 'gallery'))
        self.assertEqual([row[0] for row in core.gallery_files(gallery.info, pick=[3, 1])], [1, 3])
        novel, series = parsed['https://www.pixiv.net/novel/show.php?id=5'], parsed['https://www.pixiv.net/novel/series/3']
        self.assertEqual((novel.options[0].label, series.options[0].label), ('单篇 TXT', '整本 TXT'))
        self.assertNotIn('只供读取的单篇正文', str(novel.info))

    @needs('PySide6')
    def test_private_parse_no_history_or_disk_thumbnail_and_account_change_clears_results(self):
        from app import explain
        from app.result_card import ResultRow
        from app.results_page import ResultsPage
        self.client.uid = '12'
        self.bookmarks['hide'] = [self.art(45)]
        url = self.HOME + '/bookmarks/artworks?rest=hide'
        col = lists.collection(lists.match(url))
        private = col['entries'][0]
        win = Mock()
        win.rows = {1: ResultRow(1, url), 2: ResultRow(2, private['url']), 3: ResultRow(3, self.HOME),
                    4: ResultRow(4, 'https://example.com')}
        win.rows[3].why = explain.Why('请先登录 Pixiv', act=explain.LOGIN, site='pixiv.net')
        win.rows[3].state = 'error'
        win.rows[2].private_pick = True
        win.rows[2].private_account = '12'
        ResultsPage._on_expanded(win, 1, col)
        ResultsPage._on_parsed(win, 2, SimpleNamespace(info={'thumbnail': 'https://i.pximg.net/image.jpg',
                                                           'vd_pixiv_uid': '12'}))
        win._record_parse.assert_not_called()
        win.thumbs.request.assert_not_called()
        dlg = Mock(col=col)
        win.findChildren.return_value = [dlg]
        win._remove_result.side_effect = win.rows.pop
        ResultsPage.drop_pixiv_results(win, keep_login=True)
        dlg.reject.assert_called_once()
        self.assertEqual(set(win.rows), {3, 4})
        ResultsPage.drop_pixiv_results(win)
        self.assertEqual(set(win.rows), {4})

    @needs('PySide6')
    def test_private_submit_cannot_auto_download_after_account_change(self):
        from app.result_card import ResultRow
        from app.results_page import ResultsPage
        for account, parsed in (('12', '88'), ('12', ''), ('', '12')):
            win = Mock()
            row = ResultRow(1, 'https://www.pixiv.net/artworks/71')
            row.private_pick = row.auto_download = True
            row.private_account = account
            win.rows = {1: row}
            ResultsPage._on_parsed(win, 1, SimpleNamespace(info={'vd_pixiv_uid': parsed}))
            win._remove_result.assert_called_once_with(1)
            win._render_result.assert_not_called()
            win._record_parse.assert_not_called()
            win._download_row.assert_not_called()
            win.thumbs.request.assert_not_called()

    def desktop_parent(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        import shiboken6
        from PySide6.QtWidgets import QApplication, QWidget
        self.qt = QApplication.instance() or QApplication([])
        parent = QWidget()
        self.addCleanup(shiboken6.delete, parent)
        parent.thumbs = Mock()
        parent.thumbs.get.return_value = None
        parent.notify = Mock()
        return parent

    def dialog(self, col, **kw):
        import shiboken6
        from app import collection
        from app.episode_dialog import EpisodeDialog
        parent = self.desktop_parent()
        dlg = EpisodeDialog(col, parent=parent, loader=lists.switch, post_loader=collection.post_page, **kw)
        self.addCleanup(shiboken6.delete, dlg)
        self.addCleanup(dlg.close)
        dlg.show()
        self.wait_dialog(dlg)
        return dlg

    def wait_dialog(self, dlg):
        import time
        limit = time.monotonic() + 5
        while (dlg._loading or dlg._reading) and time.monotonic() < limit:
            self.qt.processEvents()
            time.sleep(.01)
        self.qt.processEvents()
        self.assertFalse(dlg._loading or dlg._reading)

    @needs('PySide6')
    def test_direct_private_close_reopens_only_public_home(self):
        from app.result_card import ResultRow
        from app.results_page import ResultsPage
        self.client.uid = '12'
        self.bookmarks['hide'] = [self.art(145)]
        url = self.HOME + '/bookmarks/artworks?rest=hide'
        col = lists.collection(lists.match(url))
        win = Mock()
        win.rows = {1: ResultRow(1, url)}
        ResultsPage._on_expanded(win, 1, col)
        win._record_parse.assert_not_called()
        dlg = self.dialog(col)
        dlg.search.setText('作品 145')
        dlg._set_all(True)
        dlg.parent().thumbs.request.assert_not_called()
        self.assertEqual(len(dlg._checked()), 1)
        late = dlg._reading = object()
        dlg.reject()
        dlg._on_page(late, ([self.art(146)], {'next': 0}, False), '')
        self.assertFalse(col.get('private'))
        self.assertEqual(col['source'], 'pixiv:12:works')
        self.assertTrue(col['reload'])
        self.assertNotIn('作品 145', str(col))
        self.assertNotIn('作品 146', str(col))
        self.assertFalse(dlg.entries or dlg.picked or dlg.selected or dlg.list.count() or dlg.search.text())
        self.assertFalse(dlg.search.isUndoAvailable() or dlg.posts.text() or dlg.ok.isEnabled())
        self.assertEqual(win.rows[1].url, self.HOME)
        ResultsPage._open_list(win, 1)
        self.assertIsNone(win.rows[1].collection)
        win._start_parse.assert_called_once_with(1)
        win._choose_episodes.assert_not_called()

    @needs('PySide6')
    def test_private_switch_finishing_after_close_cannot_repopulate_the_public_card(self):
        self.client.uid = '12'
        self.bookmarks['hide'] = [self.art(147)]
        col = lists.collection(lists.match(self.HOME))
        dlg = self.dialog(col)
        original = copy.deepcopy(col)
        with patch('app.episode_dialog.threading.Thread') as thread:
            dlg.sources.setCurrentIndex(dlg.sources.findData('pixiv:12:private'))
            dlg.reject()
            thread.call_args.kwargs['target']()
        self.wait_dialog(dlg)
        self.assertEqual(col, original)
        self.assertFalse(dlg.entries or dlg.list.count() or dlg.selected or dlg.picked)
        self.assertNotIn('作品 147', str(col))

    @needs('PySide6')
    def test_leaving_private_hides_rows_before_the_public_request_returns(self):
        self.client.uid = '12'
        self.bookmarks['hide'] = [self.art(149)]
        col = lists.collection(lists.match(self.HOME + '/bookmarks/artworks?rest=hide'))
        dlg = self.dialog(col)
        dlg.search.setText('作品 149')
        dlg._set_all(True)
        with patch('app.episode_dialog.threading.Thread') as thread:
            dlg.sources.setCurrentIndex(dlg.sources.findData('pixiv:12:works'))
            self.assertFalse(dlg.entries or dlg.picked or dlg.list.count() or dlg.search.text())
            self.assertNotIn('作品 149', str(col))
            self.client.get.side_effect = lists.PixivError('暂时无法读取')
            thread.call_args.kwargs['target']()
        self.wait_dialog(dlg)
        self.assertFalse(dlg.isVisible() or dlg.selected or col.get('private'))
        self.assertTrue(col['reload'])
        dlg.parent().notify.assert_called_once_with('暂时无法读取', 'error')

    @needs('PySide6')
    def test_private_close_restores_latest_public_tab_unless_account_changed(self):
        self.client.uid = '12'
        self.bookmarks = {'show': [self.art(72)], 'hide': [self.art(73)]}
        col = lists.collection(lists.match(self.HOME))
        for stale in (False, True):
            lists.switch(col, 'pixiv:12:bookmarks')
            dlg = self.dialog(col)
            dlg.sources.setCurrentIndex(dlg.sources.findData('pixiv:12:private'))
            self.wait_dialog(dlg)
            dlg._set_all(True)
            if stale:
                self.client.uid = '98'
                dlg.sources.setCurrentIndex(dlg.sources.findData('pixiv:12:bookmarks'))
                self.wait_dialog(dlg)
                self.assertTrue(col['reload'])
                self.assertNotIn('作品 72', str(col))
                self.assertNotIn('pixiv:12:private', str(col))
            else:
                dlg.reject()
                self.assertEqual(col['source'], 'pixiv:12:bookmarks')
                self.assertEqual([r['id'] for r in col['entries']], ['72'])
                self.assertFalse(col.get('reload'))
            self.assertFalse(dlg.isVisible() or dlg.list.count() or dlg.selected or dlg.picked)
            self.assertNotIn('作品 73', str(col))
            self.assertFalse(col.get('private'))

    @needs('PySide6')
    def test_private_submit_fresh_verification_lost_login_and_late_completion(self):
        self.client.uid = '12'
        self.bookmarks['hide'] = [self.art(71)]
        settings = object()
        for result in ('77', lists.PixivLoginRequired('未登录'), '12'):
            col = lists.collection(lists.match(self.HOME + '/bookmarks/artworks?rest=hide'))
            dlg = self.dialog(col, pixiv_settings=settings)
            dlg._set_all(True)
            dlg.auto.setChecked(True)
            with patch('app.pixiv.verify_login', side_effect=[result]) as verify:
                with patch('app.episode_dialog.threading.Thread') as thread:
                    dlg.ok.click()
                    self.assertFalse(dlg.ok.isEnabled() or dlg.selected)
                    self.assertTrue(dlg.isVisible())
                    if result == '12':
                        dlg.reject()       # 还没核对完时按了取消。之后即使旧请求成功也不提交。
                    thread.call_args.kwargs['target']()
                self.wait_dialog(dlg)
                verify.assert_called_once_with(self.client.ydl)
                self.open.assert_called_with(settings)
            self.assertFalse(dlg.selected or dlg.auto_download or dlg.isVisible())
            self.assertNotIn('作品 71', str(col))
            self.assertTrue(col['reload'])

    @needs('PySide6')
    def test_real_modal_passes_only_verified_private_links_to_the_queue(self):
        from PySide6.QtCore import QTimer
        from app.episode_dialog import EpisodeDialog
        from app.results_page import ResultsPage
        self.client.uid = '12'
        self.bookmarks['hide'] = [self.art(81), self.art(82)]
        col = lists.collection(lists.match(self.HOME + '/bookmarks/artworks?rest=hide'))
        parent = self.desktop_parent()
        parent.rows, parent.settings = {}, object()
        parent._submit_urls = Mock(return_value=1)

        def choose():
            dlg = parent.findChild(EpisodeDialog)
            dlg._toggle(dlg.list.item(1))
            dlg.ok.click()

        timer = QTimer(parent)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: parent.findChild(EpisodeDialog).reject())
        timer.start(5000)
        QTimer.singleShot(0, parent, choose)
        with patch('app.pixiv.verify_login', return_value='12'):
            ResultsPage._choose_episodes(parent, col)
        timer.stop()
        chosen = 'https://www.pixiv.net/artworks/82'
        parent._submit_urls.assert_called_once_with([chosen], auto_download=False, from_collection=True,
                                                   private_urls={chosen: '12'}, playlets={})
        self.open.assert_called_with(parent.settings)
        self.assertFalse(col['private'] or col['entries'])
        self.assertNotIn('作品 82', str(col))

    @needs('PySide6')
    def test_switching_private_lists_discards_selection_search_and_auto_download(self):
        self.client.uid = '12'
        self.bookmarks['hide'] = [self.art(61)]
        self.novel_marks['hide'] = [dict(id='61', title='临时章节', seriesId='93')]
        col = lists.collection(lists.match(self.HOME + '/bookmarks/artworks?rest=hide'))
        dlg = self.dialog(col)
        dlg._toggle(dlg.list.item(0))
        dlg.auto.setChecked(True)
        dlg.search.setText('作品')
        dlg.sources.setCurrentIndex(dlg.sources.findData('pixiv:12:novels:private'))
        self.wait_dialog(dlg)
        self.assertEqual(dlg._checked(), [])
        self.assertEqual(dlg.search.text(), '')
        self.assertFalse(dlg.auto.isChecked())
        self.assertEqual(dlg.entries[0]['title'], '临时章节')
        self.assertNotIn('作品 61', str(col))
        dlg._toggle(dlg.list.item(0))
        with patch('app.pixiv.verify_login', return_value='12'):
            dlg.ok.click()
            self.wait_dialog(dlg)
        self.assertEqual(dlg.selected, [{'id': '61', 'url': 'https://www.pixiv.net/novel/show.php?id=61',
                                         'private': True, 'private_account': '12'}])
        self.assertNotIn('临时章节', str(col))

    @needs('PySide6')
    def test_desktop_select_across_tabs_preserve_page_and_drop_private(self):
        from PySide6.QtCore import Qt

        self.client.uid = '12'
        self.profile['illusts'] = dict.fromkeys(map(str, range(1, 55)))
        self.profile['pickup'] = [self.art(54, illustType=0)]
        self.bookmarks['hide'] = [self.art(i) for i in range(61, 112)]
        col = lists.collection(lists.match(self.HOME))
        dlg = self.dialog(col)
        dlg.parent().thumbs.request.assert_any_call(col['entries'][0]['thumbnail'], 'https://www.pixiv.net/')
        self.assertTrue(dlg.more.isVisible())
        self.assertNotIn('视频', dlg.auto.toolTip())
        dlg._toggle(dlg.list.item(0))
        dlg.more.click()
        self.wait_dialog(dlg)
        self.assertEqual(len(dlg.entries), 54)
        dlg.search.setText('看不到')
        dlg.sources.setCurrentIndex(dlg.sources.findData('pixiv:12:featured'))
        self.wait_dialog(dlg)
        self.assertFalse(dlg.list.item(0).isHidden())
        self.assertEqual(dlg.list.item(0).checkState(), Qt.Checked)
        dlg.sources.setCurrentIndex(dlg.sources.findData('pixiv:12:works'))
        self.wait_dialog(dlg)
        self.assertEqual(len(dlg.entries), 54)
        self.assertFalse(dlg.more.isVisible())
        dlg.sources.setCurrentIndex(dlg.sources.findData('pixiv:12:private'))
        self.assertFalse(dlg.ok.isEnabled())
        self.wait_dialog(dlg)
        self.assertFalse(dlg.auto.isChecked())
        self.assertEqual(dlg._checked(), [])
        dlg.more.click()
        self.wait_dialog(dlg)
        self.assertEqual(len(dlg.entries), 51)
        self.assertNotIn('post_entries', self.source(col, 'private'))
        dlg._toggle(dlg.list.item(0))
        self.assertEqual([r['id'] for r in dlg._checked()], ['61'])
        dlg.search.setText('作品 61')
        dlg.sources.setCurrentIndex(dlg.sources.findData('pixiv:12:works'))
        self.assertFalse(dlg.ok.isEnabled())
        self.wait_dialog(dlg)
        dlg.search.undo()
        self.assertEqual(dlg.search.text(), '')
        self.assertTrue(dlg.auto.isChecked())
        self.assertEqual(dlg._checked(), [])
        self.assertNotIn('作品 61', str(col))
        dlg.sources.setCurrentIndex(dlg.sources.findData('pixiv:12:private'))
        self.wait_dialog(dlg)
        dlg._toggle(dlg.list.item(0))
        with patch('app.pixiv.verify_login', return_value='12') as verify:
            dlg._accept()
            self.wait_dialog(dlg)
            verify.assert_called_once_with(self.client.ydl)
        self.assertEqual(dlg.selected, [{'id': '61', 'url': 'https://www.pixiv.net/artworks/61',
                                         'private': True, 'private_account': '12'}])
        self.assertFalse(dlg.auto_download)
        self.assertNotIn('作品 61', str(col))

        # 直接打开自己的私密收藏，翻页时发现账号已换：清空屏幕和选择，下次必须重新读取主页。
        col = lists.collection(lists.match(self.HOME + '/bookmarks/artworks?rest=hide'))
        dlg = self.dialog(col)
        self.assertFalse(dlg.auto.isChecked())
        dlg._toggle(dlg.list.item(0))
        self.client.uid = '77'
        dlg.more.click()
        self.wait_dialog(dlg)
        self.assertFalse(dlg.isVisible())
        self.assertTrue(col['reload'])
        self.assertEqual(dlg._checked(), [])
        self.assertNotIn('作品 61', str(col))
