"""安装版更新只认正在运行的程序和同目录的 Inno 卸载记录。"""
import contextlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from . import VERSION_PATTERN, fsutil, proc_job, version_key

APP_ID = '{6F1E3C5A-8B2D-4C7E-9A41-2D5B7E0C9F13}'
_HEADER = b'Inno Setup Uninstall Log (b) 64-bit'


def _link(path):
    return path.is_symlink() or getattr(path, 'is_junction', lambda: False)()


def _registered(root):
    """系统里登记的安装位置是不是这里"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf'Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_ID}_is1') as key:
            return os.path.samefile(winreg.QueryValueEx(key, 'InstallLocation')[0], root)
    except (ImportError, OSError):
        return False


def directory():
    """看同目录里有没有与安装器同 AppId 的卸载记录，不能把别的软件的卸载程序当成自己的。只剩记录、卸载程序没了的也算：更新一遍正好补回来。
    记录也被清理掉了，才看登记的是不是这里：登记的位置可能是旧的，不能只看它"""
    if not getattr(sys, 'frozen', False):
        return None
    exe = Path(sys.executable)
    root = exe.parent
    try:
        if not exe.is_absolute() or exe.name.lower() != 'linkdownloader.exe' or not exe.is_file() or _link(exe):
            return None
        # 给 C 盘腾地方的工具会把文件夹搬走、原处留个链接。还是同一份，只是安装程序不能顺着链接写，要给它真正的位置
        if any(map(_link, (root, *root.parents))):
            root = root.resolve(strict=True)
        for log in root.glob('unins[0-9][0-9][0-9].dat'):
            if _link(log) or _link(log.with_suffix('.exe')):
                continue
            with log.open('rb') as stream:
                head = stream.read(104)
            if head.startswith(_HEADER) and head[64:103].upper() == APP_ID.encode('ascii') + b'\0':
                return root
        if _registered(root):
            return root
    except (OSError, RuntimeError):
        pass
    return None


def launch(path, digest):
    root = directory()
    if root is None:
        raise RuntimeError('无法确认当前安装位置。请在原安装目录修复安装后再更新。')
    try:
        with tempfile.TemporaryFile(dir=root):
            pass
    except OSError as exc:
        raise RuntimeError(f'写不进安装文件夹 {root}。请右键点软件的图标，选「以管理员身份运行」，再更新一次。磁盘满了也会这样。') from exc
    path = Path(path)
    if (not path.is_absolute() or not re.fullmatch(r'LinkDownloader-[\d.]+-windows-setup\.exe', path.name)
            or _link(path) or not digest or fsutil.sha256(path) != digest):
        raise RuntimeError('安装包校验失败，请重新下载。')
    cmd = [str(path), '/SILENT', '/NORESTART', f'/DIR={root}', f'/LDUPDATE={root}', f'/WAITPID={os.getpid()}',
           f'/LDEXE={fsutil.sha256(sys.executable)}']
    with proc_job.detached():
        subprocess.Popen(cmd, close_fds=True, creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))


# 各版自己的运行库、换入口时留的旧程序。版本号后面那几位是指纹，.old 是正在删的
_RUNTIME = re.compile(rf'_internal-({VERSION_PATTERN})(?:\.old)?')
_ENTRY = re.compile(rf'LinkDownloader\.previous-({VERSION_PATTERN})(?:-[0-9a-f]{{8}})?\.exe', re.I)
_OURS = ('linkdownloader.exe', 'linkdownloadermcp.exe', '链接解析下载器.exe')


def _writable(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _idle(folder):
    """里面的程序都没在运行。运行着的，连它的文件夹都能改名，只有拿写的方式去开那个文件才试得出来"""
    for where, _, names in os.walk(folder):
        for name in names:
            if name.lower().endswith(('.exe', '.dll', '.pyd')):
                path = os.path.join(where, name)
                os.chmod(path, stat.S_IWRITE)
                with open(path, 'r+b'):
                    pass


def _drop(folder, aside):
    """有程序在用就整个留着，不会删掉一半。先改名再删，没删完的下次认得出来，接着删"""
    if folder != aside:
        _idle(folder)
        if aside.exists():
            shutil.rmtree(aside, onexc=_writable)
        folder.rename(aside)
    shutil.rmtree(aside, onexc=_writable)


def _drop_292(root):
    """2.9.2 及以前的运行库叫 _internal，别的软件也爱用这个名字：认法和卸载时一样（installer.iss 的 OldRuntime）"""
    old, tools = root / '_internal', root / 'ffmpeg'
    if _link(old) or not (old / 'pan-engine.exe').is_file():
        return False
    if any(exe.name.lower() not in _OURS and not exe.name.lower().startswith(('unins', 'linkdownloader.previous-'))
           for exe in root.glob('*.exe')):
        return False
    _idle(old)
    if tools.is_dir() and not _link(tools):
        _idle(tools)
        for pattern in ('ffmpeg.exe', 'ffprobe.exe', 'av*-*.dll', 'sw*-*.dll', 'LICENSE.txt'):
            for path in tools.glob(pattern):
                path.chmod(stat.S_IWRITE)
                path.unlink()
        with contextlib.suppress(OSError):
            tools.rmdir()                   # 里面还有别的东西就留着
    _drop(old, root / '_internal-0.old')
    return True


def _helper_moved_on(root, runtime):
    """AI 助手用的也是这一版的文件了吗。安装时没换上的（installer.iss 的 ActivateMcp），它还靠旧版的运行库，先补着换；换不了就不能删旧的"""
    helper, fresh = root / 'LinkDownloaderMCP.exe', runtime / 'mcp.new'
    if not helper.exists():
        return True
    lines = (runtime / 'installed-files.sha256').read_text(encoding='utf-8-sig').splitlines()
    want = next(line[:64] for line in lines if line[65:] == 'mcp.new')
    if fsutil.sha256(helper) == want:
        return True
    if _link(helper) or not fresh.is_file() or fsutil.sha256(fresh) != want:
        return False
    os.replace(fresh, helper)
    return True


def drop_old():
    """新版已经好好地开着了，安装文件夹里更早各版的程序文件就不用再留，一份约 330 MB。返回删了几份。
    只删比现在旧的：更新的那一份可能正在装。还有程序在用的（AI 工具连着旧的助手）跳过，下次打开软件再删。"""
    root = directory()
    if root is None:
        return 0
    from . import APP_VERSION
    now, count, runtime = version_key(APP_VERSION), 0, root / f'_internal-{APP_VERSION}'
    try:
        if not os.path.samefile(runtime, sys._MEIPASS) or not _helper_moved_on(root, runtime):
            return 0
    except (OSError, ValueError, StopIteration):
        return 0
    for path in root.glob('LinkDownloader.previous-*.exe'):
        found = _ENTRY.fullmatch(path.name)
        if found and version_key(found[1]) <= now and not _link(path):
            with contextlib.suppress(OSError):
                path.chmod(stat.S_IWRITE)
                path.unlink()
    for path in root.glob('_internal-*'):
        found = _RUNTIME.fullmatch(path.name)
        if found and version_key(found[1]) < now and path.is_dir() and not _link(path):
            with contextlib.suppress(OSError):
                _drop(path, path if path.suffix == '.old' else path.with_name(path.name + '.old'))
                count += 1
    with contextlib.suppress(OSError):
        count += _drop_292(root)
    return count
