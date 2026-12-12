"""Headless CLI tests: stdlib unittest + mocks, no network."""
import contextlib
import io
import json
import os
import sys
import threading
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import cli, core  # noqa: E402


def _video(url='https://example.com/v1'):
    opts = [
        core.QualityOption(label='1080p H.264', tag='1080p-h264', format='bestvideo', kind='video', res=1080, size=100),
        core.QualityOption(label='720p H.264', tag='720p-h264', format='720p', kind='video', res=720, size=50),
        core.QualityOption(label='Audio only 128k', tag='audio-128k', format='bestaudio', kind='audio', res=0, size=10),
    ]
    return core.ParsedVideo(url=url, info={'title': 'T', 'http_headers': {'Cookie': 'secret'}}, title='T',
                            platform='YouTube', duration=61.0, uploader='Up', options=opts)


def _collection():
    return {'kind': '播放列表', 'title': 'PL', 'current': 0,
            'entries': [{'url': 'https://example.com/v1', 'title': 'E1', 'duration': 10, 'id': 'v1'}]}


class FakeParser:
    """Synchronous Parser double driven by a script {url: ('video'|'collection'|'error', value)}."""

    def __init__(self, script, **kwargs):
        self.script = script
        self.pool = FakePool()
        self.submits = []

    def submit(self, url, on_result, on_error, on_expand=None, probe=False, **kw):
        self.submits.append(url)
        kind, val = self.script[url]
        if kind == 'video':
            on_result(url, val)
        elif kind == 'collection':
            (on_expand or on_error)(url, val) if on_expand else on_error(url, 'no expand', '')
        else:
            on_error(url, val, 'raw https://signed.example/x?sig=SECRET')

    def shutdown(self):
        self.pool.shutdown_called = True


class GatedParser:
    """Deterministic concurrency double: results are delivered only once
    every scripted URL has been submitted (a barrier). A sequential
    submit-then-wait caller can never trigger delivery for the first URL,
    so its first result would time out instead of succeeding."""

    def __init__(self, script, **kwargs):
        self.script = script
        self.pool = FakePool()
        self.events = []
        self._pending = []

    def submit(self, url, on_result, on_error, on_expand=None, probe=False, **kw):
        self.events.append(('submit', url))
        kind, val = self.script[url]
        self._pending.append((url, kind, val, on_result, on_error, on_expand))
        if len(self._pending) == len(self.script):
            pending, self._pending = self._pending, []
            for u, k, v, on_ok, on_err, on_exp in pending:
                self.events.append(('result', u))
                if k == 'video':
                    on_ok(u, v)
                elif k == 'collection':
                    (on_exp or on_err)(u, v) if on_exp else on_err(u, 'no expand', '')
                else:
                    on_err(u, v, 'raw https://signed.example/x?sig=SECRET')

    def shutdown(self):
        self.pool.shutdown_called = True


class NeverParser:
    """Records submissions but never delivers a result (timeout path)."""

    def __init__(self, script=None, **kwargs):
        self.pool = FakePool()
        self.submits = []

    def submit(self, url, on_result, on_error, on_expand=None, probe=False, **kw):
        self.submits.append(url)

    def shutdown(self):
        self.pool.shutdown_called = True


class FakePool:
    def __init__(self):
        self.shutdown_called = False

    def shutdown(self, wait=True, **kw):
        self.shutdown_called = True


class FakeTask:
    pass


class FakeManager:
    last = None

    def __init__(self, get_settings, on_update, log, **kw):
        self.on_update = on_update
        self.log = log
        self.task = None
        FakeManager.last = self

    def add(self, task):  # run to terminal immediately on a thread
        self.task = task

        def run():
            task.status = core.DONE
            task.filepath = os.path.join(task.out_dir, 'file.mp4')
            task.downloaded = 123
            self.on_update(task)

        threading.Thread(target=run, daemon=True).start()

    def cancel(self, task):
        task.status = core.CANCELED
        self.on_update(task)


def _status_manager(status, downloaded=0, filepath='', error='', burned_path=''):
    """Fake DownloadManager whose worker reaches `status` on add()."""
    class M:
        last = None

        def __init__(self, get_settings, on_update, log, **kw):
            self.on_update = on_update
            self.log = log
            self.task = None
            M.last = self

        def add(self, task):
            self.task = task

            def run():
                task.status = status
                task.filepath = filepath
                task.downloaded = downloaded
                task.error = error
                task.burned_path = burned_path
                self.on_update(task)

            threading.Thread(target=run, daemon=True).start()

        def cancel(self, task):
            task.status = core.CANCELED
            self.on_update(task)

    return M


def run_cli(argv, parser=None, manager_cls=None, env=None):
    """Run cli.main with patched deps; returns (code, stdout, stderr)."""
    old_env = dict(os.environ)
    if env is not None:
        for k in list(os.environ):
            if k.startswith('LINKDL_'):
                del os.environ[k]
        os.environ.update(env)
    out, err = io.StringIO(), io.StringIO()
    ctx = contextlib.ExitStack()
    try:
        if parser is not None:
            ctx.enter_context(unittest.mock.patch.object(cli, '_make_parser', lambda settings, log: parser))
        if manager_cls is not None:
            ctx.enter_context(unittest.mock.patch.object(cli, 'DownloadManager', manager_cls))
        with ctx:
            code = cli.main(argv, stdout=out, stderr=err)
    finally:
        os.environ.clear()
        os.environ.update(old_env)
    return code, out.getvalue(), err.getvalue()


DOWNLOAD_FIELDS = {'command', 'url', 'title', 'selected', 'status',
                   'paths', 'bytes', 'error', 'exit_code'}


def assert_download_fields(test, data):
    test.assertTrue(DOWNLOAD_FIELDS.issubset(data.keys()),
                    f'missing fields: {DOWNLOAD_FIELDS - data.keys()}')
    test.assertEqual(data['command'], 'download')


class ParseTests(unittest.TestCase):
    def test_no_url(self):
        code, out, err = run_cli(['parse', 'no links here'], parser=FakeParser({}))
        self.assertEqual(code, 2)
        self.assertIn('no URL', out + err)

    def test_parse_video_json_safe(self):
        p = FakeParser({'https://example.com/v1': ('video', _video())})
        code, out, _ = run_cli(['parse', 'watch https://example.com/v1 now', '--json'], parser=p)
        data = json.loads(out)
        self.assertEqual(code, 0)
        r = data['results'][0]
        self.assertEqual(r['kind'], 'video')
        self.assertEqual(r['title'], 'T')
        self.assertEqual(r['platform'], 'YouTube')
        self.assertEqual(r['uploader'], 'Up')
        self.assertEqual(r['duration'], 61.0)
        self.assertEqual(r['quality_options'][0]['index'], 0)
        self.assertEqual(r['quality_options'][0]['tag'], '1080p-h264')
        self.assertNotIn('secret', out)
        self.assertNotIn('http_headers', out)
        self.assertTrue(p.pool.shutdown_called)

    def test_parse_collection_and_error(self):
        p = FakeParser({'https://example.com/pl': ('collection', _collection()),
                        'https://example.com/bad': ('error', 'parse failed')})
        code, out, _ = run_cli(['parse', 'https://example.com/pl https://example.com/bad', '--json'], parser=p)
        data = json.loads(out)
        self.assertEqual(code, 1)
        kinds = [r['kind'] for r in data['results']]
        self.assertEqual(kinds, ['collection', 'error'])
        self.assertEqual(len(data['results'][0]['entries']), 1)
        self.assertNotIn('SECRET', out)
        self.assertNotIn('signed.example', out)

    def test_json_stdout_only(self):
        p = FakeParser({'https://example.com/v1': ('video', _video())})
        code, out, err = run_cli(['parse', 'https://example.com/v1', '--json'], parser=p)
        json.loads(out)  # stdout is pure JSON
        self.assertEqual(err, '')

    def test_multi_url_submits_all_before_any_result(self):
        """Regression: both URLs must be submitted before either result
        is awaited/delivered. GatedParser only delivers once all URLs
        are submitted, so a sequential submit+wait loop would time out
        on the first URL instead of returning both videos."""
        script = {'https://example.com/a': ('video', _video('https://example.com/a')),
                  'https://example.com/b': ('video', _video('https://example.com/b'))}
        p = GatedParser(script)
        code, out, _ = run_cli(
            ['parse', 'https://example.com/a https://example.com/b', '--json', '--timeout', '5'],
            parser=p)
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual([r['kind'] for r in data['results']], ['video', 'video'])
        self.assertEqual([r['url'] for r in data['results']],
                         ['https://example.com/a', 'https://example.com/b'])
        # Both submissions precede either result delivery.
        self.assertEqual(p.events,
                         [('submit', 'https://example.com/a'),
                          ('submit', 'https://example.com/b'),
                          ('result', 'https://example.com/a'),
                          ('result', 'https://example.com/b')])

    def test_parse_no_url_json_shape(self):
        code, out, _ = run_cli(['parse', 'no links', '--json'], parser=FakeParser({}))
        data = json.loads(out)
        self.assertEqual(code, 2)
        self.assertEqual(data['command'], 'parse')
        self.assertEqual(data['results'], [])
        self.assertIn('no URL', data['error'])
        self.assertEqual(data['exit_code'], 2)

    def test_parse_timeout_preserved(self):
        code, out, _ = run_cli(['parse', 'https://example.com/v1', '--json', '--timeout', '1'],
                               parser=NeverParser())
        data = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(data['results'][0]['kind'], 'error')
        self.assertIn('timed out', data['results'][0]['error'])


class QualityTests(unittest.TestCase):
    def test_best_first_video(self):
        opts = _video().options
        self.assertIs(cli.select_quality(opts, 'best', False), opts[0])

    def test_audio_only(self):
        opts = _video().options
        self.assertEqual(cli.select_quality(opts, None, True).kind, 'audio')

    def test_exact_tag_label_case_insensitive(self):
        opts = _video().options
        self.assertIs(cli.select_quality(opts, '720P-H264', False), opts[1])
        self.assertIs(cli.select_quality(opts, 'audio only 128k', False), opts[2])

    def test_unknown_lists_tags(self):
        with self.assertRaises(cli.CLIError) as cm:
            cli.select_quality(_video().options, 'nope', False)
        self.assertIn('1080p-h264', str(cm.exception))
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(cm.exception.valid_quality,
                         ['1080p-h264', '720p-h264', 'audio-128k'])

    def test_audio_only_rejects_video_quality(self):
        with self.assertRaises(cli.CLIError) as cm:
            cli.select_quality(_video().options, '720p-h264', True)
        self.assertEqual(cm.exception.code, 2)

    def test_no_last_options_global(self):
        self.assertFalse(hasattr(cli, '_last_options'))


class EnvTests(unittest.TestCase):
    def test_timeout_precedence(self):
        self.assertEqual(cli.resolve_timeout(5, {}), 5.0)
        self.assertEqual(cli.resolve_timeout(None, {'LINKDL_PARSE_TIMEOUT': '30'}), 30.0)
        self.assertEqual(cli.resolve_timeout(None, {}), 120.0)
        with self.assertRaises(cli.CLIError):
            cli.resolve_timeout(None, {'LINKDL_PARSE_TIMEOUT': 'abc'})

    def test_output_dir_precedence(self):
        self.assertEqual(cli.resolve_output_dir('/x', {}), '/x')
        self.assertEqual(cli.resolve_output_dir(None, {'LINKDL_DOWNLOAD_DIR': '/env'}), '/env')
        d = cli.resolve_output_dir(None, {})
        self.assertTrue(d.endswith(os.path.join('Downloads', 'link-downloader')))


class DownloadTests(unittest.TestCase):
    def _parser(self):
        return FakeParser({'https://example.com/v1': ('video', _video())})

    def test_download_done_json(self):
        p = self._parser()
        code, out, _ = run_cli(['download', 'https://example.com/v1', '--json', '--output-dir', '/tmp/dl'],
                               parser=p, manager_cls=FakeManager)
        data = json.loads(out)
        self.assertEqual(code, 0)
        assert_download_fields(self, data)
        self.assertEqual(data['status'], 'done')
        self.assertEqual(data['selected']['tag'], '1080p-h264')
        self.assertEqual(data['bytes'], 123)
        # ONE extraction per download: exactly one parser submission.
        self.assertEqual(p.submits, ['https://example.com/v1'])
        # No raw info / headers / cookies / signed URLs leak into stdout.
        self.assertNotIn('secret', out)
        self.assertNotIn('http_headers', out)
        self.assertNotIn('signed.example', out)

    def test_download_requires_single_video(self):
        code, out, _ = run_cli(['download', 'hi', '--json'], parser=self._parser())
        self.assertEqual(code, 2)
        assert_download_fields(self, json.loads(out))
        p = FakeParser({'https://example.com/pl': ('collection', _collection())})
        code, out, _ = run_cli(['download', 'https://example.com/pl', '--json'], parser=p)
        self.assertEqual(code, 2)
        assert_download_fields(self, json.loads(out))

    def test_download_unknown_quality_no_manager(self):
        with unittest.mock.patch.object(cli, 'DownloadManager', side_effect=AssertionError('must not download')):
            code, out, err = run_cli(['download', 'https://example.com/v1', '--json', '--quality', 'zzz'],
                                     parser=self._parser())
        self.assertNotEqual(code, 0)
        data = json.loads(out)
        assert_download_fields(self, data)
        self.assertEqual(data['exit_code'], code)
        self.assertIn('1080p-h264', data['error'])
        self.assertEqual(data['valid_quality'], ['1080p-h264', '720p-h264', 'audio-128k'])

    def test_download_audio_only_video_quality_exits_2(self):
        p = self._parser()
        code, out, _ = run_cli(
            ['download', 'https://example.com/v1', '--json', '--audio-only',
             '--quality', '720p-h264', '--output-dir', '/tmp/dl'],
            parser=p, manager_cls=FakeManager)
        self.assertEqual(code, 2)
        data = json.loads(out)
        assert_download_fields(self, data)
        self.assertEqual(data['exit_code'], 2)
        self.assertIn('audio-only', data['error'])
        self.assertEqual(p.submits, ['https://example.com/v1'])

    def test_download_parse_error_preserves_real_message(self):
        p = FakeParser({'https://example.com/v1': ('error', 'boom real parse failure')})
        code, out, _ = run_cli(['download', 'https://example.com/v1', '--json'],
                               parser=p, manager_cls=FakeManager)
        self.assertEqual(code, 1)
        data = json.loads(out)
        assert_download_fields(self, data)
        self.assertIn('boom real parse failure', data['error'])
        self.assertNotIn('SECRET', out)
        self.assertNotIn('signed.example', out)

    def test_download_timeout_preserved(self):
        code, out, _ = run_cli(['download', 'https://example.com/v1', '--json', '--timeout', '1'],
                               parser=NeverParser(), manager_cls=FakeManager)
        self.assertEqual(code, 1)
        data = json.loads(out)
        assert_download_fields(self, data)
        self.assertIn('timed out', data['error'])


class InterruptTests(unittest.TestCase):
    def test_keyboard_interrupt_130(self):
        p = FakeParser({'https://example.com/v1': ('video', _video())})
        with unittest.mock.patch.object(cli, '_make_parser', return_value=p), \
             unittest.mock.patch.object(cli, 'DownloadManager', FakeManager), \
             unittest.mock.patch.object(cli, '_parse_single', side_effect=KeyboardInterrupt):
            code = cli.main(['download', 'https://example.com/v1'])
        self.assertEqual(code, 130)

    def test_download_interrupt_via_parse_single_json(self):
        p = FakeParser({'https://example.com/v1': ('video', _video())})
        with unittest.mock.patch.object(cli, '_parse_single', side_effect=KeyboardInterrupt):
            code, out, _ = run_cli(['download', 'https://example.com/v1', '--json'],
                                   parser=p, manager_cls=FakeManager)
        self.assertEqual(code, 130)
        data = json.loads(out)
        assert_download_fields(self, data)
        self.assertEqual(data['exit_code'], 130)
        self.assertIn('interrupted', data['error'])

    def test_parse_interrupt_json_shape(self):
        with unittest.mock.patch.object(cli, 'parse_text', side_effect=KeyboardInterrupt):
            code, out, _ = run_cli(['parse', 'https://example.com/v1', '--json'])
        self.assertEqual(code, 130)
        data = json.loads(out)
        self.assertEqual(data['command'], 'parse')
        self.assertEqual(data['results'], [])
        self.assertEqual(data['exit_code'], 130)

    def test_main_interrupt_download_json_full_fields(self):
        # Interrupt surfacing at main() level (outside _download_json)
        # must still emit the full download JSON shape.
        with unittest.mock.patch.object(cli, 'cmd_download', side_effect=KeyboardInterrupt):
            code, out, _ = run_cli(['download', 'https://example.com/v1', '--json'])
        self.assertEqual(code, 130)
        data = json.loads(out)
        assert_download_fields(self, data)
        self.assertEqual(data['exit_code'], 130)


class EnvTimeoutFiniteTests(unittest.TestCase):
    def test_flag_nan_inf_rejected(self):
        for bad in (float('nan'), float('inf'), float('-inf')):
            with self.assertRaises(cli.CLIError) as cm:
                cli.resolve_timeout(bad, {})
            self.assertEqual(cm.exception.code, 2)

    def test_env_nan_inf_rejected(self):
        for bad in ('nan', 'inf', '-inf', 'Infinity'):
            with self.assertRaises(cli.CLIError) as cm:
                cli.resolve_timeout(None, {'LINKDL_PARSE_TIMEOUT': bad})
            self.assertEqual(cm.exception.code, 2)


class DeadlineTests(unittest.TestCase):
    def test_shared_monotonic_deadline_not_per_url(self):
        """Total wait bounded by one deadline: recorded waits shrink to 0.

        Deterministic: fake clock + fake done-events, no sleeping.
        Clock sequence: deadline calc (100) -> first remaining (100)
        -> second remaining (110, i.e. deadline exhausted).
        """
        waits = []

        class FakeDone:
            def wait(self, timeout):
                waits.append(timeout)
                return False

        def fake_submit(_parser, _url):
            return {}, FakeDone()

        clock_values = iter([100.0, 100.0, 110.0])
        with unittest.mock.patch.object(cli, '_submit_parse', fake_submit):
            outcomes = cli._parse_all(object(), ['https://example.com/a', 'https://example.com/b'],
                                      10, clock=lambda: next(clock_values))
        self.assertEqual(waits, [10.0, 0.0])  # not [10, 10] (N*timeout)
        self.assertEqual([o['kind'] for o in outcomes], ['error', 'error'])
        self.assertTrue(all('timed out after 10s' in o['result']['error'] for o in outcomes))


class _ScriptedEvent:
    """Event double: each wait() replays the next scripted action."""

    def __init__(self, script):
        self.script = list(script)
        self.waits = []

    def wait(self, timeout):
        self.waits.append(timeout)
        action = self.script.pop(0)
        if action == 'raise':
            raise KeyboardInterrupt
        return action


class _FakeTask:
    status = core.RUNNING
    filepath = ''
    burned_path = ''
    downloaded = 0
    error = ''


class _CancelManager:
    """cancel() drives the task to its scripted final state + terminal."""

    def __init__(self, task, event, final_status, **final):
        self.task, self.event = task, event
        self.final_status, self.final = final_status, final
        self.cancel_calls = 0

    def cancel(self, task):
        self.cancel_calls += 1
        task.status = self.final_status
        for k, v in self.final.items():
            setattr(task, k, v)
        self.event.script.append(True)  # terminal callback fires


class WaitCancelTests(unittest.TestCase):
    def test_ctrl_c_cancels_then_waits_for_terminal_then_snapshots(self):
        task = _FakeTask()
        event = _ScriptedEvent(['raise'])
        manager = _CancelManager(task, event, core.CANCELED,
                                 filepath='/tmp/dl/part.mp4', downloaded=77)
        interrupted = cli._wait_for_terminal(task, manager, event, wait_slice=0.5)
        self.assertTrue(interrupted)
        self.assertEqual(manager.cancel_calls, 1)
        # Snapshot happens only after terminal: sees post-cancel values.
        base = cli._snapshot_download(cli._download_payload(), task, interrupted=interrupted)
        self.assertEqual(base['status'], 'canceled')
        self.assertEqual(base['paths'], ['/tmp/dl/part.mp4'])
        self.assertEqual(base['bytes'], 77)
        self.assertEqual(base['error'], 'interrupted by user')
        self.assertEqual(base['exit_code'], 130)

    def test_completion_race_wins_over_cancel(self):
        """Worker reaches DONE before honoring cancel: no 130, success."""
        task = _FakeTask()
        event = _ScriptedEvent(['raise'])
        manager = _CancelManager(task, event, core.DONE,
                                 filepath='/tmp/dl/file.mp4', downloaded=999)
        interrupted = cli._wait_for_terminal(task, manager, event, wait_slice=0.5)
        self.assertTrue(interrupted)
        base = cli._snapshot_download(cli._download_payload(), task, interrupted=interrupted)
        self.assertEqual(base['status'], 'done')
        self.assertEqual(base['exit_code'], 0)
        self.assertEqual(base['bytes'], 999)
        self.assertEqual(base['error'], '')

    def test_no_interrupt_no_cancel(self):
        task = _FakeTask()
        task.status = core.EXISTS
        event = _ScriptedEvent([False, True])
        manager = _CancelManager(task, event, core.CANCELED)
        interrupted = cli._wait_for_terminal(task, manager, event, wait_slice=0.5)
        self.assertFalse(interrupted)
        self.assertEqual(manager.cancel_calls, 0)
        base = cli._snapshot_download(cli._download_payload(), task, interrupted=interrupted)
        self.assertEqual(base['status'], 'exists')
        self.assertEqual(base['exit_code'], 0)

    def test_snapshot_status_mapping(self):
        for status, code in [(core.DONE, 0), (core.EXISTS, 0),
                             (core.FAILED, 1), (core.CANCELED, 130)]:
            task = _FakeTask()
            task.status = status
            base = cli._snapshot_download(cli._download_payload(), task)
            self.assertEqual(base['status'], status)
            self.assertEqual(base['exit_code'], code)


class WorkerStatusTests(unittest.TestCase):
    def _parser(self):
        return FakeParser({'https://example.com/v1': ('video', _video())})

    def test_failed_maps_to_1_with_partial_paths(self):
        mgr = _status_manager(core.FAILED, downloaded=42, filepath='/tmp/dl/partial.mp4',
                              error='disk full https://signed.example/x?sig=SECRET')
        code, out, _ = run_cli(['download', 'https://example.com/v1', '--json', '--output-dir', '/tmp/dl'],
                               parser=self._parser(), manager_cls=mgr)
        data = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(data['status'], 'failed')
        self.assertEqual(data['paths'], ['/tmp/dl/partial.mp4'])
        self.assertEqual(data['bytes'], 42)
        self.assertNotIn('SECRET', out)
        self.assertNotIn('signed.example', out)

    def test_exists_maps_to_0(self):
        mgr = _status_manager(core.EXISTS, downloaded=123, filepath='/tmp/dl/file.mp4')
        code, out, _ = run_cli(['download', 'https://example.com/v1', '--json', '--output-dir', '/tmp/dl'],
                               parser=self._parser(), manager_cls=mgr)
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(data['status'], 'exists')

    def test_worker_canceled_maps_to_130(self):
        mgr = _status_manager(core.CANCELED, downloaded=5, filepath='/tmp/dl/part.mp4')
        code, out, _ = run_cli(['download', 'https://example.com/v1', '--json', '--output-dir', '/tmp/dl'],
                               parser=self._parser(), manager_cls=mgr)
        data = json.loads(out)
        self.assertEqual(code, 130)
        self.assertEqual(data['status'], 'canceled')

    def test_burned_path_included_and_deduped(self):
        mgr = _status_manager(core.DONE, downloaded=123, filepath='/tmp/dl/file.mp4',
                              burned_path='/tmp/dl/file-burned.mp4')
        code, out, _ = run_cli(['download', 'https://example.com/v1', '--json', '--output-dir', '/tmp/dl'],
                               parser=self._parser(), manager_cls=mgr)
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(data['paths'], ['/tmp/dl/file.mp4', '/tmp/dl/file-burned.mp4'])

    def test_paths_helper(self):
        t = _FakeTask()
        t.filepath, t.burned_path = '/a.mp4', ''
        self.assertEqual(cli._paths(t), ['/a.mp4'])
        t.filepath, t.burned_path = '/a.mp4', '/a.mp4'
        self.assertEqual(cli._paths(t), ['/a.mp4'])  # dedupe
        t.filepath, t.burned_path = '', '/b.mp4'
        self.assertEqual(cli._paths(t), ['/b.mp4'])
        t.filepath, t.burned_path = '/a.mp4', '/b.mp4'
        self.assertEqual(cli._paths(t), ['/a.mp4', '/b.mp4'])


class AsciiJsonTests(unittest.TestCase):
    def test_cjk_parse_payload_is_ascii_escaped(self):
        v = _video()
        v.title = '你好世界'
        v.uploader = '上传者'
        p = FakeParser({'https://example.com/v1': ('video', v)})
        code, out, _ = run_cli(['parse', 'https://example.com/v1', '--json'], parser=p)
        self.assertEqual(code, 0)
        out.encode('ascii')  # must not raise on non-UTF8 consoles
        self.assertIn('\\u4f60', out)
        data = json.loads(out)
        self.assertEqual(data['results'][0]['title'], '你好世界')

    def test_no_ensure_ascii_false_in_cli(self):
        import pathlib
        src = pathlib.Path(cli.__file__).read_text(encoding='utf-8')
        self.assertNotIn('ensure_ascii=False', src)
        self.assertFalse(hasattr(cli, '_parse_one'))


class StderrLogTests(unittest.TestCase):
    def test_core_log_redacts_signed_urls(self):
        err = io.StringIO()
        log = cli._stderr_log(err)
        log('info', 'fetching https://signed.example/x?sig=SECRET done')
        self.assertNotIn('SECRET', err.getvalue())
        self.assertNotIn('signed.example', err.getvalue())
        self.assertIn('[url]', err.getvalue())


class UnexpectedExceptionTests(unittest.TestCase):
    def _corrupt_settings(self):
        return unittest.mock.patch(
            'app.config.Settings.load',
            side_effect=RuntimeError('corrupt config https://signed.example/x?sig=SECRET'))

    def test_parse_json_shape_exit_1_no_traceback(self):
        with self._corrupt_settings():
            code, out, err = run_cli(['parse', 'https://example.com/v1', '--json'],
                                     parser=FakeParser({}))
        self.assertEqual(code, 1)
        data = json.loads(out)  # stdout is pure JSON
        self.assertEqual(data['command'], 'parse')
        self.assertEqual(data['results'], [])
        self.assertEqual(data['exit_code'], 1)
        self.assertIn('corrupt config', data['error'])
        self.assertNotIn('SECRET', out)
        self.assertNotIn('Traceback', out + err)

    def test_download_json_shape_exit_1_no_traceback(self):
        with self._corrupt_settings():
            code, out, err = run_cli(['download', 'https://example.com/v1', '--json'],
                                     parser=FakeParser({}), manager_cls=FakeManager)
        self.assertEqual(code, 1)
        data = json.loads(out)
        assert_download_fields(self, data)
        self.assertEqual(data['exit_code'], 1)
        self.assertNotIn('Traceback', out + err)

    def test_human_mode_stderr_exit_1_no_traceback(self):
        with self._corrupt_settings():
            code, out, err = run_cli(['parse', 'https://example.com/v1'],
                                     parser=FakeParser({}))
        self.assertEqual(code, 1)
        self.assertIn('corrupt config', err)
        self.assertNotIn('Traceback', err + out)


class OutputDirConfiguredTests(unittest.TestCase):
    def test_settings_download_dir_fallback(self):
        class S:
            download_dir = '/gui/settings-dir'
        self.assertEqual(cli.resolve_output_dir(None, {}, settings=S()), '/gui/settings-dir')

    def test_flag_and_env_beat_settings(self):
        class S:
            download_dir = '/gui/settings-dir'
        self.assertEqual(cli.resolve_output_dir('/flag', {'LINKDL_DOWNLOAD_DIR': '/env'}, settings=S()), '/flag')
        self.assertEqual(cli.resolve_output_dir(None, {'LINKDL_DOWNLOAD_DIR': '/env'}, settings=S()), '/env')

    def test_empty_settings_dir_falls_to_platform_default(self):
        class S:
            download_dir = ''
        d = cli.resolve_output_dir(None, {}, settings=S())
        self.assertTrue(d.endswith(os.path.join('Downloads', 'link-downloader')))

    def test_download_uses_settings_dir_and_loads_settings_once(self):
        """Configured fallback end-to-end (mocked): no flag/env ->
        Settings.download_dir, Settings.load called exactly once."""
        p = FakeParser({'https://example.com/v1': ('video', _video())})
        fake_settings = unittest.mock.Mock()
        fake_settings.download_dir = '/gui/settings-dir'
        with unittest.mock.patch('app.config.Settings.load', return_value=fake_settings) as load:
            code, out, _ = run_cli(['download', 'https://example.com/v1', '--json'],
                                   parser=p, manager_cls=FakeManager)
        self.assertEqual(code, 0)
        self.assertEqual(load.call_count, 1)
        self.assertIsNotNone(FakeManager.last.task)
        self.assertEqual(FakeManager.last.task.out_dir, '/gui/settings-dir')


class Utf8StdioTests(unittest.TestCase):
    """Regression: CJK+emoji human output on a cp950 (strict) console
    must not turn a success into exit 1; bytes must be UTF-8."""

    def _cp950_stream(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding='cp950', errors='strict', line_buffering=True)
        return raw, stream

    def test_human_cjk_emoji_stdout_utf8_exit_0(self):
        v = _video()
        v.title = '你好世界 🎬'
        v.uploader = '上传者😀'
        p = FakeParser({'https://example.com/v1': ('video', v)})
        raw_out, out = self._cp950_stream()
        raw_err, err = self._cp950_stream()
        with unittest.mock.patch.object(cli, '_make_parser', lambda s, log: p):
            code = cli.main(['parse', 'https://example.com/v1'], stdout=out, stderr=err)
        out.flush()
        err.flush()
        self.assertEqual(code, 0)
        text = raw_out.getvalue().decode('utf-8')  # UTF-8 bytes, not cp950
        self.assertIn('你好世界 🎬', text)
        self.assertIn('上传者😀', text)

    def test_human_cjk_emoji_stderr_utf8(self):
        # Error path writes to stderr: cp950/strict must not crash it.
        raw_out, out = self._cp950_stream()
        raw_err, err = self._cp950_stream()
        code = cli.main(['parse', 'no links 🎬'], stdout=out, stderr=err)
        out.flush()
        err.flush()
        self.assertEqual(code, 2)
        self.assertIn('no URL', raw_err.getvalue().decode('utf-8'))
        # Direct emoji on stderr (not only emoji in the input text):
        # an error message carrying CJK + emoji must be written to
        # stderr as UTF-8 bytes under a cp950/strict stream.
        raw_out, out = self._cp950_stream()
        raw_err, err = self._cp950_stream()
        with unittest.mock.patch('app.config.Settings.load',
                                 side_effect=RuntimeError('失败 🎬 boom')):
            code = cli.main(['parse', 'https://example.com/v1'],
                            stdout=out, stderr=err)
        out.flush()
        err.flush()
        self.assertEqual(code, 1)
        self.assertIn('失败 🎬 boom', raw_err.getvalue().decode('utf-8'))

    def test_json_remains_ascii_and_valid_under_cp950(self):
        v = _video()
        v.title = '你好世界 🎬'
        p = FakeParser({'https://example.com/v1': ('video', v)})
        raw_out, out = self._cp950_stream()
        raw_err, err = self._cp950_stream()
        with unittest.mock.patch.object(cli, '_make_parser', lambda s, log: p):
            code = cli.main(['parse', 'https://example.com/v1', '--json'],
                            stdout=out, stderr=err)
        out.flush()
        self.assertEqual(code, 0)
        raw_out.getvalue().decode('ascii')  # pure ASCII
        data = json.loads(raw_out.getvalue().decode('utf-8'))
        self.assertEqual(data['results'][0]['title'], '你好世界 🎬')

    def test_configure_skips_none_and_unsupported_streams(self):
        from app import cli_stdio

        cli_stdio.configure_stdio_utf8(None, None)
        s = io.StringIO()  # no reconfigure attribute
        cli_stdio.configure_stdio_utf8(s, None)  # must not raise
        s.write('ok')
        self.assertEqual(s.getvalue(), 'ok')

    def test_main_default_prog_unchanged(self):
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit):
                cli.main(['--help'])
        self.assertIn('app.cli', buf.getvalue())

    def test_main_custom_prog_in_help(self):
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit):
                cli.main(['--help'], prog='LinkDownloader.exe --cli')
        self.assertIn('LinkDownloader.exe --cli', buf.getvalue())


if __name__ == '__main__':
    unittest.main()
