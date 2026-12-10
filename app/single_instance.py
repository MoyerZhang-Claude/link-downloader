"""Windows 单实例锁及唤醒通知；进程退出后由系统自动释放。"""
import ctypes
import hashlib
import os
import sys
from ctypes import wintypes


def default_name():
    """锁的名字跟着数据目录走：同一份数据只能开一个软件。
    数据目录是系统默认的 %APPDATA%/VideoDownloader 时用固定的名字（和旧版本互相认得出）；
    用环境变量把 APPDATA 指到别处（便携使用、测试）时是另一份数据，可以和正常那份同时开。"""
    from .config import DATA
    base = 'VideoDownloader.App'
    if sys.platform != 'win32':
        return base
    try:
        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        ctypes.windll.shell32.SHGetFolderPathW(None, 0x001a, None, 0, buf)       # CSIDL_APPDATA
        standard = os.path.join(buf.value, 'VideoDownloader')
    except Exception:  # noqa: BLE001
        return base
    if not buf.value or os.path.normcase(os.path.abspath(DATA)) == os.path.normcase(os.path.abspath(standard)):
        return base
    return base + '.' + hashlib.sha1(os.path.normcase(os.path.abspath(DATA)).encode('utf-8')).hexdigest()[:12]


class SingleInstance:
    def __init__(self, name=None):
        name = name or default_name()
        self._name = name
        self._lock_path = None
        self._mutex = self._event = None
        self._lock_fd = None
        self.primary = True
        if sys.platform == 'darwin' or sys.platform.startswith('linux'):
            self._acquire_posix(name)
            return
        if sys.platform != 'win32':
            return
        self._kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        for name_, args, result in (
            ('CreateMutexW', [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE),
            ('CreateEventW', [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE),
            ('WaitForSingleObject', [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
            ('SetEvent', [wintypes.HANDLE], wintypes.BOOL),
            ('ReleaseMutex', [wintypes.HANDLE], wintypes.BOOL),
            ('CloseHandle', [wintypes.HANDLE], wintypes.BOOL),
        ):
            fn = getattr(self._kernel, name_)
            fn.argtypes, fn.restype = args, result
        try:
            # 先创建通知事件，保证主进程尚在初始化时也不会丢失唤醒请求。
            self._event = self._kernel.CreateEventW(None, False, False, 'Local\\' + name + '.Activate')
            if not self._event:
                raise ctypes.WinError(ctypes.get_last_error())
            self._mutex = self._kernel.CreateMutexW(None, False, 'Local\\' + name + '.Mutex')
            if not self._mutex:
                raise ctypes.WinError(ctypes.get_last_error())
            result = self._kernel.WaitForSingleObject(self._mutex, 0)
            if result == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
            self.primary = result in (0, 0x80)  # 获得锁，或上一个进程异常退出
            if not self.primary:
                ctypes.windll.user32.AllowSetForegroundWindow(0xFFFFFFFF)
                if not self._kernel.SetEvent(self._event):
                    raise ctypes.WinError(ctypes.get_last_error())
        except Exception:
            self.close()
            raise

    def _acquire_posix(self, name):
        """macOS / Linux：数据目录里放一个锁文件，用 flock 独占（进程退出、崩溃时由系统自动释放）。
        拿不到锁说明已经有一份在跑：只通知它显示窗口，自己不当主进程。"""
        import fcntl
        from .config import DATA
        os.makedirs(DATA, exist_ok=True)
        path = os.path.join(DATA, name.replace('/', '_') + '.lock')
        self._lock_path = path
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._lock_fd = fd          # 别关：关了会释放锁（本来也没拿到）
            self.primary = False
            self._signal_existing(path)
            return
        self._lock_fd = fd
        self.primary = True

    def _signal_existing(self, path):
        """让已经在跑的那份显示窗口：往锁文件旁边写一个「唤醒」文件，主进程每 150ms 看一次。"""
        try:
            open(path + '.activate', 'w').close()
        except OSError:
            pass

    def activation_requested(self):
        if self._lock_path is not None:
            path = self._lock_path + '.activate'
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
                return True
            return False
        return bool(self._event and self._kernel.WaitForSingleObject(self._event, 0) == 0)

    def close(self):
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)       # 关掉 fd 就释放 flock
            except OSError:
                pass
            self._lock_fd = None
        if self._mutex:
            if self.primary:
                self._kernel.ReleaseMutex(self._mutex)
            self._kernel.CloseHandle(self._mutex)
            self._mutex = None
        if self._event:
            self._kernel.CloseHandle(self._event)
            self._event = None
