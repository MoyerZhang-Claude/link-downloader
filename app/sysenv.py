"""跨平台的小工具：判断系统、用系统默认程序打开文件 / 网址、在文件管理器里选中文件、结束进程。

Windows 上用 os.startfile / explorer / taskkill；macOS 上用 open（-R 是在访达里选中）/ kill；
Linux 上用 xdg-open / gio trash 之类。其它模块不要自己再写 os.startfile 或 platform-specific 命令。
"""
import os
import signal
import subprocess
import sys

IS_WINDOWS = sys.platform == 'win32'
IS_MACOS = sys.platform == 'darwin'
IS_LINUX = sys.platform.startswith('linux')


def _run(args, **kw):
    """启动一个外部命令，不等待、不弹控制台窗口。失败返回 False。"""
    try:
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=not IS_WINDOWS,
                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if IS_WINDOWS else 0, **kw)
        return True
    except OSError:
        return False


def open_path(path):
    """用系统默认程序打开文件或文件夹（相当于双击）。返回是否成功。"""
    if not path:
        return False
    if IS_WINDOWS:
        try:
            os.startfile(path)
            return True
        except OSError:
            return False
    if IS_MACOS:
        return _run(['open', path])
    return _run(['xdg-open', path])


def open_url(url):
    """在默认浏览器里打开网址。"""
    if not url:
        return False
    if IS_WINDOWS:
        try:
            os.startfile(url)
            return True
        except OSError:
            return False
    if IS_MACOS:
        return _run(['open', url])
    return _run(['xdg-open', url])


def reveal(path):
    """在文件管理器里选中这个文件（Windows 资源管理器 / macOS 访达）。文件不存在就打开它所在的文件夹。"""
    if not path:
        return False
    path = os.path.normpath(path)
    if os.path.exists(path):
        if IS_WINDOWS:
            return _run(['explorer', '/select,', path])
        if IS_MACOS:
            return _run(['open', '-R', path])
        return _run(['xdg-open', os.path.dirname(path) or path])
    parent = os.path.dirname(path)
    if parent and os.path.isdir(parent):
        return open_path(parent)
    return False


def terminate_process(pid, force=True, children=False, wait=False):
    """结束进程（浏览器、安装程序之类不在 Job 里的子进程）。返回是否没报错。

    Windows: taskkill（children=True 时 /T 连子进程）。macOS / Linux: SIGTERM，force 时 SIGKILL。"""
    if not pid:
        return False
    if IS_WINDOWS:
        args = ['taskkill'] + (['/F'] if force else []) + (['/T'] if children else []) + ['/PID', str(pid)]
        try:
            subprocess.run(args, capture_output=True,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            return True
        except OSError:
            return False
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.kill(pid, sig)
    except OSError:
        pass
    if wait:
        import time
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except OSError:
                return True
            time.sleep(0.1)
    return True


def child_pids(pid):
    """某个进程启动的子进程（macOS / Linux 用 ps 查；Windows 没有实现，返回空列表）。"""
    if IS_WINDOWS:
        return []
    try:
        out = subprocess.run(['ps', '-axo', 'pid=,ppid='], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    kids = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    out, stack = [], [pid]
    while stack:
        for child in kids.get(stack.pop(), []):
            out.append(child)
            stack.append(child)
    return out


def process_running(pid):
    """进程还在不在。"""
    if not pid:
        return False
    try:
        if IS_WINDOWS:
            out = subprocess.run(['tasklist', '/FI', f'PID eq {pid}', '/NH'], capture_output=True, text=True,
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout
            return str(pid) in out
        os.kill(pid, 0)
        return True
    except OSError:
        return False
