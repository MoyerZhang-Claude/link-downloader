"""Startup migration must run only for the primary desktop instance."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class StartupMigrationTest(unittest.TestCase):
    def run_case(self, mode):
        with tempfile.TemporaryDirectory(prefix='vd-migration-') as box:
            env = dict(os.environ, APPDATA=box, PYTHONDONTWRITEBYTECODE='1')
            code = r"""
import os, runpy, sys, types
from pathlib import Path
from unittest import mock
box = Path(os.environ['APPDATA'])
data = box / 'VideoDownloader'
data.mkdir()
(data / 'config.json').write_text('original', encoding='utf-8')
pending = data / 'import_pending'
pending.mkdir()
(pending / 'config.json').write_text('pending', encoding='utf-8')
legacy = box / 'legacy'
legacy.mkdir()
(legacy / 'history.db').write_text('legacy history', encoding='utf-8')
mode = sys.argv[1]
if mode == 'agent':
    from link_agent.runtime import Runtime
    runtime = Runtime(home=box / 'agent', output=box / 'output', command=())
    runtime.prepare()
    scratch = Path(os.environ['APPDATA']) / 'VideoDownloader'
    (scratch / 'sentinel').write_text('agent data', encoding='utf-8')
    from app import config
    assert (scratch / 'config.json').read_text(encoding='utf-8') == '{}'
    assert (scratch / 'sentinel').read_text(encoding='utf-8') == 'agent data'
    assert (data / 'config.json').read_text(encoding='utf-8') == 'original'
    assert (pending / 'config.json').read_text(encoding='utf-8') == 'pending'
    sys.exit(0)
from app import config
config.ROOT = str(legacy)
assert (data / 'config.json').read_text(encoding='utf-8') == 'original'
assert pending.is_dir()
if mode == 'selftest':
    # Exercise the actual selftest path without loading media tools or accessing the network.
    core = types.ModuleType('app.core')
    core.preload = lambda: None
    core._js_runtimes = lambda: []
    core.Parser = lambda *args: None
    update = types.ModuleType('app.core_update')
    update.current_version = lambda: 'test'
    browser = types.ModuleType('app.browser')
    browser.available = lambda: False
    browser.shutdown = lambda: None
    job = types.ModuleType('app.proc_job')
    job.install = lambda: None
    with mock.patch.dict(sys.modules, {'app.core': core, 'app.core_update': update,
                                      'app.browser': browser, 'app.proc_job': job}), \
         mock.patch.object(config.Settings, 'load', return_value=config.Settings()), \
         mock.patch.object(sys, 'argv', ['main.py', '--selftest', str(box / 'result')]):
        runpy.run_path('main.py', run_name='__main__')
    assert (box / 'result').is_file()
else:
    single = types.ModuleType('app.single_instance')
    class Instance:
        primary = mode.startswith('primary')
        def close(self): pass
    single.SingleInstance = Instance
    logsafe = types.ModuleType('app.logsafe')
    logsafe.enable_crash_log = lambda data: None
    gui = types.ModuleType('app.gui')
    def run(instance):
        # GUI startup opens history: migration must already be complete here.
        if mode == 'primary_pending':
            assert (data / 'config.json').read_text(encoding='utf-8') == 'pending'
            assert not pending.exists()
        else:
            assert (data / 'history.db').read_text(encoding='utf-8') == 'legacy history'
    gui.run = run
    if mode == 'primary_auto':
        (pending / 'config.json').unlink()
        pending.rmdir()
        (data / 'config.json').unlink()
    with mock.patch.dict(sys.modules, {'app.single_instance': single, 'app.logsafe': logsafe, 'app.gui': gui}), \
         mock.patch.object(sys, 'argv', ['main.py']):
        runpy.run_path('main.py', run_name='__main__')
if mode in ('nonprimary', 'selftest'):
    assert (data / 'config.json').read_text(encoding='utf-8') == 'original'
    assert (pending / 'config.json').read_text(encoding='utf-8') == 'pending'
    assert not (data / 'history.db').exists()
"""
            result = subprocess.run([sys.executable, '-B', '-c', code, mode], cwd=ROOT,
                                    env=env, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))

    def test_nonprimary_does_not_migrate(self):
        self.run_case('nonprimary')

    def test_primary_migrates_before_gui(self):
        for mode in ('primary_pending', 'primary_auto'):
            with self.subTest(mode=mode):
                self.run_case(mode)

    def test_selftest_does_not_migrate(self):
        self.run_case('selftest')

    def test_agent_isolated_directory_is_preserved(self):
        self.run_case('agent')


if __name__ == '__main__':
    unittest.main()
