"""各平台（Windows / macOS）不一样的基础操作：数据目录、打开文件、提示音、可执行文件名、系统代理。

原来的代码处处写着 Windows 的做法（%APPDATA%、os.startfile、winsound、xxx.exe）。
移植到 macOS 后集中放在这里，其它模块只调这里的函数：
- 数据目录：Windows 是 %APPDATA%\\VideoDownloader；macOS 是 ~/Library/Application Support/VideoDownloader
  （和 Windows 一样放设置、历史、登录信息，删除 App 本身不会丢；仍然可以用环境变量 APPDATA 指到别处便于测试）。
- 打开文件 / 文件夹 / 网址：Windows 用 explorer / os.startfile；macOS 用 /usr/bin/open。
- 提示音：Windows 用 winsound；macOS 用 NSSound 的系统提示音。
"""
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
from urllib.parse import unquote

IS_MAC = sys.platform == 'darwin'
IS_WIN = sys.platform == 'win32'


# ---------------------------------------------------------------- 数据目录
def default_data_dir():
    """系统默认的数据目录（不含环境变量覆盖）：同一份数据只能开一个软件。"""
    if IS_MAC:
        return os.path.join(os.path.expanduser('~'), 'Library', 'Application Support', 'VideoDownloader')
    return os.path.join(os.environ.get('APPDATA') or os.path.expanduser('~'), 'VideoDownloader')


def data_dir():
    """实际使用的数据目录。Windows 认 %APPDATA%；用 APPDATA 临时指到别处（便携使用、测试）时跟随它。"""
    parent = os.environ.get('APPDATA')
    if parent:            # 测试 / 便携：两个平台都认这个环境变量
        return os.path.join(parent, 'VideoDownloader')
    return default_data_dir()


def exe(name):
    """程序目录里的可执行文件名：Windows 带 .exe，macOS / 其它不带。"""
    return name + '.exe' if IS_WIN else name


def creationflags():
    """启动子进程时不弹黑窗口：Windows 用 CREATE_NO_WINDOW；macOS 不需要。"""
    return getattr(subprocess, 'CREATE_NO_WINDOW', 0) if IS_WIN else 0


def bundle_root(root):
    """打包后随程序一起发布的资源（ffmpeg、网盘引擎、字体、版本清单）在哪个文件夹。
    Windows（PyInstaller 免安装版 / 安装版）和 macOS 的 one-folder 都在 _MEIPASS；
    macOS 打包成 .app 后用 onedir 布局，资源在 App 的 Contents/Resources 里，而不是 Contents/MacOS/_internal。
    root 是 app_root()（源码运行时的项目根目录）。"""
    meipass = getattr(sys, '_MEIPASS', None)
    if not meipass:
        return root
    if IS_MAC:
        # PyInstaller 在 macOS 的 .app 里默认把数据放在 Contents/Frameworks（新版也可能放 Contents/Resources），两个都找
        contents = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(sys.executable))))  # …/Contents
        for cand in (meipass, os.path.join(contents, 'Resources'), os.path.join(contents, 'Frameworks')):
            if os.path.exists(os.path.join(cand, 'ffmpeg')):
                return cand
    return meipass


# ---------------------------------------------------------------- 打开文件 / 网址
def open_path(path):
    """用系统默认程序打开文件或文件夹（文件夹在 Finder 里打开）。"""
    if not path:
        return
    path = os.path.expanduser(str(path))
    if IS_MAC:
        subprocess.Popen(['/usr/bin/open', path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return
    os.startfile(path)      # noqa: 只在 Windows 上执行


def open_url(url):
    """在默认浏览器里打开网址。"""
    if not url:
        return
    if IS_MAC:
        subprocess.Popen(['/usr/bin/open', url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return
    os.startfile(url)       # noqa: 只在 Windows 上执行


def reveal(path):
    """在文件管理器里显示这个文件（选中它）；文件不在了就打开所在文件夹。path 也可以是一个文件夹。"""
    if not path:
        return
    path = os.path.expanduser(str(path))
    if IS_MAC:
        if os.path.exists(path):
            subprocess.Popen(['/usr/bin/open', '-R', path], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        else:
            open_path(os.path.dirname(path) or path)
        return
    try:
        subprocess.Popen(['explorer', '/select,', os.path.normpath(path)])
    except OSError:
        open_path(os.path.dirname(path))


def reveal_url_or_path(text):
    """右键菜单里的「在浏览器里打开」可能拿到网址也可能拿到本地文件路径。"""
    if not text:
        return
    if text.startswith(('http://', 'https://')):
        open_url(text)
    else:
        open_path(text)


# ---------------------------------------------------------------- 提示音
_BEEP_SCRIPT = ('import AppKit; s = AppKit.NSSound.soundNamed_("Glass"); '
                's.play() if s else AppKit.NSBeep()')


def beep():
    """全部下载完成时的提示音（Windows 用 MessageBeep，macOS 用系统提示音「Glass」）。不阻塞界面。"""
    try:
        if IS_WIN:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        elif IS_MAC:
            subprocess.Popen(['/usr/bin/python3', '-c', _BEEP_SCRIPT], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:  # noqa: BLE001 - 提示音失败不影响下载
        pass


# ---------------------------------------------------------------- HTTPS 证书
_ssl_ready = False


def setup_ssl():
    """让 Python 用系统信任的证书（macOS 用钥匙串、Windows 用系统证书库）：
    python.org 装的 Python 和打包后的程序默认找不到 CA 证书，下载 Deno、内核更新、软件更新时会报
    「CERTIFICATE_VERIFY_FAILED」。用 truststore 把标准库的 ssl 接到系统那边（不关闭校验）；
    没有 truststore 时退回 certifi 的证书包。"""
    global _ssl_ready
    if _ssl_ready:
        return True
    import ssl
    try:
        import truststore
        truststore.inject_into_ssl()
        _ssl_ready = True
        return True
    except Exception:  # noqa: BLE001
        pass
    try:
        import certifi
        ssl._create_default_https_context = lambda *a, **k: ssl.create_default_context(cafile=certifi.where())
        _ssl_ready = True
    except Exception:  # noqa: BLE001
        pass
    return _ssl_ready


# ---------------------------------------------------------------- 系统设置里的文字
DATA_DIR_HINT = ('~/Library/Application Support/VideoDownloader' if IS_MAC else r'%APPDATA%\VideoDownloader')
ENCRYPT_HINT = '系统钥匙串（Keychain）' if IS_MAC else 'Windows DPAPI'
ENCRYPT_ONLY_ME = '只有当前用户在这台 Mac 上能解开' if IS_MAC else '只有当前 Windows 用户能解开'
OPEN_FOLDER_NAME = '访达' if IS_MAC else '资源管理器'
HOTKEY_MOD = '⌘' if IS_MAC else 'Ctrl'
SYSTEM_PROXY_NAME = 'macOS 的系统代理' if IS_MAC else 'Windows「设置 → 网络 → 代理」里设置的代理'


# ---------------------------------------------------------------- 系统代理（Telegram 等用）
_EXCLUDED = ('localhost', '127.0.0.1', '::1', '*.local', '*.crashlytics.com')


def system_proxy():
    """系统设置里的代理，转成 http://host:port / socks5://host:port。没设置返回 ''。"""
    try:
        px = urllib.request.getproxies()
    except Exception:  # noqa: BLE001
        return ''
    u = px.get('https') or px.get('http') or ''
    if u:       # Windows 的系统代理都是 HTTP 代理；macOS 的 https:// 也按 HTTP 代理用
        return u.replace('https://', 'http://')
    u = px.get('socks') or ''
    return u.replace('socks4a://', 'socks5://').replace('socks4://', 'socks5://').replace(
        'socks://', 'socks5://') if u else ''


def macos_proxy_from_scutil():
    """读 macOS 网络设置里的 HTTP / HTTPS / SOCKS 代理（scutil --proxy）。
    urllib 只认环境变量里写的代理，而 macOS 的「系统设置 → 网络 → 代理」不一定写环境变量，所以直接问系统。"""
    if not IS_MAC:
        return ''
    try:
        out = subprocess.run(['/usr/sbin/scutil', '--proxy'], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ''
    cfg = {}
    for line in out.splitlines():
        parts = line.split(':', 1)
        if len(parts) == 2:
            cfg[parts[0].strip()] = parts[1].strip()

    def host_port(kind):
        if cfg.get(f'{kind}Enable') != '1':
            return ''
        host, port = cfg.get(f'{kind}Proxy') or '', cfg.get(f'{kind}Port') or ''
        return f'{host}:{port}' if host and host not in _EXCLUDED else ''
    for kind in ('HTTPS', 'HTTP'):
        hp = host_port(kind)
        if hp:
            return 'http://' + hp
    hp = host_port('SOCKS')
    return 'socks5://' + hp if hp else ''


def proxy_for_engine():
    """交给后台引擎（Telegram / 网盘）的代理：先看 macOS 系统代理，再看环境变量。"""
    return macos_proxy_from_scutil() or system_proxy()


# ---------------------------------------------------------------- 终端 / 窗口程序
def ns_window(widget):
    """Qt 控件的原生 NSWindow，拿不到返回 None。
    macOS 上 winId() 给的是内容视图（QNSView），要再问它一遍 window()；窗口对象是 Qt 子类（QNSWindow）。"""
    if not IS_MAC or widget is None:
        return None
    try:
        import AppKit
        from objc import objc_object
        from ctypes import c_void_p
        nsview = objc_object(c_void_p=c_void_p(int(widget.winId())))
        win = nsview.window
        return win() if callable(win) else win
    except Exception:  # noqa: BLE001
        return None


def mac_transparent_titlebar(widget):
    """标题栏透明、界面一直铺到窗口顶部（像 Claude 桌面 App）：保留系统红黄绿按钮，侧边栏在后面铺满。
    成功返回 True。Qt 的 QNSWindow 在 Python 这层只暴露属性读取和 setValue:forKey:（KVC），没有 setXxx_ 方法，
    所以全部用 KVC 设置；某个 key 不支持时不影响其它项。"""
    if not IS_MAC or widget is None:
        return False
    win = ns_window(widget)
    if win is None or not hasattr(win, 'setValue_forKey_'):
        return False
    ok = False
    try:
        mask = (win.styleMask() or 0) | (1 << 15)          # NSWindowStyleMaskFullSizeContentView
        if mask != win.styleMask():
            win.setValue_forKey_(mask, 'styleMask')
        win.setValue_forKey_(True, 'titlebarAppearsTransparent')
        win.setValue_forKey_(1, 'titleVisibility')          # NSWindowTitleHidden
        ok = bool(win.valueForKey_('titlebarAppearsTransparent'))
    except Exception:  # noqa: BLE001
        return False
    for key, value in (('titlebarSeparatorStyle', 0), ('movableByWindowBackground', False)):
        try:                                                # macOS 11+ 去掉标题栏下面的分隔线；拖动交给 Qt
            win.setValue_forKey_(value, key)
        except Exception:  # noqa: BLE001
            pass
    return ok


def python_executable():
    """源码运行时用的 Python：Windows 上是 python.exe（不要 pythonw.exe）；macOS 上就是当前解释器。"""
    if IS_WIN:
        return sys.executable.replace('pythonw.exe', 'python.exe')
    return sys.executable


def has_cli(name):
    return bool(shutil.which(name))


def url_to_path(text):
    """file:///Users/… 形式的拖放数据 → 本地路径。"""
    from urllib.parse import urlparse
    if text.startswith('file:'):
        return unquote(urlparse(text).path)
    return text


# ---------------------------------------------------------------- 加密基元（macOS）
# 只用 Python 标准库（hashlib / hmac）：ctypes 直接调 CommonCrypto 的 CCCryptorCreateWithMode 在不同系统版本上
# 容易因结构体布局对不上而崩溃，钥匙串本来就持有真正的随机密钥，这里只做「用这条密钥加密」的部分。
import hashlib
import hmac

_KDF_INFO = b'LinkDownloader/stream/v1'


def _keystream_slice(key, nonce, counter):
    return hmac.new(key, _KDF_INFO + nonce + counter.to_bytes(8, 'big'), hashlib.sha256).digest()


def stream_xor(key, nonce, data):
    """SHA-256 计数器模式：mask_i = HMAC-SHA256(key, info | nonce | i)，密文和明文异或（对称，加解密同一个调用）。
    nonce 16 字节；数据长度不限。"""
    out = bytearray(len(data))
    for i in range(0, len(data), 32):
        block = _keystream_slice(key, nonce, i // 32)
        chunk = data[i:i + 32]
        out[i:i + len(chunk)] = bytes(a ^ b for a, b in zip(chunk, block))
    return bytes(out)
