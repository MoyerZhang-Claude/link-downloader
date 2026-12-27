"""直播、ffmpeg 下载和杜比视界合并。"""
import io
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from testkit import PROGRAMS, needs, needs_program
from app import core, ffdl, ffprog, task_store
from .support import _Server, core_settings
from . import _TMP


class MissingNullTest(unittest.TestCase):
    def test_child_reads_eof_and_writes_more_than_a_pipe(self):
        from app import ffmpeg_runner
        code = ("import sys; assert not sys.stdin.buffer.read(); "
                "sys.stdout.buffer.write(b'x' * 1048576); sys.stderr.write('child-error'); sys.exit(3)")
        with mock.patch.object(os, 'devnull', os.path.join(_TMP, 'missing', 'device')):
            deadline = time.monotonic() + 10
            with self.assertRaisesRegex(RuntimeError, 'child-error'):
                ffmpeg_runner.run_ffmpeg([sys.executable, '-c', code], should_stop=lambda: time.monotonic() > deadline)
            with self.assertRaises(FileNotFoundError):
                ffmpeg_runner.run_ffmpeg([os.path.join(_TMP, 'no-such-exe')])


class MergeStartupTest(unittest.TestCase):
    def test_installed_and_portable_paths(self):
        from app import config
        root = tempfile.mkdtemp(prefix='两个 版本-', dir=_TMP)
        old = os.path.join(root, 'ffmpeg', config.exe_name('ffmpeg'))
        new = os.path.join(root, '_internal-2.9.7', 'ffmpeg', config.exe_name('ffmpeg'))
        for path in (old, new):
            os.makedirs(os.path.dirname(path))
            open(path, 'wb').close()

        def check(runtime, expected, present):
            with mock.patch.object(sys, '_MEIPASS', os.path.join(root, runtime), create=True), \
                    mock.patch.object(config, 'ROOT', root), mock.patch.object(sys, 'frozen', True, create=True), \
                    mock.patch.dict(os.environ):
                self.assertEqual(config.ffmpeg_dir(), os.path.dirname(expected) if present else None)
                self.assertEqual(config.ffmpeg_executable(), expected)
                self.assertEqual(config.ffmpeg_executable('ffprobe'), os.path.join(os.path.dirname(expected), config.exe_name('ffprobe')))
                self.assertEqual(core.base_options(core_settings(), core._Logger())['ffmpeg_location'], expected)

        check('_internal', old, True)
        check('_internal' + os.sep, old, True)
        check('_internal-2.9.7', new, True)
        os.remove(new)
        # 旧版本还没收走，也不能退到旧的、当前目录或 PATH 中的同名程序。
        check('_internal-2.9.7', new, False)

    def test_diagnosis_shows_cause_and_relative_path(self):
        from app import config
        exe = os.path.join(config.ROOT, '_internal-9.9', 'ffmpeg', 'ffmpeg.exe')
        busy = PermissionError('busy')
        busy.winerror = 32
        for result, reason, detail in (
                (FileNotFoundError(2, 'missing'), '找不到', '2'),
                (busy, '占用', 'WinError 32'),
                (subprocess.TimeoutExpired('ffmpeg', 5), '超时', '超时'),
                (subprocess.CompletedProcess([], -1073741515), '缺失', '0xC0000135'),
                (subprocess.CompletedProcess([], 0xc0000139), '版本不匹配', '0xC0000139'),
                (subprocess.CompletedProcess([], 0xc000007b), '版本不匹配', '0xC000007B'),
                (subprocess.CompletedProcess([], 0xc000001d), '处理器', '0xC000001D')):
            with self.subTest(result=result), mock.patch.object(subprocess, 'run', side_effect=[result]):
                error = ffprog._diagnose(exe)
                self.assertIn(reason, str(error))
                self.assertIn(detail, error.detail)
                self.assertIn('_internal-9.9', error.detail)
                self.assertNotIn(config.ROOT, error.detail)

    @needs('yt_dlp')
    def test_first_parse_probe_timeout_keeps_single_stream(self):
        """刚打开软件，还没下载过：解析时内核为默认清晰度检测 ffmpeg，超时不能挡住普通单流。"""
        from types import SimpleNamespace
        from app import config
        from app.core import session
        core.yt()
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
        root = tempfile.mkdtemp(dir=_TMP)
        exe = os.path.join(root, 'ffmpeg', config.exe_name('ffmpeg'))
        os.mkdir(os.path.dirname(exe))
        open(exe, 'wb').close()
        children, cache = [], {None: None}
        start = subprocess.Popen.__init__

        def hang(proc, args, *rest, **kwargs):
            self.assertEqual(args, [exe, '-bsfs'])
            start(proc, [sys.executable, '-c', 'import time; time.sleep(1); print("ffmpeg version 8.0")'], *rest, **kwargs)
            children.append(proc)

        info = {'id': '123', 'title': '单流', 'extractor': 'generic', 'extractor_key': 'Generic',
                'formats': [dict(format_id='v', url='http://127.0.0.1:1/v.mp4', ext='mp4', vcodec='avc1', acodec='mp4a')]}
        opts = {'quiet': True, 'logger': core._Logger(), 'ffmpeg_location': exe}
        with mock.patch.object(config, 'ROOT', root), mock.patch.object(session, 'os', SimpleNamespace(name='nt'), create=True), \
                mock.patch.object(FFmpegPostProcessor, '_version_cache', cache), \
                mock.patch.object(FFmpegPostProcessor, '_features_cache', {}), \
                mock.patch.object(ffprog, '_PROBE_TIMEOUT', 0.25), \
                mock.patch.object(ffprog, 'install', wraps=ffprog.install) as install, core.new_ydl(opts.copy()) as ydl:
            with mock.patch.object(subprocess.Popen, '__init__', hang):
                result = ydl.process_ie_result(info, download=False)
            self.assertEqual(result['format_id'], 'v')
            self.assertFalse(cache[exe])
            self.assertEqual(len(children), 1)
            self.assertNotIn(children[0].returncode, (0, None))
            install.assert_called_once()
        with mock.patch.object(session, 'os', SimpleNamespace(name='posix'), create=True), \
                mock.patch.object(ffprog, 'install') as install, core.new_ydl(opts):
            install.assert_not_called()

    @needs('yt_dlp')
    def test_hung_probe_is_reaped_on_timeout_or_cancel(self):
        """第一次检测就卡住（如加载 DLL 时停住）也要能取消。子进程自己正常退出会打印可用的版本号。"""
        from types import SimpleNamespace
        from app import config
        core.yt()
        ffprog.install()
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
        root = tempfile.mkdtemp(dir=_TMP)
        exe = os.path.join(root, 'ffmpeg', config.exe_name('ffmpeg'))
        os.mkdir(os.path.dirname(exe))
        open(exe, 'wb').close()
        start = subprocess.Popen.__init__

        def hang(proc, args, *rest, **kwargs):
            self.assertEqual(args, [exe, '-bsfs'])
            start(proc, [sys.executable, '-c', 'import time; time.sleep(1); print("ffmpeg version 8.0")'], *rest, **kwargs)
            children.append(proc)

        for cancel in (False, True):
            children = []
            ydl = SimpleNamespace(params={'ffmpeg_location': exe, 'vd_should_stop': lambda: cancel and bool(children)})
            cache = {None: None, exe: False}
            with self.subTest(cancel=cancel), mock.patch.object(config, 'ROOT', root), \
                    mock.patch.object(FFmpegPostProcessor, '_version_cache', cache), \
                    mock.patch.object(FFmpegPostProcessor, '_features_cache', {}), \
                    mock.patch.object(ffprog, '_PROBE_TIMEOUT', 0.3, create=True), \
                    mock.patch.object(subprocess.Popen, '__init__', hang):
                if cancel:
                    with self.assertRaises(core.yt().DownloadCancelled):
                        ffprog.prepare_merge(ydl, lambda _: False)
                else:
                    with self.assertRaisesRegex(ffprog.Unavailable, '超时'):
                        ffprog.prepare_merge(ydl, lambda _: False)
                self.assertFalse(cache[exe])
                self.assertEqual(len(children), 1 if cancel else 2)
                self.assertTrue(all(p.returncode not in (0, None) for p in children))

    @needs('yt_dlp')
    @needs_program('ffmpeg')
    def test_parallel_probe_keeps_another_downloads_success(self):
        """一项正在等重试，另一项已经修复缓存。先出错的任务不用重复启动，也不能盖掉成功结果。"""
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace
        core.yt()
        from yt_dlp.postprocessor import ffmpeg
        path = PROGRAMS['ffmpeg']
        ydl = SimpleNamespace(params={'ffmpeg_location': path})
        versions, features = {None: None, path: False}, {}
        waiting, ready = threading.Event(), threading.Event()
        original = ffmpeg._get_exe_version_output

        def wait(_seconds):
            waiting.set()
            self.assertTrue(ready.wait(10))
            return False

        def probe(exe, args):
            return original(exe, args) if waiting.is_set() else False

        with mock.patch.object(ffmpeg.FFmpegPostProcessor, '_version_cache', versions), \
                mock.patch.object(ffmpeg.FFmpegPostProcessor, '_features_cache', features), \
                mock.patch.object(ffmpeg, '_get_exe_version_output', side_effect=probe) as detect, \
                ThreadPoolExecutor(1) as pool:
            first = pool.submit(ffprog.prepare_merge, ydl, wait)
            try:
                self.assertTrue(waiting.wait(5))
                ffprog.prepare_merge(ydl, lambda _: self.fail('第二项无需等待'))
            finally:
                ready.set()
            first.result(timeout=10)
            self.assertTrue(versions[path])
            self.assertIn(path, features)
            self.assertEqual(detect.call_count, 2)


class MergeQueueTest(unittest.TestCase):
    def setUp(self):
        self.settings = core_settings()
        self.settings.max_concurrent = 3
        self.manager = core.DownloadManager(lambda: self.settings, lambda t: None, lambda *a: None)
        self.go = threading.Event()
        self.release = threading.Event()
        self.tasks = []
        self.started = []
        self.entered = []
        for _ in range(7):
            opt = core.QualityOption('视频', 'HD', 'v+a', 'video', streams=[('v', 16), ('a', 8)])
            vid = core.ParsedVideo(url='u', info={'id': 'one'}, title='x', platform='test',
                                   duration=None, uploader='', options=[opt])
            self.tasks.append(core.DownloadTask(vid, opt, _TMP))
            self.started.append(threading.Event())
            self.entered.append(threading.Event())

    def tearDown(self):
        self.go.set()
        self.release.set()
        for t in self.manager.tasks:
            for _ in range(200):
                if t.status != core.QUEUED and t._settled.wait(0.02):
                    break
                time.sleep(0.01)
            self.assertTrue(t._settled.is_set())
            self.assertNotEqual(t.status, core.QUEUED)
        self.assertEqual(self.manager._running, 0)

    def run_queue(self, n, work):
        def download(t):
            i = self.tasks.index(t)
            self.started[i].set()
            self.go.wait(5)
            work(i, t)
            if t._stop:
                self.manager._stopped(t)
            else:
                t.status = core.DONE
        self.manager._download = download
        for task in self.tasks[:n]:
            self.manager.add(task)
        self.go.set()

    def merge(self, t):
        self.manager._on_postprocess(t, {'status': 'started', 'postprocessor': 'Merger'})

    def test_three_local_merges_allow_three_more_downloads(self):
        def work(i, t):
            if i < 3:
                self.merge(t)
                self.merge(t)  # 重复通知不能重复归还
                self.entered[i].set()
            self.release.wait(6)
        self.run_queue(7, work)
        self.assertTrue(all(e.wait(2) for e in self.entered[:3]))
        self.assertTrue(self.started[5].wait(2), '三项在合并时，后面三项没有补满')
        self.assertEqual((self.manager._running, self.manager.running_count()), (3, 6))
        self.assertFalse(self.started[6].is_set())
        self.assertFalse(self.manager.remove(self.tasks[0]))

    def test_merge_backlog_bounded(self):
        self.settings.max_concurrent = 1
        def work(i, t):
            self.merge(t)
            self.entered[i].set()
            self.release.wait(6)
        self.run_queue(4, work)
        self.assertTrue(self.entered[0].wait(2))
        self.assertTrue(self.started[1].wait(2))
        self.assertFalse(self.entered[1].wait(0.15))
        self.assertFalse(self.started[2].is_set())

    def test_stream_finished_and_early_postprocessors_keep_slot(self):
        self.settings.max_concurrent = 1
        def work(i, t):
            self.manager._on_progress(t, {'status': 'finished', 'info_dict': {'format_id': 'v'}})
            for pp in ('ThumbnailsConvertor', 'MoveFiles', 'Unknown'):
                self.manager._on_postprocess(t, {'status': 'started', 'postprocessor': pp})
            self.entered[i].set()
            self.release.wait(6)
        self.run_queue(2, work)
        self.assertTrue(self.entered[0].wait(2))
        self.assertFalse(self.started[1].wait(0.15))
        self.assertEqual(self.manager._running, 1)

    def test_subtitles_wait_and_take_priority(self):
        self.settings.max_concurrent = 1
        extra = threading.Event()
        ready = threading.Event()
        order = []
        def work(i, t):
            if i == 0:
                self.merge(t)
                ready.set()
                t.filepath = os.path.join(_TMP, 'queue-extra.mp4')
                t.save_subs = True
                self.manager._download_extras(t, None)
            elif i == 1:
                self.release.wait(5)
            else:
                order.append('next')
        self.settings.save_subs = True
        fake = mock.MagicMock()
        def fetch(*a, **kw):
            order.append('subs')
            extra.set()
            return {}
        fake.__enter__.return_value.process_ie_result.side_effect = fetch
        with mock.patch.object(core, 'pick_subtitles', return_value=(['zh'], [])), \
                mock.patch.object(core, 'base_options', return_value={}), mock.patch.object(core, 'new_ydl', return_value=fake), \
                mock.patch.object(core, 'fix_hls_subs', return_value={}):
            self.run_queue(3, work)
            self.assertTrue(self.started[1].wait(2))
            self.assertTrue(ready.wait(2))
            self.assertFalse(extra.wait(0.15))
            self.release.set()
            self.assertTrue(extra.wait(2))
            self.assertTrue(self.started[2].wait(2))
            self.assertTrue(self.tasks[2]._settled.wait(2))
            self.assertTrue(self.tasks[0]._settled.wait(2))
        self.assertEqual(order, ['subs', 'next'])
        self.assertEqual(self.tasks[0].status, core.DONE)

    def test_cancel_returning_worker_and_failure_do_not_leak_slots(self):
        self.settings.max_concurrent = 1
        waiting = threading.Event()
        self.manager.on_update = lambda t: waiting.set() if t.stage == '等待下载' else None
        def work(i, t):
            if i == 0:
                self.merge(t)
                if not self.manager._network_again(t):
                    self.entered[i].set()
            elif i == 1:
                self.release.wait(5)
                self.merge(t)
                raise RuntimeError('合并失败')
        self.run_queue(3, work)
        self.assertTrue(waiting.wait(2))
        self.manager.cancel(self.tasks[0])
        self.assertTrue(self.entered[0].wait(2))
        self.assertTrue(self.tasks[0]._settled.wait(2))
        self.assertEqual(self.tasks[0].status, core.CANCELED)
        self.assertFalse(self.started[2].is_set())
        self.release.set()
        self.assertTrue(self.started[2].wait(2))
        self.assertTrue(self.tasks[1]._settled.wait(2))
        self.assertEqual(self.tasks[1].status, core.FAILED)

    def test_change_limit_wakes_waiting_merge(self):
        self.settings.max_concurrent = 1
        waiting = threading.Event()
        self.manager.on_update = lambda t: waiting.set() if t.stage == '等待合并' else None
        def work(i, t):
            if i < 2:
                self.merge(t)
                self.entered[i].set()
            self.release.wait(5)
        self.run_queue(5, work)
        self.assertTrue(waiting.wait(2))
        self.assertFalse(self.entered[1].is_set())
        self.settings.max_concurrent = 2
        self.manager._schedule()
        self.assertTrue(self.entered[1].wait(2))
        self.assertTrue(self.started[3].wait(2))
        self.assertEqual(self.manager._running, 2)
        self.assertFalse(self.started[4].is_set())


class PostProgressTest(unittest.TestCase):
    """合并、转换时的进度和「还要多久」（2.9.2，群友：几小时的合集合并要等很久，不知道还要多久）"""
    STEPS = ('bitrate=4521.3kbits/s\ntotal_size=1000\nout_time_us=2000000\nout_time=00:00:02.000000\nspeed=80x\nprogress=continue\n'
             'bitrate=4521.3kbits/s\ntotal_size=5000\nout_time_us=6000000\nout_time=00:00:06.000000\nspeed=80x\nprogress=continue\n')

    def test_fraction(self):
        for seconds, size, want in ((10, 0, 0.6), (0, 10000, 0.5), (None, 10000, 0.5), (10, 10000, 0.6), (3, 0, 1.0), (0, 0, 0.0)):
            self.assertAlmostEqual(ffprog.fraction(self.STEPS, seconds, size), want, msg=(seconds, size))
        self.assertEqual(ffprog.fraction('', 10, 10000), 0.0)                                   # 还没写第一段
        self.assertEqual(ffprog.fraction('total_size=N/A\nout_time_us=N/A\n', 10, 10000), 0.0)
        self.assertAlmostEqual(ffprog.fraction('me_us=9\ntotal_size=1\nout_time_us=3000000\npro', 10, 0), 0.3)     # 从半截读起

    def test_eta(self):
        clock = [0.0]
        m = ffprog.Eta(lambda: clock[0])
        seen = []
        for at, f in ((0, 0), (3, 0.05), (3.2, 0.07), (4, 0.15), (8, 0.55), (11, 0.85), (12, 0.85), (20, 0.85), (20, 0.5)):
            clock[0] = at
            seen.append(m.update(f))
        # 等了 3 秒才开始干：从那里起算。头半秒不估。进度没动（挪索引那一步）接着倒数，估少了也不写 0。往回报的不理
        self.assertEqual(seen, [None, None, None, 9, 5, 2, 1, 1, 1])
        self.assertEqual(m.fraction, 0.85)
        clock[0], m = 0.0, ffprog.Eta(lambda: clock[0])
        m.update(0.001)
        clock[0] = 5
        self.assertIsNone(m.update(0.004))              # 才多了不到 1%：一除就是几十分钟，先不写
        clock[0] = 6
        self.assertEqual(m.update(0.02), 310)

    def test_words(self):
        self.assertEqual([ffprog.left_text(n) for n in (0, 59, 60, 185, 3725, 7200)],
                         ['1 秒', '59 秒', '1 分', '3 分 5 秒', '1 小时 2 分', '2 小时'])
        self.assertEqual([ffprog.post_text(*a) for a in ((None, None), (0, 5), (0.43, None), (0.431, 12), (1.0, 1))],
                         ['', '', ' 43%', ' 43% · 还要约 12 秒', ' 99% · 还要约 1 秒'])           # 没做完不写 100%

    def test_reason(self):
        """ffmpeg 失败时最后一行常常是没有用的「Conversion failed!」：从前面的话里找原因，电脑的问题优先"""
        self.assertEqual(ffprog.reason('[png @ 0001] Invalid PNG signature 0x3C.\n[out#0/image2 @ 1] x\nConversion failed!\n'), 'Invalid PNG signature')
        self.assertEqual(ffprog.reason('[h264 @ 1] Invalid data found\n[out#0/mp4 @ 1] Error writing trailer: No space left on device\nConversion failed!'),
                         'No space left on device')
        self.assertEqual((ffprog.reason(''), ffprog.reason('Conversion failed!')), ('', ''))

    def test_last_words_go_to_the_log(self):
        """合并失败时 yt-dlp 只报最后一行：ffmpeg 最后说的十几行写进日志，认得的原因补在报错后面"""
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor, FFmpegPostProcessorError
        src, log = os.path.join(_TMP, 'post_bad.ts'), []
        with open(src, 'wb') as f:
            f.write(b'x')

        def broken(pp, *_a, **_k):
            pp.write_debug('ffmpeg command line: ffmpeg -i …')
            pp.write_debug('\n'.join([*(f'第 {i} 行' for i in range(30)), '[png @ 1] Invalid PNG signature', '', 'Conversion failed!']))
            raise FFmpegPostProcessorError('Conversion failed!')
        with mock.patch.object(FFmpegPostProcessor, 'real_run_ffmpeg', broken), mock.patch.object(FFmpegPostProcessor, '_vd_ffprog', False, create=True):
            ffprog._install()
            opts = {'logger': core._Logger(lambda level, text: log.append(text)), 'vd_post_progress': lambda d: None}
            with core.new_ydl(opts) as ydl:
                pp = FFmpegPostProcessor(ydl)
                pp.basename = 'ffmpeg'
                with self.assertRaisesRegex(FFmpegPostProcessorError, '^.*Conversion failed!（Invalid PNG signature）$'):
                    pp.real_run_ffmpeg([(src, [])], [(os.path.join(_TMP, 'post_bad.mp4'), [])])
        said = next(x for x in log if '最后说的是' in x)
        self.assertEqual(said.splitlines()[1:], [*(f'第 {i} 行' for i in range(20, 30)), '[png @ 1] Invalid PNG signature', 'Conversion failed!'])

    def test_postprocessor_reports(self):
        """给 ffmpeg 加上 -progress，另一个线程读它写的文件报给任务；ffmpeg 的参数、结果、出错都照原样"""
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor, FFmpegPostProcessorError
        src = os.path.join(_TMP, 'post_in.ts')
        with open(src, 'wb') as f:
            f.write(b'x' * 4000)
        calls, reports = [], []

        def fake(self, input_path_opts, output_path_opts, **kw):
            calls.append((input_path_opts, output_path_opts, kw))
            steps = next((o[o.index('-progress') + 1] for _p, o in input_path_opts if '-progress' in o), None)
            if steps is None:
                return 'stderr text'
            self.assertTrue(steps.startswith('file:'))
            with open(steps[5:], 'w', encoding='utf-8') as f:
                f.write(PostProgressTest.STEPS)
            for _ in range(100):
                if reports:
                    break
                time.sleep(0.05)
            if kw.get('expected_retcodes') == (9,):
                raise FFmpegPostProcessorError('boom')
            return 'stderr text'
        with mock.patch.object(FFmpegPostProcessor, 'real_run_ffmpeg', lambda pp, *a, **kw: fake(self, *a, **kw)), \
                mock.patch.object(FFmpegPostProcessor, '_vd_ffprog', False, create=True):
            ffprog._install()
            with core.new_ydl({'quiet': True, 'vd_post_progress': reports.append}) as ydl:
                pp = FFmpegPostProcessor(ydl)
                pp.basename = 'ffmpeg'
                self.assertEqual(pp.real_run_ffmpeg([(src, ['-f', 'mpegts'])], [(os.path.join(_TMP, 'post_out.mp4'), ['-c', 'copy'])]),
                                 'stderr text')
                (ins, outs, kw), = calls
                self.assertEqual((ins[0][0], ins[0][1][0], ins[0][1][2:], outs, kw),
                                 (src, '-progress', ['-f', 'mpegts'], [(os.path.join(_TMP, 'post_out.mp4'), ['-c', 'copy'])], {}))
                self.assertEqual({k: reports[0][k] for k in ('pp', 'size', 'tail')}, {'pp': pp.pp_key(), 'size': 4000, 'tail': True})
                self.assertAlmostEqual(ffprog.fraction(reports[0]['steps'], 10, 0), 0.6)
                steps = ins[0][1][1][5:]
                self.assertFalse(os.path.exists(steps))                          # 进度文件用完就删
                reports.clear()
                with self.assertRaises(FFmpegPostProcessorError):                # 出错照原样抛，文件一样删
                    pp.real_run_ffmpeg([(src, [])], [(os.path.join(_TMP, 'post_out.mkv'), [])], expected_retcodes=(9,))
                self.assertFalse(os.path.exists(calls[-1][0][0][1][1][5:]))
                self.assertFalse(reports[-1]['tail'])
            # 不是我们的任务（没给回调）：一个字不改
            with core.new_ydl({'quiet': True}) as ydl:
                pp = FFmpegPostProcessor(ydl)
                pp.basename = 'ffmpeg'
                pp.real_run_ffmpeg([(src, ['-f', 'mpegts'])], [(os.path.join(_TMP, 'post_out.mp4'), [])])
                self.assertEqual(calls[-1][0], [(src, ['-f', 'mpegts'])])

    def test_half_done_file_is_removed(self):
        """做到一半出错、被取消的文件没有用：删掉这一次写出来的；本来就在的不碰"""
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor, FFmpegPostProcessorError
        folder = tempfile.mkdtemp(dir=_TMP)
        src, new, old = (os.path.join(folder, x) for x in ('in.m4a', 'out.mp3', 'old.mp3'))
        for path in (src, old):
            with open(path, 'wb') as f:
                f.write(b'x')

        def half(pp, _inputs, outputs, **_kw):
            for path, _ in outputs:
                with open(path, 'wb') as f:
                    f.write(b'half')
            raise FFmpegPostProcessorError('boom')
        with mock.patch.object(FFmpegPostProcessor, 'real_run_ffmpeg', half), mock.patch.object(FFmpegPostProcessor, '_vd_ffprog', False, create=True):
            ffprog._install()
            for stop, error in ((False, FFmpegPostProcessorError), (True, core.yt().DownloadCancelled)):
                with core.new_ydl({'quiet': True, 'vd_post_progress': lambda d: None, 'vd_post_stop': lambda stop=stop: stop}) as ydl:
                    pp = FFmpegPostProcessor(ydl)
                    pp.basename = 'ffmpeg'
                    with self.assertRaises(error):
                        pp.real_run_ffmpeg([(src, [])], [(new, []), (old, [])])
                self.assertEqual(sorted(os.listdir(folder)), ['in.m4a', 'old.mp3'])

    def test_task_shows_progress(self):
        s = core_settings()
        updates = []
        m = core.DownloadManager(lambda: s, updates.append, lambda *a: None)
        opt = core.QualityOption('视频', 'HD', 'v+a', 'video', streams=[('v', 16), ('a', 8)])
        vid = core.ParsedVideo(url='u', info={'id': 'one', 'duration': 10}, title='x', platform='test', duration=10, uploader='', options=[opt])
        t = core.DownloadTask(vid, opt, _TMP)
        report = lambda steps, pp='FixupM3u8', tail=True: m._on_post_progress(t, {'pp': pp, 'steps': steps, 'size': 10000, 'tail': tail})
        report(self.STEPS)
        self.assertIsNone(t.post)                       # 还没开始后处理：不理
        with mock.patch.object(m, '_local_merge'):
            m._on_postprocess(t, {'status': 'started', 'postprocessor': 'FixupM3u8'})
        self.assertEqual((t.status, t.stage, t.post), (core.MERGING, '修复封装', None))
        updates.clear()
        report(self.STEPS)
        self.assertAlmostEqual(t.post, 0.6 * (1 - ffprog.TAIL))         # MP4 最后还要挪索引：留出那一截
        report(self.STEPS)
        self.assertEqual(len(updates), 1)                               # 数字没变不动界面
        t.video.info['duration'] = None
        report(self.STEPS.replace('5000', '9000'), pp='ExtractAudio')   # 转音频、又不知道多长：大小对不上，不拿它当进度
        self.assertAlmostEqual(t.post, 0.6 * (1 - ffprog.TAIL))
        report(self.STEPS.replace('5000', '9000'), tail=False)
        self.assertAlmostEqual(t.post, 0.9)
        t.section = (100, 105)                                          # 只下一段：按这一段的长度
        report(self.STEPS.replace('6000000', '4900000'), tail=False)
        self.assertAlmostEqual(t.post, 0.98)
        m._on_postprocess(t, {'status': 'finished', 'postprocessor': 'FixupM3u8', 'info_dict': {}})
        self.assertEqual((t.post, t.post_eta), (None, None))            # 后面的弹幕版、放字幕有自己的进度
        report(self.STEPS)
        self.assertIsNone(t.post)


class LiveTest(unittest.TestCase):
    """直播：清晰度按档位列出来（GitHub #25），录的时候文件名不重复、不和别的下载抢名额"""
    @staticmethod
    def info(**kw):
        def f(name, note, q, proto='https', codec='avc'):
            return {'format_id': name, 'format_note': note, 'quality': q, 'ext': 'flv' if proto == 'https' else 'mp4',
                    'url': 'http://x/' + name, 'protocol': proto, 'vcodec': codec}
        return core.tidy_live({
            'id': '1', 'title': '某某的直播 2026-12-12 04:27', 'is_live': True, 'extractor_key': 'BiliLive', 'extractor': 'BiliLive',
            'webpage_url': 'https://live.bilibili.com/1',
            'formats': [f('blue-1', '蓝光', 3), f('source-0', '原画', 4, codec='hevc'), f('source-4', '原画', 4), f('4K-1', '4K', 5),
                        f('high-1', '超清', 2), f('high-2', '超清', 2, 'm3u8_native')], **kw})

    def test_qualities(self):
        info = self.info()
        o = core.build_options(info)
        self.assertEqual([x.label for x in o if x.kind == 'video'], ['4K · H.264', '原画 · H.264', '蓝光 · H.264', '超清 · H.264'])
        self.assertEqual([x.format for x in o if x.kind == 'video'][1], 'source-4')        # 兼容优先：不选 H.265 那个
        self.assertEqual(core.short_summary(info, o), '正在直播 · 最高 4K')
        self.assertEqual(core.platform_name(info), 'B站')

    def test_tidy(self):
        info = self.info()
        self.assertEqual((info['title'], info['vd_title']), ('某某的直播',) * 2)
        self.assertEqual({f['ext'] for f in info['formats']}, {'ts'})
        # 不是直播的不动
        video = {'title': '第 1 天 2026-12-12 04:27', 'formats': [{'ext': 'mp4', 'vcodec': 'avc1'}]}
        self.assertEqual(core.tidy_live(dict(video)), video)

    def task(self, info):
        o = core.build_options(info)
        return core.DownloadTask(core.ParsedVideo(url='u', info=info, title=info['title'], platform='B站', duration=None,
                                                  uploader='', options=o), o[0], _TMP)

    @needs('yt_dlp')
    def test_file_name(self):
        s = core_settings()
        for title in ('某某的直播', '很长的标题' * 30):      # 标题长的时候 yt-dlp 加在后面的时间会被截掉，两次录的就重名了
            info = self.info()
            info.update(title=title + ' 2026-12-12 04:27', vd_title=title)
            for s.filename_template in ('title_quality', 'title', 'title_id', 'uploader_title'):
                tmpl = core.DownloadManager._outtmpl(self.task(info), s)
                with core.new_ydl({**core.base_options(s, core._Logger()), 'outtmpl': {'default': tmpl}}) as ydl:
                    name = os.path.basename(ydl.prepare_filename({**info, 'ext': 'ts'}))
                self.assertRegex(name, r'[^\d] \d{4}-\d\d-\d\d \d\d_\d\d_\d\d( \[.+\])?\.ts$')
                self.assertEqual(len(re.findall(r'\d{4}-\d\d-\d\d', name)), 1, name)

    def test_does_not_wait_for_a_slot(self):
        s = core_settings()
        s.max_concurrent = 1
        go = threading.Event()
        m = core.DownloadManager(lambda: s, lambda t: None, lambda *a: None)
        m._download = lambda t: (go.wait(5), setattr(t, 'status', core.DONE))
        video = {'id': '2', 'title': 'v', 'formats': [{'format_id': '1', 'ext': 'mp4', 'vcodec': 'avc1', 'height': 720, 'url': 'http://x'}]}
        a, b, live = self.task(dict(video)), self.task(dict(video)), self.task(self.info())
        for t in (a, b, live):
            m.add(t)
        self.assertEqual([t.status for t in (a, b, live)], [core.RUNNING, core.QUEUED, core.RUNNING])
        go.set()
        for _ in range(100):
            if b.status == core.DONE and m._running == 0:
                break
            time.sleep(0.05)
        self.assertEqual((b.status, m._running), (core.DONE, 0))

    def test_slot_is_given_back(self):
        """录的中途重新解析、对方正好下播（is_live 没了）：「同时下载几个」的名额不能算错"""
        s = core_settings()
        m = core.DownloadManager(lambda: s, lambda t: None, lambda *a: None)
        m._download = lambda t: (t.video.info.update(is_live=False), setattr(t, 'status', core.DONE))
        live = self.task(self.info())
        with mock.patch.object(m, '_schedule', wraps=m._schedule) as again:
            m.add(live)
            for _ in range(100):
                if live.status == core.DONE and again.call_count > 1:
                    break
                time.sleep(0.05)
        self.assertEqual((live.status, m._running), (core.DONE, 0))

    @needs('yt_dlp')
    def test_convert_failed(self):
        """录好了、没能转成 MP4：存成 .ts，不算失败，也不算「已暂停」（对方断开的那一刻点了「结束录制」的也一样）；不要了的就删掉"""
        s = core_settings()
        for stop, want in ((None, (core.DONE, ['a.ts'])), ('finish', (core.DONE, ['a.ts'])), ('cancel', (core.CANCELED, ['a.mp4']))):
            t = self.task(self.info())
            t.out_dir = out = tempfile.mkdtemp(dir=_TMP)

            class Ydl:
                __enter__, __exit__ = lambda me: me, lambda me, *_a: False
                prepare_filename = staticmethod(lambda _i: os.path.join(out, 'a.ts'))

                @staticmethod
                def process_ie_result(*_a, **_k):
                    for name in ('a.ts', 'a.mp4'):
                        with open(os.path.join(out, name), 'wb') as f:
                            f.write(b'x')
                    t._stop = stop
                    raise core.yt().DownloadError('Conversion failed!')
            m = core.DownloadManager(lambda: s, lambda _t: None, lambda *a: None)
            with mock.patch.object(core, 'new_ydl', lambda *_a: Ydl()), mock.patch.object(core, 'site_cookies_fresh'), \
                    mock.patch.object(core, 'pick_fast_urls', lambda *_a: []):
                m._download(t)
            self.assertEqual((t.status, sorted(os.listdir(out))), want, stop)

    @needs('yt_dlp')
    @needs_program('ffmpeg')
    def test_cover_moves_nothing(self):
        """录完转成 MP4、写上封面：目录在文件末尾，录到的画面不用往后挪。挪几个 GB 要好几分钟，挪到一半退出软件，后半段就花了，又没法重录"""
        folder = tempfile.mkdtemp(dir=_TMP)

        def ff(*args):
            return subprocess.run([_FFMPEG, '-v', 'error', *args], cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, check=True).stdout
        ff('-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=10:duration=3', '-f', 'lavfi', '-i', 'sine=duration=3', '-c:v', 'libx264', 'live.flv')
        ff('-i', 'live.flv', '-frames:v', '1', 'cover.jpg')

        def handler(h, _n):
            h.send_response(200)
            h.end_headers()                     # 不说有多大，发完就断开：对方下播了
            with open(os.path.join(folder, h.path[1:]), 'rb') as f:
                h.wfile.write(f.read())
        srv = _Server(handler)
        self.addCleanup(srv.close)
        site, s = f'http://127.0.0.1:{srv.port}/', core_settings()
        s.embed_cover = True
        info = {'id': '1', 'title': '某某的直播', 'is_live': True, 'extractor': 'generic', 'extractor_key': 'Generic', 'webpage_url': site,
                'thumbnail': site + 'cover.jpg', 'formats': [{'format_id': '0', 'ext': 'ts', 'vcodec': 'avc1', 'acodec': 'mp4a', 'url': site + 'live.flv'}]}
        t = self.task(info)
        t.out_dir = out = tempfile.mkdtemp(dir=_TMP)
        core.DownloadManager(lambda: s, lambda _t: None, lambda *a: None)._download(t)
        self.assertEqual((t.status, os.listdir(out), t.filepath[-4:]), (core.DONE, [os.path.basename(t.filepath)], '.mp4'), t.error)
        with open(t.filepath, 'rb') as f:
            data = f.read()
        self.assertLess(data.index(b'mdat'), data.index(b'moov'))
        self.assertIn(b'covr', data)
        self.assertEqual(*(ff('-i', name, '-map', '0:v:0', '-map', '0:a:0', '-f', 'md5', '-') for name in ('live.flv', t.filepath)))

    @needs('yt_dlp')
    def test_flv_address(self):
        """直播间网页里找到的 .flv 地址：服务器不说有多大的是直播，说了的是普通文件"""
        def handler(h, _n):
            whole = b'FLV' + bytes(4000)
            part = h.path == '/range.flv' and h.headers.get('Range')
            h.send_response(206 if part else 200)
            h.send_header('Content-Type', 'video/x-flv')
            if part:
                whole = whole[:2]
                h.send_header('Content-Range', 'bytes 0-1/4003')
            if h.path != '/live.flv':
                h.send_header('Content-Length', str(len(whole)))
            h.end_headers()
            h.wfile.write(whole)
            for _ in range(100 if h.path == '/live.flv' else 0):        # 一直有新内容，等对方断开
                time.sleep(0.05)
                h.wfile.write(whole)
        srv = _Server(handler)
        try:
            opts = core.base_options(core_settings(), core._Logger())
            got = {p: core.extract(opts, f'http://127.0.0.1:{srv.port}/{p}.flv') for p in ('live', 'range', 'file')}
        finally:
            srv.close()
        self.assertEqual({p: (bool(i.get('is_live')), i['formats'][0]['ext']) for p, i in got.items()},
                         {'live': (True, 'ts'), 'range': (False, 'flv'), 'file': (False, 'flv')})

    def test_not_saved_for_next_time(self):
        t = self.task(self.info())
        t.status = core.PAUSED
        self.assertEqual(task_store._snapshot([t]), [])             # 直播不能接着录：下次打开不恢复

    def test_hints(self):
        for raw, want in (('ERROR: [twitch:stream] x: The channel is not currently live', '现在没有在直播'),
                          ('ERROR: [youtube] x: This live event will begin in 3 hours.', '还没有开始播'),
                          ('ERROR: [youtube] x: Premieres in 2 hours', '还没有开始播'),
                          ('ERROR: [youtube] x: This live stream recording is not available.', '直播已经结束了')):
            self.assertTrue(core.friendly_error(Exception(raw))[0].startswith(want), raw)


@needs('yt_dlp')
class FfmpegDownloadTest(unittest.TestCase):
    """由 ffmpeg 下载的（片段、录直播）：要有进度，暂停、取消、结束录制马上生效。用一个假的 ffmpeg 代替"""
    FAKE = '''import sys, threading, time
mode = sys.argv[1]
quit = threading.Event()
threading.Thread(target=lambda: sys.stdin.read(1) == 'q' and quit.set(), daemon=True).start()
if mode == 'fail':
    print('[https @ 0] HTTP error 403 Forbidden', file=sys.stderr)
    sys.exit(1)
n = 0
while not quit.is_set() and not (mode == 'done' and n == 10):
    if mode != 'stall' or n < 3:
        n += 1
    print(f'total_size={n * 1000}\\nout_time_us={n * 1000000}\\nprogress=continue', flush=True)
    time.sleep(0.1)
'''

    def setUp(self):
        core.yt()
        ffdl.install()
        self.script = os.path.join(_TMP, 'fake_ffmpeg.py')
        with open(self.script, 'w', encoding='utf-8') as f:
            f.write(self.FAKE)
        p = mock.patch.object(ffdl, '_PROGRESS', [])        # 这几个参数是给真的 ffmpeg 的
        p.start()
        self.addCleanup(p.stop)
        self.seen = []

    def run_job(self, mode, info, stop=lambda: False, finish=None, stall=60):
        from yt_dlp.downloader import external
        test = self

        class FD:
            params = {'vd_should_stop': stop, 'vd_finish': finish}

            @staticmethod
            def undo_temp_name(name):
                return name.removesuffix('.part')

            @staticmethod
            def _hook_progress(d, _info):
                test.seen.append(d)
        ffdl._now.job = job = ffdl._Job(FD(), 'a.mp4.part', info)
        job.LIVE_STALL = stall
        try:
            with external.Popen([sys.executable, self.script, mode], stdin=subprocess.PIPE) as proc:
                try:
                    return proc.wait()
                except BaseException:
                    proc.kill()
                    raise
        finally:
            ffdl._now.job = None

    def test_section_progress(self):
        self.assertEqual(self.run_job('done', {'section_start': 100, 'section_end': 110}), 0)
        last = self.seen[-1]
        self.assertEqual(last['filename'], 'a.mp4')
        self.assertEqual(last['total_bytes_estimate'], 10000)        # 10 秒的片段、每秒 1000 字节
        self.assertGreater(last['downloaded_bytes'], self.seen[0]['downloaded_bytes'])
        self.assertTrue(any(d['speed'] and d['eta'] is not None for d in self.seen))

    def test_stops_at_once(self):
        t0 = time.monotonic()
        with self.assertRaises(core.yt().DownloadCancelled):
            self.run_job('forever', {'section_start': 0, 'section_end': 9999}, stop=lambda: time.monotonic() - t0 > 1)
        self.assertLess(time.monotonic() - t0, 4)

    def test_error_text(self):
        with self.assertRaises(core.yt().DownloadError) as e:
            self.run_job('fail', {'section_start': 0, 'section_end': 10})
        self.assertIn('HTTP Error 403: Forbidden', str(e.exception))        # 下载任务看到它会重新解析再试

    def test_live_finish_and_stall(self):
        t0 = time.monotonic()
        self.assertEqual(self.run_job('forever', {'is_live': True}, finish=lambda: time.monotonic() - t0 > 1), 0)
        self.assertGreater(self.seen[-1]['vd_seconds'], 2)
        t0 = time.monotonic()
        self.assertEqual(self.run_job('stall', {'is_live': True}, finish=lambda: False, stall=1), 0)       # 一直没有新数据：当成断了
        self.assertLess(time.monotonic() - t0, 6)


_FFMPEG = PROGRAMS['ffmpeg']


@needs('yt_dlp')
@needs_program('ffmpeg')
class SectionTroubleTest(unittest.TestCase):
    """剪一段（电脑版）碰上卡住、断开、缺片：接得上就接着下，接不上要报错。不能停在最后不动，也不能少了一截还说下好了"""

    @classmethod
    def setUpClass(cls):
        core.yt()
        folder = tempfile.mkdtemp(prefix='vd-cut-', dir=_TMP)
        run = [_FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=10', '-f', 'lavfi', '-i', 'sine', '-t', '20',
               '-c:v', 'libx264', '-preset', 'ultrafast', '-b:v', '1M', '-g', '10', '-c:a', 'aac', '-movflags', '+faststart', 'v.mp4']
        subprocess.run(run, check=True, stdin=subprocess.DEVNULL, cwd=folder)
        subprocess.run([_FFMPEG, '-v', 'error', '-i', 'v.mp4', '-c', 'copy', '-hls_time', '1', '-hls_list_size', '0',
                        '-hls_segment_filename', 's%02d.ts', 'list.m3u8'], check=True, stdin=subprocess.DEVNULL, cwd=folder)
        subprocess.run([_FFMPEG, '-v', 'error', '-i', 'v.mp4', '-c', 'copy', '-vn', '-movflags', '+faststart', 'a.m4a'],
                       check=True, stdin=subprocess.DEVNULL, cwd=folder)
        subprocess.run([_FFMPEG, '-v', 'error', '-i', 'v.mp4', '-c', 'copy', '-hls_time', '12', '-hls_list_size', '0',
                        '-hls_segment_filename', 'l%d.ts', 'long.m3u8'], check=True, stdin=subprocess.DEVNULL, cwd=folder)
        subprocess.run([_FFMPEG, '-v', 'error', '-i', 'v.mp4', '-c', 'copy', '-hls_time', '1', '-hls_list_size', '0', '-hls_segment_type', 'fmp4',
                        '-hls_segment_filename', 'f%02d.m4s', 'frag.m3u8'], check=True, stdin=subprocess.DEVNULL, cwd=folder)
        subprocess.run([_FFMPEG, '-v', 'error', '-i', 'v.mp4', '-c', 'copy', '-hls_time', '12', '-hls_list_size', '0', '-hls_segment_type', 'fmp4',
                        '-hls_segment_filename', 'g%d.m4s', 'big.m3u8'], check=True, stdin=subprocess.DEVNULL, cwd=folder)
        subprocess.run([_FFMPEG, '-v', 'error', '-i', 'v.mp4', '-c', 'copy', 'v.flv'], check=True, stdin=subprocess.DEVNULL, cwd=folder)
        for name, how in (('list.mpd', '1'), ('count.mpd', '0')):       # 后一个没有写每一片的时间，只写了一片多长：要哪一片是按编号算的
            subprocess.run([_FFMPEG, '-v', 'error', '-i', 'v.mp4', '-c', 'copy', '-f', 'dash', '-seg_duration', '1', '-use_timeline', how,
                            '-init_seg_name', 'i$RepresentationID$.m4s', '-media_seg_name', 'c$RepresentationID$-$Number%02d$.m4s', name],
                           check=True, stdin=subprocess.DEVNULL, cwd=folder)
        cls.files = {}
        for name in os.listdir(folder):
            with open(os.path.join(folder, name), 'rb') as f:
                cls.files[name] = f.read()

    def setUp(self):
        self.said, self.asked, self.times, self.gone, self.hold, self.how = [], [], 0, (), threading.Event(), ''
        self.srv = _Server(self.serve)
        self.addCleanup(self.srv.close)
        self.addCleanup(self.hold.set)
        real = ffdl.input_args

        def quick(formats, *rest):  # 等的时间都改短
            args = real(formats, *rest)
            return {k: [{'20000000': '2000000', '8': '1'}.get(x, x) for x in v] for k, v in args.items()}
        for p in (mock.patch.object(ffdl, 'input_args', quick), mock.patch.object(ffdl._Job, 'SAY', 0.5),
                  mock.patch.object(ffdl._Job, 'STALL', 3), mock.patch.object(core.DownloadManager, 'CUT_GAP', 0.2)):
            p.start()
            self.addCleanup(p.stop)

    def serve(self, h, _n):
        name = h.path.strip('/')
        data = self.files.get(name, b'')
        self.asked.append(name)
        if name == 'list.m3u8' and self.how == 'endless':
            data = data.replace(b'#EXT-X-ENDLIST', b'')
        if self.how[:4] == 'torn' and name in ('s00.ts', 'g0.m4s') or self.how[:4] == 'half' and name in ('s10.ts', 'f15.m4s', 'c0-11.m4s') and self.times or \
                self.how == 'crumb' and name == 'c0-06.m4s':
            self.times -= 1
            half = (300 if self.how == 'torn early' else 20_000) if name == 'g0.m4s' else {'crumb': 100, 'half bit': 100, 'half none': 0}.get(self.how, len(data) // 2)
            if self.how in ('half late', 'half bit'):       # 前面的已经写出一些了
                self.hold.wait(1)
            if self.how == 'half sound':        # 声音刚开了个头
                half = next(i for i in range(half - half % 188, len(data), 188) if data[i + 1] & 0x5f == 0x41 and data[i + 2] == 1) + 188
            h.send_response(200)                # 说有这么多，给一半就断
            h.send_header('Content-Length', str(len(data)))
            h.end_headers()
            h.wfile.write(data[:half])
            h.close_connection = True
            return
        if self.how == 'both' and self.asked.count(name) == {'v.mp4': 2, 'f05.m4s': 1, 's05.ts': 1, 'c1-05.m4s': 1}.get(name):      # 两路各断一次：声音的一片先断，画面的直链紧跟着断
            for _ in range(500):
                if name != 'v.mp4' or {'f05.m4s', 's05.ts', 'c1-05.m4s'} & {*self.asked}:
                    break
                self.hold.wait(0.02)
            self.hold.wait(0.1 * (name == 'v.mp4'))
            a = int(re.match(r'bytes=(\d+)', h.headers.get('Range', 'bytes=0-'))[1])
            h.send_response(206 if a else 200)
            h.send_header('Content-Length', str(len(data) - a))
            h.send_header('Content-Range', f'bytes {a}-{len(data) - 1}/{len(data)}')
            h.end_headers()
            h.wfile.write(data[a:a + (30_000 if name == 'v.mp4' else 1000)])
            h.close_connection = True
            return
        busy = self.how == 'busy' and self.times and name in ('v.mp4', 's10.ts')
        self.times -= busy
        if self.how == 'reset' and self.times and h.headers.get('Range', 'bytes=0-') != 'bytes=0-':      # 刚连上，一句话不说又断了
            self.times, h.close_connection = 0, True
            return
        if self.how == 'later':             # 从第七片起缺四片，每次重来都往后挪一片
            at = 6 + self.asked.count('list.m3u8')
            self.gone = {f's{n:02}.ts' for n in range(at, at + 4)}
            if name == f's{at:02}.ts':
                self.hold.wait(1)           # 等前面的写出来，看得到下了多少
        if name in self.gone or busy or not data or self.how == 'liar' and self.asked.count(name) > 9:      # 最后一项：测试用，免得一直要下去
            h.send_response(503 if busy else 404)
            h.send_header('Content-Length', '0')
            h.end_headers()
            return
        nolength = self.how in ('nolength', 'no sound', 'liar')         # 不让从中间读，也不说有多长。liar：说可以从中间读，其实每次都从头给
        m = re.match(r'bytes=(\d+)-(\d*)', h.headers.get('Range') or '') if not nolength else None
        a, z = (int(m[1]), min(int(m[2] or len(data)), len(data) - 1)) if m else (0, len(data) - 1)
        h.send_response(206 if m else 200)
        if self.how == 'liar':
            h.send_header('Accept-Ranges', 'bytes')
        if not nolength:
            h.send_header('Content-Length', str(z - a + 1))
        if m:
            h.send_header('Content-Range', f'bytes {a}-{z}/{len(data)}')
        h.end_headers()
        bad = len(data) * 6 // 10           # 这一段（第 5～18 秒）的中间
        if name == 'v.mp4' and a and self.times and self.how in ('hang', 'cut'):        # 从头要的那次只是读目录，不算
            self.times -= 1
            h.wfile.write(data[a:max(a, bad)])
            if self.how == 'hang':
                h.wfile.flush()
                self.hold.wait(30)
            h.close_connection = True
            return
        if name == 's10.ts' and self.how == 'hang' and self.times:          # 剪到中间，这一片连着却不给数据
            self.times -= 1
            h.wfile.write(data[:20_000])
            h.wfile.flush()
            self.hold.wait(30)
            h.close_connection = True
            return
        if name == 'v.mp4' and self.how == 'nolength' and self.times:       # 没说有多长，传到一半就断：ffmpeg 看不出来
            self.times -= 1
            data = data[:bad]
        if name == 'a.m4a' and self.how == 'no sound' and self.times:       # 声音还没到要剪的地方就断了
            self.times -= 1
            data = data[:len(data) * 15 // 100]
        if self.how[:4] == 'down' and self.times and name in ('s07.ts', 's08.ts', 's09.ts'):     # 断了一下网
            self.times -= 1
            h.close_connection = True
            return
        if self.how == 'down twice' and self.asked.count('list.m3u8') == 2 or self.how == 'down for good' and self.asked.count('list.m3u8') > 1:
            h.close_connection = True           # 从头再剪的时候网还没好：一连上就被重置
            h.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('hh' if os.name == 'nt' else 'ii', 1, 0))
            h.connection._real_close()
            return
        if name == 'a.m4a' and self.how == 'pieces':                        # 声音每条连接只给一点就断
            z, h.close_connection = min(z, a + 15_000), True
        if name == 's12.ts' and self.how in ('slow', 'pieces'):             # 已经写出一些了，声音再断
            self.hold.wait(2)
        if name == 'f17.m4s' and self.how == 'half late':                   # 前两片就坏了：发现了就停，不等后面的
            self.hold.wait(1)
        h.wfile.write(data[a:z + 1])

    def cut(self, how='', times=0, name='v.mp4', gone=(), section=(5, 18), audio='', length=20, convert=''):
        self.how, self.times, self.gone = how, times, gone
        self.asked.clear()
        base = f'http://127.0.0.1:{self.srv.port}/'
        kind = {'m3u8': 'm3u8_native' if section else 'm3u8', '.mpd': 'http_dash_segments'}         # 写成 m3u8 的，整个下载也交给 ffmpeg
        f = [{'format_id': 'x', 'url': base + name, 'ext': 'mp4', 'vcodec': 'avc1', 'acodec': 'none' if audio else 'mp4a', 'protocol': kind.get(name[-4:], 'http')}]
        if audio:
            f.append({'format_id': 'y', 'url': base + audio, 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a', 'protocol': kind.get(audio[-4:], 'http'),
                      'manifest_stream_number': int(audio.endswith(('.mpd', '.m3u8')))})
        info = {'id': 'v1', 'title': '测试', 'webpage_url': base + name, 'extractor': 'generic', 'extractor_key': 'Generic', 'duration': length, 'formats': f}
        opt = core.QualityOption('原画', '原画', '+'.join(x['format_id'] for x in f), 'audio' if convert else 'video', streams=[(x['format_id'], 0) for x in f], convert=convert)
        v = core.ParsedVideo(url=base + name, info=info, title='测试', platform='网页', duration=length, uploader='', options=[opt])
        mgr = core.DownloadManager(lambda: core_settings(), lambda t: self.said.append(t.retry), lambda lv, m: None)
        mgr._download_extras = lambda t, lg: None
        mgr._reparse = lambda t, i, lg: self.asked.append('重新解析') or i
        wait, self.waits = mgr._wait, []
        mgr._wait = lambda t, seconds: self.waits.append(round(seconds, 1)) or wait(t, seconds)
        task = core.DownloadTask(v, opt, tempfile.mkdtemp(dir=_TMP))
        task.section = section
        mgr._download(task)
        if task.status != core.DONE:
            return task, b''
        with open(task.filepath, 'rb') as f:
            return task, f.read()

    def test_whole_download_goes_on(self):
        """剪过一段以后，整个下载由 ffmpeg 下的（X 的 Space 回放）：断一下、缺几片，照样下完，说一声；这种没有人会从头再来，不能报失败"""
        ffdl.install()
        whole = self.cut(name='list.m3u8', section=None)
        self.assertEqual((whole[0].status, whole[0].note), (core.DONE, ''))
        for how, piece in ('half', 's10.ts'), ('down', 's07.ts'):
            with self.subTest(how):
                task, data = self.cut(how, 1, name='list.m3u8', section=None)
                self.assertEqual((task.status, task.note[:16], task.error, self.asked.count(piece)), (core.DONE, '有 1 小段视频一直下不下来，已', '', 1))
                self.assertGreater(len(data), len(whole[1]) // 2)
        task, _ = self.cut('half', 1, name='frag.m3u8', section=None)       # fMP4 分片断在半路，后面的全没了：不能说「缺了 1 小段」
        self.assertEqual((task.status, task.error[:10]), (core.FAILED, '服务器给的数据不完整'))
        task, data = self.cut(name='list.m3u8', section=None, gone={'s03.ts', 's06.ts', 's09.ts', 's12.ts'})
        self.assertEqual((task.status, task.note, task.error), (core.DONE, '服务器上缺了 4 小段视频，已跳过', ''))
        self.assertGreater(len(data), len(whole[1]) // 2)

    def test_stuck_or_dropped_once(self):
        whole = self.cut()[1]
        self.assertGreater(len(whole), 500_000)
        for how in ('hang', 'cut', 'reset'):
            with self.subTest(how):
                self.said.clear()
                task, data = self.cut(how, 1)
                self.assertEqual((task.status, task.note, self.times), (core.DONE, '', 0))
                self.assertTrue(data == whole, len(data))           # 接着断的地方下：不多不少
                self.assertEqual('网络没有反应，正在重新连接' in self.said, how == 'hang')
                self.assertNotIn('这一段没有下全，正在从头再剪', self.said)

    def test_stuck_or_dropped_for_good(self):
        for how, want in (('hang', '网络连接失败'), ('cut', '服务器给的数据不完整')):
            with self.subTest(how), mock.patch.object(ffdl._Job, 'STALL', 1.5):
                began = time.monotonic()
                task, _ = self.cut(how, 99)
                self.assertEqual((task.status, task.error[:len(want)]), (core.FAILED, want))
                self.assertLess(time.monotonic() - began, 40)       # 平时几秒，以前一直等下去

    def test_server_without_length(self):
        """服务器没说有多长，剪到结尾：正常下完 ffmpeg 也说没给完，不能当成断了"""
        task, data = self.cut('nolength', section=(5, 20))
        self.assertEqual((task.status, task.error), (core.DONE, ''))
        self.assertTrue(data == self.cut(section=(5, 20))[1], len(data))

    def test_server_without_ranges(self):
        """服务器不让从中间读：FLV 会从头读到要剪的地方，剪得出来。嘴上说可以、其实每次都从头给的，ffmpeg 会没完没了地重连，马上报错"""
        whole = self.cut(name='v.flv')[1]
        task, data = self.cut('nolength', name='v.flv')
        self.assertEqual((task.status, task.note, task.error), (core.DONE, '', ''))
        self.assertGreater(len(data), len(whole) * 0.8)              # 画面从下一个关键帧开始，会少一点
        for section in (5, 18), (0, 18):
            with self.subTest(section=section):
                task, _ = self.cut('liar', section=section)
                self.assertEqual((task.status, task.error[:9]), (core.FAILED, '这一段里什么也没有'), (task.error_raw, self.asked))

    def test_cut_short_without_a_word(self):
        """没说有多长、传到一半就断：ffmpeg 当成到头了，剪出来少一大截还算下好了。从头再剪；两次都到同一个地方，就是服务器上只有这么多"""
        whole = self.cut(section=(5, 20))[1]
        task, data = self.cut('nolength', 1, section=(5, 20))
        self.assertEqual((task.status, task.note, task.error, self.asked.count('v.mp4'), self.waits), (core.DONE, '', '', 2, [0.2]))
        self.assertTrue(data == whole, (len(data), len(whole)))
        task, data = self.cut('nolength', 99, section=(5, 20))
        self.assertEqual((task.status, task.error, self.asked.count('v.mp4')), (core.DONE, '', 2))
        self.assertRegex(task.note, '^服务器给的内容不够长，这一段只剪到前 [5-9] 秒$')
        self.assertGreater(len(data), 300_000)

    def test_video_shorter_than_it_says(self):
        """标的比实际的长：剪得到多少给多少，说一声；选的这一段全在外面，不能给一个空文件"""
        task, data = self.cut(section=(5, 35), length=40)
        self.assertEqual((task.status, task.note, task.error), (core.DONE, '服务器给的内容不够长，这一段只剪到前 15 秒', ''))
        self.assertTrue(data == self.cut(section=(5, 20))[1], len(data))
        for name in 'v.mp4', 'list.mpd', 'list.m3u8':                # 再来几遍也一样，不用从头再剪。HLS 找不到这个时间，会从头给
            with self.subTest(name):
                task, _ = self.cut(name=name, section=(35, 38), length=50)
                self.assertEqual((task.status, task.error[:9], self.asked.count(name)), (core.FAILED, '这一段里什么也没有', 2 if name == 'v.mp4' else 1), self.asked)

    def test_network_down_for_a_moment(self):
        """剪 HLS 时断了一下网：ffmpeg 把那几片都跳过去了，不会回头补。缺得多的从头再剪一次就全了"""
        whole = self.cut(name='list.m3u8')[1]
        for times in (3, 1):
            with self.subTest(times):
                task, data = self.cut('down', times, name='list.m3u8')
                self.assertEqual((task.status, task.note, task.error, self.times), (core.DONE, '', '', 0))
                self.assertTrue(data == whole, (len(data), len(whole)))
        task, data = self.cut('down twice', 3, name='list.m3u8')
        self.assertEqual((task.status, task.note, task.error, self.asked.count('list.m3u8')), (core.DONE, '', '', 3))
        self.assertTrue(data == whole, (len(data), len(whole)))
        task, _ = self.cut('down for good', 3, name='list.m3u8')
        self.assertEqual((task.status, task.error[:6], self.asked.count('list.m3u8')), (core.FAILED, '网络连接失败', 3))
        with mock.patch.object(ffdl._Job, 'REDO', -1):          # 已经下了好几分钟的，只缺一片就不从头再来了
            task, data = self.cut('down', 1, name='list.m3u8', section=(0, 18))
        self.assertEqual((task.status, task.note[:8], self.asked.count('s05.ts')), (core.DONE, '有 1 小段视频', 1))

    def test_server_is_busy(self):
        """服务器一时出错（503）：过一会儿再要一次就好了。一直这样的才算失败，缺的那片也不能说成「服务器上没有」"""
        for name in ('v.mp4', 'list.m3u8'):
            with self.subTest(name):
                task, data = self.cut('busy', 1, name=name)
                self.assertEqual((task.status, task.note, task.error, self.times), (core.DONE, '', '', 0))
                self.assertTrue(data == self.cut(name=name)[1], len(data))
        task, _ = self.cut('busy', 99, name='list.m3u8')
        self.assertEqual((task.status, task.note[:14]), (core.DONE, '有 1 小段视频一直下不下来'))
        task, _ = self.cut('busy', 99)
        self.assertEqual((task.status, task.error[:10]), (core.FAILED, '网站的服务器出错了：'))

    def test_last_piece_is_gone(self):
        """HLS 的最后一片没了，剪到结尾：ffmpeg 自己会崩溃。和整个下载时一样，跳过它，说一声"""
        task, data = self.cut(name='list.m3u8', section=(5, 20), gone={'s19.ts'})
        self.assertEqual((task.status, task.note, task.error), (core.DONE, '服务器上缺了 1 小段视频，已跳过', ''))
        self.assertGreater(len(data), 500_000)
        task, _ = self.cut(name='long.m3u8', section=(5, 20), gone={'l1.ts'})       # 一片八秒：知道缺的是哪一片，就不说「内容不够长」
        self.assertEqual((task.status, task.note, task.error), (core.DONE, '服务器上缺了 1 小段视频，已跳过', ''))

    def test_playlist_without_an_end(self):
        """列表里没有结束标记，剪到结尾：ffmpeg 当成直播，一直等下一片"""
        whole = self.cut(name='list.m3u8', section=(5, 20))[1]
        began = time.monotonic()
        task, data = self.cut('endless', name='list.m3u8', section=(5, 20))
        self.assertEqual((task.status, task.note), (core.DONE, ''))
        self.assertAlmostEqual(len(data), len(whole), delta=2000)       # 声音可能差一帧
        self.assertLess(time.monotonic() - began, 40)       # 平时几秒，以前要重读一千次列表
        whole = self.cut(name='list.m3u8', section=(0, 8))[1]
        task, data = self.cut('endless', name='list.m3u8', section=(0, 8))
        self.assertEqual((task.status, task.note), (core.DONE, ''))
        self.assertTrue(data == whole, (len(data), len(whole)))         # 从头剪：以前拿到的是最后三片

    def test_long_pieces_start_where_asked(self):
        """HLS 一片十几秒，从这一片的后半段剪起：以前剪出来的早了一整片"""
        def first_frame(section, name):
            _, data = self.cut(name=name, section=section)
            p = os.path.join(tempfile.mkdtemp(dir=_TMP), 'x.mp4')
            with open(p, 'wb') as f:
                f.write(data)
            return subprocess.run([_FFMPEG, '-v', 'error', '-i', p, '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray', '-'],
                                  stdin=subprocess.DEVNULL, capture_output=True).stdout
        want = first_frame((11, 18), 'list.m3u8')
        self.assertEqual(len(want), 320 * 180)
        self.assertTrue(first_frame((11, 18), 'long.m3u8') == want)

    def test_missing_pieces_are_told(self):
        task, data = self.cut(name='list.m3u8', gone={'s10.ts'})
        self.assertEqual((task.status, task.note, self.asked.count('s05.ts')), (core.DONE, '服务器上缺了 1 小段视频，已跳过', 1))     # 服务器说没有的，再来一次也没有
        self.assertGreater(len(data), 400_000)
        task, _ = self.cut(name='list.m3u8', section=(10.2, 10.8), gone={'s10.ts'})
        self.assertEqual((task.status, task.error), (core.FAILED, '资源不存在 (404)'))       # 只剪这一片里的一点：什么都没有
        task, _ = self.cut('slow', name='list.m3u8', gone={f's{n:02}.ts' for n in (7, 8, 9, 10)})
        self.assertEqual((task.status, task.error), (core.FAILED, '资源不存在 (404)'))       # 中间少了一大截：不算下好了
        # 换过两次地址还是这样就停。缺的已经太多，后面的不用再下
        self.assertEqual([self.asked.count(x) for x in ('重新解析', 's05.ts', 's14.ts')], [2, 3, 0], self.asked)
        task, _ = self.cut('later', name='list.m3u8')               # 每次都多下一点，不算有进展：不能没完没了地重新解析
        self.assertEqual((task.status, self.asked.count('重新解析')), (core.FAILED, 2))
        task, _ = self.cut(name='list.m3u8', section=(5, 14), gone={'s07.ts', 's09.ts'})
        self.assertEqual(task.status, core.FAILED)                  # 只剪 9 秒，缺两片就少了一大半

    def test_missing_pieces_are_counted_afresh(self):
        """剪完缺了一片，取音轨时又失败了，点重试：每次都从头剪，这回全了就不能还说缺"""
        real, broke = core.DownloadManager._extract_audio, []

        def extract(mgr, task, path):
            if not broke:
                broke.append(mgr)
                raise RuntimeError('提取失败')
            return real(mgr, task, path)
        for gone, note in ((), ''), ({'s12.ts'}, '服务器上缺了 1 小段视频，已跳过'):
            with self.subTest(gone=gone), mock.patch.object(core.DownloadManager, '_extract_audio', extract):
                broke.clear()
                task, _ = self.cut(name='list.m3u8', gone={'s10.ts'}, convert='m4a')
                self.assertEqual((task.status, task.error, len(task._frag.missing)), (core.FAILED, '提取失败', 1))
                self.gone = gone
                broke[0]._download(task)
                self.assertEqual((task.status, task.note, self.asked.count('list.m3u8')), (core.DONE, note, 2))

    def test_missing_pieces_before_the_section(self):
        """ffmpeg 打开时从头读几片认格式：开头的没了（广告被拦），和要剪的这一段没有关系"""
        whole = self.cut(name='list.m3u8', section=(10, 18))[1]
        task, data = self.cut(name='list.m3u8', section=(10, 18), gone={'s00.ts', 's01.ts', 's02.ts', 's03.ts'})
        self.assertEqual((task.status, task.note, task.error), (core.DONE, '', ''))
        self.assertAlmostEqual(len(data), len(whole), delta=2000)
        task, data = self.cut('torn', name='list.m3u8', section=(10, 18))
        self.assertEqual((task.status, task.note, task.error), (core.DONE, self.MAYBE, ''))     # 是全的，可 ffmpeg 没说断的是哪一片
        self.assertAlmostEqual(len(data), len(whole), delta=2000)
        task, _ = self.cut(name='list.m3u8', section=(0, 13), gone={'s00.ts'})
        self.assertEqual((task.status, task.note), (core.DONE, '服务器上缺了 1 小段视频，已跳过'))        # 从头剪的照样要说

    def test_sound_that_reconnects_is_whole(self):
        """画面是 HLS，声音是另一条直链：声音断了 ffmpeg 会从断的地方接着要，不是缺片"""
        whole = self.cut(name='list.m3u8', audio='a.m4a')[1]
        task, data = self.cut('pieces', name='list.m3u8', audio='a.m4a')
        self.assertGreater(self.asked.count('a.m4a'), 6)
        self.assertEqual((task.status, task.note, task.error, self.asked.count('s05.ts')), (core.DONE, '', '', 1))
        self.assertAlmostEqual(len(data), len(whole), delta=2000)

    def test_one_side_ends_early(self):
        """画面、声音分开的，只有一路断了：ffmpeg 最后报的是长的那一路，要量一下短的"""
        whole = self.cut(audio='a.m4a')[1]
        task, data = self.cut('nolength', 1, audio='a.m4a')         # 服务器没说有多长，画面传到一半就断
        self.assertEqual((task.status, task.note, task.error), (core.DONE, '', ''))
        self.assertTrue(data == whole, (len(data), len(whole)))
        task, data = self.cut('no sound', 1, audio='a.m4a')         # 声音在到这一段之前就断了，一点都没有：也从头再剪
        self.assertEqual((task.status, task.note, task.error, self.asked.count('a.m4a')), (core.DONE, '', '', 2))
        self.assertTrue(data == whole, (len(data), len(whole)))
        task, _ = self.cut('nolength', 99, audio='a.m4a')
        self.assertEqual((task.status, task.note, task.error), (core.DONE, '服务器给的内容不够长，这一段只剪到前 7 秒', ''))
        task, _ = self.cut('torn early', name='big.m3u8', audio='a.m4a', section=(13, 19))      # 开头那片总是断：画面一点都没有
        self.assertEqual((task.status, task.note[:16], task.error), (core.DONE, '服务器给的内容不够长，这一段只剪', ''))
        for audio, piece in ('frag.m3u8', 'f05.m4s'), ('list.m3u8', 's05.ts'), ('list.mpd', 'c1-05.m4s'):       # 两路都断了一次：画面自己接上了，声音的不能忘
            whole = self.cut(audio=audio)[1]
            task, data = self.cut('both', audio=audio)
            self.assertEqual((task.status, task.note, task.error, self.asked.count(piece)), (core.DONE, '', '', 2))
            self.assertTrue(data == whole, (audio, len(data), len(whole)))

    def test_stuck_piece_starts_over(self):
        """HLS 有一片连着却不给数据：ffmpeg 不会自己换一条连接，从头再剪一次就好了；一直这样才报错"""
        whole = self.cut(name='list.m3u8')[1]
        self.said.clear()
        task, data = self.cut('hang', 1, name='list.m3u8')
        self.assertEqual((task.status, task.note, task.error, self.asked.count('s05.ts')), (core.DONE, '', '', 2))
        self.assertTrue(data == whole, (len(data), len(whole)))
        self.assertIn('网络没有反应，正在重新连接', self.said)
        with mock.patch.object(ffdl._Job, 'STALL', 1.5):
            task, _ = self.cut('hang', 99, name='list.m3u8')
        self.assertEqual((task.status, task.error[:6], self.asked.count('s05.ts')), (core.FAILED, '网络连接失败', 3))

    MAYBE = '有 1 小段视频一直下不全，成品里可能少了几秒；想要完整的可以过会儿重新下载'

    def test_piece_that_breaks_halfway(self):
        """HLS 有一片给一半就断：从头再剪一次就好了。每次都断的说一声；声音断在一帧的中间，ffmpeg 自己会报错退出，一样从头再剪"""
        whole = self.cut(name='list.m3u8')[1]
        for how, again, status, text in (('half', 2, core.DONE, '有 1 小段视频一直下不下来'), ('half sound', 3, core.FAILED, '服务器给的数据不完整')):
            with self.subTest(how):
                task, data = self.cut(how, 1, name='list.m3u8')
                self.assertEqual((task.status, task.note, task.error, self.asked.count('s10.ts')), (core.DONE, '', '', 2))
                self.assertTrue(data == whole, (len(data), len(whole)))
                task, _ = self.cut(how, 99, name='list.m3u8')
                self.assertEqual((task.status, (task.note or task.error)[:len(text)], self.asked.count('s10.ts')), (status, text, again))
        whole = self.cut(name='frag.m3u8')[1]
        for how in 'half', 'half late':                             # fMP4 分片：ffmpeg 不说哪里坏了，断的地方往后全读错位
            with self.subTest(how, name='frag.m3u8'):
                task, data = self.cut(how, 1, name='frag.m3u8')
                self.assertEqual((task.status, task.note, task.error, self.asked.count('f15.m4s')), (core.DONE, '', '', 2))
                self.assertTrue(data == whole, (len(data), len(whole)))

    def test_piece_that_always_breaks_halfway(self):
        """有一片每次都只给一半。TS、DASH 只少这一片，说一声；fMP4 分片的 HLS 后面全读错位了，不能也说「缺了 1 小段」"""
        for name, piece, how, section in (('list.m3u8', 's10.ts', 'half', (5, 18)), ('list.m3u8', 's10.ts', 'half late', (0, 18)),
                                          ('list.mpd', 'c0-11.m4s', 'half', (5, 18)), ('list.mpd', 'c0-11.m4s', 'half late', (0, 18))):
            with self.subTest(name=name, how=how):
                task, data = self.cut(how, 99, name=name, section=section)
                self.assertEqual((task.status, task.note[:16], task.error, self.asked.count(piece)), (core.DONE, '有 1 小段视频一直下不下来，已', '', 2))
        for how, section in ('half', (5, 18)), ('half late', (5, 18)), ('half', (0, 18)):
            with self.subTest(name='frag.m3u8', how=how, section=section):
                task, _ = self.cut(how, 99, name='frag.m3u8', section=section)
                self.assertEqual((task.status, task.error[:10], self.asked.count('f15.m4s')), (core.FAILED, '服务器给的数据不完整', 3))
                if how == 'half late':
                    self.assertEqual(self.asked.count('f18.m4s'), 0)
        for name, piece, how in ('list.mpd', 'c0-11.m4s', 'half bit'), ('frag.m3u8', 'f15.m4s', 'half none'):     # 只给一点点、一点都没给：ffmpeg 只说断了，没有错位，只少这一片
            with self.subTest(name=name, how=how):
                task, data = self.cut(how, 99, name=name)
                self.assertGreater(len(data), 500_000)
                self.assertEqual((task.status, task.note[:16], task.error, self.asked.count(piece)), (core.DONE, '有 1 小段视频一直下不下来，已', '', 2))
        whole = self.cut(name='big.m3u8', section=(13, 19))[1]      # 断的是打开时读的那一片，用不着：该有的都有
        task, data = self.cut('torn', name='big.m3u8', section=(13, 19))
        self.assertEqual((task.status, task.note, task.error), (core.DONE, '', ''))
        self.assertTrue(data == whole, (len(data), len(whole)))
        whole = self.cut(name='list.mpd')[1]                        # 每次只给开头一点点：ffmpeg 不说少了什么
        task, data = self.cut('crumb', name='list.mpd')
        self.assertLess(len(data), len(whole) - 50_000)
        self.assertEqual((task.status, task.note, task.error, self.asked.count('c0-06.m4s')), (core.DONE, self.MAYBE, '', 2))

    def test_missing_dash_pieces_are_told(self):
        """DASH 少一片，ffmpeg 换一句话说"""
        whole = self.cut(name='list.mpd')
        self.assertEqual((whole[0].status, whole[0].note), (core.DONE, ''))
        task, _ = self.cut(name='list.mpd', gone={'c0-11.m4s'})
        self.assertEqual((task.status, task.note), (core.DONE, '服务器上缺了 1 小段视频，已跳过'))
        task, _ = self.cut(name='list.mpd', gone={f'c0-{n:02}.m4s' for n in range(8, 14)})
        self.assertEqual((task.status, task.error), (core.FAILED, '资源不存在 (404)'))
        # 开头那几片，打开时要一次、开始剪又要一次：不能算成两倍
        task, _ = self.cut(name='list.mpd', section=(5, 20), audio='list.mpd', gone={'c0-06.m4s'})
        self.assertEqual((task.status, task.note, task.error), (core.DONE, '服务器上缺了 1 小段视频，已跳过', ''))

    def test_numbered_dash_to_the_end(self):
        """DASH 的片按编号算，剪到结尾时 ffmpeg 会多要一片（404）：该有的都有了，不能当成缺了、更不能当成下载失败"""
        whole = self.cut(name='list.mpd', section=(5, 20))[1]
        for gone, note in ((), ''), ({'c0-20.m4s'}, '服务器上缺了 1 小段视频，已跳过'):
            with self.subTest(gone=gone):
                task, data = self.cut(name='count.mpd', section=(5, 20), gone=gone)
                self.assertEqual((task.status, task.note, task.error), (core.DONE, note, ''), self.asked)
                self.assertIn('c0-21.m4s' if not gone else 'c0-20.m4s', self.asked)
                self.assertAlmostEqual(len(data), len(whole), delta=200_000 if gone else 2000)
        task, _ = self.cut(name='list.mpd', section=(0, 20), gone={'c0-19.m4s', 'c0-20.m4s'})        # 真的缺了最后两片：两片都算上
        self.assertEqual((task.status, task.note, task.error), (core.DONE, '服务器上缺了 2 小段视频，已跳过', ''))

    def test_when_to_give_up(self):
        """还没开始出数据时：直链自己有时限，服务器不让从中间读的，从头读到这一段要很久，不能打断；HLS 没有，等太久就不等了。
        电脑睡了一觉，从醒来重新算"""
        from yt_dlp.utils import DownloadError

        def job(protocol, ago, seen=0.25, pos=0.0):
            j = ffdl._Job(mock.Mock(params={'vd_should_stop': lambda: False}), 'x.part', {'protocol': protocol, 'section_start': 100, 'section_end': 110})
            now = time.monotonic()
            j.began = j.fresh = j.moved = now - ago
            j.seen, j.pos = now - seen, pos
            return j
        job('https', 1000).check(None)
        for protocol, ago, pos in (('m3u8_native', 16, 0), ('http_dash_segments', 16, 0), ('https', 4, 2.0), ('m3u8_native', 4, 2.0)):
            with self.subTest(protocol, pos=pos), self.assertRaisesRegex(DownloadError, 'timed out'):
                job(protocol, ago, pos=pos).check(None)
        job('m3u8_native', 14).check(None)
        slow = job('m3u8_native', 5, pos=2.0)       # 网很慢，等了 4 秒才有第一点数据：后面隔 5 秒没动静还不算停住
        slow.first = 4.0
        slow.check(None)
        slept = job('https', 4000, seen=3999, pos=2.0)
        slept.check(None)
        slept.check(None)
        again = job('m3u8_native', 16)              # 第一次等了 15 秒没有数据，可能是网太慢：第二次等 30 秒
        again.cut = {'waits': 2}
        again.check(None)
        again.moved -= 15
        with self.assertRaisesRegex(DownloadError, 'timed out'):
            again.check(None)
        self.assertEqual(again.cut, {'waits': 3})
        crawl = job('m3u8_native', 9, pos=2.0)      # 十几秒才多一帧的：有数据，但是不算往前走
        crawl.mark, moved = 2.0, crawl.moved
        crawl.read(io.BytesIO(b'out_time_us=2300000\n'))
        self.assertEqual((crawl.pos, crawl.moved, crawl.fresh > moved), (2.3, moved, True))
        crawl.read(io.BytesIO(b'out_time_us=2600000\n'))
        self.assertGreater(crawl.moved, moved)
        for ago, pos, first, said in ((2, 0, 0, []), (4, 0, 0, ['还没读到要剪的地方：网络很慢，或者没有反应']), (1, 2.0, 0.1, [None]), (1, 2.0, 0.8, [])):
            with self.subTest(ago=ago, pos=pos, first=first):       # 一片要下很久的，平常就隔那么久才有一次数据，不能说没有反应
                quiet, told = job('m3u8_native', ago, pos=pos), []
                quiet.first, quiet.fd.params['vd_on_stall'] = first, lambda text=None: told.append(text)
                quiet.check(None)
                quiet.check(None)
                self.assertEqual(told, said)


@needs('yt_dlp')
@needs_program('ffmpeg')
class DolbyVisionMergeTest(unittest.TestCase):
    """电脑版合并杜比视界：ffmpeg 默认会悄悄丢掉杜比视界标记（dvvC），存下来就只是普通 HDR"""

    @staticmethod
    def mark(data):
        """给普通 H.265 的 MP4 加上杜比视界标记（规格 8，能当 HLG 放）"""
        b = bytearray(data)
        boxes, at, end = [], 0, len(b)
        for name in (b'moov', b'trak', b'mdia', b'minf', b'stbl', b'stsd', b'hvc1'):
            while bytes(b[at + 4:at + 8]) != name:
                at += struct.unpack('>I', b[at:at + 4])[0]
                assert at < end
            end = at + struct.unpack('>I', b[at:at + 4])[0]
            boxes.append(at)
            at += 16 if name == b'stsd' else 8
        box = struct.pack('>I4s', 32, b'dvvC') + bytes([1, 0, 8 << 1, 4 << 3 | 0b101, 4 << 4]) + bytes(19)
        b[end:end] = box
        for i in boxes:
            b[i:i + 4] = struct.pack('>I', struct.unpack('>I', b[i:i + 4])[0] + len(box))
        return bytes(b)

    def setUp(self):
        core.yt()
        ffprog.install()
        self.dir = tempfile.mkdtemp(prefix='vd-dv-', dir=_TMP)
        self.files, self.asked = {}, []
        frag = ['-movflags', '+frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4']
        for name, args in (('v.mp4', ['testsrc2=size=160x90:rate=10', '-t', '4', '-pix_fmt', 'yuv420p10le', '-c:v', 'libx265',
                                      '-x265-params', 'log-level=error:keyint=10', '-tag:v', 'hvc1']),
                           ('a.m4a', ['sine=duration=4', '-c:a', 'aac'])):
            out = os.path.join(self.dir, name)
            subprocess.run([_FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', *args, *frag, out], check=True, stdin=subprocess.DEVNULL)
            with open(out, 'rb') as f:
                self.files[name] = f.read()
            os.remove(out)
        self.files['v.mp4'] = self.mark(self.files['v.mp4'])
        self.srv = _Server(self.serve)
        self.addCleanup(self.srv.close)

    def serve(self, h, _n):
        data = self.files[h.path.strip('/')]
        self.asked.append(h.path)
        m = re.match(r'bytes=(\d+)-(\d*)', h.headers.get('Range') or '')
        a, z = (int(m[1]), min(int(m[2] or len(data)), len(data) - 1)) if m else (0, len(data) - 1)
        h.send_response(206 if m else 200)
        h.send_header('Accept-Ranges', 'bytes')
        h.send_header('Content-Length', str(z - a + 1))
        if m:
            h.send_header('Content-Range', f'bytes {a}-{z}/{len(data)}')
        h.end_headers()
        try:
            h.wfile.write(data[a:z + 1])
        except OSError:
            pass

    def prepare(self, update=lambda t: None):
        url = f'http://127.0.0.1:{self.srv.port}/'
        info = {'id': 'v1', 'title': '测试', 'webpage_url': url, 'extractor': 'generic', 'extractor_key': 'Generic', 'duration': 4,
                'formats': [{'format_id': 'a', 'url': url + 'a.m4a', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a.40.2'},
                            {'format_id': 'v', 'url': url + 'v.mp4', 'ext': 'mp4', 'vcodec': 'dvh1.08.01', 'acodec': 'none'}]}
        opt = core.QualityOption('杜比视界', '杜比视界', 'v+a', 'video', streams=[('v', 0), ('a', 0)])
        v = core.ParsedVideo(url=url, info=info, title='测试', platform='网页', duration=4, uploader='', options=[opt])
        mgr = core.DownloadManager(lambda: core_settings(), update, lambda lv, m: None)
        mgr._download_extras = lambda t, lg: None
        return mgr, core.DownloadTask(v, opt, self.dir)

    def download(self, section=None, precise=False, files=1):
        mgr, t = self.prepare()
        t.section, t.precise = section, precise
        mgr._download(t)
        self.assertEqual((t.status, t.error), (core.DONE, ''))
        self.assertEqual(len(os.listdir(self.dir)), files, os.listdir(self.dir))
        with open(t.filepath, 'rb') as f:
            return f.read()

    def test_download_and_merge_without_null_device(self):
        with mock.patch.object(os, 'devnull', os.path.join(self.dir, 'missing', 'device')):
            data = self.download()
        self.assertIn(b'dvvC', data)
        self.assertIn(b'mp4a', data)

    def test_merge_recovers_from_transient_probe_before_reading_media(self):
        """第一次启动被占用时，yt-dlp 会一直记着「没装」。重新检测后再下，两路各取一次。"""
        from yt_dlp.postprocessor import ffmpeg
        probe, attempts = ffmpeg._get_exe_version_output, []
        cache = {None: None, 'other': False, 'previous': '8.0'}

        def busy_once(path, args):
            if os.path.splitext(os.path.basename(path))[0] == 'ffmpeg':
                attempts.append(path)
                if len(attempts) == 1:
                    return False
            return probe(path, args)

        with mock.patch.object(ffmpeg.FFmpegPostProcessor, '_version_cache', cache), \
                mock.patch.object(ffmpeg.FFmpegPostProcessor, '_features_cache', {}), \
                mock.patch.object(ffmpeg, '_get_exe_version_output', busy_once):
            mgr, task = self.prepare()
            settings = core_settings()
            settings.connections = 1
            mgr.get_settings = lambda: settings
            mgr._download(task)
            self.assertEqual(task.status, core.DONE, task.error)
            with open(task.filepath, 'rb') as f:
                data = f.read()
        self.assertIn(b'dvvC', data)
        self.assertIn(b'mp4a', data)
        self.assertCountEqual(self.asked, ['/v.mp4', '/a.m4a'])
        self.assertEqual(len(attempts), 2)
        self.assertTrue(cache[attempts[-1]])
        self.assertEqual([cache[k] for k in (None, 'other', 'previous')], [None, False, '8.0'])

    def test_merge_probe_denied_then_manually_retried(self):
        """启动权限长期被拒绝时给出原因，解除后不必重开软件。"""
        from yt_dlp.postprocessor import ffmpeg
        mgr, task = self.prepare()
        settings = core_settings()
        settings.connections = 1
        mgr.get_settings = lambda: settings
        err = PermissionError('blocked')
        err.winerror = 5
        with mock.patch.object(ffmpeg.FFmpegPostProcessor, '_version_cache', {None: None, _FFMPEG: False}), \
                mock.patch.object(ffmpeg.FFmpegPostProcessor, '_features_cache', {}):
            with mock.patch.object(ffmpeg, '_get_exe_version_output', return_value=False), \
                    mock.patch.object(subprocess, 'run', side_effect=err):
                mgr.add(task)
                self.assertTrue(task._settled.wait(10))
            self.assertEqual((task.status, self.asked), (core.FAILED, []))
            self.assertIn('启动', task.error)
            self.assertIn('WinError 5', task.error_raw)
            mgr.resume(task)
            self.assertTrue(task._settled.wait(15))
            self.assertEqual((task.status, task.error_raw), (core.DONE, ''), task.error)
            self.assertCountEqual(self.asked, ['/v.mp4', '/a.m4a'])

    def test_merge_stop_during_second_probe(self):
        from yt_dlp.postprocessor import ffmpeg
        mgr, task = self.prepare()

        def cancel(task, _seconds):
            task._stop = 'cancel'
            return True

        mgr._wait = cancel
        with mock.patch.object(ffmpeg.FFmpegPostProcessor, '_version_cache', {None: None}), \
                mock.patch.object(ffmpeg, '_get_exe_version_output', return_value=False):
            mgr._download(task)
        self.assertEqual((task.status, self.asked), (core.CANCELED, []))

    def test_cached_probe_then_dll_failure_reuses_both_streams(self):
        """曾经可用，正式合并时丢了 DLL。模拟进程无输出退出，修复后重试只合并，不能把两路重新下。"""
        from yt_dlp.postprocessor import ffmpeg
        mgr, task = self.prepare()
        settings = core_settings()
        settings.connections = 1
        mgr.get_settings = lambda: settings

        class MissingDLL(ffmpeg.Popen):
            def __init__(self, args, *rest, **kwargs):
                super().__init__([sys.executable, '-c', 'pass'], *rest, **kwargs)

            def communicate_or_kill(self, *args, **kwargs):
                result = super().communicate_or_kill(*args, **kwargs)
                self.returncode = -1073741515
                return result

        cache = {None: None, _FFMPEG: '8.0'}
        with mock.patch.object(ffmpeg.FFmpegPostProcessor, '_version_cache', cache), \
                mock.patch.object(ffmpeg.FFmpegPostProcessor, '_features_cache', {_FFMPEG: {}}), \
                mock.patch.object(ffmpeg, '_get_exe_version_output', side_effect=AssertionError('已成功的检测不应重复')):
            with mock.patch.object(ffmpeg, 'Popen', MissingDLL):
                mgr.add(task)
                self.assertTrue(task._settled.wait(10))
            self.assertEqual(task.status, core.FAILED)
            self.assertIn('依赖', task.error)
            self.assertIn('0xC0000135', task.error_raw)
            self.assertNotIn(_FFMPEG, task.error_raw)
            self.assertCountEqual(self.asked, ['/v.mp4', '/a.m4a'])
            mgr.resume(task)
            self.assertTrue(task._settled.wait(15))
            self.assertEqual((task.status, task.error_raw), (core.DONE, ''), task.error)
            self.assertCountEqual(self.asked, ['/v.mp4', '/a.m4a'])

    def test_merge_keeps_dolby_vision(self):
        from yt_dlp.postprocessor.ffmpeg import FFmpegMergerPP
        import shutil
        # 同盘保存只移动成品一次，不能额外复制整片。保留旁边的任务文件。
        neighbor = os.path.join(self.dir, '测试 [杜比视界].mp4.keep')
        with open(neighbor, 'wb') as f:
            f.write(b'other')
        merge = FFmpegMergerPP.run
        stamps = []

        def record(pp, info):
            result = merge(pp, info)
            stamps.append(os.stat(result[1]['filepath']).st_ino)
            return result

        with mock.patch.object(FFmpegMergerPP, 'run', record), mock.patch.object(shutil, 'copyfile', wraps=shutil.copyfile) as copy:
            self.assertIn(b'dvvC', self.download(files=2))
        copy.assert_not_called()
        output, = [p for p in os.listdir(self.dir) if p.endswith('.mp4')]
        self.assertEqual(stamps, [os.stat(os.path.join(self.dir, output)).st_ino])
        with open(neighbor, 'rb') as f:
            self.assertEqual(f.read(), b'other')

    def test_cancel_while_merging(self):
        """合并几个 GB 的视频要好几分钟：点取消马上停，什么都不留下。以前要等它做完，还显示「已完成」（2.9.5）"""
        at = []

        def update(t):
            if t.status == core.MERGING and not at:
                at.append(time.monotonic() + 0.5)
                threading.Timer(0.5, setattr, (t, '_stop', 'cancel')).start()
        mgr, t = self.prepare(update)
        build = mgr._build_opts
        # -re：照播放的速度读，4 秒的片子要合并 4 秒
        mgr._build_opts = lambda task, log: (o := build(task, log)) | {'postprocessor_args': {**o['postprocessor_args'], 'merger+ffmpeg_i1': ['-re']}}
        mgr._download(t)
        self.assertEqual((t.status, t.error), (core.CANCELED, ''))
        self.assertLess(time.monotonic() - at[0], 1.5)
        self.assertEqual(os.listdir(self.dir), [])

    def test_exit_while_processing(self):
        """合并、转 MP3、写封面、取音轨、换封装，做到一半退出软件：马上停下。重新打开点「继续」只再做这一步，不用重下，也不留半截文件"""
        from app import ffmpeg_runner, task_store
        url, run = f'http://127.0.0.1:{self.srv.port}/', ffmpeg_runner.run_ffmpeg
        tracks = ['-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=10', '-f', 'lavfi', '-i', 'sine', '-t', '4', '-pix_fmt', 'yuv420p',
                  '-c:v', 'libx264', '-c:a', 'aac']
        for name, args in (('p.mp4', tracks), ('s.ts', tracks), ('c.jpg', ['-f', 'lavfi', '-i', 'testsrc2=size=160x90', '-frames:v', '1'])):
            subprocess.run([_FFMPEG, '-v', 'error', *args, os.path.join(self.dir, name)], check=True, stdin=subprocess.DEVNULL)
            with open(os.path.join(self.dir, name), 'rb') as f:
                self.files[name] = f.read()
            os.remove(os.path.join(self.dir, name))
        self.files['s.m3u8'] = b'#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\ns.ts\n#EXT-X-ENDLIST\n'
        whole = dict(format_id='p', url=url + 'p.mp4', ext='mp4', vcodec='avc1', acodec='mp4a.40.2')
        hls = whole | dict(url=url + 's.m3u8', protocol='m3u8_native')
        # 哪一步、下的是什么、转成什么、有没有封面、让哪个输入照播放的速度读（4 秒的片子做 4 秒）、成品开头
        for stage, fmt, convert, cover, slow, head in (
                ('合并音视频', None, '', False, 'merger+ffmpeg_i1', b'ftyp'), ('转换音频', None, 'mp3', False, 'extractaudio+ffmpeg_i', b'ID3'),
                ('写入封面', None, 'mp3', True, 'embedthumbnail+ffmpeg_i1', b'ID3'), ('提取音轨', whole, 'm4a', False, '', b'ftyp'),
                ('修复封装', hls, '', False, 'fixupm3u8+ffmpeg_i', b'ftyp')):
            for what in ('退出', '取消'):
                with self.subTest(stage, what=what):
                    at = []

                    def update(t):
                        if t.stage == stage and not at:
                            at.append(time.monotonic() + 0.5)
                            threading.Timer(0.5, mgr.pause_for_exit if what == '退出' else lambda: setattr(t, '_stop', 'cancel')).start()
                    mgr, t = self.prepare(update)
                    mgr.tasks.append(t)
                    if fmt:
                        t.video.info['formats'], t.option.format, t.option.streams = [fmt], 'p', [('p', 0)]
                    if convert:
                        t.option.kind, t.option.convert = 'audio', convert
                        if not fmt:
                            t.option.format, t.option.streams = 'a', [('a', 0)]
                    if cover:
                        t.video.info['thumbnail'] = url + 'c.jpg'
                    build = mgr._build_opts
                    mgr._build_opts = lambda task, log: (o := build(task, log)) | {'postprocessor_args': {**o['postprocessor_args'], slow: ['-re']}}
                    with mock.patch.object(ffmpeg_runner, 'run_ffmpeg', lambda cmd, **k: run([cmd[0], '-re', *cmd[1:]], **k)):
                        mgr._download(t)
                    self.assertEqual((t.status, t.error), (core.PAUSED if what == '退出' else core.CANCELED, ''))
                    self.assertLess(time.monotonic() - at[0], 1.5)
                    if what == '取消':
                        self.assertEqual(os.listdir(self.dir), [])
                        continue
                    with mock.patch.object(task_store, 'PATH', os.path.join(tempfile.mkdtemp(dir=_TMP), 'tasks.json')):
                        task_store.save([t])
                        t, = task_store.load()              # 重新打开软件
                    mgr._build_opts, self.asked = build, []
                    mgr._download(t)
                    self.assertEqual((t.status, t.error, {*self.asked} - {'/c.jpg'}), (core.DONE, '', set()))      # 封面那张小图可以再取一次
                    self.assertEqual(os.listdir(self.dir), [os.path.basename(t.filepath)])
                    with open(t.filepath, 'rb') as f:
                        self.assertIn(head, f.read(8))
                    os.remove(t.filepath)

    def test_section_keeps_dolby_vision(self):
        self.assertIn(b'dvvC', self.download((1, 3)))

    def test_precise_section_is_another_file(self):
        # 同一段先下了快速剪的，再要一份精确剪的：是另一个文件，不能显示「已存在」了事
        self.assertNotEqual(self.download((1, 3)), self.download((1, 3), precise=True, files=2))
