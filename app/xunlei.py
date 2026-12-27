"""迅雷云盘的网页操作。独立的浏览器目录用于一次登录，和日常浏览器、网站登录都分开。"""
import json
import re
import shutil
import stat
import tempfile
import threading
import time
import uuid
from pathlib import Path

from . import browser
from .config import DATA

ORIGIN = 'https://pan.xunlei.com'
_FLAGS = ('--disable-sync', '--disable-extensions', '--disable-component-update', '--disk-cache-size=20971520')
_folders = Path(DATA) / 'xunlei'
_lock = threading.Lock()
_READ_SHARE = ('list', 'link', 'stage')
_READ_DRIVE = ('account', 'saved', 'trash', 'magnetList', 'magnetSave', 'magnetFile')


def _path(profile):
    if not isinstance(profile, str) or not re.fullmatch('[0-9a-f]{32}', profile):
        raise ValueError('无效的迅雷登录目录')
    path = _folders / profile
    # 联接点在某些 Python 版本不会被 is_symlink 识别。只接受自己创建的普通本地目录。
    if path.resolve().parent != _folders.resolve() or any(
            p.is_symlink() or (p.exists() and getattr(p.lstat(), 'st_file_attributes', 0) &
                               stat.FILE_ATTRIBUTE_REPARSE_POINT) for p in (_folders, path)):
        raise ValueError('迅雷登录目录已变动')
    return path


def _managed(profile):
    path = _path(profile)
    if path.exists() and not (path / '.vd-xunlei').is_file():
        raise ValueError('该目录不属于迅雷网页登录')
    return path


def _script(request):
    # 只允许执行随软件安装的脚本。引擎传来的参数始终作为 JSON 数据。
    js = Path(__file__).with_name('xunlei_web.js').read_text(encoding='utf-8')
    params = {key: request[key] for key in ('op', 'shareId', 'pass', 'folder', 'page', 'fileId', 'owner',
                                             'digest', 'name', 'bytes', 'dir', 'backup', 'infoHash', 'taskId', 'path')
              if key in request}
    return f'({js})({json.dumps(params)})'


def _read(profile, request, stop):
    share = request.get('shareId', '')
    url = ORIGIN + '/'
    if request.get('op') in _READ_SHARE:
        if not re.fullmatch(r'[A-Za-z0-9_-]{6,128}', share):
            return {'error': 'origin'}
        url += 's/' + share
    b = browser.Browser(headless=True, profile=str(profile), extra=_FLAGS)
    try:
        cdp = b.cdp
        tid = cdp.call('Target.createTarget', {'url': 'about:blank'})['targetId']
        sid = cdp.call('Target.attachToTarget', {'targetId': tid, 'flatten': True})['sessionId']
        cdp.call('Network.enable', {}, sid)
        cdp.call('Network.setBlockedURLs', {'urls': ['*.mp4*', '*.mp3*', '*.m3u8*', '*.webm*']}, sid)
        cdp.call('Page.navigate', {'url': url}, sid)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and b.alive and not stop.wait(.25):
            try:
                ready = cdp.call('Runtime.evaluate', {'expression':
                    "location.origin === 'https://pan.xunlei.com' && document.readyState !== 'loading' && "
                    "!!window.$nuxt?.$store?.state.users && !window.$nuxt.$store.state.users.isCheckingLogin",
                    'returnByValue': True}, sid)['result'].get('value')
                if not ready:
                    continue
            except browser.BrowserError:
                continue  # 正在从登录页跳转
            reply = cdp.call('Runtime.evaluate', {'expression': _script(request), 'awaitPromise': True,
                                                   'returnByValue': True}, sid, timeout=40)
            return reply['result'].get('value') or {'error': 'network'}
        return {'error': 'timeout'}
    finally:
        b.close()


def execute(request, stop=None):
    """只接受迅雷云盘指定操作，结果通过引擎管道原路返回，不写日志。"""
    try:
        stop = stop or threading.Event()
        with _lock:
            if stop.is_set():
                return {'error': 'cancelled'}
            profile = request.get('profile')
            if request.get('op') == 'forget':
                path = _managed(profile)
                if path.is_dir():
                    shutil.rmtree(path)
                return {'status': 'OK'}
            if request.get('op') not in _READ_SHARE + _READ_DRIVE:
                return {'error': 'operation'}
            if profile:
                path = _managed(profile)
                if not path.is_dir():
                    return {'error': 'login'}
                return _read(path, request, stop)
            if request.get('op') != 'list':
                return {'error': 'login'}
            with tempfile.TemporaryDirectory(prefix='vd-xl-', ignore_cleanup_errors=True) as td:
                return _read(td, request, stop)
    except browser.BrowserError:
        return {'error': 'browser'}
    except Exception:
        return {'error': 'network'}


def login(stop):
    """等用户在新窗口完成登录。只看官网的已登录标志，返回独立目录的编号。"""
    if stop.is_set():
        return ''
    profile = uuid.uuid4().hex
    path = _path(profile)
    keep = False
    path.mkdir(parents=True, exist_ok=False)
    try:
        (path / '.vd-xunlei').touch(exist_ok=False)
        b = browser.Browser(url=ORIGIN + '/', profile=str(path), extra=_FLAGS)
        try:
            target = None
            while b.alive and not stop.wait(.8):
                page = next((p for p in b.pages() if p.get('url', '').startswith(ORIGIN + '/')), None)
                if not page:
                    continue
                try:
                    if page['targetId'] != target:
                        sid = b.cdp.call('Target.attachToTarget', {'targetId': page['targetId'], 'flatten': True})['sessionId']
                        target = page['targetId']
                    ok = b.cdp.call('Runtime.evaluate', {'expression':
                        "location.origin==='https://pan.xunlei.com' && !!window.$nuxt?.$store?.getters['users/isLogin']",
                        'returnByValue': True}, sid)['result'].get('value')
                except browser.BrowserError:
                    continue
                if ok and not stop.wait(1):
                    keep = True
                    return profile
        finally:
            b.close()
    finally:
        if not keep:
            execute({'op': 'forget', 'profile': profile})
    return ''
