"""程序位置、私有目录及进程边界。路径只能由本机入口指定。"""
import contextlib
import ctypes
import hashlib
import os
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FROZEN = getattr(sys, 'frozen', False)
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
PROGRAM = 'LinkDownloaderMCP.exe'


class Problem(Exception):
    """只传固定的用户提示，禁止拼接原始错误和 URL。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code

    def result(self):
        return {'status': 'error', 'code': self.code, 'message': str(self)}


def check_member(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)):
        raise Problem('unsafe_path', '目录或文件包含链接或重解析点，请使用普通本地目录。')


def check_local(path):
    if not path.is_absolute() or '..' in path.parts or str(path).startswith('\\\\'):
        raise Problem('unsafe_path', '需要本机的绝对目录。')
    if os.name == 'nt' and ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) != 3:
        raise Problem('unsafe_path', '请使用本机固定磁盘。')
    for item in (*reversed(path.parents), path):
        check_member(item)
    return path


def real(path):
    """用户把整个文件夹搬到别的盘、原处留了链接的，用搬过去的位置。再往里的文件和子文件夹是链接，照旧不认（check_local）"""
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return path


def read_regular(path, limit):
    """读一个普通文件。不跟随链接，超过大小或不是普通文件就报错。"""
    check_local(path)
    if not stat.S_ISREG(path.stat().st_mode):
        raise Problem('unsafe_path', '不是普通文件，已停止读取。')
    with path.open('rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise Problem('unsafe_path', '不是普通文件，已停止读取。')
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise Problem('unsafe_path', '文件过大，已停止读取。')
    return raw


@lru_cache(maxsize=32)
def media_digest(path, identity):
    # 每个进程中只对同一个文件版本计算一次；重命名替换或改写后重新核对。
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


@contextlib.contextmanager
def execution_lock(path):
    """谁拿到谁来下载，同一时间只有一个进程。别人占着时得到 False。
    Windows 在进程消失时释放文件区域锁。无需按可能已被系统复用的进程号终止进程。"""
    import msvcrt
    with check_local(path).open('a+b') as f:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except PermissionError:
            yield False
            return
        try:
            yield True
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def quiet_errors():
    """少了 DLL、媒体工具崩溃时直接报错返回，不弹 Windows 的错误窗口。之后启动的子进程同样生效。"""
    if os.name == 'nt':
        ctypes.windll.kernel32.SetErrorMode(0x8003)


@dataclass(frozen=True)
class Runtime:
    home: Path
    output: Path
    command: tuple[str, ...]
    sample_origin: str = ''  # 仅由未打包的自制素材测试入口注入，没有对应的工具参数或环境变量。
    desktop: Path | None = None     # 桌面版的数据目录，只读。没有就不用它的任何设置和组件。
    chat: Path | None = None        # 给 AI 工具打开的对话文件夹

    def prepare(self):
        quiet_errors()
        check_local(self.home).mkdir(parents=True, exist_ok=True)
        # 成品目录可能已被移走。仍允许查历史，只在实际访问前校验它。
        os.environ['YTDLP_NO_PLUGINS'] = '1'
        # app.config 导入时会迁移旧配置。只给本进程一个空配置，阻止该行为和日常资料访问。
        scratch = check_local(self.home / 'isolated' / 'VideoDownloader')
        scratch.mkdir(parents=True, exist_ok=True)
        marker = check_local(scratch / 'config.json')
        try:
            with marker.open('x', encoding='utf-8') as f:
                f.write('{}')
        except FileExistsError:
            pass
        if (scratch / 'import_pending').exists():
            raise Problem('unsafe_path', '隔离环境有待导入文件，已停止。')
        os.environ['APPDATA'] = str(scratch.parent)

    def binary(self, name):
        from app.config import ffmpeg_dir
        folder = ffmpeg_dir()
        if not folder or not (path := Path(folder) / (name + '.exe')).is_file():
            raise Problem('media_tools', '软件的 FFmpeg 组件不完整，请重新安装「链接解析下载器」。')
        return path

    def child(self, mode, **kwargs):
        # 不继承 MCP 管道、客户端令牌、代理或任意 Python 模块路径。
        keep = ('SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'USERPROFILE', 'LOCALAPPDATA', 'SystemDrive',
                'HOMEDRIVE', 'HOMEPATH', 'ProgramFiles', 'ProgramFiles(x86)', 'ProgramData', 'COMSPEC', 'PATHEXT')
        env = {k: os.environ[k] for k in keep if k in os.environ}
        env.update(PYINSTALLER_RESET_ENVIRONMENT='1', YTDLP_NO_PLUGINS='1', PYTHONUTF8='1',
                   PATH=os.path.join(os.environ['SystemRoot'], 'System32'))
        if self.desktop:        # 本进程的 APPDATA 已经换成隔离目录，子进程要从原来的位置找软件
            env['APPDATA'] = str(self.desktop.parent)
        return subprocess.Popen([*self.command, mode], creationflags=NO_WINDOW, cwd=self.home,
                                close_fds=True, env=env, **kwargs)

    def start(self, mode):
        """启动一个自己干活、不用和它说话的子进程"""
        with tempfile.TemporaryFile(dir=self.home) as empty:      # 隔开 MCP 的管道。有的电脑用不了 NUL
            return self.child(mode, stdin=empty, stdout=empty, stderr=empty)


def default_runtime():
    """软件和 AI 工具启动的助手都从这里得到同一套位置。
    应用商店方式安装的 Claude、Codex 会把它们启动的程序新写进 AppData 的文件悄悄转到自己的私有目录，软件看不到，
    所以任务记录放在用户文件夹里。"""
    if os.name != 'nt':
        raise Problem('platform', 'AI 助手目前只支持 Windows。')
    from app.fsutil import default_download_dir
    from app.single_instance import is_standard

    exe, user = Path(sys.executable), real(Path.home())
    command = ((str(exe.with_name(PROGRAM)),) if FROZEN else
               (str(exe.with_name('python.exe')), '-I', '-B', '-X', 'utf8', str(ROOT / 'agent_main.py')))
    # 照系统给的写：软件开没开、子进程从哪里找软件，靠的都是这个路径的原样
    desktop = Path(os.environ.get('APPDATA') or Path.home() / 'AppData' / 'Roaming') / 'VideoDownloader'
    home, chat = user / '.link-downloader', user / '链接解析下载器 AI'
    if not is_standard(desktop):
        home, chat = real(desktop) / 'ai', real(desktop) / 'ai-chat'
    return Runtime(home, Path(default_download_dir()) / 'AI 下载', command, desktop=desktop, chat=chat)
