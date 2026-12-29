"""只读借用软件（桌面版）的设置和组件：代理、下载文件夹、网站登录、在线更新的解析内核、YouTube 组件。

软件的数据目录只看不改：不触发设置迁移，不换上待生效的内核，校验不过就当没有，也不删除。
"""
import base64
import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path

from app import fsutil, secure_store

from .runtime import FROZEN, Problem, check_local, media_digest, read_regular, real

FOLDER = 'AI 下载'
NO_DENO = ('软件还没有 YouTube 组件，这次的清晰度可能不全，也可能解析失败。'
           '请打开软件，在「设置 → 解析内核」里点「现在下载」，再重新解析。')


def settings(folder):
    """软件设置文件的原文。没装过、没打开过、读不出时是空的。"""
    try:
        data = json.loads(read_regular(real(folder) / 'config.json', 4 * 1024 * 1024)) if folder else {}
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError, Problem):
        return {}


def saved_proxy(folder):
    """软件里填的代理原文。换了 Windows 账户解不开时当作没填。"""
    data = settings(folder)
    try:
        if text := data.get('proxy'):          # 很早的版本没有加密
            return text.strip()
        blob = base64.b64decode(data['extra']['encrypted_proxy'], validate=True)
        return secure_store.unprotect(blob).decode().strip() if blob.startswith(secure_store.MAGIC) else ''
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return ''


def shares_login(folder):
    return settings(folder).get('ai_login') is True


def downloads(runtime):
    """保存位置：软件下载文件夹里的「AI 下载」。那里不是本机固定磁盘时，用系统的下载文件夹。
    用户把下载文件夹搬到别的盘、原地留了个链接的，直接用搬过去的位置。"""
    data = settings(runtime.desktop)
    chosen = data.get('download_dir')
    if fsutil.uses_default_download_dir(chosen, data.get('extra')):
        chosen = None
    if isinstance(chosen, str) and os.path.isabs(chosen):
        try:
            return check_local(Path(chosen).resolve()) / FOLDER
        except (Problem, OSError, ValueError):
            pass
    return real(runtime.output.parent) / runtime.output.name


def use_kernel(folder):
    """软件在线更新过解析内核时一起用新的。要在第一次导入 yt_dlp 之前调用。"""
    if FROZEN and folder:
        from app import core_update
        core_update.borrow(str(folder))


def deno(folder):
    """软件下载好的 YouTube 组件。和软件安装它时记下的校验值一致才用，否则返回 None。"""
    try:
        path = check_local(real(folder) / 'runtime' / 'deno.exe')
        expected = json.loads(read_regular(path.with_name('runtime.json'), 65536))['deno']['sha256']
        info = path.stat()
        if media_digest(path, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)) == expected:
            return path
    except (OSError, ValueError, KeyError, TypeError, Problem):
        pass
    return None


def js_runtimes(runtime):
    """给 yt-dlp 的 YouTube 组件设置。上游用 --no-prompt、--no-remote 等参数启动它，不给文件、网络或子进程权限。"""
    exe = deno(runtime.desktop) if runtime.desktop else None
    if not exe:
        return {}
    cache = check_local(runtime.home / 'isolated' / 'deno')
    os.environ.update(DENO_DIR=str(cache), DENO_NO_UPDATE_CHECK='1', DENO_NO_PROMPT='1')
    return {'deno': {'path': str(exe)}}


def app_open(folder, *, ask=False):
    """软件开着没有。ask：顺便请它接手下载，这样关掉 AI 工具也不会断。"""
    if not folder or os.name != 'nt':
        return False
    from app.single_instance import ai_event

    kernel = ctypes.WinDLL('kernel32')
    kernel.OpenEventW.argtypes, kernel.OpenEventW.restype = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR), wintypes.HANDLE
    kernel.SetEvent.argtypes = kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenEventW(2, False, ai_event(str(folder)))      # 2 = EVENT_MODIFY_STATE
    if not handle:
        return False
    try:
        return not ask or bool(kernel.SetEvent(handle))
    finally:
        kernel.CloseHandle(handle)
