"""Windows stdio helper tests: mocks only, no native Windows execution.

Covers: inherited handles inspected first (pipe/file path never calls
AttachConsole), AttachConsole only when handles are unusable (then
re-read), devnull fallback, and UTF-8 configuration guards.
"""
import io
import os
import sys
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


if __name__ == '__main__':
    unittest.main()
