"""Windows stdio helper for the frozen (windowed) exe in ``--cli`` mode.

A windowed PyInstaller exe inherits no usable Python ``sys.stdout`` /
``sys.stderr`` (they are ``None``), but the *OS* handles it was launched
with may still be perfectly usable -- and must be honoured first:

* Launched from a console, a pipe (subprocess capture) or with output
  redirected to a file, the inherited OS stdout/stderr handles are
  valid.  We wrap *those* handles, so piped / redirected output keeps
  going to the pipe / file.  ``AttachConsole`` must NOT be called in
  this case: attaching would point output at the parent console and
  silently break pipes and redirection.
* Only when an inherited handle is unusable (``NULL`` /
  ``INVALID_HANDLE_VALUE``, e.g. the exe was double-clicked) do we call
  ``AttachConsole(ATTACH_PARENT_PROCESS)`` to attach to the parent
  console (if any) and then re-read the std handles.

``AttachConsole`` only controls *where* output goes (which console the
process is attached to).  It does not make the calling shell wait for
this process, synchronise with it, or provide Ctrl-C / exit-code
propagation -- an interactive ``cmd.exe`` caller that needs to wait for
the CLI must use ``start /wait`` (see HEADLESS.md).

Handles returned by ``GetStdHandle`` are owned by the process CRT /
parent and are never closed here.  Each stream is built around a
*duplicate* of the std handle, so closing one Python stream cannot
close the shared std handle or its sibling stream (stdout and stderr
may share one redirected file/pipe).

This module is deliberately importable off Windows and every Win32
boundary (``kernel32``, handle duplication, stream construction) can be
injected, so the logic is unit-testable with mocks on any platform.
No console work happens for normal GUI runs: only the ``--cli`` path
in ``main.py`` calls :func:`prepare_windows_stdio`.
"""
import io
import os
import sys

ATTACH_PARENT_PROCESS = -1
STD_OUTPUT_HANDLE = -11
STD_ERROR_HANDLE = -12

# INVALID_HANDLE_VALUE as an unsigned pointer value.  ctypes may surface
# it as -1 (signed) or as 2**64-1 / 2**32-1 (unsigned), depending on
# how the call's restype is declared, so all spellings count as invalid.
_INVALID = {None, 0, -1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF}


def is_valid_handle(handle):
    return handle not in _INVALID


def _load_kernel32():
    import ctypes

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.GetStdHandle.argtypes = [ctypes.c_ulong]
    kernel32.GetStdHandle.restype = ctypes.c_void_p
    kernel32.AttachConsole.argtypes = [ctypes.c_ulong]
    kernel32.AttachConsole.restype = ctypes.c_bool
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.DuplicateHandle.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_ulong, ctypes.c_bool,
        ctypes.c_ulong]
    kernel32.DuplicateHandle.restype = ctypes.c_bool
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool
    return kernel32


def _get_std_handles(kernel32):
    return (kernel32.GetStdHandle(STD_OUTPUT_HANDLE),
            kernel32.GetStdHandle(STD_ERROR_HANDLE))


def _duplicate_handle(kernel32, handle):
    """Return a new, independently-owned handle referring to ``handle``.

    The original (parent/CRT-owned) handle is left untouched, so closing
    the duplicate cannot close the shared std handle.
    """
    proc = kernel32.GetCurrentProcess()
    import ctypes

    new_handle = ctypes.c_void_p()
    ok = kernel32.DuplicateHandle(
        proc, handle, proc, ctypes.byref(new_handle), 0, False,
        0x00000002)  # DUPLICATE_SAME_ACCESS
    if not ok or not new_handle.value:
        raise OSError('DuplicateHandle failed')
    return new_handle.value


def _stream_from_handle(handle, kernel32):
    """Build a UTF-8 text stream around a duplicate of ``handle``."""
    import msvcrt

    dup = _duplicate_handle(kernel32, handle)
    try:
        fd = msvcrt.open_osfhandle(dup, os.O_WRONLY)
    except Exception:
        try:
            kernel32.CloseHandle(dup)
        except Exception:
            pass
        raise
    # open_osfhandle() takes ownership of ``dup``: closing the fd (via
    # the FileIO below) closes the duplicate, never the original std
    # handle.  If stream construction fails after the fd exists, close
    # the fd/raw so the duplicated handle is not leaked; the original
    # handle is never touched here.
    raw = None
    try:
        raw = io.FileIO(fd, 'w', closefd=True)
        return io.TextIOWrapper(io.BufferedWriter(raw), encoding='utf-8',
                                errors='backslashreplace', line_buffering=True)
    except Exception:
        # Close exactly once: if FileIO was constructed, closing it
        # already closes the fd it owns; only close the fd directly
        # when no FileIO exists.
        if raw is not None:
            try:
                raw.close()
            except Exception:
                pass
        else:
            try:
                os.close(fd)
            except Exception:
                pass
        raise


def configure_stdio_utf8(out=None, err=None):
    """Reconfigure supported streams to UTF-8 / backslashreplace.

    Called by ``app.cli.main`` after streams exist (either the frozen
    Win32 streams above or the interpreter's own streams for source
    runs).  Streams that are ``None`` or do not support ``reconfigure``
    (e.g. ``io.StringIO`` in tests) are left untouched rather than
    raising.  JSON output is unaffected: it is ``ensure_ascii=True``
    (pure ASCII), which encodes identically under UTF-8.
    """
    for stream in (out, err):
        if stream is None:
            continue
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding='utf-8', errors='backslashreplace')
        except Exception:  # ValueError / OSError / UnsupportedOperation
            continue


def prepare_windows_stdio(kernel32=None, *, make_stream=None, get_handles=None):
    """Return ``(stdout, stderr)`` text streams for frozen Win32 CLI mode.

    Inspects inherited OS std handles first; calls
    ``AttachConsole(ATTACH_PARENT_PROCESS)`` only if a handle is
    unusable, then re-reads them.  Any handle that is still unusable
    falls back to a devnull stream so CLI output code never has to
    deal with ``None``.  A handle that looks usable but fails while
    building its stream (duplication / ``open_osfhandle`` / ``FileIO``
    / ``TextIOWrapper``) likewise falls back, per stream, to a UTF-8
    devnull stream instead of propagating -- ``prepare_windows_stdio``
    runs before ``sys.stdout``/``sys.stderr`` are assigned in
    ``main.py``, so a raise here would leave the process with no
    usable stdio at all.

    ``make_stream(handle) -> text stream`` and ``get_handles(kernel32)
    -> (out_handle, err_handle)`` are injectable for tests; the
    defaults use the real Win32 APIs.
    """
    if kernel32 is None:
        kernel32 = _load_kernel32()
    read_handles = get_handles or _get_std_handles
    out_handle, err_handle = read_handles(kernel32)
    if not is_valid_handle(out_handle) or not is_valid_handle(err_handle):
        # Inherited handles unusable (double-click / no console):
        # attach to the parent console, if any, then re-read.
        try:
            kernel32.AttachConsole(ATTACH_PARENT_PROCESS)
        except Exception:
            pass
        out_handle, err_handle = read_handles(kernel32)

    def _devnull_stream():
        return open(os.devnull, 'w', encoding='utf-8',
                    errors='backslashreplace')

    def build(handle):
        if not is_valid_handle(handle):
            return _devnull_stream()
        try:
            if make_stream is not None:
                return make_stream(handle)
            return _stream_from_handle(handle, kernel32)
        except Exception:
            return _devnull_stream()

    return build(out_handle), build(err_handle)
