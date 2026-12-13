"""单实例锁及唤醒通知；进程退出后由系统自动释放。

Windows：命名互斥体 + 事件，后起的那次用 SetEvent 叫醒已经开着的那个。
Linux / macOS：数据目录对应的 Unix socket，先起的监听，后起的连上去说一声「激活」就退出，
前一个在 gui.run 的 activation_timer 里轮询 activation_requested()，收到就把窗口抬出来。
"""
import ctypes
import errno
import hashlib
import os
import sys
import tempfile
import threading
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


def _posix_socket_paths(name):
    """socket 的候选路径：优先 XDG_RUNTIME_DIR（/run/user/1000，权限天然是本人的），写不了就用临时目录。
    文件名里带数据目录的哈希：便携版和正常那份互不干扰；临时目录那份再加上用户 ID，多用户共用也不撞。"""
    from .config import DATA
    digest = hashlib.sha1(os.path.normcase(os.path.abspath(DATA)).encode('utf-8')).hexdigest()[:12]
    paths = []
    runtime = os.environ.get('XDG_RUNTIME_DIR')
    if runtime:
        paths.append(os.path.join(runtime, f'{name}.{digest}.sock'))
    paths.append(os.path.join(tempfile.gettempdir(), f'link-downloader.{os.getuid()}.{name}.{digest}.sock'))
    return paths


class SingleInstance:
    def __init__(self, name=None):
        name = name or default_name()
        self._mutex = self._event = None
        self._sock = None
        self._path = ''
        self._owns_socket = False            # 这个 socket 文件是不是自己建的（退出时才由自己删）
        self._activated = threading.Event()
        self.primary = True
        if sys.platform == 'win32':
            self._init_windows(name)
        else:
            self._init_posix(name)

    # ---------------------------------------------------------------- Windows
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

    # ---------------------------------------------------------------- Linux / macOS
    def _init_posix(self, name):
        import socket
        for path in _posix_socket_paths(name):
            for attempt in range(2):
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.bind(path)
                except OSError as exc:
                    sock.close()
                    if exc.errno == errno.EADDRINUSE:
                        if self._notify_existing(path):
                            self.primary = False     # 已经开着一个：叫它抬窗口，这次启动就退出
                            return
                        try:                         # 上次异常退出留下的 socket 文件
                            os.unlink(path)
                        except OSError:
                            break
                        continue
                    break                            # 这个目录写不了（只读的 /run），换下一个候选
                sock.listen(4)
                sock.settimeout(0.5)                 # 定期醒来，主线程关掉 socket 时线程能退出
                self._sock = sock
                self._path = path
                self._owns_socket = True
                threading.Thread(target=self._serve, args=(sock,), daemon=True,
                                 name='single-instance').start()
                return
        # 哪个候选都没拿到：宁可多开一个窗口，也别让软件打不开

    def _notify_existing(self, path):
        import socket
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(2)
                conn.connect(path)
                conn.sendall(b'activate')
            return True
        except OSError:
            return False

    def _serve(self, sock):
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                if not self._owns_socket:
                    return
                continue                         # 只是 accept 超时，接着等
            try:
                conn.settimeout(2)
                if conn.recv(64).startswith(b'activate'):
                    self._activated.set()
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    # ---------------------------------------------------------------- 通用
    def activation_requested(self):
        if sys.platform != 'win32':
            if self._activated.is_set():
                self._activated.clear()
                return True
            return False
        return bool(self._event and self._kernel.WaitForSingleObject(self._event, 0) == 0)

    def close(self):
        if sys.platform != 'win32':
            if self._owns_socket:
                sock, self._sock = self._sock, None
                self._owns_socket = False
                try:
                    sock.close()
                except OSError:
                    pass
                try:
                    os.unlink(self._path)
                except OSError:
                    pass
            return
        if self._mutex:
            if self.primary:
                self._kernel.ReleaseMutex(self._mutex)
            self._kernel.CloseHandle(self._mutex)
            self._mutex = None
        if self._event:
            self._kernel.CloseHandle(self._event)
            self._event = None
