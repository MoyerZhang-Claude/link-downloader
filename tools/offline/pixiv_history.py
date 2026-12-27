"""Pixiv 选页、连载和下载记录。只用内存数据库和本次测试的目录。"""
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import core, pixiv
from app.history import History, video_key
from app.task_files import output_paths
from testkit import needs
from . import _TMP
from .support import core_settings


def _art(count=3):
    return {'extractor_key': 'Pixiv', 'id': '83', 'title': '例图', 'thumbnail': 'mock',
            'vd_gallery': [{'url': f'mock-{i}', 'ext': 'jpg'} for i in range(count)]}


def _book(count, total=None):
    return {'extractor_key': 'PixivNovel', 'id': 'series-83', 'title': '来信', 'thumbnail': 'mock',
            'vd_novel': {'id': '83', 'kind': 'series', 'count': count, 'total': total or count}}


class PixivHistoryTest(unittest.TestCase):
    def setUp(self):
        self.history = History(':memory:')
        self.addCleanup(self.history.conn.close)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_TMP)))
        self.folder = self.root / '例图 [Pixiv 83]'
        self.folder.mkdir()
        self.art = _art()
        self.history.placed(video_key(self.art), str(self.folder))

    def task(self, info, pick=None):
        options = core.build_options(info)
        video = core.ParsedVideo('mock', info, info['title'], core.platform_name(info), 0, '', options)
        task = core.DownloadTask(video, options[0], str(self.root), save_cover=True)
        task.pick = pick
        return task

    def save(self, pick=None):
        task = self.task(self.art, pick)
        task.filepath = str(self.folder)
        task.outputs = []
        for i in pick or (1, 2, 3):
            path = self.folder / (f'{i:03}.png' if i == 2 else f'{i:03}.jpg')
            if not path.exists():
                path.write_bytes(bytes(i))
                task.outputs.append(task.files.output(str(path), 'image', i))
            task.total += path.stat().st_size
        task.status = core.DONE if task.outputs else core.EXISTS
        return self.history.add(task)

    def test_tags_and_cover_are_specific_to_pixiv(self):
        selected = self.task(_art(59), (1, 2, 59))
        self.assertEqual('选页 · 3/59 张', selected.tag)
        self.assertEqual('原图 · 3 张', self.task(self.art).tag)
        self.assertEqual('原图 · 3 张', self.task(self.art, (1, 2, 3)).tag)
        self.assertEqual('TXT · 6 章', self.task(_book(6)).tag)
        self.assertFalse(selected.save_cover)
        self.assertFalse(self.task(_book(6)).save_cover)
        other = self.task(dict(self.art, extractor_key='BilibiliOpus'), (1, 2))
        self.assertEqual('图文', other.tag)
        self.assertTrue(other.save_cover)

    def test_selected_pages_and_completion_share_one_record(self):
        rid = self.save((3,))
        first = self.history.record(rid)
        self.assertEqual(('选页 · 1/3 张', 1, 3), (first['quality'], first['count'], first['size']))
        self.assertTrue(self.history.lookup(self.art)[0]['exists'])
        self.save((1,))
        row, = self.history.recent()
        self.assertEqual(('选页 · 2/3 张', 2, 4), (row['quality'], row['count'], row['size']))
        self.save((2, 3))
        row, = self.history.recent()
        self.assertEqual(('原图 · 3 张', 3, 6), (row['quality'], row['count'], row['size']))
        self.assertTrue(self.history.lookup(self.art)[0]['exists'])
        self.assertEqual([1, 2, 3], [f['index'] for f in self.history.details([row['id']])[row['id']]['outputs']])

    def test_missing_page_not_replaced_by_extra_files_or_other_variants(self):
        self.save()
        self.assertTrue(self.history.lookup(self.art)[0]['exists'])
        (self.folder / '002.png').unlink()
        for name in ('001.png', '004.jpg', '002.png.part', '2.jpg', '002.txt'):
            (self.folder / name).write_bytes(b'other')
        (self.folder / '002.jpg').touch()
        row, = self.history.lookup(self.art)
        self.assertFalse(row['exists'])
        self.assertEqual('选页 · 2/3 张', row['partial'])
        self.save((2,))
        row, = self.history.lookup(self.art)
        self.assertTrue(row['exists'])
        self.assertNotIn('partial', row)
        outputs = self.history.details([row['id']])[row['id']]['outputs']
        self.assertEqual(3, len(output_paths(outputs, '')))

    def test_already_exists_keeps_previous_outputs_without_claiming_other_images(self):
        first = self.save((1,))
        outputs = self.history.details([first])[first]['outputs']
        (self.folder / '002.png').write_bytes(b'external')
        second = self.save((1,))
        self.assertEqual(outputs, self.history.details([second])[second]['outputs'])
        self.assertEqual(1, self.history.record(second)['count'])
        third = self.save()
        current = self.history.details([third])[third]['outputs']
        self.assertEqual([1, 3], [f['index'] for f in current])
        (self.folder / '001.jpg').write_bytes(b'replaced')
        last = self.save()
        paths = output_paths(self.history.details([last])[last]['outputs'], '')
        self.assertEqual([str(self.folder / '003.jpg')], [p for p, _ in paths])

    def test_other_directory_is_never_merged(self):
        self.save((1,))
        self.folder = self.root / '另一目录'
        self.folder.mkdir()
        self.save((2,))
        self.assertEqual(2, len(self.history.recent()))
        self.save((2, 3))
        self.assertFalse(any(r['quality'] == '原图 · 3 张' for r in self.history.lookup(self.art)))
        for r in self.history.recent():
            outputs = self.history.details([r['id']])[r['id']]['outputs']
            self.assertTrue(all(str(Path(f['path']).parent) == r['filepath'] for f in outputs))

    def test_another_pick_finishes_between_folder_scan_and_history_update(self):
        from app import history
        scan = history._pixiv_pages
        queued = [2]

        def simultaneous(folder, total):
            before = scan(folder, total)
            if queued:
                self.save((queued.pop(),))
            return before

        with mock.patch.object(history, '_pixiv_pages', simultaneous):
            rid = self.save((1,))
        row, = self.history.recent()
        self.assertEqual(('选页 · 2/3 张', 2, 3), (row['quality'], row['count'], row['size']))
        self.assertEqual(2, len(output_paths(self.history.details([rid])[rid]['outputs'], '')))

    @needs('yt_dlp')
    def test_manager_completes_only_missing_pages_and_retains_manifest(self):
        manager = core.DownloadManager(core_settings, lambda _: None, lambda *_: None)
        manager.places, manager.placed = self.history.places, self.history.placed
        self.art.update(webpage_url='https://www.pixiv.net/artworks/83', vd_pixiv_uid='42')
        urls = [f'https://i.pximg.net/img-original/img/2024/01/02/03/04/05/83_p{i}.jpg' for i in range(3)]
        for row, url in zip(self.art['vd_gallery'], urls):
            row['url'] = url
        requests = []

        def response(request):
            page = urls.index(request.url) + 1
            requests.append(page)
            data = io.BytesIO(b'\xff\xd8\xff' + bytes(page))
            data.url, data.status = request.url, 200
            data.headers = {'Content-Type': 'image/jpeg', 'Content-Length': str(3 + page)}
            return data

        def client(opts):
            ydl = core.yt().YoutubeDL(opts, auto_init=False)
            ydl.urlopen = response
            return ydl

        self.enterContext(mock.patch.object(core, 'site_cookies_fresh'))
        self.enterContext(mock.patch.object(pixiv, '_current_user', return_value='42'))
        self.enterContext(mock.patch.object(core, 'new_ydl', client))

        def download(pick, wanted):
            requests.clear()
            task = self.task(self.art, pick)
            task.status = core.RUNNING
            manager._download(task)
            self.assertEqual(core.DONE if wanted else core.EXISTS, task.status, task.error)
            self.assertEqual(wanted, sorted(requests))
            self.assertEqual(str(self.folder), task.filepath)
            return self.history.add(task)

        download((2,), [2])
        download(None, [1, 3])
        rid = download(None, [])
        outputs = self.history.details([rid])[rid]['outputs']
        self.assertEqual(3, len(output_paths(outputs, '')))
        (self.folder / '002.jpg').unlink()
        self.assertFalse(self.history.lookup(self.art)[0]['exists'])
        rid = download(None, [2])
        self.assertTrue(self.history.lookup(self.art)[0]['exists'])
        self.assertEqual(3, len(output_paths(self.history.details([rid])[rid]['outputs'], '')))

    def test_previous_chapter_count_does_not_mark_an_updated_book_complete(self):
        for n in (6, 7):
            task = self.task(_book(n))
            path = self.root / f'{n}.txt'
            path.write_text('例文', encoding='utf-8')
            task.filepath = str(path)
            task.outputs = [task.files.output(task.filepath, 'text')]
            self.history.add(task)
            self.assertEqual([f'TXT · {n} 章'], [r['quality'] for r in self.history.lookup(_book(n)) if r['exists']])
            self.assertFalse(any(r['exists'] for r in self.history.lookup(_book(n + 1))))
            # 放出新的一章、同时收起一章旧的：能看的还是这么多，内容不一样了
            self.assertFalse(any(r['exists'] for r in self.history.lookup(_book(n, n + 1))))
        self.assertEqual(2, len(self.history.recent()))

    @needs('PySide6')
    def test_badge_waits_for_current_lookup_before_auto_download(self):
        from app import history_page
        host = history_page.HistoryPage()
        pending = []
        host.history = self.history
        host._bg = lambda _work, ready, _label: pending.append(ready)
        row = SimpleNamespace(video=self.task(self.art).video, token=9, auto_download=True, combo=object(),
                              state='ok', hist=[], badge=mock.Mock())
        host.rows = {9: row}
        auto = []
        host._autodownload_ready = lambda r: auto.append(r.hist)
        host._update_badge(row)
        row.video = self.task(self.art).video
        host._update_badge(row)
        host._update_badge(row)
        self.save()
        (self.folder / '002.png').unlink()
        fresh = self.history.lookup(self.art)
        with mock.patch.object(history_page.shiboken6, 'isValid', return_value=True):
            pending[0]([])
            pending[1]([])
            self.assertFalse(auto)
            pending[2](fresh)
            self.assertEqual([fresh], auto)
            row.badge.setText.assert_called_once_with('已下载 选页 · 2/3 张')
            host._update_badge(row)
            row.video = self.task(self.art).video
            pending[3]([])
            self.assertEqual(fresh, row.hist)

    @needs('PySide6')
    def test_automatic_download_uses_latest_page_and_chapter_counts(self):
        from app import history_page, results_page

        class Host(history_page.HistoryPage, results_page.ResultsPage):
            pass

        host = Host()
        host.history, host.task_row = self.history, {}
        host.settings = SimpleNamespace(download_dir=str(self.root), save_cover=True, save_subs=False, save_danmaku=False)
        host.cloud_wanted = lambda: False
        host._bg = lambda work, ready, _label: ready(work())

        def auto(info):
            task = self.task(info)
            row = SimpleNamespace(video=task.video, token=9, auto_download=True, state='ok', hist=[], badge=None,
                                  combo=SimpleNamespace(currentData=lambda: task.option), pick=None)
            host.rows = {9: row}
            tasks = []
            host.manager = SimpleNamespace(tasks=tasks, add=tasks.append)
            host._update_badge(row)
            self.assertFalse(row.auto_download)
            host._update_badge(row)
            return [t.tag for t in tasks]

        self.save((1,))
        self.assertEqual(['原图 · 3 张'], auto(self.art))
        self.save((2, 3))
        self.assertFalse(auto(self.art))
        (self.folder / '002.png').unlink()
        self.assertEqual(['原图 · 3 张'], auto(self.art))
        book = self.task(_book(6))
        book.filepath = str(self.root / '连载.txt')
        Path(book.filepath).write_text('例文', encoding='utf-8')
        self.history.add(book)
        self.assertFalse(auto(_book(6)))
        self.assertEqual(['TXT · 7 章'], auto(_book(7)))

    @needs('PySide6')
    def test_no_duplicate_counts_or_fake_cover_and_no_txt_video_probe(self):
        from app import library_ui, task_views
        for info, pick in ((self.art, (1, 2)), (_book(6), None)):
            task = self.task(info, pick)
            task.save_cover = True   # 旧任务遗留的设置
            settings = SimpleNamespace(save_danmaku=False, save_subs=False)
            host = SimpleNamespace(task=task, win=SimpleNamespace(settings=settings))
            self.assertEqual(task.tag, task_views.TaskView._tag_text(host))
        path = self.root / '文档.txt'
        path.write_text('标题', encoding='utf-8')
        covers = SimpleNamespace(_from_video=mock.Mock())
        with mock.patch.object(library_ui, 'ffmpeg_executable', return_value=str(path)), \
                mock.patch.object(library_ui.subprocess, 'run', side_effect=AssertionError('不应调用探测器')):
            self.assertFalse(library_ui.probe(str(path)))
            library_ui.LibraryCovers._find(covers, {'filepath': str(path), 'platform': 'Pixiv'}, {})
        covers._from_video.assert_not_called()
