"""网盘部分：和后台的网盘下载引擎（pan-engine.exe，Go 编写，源码在 pan/）通信。

引擎负责百度网盘、夸克网盘、UC网盘、迅雷云盘、123云盘、Mega、PikPak 的分享解析、登录和多连接下载，
还有磁力链接 / BT 种子（打开 = 取种子信息、列文件，一个种子一个下载任务）；
这里只把界面的操作转成请求，把引擎推来的任务变化、进度转成 Qt 信号。

数据目录：%APPDATA%\\VideoDownloader\\pan（任务列表、加密保存的网盘账号、网盘下载设置）。
第一次启动时，如果用过 PanDL，会把它保存的网盘账号复制过来，不用重新扫码。
"""
import glob
import itertools
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QObject, QTimer, Signal

from . import APP_VERSION
from .bilibili import DATA_DIR as USER_DIR
from .config import ROOT, exe_name

log = logging.getLogger(__name__)

DATA_DIR = os.path.join(USER_DIR, 'pan')
OLD_PANDL_DIR = os.path.join(os.environ.get('APPDATA') or os.path.expanduser('~'), 'PanDL')
extra_env = None            # 可选：callable() -> dict，启动网盘引擎时合并进子进程环境变量

# 平台 ID → 名称（顺序就是界面里的顺序）
PROVIDERS = {'baidu': '百度网盘', 'quark': '夸克网盘', 'pan123': '123云盘', 'mega': 'Mega',
             'uc': 'UC网盘', 'xunlei': '迅雷云盘',
             'pikpak': 'PikPak',            # 2.8.0：图片、音频、短视频不用登录，别的登录后先转存再下
             'torrent': 'BT 种子',          # 磁力链接 / .torrent（2.7.0）
             'telegram': 'Telegram'}       # Telegram 频道也由这个引擎解析和下载（界面在 tg_ui.py）
LOGIN_PROVIDERS = ('baidu', 'quark', 'uc', 'xunlei', 'pan123', 'pikpak')        # Mega 不需要登录
BROWSER_LOGIN = ('pikpak',)                 # 在浏览器里授权登录的，别的都是手机扫码
PROVIDER_BY_NAME = {v: k for k, v in PROVIDERS.items()}

# 网盘分享链接的网址（和 pan/internal/share/detect.go 一致）：这些链接交给网盘引擎，不交给视频解析
_PAN_URL_RE = re.compile(
    r'^(?:https?://(?:(?:pan|yun)\.baidu\.com/(?:s/|p/s/|share/|wap/)|pan\.quark\.cn/s/|(?:drive\.uc\.cn|pan\.xunlei\.com)/s/[A-Za-z0-9_-]{6,}'      # p/s/：二维码、新版 App
    r'|(?:www\.)?(?:123pan\.com|123pan\.cn|123684\.com|123865\.com|123912\.com|123592\.com)/s/'
    r'|\d+\.share\.123pan\.cn/|mega\.(?:nz|co\.nz|io)/|(?:www\.)?mypikpak\.(?:com|net)/s/)'
    r'|magnet:\?|https?://[^?#\s]+\.torrent(?:[?#]|$))', re.I)
_PAN_TEXT_RE = re.compile(
    r'(?:pan|yun)\.baidu\.com/|pan\.quark\.cn/s/|(?:drive\.uc\.cn|pan\.xunlei\.com)/s/[A-Za-z0-9_-]{6,}|123pan\.c(?:om|n)|123684\.com|123865\.com|123912\.com|123592\.com'
    r'|mega\.(?:nz|co\.nz|io)/|mypikpak\.(?:com|net)/s/|magnet:\?|\.torrent\b', re.I)
# 磁力链接（剪贴板提示用；识别和提取码这些都交给引擎）
_MAGNET_RE = re.compile(r'magnet:\?[^\s"\'<>，。；！？、（）【】《》「」]+', re.I)

# 任务状态（和引擎一致）
QUEUED, RUNNING, PAUSED, COMPLETED, FAILED = 'queued', 'running', 'paused', 'completed', 'failed'

# 发这些请求之前先看一眼系统代理有没有变（刚打开 VPN 就来点「重试」的很常见）
_NET_METHODS = {'openShare', 'saveMagnet', 'addShareTasks', 'resume', 'resumeMany', 'resumeAll', 'retryFailed', 'refreshAccount'}


# 秒。识别只在本地做，扫描、登录和批量添加可能要等网络、用户操作。
REQUEST_TIMEOUT = {
    'detect': 3, 'tgDetect': 3, 'ping': 5, 'listTasks': 15, 'getSettings': 15,
    'openShare': 180, 'listDir': 180, 'listTree': 600, 'addShareTasks': 900,
    'tgOpen': 180, 'tgScan': 3600, 'tgDownload': 900, 'tgLoginQR': 300, 'pollQR': 60,
}


def is_pan_url(url):
    return bool(_PAN_URL_RE.match(url or ''))


def has_pan_link(text):
    return bool(_PAN_TEXT_RE.search(text or ''))


def without_magnets(text):
    """去掉文字里的磁力链接：它们常带着没编码的 Tracker 地址（&tr=http://…），不能当成视频链接去解析"""
    return _MAGNET_RE.sub(' ', text or '')


def magnet_links(text):
    """文字里的磁力链接（去重、保持顺序）"""
    return list(dict.fromkeys(m.group(0).rstrip('.,;:!?)]}>') for m in _MAGNET_RE.finditer(text or '')))


def engine_path():
    """打包版在 _internal 里；源码运行时在 pan/bin（用 编译网盘引擎.bat 生成）。"""
    if getattr(sys, 'frozen', False):
        return os.path.join(getattr(sys, '_MEIPASS', os.path.dirname(sys.executable)), exe_name('pan-engine'))
    return os.path.join(ROOT, 'pan', 'bin', exe_name('pan-engine'))


def migrate_pandl_accounts():
    """用过 PanDL 网盘下载器时，把它保存的网盘账号复制过来（同一个 Windows 用户才能解密，换电脑无效）。"""
    src = os.path.join(OLD_PANDL_DIR, 'accounts.dat')
    dst = os.path.join(DATA_DIR, 'accounts.dat')
    # 读不出的登录刚刚改了名，不能因此把另一个软件的账号重新拷回来。
    if os.path.isfile(src) and not os.path.exists(dst) and not glob.glob(glob.escape(dst) + '.broken*'):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            shutil.copy2(src, dst)
            log.info('已从 PanDL 复制网盘账号：%s', src)
        except OSError as e:
            log.warning('复制 PanDL 的网盘账号失败: %s', e)


def fmt_bytes(n):
    if n is None or n < 0:
        return ''
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}' if n < 100 else f'{n:.0f} {unit}'
        n /= 1024
    return ''


def error_code(error):
    """仅兼容上一个版本的引擎和没有编号的旧回复。未知的新编号也不能按文字猜。"""
    if code := getattr(error, 'code', ''):
        return code
    if not error:
        return ''
    if error == '已取消':
        return 'cancelled'
    for text, code in (('请先登录', 'login_required'), ('登录已', 'login_expired'), ('API ID', 'api_required'),
                       ('过期', 'session_expired'), ('代理', 'proxy')):
        if text in error:
            return code
    return 'other'


class EngineMessage(str):
    """保留回调的字符串接口，显示用原文，判断用编号。"""
    def __new__(cls, message, code=''):
        obj = super().__new__(cls, message)
        obj.code = code or error_code(str(obj))
        return obj


def needs_login(task):
    if task.get('code'):
        return task['code'] in ('login_required', 'login_expired')
    return bool(task.get('needLogin'))


class Engine(QObject):
    """网盘下载引擎（后台进程）。所有回调都在界面线程里执行。"""
    ready = Signal(dict)             # 启动完成：{'version':…, 'settings':…}
    tasks_changed = Signal(list, list)   # 有变化的任务、被删除的任务 ID
    progress = Signal(dict)          # 每 0.5 秒：运行中任务的进度
    add_progress = Signal(dict)      # 添加大文件夹时读取目录的进度
    list_progress = Signal(dict)     # 点开大文件夹时读取的进度：{sessionId, dirId, loaded, total, entries?}
    tg_scan_progress = Signal(dict)  # Telegram 频道「全部扫描」的进度：{sessionId, kind, loaded, total}
    tg_auth_lost = Signal()
    captcha = Signal()               # 有验证码等待输入
    cleanup_warning = Signal(dict)   # 临时转存的副本没清理掉、留在了网盘里：{provider, pending, retained}，只在发生时来一次
    failed = Signal(str)             # 引擎没能启动或意外退出
    _message = Signal(object)        # 读线程 → 界面线程

    def __init__(self, parent=None):
        super().__init__(parent)
        self.proc = None
        self.alive = False
        self.error = ''
        self.version = ''
        self.settings = {}
        self.tasks = {}              # 任务 ID → 任务信息（引擎的 TaskView + 实时进度）
        self.tasks_loaded = False    # 已经拿到完整的任务列表（之前收到的只是零星的变化）
        self._list_failed = False
        self.total_speed = 0
        self._ids = itertools.count(1)
        self._callbacks = {}
        self._waiters = {}
        self._lock = threading.Lock()
        self._outgoing = None
        self._timers = {}
        self._stopping = False
        self._restarts = 0
        self._ready_since = None
        self._download_dir = ''
        self.before_net = None       # 见 _NET_METHODS：窗口把「代理变了就告诉引擎」的函数放在这里
        self._web_reads = {}
        self._message.connect(self._dispatch)

    # ---------------------------------------------------------------- 启动 / 停止
    def start(self, download_dir):
        self._download_dir = download_dir
        exe = engine_path()
        if not os.path.isfile(exe):
            self._fail(f'找不到网盘解析组件：{exe}')
            return
        try:
            migrate_pandl_accounts()
            os.makedirs(DATA_DIR, exist_ok=True)
            added = extra_env() if extra_env else None
            env = {**os.environ, **added} if added else None
            self.proc = subprocess.Popen(
                [exe, '-data', DATA_DIR, '-download', download_dir, '-app-version', APP_VERSION],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError as e:
            self._fail(f'网盘解析组件启动失败：{e}')
            return
        self._stopping = False
        self.error = ''
        self._outgoing = queue.SimpleQueue()
        threading.Thread(target=self._write_stdin, args=(self.proc, self._outgoing), daemon=True, name='pan-in').start()
        threading.Thread(target=self._read_stdout, args=(self.proc,), daemon=True, name='pan-out').start()
        threading.Thread(target=self._read_stderr, args=(self.proc,), daemon=True, name='pan-log').start()

    def retry(self, download_dir):
        if self._stopping:
            return
        if self.alive:
            if self._list_failed:
                self._request_tasks()
            return
        if self.proc is not None and self.proc.poll() is None:
            return
        self._restarts = 0
        self.start(download_dir)

    def stop(self, timeout=7.5):
        """引擎约 6 秒收尾。发命令、等进程和回收都共用同一个时限。"""
        self._stopping = True
        self._cancel_web_reads()
        self.alive = False
        p = self.proc
        if p is None or p.poll() is not None:
            return
        end = time.monotonic() + timeout
        try:
            self.call_sync('shutdown', timeout=max(0, timeout - 0.5))
        except RuntimeError as exc:
            log.info('等待网盘解析组件停止：%s', exc)
        try:
            p.wait(timeout=max(0, end - time.monotonic() - 0.25))
        except subprocess.TimeoutExpired:
            log.warning('网盘解析组件未及时退出')
            p.kill()
            p.wait(timeout=max(0, end - time.monotonic()))

    def _clear_progress(self):
        self.alive = self.tasks_loaded = False
        self.total_speed = 0
        self.tasks.clear()
        self.tasks_changed.emit([], [])

    def _fail(self, msg):
        self._clear_progress()
        self.error = msg
        log.warning(msg)
        self.failed.emit(msg)

    # ---------------------------------------------------------------- 请求
    def call(self, method, params=None, callback=None):
        """发请求，返回请求编号（可用 cancel 取消）。callback(result, error) 在界面线程里调用。"""
        if method in _NET_METHODS and self.before_net is not None:
            self.before_net()
        rid = next(self._ids)
        if callback is not None:
            self._callbacks[rid] = callback
            # 由字典持有；等 deleteLater 处理时，引擎对象可能已销毁。
            timer = self._timers[rid] = QTimer(singleShot=True)
            # 让 BT 引擎先返回三分钟内的网络诊断。其他请求仍用各自的超时。
            bt = method == 'openShare' and ((params or {}).get('link') or {}).get('provider') == 'torrent'
            timer.timeout.connect(lambda: self._expire(rid, method, bt))
            timer.start(int(1000 * (200 if bt else REQUEST_TIMEOUT.get(method, 90))))
        if not self._send({'id': rid, 'method': method, 'params': params or {}}):
            self._take(rid)
            if callback is not None:
                err = self.error or '网盘解析组件没有运行'
                QTimer.singleShot(0, lambda: self._invoke(callback, None, err))
        return rid

    def call_sync(self, method, params=None, timeout=5):
        """供退出收尾使用，界面操作用 call。失败时抛出 RuntimeError。"""
        rid = next(self._ids)
        ev = threading.Event()
        box = {}
        with self._lock:
            self._waiters[rid] = (ev, box)
        try:
            if not self._send({'id': rid, 'method': method, 'params': params or {}}):
                raise RuntimeError(self.error or '网盘解析组件没有运行')
            if not ev.wait(timeout):
                raise RuntimeError('网盘解析组件没有响应')
        finally:
            with self._lock:
                self._waiters.pop(rid, None)
        if box.get('error'):
            raise RuntimeError(EngineMessage(box['error'], box.get('code')))
        return box.get('result')

    def _take(self, rid):
        timer = self._timers.pop(rid, None)
        if timer is not None:
            timer.stop()
            timer.deleteLater()
        return self._callbacks.pop(rid, None)

    def _expire(self, rid, method='', bt=False):
        cb = self._take(rid)
        if cb is not None:
            self.interrupt(rid)
            reason = ('未能及时取得种子信息，请检查网络和代理，或换一种解析方式' if bt else
                      '未能确认迅雷云盘是否已接单，请先核对云盘的传输列表' if method == 'saveMagnet' else
                      '网盘解析组件没有响应，请重试')
            self._invoke(cb, None, reason)

    @staticmethod
    def _invoke(cb, result, error):
        try:
            cb(result, error)
        except Exception:
            log.exception('网盘请求的回调出错')

    def cancel(self, rid):
        self._take(rid)
        self._send({'id': 0, 'method': 'cancel', 'params': {'request': rid}})

    def waiting(self, rid):
        """这个请求还没有回话"""
        return rid in self._callbacks

    def interrupt(self, rid):
        """让引擎停下一个还在进行的请求，但仍然等它的回复（例如停止扫描频道：已经扫到的还要拿回来）。"""
        self._send({'id': 0, 'method': 'cancel', 'params': {'request': rid}})

    def _send(self, msg):
        p, outgoing = self.proc, self._outgoing
        if p is None or outgoing is None or p.poll() is not None:
            return False
        timeout = REQUEST_TIMEOUT.get(msg['method'], 90)
        check_callback = False
        if msg['method'] == 'saveMagnet':
            # 与安卓一致，五秒只限制接单。写管道本身卡住时，由引擎拒绝迟到的保存指令。
            timeout = min(5, timeout)
            msg['sendBy'] = int((time.time() + timeout) * 1000)
            check_callback = self.waiting(msg['id'])
        outgoing.put((msg, time.monotonic() + timeout, check_callback))
        return True

    def _write_stdin(self, proc, outgoing):
        """每次启动独立的一条队列。按顺序写入，卡住时界面仍能超时、退出。"""
        while (job := outgoing.get()) is not None:
            msg, deadline, check_callback = job
            if proc is not self.proc or proc.poll() is not None:
                return
            if time.monotonic() > deadline:
                if check_callback:
                    self._message.emit({'_proc': proc, 'id': msg['id'], 'error': '保存指令未发出，请稍后重试'})
                continue
            try:
                line = (json.dumps(msg, ensure_ascii=False) + '\n').encode('utf-8')
                # 移除卡片和请求超时都会取走回调。管道恢复后不能先发保存再补发取消。
                if check_callback and not self.waiting(msg['id']):
                    continue
                proc.stdin.write(line)
                proc.stdin.flush()
            except (OSError, ValueError, TypeError) as exc:
                log.warning('发送给网盘解析组件失败: %s', exc)
                if msg['id']:
                    self._message.emit({'_proc': proc, 'id': msg['id'], 'error': '发送给网盘解析组件失败'})

    def _wake_waiters(self):
        with self._lock:
            for ev, box in self._waiters.values():
                if not ev.is_set():
                    box['error'] = '网盘解析组件已退出'
                    ev.set()

    # ---------------------------------------------------------------- 读取（后台线程）
    def _read_stdout(self, proc):
        outgoing = self._outgoing
        try:
            for line in proc.stdout:
                if proc is not self.proc:
                    return
                try:
                    msg = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(msg, dict) or type(msg.get('id', 0)) is not int:
                    continue
                rid = msg.get('id')
                if rid:
                    with self._lock:
                        waiter = self._waiters.get(rid)
                        if waiter:
                            waiter[1].update(msg)
                            waiter[0].set()
                            continue
                msg['_proc'] = proc
                self._message.emit(msg)
        except (OSError, ValueError):
            log.exception('读取网盘解析组件输出失败')
        finally:
            if proc is self.proc:
                if outgoing is not None:
                    outgoing.put(None)
                self._outgoing = None
                self._wake_waiters()
                if not self._stopping and proc.poll() is None:
                    # 管道断了但进程还活着，不能让旧引擎和重启的引擎争用同一个任务目录。
                    try:
                        proc.terminate()
                        proc.wait(timeout=1)
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        log.warning('关闭失去联系的网盘解析组件失败: %s', exc)
                self._message.emit({'event': '_exit', 'data': proc.poll(), '_proc': proc})

    def _read_stderr(self, proc):
        for line in proc.stderr:
            text = line.decode('utf-8', 'replace').rstrip()
            if text:
                log.info('[网盘] %s', text)

    # ---------------------------------------------------------------- 分发（界面线程）
    def _dispatch(self, msg):
        if not isinstance(msg, dict) or msg.get('_proc', self.proc) is not self.proc:
            return
        rid = msg.get('id')
        if rid:
            cb = self._take(rid)
            if cb is not None:
                self._invoke(cb, msg.get('result'), EngineMessage(msg.get('error') or '', msg.get('code')))
            return
        ev, data = msg.get('event'), msg.get('data')
        if ev in ('ready', 'tasks', 'progress') and not isinstance(data, dict):
            return
        if ev == 'ready':
            self.alive, self.error = True, ''
            self.tasks_loaded = False
            self.version = data.get('version', '')
            self.settings = data.get('settings') or {}
            self._ready_since = time.monotonic()
            self._request_tasks()
            self.ready.emit(data)
        elif ev == 'tasks':
            updated = data.get('updated') or []
            removed = data.get('removed') or []
            for t in updated:
                old = self.tasks.get(t['id'])
                if old and t.get('status') == RUNNING and not t.get('speed') and old.get('speed'):
                    t['speed'] = old['speed']      # 事件里的速度可能还没算出来，先沿用上一次的
                self.tasks[t['id']] = t
            for tid in removed:
                self.tasks.pop(tid, None)
            self.tasks_changed.emit(updated, removed)
        elif ev == 'progress':
            self.total_speed = data.get('totalSpeed') or 0
            running = set()
            for it in data.get('items') or []:
                t = self.tasks.get(it['id'])
                if t is not None:
                    running.add(it['id'])
                    for k in ('downloaded', 'size', 'speed', 'eta', 'conns', 'phase'):
                        if k in it:
                            t[k] = it[k]
            for t in self.tasks.values():          # 不在进度里的任务速度清零
                if t['id'] not in running:
                    t['speed'] = 0
            self.progress.emit(data)
        elif ev == 'addProgress':
            self.add_progress.emit(data)
        elif ev == 'listProgress':
            self.list_progress.emit(data)
        elif ev == 'tgScanProgress':
            self.tg_scan_progress.emit(data)
        elif ev == 'tgAuthLost':
            self.tg_auth_lost.emit()
        elif ev == 'xunleiWeb' and isinstance(data, dict) and data.get('id'):
            from . import xunlei
            if data.get('op') == 'cancel':
                stop = self._web_reads.pop(data['id'], None)
                if stop:
                    stop.set()
                return
            if self._stopping:
                return
            stop = self._web_reads[data['id']] = threading.Event()
            proc = self.proc

            def read():
                result = xunlei.execute(data, stop)
                try:
                    self._message.emit({'_proc': proc, 'event': '_xunleiReply',
                                        'data': {'id': data['id'], 'webResult': result}})
                except RuntimeError:     # 退出时窗口已销毁
                    pass
            threading.Thread(target=read, name='xunlei-web', daemon=True).start()
        elif ev == '_xunleiReply':
            if self._web_reads.pop(data['id'], None) is not None:
                self.call('xunleiWebReply', {'id': data['id'], 'webResult': data['webResult']})
        elif ev == 'cleanupWarning' and isinstance(data, dict):
            self.cleanup_warning.emit(data)
        elif ev == 'captcha':
            self.captcha.emit()
        elif ev == 'fatal':
            self._fail(str(data))
        elif ev == '_exit':
            self._on_exit(data)

    def _request_tasks(self, retries=2):
        self._list_failed = False
        proc = self.proc

        def received(result, error):
            if self.alive and not self._stopping and self.proc is proc:
                self._on_task_list(result, error, retries)

        self.call('listTasks', callback=received)

    def _on_task_list(self, result, error, retries):
        # 只有收到完整列表才核对批次。超时或坏回复不能当成任务已删光。
        if error or not isinstance(result, list) or not all(
                isinstance(t, dict) and isinstance(t.get('id'), str) and t['id']
                and t.get('status') in (QUEUED, RUNNING, PAUSED, COMPLETED, FAILED) for t in result):
            if retries:
                self._request_tasks(retries - 1)
            else:
                self._list_failed = True
                self.failed.emit('网盘任务列表读取失败')
            return
        self.tasks = {t['id']: t for t in result}
        self.tasks_loaded = True
        self.tasks_changed.emit(list(self.tasks.values()), [])

    def _cancel_web_reads(self):
        for stop in self._web_reads.values():
            stop.set()
        self._web_reads.clear()

    def _on_exit(self, code):
        self._cancel_web_reads()
        if self._ready_since is not None and time.monotonic() - self._ready_since >= 60:
            self._restarts = 0
        self._ready_since = None
        self._clear_progress()
        self._wake_waiters()
        for rid in list(self._callbacks):
            cb = self._take(rid)
            if cb is not None:
                self._invoke(cb, None, '网盘解析组件已退出')
        if self._stopping:
            return
        if not self.error:
            self.error = f'网盘解析组件意外退出（{code}）'
        log.warning(self.error)
        # 意外退出：自动重启（连续失败 3 次就不再重启）
        if self._restarts < 3:
            self._restarts += 1
            previous = self.proc

            def restart():
                if not self._stopping and self.proc is previous:
                    self.start(self._download_dir)
            QTimer.singleShot(1500, restart)
        else:
            self.failed.emit(self.error)

    # ---------------------------------------------------------------- 便捷方法
    def detect(self, text, done):
        """识别网盘分享和提取码，不在界面线程等结果。"""
        def receive(result, error):
            if error:
                log.warning('识别网盘链接失败: %s', error)
            done((result.get('shares') or []) if isinstance(result, dict) else [], error)

        if self.alive:
            self.call('detect', {'text': text}, receive)
        else:
            done([], self.error or '解析组件还没启动好，请稍后再试')


# ---------------------------------------------------------------- 一次添加的一批网盘文件

class Batch:
    """从一个分享里添加的一批文件（下载页里显示成一张卡片，全部下完后记入下载历史）。"""

    def __init__(self, row):
        self.id = row['id']
        self.provider = row['provider']
        self.share_id = row['share_id']
        self.title = row['title']
        self.url = row['url']
        self.save_dir = row['save_dir']
        self.task_ids = list(row['task_ids'])
        self.ts = row['ts']
        self.state = row['state']
        self.removing = self.remove_failed = False
        self.record_id = row['record_id']
        self.errors = []

    @property
    def provider_name(self):
        return PROVIDERS.get(self.provider, self.provider)

    def tasks(self, engine):
        return [engine.tasks[i] for i in self.task_ids if i in engine.tasks]

    def stats(self, engine):
        ts = self.tasks(engine)
        # total / done 数的是任务；files 数的是文件（BT 种子把勾选的多个文件合成一个任务，任务里带 files）
        st = {'total': len(ts), 'done': 0, 'failed': 0, 'running': 0, 'queued': 0, 'paused': 0,
              'size': 0, 'downloaded': 0, 'speed': 0, 'unknown_size': False, 'verified': 0, 'files': 0}
        for t in ts:
            s = t.get('status')
            st['files'] += t.get('files') or 1
            st[{COMPLETED: 'done', FAILED: 'failed', RUNNING: 'running', QUEUED: 'queued', PAUSED: 'paused'}
               .get(s, 'queued')] += 1
            size = t.get('size') or 0
            if size < 0:
                st['unknown_size'] = True
            else:
                st['size'] += size
            st['downloaded'] += size if s == COMPLETED and size > 0 else max(0, t.get('downloaded') or 0)
            if s == RUNNING:
                st['speed'] += t.get('speed') or 0
            if t.get('verified'):
                st['verified'] += 1
        st['active'] = st['running'] + st['queued']
        st['progress'] = st['downloaded'] / st['size'] if st['size'] > 0 else (1.0 if ts and st['done'] == len(ts) else 0)
        left = st['size'] - st['downloaded']
        st['eta'] = int(left / st['speed']) if st['speed'] > 0 and left > 0 else 0
        return st

    def done_paths(self, engine):
        return [t['filePath'] for t in self.tasks(engine) if t.get('status') == COMPLETED and t.get('filePath')]

    def location(self, engine):
        """这批文件在电脑上的位置：只有一个文件时是文件本身，否则是它们共同所在的文件夹。"""
        paths = self.done_paths(engine)
        if len(paths) == 1:
            return paths[0]
        if paths:
            try:
                common = os.path.commonpath(paths)
                if os.path.isdir(common):
                    return common
            except ValueError:
                pass
        return self.save_dir


def human_eta(sec):
    if not sec or sec <= 0:
        return ''
    sec = int(sec)
    if sec >= 3600:
        return f'{sec // 3600} 小时 {sec % 3600 // 60} 分'
    if sec >= 60:
        return f'{sec // 60} 分 {sec % 60} 秒'
    return f'{sec} 秒'


def now():
    return time.time()
