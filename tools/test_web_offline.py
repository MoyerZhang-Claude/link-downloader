"""Offline Web UI startup and HTTP boundary tests on Unix and Windows."""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class WebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='link-web-test-')
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name).resolve()
        cls.data = cls.root / 'state'
        cls.downloads = cls.root / 'downloads'
        cls.env = {**os.environ, 'APPDATA': str(cls.root / 'desktop')}
        for key in ('DISPLAY', 'WAYLAND_DISPLAY'):
            cls.env.pop(key, None)
        legacy = cls.root / 'desktop' / 'VideoDownloader'
        legacy.mkdir(parents=True)
        (legacy / 'bilibili.txt').write_text('desktop login file sentinel', encoding='utf-8')
        log = cls.root / 'server.log'
        with log.open('wb') as output:
            running = subprocess.Popen(cls.command(cls.data, 0), cwd=ROOT, env=cls.env, stdout=output,
                                       stderr=subprocess.STDOUT)
        cls.addClassCleanup(cls.stop, running)
        for _ in range(200):
            text = log.read_text(encoding='utf-8', errors='replace')
            if match := re.search(r'listening on http://127\.0\.0\.1:(\d+)', text):
                cls.port = int(match[1])
                cls.origin = 'http://127.0.0.1:' + match[1]
                return
            if running.poll() is not None:
                break
            time.sleep(.05)
        raise AssertionError(text)

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    @classmethod
    def command(cls, data, port):
        return [sys.executable, '-X', 'utf8', '-m', 'web.server', '--port', str(port), '--data-dir',
                str(data), '--download-dir', str(cls.downloads), '--pan-engine', str(cls.root / 'absent')]

    def request(self, path, status=200, *, data=None, headers=None):
        body = json.dumps(data).encode() if data is not None else None
        request = urllib.request.Request(self.origin + path, data=body, headers=headers or {})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            response = opener.open(request, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            self.assertEqual(response.status, status)
            return response.read()

    def test_startup_and_static_assets(self):
        self.assertEqual(json.loads(self.request('/health')), {'ok': True})
        self.assertIn(b'/app.js', self.request('/'))
        self.assertTrue(self.request('/app.js'))
        self.assertTrue(self.request('/style.css'))
        overview = json.loads(self.request('/api/overview'))
        self.assertEqual(Path(overview['directory']), self.downloads)
        self.assertTrue(overview['panError'])
        self.assertTrue((self.data / 'VideoDownloader' / 'history.db').is_file())

    def test_distinct_ports_cannot_share_data(self):
        result = subprocess.run(self.command(self.data, 0), cwd=ROOT, env=self.env,
                                capture_output=True, encoding='utf-8', timeout=8)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('无法锁定 Web UI 数据', result.stderr)

    def test_distinct_data_cannot_replace_listener(self):
        result = subprocess.run(self.command(self.root / 'other-state', self.port), cwd=ROOT, env=self.env,
                                capture_output=True, encoding='utf-8', timeout=8)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('无法监听本机端口', result.stderr)
        self.request('/health')

    def test_browser_request_checks(self):
        self.request('/health', 403, headers={'Host': 'other.invalid'})
        self.request('/api/overview', 403, headers={'Sec-Fetch-Site': 'cross-site'})
        headers = {'Origin': self.origin, 'X-Link-Downloader': '1', 'Content-Type': 'application/json'}
        self.request('/api/parse', 403, data={'text': 'not a link'})
        self.request('/api/parse', 403, data={'text': 'not a link'}, headers={**headers, 'Origin': 'https://other.invalid'})
        self.request('/api/parse', 400, data={'text': 'not a link'}, headers=headers)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux XDG paths')
    def test_linux_state_directory(self):
        env = {**self.env, 'HOME': str(self.root / 'fake-home')}
        for state, base in ((str(self.root / 'xdg-state'), self.root / 'xdg-state'),
                            ('relative-state', self.root / 'fake-home' / '.local' / 'state'),
                            ('', self.root / 'fake-home' / '.local' / 'state')):
            with self.subTest(state=state):
                result = subprocess.run(
                    [sys.executable, '-c', 'from web.server import default_data_dir; print(default_data_dir())'],
                    cwd=ROOT, env={**env, 'XDG_STATE_HOME': state},
                    capture_output=True, text=True, timeout=8, check=True,
                )
                self.assertEqual(Path(result.stdout.strip()), base / 'link-downloader')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux headless behavior')
    def test_linux_headless_open_folder(self):
        headers = {'Origin': self.origin, 'X-Link-Downloader': '1', 'Content-Type': 'application/json'}
        response = self.request('/api/open-folder', 400, data={}, headers=headers)
        self.assertIn('没有图形桌面', json.loads(response)['error'])
        self.request('/health')

    def test_bilibili_uses_isolated_data(self):
        isolated = self.data / 'VideoDownloader'
        result = subprocess.run(
            [sys.executable, '-X', 'utf8', '-c',
             'from app import bilibili; assert not bilibili.load_cookies(); print(bilibili.DATA_DIR)'],
            cwd=ROOT, env={**self.env, 'LINK_DOWNLOADER_DATA_ROOT': str(isolated)},
            capture_output=True, encoding='utf-8', timeout=8, check=True,
        )
        self.assertEqual(Path(result.stdout.strip()), isolated)
        self.assertEqual((Path(self.env['APPDATA']) / 'VideoDownloader' / 'bilibili.txt').read_text(encoding='utf-8'),
                         'desktop login file sentinel')


if __name__ == '__main__':
    unittest.main()
