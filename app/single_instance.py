"""单实例锁及唤醒通知；进程退出后由系统自动释放。

Windows：命名 Mutex + 事件（Local\\…）。
macOS：数据目录自己就是锁（lockf 先拿 HOST_EXCLUSIVE 的 flock，再写 pid）：同一份数据只能开一个；
       第二个进程往 lock 文件里写「activate」，第一个进程看到 mtime 变了就把窗口弹出来（和 Windows 的唤醒一样）。
"""
import ctypes
import hashlib
import os
import struct
import sys
from ctypes import wintypes

from . import sysenv


def default_name():
    """锁的名字跟着数据目录走：同一份数据只能开一个软件。
    数据目录是系统默认的 %APPDATA%/VideoDownloader 时用固定的名字（和旧版本互相认得出）；
    用环境变量把 APPDATA 指到别处（便携使用、测试）时是另一份数据，可以和正常那份同时开。"""
    from .config import DATA
    base = 'VideoDownloader.App'
    if sysenv.IS_MAC:
        if os.path.normcase(os.path.abspath(DATA)) == os.path.normcase(sysenv.default_data_dir()):
            return base
        return base + '.' + hashlib.sha1(os.path.normcase(os.path.abspath(DATA)).encode('utf-8')).hexdigest()[:12]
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
        self._mutex = self._event = None
        self._lock_file = None
        self._lock_path = None
        self._seen_activate = 0
        self.primary = True
        if sysenv.IS_MAC:
            self._init_mac()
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

    def activation_requested(self):
        if sysenv.IS_MAC:
            try:
                st = os.stat(self._lock_path)
            except OSError:
                return False
            if st.st_mtime_ns <= self._seen_activate:
                return False
            self._seen_activate = st.st_mtime_ns
            try:
                with open(self._lock_path, 'rb') as f:
                    f.seek(4)
                    raw = f.read(4)
                    return len(raw) == 4 and 0 < struct.unpack('=I', raw)[0] < 0xFFFFFFFF
            except OSError:
                return False
        return bool(self._event and self._kernel.WaitForSingleObject(self._event, 0) == 0)

    def close(self):
        if sysenv.IS_MAC:
            if self._lock_file is not None:
                try:
                    self._lock_file.close()
                except OSError:
                    pass
                self._lock_file = None
            return
        if self._mutex:
            if self.primary:
                self._kernel.ReleaseMutex(self._mutex)
            self._kernel.CloseHandle(self._mutex)
            self._mutex = None
        if self._event:
            self._kernel.CloseHandle(self._event)
            self._event = None

    # ------------------------------------------------------------ macOS
    def _init_mac(self):
        import fcntl
        from .config import DATA
        os.makedirs(DATA, exist_ok=True)
        self._lock_path = os.path.join(DATA, 'lock')
        f = open(self._lock_path, 'a+b')
        try:
            fcntl.lockf(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # 已经有一个在跑：告诉它把窗口弹出来（往同一个 pid 后面写一个计数，文件会被加锁的进程监听），然后本进程退出
            try:
                with open(self._lock_path, 'r+b') as side:          # 不能在这里加锁：第一个进程要读这个文件，加了锁两边都会卡住
                    head = side.read(8)
                    n = 1
                    if len(head) == 8:
                        cur = struct.unpack('=I', head[4:])[0]
                        if cur != 0xFFFFFFFF:
                            n = cur + 1
                    side.seek(4)
                    side.write(struct.pack('=I', n))
                    side.flush()
                    os.fsync(side.fileno())
            except OSError:
                pass                                   # 写不进去就算了（界面还能用，只是不会弹到前面）
            f.close()
            self.primary = False
            return
        self._lock_file = f
        f.seek(0)
        f.truncate()
        f.write(struct.pack('=iI', os.getpid(), 0xFFFFFFFF))       # 0xFFFFFFFF = 老进程残留的「唤醒」请求，忽略
        f.flush()
        self._seen_activate = os.stat(self._lock_path).st_mtime_ns
        self.primary = True
