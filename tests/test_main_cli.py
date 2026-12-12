"""main.py --cli dispatch tests (mocks; no GUI/Qt/native Windows).

Covers: dispatch parsing + prog name, stdio-before-dispatch ordering,
no SingleInstance on the CLI path, and normal GUI invocations
unaffected.  main.py is loaded as a module (its __main__ block does
not run); it is not a package module, so it is loaded by path.
"""
import importlib.util
import io
import os
import pathlib
import sys
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _load_main():
    spec = importlib.util.spec_from_file_location(
        'link_downloader_main', os.path.join(ROOT, 'main.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DispatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main_mod = _load_main()

    def test_dispatch_exe_cli(self):
        self.assertEqual(
            self.main_mod._cli_dispatch(['LinkDownloader.exe', '--cli', 'parse', 'x']),
            ('LinkDownloader.exe --cli', ['parse', 'x']))

    def test_dispatch_full_windows_path_uses_basename(self):
        self.assertEqual(
            self.main_mod._cli_dispatch([r'C:\app\LinkDownloader.exe', '--cli', '--help']),
            ('LinkDownloader.exe --cli', ['--help']))

    def test_dispatch_no_args_after_cli(self):
        self.assertEqual(self.main_mod._cli_dispatch(['LinkDownloader.exe', '--cli']),
                         ('LinkDownloader.exe --cli', []))

    def test_gui_invocations_unaffected(self):
        d = self.main_mod._cli_dispatch
        self.assertIsNone(d(['LinkDownloader.exe']))
        self.assertIsNone(d(['LinkDownloader.exe', '--selftest', 'out.txt', 'https://x']))
        self.assertIsNone(d(['python', 'main.py']))
        self.assertIsNone(d(['python', 'main.py', '--selftest', 'o']))
        self.assertIsNone(d(['LinkDownloader.exe', '--other']))
        self.assertIsNone(d([]))

    def test_run_cli_stdio_before_dispatch_and_no_single_instance(self):
        """Ordering: exit streams are prepared BEFORE app.cli.main runs,
        and SingleInstance is never instantiated on this path."""
        order = []
        out, err = io.StringIO(), io.StringIO()

        def fake_prepare():
            order.append('prepare')
            return out, err

        def fake_cli_main(argv, stdout=None, stderr=None, prog=None):
            order.append(('cli_main', argv, prog))
            self.assertIs(stdout, out)
            self.assertIs(stderr, err)
            return 7

        with unittest.mock.patch.object(self.main_mod, '_prepare_cli_stdio', fake_prepare), \
             unittest.mock.patch('app.cli.main', side_effect=fake_cli_main) as cli_main, \
             unittest.mock.patch('app.single_instance.SingleInstance') as si:
            code = self.main_mod.run_cli('LinkDownloader.exe --cli', ['parse', 'x'])
        self.assertEqual(code, 7)
        self.assertEqual(order[0], 'prepare')  # streams exist before dispatch
        self.assertEqual(order[1], ('cli_main', ['parse', 'x'], 'LinkDownloader.exe --cli'))
        cli_main.assert_called_once()
        si.assert_not_called()

    def test_prepare_cli_stdio_source_returns_sys_streams(self):
        """Non-frozen (source) execution: no Win32 console work, the
        interpreter streams are returned as-is."""
        with unittest.mock.patch.object(sys, 'frozen', False, create=True):
            out, err = self.main_mod._prepare_cli_stdio()
        self.assertIs(out, sys.stdout)
        self.assertIs(err, sys.stderr)

    def test_main_cli_dispatch_precedes_devnull_block(self):
        """Ordering: the actual ``__main__`` --cli dispatch must run
        before the GUI devnull-stdio block, so a frozen CLI can never
        send an initialization traceback to devnull.  core_update
        (frozen override) still installs before dispatch, and the
        normal GUI / --selftest paths are preserved after it."""
        src = pathlib.Path(ROOT, 'main.py').read_text(encoding='utf-8')
        dispatch_at = src.index('_cli_dispatch(sys.argv)')
        devnull_at = src.index('os.devnull')
        self.assertLess(dispatch_at, devnull_at)
        # Dispatch is the __main__ entry, after core_update install.
        self.assertLess(src.index("if __name__ == '__main__':"), dispatch_at)
        self.assertLess(src.index('core_update.install_override()'), dispatch_at)
        # GUI / selftest behavior preserved.
        self.assertIn('def selftest(', src)
        self.assertIn("'--selftest'", src)
        self.assertIn('SingleInstance', src)


if __name__ == '__main__':
    unittest.main()
