"""Windows stdio helper tests: mocks only, no native Windows execution.

Covers: inherited handles inspected first (pipe/file path never calls
AttachConsole), AttachConsole only when handles are unusable (then
re-read), devnull fallback, and UTF-8 configuration guards.
"""
import ctypes
import io
import os
import sys
import types
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import cli_stdio  # noqa: E402


class FakeKernel32:
    """Scripted GetStdHandle / AttachConsole double recording call order."""

    def __init__(self, handle_sequences):
        # handle_sequences: list of (out, err) tuples; each pair of
        # GetStdHandle calls consumes the next tuple (last one repeats).
        self.sequences = list(handle_sequences)
        self.calls = []
        self._reads = 0

    def GetStdHandle(self, which):
        self.calls.append(('GetStdHandle', which))
        idx = min(self._reads // 2, len(self.sequences) - 1)
        self._reads += 1
        out, err = self.sequences[idx]
        return out if which == cli_stdio.STD_OUTPUT_HANDLE else err

    def AttachConsole(self, pid):
        self.calls.append(('AttachConsole', pid))
        return True

    def CloseHandle(self, handle):
        self.calls.append(('CloseHandle', handle))
        return True


def _factory_factory(made):
    def make(handle):
        stream = io.StringIO()
        made.append((handle, stream))
        return stream
    return make


class InheritedHandleTests(unittest.TestCase):
    def test_usable_inherited_handles_never_attach(self):
        """Pipe/file redirection path: inherited handles are usable, so
        streams wrap them and AttachConsole is never called."""
        made = []
        k = FakeKernel32([(111, 222)])
        out, err = cli_stdio.prepare_windows_stdio(k, make_stream=_factory_factory(made))
        self.assertEqual([h for h, _ in made], [111, 222])
        self.assertIs(out, made[0][1])
        self.assertIs(err, made[1][1])
        self.assertNotIn('AttachConsole', [c[0] for c in k.calls])
        # Inherited handles are inspected FIRST.
        self.assertEqual(k.calls[0], ('GetStdHandle', cli_stdio.STD_OUTPUT_HANDLE))
        self.assertEqual(k.calls[1], ('GetStdHandle', cli_stdio.STD_ERROR_HANDLE))

    def test_unusable_handles_attach_then_reread(self):
        """Double-click path: handles invalid -> AttachConsole(-1) ->
        handles re-read, streams built from the new handles."""
        made = []
        k = FakeKernel32([(-1, 0), (333, 444)])
        cli_stdio.prepare_windows_stdio(k, make_stream=_factory_factory(made))
        self.assertEqual([h for h, _ in made], [333, 444])
        kinds = [c[0] for c in k.calls]
        self.assertEqual(kinds.count('AttachConsole'), 1)
        attach_at = kinds.index('AttachConsole')
        # Handles were inspected before attaching, and re-read after.
        self.assertEqual(kinds[:attach_at], ['GetStdHandle', 'GetStdHandle'])
        self.assertTrue(all(c == 'GetStdHandle' for c in kinds[attach_at + 1:]))
        self.assertEqual(k.calls[attach_at], ('AttachConsole', cli_stdio.ATTACH_PARENT_PROCESS))
        self.assertEqual(cli_stdio.ATTACH_PARENT_PROCESS, -1)

    def test_one_bad_handle_still_attaches_once(self):
        made = []
        k = FakeKernel32([(111, -1), (111, 444)])
        cli_stdio.prepare_windows_stdio(k, make_stream=_factory_factory(made))
        self.assertEqual([c[0] for c in k.calls].count('AttachConsole'), 1)
        self.assertEqual([h for h, _ in made], [111, 444])

    def test_still_unusable_falls_back_to_devnull(self):
        made = []
        k = FakeKernel32([(-1, -1)])
        out, err = cli_stdio.prepare_windows_stdio(k, make_stream=_factory_factory(made))
        self.assertEqual(made, [])  # no stream built from invalid handles
        self.assertIsNotNone(out)
        self.assertIsNotNone(err)
        out.write('discarded')
        err.write('discarded')
        out.close()
        err.close()

    def test_original_handles_never_closed(self):
        """prepare must not close parent/CRT-owned std handles; only
        duplicates (inside the real stream factory) are closable."""
        made = []
        k = FakeKernel32([(111, 222)])
        cli_stdio.prepare_windows_stdio(k, make_stream=_factory_factory(made))
        self.assertNotIn('CloseHandle', [c[0] for c in k.calls])


class StreamBuildFailureFallbackTests(unittest.TestCase):
    """A seemingly-valid handle whose stream build raises (duplication /
    open_osfhandle / FileIO / TextIOWrapper failure, injected here via
    make_stream) must fall back per-stream to a usable UTF-8 devnull
    stream instead of propagating -- prepare_windows_stdio runs before
    sys.stdout/sys.stderr are assigned, so a raise would leave the
    process with no usable stdio.  The sibling stream must still be
    built normally."""

    def _assert_usable_devnull(self, stream):
        self.assertIsNotNone(stream)
        self.assertEqual(stream.encoding.lower().replace('_', '-'), 'utf-8')
        stream.write('discarded')  # must not raise
        stream.close()

    def test_stdout_build_failure_falls_back_stderr_still_built(self):
        err_stream = io.StringIO()

        def make_stream(handle):
            if handle == 111:
                raise OSError('DuplicateHandle failed')
            return err_stream

        k = FakeKernel32([(111, 222)])
        out, err = cli_stdio.prepare_windows_stdio(
            k, make_stream=make_stream)  # must not raise
        self.assertIs(err, err_stream)
        self._assert_usable_devnull(out)

    def test_stderr_build_failure_falls_back_stdout_still_built(self):
        out_stream = io.StringIO()

        def make_stream(handle):
            if handle == 222:
                raise OSError('open_osfhandle failed')
            return out_stream

        k = FakeKernel32([(111, 222)])
        out, err = cli_stdio.prepare_windows_stdio(
            k, make_stream=make_stream)  # must not raise
        self.assertIs(out, out_stream)
        self._assert_usable_devnull(err)


class DuplicateHandleTests(unittest.TestCase):
    def test_duplicate_handle_writes_through_byref_pointer(self):
        """Discriminating: the fake only accepts a byref pointer and
        writes the duplicate value through it.  Passing the c_void_p
        value/copy directly (old bug) has no ``_obj`` and fails here,
        while the correct ``ctypes.byref(new_handle)`` call returns
        exactly the value written through the pointer."""
        dup_value = 424242
        seen = {}

        class FakeK32:
            def GetCurrentProcess(self):
                return 777

            def DuplicateHandle(self, h_proc, h_source, h_target_proc,
                                lp_target, access, inherit, options):
                seen['args'] = (h_proc, h_source, h_target_proc,
                                access, inherit, options)
                target = getattr(lp_target, '_obj', None)
                if target is None or not isinstance(target, ctypes.c_void_p):
                    raise AssertionError(
                        'DuplicateHandle output arg must be passed by '
                        'pointer via ctypes.byref(new_handle), not by value')
                target.value = dup_value
                return True

            def CloseHandle(self, handle):
                raise AssertionError('original handle must not be closed')

        result = cli_stdio._duplicate_handle(FakeK32(), 111)
        self.assertEqual(result, dup_value)
        self.assertEqual(seen['args'], (777, 111, 777, 0, False, 0x00000002))


class StreamFromHandleCleanupTests(unittest.TestCase):
    """_stream_from_handle must close its duplicated handle/fd when
    FileIO/TextIOWrapper construction fails after open_osfhandle, and
    must never close the original std handle."""

    def _assert_construction_failure_closes_fd(self, patch_target):
        fd = os.open(os.devnull, os.O_WRONLY)
        closed_handles = []
        seen_dup = []

        fake_msvcrt = types.ModuleType('msvcrt')

        def fake_open_osfhandle(dup, flags):
            seen_dup.append(dup)
            return fd

        setattr(fake_msvcrt, 'open_osfhandle', fake_open_osfhandle)

        class FakeK32:
            def CloseHandle(self, handle):
                closed_handles.append(handle)
                return True

        with unittest.mock.patch.object(
                cli_stdio, '_duplicate_handle', return_value=9999), \
             unittest.mock.patch.dict(sys.modules, {'msvcrt': fake_msvcrt}), \
             unittest.mock.patch(patch_target, side_effect=OSError('boom')):
            with self.assertRaises(OSError):
                cli_stdio._stream_from_handle(111, FakeK32())
        self.assertEqual(seen_dup, [9999])  # dup was handed to open_osfhandle
        # The fd (which now owns the duplicate) must be closed: fstat
        # on it must fail with EBADF.
        with self.assertRaises(OSError):
            os.fstat(fd)
        # Original (111) untouched; dup (9999) owned by the fd, so no
        # CloseHandle call at all after open_osfhandle succeeded.
        self.assertEqual(closed_handles, [])

    def test_fileio_failure_closes_fd(self):
        self._assert_construction_failure_closes_fd('io.FileIO')

    def test_textiowrapper_failure_closes_fd(self):
        self._assert_construction_failure_closes_fd('io.TextIOWrapper')


class ConfigureUtf8Tests(unittest.TestCase):
    def test_reconfigures_supported_streams_to_utf8(self):
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding='cp950', errors='strict')
        cli_stdio.configure_stdio_utf8(stream, None)
        self.assertEqual(stream.encoding.lower().replace('_', '-'), 'utf-8')
        self.assertEqual(stream.errors, 'backslashreplace')

    def test_skips_none_and_unsupported(self):
        cli_stdio.configure_stdio_utf8(None, None)
        cli_stdio.configure_stdio_utf8(io.StringIO(), object())

    def test_reconfigure_failure_does_not_raise(self):
        class Bad:
            def reconfigure(self, **kw):
                raise ValueError('nope')
        cli_stdio.configure_stdio_utf8(Bad(), Bad())  # must not raise


class PerChannelAttachTests(unittest.TestCase):
    def test_valid_inherited_channel_survives_attach(self):
        """Only stderr missing: after AttachConsole the re-read stdout
        value must NOT replace the inherited pipe handle."""
        made = []
        k = FakeKernel32([(111, -1), (999, 444)])
        cli_stdio.prepare_windows_stdio(k, make_stream=_factory_factory(made))
        self.assertEqual([h for h, _ in made], [111, 444])


class DebugLogTests(unittest.TestCase):
    def test_noop_when_env_unset(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(cli_stdio.DEBUG_ENV, None)
            cli_stdio.debug_log('x', a=1)  # must not raise or write

    def test_writes_stages_when_env_set(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'stdio.log')
            with unittest.mock.patch.dict(os.environ, {cli_stdio.DEBUG_ENV: path}), \
                    unittest.mock.patch.object(cli_stdio.sys, 'argv', [
                        'LinkDownloader.exe', '--cli', 'parse',
                        'https://example.invalid/?token=signed-secret']):
                k = FakeKernel32([(111, 222)])
                cli_stdio.prepare_windows_stdio(k, make_stream=_factory_factory([]))
            with open(path, encoding='utf-8') as log_file:
                text = log_file.read()
        for event in ('start', 'inherited', 'stream_ok'):
            self.assertIn(event, text)
        self.assertNotIn('attach_console', text)
        self.assertNotIn('signed-secret', text)

    def test_logs_build_failure_reason(self):
        import tempfile

        def boom(handle):
            raise OSError('open_osfhandle failed')

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'stdio.log')
            with unittest.mock.patch.dict(os.environ, {cli_stdio.DEBUG_ENV: path}):
                out, err = cli_stdio.prepare_windows_stdio(
                    FakeKernel32([(111, 222)]), make_stream=boom)
            out.close()
            err.close()
            with open(path, encoding='utf-8') as log_file:
                text = log_file.read()
        self.assertIn('fallback_devnull', text)
        self.assertIn('open_osfhandle failed', text)

    def test_unwritable_log_path_never_raises(self):
        bad = os.path.join(os.path.dirname(__file__), 'no', 'such', 'dir', 'x.log')
        with unittest.mock.patch.dict(os.environ, {cli_stdio.DEBUG_ENV: bad}):
            cli_stdio.debug_log('x')


class FlushStreamsTests(unittest.TestCase):
    def test_flush_errors_are_swallowed(self):
        class Broken(io.StringIO):
            def flush(self):
                raise BrokenPipeError(32, 'pipe closed')

        good = io.StringIO()
        cli_stdio.flush_streams(Broken(), good)  # must not raise
        cli_stdio.flush_streams(None, None)


if __name__ == '__main__':
    unittest.main()
