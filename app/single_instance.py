"""单实例锁及唤醒通知；进程退出后由系统自动释放。

- Windows：命名 Mutex + Event（原来的做法，和旧版互相认得出）。
- macOS / Linux：数据目录下的 instance.lock 用 flock 上锁（进程怎么退出都会自动释放），
  主实例在 127.0.0.1 的随机端口上听一个小 TCP 服务，端口写在 instance.port；
  第二次启动的进程连上去说一句 activate 就退出，主实例把窗口弹到前面。
"""
import ctypes
import hashlib
import os
import socket
import sys
import threading

from ctypes import wintypes


def default_name():
    """锁的名字跟着数据目录走：同一份数据只能开一个软件。
    数据目录是系统默认的位置时用固定的名字（和旧版本互相认得出）；
    用环境变量把数据目录指到别处（便携使用、测试）时是另一份数据，可以和正常那份同时开。"""
    from .config import DATA, data_root
    base = 'VideoDownloader.App'
    if sys.platform == 'win32':
        try:
            buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
            ctypes.windll.shell32.SHGetFolderPathW(None, 0x001a, None, 0, buf)       # CSIDL_APPDATA
            standard = os.path.join(buf.value, 'VideoDownloader')
        except Exception:  # noqa: BLE001
            return base
        if not buf.value or os.path.normcase(os.path.abspath(DATA)) == os.path.normcase(os.path.abspath(standard)):
            return base
        return base + '.' + hashlib.sha1(os.path.normcase(os.path.abspath(DATA)).encode('utf-8')).hexdigest()[:12]
    if os.path.normcase(os.path.abspath(DATA)) == os.path.normcase(os.path.abspath(data_root())):
        return base
    return base + '.' + hashlib.sha1(os.path.normcase(os.path.abspath(DATA)).encode('utf-8')).hexdigest()[:12]


def _android():
    return 'ANDROID_ARGUMENT' in os.environ or 'ANDROID_ROOT' in os.environ


class SingleInstance:
    def __init__(self, name=None):
        name = name or default_name()
        self._mutex = self._event = None
        self._lockf = None
        self._server = None
        self._portfile = None
        self._activated = threading.Event()
        self.primary = True
        if sys.platform == 'win32':
            self._init_windows(name)
        elif sys.platform == 'darwin' or (sys.platform.startswith('linux') and not _android()):
            self._init_posix(name)

    # ------------------------------------------------------------ Windows
    def _init_windows(self, name):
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

    # ------------------------------------------------------------ macOS / Linux
    def _init_posix(self, name):
        import fcntl
        from .config import DATA
        try:
            os.makedirs(DATA, exist_ok=True)
        except OSError:
            return
        self._portfile = os.path.join(DATA, 'instance.port')
        try:
            self._lockf = open(os.path.join(DATA, 'instance.lock'), 'a+b')
        except OSError:
            return
        try:
            fcntl.flock(self._lockf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.primary = True
        except OSError:
            self.primary = False
        if not self.primary:
            self._wake_existing()
            return
        # 主实例：清掉上一次留下的端口文件（进程崩溃时来不及删）
        try:
            os.remove(self._portfile)
        except OSError:
            pass
        self._start_server()

    def _start_server(self):
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(('127.0.0.1', 0))
            srv.listen(8)
            srv.settimeout(0.5)
        except OSError:
            return
        self._server = srv
        port = srv.getsockname()[1]
        try:
            tmp = self._portfile + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(str(port))
            os.replace(tmp, self._portfile)
        except OSError:
            pass

        def loop():
            while self._server is srv:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                with conn:
                    try:
                        conn.settimeout(2)
                        if conn.recv(64).strip() == b'activate':
                            self._activated.set()
                    except OSError:
                        pass

        threading.Thread(target=loop, daemon=True, name='single-instance').start()

    def _wake_existing(self):
        try:
            with open(self._portfile, encoding='utf-8') as f:
                port = int(f.read().strip())
        except (OSError, ValueError):
            return
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=2) as s:
                s.sendall(b'activate\n')
        except OSError:
            pass

    def activation_requested(self):
        if self._event and self._kernel.WaitForSingleObject(self._event, 0) == 0:
            return True
        if self._activated.is_set():
            self._activated.clear()
            return True
        return False

    def close(self):
        if self._mutex:
            if self.primary:
                self._kernel.ReleaseMutex(self._mutex)
            self._kernel.CloseHandle(self._mutex)
            self._mutex = None
        if self._event:
            self._kernel.CloseHandle(self._event)
            self._event = None
        if self._server is not None:
            srv, self._server = self._server, None
            try:
                srv.close()
            except OSError:
                pass
        if self.primary and self._portfile:
            try:
                os.remove(self._portfile)
            except OSError:
                pass
        if self._lockf is not None:
            try:
                self._lockf.close()
            except OSError:
                pass
            self._lockf = None
