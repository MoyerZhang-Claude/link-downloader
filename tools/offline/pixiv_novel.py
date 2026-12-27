"""Pixiv 小说下载只用合成响应，不读取本机登录或请求网站。"""
import io
import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from app import core, pixiv, pixiv_novel
from app.pixiv import PixivError, PixivLoginRequired, PixivUnavailable
from testkit import needs
from . import _TMP
from .support import core_settings


class _Reader:
    uid = '567'

    def __init__(self, ids=('30', '11', '28')):
        self.calls = []
        self.logins = 0
        self.series = {'id': '30', 'title': '山间\n来信', 'userName': '小林', 'userId': '87',
                       'publishedContentCount': len(ids), 'isConcluded': False,
                       'caption': '<p>散记<br />四季</p><p>茶 &amp; 风</p>', 'firstNovelId': ids[0], 'latestNovelId': ids[-1],
                       'tags': ['四季', '原创', '四季', '']}
        self.titles = [{'id': n, 'title': f'卷{i}', 'available': True} for i, n in enumerate(ids, 1)]
        self.pages = {}
        self.books = {n: {'id': n, 'title': f'卷{i}', 'userId': '87', 'userName': '小林',
                          'content': f'本章正文{n}', 'description': '单篇：茶 &amp; 风',
                          'tags': {'tags': [{'tag': '随笔', 'locked': False}, {'tag': '茶'}, {'tag': '茶'}]},
                          'restrict': 0, 'coverUrl': 'https://i.pximg.net/novel-cover/sample.jpg',
                          'seriesNavData': {'seriesId': 30, 'title': '山间来信', 'order': i},
                          'bookmarkData': {'id': '私人收藏编号'}}
                      for i, n in enumerate(ids, 1)}

    def lock(self, *numbers):
        """网站对看不了的章节的真实写法：目录和前后章的导航照样列出来，只是没有标题，打开是 404。"""
        gone = {'title': '-----', 'available': False}
        for n in numbers:
            self.titles[n - 1].update(gone)
            self.books.pop(self.titles[n - 1]['id'], None)
        for i, row in enumerate(self.titles):
            if row['id'] in self.books:
                nav = self.books[row['id']]['seriesNavData']
                for key, at in (('prev', i - 1), ('next', i + 1)):
                    nav[key] = dict(self.titles[at], order=at + 1) if 0 <= at < len(self.titles) else None

    def check_login(self):
        self.logins += 1

    def get(self, path, params=None):
        self.calls.append(path)
        if path == '/ajax/novel/series/30':
            return dict(self.series)            # 每问一次都是新的一份，后来改了不会影响已经拿到的
        if path == '/ajax/novel/series/30/content_titles':
            return [dict(row) for row in self.titles]
        if path == '/ajax/novel/series_content/30':
            assert params['order_by'] == 'asc' and 0 < params['limit'] <= 30
            return self.pages[params['last_order']]
        if path.startswith('/ajax/novel/') and path.split('/')[-1] in self.books:
            return self.books[path.split('/')[-1]]
        if path.split('/')[-1] in {row['id'] for row in self.titles}:
            raise PixivUnavailable('当前账号无法查看，作品可能已删除或限制访问')
        raise AssertionError(path)


class PixivNovelTest(unittest.TestCase):
    def test_match(self):
        for url in ['https://www.pixiv.net/novel/show.php?id=123#2', 'https://m.pixiv.net/novel/show.php?id=123',
                    'https://pixiv.net/en/novel/show.php?utm_source=x&id=123&lang=en']:
            self.assertEqual(('novel', '123'), pixiv_novel.match(url))
            self.assertEqual(('novel', '123'), pixiv.match(url))
        self.assertEqual(('series', '38'), pixiv_novel.match('https://www.pixiv.net/novel/series/38/?p=2'))
        for url in ['https://www.pixiv.net/artworks/1', 'https://www.pixiv.net/users/1/novels',
                    'https://pixiv.net.example/novel/show.php?id=7', 'https://evil@pixiv.net/novel/show.php?id=7',
                    'https://www.pixiv.net/novel/show.php?id=1&id=2', 'https://www.pixiv.net/novel/series/0',
                    'https://www.pixiv.net/novel/series/2/edit', 'https://www.pixiv.net/novel/series/1/series/2',
                    'https://www.pixiv.net/novel/show.php?id=一']:
            self.assertIsNone(pixiv_novel.match(url), url)

    def test_standalone_and_markup(self):
        c = _Reader()
        b = c.books['30']
        b.pop('seriesNavData')
        b['title'] = '标题\r\n分行'
        b['pageCount'] = 2
        b['content'] = ('[chapter:春日]\r\n　　原样 <x> & text。\n[[rb:茶 > ちゃ]] [b:浓] [i:淡] '
                        '[[emphasismark:清 > ﹅]]\n[jump:2][newpage]第二页\n[[jumpuri:资料 > https://example.org/a?x=2]]'
                        '\n[pixivimage:321-2][uploadedimage:88]\n[未知:照留]')
        info = pixiv_novel.resolve(c, ('novel', '30'))
        self.assertEqual('PixivNovel', info['extractor_key'])
        self.assertEqual('单篇：茶 & 风', info['description'])
        self.assertEqual(['随笔', '茶'], info['tags'])
        self.assertNotIn('\n', info['title'])
        self.assertNotIn('series_id', info['vd_novel'])
        self.assertNotIn('原样', json.dumps(info, ensure_ascii=False))
        file = io.BytesIO()
        progress = []
        pixiv_novel.write_txt(c, info, file, progress=lambda i, n: progress.append((i, n)))
        txt = file.getvalue().decode('utf-8')
        self.assertEqual([(1, 1)], progress)
        self.assertIn('标签：随笔、茶', txt)
        self.assertIn('单篇：茶 & 风', txt)
        self.assertLess(txt.index('简介'), txt.index('春日'))
        for phrase in ('春日', '　　原样 <x> & text。', '茶（ちゃ） 浓 淡 清', '第 2 页', '第二页', '资料',
                       'https://example.org/a?x=2', 'artworks/321', '88', '[未知:照留]'):
            self.assertIn(phrase, txt)
        for tag in ('[chapter:', '[newpage]', '[[rb:', '[[jumpuri:', '[b:', '[i:', '[[emphasismark:', '\r'):
            self.assertNotIn(tag, txt)

    def test_single_in_series_stays_single(self):
        c = _Reader()
        info = pixiv_novel.resolve(c, ('novel', '30'))
        self.assertEqual('30', info['vd_novel']['series_id'])
        self.assertEqual(1, info['vd_novel']['count'])
        self.assertEqual(['随笔', '茶'], info['tags'])
        self.assertEqual('单篇：茶 & 风', info['description'])
        self.assertNotIn('私人收藏编号', json.dumps(info, ensure_ascii=False))
        file = io.BytesIO()
        pixiv_novel.write_txt(c, info, file)
        txt = file.getvalue().decode()
        self.assertEqual(1, txt.count('本章正文'))
        self.assertIn('所属系列：山间来信', txt)
        self.assertIn('标签：随笔、茶', txt)
        self.assertIn('单篇：茶 & 风', txt)
        self.assertNotIn('四季', txt)
        self.assertEqual({'/ajax/novel/30'}, set(c.calls))
        self.assertNotEqual(info['id'], pixiv_novel.resolve(c, ('series', '30'))['id'])

    def test_single_notes_privacy(self):
        c = _Reader()
        c.series['caption'] = ''
        c.books['30']['description'] = ('序言<br>见<a href="https://example.org/private">链接</a>'
                                        '<script>未显示的信息</script>')
        info = pixiv_novel.resolve(c, ('novel', '30'))
        self.assertEqual('序言\n见链接', info['description'])
        self.assertEqual(['随笔', '茶'], info['tags'])
        c.series.update(isMasked=True, caption='不可见简介', tags=['不可见标签'])
        info = pixiv_novel.resolve(c, ('novel', '30'))
        self.assertEqual(['随笔', '茶'], info['tags'])
        file = io.BytesIO()
        pixiv_novel.write_txt(c, info, file)
        self.assertNotIn('不可见', file.getvalue().decode())
        self.assertNotIn('未显示的信息', file.getvalue().decode())
        self.assertNotIn('example.org', file.getvalue().decode())

    def test_empty_series_description_does_not_use_chapter_notes(self):
        c = _Reader(('98', '75', '85', '44', '11', '72'))
        c.series.update(caption='', description='这不是系列简介')
        info = pixiv_novel.resolve(c, ('series', '30'))
        self.assertEqual('', info['description'])
        file = io.BytesIO()
        pixiv_novel.write_txt(c, info, file)
        txt = file.getvalue().decode()
        self.assertIn('标签：四季、原创', txt)
        self.assertNotIn('简介', txt)
        self.assertNotIn('单篇：', txt)
        self.assertEqual(6, txt.count('本章正文'))

    def test_series_order_uses_directory_not_chapter_numbers_or_navigation_direction(self):
        c = _Reader()
        # 目录可倒序。单篇导航可能按相反方向命名，章节序号也可能不连续。
        c.titles.reverse()
        c.books['30']['seriesNavData'].update(order=0, prev={'id': 11, 'available': True})
        c.books['11']['seriesNavData'].update(order='50', prev={'id': 28}, next={'id': 30})
        c.books['28']['seriesNavData'].update(order=8, next={'id': '11'})
        info = pixiv_novel.resolve(c, ('series', '30'))
        file = io.BytesIO()
        pixiv_novel.write_txt(c, info, file)
        txt = file.getvalue().decode()
        self.assertLess(txt.index('本章正文30'), txt.index('本章正文11'))
        self.assertLess(txt.index('本章正文11'), txt.index('本章正文28'))

    def test_series_order_and_progress(self):
        c = _Reader()
        for i, row in enumerate(c.titles, 1):
            row['order'] = i
        c.titles.reverse()
        info = pixiv_novel.resolve(c, ('series', '30'))
        self.assertEqual(3, info['vd_novel']['count'])
        self.assertEqual(['四季', '原创'], info['tags'])
        self.assertNotIn('本章正文', json.dumps(info, ensure_ascii=False))
        self.assertFalse(any(f'/ajax/novel/{n}' in c.calls for n in c.books))
        file = io.BytesIO()
        progress = []
        pixiv_novel.write_txt(c, info, file, progress=lambda i, n: progress.append((i, n)))
        txt = file.getvalue().decode()
        self.assertIn('小林', txt)
        self.assertEqual(1, txt.count('标签：四季、原创'))
        self.assertEqual(1, txt.count('散记\n四季\n茶 & 风'))
        self.assertNotIn('<br', txt)
        self.assertLess(txt.index('作者'), txt.index('标签'))
        self.assertLess(txt.index('简介'), txt.index('第 1 章'))
        self.assertEqual(3, txt.count('本章正文'))
        self.assertLess(txt.index('本章正文30'), txt.index('本章正文11'))
        self.assertLess(txt.index('本章正文11'), txt.index('本章正文28'))
        self.assertEqual([(1, 3), (2, 3), (3, 3)], progress)

    def test_long_series_uses_project_entry_and_includes_last_chapter(self):
        c = _Reader([str(8000 - i) for i in range(1001)])
        info = pixiv.resolve(c, pixiv.match('https://www.pixiv.net/novel/series/30'))
        self.assertEqual(c.uid, info['vd_pixiv_uid'])
        self.assertEqual(1001, info['vd_novel']['count'])
        self.assertNotIn('本章正文', json.dumps(info, ensure_ascii=False))
        file = io.BytesIO()
        pixiv_novel.write_txt(c, info, file)
        txt = file.getvalue().decode()
        self.assertEqual(1001, txt.count('本章正文'))
        self.assertTrue(txt.rstrip().endswith('本章正文7000'))

    def test_paged_when_light_directory_is_short(self):
        ids = [str(200 - i) for i in range(35)]
        c = _Reader(ids)
        c.titles = c.titles[:10]
        for start in (0, 30):
            rows = [{'id': n, 'series': {'contentOrder': i + 1}} for i, n in enumerate(ids[start:start+30], start)]
            c.pages[start] = {'page': {'seriesContents': rows}}
        info = pixiv_novel.resolve(c, ('series', '30'))
        file = io.BytesIO()
        pixiv_novel.write_txt(c, info, file)
        self.assertEqual(35, file.getvalue().decode().count('本章正文'))
        # 分页接口里锁着的章节只有编号和看不了的原因。有的标记放在缩略信息里
        for row, kind in ((c.pages[0]['page']['seriesContents'][20], 2), (c.pages[30]['page']['seriesContents'][0], 3)):
            row['series']['viewableType'] = kind
        c.pages[30]['thumbnails'] = {'novel': [{'id': ids[-1], 'isMasked': True}]}
        info = pixiv_novel.resolve(c, ('series', '30'))
        self.assertEqual((32, 35), (info['vd_novel']['count'], info['vd_novel']['total']))
        self.assertEqual([21, 31, 35], pixiv_novel.write_txt(c, info, io.BytesIO()))
        c.pages[30]['thumbnails'] = {'novel': {'id': ids[-1], 'isMasked': True}}
        with self.assertRaises(PixivError):
            pixiv_novel.resolve(c, ('series', '30'))
        c.pages[30] = c.pages[0]
        with self.assertRaises(PixivError):
            pixiv_novel.resolve(c, ('series', '30'))

    def test_restricted_titles_are_not_fetched(self):
        for bad in ({'available': False}, {'isMasked': True}, {'isPaid': True}):
            with self.subTest(bad=bad):
                c = _Reader()
                c.titles[1].update(bad)
                info = pixiv_novel.resolve(c, ('series', '30'))
                self.assertEqual((2, 3), (info['vd_novel']['count'], info['vd_novel']['total']))
                self.assertEqual([2], pixiv_novel.write_txt(c, info, io.BytesIO()))
                self.assertNotIn('/ajax/novel/11', c.calls)
        for bad in ({'id': '30'}, {'id': ''}):
            with self.subTest(bad=bad), self.assertRaises(PixivError):
                c = _Reader()
                c.titles[1].update(bad)
                pixiv_novel.resolve(c, ('series', '30'))

    def test_locked_chapters_are_skipped_and_named(self):
        c = _Reader([str(n) for n in range(41, 51)])
        c.lock(5, 6, 8, 9, 10)
        info = pixiv_novel.resolve(c, ('series', '30'))
        self.assertEqual((5, 10), (info['vd_novel']['count'], info['vd_novel']['total']))
        self.assertEqual('小说系列 · 能看 5 章，共 10 章 · 连载中', core.novel_summary(info))
        self.assertIn('5 章当前账号看不了', core.preview_note(info))
        option, = core.build_options(info)
        self.assertEqual(('能看的 5 章 TXT', 'TXT · 5 章（共 10 章）'), (option.label, option.tag))
        file, progress = io.BytesIO(), []
        skipped = pixiv_novel.write_txt(c, info, file, progress=lambda i, n: progress.append((i, n)))
        self.assertEqual([5, 6, 8, 9, 10], skipped)
        self.assertEqual('第 5～6、8～10 章当前账号看不了，已跳过', pixiv_novel.skip_note(skipped))
        self.assertEqual([(i, 5) for i in range(1, 6)], progress)
        head, _, body = file.getvalue().decode().partition('series/30\n')
        self.assertIn('共 10 章，当前账号看不了的没有保存', head)
        self.assertEqual(5, body.count('本章正文'))
        marks = [body.index(s) for s in ('第 4 章  卷4', '第 5～6 章  当前账号看不了', '第 7 章  卷7', '第 8～10 章  当前账号看不了')]
        self.assertEqual(sorted(marks), marks)
        self.assertNotIn('-----', body)
        # 目录已经写明看不了的，一章也不去打开
        self.assertFalse({f'/ajax/novel/{n}' for n in (45, 46, 48, 49, 50)} & set(c.calls))
        self.assertEqual(0, c.logins)

    def test_whole_series_without_locked_chapters_says_nothing_extra(self):
        c = _Reader()
        info = pixiv_novel.resolve(c, ('series', '30'))
        self.assertEqual('小说系列 · 3 章 · 连载中', core.novel_summary(info))
        self.assertEqual('', core.preview_note(info))
        self.assertEqual('整本 TXT', core.build_options(info)[0].label)
        file = io.BytesIO()
        self.assertEqual([], pixiv_novel.write_txt(c, info, file))
        self.assertIn('共 3 章\n', file.getvalue().decode())
        self.assertNotIn('看不了', file.getvalue().decode())

    def test_private_chapters_are_listed_but_not_counted(self):
        # 照真实系列的样子：作者藏起来的 8 章还在目录里，总数却只写 2，「第一章」记的是目录里的第 9 行
        for turned in (False, True):
            with self.subTest(turned=turned):
                c = _Reader([str(n) for n in range(61, 71)])
                c.lock(*range(1, 9))
                c.series.update(publishedContentCount=2, total=2, firstNovelId='69')
                if turned:
                    c.titles.reverse()
                info = pixiv_novel.resolve(c, ('series', '30'))
                self.assertEqual((2, 10), (info['vd_novel']['count'], info['vd_novel']['total']))
                file = io.BytesIO()
                self.assertEqual(list(range(1, 9)), pixiv_novel.write_txt(c, info, file))
                txt = file.getvalue().decode()
                self.assertLess(txt.index('第 1～8 章  当前账号看不了'), txt.index('第 9 章  卷9'))
                self.assertLess(txt.index('第 9 章  卷9'), txt.index('第 10 章  卷10'))

    def test_count_must_still_match_what_can_be_read(self):
        # 能看的比总数还多、第一章不在该在的位置：目录本身不对，不能当成有几章锁着
        for change in ({'publishedContentCount': 1}, {'firstNovelId': '11'}, {'firstNovelId': '99'}, {'latestNovelId': '99'}):
            with self.subTest(change=change):
                c = _Reader(('30', '11', '28', '45'))
                c.lock(4)
                c.series.update(change)
                with self.assertRaises(PixivError) as caught:
                    pixiv_novel.resolve(c, ('series', '30'))
                self.assertNotIsInstance(caught.exception, PixivUnavailable)

    def test_fully_locked_series_says_why(self):
        c = _Reader()
        c.lock(1, 2, 3)
        with self.assertRaisesRegex(PixivUnavailable, '3 章.*一章也看不了'):
            pixiv_novel.resolve(c, ('series', '30'))
        self.assertEqual(2, len(c.calls))

    def test_chapter_closed_after_the_directory_was_read(self):
        # 目录写着能看、打开却看不了：核对登录还在，再读一次，还是不行才跳过
        for bad in (None, {'isUnlisted': True}, {'isMasked': True}, {'isUnavailable': True}, {'isVisible': False},
                    {'restrict': 1}, {'isPaid': True}, {'isFree': False}, {'title': '-----'}, {'isPreview': True},
                    {'available': False}, {'content': ''}, {'content': None}):
            with self.subTest(bad=bad):
                c = _Reader()
                info = pixiv_novel.resolve(c, ('series', '30'))
                if bad:
                    c.books['11'].update(bad)
                else:
                    c.books.pop('11')
                file, progress = io.BytesIO(), []
                self.assertEqual([2], pixiv_novel.write_txt(c, info, file, progress=lambda i, n: progress.append((i, n))))
                self.assertEqual((1, 2), (c.logins, c.calls.count('/ajax/novel/11')))
                txt = file.getvalue().decode()
                self.assertNotIn('本章正文11', txt)
                self.assertIn('共 3 章\n', txt)           # 开头先写，那时还不知道会少哪几章，不能写成只少目录里标着的
                self.assertLess(txt.index('本章正文30'), txt.index('第 2 章  当前账号看不了'))
                self.assertLess(txt.index('第 2 章  当前账号看不了'), txt.index('本章正文28'))
                self.assertEqual((2, 2), progress[-1])

    def test_locks_changed_while_queued(self):
        # 解析以后作者又锁了一章、放开了一章：按现在能看的下，不用重新解析
        c = _Reader(('30', '11', '28', '45'))
        book = dict(c.books['45'])
        c.lock(4)
        info = pixiv_novel.resolve(c, ('series', '30'))
        self.assertEqual((3, 4), (info['vd_novel']['count'], info['vd_novel']['total']))
        c.lock(2)
        file = io.BytesIO()
        self.assertEqual([2, 4], pixiv_novel.write_txt(c, info, file))
        self.assertIn('共 4 章，当前账号看不了的没有保存', file.getvalue().decode())
        self.assertNotIn('/ajax/novel/11', c.calls)
        c.books['45'] = book
        c.titles[3].update(title='卷4', available=True)
        self.assertEqual([2], pixiv_novel.write_txt(c, info, io.BytesIO()))

    def test_refusal_that_goes_away_is_not_a_skip(self):
        c = _Reader()
        info = pixiv_novel.resolve(c, ('series', '30'))
        book = c.books.pop('11')
        c.check_login = lambda: c.books.setdefault('11', book)
        file = io.BytesIO()
        self.assertEqual([], pixiv_novel.write_txt(c, info, file))
        self.assertEqual(3, file.getvalue().decode().count('本章正文'))

    def test_other_failures_are_never_reported_as_locked(self):
        # 登录失效、被网站拦下、断网都不是「看不了」：照旧整本停下，不能少几章还说下好了
        for where, error in (('login', PixivLoginRequired('登录状态已改变')), ('login', PixivError('网站拒绝了访问')),
                             ('chapter', PixivError('未能连接 Pixiv')), ('directory', PixivError('未能连接 Pixiv'))):
            with self.subTest(where=where, error=error):
                c = _Reader()
                info = pixiv_novel.resolve(c, ('series', '30'))
                if where == 'login':
                    c.books.pop('11')
                    c.check_login = mock.Mock(side_effect=error)
                else:
                    path = '/ajax/novel/11' if where == 'chapter' else '/ajax/novel/series/30/content_titles'
                    get = c.get
                    c.get = lambda p, params=None: (_ for _ in ()).throw(error) if p == path else get(p, params)
                with self.assertRaises(type(error)):
                    pixiv_novel.write_txt(c, info, io.BytesIO())
                self.assertNotIn('/ajax/novel/28', c.calls)

    def test_nothing_left_to_save_is_a_failure(self):
        c = _Reader()
        info = pixiv_novel.resolve(c, ('series', '30'))
        c.books.clear()
        with self.assertRaisesRegex(PixivUnavailable, '一章也看不了'):
            pixiv_novel.write_txt(c, info, io.BytesIO())

    def test_long_skip_note_is_shortened(self):
        self.assertEqual('', pixiv_novel.skip_note([]))
        self.assertEqual('第 1、3、5、7、9 章等 7 章当前账号看不了，已跳过', pixiv_novel.skip_note([1, 3, 5, 7, 9, 11, 13]))

    def test_recheck_access_and_identity(self):
        for bad in ({'id': '55'}, {'pageCount': 3},
                    {'userId': '88'}, {'seriesNavData': {'seriesId': 30, 'order': 2, 'next': {'id': '99'}}},
                    {'seriesNavData': {'seriesId': 30, 'isMasked': True}},
                    {'seriesNavData': {'seriesId': 30, 'order': 2, 'prev': {'id': '11', 'available': False}}},
                    {'seriesNavData': {'seriesId': 31}}, {'seriesNavData': {'seriesId': 30, 'prev': {'id': '11'}}}):
            with self.subTest(bad=bad):
                c = _Reader()
                info = pixiv_novel.resolve(c, ('series', '30'))
                c.books['11'].update(bad)
                file = io.BytesIO()
                with self.assertRaises(PixivError):
                    pixiv_novel.write_txt(c, info, file)
                self.assertNotIn('本章正文11', file.getvalue().decode())
                self.assertNotIn('/ajax/novel/28', c.calls)

    def test_locked_neighbour_missing_from_the_directory(self):
        # 分页接口不列作者藏起来的章节，前后章的导航里却有
        c = _Reader()
        c.books['11']['seriesNavData']['prev'] = {'id': '77', 'title': '-----', 'available': False}
        info = pixiv_novel.resolve(c, ('series', '30'))
        self.assertEqual([], pixiv_novel.write_txt(c, info, io.BytesIO()))

    def test_cancel_and_changed_series(self):
        c = _Reader()
        info = pixiv_novel.resolve(c, ('series', '30'))
        done = []
        with self.assertRaises(InterruptedError):
            pixiv_novel.write_txt(c, info, io.BytesIO(), progress=lambda i, n: done.append(i), should_stop=lambda: bool(done))
        self.assertEqual([1], done)
        self.assertNotIn('/ajax/novel/11', c.calls)
        c.series.update(publishedContentCount=2, latestNovelId='11')
        c.titles.pop()
        with self.assertRaises(PixivError):
            pixiv_novel.write_txt(c, info, io.BytesIO())

    def test_series_changes_while_reading(self):
        c = _Reader()
        info = pixiv_novel.resolve(c, ('series', '30'))
        done = []

        def changed(i, n):
            done.append(i)
            if i == 2:
                c.titles[1]['id'] = '22'

        with self.assertRaises(PixivError):
            pixiv_novel.write_txt(c, info, io.BytesIO(), progress=changed)
        self.assertEqual([1, 2], done)

    def test_chapter_opened_while_reading(self):
        # 作者设成私密的不算进总数。读到一半又公开了，目录和总数都多一章：前面读到的照样交付，这一章仍然写明没有保存
        c = _Reader(('30', '11', '28', '45'))
        c.lock(2)
        c.series.update(publishedContentCount=3, total=3)
        info = pixiv_novel.resolve(c, ('series', '30'))

        def opened(i, n):
            if i == 2:
                c.titles[1].update(title='卷2', available=True)
                c.series.update(publishedContentCount=4, total=4)

        file = io.BytesIO()
        self.assertEqual([2], pixiv_novel.write_txt(c, info, file, progress=opened))
        self.assertEqual(3, file.getvalue().decode().count('本章正文'))

    def test_restricted_catalog_does_not_retry_another_route(self):
        c = _Reader()
        original = c.get

        def restricted(path, params=None):
            if path.endswith('/content_titles'):
                raise PixivError('登录已过期')
            return original(path, params)

        c.get = restricted
        with self.assertRaisesRegex(PixivError, '登录已过期'):
            pixiv_novel.resolve(c, ('series', '30'))
        self.assertEqual(['/ajax/novel/series/30'], c.calls)

    def test_short_write_never_reports_success(self):
        class ShortWrite(io.BytesIO):
            def write(self, data):
                return super().write(data[:-1])

        c = _Reader()
        info = pixiv_novel.resolve(c, ('novel', '30'))
        done = []
        with self.assertRaises(OSError):
            pixiv_novel.write_txt(c, info, ShortWrite(), progress=lambda i, n: done.append(i))
        self.assertFalse(done)

    def test_lost_login_and_tampered_task(self):
        c = _Reader()
        info = pixiv_novel.resolve(c, ('novel', '30'))
        c.calls.clear()
        c.uid = ''
        with self.assertRaises(PixivLoginRequired):
            pixiv_novel.write_txt(c, info, io.BytesIO())
        c.uid = '567'
        info['vd_pixiv_uid'] = '568'
        with self.assertRaises(PixivLoginRequired):
            pixiv_novel.write_txt(c, info, io.BytesIO())
        info['vd_pixiv_uid'] = c.uid
        info['vd_novel']['id'] = '../123'
        with self.assertRaises(PixivError):
            pixiv_novel.write_txt(c, info, io.BytesIO())
        self.assertFalse(c.calls)

    def test_expired_login_between_chapters_keeps_login_prompt(self):
        c = _Reader()
        info = pixiv_novel.resolve(c, ('series', '30'))
        original = c.get

        def expires(path, params=None):
            if path == '/ajax/novel/11':
                raise PixivLoginRequired('登录状态已改变')
            return original(path, params)

        c.get = expires
        with self.assertRaises(PixivLoginRequired):
            pixiv_novel.write_txt(c, info, io.BytesIO())
        self.assertNotIn('/ajax/novel/28', c.calls)


@needs('yt_dlp')
class PixivNovelDesktopTest(unittest.TestCase):
    """沿用真实的任务管理、取名、临时文件和交付代码。只替换登录和网页响应。"""

    def setUp(self):
        self.reader = _Reader()
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_TMP)))
        self.enterContext(mock.patch.object(core, 'site_cookies_fresh', return_value=None))
        ydl = core.yt().YoutubeDL
        self.enterContext(mock.patch.object(ydl, 'urlopen', side_effect=AssertionError('不得联网')))
        self.reader.ydl = self.enterContext(ydl({'quiet': True, 'noprogress': True}))
        self.enterContext(mock.patch.object(pixiv, 'PixivClient', return_value=nullcontext(self.reader)))
        self.stages = []
        self.pause_once = False
        self.manager = core.DownloadManager(core_settings, self.update, lambda *_: None)

    def update(self, task):
        self.stages.append(task.stage)
        if self.pause_once and '1/3' in task.stage:
            self.pause_once = False
            self.manager.pause(task)

    def task(self, kind='series'):
        info = pixiv.resolve(self.reader, (kind, '30'))
        options = core.build_options(info)
        video = core.ParsedVideo(info['webpage_url'], info, info['title'], 'Pixiv', 0, info['uploader'], options)
        task = core.DownloadTask(video, options[0], str(self.folder))
        task.status = core.RUNNING
        return task

    def files(self):
        # 包含 .vd-... 下面的临时文件，不能只看用户最后会看到的名字。
        return {p for p in self.folder.rglob('*') if p.is_file()}

    def download(self, task):
        self.manager._download(task)
        self.assertEqual(core.DONE, task.status, task.error)
        path = Path(task.filepath)
        self.assertEqual('.txt', path.suffix)
        self.assertEqual(self.folder, path.parent)
        self.assertEqual(path.stat().st_size, task.total)
        self.assertEqual(task.total, task.downloaded)
        self.assertEqual(1, len(task.outputs))
        self.assertEqual('text', task.outputs[0]['kind'])
        return path

    def test_single_and_series_publish_one_file_each(self):
        for kind, n, tags in [('novel', 1, '随笔、茶'), ('series', 3, '四季、原创')]:
            with self.subTest(kind=kind):
                path = self.download(self.task(kind))
                txt = path.read_text(encoding='utf-8')
                self.assertEqual(n, txt.count('本章正文'))
                self.assertIn('标签：' + tags, txt)
                self.assertTrue(any(f'{n}/{n}' in stage for stage in self.stages))
        self.assertEqual(2, len(self.files()))

    def test_pause_removes_partial_and_resume_restarts_cleanly(self):
        task = self.task()
        self.pause_once = True
        self.manager._download(task)
        self.assertEqual(core.PAUSED, task.status)
        self.assertFalse(task.filepath)
        self.assertFalse(self.files())
        self.assertNotIn('/ajax/novel/11', self.reader.calls)
        task.status, task._stop = core.RUNNING, None
        path = self.download(task)
        self.assertEqual(3, path.read_text(encoding='utf-8').count('本章正文'))
        self.assertEqual({path}, self.files())

    def test_locked_chapters_finish_with_a_note(self):
        from app import task_store
        self.reader.lock(3)
        task = self.task()
        snapshot = json.loads(json.dumps(task_store._snapshot([task])))
        with mock.patch.object(task_store.config, 'read_json', return_value=snapshot):
            restored, = task_store.load()       # 退出再打开，也认得目录里共有几章
        restored.status = core.RUNNING
        for t in (task, restored):
            path = self.download(t)
            self.assertEqual(('TXT · 2 章（共 3 章）', '第 3 章当前账号看不了，已跳过'), (t.tag, t.note))
            self.assertEqual(2, path.read_text(encoding='utf-8').count('本章正文'))

    def test_chapter_closed_while_queued_is_recorded_as_saved(self):
        task = self.task()
        video, first = task.video, task.option
        later = core.DownloadTask(video, first, str(self.folder))        # 同一张卡片又点了一次，还在排队
        book, row = self.reader.books['11'], dict(self.reader.titles[1])
        lock = lambda: self.reader.books.pop('11')      # noqa: E731 - 目录写着能看，打开才知道
        for t, change in ((task, lock), (later, lambda: None), (task, lambda: self.reader.lock(2))):
            change()
            t.status = core.RUNNING
            path = self.download(t)
            self.assertEqual(('TXT · 2 章（共 3 章）', '第 2 章当前账号看不了，已跳过'), (t.tag, t.note))
            self.assertIn('[TXT · 2 章（共 3 章）]', path.name)
            # 卡片拿的是同一份：不跟着变的话，下载记录和卡片永远对不上，每点一次「全部下载」都再下一份
            self.assertEqual([t.option], video.options)
            self.assertIn('能看 2 章，共 3 章', core.novel_summary(video.info))
        self.assertEqual('TXT · 3 章', first.tag)
        self.reader.books['11'], self.reader.titles[1], task.status = book, row, core.RUNNING
        path = self.download(task)
        self.assertEqual(('TXT · 3 章', ''), (task.tag, task.note))
        self.assertIn('[TXT · 3 章]', path.name)
        self.assertEqual(4, len(self.files()))

    def test_wrong_second_chapter_does_not_leave_buffered_first_chapter(self):
        task = self.task()
        self.reader.books['11']['userId'] = '88'
        self.manager._download(task)
        self.assertEqual(core.FAILED, task.status)
        self.assertIn('第 2 章', task.error)
        self.assertFalse(task.filepath)
        self.assertFalse(task.outputs)
        self.assertFalse(self.files())

    def test_existing_same_name_is_not_overwritten(self):
        first = self.download(self.task())
        first.write_bytes(b'existing')
        second = self.download(self.task())
        self.assertNotEqual(first, second)
        self.assertEqual(b'existing', first.read_bytes())
        self.assertIn('本章正文28', second.read_text(encoding='utf-8'))
        self.assertEqual({first, second}, self.files())

    def test_restore_mid_chapter_after_exit_restarts_once_and_preserves_foreign_edits(self):
        from app import task_store
        for edited in (False, True):
            with self.subTest(edited=edited):
                task = self.task()
                info = task.video.info
                target = self.reader.ydl.prepare_filename({**info, 'ext': 'txt'},
                                                          outtmpl=self.manager._outtmpl(task, core_settings()))
                partial = Path(task.files.temp(target))
                partial.write_bytes(b'incomplete')
                task.downloaded, task.progress = 10, 0.7
                snapshot = json.loads(json.dumps(task_store._snapshot([task])))
                if edited:
                    partial.write_bytes(b'local changes')
                with mock.patch.object(task_store.config, 'read_json', return_value=snapshot):
                    again, = task_store.load()
                self.assertEqual(core.PAUSED, again.status)
                again.status = core.RUNNING
                path = self.download(again)
                self.assertEqual(3, path.read_text(encoding='utf-8').count('本章正文'))
                if edited:
                    self.assertEqual(b'local changes', partial.read_bytes())
                else:
                    self.assertFalse(partial.exists())

    def test_logout_pauses_only_pixiv_before_more_requests(self):
        running, queued, other = self.task(), self.task(), self.task()
        queued.status = other.status = core.QUEUED
        other.video.info = {'extractor_key': 'Generic'}
        self.manager.tasks.extend([running, queued, other])
        self.manager.pause_pixiv()
        self.assertEqual('pause', running._stop)
        self.assertEqual(core.PAUSED, queued.status)
        self.assertEqual(core.QUEUED, other.status)
        self.manager._download(running)
        self.assertEqual(core.PAUSED, running.status)
        self.assertFalse(self.files())
