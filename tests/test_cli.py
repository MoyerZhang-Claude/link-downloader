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

    def submit(self, url, on_result, on_error, on_expand=None, probe=False, **kw):
        kind, val = self.script[url]
        if kind == 'video':
            on_result(url, val)
        elif kind == 'collection':
            (on_expand or on_error)(url, val) if on_expand else on_error(url, 'no expand', '')
        else:
            on_error(url, val, 'raw https://signed.example/x?sig=SECRET')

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

    def test_audio_only_rejects_video_quality(self):
        with self.assertRaises(cli.CLIError):
            cli.select_quality(_video().options, '720p-h264', True)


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
        code, out, _ = run_cli(['download', 'https://example.com/v1', '--json', '--output-dir', '/tmp/dl'],
                               parser=self._parser(), manager_cls=FakeManager)
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(data['status'], 'done')
        self.assertEqual(data['selected']['tag'], '1080p-h264')
        self.assertEqual(data['bytes'], 123)

    def test_download_requires_single_video(self):
        code, out, _ = run_cli(['download', 'hi', '--json'], parser=self._parser())
        self.assertEqual(code, 2)
        p = FakeParser({'https://example.com/pl': ('collection', _collection())})
        code, out, _ = run_cli(['download', 'https://example.com/pl', '--json'], parser=p)
        self.assertEqual(code, 2)

    def test_download_unknown_quality_no_manager(self):
        with unittest.mock.patch.object(cli, 'DownloadManager', side_effect=AssertionError('must not download')):
            code, out, err = run_cli(['download', 'https://example.com/v1', '--json', '--quality', 'zzz'],
                                     parser=self._parser())
        self.assertNotEqual(code, 0)


class InterruptTests(unittest.TestCase):
    def test_keyboard_interrupt_130(self):
        p = FakeParser({'https://example.com/v1': ('video', _video())})
        with unittest.mock.patch.object(cli, '_make_parser', return_value=p), \
             unittest.mock.patch.object(cli, 'DownloadManager', FakeManager), \
             unittest.mock.patch.object(cli, '_parse_one', side_effect=KeyboardInterrupt):
            code = cli.main(['download', 'https://example.com/v1'])
        self.assertEqual(code, 130)


if __name__ == '__main__':
    unittest.main()
