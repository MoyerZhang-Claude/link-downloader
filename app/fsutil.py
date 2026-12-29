"""共用的文件写入和整文件校验。写之前的权限、锁和出错处理由调用方负责。"""
import hashlib
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def atomic_writer(path, *, binary=False, unique=False):
    """同目录写完再替换。设置等用独立临时文件并回收，其余保留原来的 .tmp 路径和失败处理。"""
    mode, encoding = ('wb', None) if binary else ('w', 'utf-8')
    if unique:
        f = tempfile.NamedTemporaryFile(mode, encoding=encoding, dir=os.path.dirname(path), delete=False)
    else:
        f = open(os.fspath(path) + '.tmp', mode, encoding=encoding)
    try:
        with f:
            yield f
        os.replace(f.name, path)
    finally:
        if unique and os.path.exists(f.name):
            os.remove(f.name)


def write_json(path, data, *, unique=False, **options):
    with atomic_writer(path, unique=unique) as f:
        json.dump(data, f, **options)


def sha256(path, block_size=1024 * 1024):
    with open(path, 'rb') as f:
        h = hashlib.sha256()
        while chunk := f.read(block_size):
            h.update(chunk)
        return h.hexdigest()


def _known_folder(guid):
    import ctypes
    from uuid import UUID

    folder_id = UUID(guid).bytes_le
    path = ctypes.c_wchar_p()
    get_path = ctypes.WinDLL('shell32').SHGetKnownFolderPath
    get_path.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                         ctypes.POINTER(ctypes.c_wchar_p))
    get_path.restype = ctypes.c_long
    free = ctypes.WinDLL('ole32').CoTaskMemFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = None
    try:
        if get_path(folder_id, 0, None, ctypes.byref(path)) == 0:
            return path.value
    finally:
        free(path)


def default_download_dir():
    """桌面版与 AI 助手共用。助手准备隔离目录前不能导入 app.config。"""
    folder = os.path.join(os.path.expanduser('~'), 'Downloads')
    if sys.platform == 'win32':
        home = Path.home()
        folder = home / 'Downloads'
        try:
            # 隔离运行时 USERPROFILE 可能指向临时目录，不能写入真实账户。
            profile = _known_folder('5E6C858F-0E22-4760-9AFE-EA3317B67173')  # FOLDERID_Profile
            if profile and Path(profile) == home:
                folder = _known_folder('374DE290-123F-4565-9164-39C4925E467B') or folder  # FOLDERID_Downloads
        except (AttributeError, OSError):
            pass
    return os.path.join(folder, '链接解析下载器')


def uses_default_download_dir(chosen, extra):
    """旧版未记录当时的默认值，只能按旧的固定路径判断。"""
    previous = extra.get('default_download_dir') if isinstance(extra, dict) else None
    if not isinstance(previous, str):
        previous = os.path.join(os.path.expanduser('~'), 'Downloads', '链接解析下载器')
    return chosen == previous
