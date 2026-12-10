"""子进程跟着软件一起退出（Windows Job Object；macOS 进程组 + atexit 兜底）。

Windows 上父进程退出不会带走子进程：退出软件时如果正在合并音视频、生成弹幕版，ffmpeg 会留在后台继续跑，
占着 CPU 和文件，用户还看不到；软件崩溃时网盘引擎、内置浏览器也会留下。

做法：启动时建一个「关闭时结束所有成员」的 Job，之后用 subprocess 启动的每个子进程都放进去
（ffmpeg / ffprobe、yt-dlp 调用的 Deno、网盘引擎、内置浏览器……它们再启动的进程也自动在里面）。
软件不管怎么结束（正常退出、崩溃、被任务管理器结束），系统关掉 Job 句柄时会把里面的进程全部结束。

软件自己不进 Job：用 os.startfile 打开的播放器、资源管理器是用户要留着用的，不能跟着软件一起关。
需要留下来的子进程（重启软件时的新进程）用 `with proc_job.detached():` 启动。

macOS：ffmpeg / 网盘引擎 / 浏览器都是本进程的子进程，正常退出时把它们一起结束（atexit + 退出前调用 stop_all）；
用户用 /usr/bin/open 打开的文件、Finder 不在这里面，不受影响。
"""
import ctypes
import atexit
import os
import signal
import subprocess
import sys
import threading
from contextlib import contextmanager
from ctypes import wintypes

_job = None
_local = threading.local()
_children = set()           # macOS：本进程启动、还没结束的子进程（Popen 对象）

_KILL_ON_JOB_CLOSE = 0x2000
_EXTENDED_LIMIT_INFORMATION = 9


class _BasicLimits(ctypes.Structure):
    _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64), ('PerJobUserTimeLimit', ctypes.c_int64),
                ('LimitFlags', wintypes.DWORD), ('MinimumWorkingSetSize', ctypes.c_size_t),
                ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD),
                ('SchedulingClass', wintypes.DWORD)]


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in ('ReadOperationCount', 'WriteOperationCount', 'OtherOperationCount',
                                               'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [('BasicLimitInformation', _BasicLimits), ('IoInfo', _IoCounters),
                ('ProcessMemoryLimit', ctypes.c_size_t), ('JobMemoryLimit', ctypes.c_size_t),
                ('PeakProcessMemoryUsed', ctypes.c_size_t), ('PeakJobMemoryUsed', ctypes.c_size_t)]


def install():
    """程序启动时调用一次。返回是否生效（不是 Windows、或系统不允许时返回 False，软件照常运行）。"""
    global _job
    if _job is not None:
        return True
    if sys.platform == 'darwin':
        return _install_mac()
    if sys.platform != 'win32':
        return False
    try:
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return False
        info = _ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, _EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(job)
            return False
    except (OSError, AttributeError):
        return False
    _job = job          # 句柄一直留到进程结束：进程一没，系统关掉它，Job 里的子进程随之结束

    original = subprocess.Popen.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        if getattr(_local, 'detached', 0):
            return
        try:
            k32.AssignProcessToJobObject(_job, int(self._handle))
        except Exception:  # noqa: BLE001 - 放不进去就算了，不影响子进程运行
            pass

    subprocess.Popen.__init__ = init
    return True


def _install_mac():
    """记下本进程启动的每个子进程；软件正常退出 / 被 kill 时把它们结束。
    在 detached() 里启动的（重启软件时的新进程）不记，退出后继续运行。"""
    global _job
    if _local.__dict__.get('mac_installed'):
        return True
    _local.mac_installed = True
    original = subprocess.Popen.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        if getattr(_local, 'detached', 0):
            return
        _children.add(self)

    subprocess.Popen.__init__ = init
    _job = 'mac'
    atexit.register(stop_all)
    def _on_signal(signum, _frame):
        stop_all()
        sys.exit(128 + signum)
    for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, 'SIGHUP', None)):
        if sig is None:
            continue
        try:
            if signal.getsignal(sig) is signal.SIG_IGN:
                continue
            signal.signal(sig, _on_signal)
        except (OSError, ValueError):
            pass    # 不在主线程里安装时会失败：照常运行，退出时还有 atexit
    return True


def stop_all(timeout=4.0):
    """结束本进程启动的所有子进程（先请它们正常退出，再强制）。macOS 用；Windows 靠 Job 自动结束。"""
    import time
    procs = [p for p in list(_children) if p.poll() is None]
    for p in procs:
        try:
            if p.stdin:
                p.stdin.close()
        except (OSError, ValueError):
            pass
    for p in procs:
        try:
            p.terminate()           # 发给子进程本身；它启动的孙进程不在同一进程组里的管不到，下面按进程组再收一次
        except OSError:
            pass
    end = time.monotonic() + timeout
    for p in procs:
        left = max(0.0, end - time.monotonic())
        try:
            p.wait(timeout=left)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (OSError, AttributeError):
                try:
                    p.kill()
                except OSError:
                    pass
    _children.clear()


@contextmanager
def detached():
    """在这个 with 里启动的子进程不进 Job，软件退出后继续运行。"""
    _local.detached = getattr(_local, 'detached', 0) + 1
    try:
        yield
    finally:
        _local.detached -= 1
