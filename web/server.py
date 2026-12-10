"""Loopback Web UI for the upstream video and PanDL download cores."""

import argparse
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from pathlib import Path

from .pan import PanEngine, PanError


ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).with_name('static')
MAX_LINKS = 20
BARE_PAN_HOSTS = r'(?:pan|yun)\.baidu\.com|pan\.quark\.cn|mega\.(?:nz|co\.nz|io)'
LINK_TEXT = re.compile(
    rf'''(?:https?://|magnet:\?|\b(?:{BARE_PAN_HOSTS})/)[^\s"'<>，。；！？、（）【】《》「」]+''', re.I)
PAN_LINK = re.compile(
    rf'magnet:\?|(?:https?://)?(?:{BARE_PAN_HOSTS})/|https?://(?:[\w-]+\.)*'
    r'(?:123pan\.(?:com|cn)|123(?:684|865|912|592)\.com)/|https?://[^?#]+\.torrent(?:[?#]|$)', re.I)
CONTENT = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/style.css': ('style.css', 'text/css; charset=utf-8'),
}
log = logging.getLogger('link-downloader')


def default_data_dir():
    if os.name == 'nt':
        local = os.environ.get('LOCALAPPDATA')
        return (Path(local) if local else Path.home() / 'AppData' / 'Local') / 'LinkDownloaderWeb'
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Application Support' / 'LinkDownloaderWeb'
    xdg_state = Path(os.environ.get('XDG_STATE_HOME', ''))
    state = xdg_state if xdg_state.is_absolute() else Path.home() / '.local' / 'state'
    return state / 'link-downloader'


@contextmanager
def data_lock(path):
    with path.open('ab') as lock:
        if os.name == 'nt':
            import msvcrt

            # Lock the first byte even when the lock file is empty. Closing the handle
            # releases the lock, including after an unclean exit or across sessions.
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class LoopbackServer(ThreadingHTTPServer):
    daemon_threads = False  # Join request handlers before releasing the data lock.

    def server_bind(self):
        if os.name == 'nt':
            # SO_REUSEADDR on Windows lets another listener take over the same port.
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class InputError(ValueError):
    pass


class Downloads:
    def __init__(self, download_dir, pan_binary):
        from app import APP_VERSION, core, task_store
        from app.config import DATA, Settings, ffmpeg_dir
        from app.history import History

        self.core = core
        self.store = task_store
        self.settings = Settings.load()
        self.settings.download_dir = str(download_dir)
        self.folder = download_dir
        self.ffmpeg = bool(ffmpeg_dir())
        self.history = History()
        self.pan = PanEngine(pan_binary, Path(DATA) / 'pan', self.folder / '网盘', APP_VERSION)
        self.pan_error = ''
        try:
            self.pan_version = self.pan.call('ping', timeout=4)
        except PanError as exc:
            self.pan_version = ''
            self.pan_error = str(exc)
        self.lock = threading.RLock()
        self.sequence = count(1)
        self.jobs = {}
        self.task_status = {}
        self.workers = ThreadPoolExecutor(max_workers=3, thread_name_prefix='share')
        self.parser = core.Parser(lambda: self.settings, self.core_log, workers=3)
        self.manager = core.DownloadManager(lambda: self.settings, self.task_changed, self.core_log)
        for task in task_store.load():
            self.manager.restore(task)

    @staticmethod
    def core_log(level, message):
        # The upstream diagnostic strings can contain temporary source URLs.
        if level == 'error':
            log.error('Video core reported a download error')

    def task_changed(self, task):
        with self.lock:
            if self.task_status.get(task.id) == task.status:
                return
            self.task_status[task.id] = task.status
            if task.status in (self.core.DONE, self.core.EXISTS) and task.filepath:
                self.history.add(task)
            self.store.save_async(list(self.manager.tasks))

    def overview(self):
        with self.lock:
            jobs = [job['view'] for job in reversed(self.jobs.values())]
            tasks = [self.video_task(task) for task in reversed(self.manager.tasks)]
            history = self.history.recent(limit=100)
        if self.pan_version:
            try:
                pan_tasks = self.pan.call('listTasks', timeout=2) or []
                tasks.extend(self.pan_task(item) for item in pan_tasks)
                history.extend({'id': 'pan:' + item['id'], 'title': item['name'], 'platform': item['provider'],
                                'quality': '网盘 / 种子', 'size': item['size'], 'ts': item['finishedAt'] / 1000}
                               for item in pan_tasks if item['status'] == 'completed')
            except PanError as exc:
                self.pan_error = str(exc)
            else:
                self.pan_error = ''
        history.sort(key=lambda item: item['ts'], reverse=True)
        return {'jobs': jobs, 'tasks': tasks, 'history': history[:100], 'directory': str(self.folder),
                'ffmpeg': self.ffmpeg, 'pan': self.pan_version, 'panError': self.pan_error}

    @staticmethod
    def video_task(task):
        return {'id': f'video:{task.id}', 'title': task.video.title, 'detail': task.option.label,
                'platform': task.video.platform, 'state': task.status, 'stage': task.stage,
                'downloaded': task.downloaded, 'size': task.total, 'speed': task.speed,
                'progress': task.progress, 'error': task.error, 'file': Path(task.filepath).name}

    @staticmethod
    def pan_task(task):
        return {'id': 'pan:' + task['id'], 'title': task['name'], 'detail': '网盘 / 种子',
                'platform': task['provider'], 'state': task['status'], 'stage': task['phase'],
                'downloaded': task['downloaded'], 'size': task['size'], 'speed': task['speed'],
                'error': task['error'], 'file': Path(task['filePath']).name}

    def submit(self, body):
        text = body.get('text')
        if not isinstance(text, str) or not text.strip():
            raise InputError('请粘贴要解析的链接')
        if len(text) > 25000:
            raise InputError('分享文字过长，请分批解析')
        shares, unknown = [], []
        candidates = [match.group().rstrip('.,;:!?)]}>') for match in LINK_TEXT.finditer(text)]
        pan_urls = list(dict.fromkeys(url for url in candidates if PAN_LINK.match(url)))
        urls = self.core.extract_urls(LINK_TEXT.sub(
            lambda match: ' ' if match.group().lower().startswith('magnet:?') else match.group(), text))
        share_error = '无法识别这个网盘分享地址'
        if pan_urls:
            try:
                if not self.pan_version:
                    raise PanError(self.pan_error or '网盘引擎尚未启动')
                detected = self.pan.call('detect', text=text, timeout=3)
            except PanError as exc:
                urls = [url for url in urls if not PAN_LINK.match(url)]
                if not urls:
                    raise InputError(str(exc)) from exc
                unknown, share_error = pan_urls, str(exc)
            else:
                shares = [link for link in detected['shares']
                          if (link['provider'], (link.get('extra') or {}).get('kind')) != ('torrent', 'file')]
                unknown = detected['unknown']
                urls = detected['direct']
        if not (urls or shares or unknown):
            raise InputError('没有找到可识别的链接')
        if len(urls) + len(shares) + len(unknown) > MAX_LINKS:
            raise InputError(f'每次最多解析 {MAX_LINKS} 个链接')
        with self.lock:
            if sum(job['view']['state'] == 'pending' for job in self.jobs.values()) >= MAX_LINKS:
                raise InputError('已有一批链接正在解析，请稍候')
            ids = []
            for url in urls:
                job_id = self.new_job('video', url)
                ids.append(job_id)
                self.submit_video(job_id, url)
            for link in shares:
                job_id = self.new_job('share', link['url'], link=link)
                ids.append(job_id)
                self.workers.submit(self.open_share, job_id)
            for url in unknown:
                job_id = self.new_job('share', url)
                ids.append(job_id)
                self.update(job_id, state='error', error=share_error)
            return {'ids': ids}

    def new_job(self, kind, url, **data):
        job_id = str(next(self.sequence))
        self.jobs[job_id] = {'view': {'id': job_id, 'kind': kind, 'url': url, 'state': 'pending'},
                             'videos': [], **data}
        while len(self.jobs) > 100:
            oldest = next((key for key, job in self.jobs.items()
                           if job['view']['state'] != 'pending'), None)
            if oldest is None:
                break
            del self.jobs[oldest]
        return job_id

    def update(self, job_id, **fields):
        with self.lock:
            job = self.jobs[job_id]
            job['view'] = dict(job['view'], **fields)

    def submit_video(self, job_id, source):
        def on_result(_url, video):
            with self.lock:
                job = self.jobs[job_id]
                videos = job['videos']
                videos.append(video)
                result = {'title': video.title, 'platform': video.platform, 'duration': video.duration,
                          'uploader': video.uploader, 'locked': video.locked,
                          'options': [{'label': opt.label, 'size': opt.size} for opt in video.options]}
                self.update(job_id, videos=[*job['view'].get('videos', []), result])

        def on_expand(_url, collection):
            entries = [{'url': item['url'], 'title': item.get('title') or item['url']}
                       for item in collection.get('entries') or []]
            self.update(job_id, playlist={'title': collection.get('title') or '播放列表', 'entries': entries})

        def on_error(_url, message, _raw):
            self.update(job_id, error=message)

        def on_done(future):
            if future.cancelled():
                return
            with self.lock:
                result = self.jobs[job_id]['view']
                if future.exception():
                    log.error('Unexpected error outside video parser callbacks')
                    self.update(job_id, state='error', error='解析过程异常，请重试')
                elif result.get('videos') or result.get('playlist'):
                    self.update(job_id, state='ready')
                else:
                    self.update(job_id, state='error', error=result.get('error') or '没有找到可下载的格式')

        future = self.parser.submit(source, on_result, on_error, on_expand, probe=False,
                                    on_status=lambda _url, status: self.update(job_id, status=status))
        future.add_done_callback(on_done)

    def open_share(self, job_id, password=''):
        with self.lock:
            link = self.jobs[job_id]['link']
        try:
            result = self.pan.call('openShare', link=link, pwd=password)
            if result['needPassword']:
                self.update(job_id, state='password', label=result['passwordLabel'] or '提取码',
                            error='提取码错误' if result['wrongPassword'] else '')
            else:
                with self.lock:
                    self.jobs[job_id].update(session=result['sessionId'], entries={'': result['entries'] or []})
                    note = result['downloadNote']
                    if note and link['provider'] in ('baidu', 'quark', 'pan123'):
                        note = '此分享需要网盘账号，请在桌面版登录后打开此分享并下载。'
                    self.update(job_id, state='ready', title=result['title'], platform=result['providerName'],
                                dirs=[], entries=result['entries'] or [], note=note, error='')
        except PanError as exc:
            self.update(job_id, state='error', error=str(exc))

    def share_password(self, body):
        password = body.get('password')
        if not isinstance(password, str) or not password.strip() or len(password) > 512:
            raise InputError('请输入有效的提取码或解密密钥')
        with self.lock:
            job = self.get_job(body, 'share')
            if job['view']['state'] != 'password':
                raise InputError('这个分享目前无需输入提取码')
            job_id = job['view']['id']
            self.update(job_id, state='pending', error='')
            self.workers.submit(self.open_share, job_id, password.strip())
        return {}

    def share_dir(self, body):
        with self.lock:
            job = self.get_job(body, 'share', ready=True)
            dirs = job['view']['dirs']
            directory = body.get('directory')
            if directory is None:
                dirs = dirs[:-1]
            else:
                item = next((entry for entry in job['view']['entries']
                             if entry['isDir'] and entry['id'] == directory), None)
                if item is None:
                    raise InputError('请选择当前分享中的文件夹')
                dirs = [*dirs, item]
            target = dirs[-1]['id'] if dirs else ''
            session = job['session']
            cached = job['entries'].get(target)
        entries = cached if cached is not None else self.pan.call('listDir', sessionId=session, dirId=target)
        with self.lock:
            if self.jobs.get(job['view']['id']) is not job:
                raise InputError('解析结果已过期，请重新解析')
            job['entries'][target] = entries or []
            self.update(job['view']['id'], dirs=dirs, entries=entries or [])
        return {}

    def get_job(self, body, kind, ready=False):
        job_id = body.get('job')
        job = self.jobs.get(job_id) if isinstance(job_id, str) else None
        if job is None or job['view']['kind'] != kind or (ready and job['view']['state'] != 'ready'):
            raise InputError('解析结果当前不可用，请重新解析')
        return job

    def download_share(self, body):
        with self.lock:
            job = self.get_job(body, 'share', ready=True)
            picked = body.get('entries')
            if not isinstance(picked, list) or not picked or not all(isinstance(i, str) for i in picked):
                raise InputError('请先勾选文件或文件夹')
            ids = set(picked)
            entries = [entry for entry in job['view']['entries'] if entry['id'] in ids]
            if len(entries) != len(ids):
                raise InputError('文件列表已经变化，请重新勾选')
            session = job['session']
        result = self.pan.call('addShareTasks', timeout=90, sessionId=session, entries=entries,
                               saveDir=str(self.folder / '网盘'))
        return {'added': len(result['added']), 'errors': result['errors']}

    def download_video(self, body):
        with self.lock:
            job = self.get_job(body, 'video', ready=True)
            index, quality = body.get('video'), body.get('quality')
            if type(index) is not int or not 0 <= index < len(job['videos']):
                raise InputError('请选择一个视频')
            video = job['videos'][index]
            if type(quality) is not int or not 0 <= quality < len(video.options):
                raise InputError('请选择要下载的格式')
            option = video.options[quality]
            duplicate = next((task for task in self.manager.tasks if task.status in self.store.UNFINISHED
                              and task.video.url == video.url and task.video.title == video.title
                              and task.option.format == option.format and task.option.tag == option.tag), None)
            if duplicate:
                return {'task': f'video:{duplicate.id}', 'existing': duplicate.status}
            task = self.core.DownloadTask(video, option, self.settings.download_dir)
            self.manager.add(task)
            return {'task': f'video:{task.id}'}

    def task_action(self, body):
        actions = {'pause', 'resume', 'cancel'}
        action, identifier = body.get('action'), body.get('task')
        if not isinstance(action, str) or action not in actions or not isinstance(identifier, str):
            raise InputError('下载任务操作无效')
        kind, _, task_id = identifier.partition(':')
        if kind == 'pan':
            if action == 'cancel':
                self.pan.call('removeMany', ids=[task_id], deleteFile=False)
            else:
                self.pan.call(action, id=task_id)
        else:
            task = next((task for task in self.manager.tasks if str(task.id) == task_id), None)
            if kind != 'video' or task is None:
                raise InputError('下载任务不存在')
            with self.lock:
                getattr(self.manager, action)(task)
        return {}

    def open_folder(self, _body):
        self.folder.mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            os.startfile(self.folder)
        elif sys.platform == 'darwin':
            subprocess.run(['/usr/bin/open', str(self.folder)], check=True, timeout=5)
        else:
            if not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
                raise InputError('服务器没有图形桌面，请直接使用页面显示的下载目录')
            try:
                subprocess.run(['xdg-open', str(self.folder)], check=True, timeout=5)
            except FileNotFoundError as exc:
                raise InputError('系统未安装 xdg-open，请直接使用页面显示的下载目录') from exc
        return {}

    def close(self):
        # HTTP handlers have already finished. A closed bridge also wakes pending share calls.
        try:
            self.pan.close()
        finally:
            self.workers.shutdown(cancel_futures=True)
            self.manager.shutdown()
            self.parser.pool.shutdown(cancel_futures=True)
            self.store.save(list(self.manager.tasks))


class Handler(BaseHTTPRequestHandler):
    server_version = 'LinkDownloader'
    timeout = 5  # Bound idle sockets while the server waits for request handlers to exit.
    post_routes = {
        '/api/parse': 'submit',
        '/api/share-password': 'share_password',
        '/api/share-dir': 'share_dir',
        '/api/download-share': 'download_share',
        '/api/download-video': 'download_video',
        '/api/task-action': 'task_action',
        '/api/open-folder': 'open_folder',
    }

    def log_message(self, format, *args):
        pass

    def respond(self, status, data, content_type='application/json; charset=utf-8'):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy',
                         "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def authorized(self, mutation=False):
        host = f'127.0.0.1:{self.server.server_port}'
        if self.headers.get('Host') != host or self.headers.get('Sec-Fetch-Site') == 'cross-site':
            return False
        return not mutation or (self.headers.get('Origin') == f'http://{host}'
                                and self.headers.get('X-Link-Downloader') == '1'
                                and self.headers.get_content_type() == 'application/json')

    def do_GET(self):
        if not self.authorized():
            self.respond(403, {'error': '仅接受本机 Web 界面的请求'})
        elif self.path in CONTENT:
            filename, content_type = CONTENT[self.path]
            self.respond(200, (STATIC / filename).read_bytes(), content_type)
        elif self.path == '/api/overview':
            self.respond(200, self.server.downloads.overview())
        elif self.path == '/health':
            self.respond(200, {'ok': True})
        else:
            self.respond(404, {'error': '页面不存在'})

    def do_POST(self):
        if not self.authorized(mutation=True):
            self.respond(403, {'error': '仅接受本机 Web 界面的请求'})
            return
        route = self.post_routes.get(self.path)
        if route is None:
            self.respond(404, {'error': '操作不存在'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 150000:
                raise InputError('请求为空或过大')
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise InputError('请求格式无效')
            data = getattr(self.server.downloads, route)(body)
        except (InputError, PanError, ValueError) as exc:
            self.respond(400, {'error': str(exc)})
        except (OSError, subprocess.SubprocessError):
            log.exception('Local operation failed')
            self.respond(500, {'error': '本机操作失败，请检查下载目录权限'})
        else:
            self.respond(200, data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8787)
    parser.add_argument('--data-dir', type=Path, default=default_data_dir())
    parser.add_argument('--download-dir', type=Path, default=Path.home() / 'Downloads' / '链接解析下载器')
    engine = 'pan-engine.exe' if os.name == 'nt' else 'pan-engine'
    parser.add_argument('--pan-engine', type=Path, default=ROOT / 'build' / engine)
    parser.add_argument('--log-file', type=Path, help='append logs to this file instead of stderr')
    args = parser.parse_args()
    os.umask(0o077)
    data_dir = args.data_dir.expanduser().resolve()
    # Point only the application at this data, not APPDATA for the entire process.
    os.environ['LINK_DOWNLOADER_DATA_ROOT'] = str(data_dir / 'VideoDownloader')
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s',
                        filename=args.log_file, encoding='utf-8')
    data_dir.mkdir(parents=True, exist_ok=True)
    download_dir = args.download_dir.expanduser().resolve()
    download_dir.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        try:
            stack.enter_context(data_lock(data_dir / '.web.lock'))
        except (BlockingIOError, PermissionError) as exc:
            parser.exit(1, f'无法锁定 Web UI 数据（可能已被另一个实例使用）：{exc}\n')
        try:
            server = LoopbackServer(('127.0.0.1', args.port), Handler)
        except OSError as exc:
            parser.exit(1, f'无法监听本机端口 {args.port}：{exc}\n')
        with server:
            server.downloads = Downloads(download_dir, args.pan_engine.expanduser().resolve())
            stack.callback(server.downloads.close)
            shutdown_event = threading.Event()
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: shutdown_event.set())
            server.timeout = 0.5
            log.info('Web UI listening on http://127.0.0.1:%s', server.server_port)
            while not shutdown_event.is_set():
                server.handle_request()


if __name__ == '__main__':
    main()
