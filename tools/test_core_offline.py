"""共享 Python 核心（电脑版、手机版都用）的离线回归测试：不联网、不碰真实账号，外部服务用本地服务器或替身代替。

运行：.venv\\Scripts\\python.exe tools\\test_core_offline.py
"""
import atexit
import contextlib
import csv
import errno
import hashlib
import http.cookiejar
import http.server
import importlib.util
import io
import itertools
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
import urllib.request

_TMP = tempfile.mkdtemp(prefix='vd-test-')
atexit.register(shutil.rmtree, _TMP, True)      # 跑完自己删掉（每次十几 MB）
os.environ['APPDATA'] = _TMP          # 数据目录放到临时文件夹：不动本机的设置和历史
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import comments, core, fastdl, ffdl, fragfix, gdrive, help_guide, page_sniff, task_store  # noqa: E402


# ---------------------------------------------------------------- 工具

def needs(*mods):
    """没装这些包就跳过这个测试（GitHub 上的自动检查只装了 requests 和解析内核，PySide6 这些没装）"""
    missing = [m for m in mods if not importlib.util.find_spec(m)]
    return unittest.skipIf(missing, '没装 ' + '、'.join(missing))


class _Server:
    """本地 HTTP 服务器：handler(请求处理器, 第几次请求) 负责回应"""

    def __init__(self, handler):
        outer = self
        self.count = 0
        self.seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                with lock:
                    outer.count += 1
                    n = outer.count
                outer.seen.append((self.headers.get('Host'), self.path, self.headers.get('Cookie')))
                try:
                    handler(self, n)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass                  # 客户端发现内容不对 / 这段被别的连接接走，主动断开

        lock = threading.Lock()
        self.srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _reply(rpid, name='用户', text='评论', pinned=False):
    return {'rpid': rpid, 'mid': rpid * 10, 'member': {'uname': name}, 'content': {'message': text},
            'like': 1, 'ctime': 1700000000 + rpid}


def _fetcher(pages, opts=None, fail_on=None):
    """不联网的评论抓取器：pages 是每次请求主评论接口返回的 data；fail_on = 第几次请求抛限流"""
    o = opts or comments.Options(formats=('csv',), images=False, avatars=False, sub_mode='none')
    o.out_root = tempfile.mkdtemp(dir=_TMP)
    f = comments.Fetcher.__new__(comments.Fetcher)
    f.opts, f.progress, f.cancel, f.logged_in, f._mixin = o, (lambda d: None), threading.Event(), True, 'x'
    f._state = {}
    f._buvid = lambda: None
    f.resolve = lambda url: {'aid': 1, 'reply_total': 100, 'owner_mid': 0, 'title': '测试视频'}
    calls = [0]

    def get(path, params, sign=False):
        calls[0] += 1
        if fail_on and calls[0] == fail_on:
            raise comments.CommentError('B站限制了访问频率，请过一会儿再试')
        return pages[min(calls[0], len(pages)) - 1]
    f._get = get
    return f


def _page(replies, end=False, tops=()):
    return {'cursor': {'is_end': end, 'pagination_reply': {'next_offset': 'next'}, 'all_count': 100},
            'replies': replies, 'top_replies': list(tops)}


# ---------------------------------------------------------------- 评论抓取

class CommentFetchTest(unittest.TestCase):
    def test_stop_between_pages_keeps_fetched(self):
        f = _fetcher([_page([_reply(1), _reply(2)])])

        def stop():                       # 翻页间点了「停止」
            f.cancel.set()
            raise comments.Canceled()
        f._pause = stop
        r = f.fetch('https://www.bilibili.com/video/BV1xx411c7mD')
        self.assertEqual(r.n_main, 2)
        self.assertEqual(r.stopped, '已停止')
        self.assertTrue(os.path.isfile(r.files['csv']))

    def test_rate_limited_on_later_page_keeps_fetched(self):
        f = _fetcher([_page([_reply(1), _reply(2)]), _page([_reply(3)])], fail_on=2)
        f._pause = lambda: None
        r = f.fetch('https://www.bilibili.com/video/BV1xx411c7mD')
        self.assertEqual(r.n_main, 2)
        self.assertIn('限制', r.stopped)

    def test_stop_before_any_comment_says_stopped(self):
        f = _fetcher([_page([])])

        def get(*a, **k):
            f.cancel.set()
            raise comments.Canceled()
        f._get = get
        with self.assertRaises(comments.CommentError) as cm:
            f.fetch('https://www.bilibili.com/video/BV1xx411c7mD')
        self.assertIn('已停止', str(cm.exception))

    def test_pinned_counts_toward_limit(self):
        o = comments.Options(formats=('csv',), images=False, avatars=False, sub_mode='none', max_main=1)
        f = _fetcher([_page([_reply(2)], tops=[_reply(1)])], opts=o)
        f._pause = lambda: None
        r = f.fetch('https://www.bilibili.com/video/BV1xx411c7mD')
        self.assertEqual(r.n_main, 1)
        self.assertTrue(r.comments[0]['pinned'])


class CsvTest(unittest.TestCase):
    def test_formula_like_text_is_neutralized(self):
        names = ['-阿伟-', '=_=', '+1', '@某人', '普通用户']
        res = comments.Result(meta={'title': 't'}, comments=[], options=comments.Options())
        for i, n in enumerate(names, 1):
            c = comments.Fetcher._norm(_reply(i, name=n, text=n), 0)
            res.comments.append(c)
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'c.csv')
        comments.write_csv(res, path)
        with open(path, encoding='utf-8-sig', newline='') as f:
            rows = list(csv.reader(f))[1:]
        got = [r[2] for r in rows]
        self.assertEqual(got[:4], ['\t' + n for n in names[:4]])
        self.assertEqual(got[4], '普通用户')
        for r, n in zip(rows, names):
            self.assertEqual(r[10].lstrip('\t'), n)        # 内容列也处理了，去掉前缀后和原文一样


# ---------------------------------------------------------------- 链接提取

class ExtractUrlsTest(unittest.TestCase):
    def test_parentheses(self):
        cases = {
            '看 https://example.com/wiki/movie_(cut) 不错': 'https://example.com/wiki/movie_(cut)',
            '(见 https://a.com/x)。': 'https://a.com/x',
            'https://a.com/x).': 'https://a.com/x',
            'https://a.com/movie_(cut)).': 'https://a.com/movie_(cut)',
            '链接：https://www.bilibili.com/video/BV1xx411c7mD?p=2!': 'https://www.bilibili.com/video/BV1xx411c7mD?p=2',
        }
        for text, want in cases.items():
            self.assertEqual(core.extract_urls(text), [want], text)

    def test_bare_bv_id(self):
        """单独复制的 BV 号补成 B站 视频链接；链接里的 BV 号、长串里碰巧的一截不算"""
        v = 'https://www.bilibili.com/video/BV1xx411c7mD'
        cases = {
            'BV1xx411c7mD': [v],
            '【毛骨悚然】BV1xx411c7mD，好看': [v],
            '看这个 BV1xx411c7mD 和 https://b23.tv/abc': [v, 'https://b23.tv/abc'],
            'https://www.bilibili.com/video/BV1xx411c7mD?p=2 BV1xx411c7mD': [v + '?p=2'],
            'BV1xx411c7mD BV1xx411c7mD': [v],
            'xBV1xx411c7mD': [],                 # 前面紧挨着字母
            'BV1xx411c7mDx': [],                 # 太长
            'bv1xx411c7mD': [],                  # 小写开头不是 BV 号
            'BV2xx411c7mD': [],                  # 不是 BV1 开头
        }
        for text, want in cases.items():
            self.assertEqual(core.extract_urls(text), want, text)


# ---------------------------------------------------------------- 谷歌云盘

class SidecarTest(unittest.TestCase):
    def test_only_generated_attachments(self):
        d = tempfile.mkdtemp(dir=_TMP)
        names = ['Ep.1.mp4', 'Ep.1.jpg', 'Ep.1.zh-Hans.srt', 'Ep.1.danmaku.ass', 'Ep.1.danmaku.xml',
                 'Ep.1.5 特别篇.mp4', 'Ep.1.5 特别篇.jpg', 'Ep.1.笔记.txt', 'Ep.1.notes.txt', 'Ep.1.mp4.part']
        for n in names:
            open(os.path.join(d, n), 'wb').close()
        got = [os.path.basename(p) for p in gdrive.sidecars(os.path.join(d, 'Ep.1.mp4'))]
        self.assertEqual(got, ['Ep.1.danmaku.ass', 'Ep.1.danmaku.xml', 'Ep.1.jpg', 'Ep.1.zh-Hans.srt'])


class _FakeDrive:
    def __init__(self, remote):
        self.remote = remote          # [{'id', 'size', 'md5Checksum'}]
        self.uploads = 0

    def ensure_folder(self, parts):
        return 'folder'

    def _list(self, name, parent, folder=False):
        return self.remote

    def find_same(self, *a, **k):
        return gdrive.Drive.find_same(self, *a, **k)

    def start_upload(self, path, parent, name):
        return 'session'

    def upload(self, path, session, progress, cancelled):
        self.uploads += 1
        return 'new-id'


class UploaderDedupTest(unittest.TestCase):
    def _run(self, remote_md5):
        d = tempfile.mkdtemp(dir=_TMP)
        path = os.path.join(d, 'v.mp4')
        with open(path, 'wb') as f:
            f.write(b'new!')
        drive = _FakeDrive([{'id': 'old-id', 'size': '4', 'md5Checksum': remote_md5}])
        up = gdrive.Uploader.__new__(gdrive.Uploader)
        up.drive, up._lock, up.uploaded = drive, threading.RLock(), {}
        up._persist = lambda: None
        up.on_change = lambda j: None
        recycled = []
        orig = gdrive.to_recycle_bin
        gdrive.to_recycle_bin = lambda p: recycled.append(p) or True
        try:
            j = {'path': path, 'folder': ['a'], 'size': 4, 'session': '', 'keep_local': False, 'state': 'running',
                 'done': 0}
            up._run(j)
        finally:
            gdrive.to_recycle_bin = orig
        return drive, j, recycled, up, path

    def test_same_name_size_but_different_content_is_uploaded(self):
        drive, j, recycled, _, _ = self._run(hashlib.md5(b'old!').hexdigest())
        self.assertEqual(drive.uploads, 1)
        self.assertEqual(j['file_id'], 'new-id')
        self.assertEqual(len(recycled), 1)          # 真传上去了，才按设置回收本地文件

    def test_identical_content_skips_upload(self):
        drive, j, recycled, _, _ = self._run(hashlib.md5(b'new!').hexdigest())
        self.assertEqual(drive.uploads, 0)
        self.assertEqual(j['file_id'], 'old-id')

    def test_replaced_file_is_not_considered_uploaded(self):
        _, _, _, up, path = self._run(hashlib.md5(b'new!').hexdigest())
        self.assertIsNotNone(up.uploaded_info(path))
        with open(path, 'wb') as f:
            f.write(b'a newer, longer version')
        self.assertIsNone(up.uploaded_info(path))


# ---------------------------------------------------------------- 网页嗅探的 Cookie

def _cookie(name, value, domain, path='/', secure=False, subdomains=None):
    sub = domain.startswith('.') if subdomains is None else subdomains
    return http.cookiejar.Cookie(0, name, value, None, False, domain, sub, domain.startswith('.'), path, True,
                                 secure, None, True, None, None, {})


class SniffCookieTest(unittest.TestCase):
    def test_same_site_handles_two_part_suffix(self):
        self.assertFalse(page_sniff._same_site('https://a.sina.com.cn/x', 'https://evil.com.cn/y'))
        self.assertTrue(page_sniff._same_site('https://www.weibo.com/x', 'https://video.weibo.com/y'))
        self.assertFalse(page_sniff._same_site('https://www.weibo.com/x', 'https://evilweibo.com/y'))

    def test_cookies_matched_per_url(self):
        jar = [_cookie('SID', 'google', '.google.com'), _cookie('YSC', 'yt', '.youtube.com'),
               _cookie('sec', 's', '.youtube.com', secure=True), _cookie('p', 'root', '.youtube.com'),
               _cookie('p', 'deep', '.youtube.com', path='/watch'), _cookie('host', 'h', 'm.youtube.com')]
        self.assertEqual(page_sniff._cookies_for('https://www.youtube.com/watch?v=1', jar),
                         {'YSC': 'yt', 'sec': 's', 'p': 'deep'})
        self.assertEqual(page_sniff._cookies_for('http://www.youtube.com/', jar), {'YSC': 'yt', 'p': 'root'})
        self.assertEqual(page_sniff._cookies_for('https://m.youtube.com/watchlater', jar),
                         {'YSC': 'yt', 'sec': 's', 'p': 'root', 'host': 'h'})
        self.assertIsNone(page_sniff._cookies_for('https://evil.com/', jar))

    def test_redirect_to_other_host_drops_cookies(self):
        def handle(h, n):
            if h.path == '/start':
                h.send_response(302)
                h.send_header('Location', f'http://localhost:{srv.port}/landed')
                h.end_headers()
            else:
                h.send_response(200)
                h.send_header('Content-Type', 'text/html')
                h.end_headers()
                h.wfile.write(b'<html></html>')
        srv = _Server(handle)
        try:
            import requests
            r = page_sniff._fetch(requests.Session(), f'http://127.0.0.1:{srv.port}/start',
                                  cookies=[_cookie('SESSDATA', 'secret', '127.0.0.1')])
            self.assertEqual(r.status_code, 200)
            self.assertEqual(srv.seen[0][2], 'SESSDATA=secret')     # 本站请求带着
            self.assertTrue(srv.seen[1][0].startswith('localhost'))
            self.assertIsNone(srv.seen[1][2])                       # 跳到别的主机就不带
        finally:
            srv.close()


# ---------------------------------------------------------------- 任务列表保存

class TaskStoreTest(unittest.TestCase):
    def test_skipped_segments_survive_a_restart(self):
        """跳过了两片以后关掉软件，再打开接着下完：还是要告诉用户缺了多少。旧版本存的文件里没有这一项，也能读"""
        opt = core.QualityOption('1080p', '1080p', 'v', 'video', streams=[('v', 1)])
        info = {'id': 'v1', 'title': '测试', 'webpage_url': 'http://x/v', 'formats': [{'format_id': 'v', 'url': 'http://x/v'}]}
        t = core.DownloadTask(core.ParsedVideo(url='http://x/v', info=info, title='测试', platform='网页', duration=60, uploader='',
                                               options=[opt]), opt, _TMP)
        t.status = core.PAUSED
        t._frag.seen('v.mp4', 30)
        t._frag.missing.update({('v.mp4', 12): 'gone', ('v.mp4', 20): 'gone'})
        items = json.loads(json.dumps(task_store._snapshot([t])))
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'tasks.json')
        for old in (False, True):
            if old:
                items[0].pop('skipped')
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(items, f)
            with mock.patch.object(task_store, 'PATH', path):
                back, = task_store.load()
            self.assertEqual(back._frag.note(60), '' if old else '服务器上缺了 2 小段视频（约 4 秒），已跳过')

    def test_older_snapshot_cannot_overwrite_newer(self):
        old_path = task_store.PATH
        task_store.PATH = os.path.join(tempfile.mkdtemp(dir=_TMP), 'tasks.json')
        try:
            old_seq = task_store._next_seq()        # 后台线程先拿到旧快照……
            new_seq = task_store._next_seq()
            task_store._write([{'id': 'new'}], new_seq)     # ……退出时的同步保存先写完
            task_store._write([{'id': 'old'}], old_seq)     # 旧快照这时才拿到文件锁
            with open(task_store.PATH, encoding='utf-8') as f:
                self.assertEqual(json.load(f), [{'id': 'new'}])
        finally:
            task_store.PATH = old_path


# ---------------------------------------------------------------- 多连接下载

def _urlopen(url, headers):
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10)


class FastDownloadTest(unittest.TestCase):
    def test_cancel_while_connecting(self):
        """连着网但是没有回应（每个地址要等 20 秒）：点了取消马上停"""
        hold = threading.Event()
        srv = _Server(lambda h, n: hold.wait(30))
        self.addCleanup(srv.close)
        self.addCleanup(hold.set)
        stop = threading.Event()
        threading.Timer(0.4, stop.set).start()
        t0 = time.monotonic()
        with self.assertRaises(fastdl.Cancelled):
            fastdl.download([f'http://127.0.0.1:{srv.port}/{i}' for i in range(4)], {}, os.path.join(tempfile.mkdtemp(dir=_TMP), 'a'),
                            _urlopen, is_cancelled=stop.is_set)
        self.assertLess(time.monotonic() - t0, 3)

    def test_static_login_page(self):
        """登录网页放在支持分段的服务器上：问大小时看不出来，不能以为文件变成了一千多字节、把下了一半的清空"""
        net = _FakeNet()
        self.addCleanup(net.srv.close)
        path, got = os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.part'), []
        url, kw = net.formats('direct')[0]['url'], dict(connections=4, state_path=path + '.vdstate')

        def urlopen(url, headers):          # 按软件真的收到多少来停；按服务器发了多少的话，慢的机器上可能还没收到
            resp = _urlopen(url, headers)
            read = resp.read
            resp.read = lambda *a: got.append(len(block := read(*a))) or block
            return resp
        with self.assertRaises(fastdl.Cancelled):
            fastdl.download([url], {}, path, urlopen, is_cancelled=lambda: sum(got) > 4_000_000, **kw)
        had = fastdl.saved_progress(path, path + '.vdstate')
        self.assertGreater(had[0], 1_000_000)
        for mode in ('static', 'bare', 'page'):
            net.mode = mode
            with self.assertRaises(fastdl.DownloadFailed, msg=mode) as e:
                fastdl.download([url], {}, path, _urlopen, **kw)
            self.assertIn('网页', str(e.exception))
            self.assertEqual(fastdl.saved_progress(path, path + '.vdstate'), had)
        net.mode = ''
        fastdl.download([url], {}, path, _urlopen, **kw)
        with open(path, 'rb') as f:
            self.assertTrue(f.read() == net.data['hi'])

    def test_disk_gets_full(self):
        """下到一半存储空间用光：系统先写进去一部分、不报错，再写才报错。清理出空间接着下，中间不能缺一段"""
        body, free, lock = os.urandom(6 * 1024 * 1024), [0], threading.Lock()

        class File:
            def __init__(self, path):
                self.f = open(path, 'r+b', buffering=0)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

            def __getattr__(self, name):
                return getattr(self.f, name)

            def write(self, data):
                with lock:
                    if not free[0]:
                        raise OSError(errno.ENOSPC, 'No space left on device')
                    n = min(len(data), free[0])
                    free[0] -= n
                return self.f.write(data[:n])
        srv = self._range_server(body)
        self.addCleanup(srv.close)
        fake = lambda p, mode='r', *a, **k: File(p) if mode == 'r+b' else open(p, mode, *a, **k)     # noqa: E731
        with mock.patch.object(fastdl, 'open', fake, create=True), mock.patch.object(fastdl, 'RETRY_STEP', 0.02):
            for room in (1_000_001, 2_345_678, 4_000_003):
                path, free[0] = os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.part'), room
                kw = dict(connections=4, state_path=path + '.vdstate')
                with self.assertRaises(OSError) as e:
                    fastdl.download([f'http://127.0.0.1:{srv.port}/a'], {}, path, _urlopen, **kw)
                self.assertEqual(e.exception.errno, errno.ENOSPC)
                self.assertLessEqual(fastdl.saved_progress(path, path + '.vdstate')[0], room)      # 没写进去的不能算下好了
                free[0] = 1 << 40
                fastdl.download([f'http://127.0.0.1:{srv.port}/a'], {}, path, _urlopen, **kw)
                with open(path, 'rb') as f:
                    self.assertTrue(f.read() == body, room)

    def test_web_page_is_not_the_file(self):
        """公共 Wi-Fi 的登录网页不能存成视频、不能盖掉下了一半的；只是类型写错的照样下"""
        body = [b'<!DOCTYPE html><html>login</html>']

        def handle(h, n):
            h.send_response(200)
            h.send_header('Content-Type', 'text/html; charset=UTF-8')
            h.send_header('Content-Length', str(len(body[0])))
            h.end_headers()
            h.wfile.write(body[0])
        srv = _Server(handle)
        self.addCleanup(srv.close)
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.part')
        with open(path, 'wb') as f:
            f.write(b'x' * 1000)
        with open(path + '.vdstate', 'w') as f:
            json.dump({'total': 1000, 'segments': [[0, 1000, 600]]}, f)
        with self.assertRaises(fastdl.DownloadFailed) as e:
            fastdl.download([f'http://127.0.0.1:{srv.port}/a'], {}, path, _urlopen, state_path=path + '.vdstate')
        self.assertIn('网页', str(e.exception))
        self.assertEqual(fastdl.saved_progress(path, path + '.vdstate'), (600, 1000))
        body[0] = b'\0\0\0\x18ftypmp42' + os.urandom(5000)
        path += '2'
        fastdl.download([f'http://127.0.0.1:{srv.port}/a'], {}, path, _urlopen)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), body[0])

    def test_estimate_is_not_used_as_exact_size(self):
        body = b'x' * 17

        def handle(h, n):                 # 不支持 Range，但给了准确的 Content-Length
            h.send_response(200)
            h.send_header('Content-Length', str(len(body)))
            h.end_headers()
            h.wfile.write(body)
        srv = _Server(handle)
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.bin')
            fastdl.download([f'http://127.0.0.1:{srv.port}/a'], {}, path, _urlopen, total_hint=19)
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), body)
        finally:
            srv.close()

    def test_every_connection_is_cut_early(self):
        """有的网络每条连接只让下一小截就断（连 GitHub 常见）：只要还能下到东西就接着下；一点都下不到才放弃"""
        data, give, asked = os.urandom(1024 * 1024 + 7), [40_000], []

        def handle(h, n):
            a, b = h.headers['Range'].replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            asked.append(a)
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.write(data[a:b + 1][:give[0]])
            h.close_connection = True
        srv = _Server(handle)
        self.addCleanup(srv.close)
        url, path = f'http://127.0.0.1:{srv.port}/a', os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.part')
        with mock.patch.object(fastdl, 'RETRY_STEP', 0.01):
            fastdl.download([url], {}, path, _urlopen, connections=2, state_path=path + '.vdstate')
            with open(path, 'rb') as f:
                self.assertTrue(f.read() == data)
            self.assertGreater(len(asked), 2 * 8)
            give[0] = 100                           # 每次只给几个字节：不能一直试下去
            asked.clear()
            with self.assertRaises(fastdl.Broken):
                fastdl.download([url], {}, path + '2', _urlopen, connections=2, state_path=path + '2.vdstate')
            self.assertLess(len(asked), 40)

    def test_wrong_range_is_rejected(self):
        data = os.urandom(3 * 1024 * 1024 + 123)
        bad = set()

        def handle(h, n):
            rng = h.headers.get('Range', '')
            a, b = rng.replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            if a > 0 and a not in bad:    # 每段第一次请求：故意返回错位但等长的内容
                bad.add(a)
                a2, b2 = a - 1, b - 1
            else:
                a2, b2 = a, b
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a2}-{b2}/{len(data)}')
            h.send_header('Content-Length', str(b2 - a2 + 1))
            h.end_headers()
            h.wfile.write(data[a2:b2 + 1])
        srv = _Server(handle)
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'b.bin')
            fastdl.download([f'http://127.0.0.1:{srv.port}/b'], {}, path, _urlopen, connections=3,
                            chunk_size=1024 * 1024)
            with open(path, 'rb') as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
            self.assertTrue(bad)
        finally:
            srv.close()


    @staticmethod
    def _range_server(data, delay=lambda start: 0.0, sent=None):
        """支持 Range 的服务器：每 64KB 停 delay(这一段的起点) 秒（模拟慢线路），sent 记下一共发了多少字节"""
        def handle(h, n):
            rng = h.headers.get('Range', '') or f'bytes=0-{len(data) - 1}'
            a, b = rng.replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            pause = delay(a)
            for i in range(a, b + 1, 64 * 1024):
                chunk = data[i:min(i + 64 * 1024, b + 1)]
                h.wfile.write(chunk)
                if sent is not None:
                    sent.append(len(chunk))
                if pause:
                    time.sleep(pause)
        return _Server(handle)

    def test_resume_only_fetches_the_rest(self):
        """暂停（取消）后再下：按进度文件只补没下完的部分，结果和原文件一样"""
        data = os.urandom(6 * 1024 * 1024 + 77)
        sent = []
        srv = self._range_server(data, delay=lambda a: 0.03, sent=sent)
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'r.bin')
            state = path + '.state'
            stop = threading.Event()

            def prog(done, total, speed):
                if done > len(data) // 3:
                    stop.set()
            url = f'http://127.0.0.1:{srv.port}/r'
            with self.assertRaises(fastdl.Cancelled):
                fastdl.download([url], {}, path, _urlopen, connections=4, state_path=state, on_progress=prog,
                                is_cancelled=stop.is_set)
            self.assertTrue(os.path.exists(state))
            first = sum(sent)
            sent.clear()
            fastdl.download([url], {}, path, _urlopen, connections=4, state_path=state)
            with open(path, 'rb') as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
            self.assertFalse(os.path.exists(state))
            # 第二次只下了剩下的（加上第一次断开时没写进去的零头），远少于整个文件
            self.assertLess(sum(sent), len(data) - first // 2)
        finally:
            srv.close()

    def test_idle_connections_take_over_slow_part(self):
        """一段特别慢：别的连接下完自己的就把它劈开接走，整体不被它拖住，内容也不错"""
        data = os.urandom(8 * 1024 * 1024)
        slow_from = 6 * 1024 * 1024           # 最后一段（4 条连接时从 6MB 开始）每 64KB 停 0.2 秒
        srv = self._range_server(data, delay=lambda a: 0.2 if a == slow_from else 0.0)
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 's.bin')
            t0 = time.monotonic()
            d = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/s'], {}, path, _urlopen, connections=4)
            d.run()
            took = time.monotonic() - t0
            with open(path, 'rb') as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
            self.assertGreater(d.steals, 0)
            self.assertLess(took, 6.0)      # 慢的那段单独下要 32 × 0.2 = 6.4 秒
        finally:
            srv.close()

    @staticmethod
    def _stall_server(data, give, hold):
        """每条连接给 give 字节就卡死：不给数据，也不断开，直到 hold 被设上"""
        def handle(h, n):
            a, b = h.headers['Range'].replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.write(data[a:min(b + 1, a + give)])
            h.wfile.flush()
            if b + 1 > a + give:
                hold.wait(60)
        return _Server(handle)

    def test_dead_connections_are_replaced(self):
        """连接卡死（连着，没有数据）：几秒就另开一条接着下，不等 20 秒超时；内容不错"""
        data, hold = os.urandom(5 * 1024 * 1024 + 99), threading.Event()
        srv = self._stall_server(data, 900 * 1024, hold)
        old = fastdl.STALL, fastdl.STALL_FIRST
        fastdl.STALL, fastdl.STALL_FIRST = 0.6, 1.2
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'd.bin')
            t0 = time.monotonic()
            d = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/d'], {}, path, _urlopen, connections=4, state_path=path + '.state')
            d.run()
            took = time.monotonic() - t0
            os.replace(path, path + '.done')         # 卡死的连接不能还占着文件，不然下完了改不了名
            with open(path + '.done', 'rb') as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
            self.assertGreater(d.stalls, 0)
            self.assertLess(took, 8)
        finally:
            fastdl.STALL, fastdl.STALL_FIRST = old
            hold.set()
            srv.close()

    def test_says_reconnecting_only_when_nothing_moves(self):
        """所有连接都没有数据时才说「正在重新连接」；只有一条卡死、别的还在下，悄悄换掉就行"""
        for ago, want in ((0.1, []), (10.0, ['说了'])):
            told, started = [], []
            d = fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(_TMP, 'w.bin'), _urlopen, connections=2,
                                      on_stall=lambda: told.append('说了'))
            now = time.monotonic()
            s = fastdl._Seg(0, 1 << 20)
            s.by = fastdl._Conn(0)
            s.by.file = mock.Mock()
            s.busy, s.fetch_start, s.last_recv, s.recv = True, now - 20, now - 10, 50 << 20
            d._segs, d._live, d._last_data = [s], 1, now - ago
            d._start = lambda url_i, seg=None: (started.append(seg), d._gone())     # 不真的去连
            d._watch()
            self.assertEqual((told, len(started), d.stalls), (want, 1, 1))

    def test_pause_does_not_wait_for_dead_connections(self):
        """连接卡死时点暂停：马上停，不等超时；再继续时只补没下完的"""
        data, hold, stop = os.urandom(4 * 1024 * 1024), threading.Event(), threading.Event()
        srv = self._stall_server(data, 256 * 1024, hold)
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'p.bin')
            threading.Timer(1.0, stop.set).start()
            t0 = time.monotonic()
            with self.assertRaises(fastdl.Cancelled):
                fastdl.download([f'http://127.0.0.1:{srv.port}/p'], {}, path, _urlopen, connections=4, state_path=path + '.state',
                                is_cancelled=stop.is_set)
            self.assertLess(time.monotonic() - t0, 4)
            with open(path + '.state', encoding='utf-8') as f:
                segs = json.load(f)['segments']
            left = len(data) - sum(b - a - d for a, b, d in segs)         # 卡死之前收到的（最后不满一块的不算）
            self.assertTrue(4 * 200 * 1024 < left <= 4 * 256 * 1024, left)
        finally:
            hold.set()
            srv.close()

    def test_slow_but_alive_is_left_alone(self):
        """只是慢（一块数据要收好几秒）不算卡死：不能反复重连、把收到一半的数据扔掉"""
        s = fastdl._Seg(0, 1 << 20)
        s.busy, s.fetch_start, s.last_recv, s.want = True, 100.0, 100.0, 16384
        self.assertFalse(s.stuck(107.9))                # 刚连上：多等一会儿
        self.assertTrue(s.stuck(108.1))
        s.recv, s.last_recv = 16384, 105.0              # 5 秒收了一块（3 KB/s）：下一块等 20 秒
        self.assertFalse(s.stuck(124.9))
        self.assertTrue(s.stuck(125.1))
        s.recv, s.last_recv = 50 << 20, 105.0           # 本来很快：4 秒没有数据就是卡死了
        self.assertFalse(s.stuck(108.9))
        self.assertTrue(s.stuck(109.1))
        s.writing = 1                                   # 在写硬盘，不是等网络
        self.assertFalse(s.stuck(200))

    def test_no_sparse_file_goes_front_to_back(self):
        """U 盘、移动硬盘（exFAT）不能用稀疏文件：往后面写之前系统要把中间全填上零，所以从前往后一小段一小段地下"""
        data, starts = os.urandom(3 * 1024 * 1024), []
        srv = self._range_server(data, delay=lambda a: starts.append(a) or 0.0)
        old = fastdl._set_sparse, fastdl.FRONT_CHUNK
        fastdl._set_sparse, fastdl.FRONT_CHUNK = lambda f: False, 256 * 1024
        try:
            path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'x.bin')
            fastdl.download([f'http://127.0.0.1:{srv.port}/x'], {}, path, _urlopen, connections=3)
            with open(path, 'rb') as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
            self.assertEqual(sorted(set(starts)), [i * 256 * 1024 for i in range(12)])
            self.assertLess(max(starts[:4]), 5 * 256 * 1024)        # 第 0 个是问文件大小；先下的都在前面
        finally:
            fastdl._set_sparse, fastdl.FRONT_CHUNK = old
            srv.close()

    def test_rank_does_not_wait_for_dead_node(self):
        """有一个节点连不上：别的测完就开始，不陪它等；画面测过的节点，声音不用再测"""
        asked = []

        class R:
            def __init__(self):
                self.left = 2

            def read(self, n):
                self.left -= 1
                return b'x' * n if self.left >= 0 else b''

            def close(self):
                pass

        def opener(url, headers):
            asked.append(url)
            time.sleep(6 if 'dead' in url else 0.2 if 'slow' in url else 0.02)
            return R()
        known = {}
        t0 = time.monotonic()
        got = fastdl.rank_urls(['http://dead/v', 'http://slow/v', 'http://fast/v'], {}, opener, probe_bytes=128 * 1024, known=known)
        self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual(got, ['http://fast/v', 'http://slow/v', 'http://dead/v'])
        asked.clear()
        self.assertEqual(fastdl.rank_urls(['http://dead/a', 'http://slow/a', 'http://fast/a'], {}, opener, known=known),
                         ['http://fast/a', 'http://slow/a', 'http://dead/a'])
        self.assertEqual(asked, [])

    def test_frozen_piece_retries_sooner(self):
        """分片下载：同一片第一次最多等 10 秒，再卡住才多等；解析时照旧"""
        seen = []

        class Y:
            params = {'vd_frag': fragfix.FragState()}

            def urlopen(self, req):
                seen.append(req.extensions.get('timeout'))
        from yt_dlp.networking import Request
        y = Y()
        core._patch_urlopen(y)
        for u in ('http://a/1.ts', 'http://a/2.ts', 'http://a/1.ts', 'http://a/1.ts', 'http://a/1.ts'):
            y.urlopen(Request(u))
        y.urlopen(Request('http://a/1.ts', extensions={'timeout': 3}))
        self.assertEqual(seen, [10, 10, 20, 30, 30, 3])
        seen.clear()
        y = Y()
        y.params = {}
        core._patch_urlopen(y)
        y.urlopen('http://a/page')
        self.assertEqual(seen, [None])

    def test_old_default_of_parallel_pieces(self):
        """分片线程以前默认 4，现在默认 8：没改过的跟着变一次，之后用户自己改成 4 的不再动"""
        from app import config
        path = config.CONFIG_PATH
        config.CONFIG_PATH = os.path.join(tempfile.mkdtemp(dir=_TMP), 'settings.json')
        try:
            self.assertEqual(config.Settings.load().fragment_threads, 8)
            for old, want in ((4, 8), (2, 2), (16, 16)):
                with open(config.CONFIG_PATH, 'w', encoding='utf-8') as f:
                    json.dump({'fragment_threads': old, 'theme': 'dark'}, f)
                s = config.Settings.load()
                self.assertEqual(s.fragment_threads, want)
            s.fragment_threads = 4
            s.save()
            self.assertEqual(config.Settings.load().fragment_threads, 4)
        finally:
            config.CONFIG_PATH = path


@needs('yt_dlp')
class FastFDTest(unittest.TestCase):
    """yt-dlp 下载直链格式时换成多连接（app/fastfd.py）"""

    class _S:
        proxy, cookie_mode, cookie_browser, cookie_file = '', 'none', '', ''

    def _run(self, url, out, conns=4, should_stop=None, hook=None):
        opts = core.base_options(self._S(), core._Logger())
        opts.update(outtmpl={'default': os.path.join(out, '%(id)s.%(ext)s')}, noprogress=True,
                    vd_connections=conns, vd_should_stop=should_stop or (lambda: False),
                    progress_hooks=[hook] if hook else [])
        with core.new_ydl(opts) as ydl:
            ydl.process_ie_result({'id': 'v', 'title': 'v', 'ext': 'mp4', 'format_id': 'f1', 'extractor': 'test',
                                   'extractor_key': 'Test', 'webpage_url': 'http://x', 'url': url}, download=True)
        return os.path.join(out, 'v.mp4')

    @staticmethod
    def _sha(path):
        with open(path, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()

    def test_direct_format_uses_several_connections(self):
        data = os.urandom(5 * 1024 * 1024 + 5)
        srv = FastDownloadTest._range_server(data)
        try:
            out = tempfile.mkdtemp(dir=_TMP)
            path = self._run(f'http://127.0.0.1:{srv.port}/v', out)
            self.assertEqual(self._sha(path), hashlib.sha256(data).hexdigest())
            self.assertGreater(srv.count, 3)        # 探测 1 次 + 至少 3 条连接
            self.assertEqual(sorted(os.listdir(out)), ['v.mp4'])     # 不留 .part / .vdstate
        finally:
            srv.close()

    def test_pause_then_resume_only_fetches_the_rest(self):
        data = os.urandom(6 * 1024 * 1024 + 3)
        sent = []
        srv = FastDownloadTest._range_server(data, delay=lambda a: 0.03, sent=sent)
        try:
            out = tempfile.mkdtemp(dir=_TMP)
            url = f'http://127.0.0.1:{srv.port}/v'
            stop = threading.Event()

            def hook(d):
                if d.get('status') == 'downloading' and (d.get('downloaded_bytes') or 0) > len(data) // 3:
                    stop.set()
            from yt_dlp.utils import DownloadCancelled
            with self.assertRaises(DownloadCancelled):
                self._run(url, out, should_stop=stop.is_set, hook=hook)
            self.assertTrue(os.path.exists(os.path.join(out, 'v.mp4.part.vdstate')))
            first = sum(sent)
            sent.clear()
            # 设置改成 1 条连接也要接着多连接的进度下（不能当成下完了）
            path = self._run(url, out, conns=1)
            self.assertEqual(self._sha(path), hashlib.sha256(data).hexdigest())
            self.assertLess(sum(sent), len(data) - first // 2)
            self.assertEqual(sorted(os.listdir(out)), ['v.mp4'])
        finally:
            srv.close()

    def test_file_is_busy_when_renaming(self):
        """下完改名时文件被别的程序占着（杀毒软件）：再来一次直接改名，不从头下"""
        data, sent, real = os.urandom(5 * 1024 * 1024 + 5), [], os.replace
        srv = FastDownloadTest._range_server(data, sent=sent)
        self.addCleanup(srv.close)
        out, url = tempfile.mkdtemp(dir=_TMP), f'http://127.0.0.1:{srv.port}/v'

        def replace(src, dst, **kw):
            if str(src).endswith('.part'):
                raise PermissionError(13, 'being used by another process', src)
            return real(src, dst, **kw)
        with mock.patch.object(os, 'replace', replace), mock.patch.object(core, '_FILE_RETRY_WAIT', (0,) * 5):
            with self.assertRaisesRegex(Exception, 'being used by another process'):
                self._run(url, out)
        sent.clear()
        self.assertEqual(self._sha(self._run(url, out)), hashlib.sha256(data).hexdigest())
        self.assertLess(sum(sent), 1000)
        self.assertEqual(sorted(os.listdir(out)), ['v.mp4'])

    def test_single_connection_part_is_continued(self):
        """yt-dlp 自己的下载器下了一半的 .part（前面的字节是好的）：多连接接着下剩下的"""
        data = os.urandom(4 * 1024 * 1024 + 9)
        sent = []
        srv = FastDownloadTest._range_server(data, sent=sent)
        try:
            out = tempfile.mkdtemp(dir=_TMP)
            have = 3 * 1024 * 1024
            with open(os.path.join(out, 'v.mp4.part'), 'wb') as f:
                f.write(data[:have])
            path = self._run(f'http://127.0.0.1:{srv.port}/v', out)
            self.assertEqual(self._sha(path), hashlib.sha256(data).hexdigest())
            # 没有从头下（本地服务器会把要的整段先塞进网络缓冲区，被劈走的那半段也算进 sent，所以只能这样比）
            self.assertLess(sum(sent), len(data) - have // 2)
        finally:
            srv.close()

    def test_server_ignoring_range_falls_back_to_one_connection(self):
        data = os.urandom(3 * 1024 * 1024)

        def handle(h, n):         # 探测时假装支持分段，真下载时不管 Range、总是给整个文件
            if h.headers.get('Range') == 'bytes=0-0':
                h.send_response(206)
                h.send_header('Content-Range', f'bytes 0-0/{len(data)}')
                h.send_header('Content-Length', '1')
                h.end_headers()
                h.wfile.write(data[:1])
                return
            h.send_response(200)
            h.send_header('Content-Length', str(len(data)))
            h.end_headers()
            h.wfile.write(data)
        srv = _Server(handle)
        try:
            out = tempfile.mkdtemp(dir=_TMP)
            t0 = time.monotonic()
            path = self._run(f'http://127.0.0.1:{srv.port}/v', out)
            self.assertEqual(self._sha(path), hashlib.sha256(data).hexdigest())
            self.assertLess(time.monotonic() - t0, 5)
            self.assertEqual(sorted(os.listdir(out)), ['v.mp4'])
        finally:
            srv.close()

    def test_expired_url_is_reported_for_reparse_and_keeps_progress(self):
        """地址过期（403）：不在这里反复重试，马上报「HTTP Error 403」给 core 重新解析；进度文件留着，换了地址接着下"""
        data = os.urandom(4 * 1024 * 1024)
        served = [0]

        def handle(h, n):
            rng = h.headers.get('Range', '')
            a, b = rng.replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            if a > 0 and served[0] > 1024 * 1024:
                h.send_response(403)
                h.send_header('Content-Length', '0')
                h.end_headers()
                return
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            for i in range(a, min(b + 1, a + 256 * 1024), 64 * 1024):     # 每次最多给 256KB 就断开（逼它重新请求）
                h.wfile.write(data[i:min(i + 64 * 1024, b + 1)])
                served[0] += 64 * 1024
                time.sleep(0.02)
        srv = _Server(handle)
        try:
            out = tempfile.mkdtemp(dir=_TMP)
            from yt_dlp.utils import DownloadError
            t0 = time.monotonic()
            with self.assertRaises(DownloadError) as cm:
                self._run(f'http://127.0.0.1:{srv.port}/v', out)
            self.assertIn('HTTP Error 403', str(cm.exception))
            self.assertLess(time.monotonic() - t0, 15)
            self.assertTrue(os.path.exists(os.path.join(out, 'v.mp4.part.vdstate')))
        finally:
            srv.close()

    def test_subtitles_and_hls_are_not_taken_over(self):
        from app import fastfd
        p = {'vd_connections': 8}
        self.assertTrue(fastfd.eligible({'url': 'https://a/b.mp4', 'format_id': '1', 'protocol': 'https'}, p))
        self.assertFalse(fastfd.eligible({'url': 'https://a/b.srt', 'protocol': 'https'}, p))
        self.assertFalse(fastfd.eligible({'url': 'https://a/b.m3u8', 'format_id': '1', 'protocol': 'm3u8_native'}, p))
        self.assertFalse(fastfd.eligible({'url': 'https://a/b.mp4', 'format_id': '1', 'protocol': 'https'}, {}))
        self.assertFalse(fastfd.eligible({'url': 'https://a/b.mp4', 'format_id': '1', 'protocol': 'https',
                                          'fragments': [{}]}, p))


class CommentRepliesTest(unittest.TestCase):
    def test_stop_inside_a_thread_keeps_its_replies(self):
        """楼中楼抓到一半停止：这一层已经抓到的回复也要保留（以前整层丢掉）"""
        o = comments.Options(formats=('csv',), images=False, avatars=False, sub_mode='all')
        main = dict(_reply(1), rcount=50)
        f = _fetcher([_page([main], end=True)], opts=o)
        main_get, calls = f._get, [0]

        def get(path, params, sign=False):
            if path != '/x/v2/reply/reply':
                return main_get(path, params, sign)
            calls[0] += 1
            if calls[0] == 2:                 # 第二页回复之前点了「停止」
                f.cancel.set()
                raise comments.Canceled()
            return {'replies': [dict(_reply(100 + i), root=1, parent=1) for i in range(20)]}
        f._get = get
        f._pause = lambda: None
        r = f.fetch('https://www.bilibili.com/video/BV1xx411c7mD')
        self.assertEqual((r.n_main, r.n_sub, r.stopped), (1, 20, '已停止'))


class CsvDisplayTest(unittest.TestCase):
    def test_floor_numbers_and_long_ids_stay_text(self):
        """Excel 会把楼层号「1-1」认成日期、16 位 UID 丢精度：CSV 里都按文字写"""
        main = comments.Fetcher._norm(dict(_reply(1), mid=3546123456789012), 0)
        main['replies'].append(comments.Fetcher._norm(dict(_reply(2), root=1, parent=1), 0))
        res = comments.Result(meta={'title': 't'}, comments=[main], options=comments.Options())
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'c.csv')
        comments.write_csv(res, path)
        with open(path, encoding='utf-8-sig', newline='') as f:
            rows = list(csv.reader(f))[1:]
        self.assertEqual(rows[0][3], '\t3546123456789012')
        self.assertEqual(rows[1][0], '\t1-1')
        self.assertEqual(rows[0][0], '1')


class YoutubeCommentTest(unittest.TestCase):
    def test_nested_replies_are_kept_and_linked(self):
        """回复别人回复的那种（parent 是回复的 ID）要归到主评论这一层，并认出回复的是哪一条"""
        raw = [{'id': 'A', 'parent': 'root', 'text': '主评论', 'author': '@a'},
               {'id': 'A.1', 'parent': 'A', 'text': '第一条回复', 'author': '@b'},
               {'id': 'A.2', 'parent': 'A.1', 'text': ' @b  回复 b', 'author': '@c'},
               {'id': 'A.3', 'parent': 'A', 'text': '@c 谢谢', 'author': '@b'},
               {'id': 'B', 'parent': 'root', 'text': '另一条', 'author': '@d', '_time_text': '3 days ago (edited)'}]
        mains = comments.Fetcher._yt_assemble(raw, comments.Options(sub_mode='all'))
        self.assertEqual([len(c['replies']) for c in mains], [3, 0])
        a2, a3 = mains[0]['replies'][1], mains[0]['replies'][2]
        self.assertEqual((a2['reply_to'], a2['parent'], a2['text']), ('b', 'A.1', '回复 b'))
        self.assertEqual((a3['reply_to'], a3['parent']), ('c', 'A.2'))
        self.assertEqual(a2['dialog'], a3['dialog'])          # 来回的回复串成同一段对话
        self.assertEqual(mains[1]['ago'], '3 天前（编辑过）')
        none = comments.Fetcher._yt_assemble(raw, comments.Options(sub_mode='none'))
        self.assertEqual(sum(len(c['replies']) for c in none), 0)

    def test_same_video_same_key(self):
        yt = ['https://www.youtube.com/watch?v=jNQXAC9IVRw', 'https://youtu.be/jNQXAC9IVRw?t=3',
              'https://m.youtube.com/watch?feature=share&v=jNQXAC9IVRw', 'https://www.youtube.com/shorts/jNQXAC9IVRw']
        self.assertEqual({comments.video_key(u) for u in yt}, {'yt:jNQXAC9IVRw'})
        self.assertEqual(comments.video_key('https://www.bilibili.com/video/BV13NWo6zE8B/?p=1'),
                         comments.video_key('看这个 BV13NWo6zE8B'))
        self.assertEqual(comments.platform_of('https://b23.tv/27ti8QK'), 'bili')
        self.assertEqual(comments.platform_of('https://example.com/a'), '')


class DriveTokenTest(unittest.TestCase):
    """谷歌云盘令牌：手机上以前是明文 JSON，现在和 B站登录一样加密；旧文件读出来就换成新格式"""

    def setUp(self):
        from app import secure_store
        self.ss = secure_store
        self.saved = (gdrive.TOKEN_PATH, gdrive.DIR, secure_store._backend)
        d = tempfile.mkdtemp(dir=_TMP)
        gdrive.DIR, gdrive.TOKEN_PATH = d, os.path.join(d, 'token.bin')
        # 假的 Keystore：按位取反，能看出来确实不是明文
        secure_store.set_backend(lambda b: bytes(x ^ 0xFF for x in b), lambda b: bytes(x ^ 0xFF for x in b))

    def tearDown(self):
        gdrive.TOKEN_PATH, gdrive.DIR, self.ss._backend = self.saved

    def _raw(self):
        with open(gdrive.TOKEN_PATH, 'rb') as f:
            return f.read()

    def test_old_plaintext_token_is_migrated(self):
        with open(gdrive.TOKEN_PATH, 'w', encoding='utf-8') as f:
            json.dump({'refresh_token': 'r-secret', 'email': 'a@b.c'}, f)
        self.assertEqual(gdrive.Auth._load_token(), ('r-secret', 'a@b.c'))
        raw = self._raw()
        self.assertTrue(raw.startswith(self.ss.MAGIC))
        self.assertNotIn(b'r-secret', raw)
        self.assertEqual(gdrive.Auth._load_token(), ('r-secret', 'a@b.c'))      # 新格式能读回来

    def test_new_token_is_encrypted_and_logout_removes_it(self):
        auth = gdrive.Auth.__new__(gdrive.Auth)
        auth._lock, auth._session = threading.Lock(), (lambda: None)
        auth.refresh_token, auth.email, auth._access, auth._expires = 'tok-2', 'x@y.z', None, 0
        auth._save_token()
        self.assertNotIn(b'tok-2', self._raw())
        self.assertEqual(gdrive.Auth._load_token(), ('tok-2', 'x@y.z'))
        auth.refresh_token = None                 # 不去谷歌那边撤销（离线）
        auth.logout()
        self.assertFalse(os.path.exists(gdrive.TOKEN_PATH))

    @unittest.skipUnless(os.name == 'nt', '旧的 Windows 令牌是 DPAPI 密文')
    def test_old_windows_dpapi_token_is_migrated(self):
        self.ss._backend = None
        with open(gdrive.TOKEN_PATH, 'wb') as f:
            f.write(self.ss.dpapi(json.dumps({'refresh_token': 'w-tok', 'email': ''}).encode(), True))
        self.assertEqual(gdrive.Auth._load_token(), ('w-tok', ''))
        self.assertTrue(self._raw().startswith(self.ss.MAGIC))
        self.assertEqual(gdrive.Auth._load_token(), ('w-tok', ''))


class PageWatchTest(unittest.TestCase):
    """手机版「从网页里找视频」的第二步：网页组件在后台打开网页，把看到的交给 page_sniff.from_browser"""
    M3U8 = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1280x720\nv720.m3u8\n'

    def setUp(self):
        self.asked = []

        def handle(h, n):
            self.asked.append((h.path, h.headers.get('Referer'), h.headers.get('User-Agent')))
            body = {'/m/a.m3u8?t=1': self.M3U8, '/m/v720.m3u8': '#EXTM3U\n#EXTINF:8.0,\na.ts\n#EXT-X-ENDLIST'}.get(h.path, '').encode()
            size = 9_000_000 if '/stream/' in h.path else 50_000 if '/ad' in h.path else len(body)
            h.send_response(200)
            h.send_header('Content-Type', 'video/mp4' if size != len(body) else 'application/vnd.apple.mpegurl')
            h.send_header('Content-Length', str(size))
            h.end_headers()
            if h.command == 'GET':
                h.wfile.write(body)
        self.srv = _Server(handle)
        self.addCleanup(self.srv.close)
        self.b = f'http://127.0.0.1:{self.srv.port}'

    def look(self, hits=(), html='', drm=False):
        return page_sniff.from_browser({'title': ' 第 1\n集 ', 'url': 'https://site.com/v/1', 'html': html, 'ua': 'UA-PHONE', 'drm': drm,
                                        'hits': [{'url': self.b + u, 'referer': r} for u, r in hits]}, 'https://site.com/short')

    def test_player_requests(self):
        title, found, drm = self.look([('/ads/1.mp4', ''), ('/m/a.m3u8?t=1', 'https://player.com/x?k=1'), ('/stream/123?sign=1', '')])
        self.assertEqual((title, drm), ('第 1 集', False))
        self.assertEqual([(r.kind, r.label, r.heights, r.small) for r in found], [('hls', 'HLS', [720], False), ('file', '视频', [], False)])      # 广告不要
        # 带着播放器那一页的来源去要（很多网站有防盗链）；没有的话用这个网页的
        self.assertEqual(found[0].headers, {'Referer': 'https://player.com/x?k=1', 'Origin': 'https://player.com', 'User-Agent': 'UA-PHONE'})
        self.assertEqual(found[1].headers['Referer'], 'https://site.com/v/1')
        self.assertIn(('/m/a.m3u8?t=1', 'https://player.com/x?k=1', 'UA-PHONE'), self.asked)
        self.assertEqual(found[0].page_url, 'https://site.com/v/1')

    def test_address_in_the_finished_page(self):
        """播放器没去请求，但是地址写在网页最后的样子里；请求过的不重复列"""
        _t, found, _d = self.look([('/stream/9.mp4', '')], f'<video src="{self.b}/stream/9.mp4?x=2"></video><source src="{self.b}/stream/8.mp4">')
        self.assertEqual([r.url for r in found], [f'{self.b}/stream/9.mp4', f'{self.b}/stream/8.mp4'])

    def test_encrypted(self):
        _t, found, drm = self.look([('/m/a.m3u8?t=1', '')], drm=True)
        self.assertTrue(drm and found[0].protected)
        self.assertEqual(self.look(drm=True)[1:], ([], True))

    def test_bridge_falls_back_to_the_page(self):
        """android_bridge._sniff_page：网页源码里没有，或者不让读，就打开网页看；都没有时说得出网页的标题、是不是加了密"""
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b
        ok = lambda found, title, opts: {'title': title, 'n': len(found)} if found else None
        for static in (mock.Mock(side_effect=page_sniff.SniffError('网页打不开（HTTP 403）')), mock.Mock(return_value=('源码标题', []))):
            # 说明是打印到手机日志里的；GitHub 上的 Windows 命令行印不出中文，会报错
            with mock.patch.object(page_sniff, 'sniff_static', static), mock.patch.object(b, '_first_video', ok), \
                    mock.patch.object(page_sniff, 'from_browser', lambda data, url, log: data), contextlib.redirect_stdout(io.StringIO()):
                with mock.patch.object(b, '_page_watch', lambda url: ('网页标题', ['r'], False)):
                    self.assertEqual(b._sniff_page('https://a.com/1', {}), ({'title': '网页标题', 'n': 1}, False, '网页标题'))
                with mock.patch.object(b, '_page_watch', lambda url: ('Just a moment...', [], False)):
                    self.assertEqual(b._sniff_page('https://a.com/1', {}), (None, False, 'Just a moment...'))
                with mock.patch.object(b, '_page_watch', lambda url: ('', [], True)):
                    self.assertEqual(b._sniff_page('https://a.com/1', {})[:2], (None, True))
                with mock.patch.object(b, '_page_watch', None):             # 系统没有网页组件
                    self.assertEqual(b._sniff_page('https://a.com/1', {})[:2], (None, False))


class SniffReadLimitTest(unittest.TestCase):
    """网页嗅探读内容有上限：服务器不理 Range、一直发几十 MB 时，读到上限就断开，不整个读进内存"""

    def _serve(self, ctype, total):
        sent = [0]

        def handle(h, n):
            h.send_response(200)
            h.send_header('Content-Type', ctype)
            h.send_header('Content-Length', str(total))
            h.end_headers()
            block = b'<p>' + b'x' * 65530 + b'\n'
            try:
                while sent[0] < total:
                    h.wfile.write(block)
                    sent[0] += len(block)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
        return _Server(handle), sent

    def test_huge_page_is_cut_at_limit(self):
        srv, sent = self._serve('text/html', 40 << 20)
        try:
            import requests
            r = page_sniff._fetch(requests.Session(), f'http://127.0.0.1:{srv.port}/big')
            text = page_sniff._text(r, 1 << 20)
            self.assertEqual(len(text.encode()), 1 << 20)
            threading.Event().wait(0.5)
            self.assertLess(sent[0], 20 << 20)           # 远没发完 40 MB 就被断开了
        finally:
            srv.close()

    def test_video_url_is_not_read_at_all(self):
        srv, sent = self._serve('video/mp4', 40 << 20)
        orig = page_sniff._session
        try:
            page_sniff._session = lambda: (__import__('requests').Session(), False)
            with self.assertRaises(page_sniff.SniffError):
                page_sniff.sniff_static(f'http://127.0.0.1:{srv.port}/v.mp4')
            threading.Event().wait(0.5)
            self.assertLess(sent[0], 20 << 20)
        finally:
            page_sniff._session = orig
            srv.close()

    def test_charset_from_meta(self):
        def handle(h, n):
            h.send_response(200)
            h.send_header('Content-Type', 'text/html')
            h.end_headers()
            h.wfile.write('<meta charset="gbk"><title>中文标题</title>'.encode('gbk'))
        srv = _Server(handle)
        try:
            import requests
            r = page_sniff._fetch(requests.Session(), f'http://127.0.0.1:{srv.port}/')
            self.assertIn('中文标题', page_sniff._text(r, 1 << 20))
        finally:
            srv.close()


class FriendlyErrorTest(unittest.TestCase):
    """解析报错 → 卡片上的中文提示"""

    def test_localized_windows_network_error_is_network_hint(self):
        # 中文 Windows 断网 / 代理不通时，系统报错里本身就有中文：不能当成提取器的中文提示原样显示
        raw = ("ERROR: [BiliBili] 1xx411c7mD: Unable to download webpage: ('Unable to connect to proxy', "
               "NewConnectionError(\"HTTPSConnection(host='127.0.0.1', port=9): Failed to establish a new connection: "
               "[WinError 10061] 由于目标计算机积极拒绝，无法连接。\")) (caused by ProxyError('x'))")
        self.assertTrue(core.friendly_error(Exception(raw))[0].startswith('网络连接失败'))
        raw = "ERROR: [youtube] abc: Unable to download API page: [Errno 11001] getaddrinfo 失败"
        self.assertTrue(core.friendly_error(Exception(raw))[0].startswith('网络连接失败'))

    def test_proxy_site_network_error_says_need_proxy(self):
        # 国内要代理的网站连不上：直接说要开代理（1-3）；国内网站照旧说「检查网络」；两种都以「网络连接失败」开头（解析时据此自动重试）
        raw = 'ERROR: [youtube] abc: Unable to download API page: <urlopen error [WinError 10060] timed out>'
        msg = core.friendly_error(Exception(raw), 'https://www.youtube.com/watch?v=abc')[0]
        self.assertEqual(msg, core.NEED_PROXY)
        self.assertTrue(msg.startswith('网络连接失败'))
        self.assertEqual(core.friendly_error(Exception(raw), 'https://m.youtube.com/shorts/x')[0], core.NEED_PROXY)
        raw = 'ERROR: [BiliBili] BV1: Unable to download webpage: <urlopen error timed out>'
        self.assertEqual(core.friendly_error(Exception(raw), 'https://www.bilibili.com/video/BV1xx')[0], core.NETWORK_FAIL)
        self.assertEqual(core.friendly_error(Exception(raw))[0], core.NETWORK_FAIL)        # 不给链接：和以前一样
        # 只是主机名里带了 x.com 字样的国内网站不能误判
        self.assertEqual(core.friendly_error(Exception(raw), 'https://box.com.cn/v')[0], core.NETWORK_FAIL)

    def test_x_sensitive_tweet_hint(self):
        for raw in ('ERROR: [twitter] 123: No video could be found in this tweet',
                    'ERROR: [twitter] 123: NSFW tweet requires authentication. Use --cookies-from-browser',
                    'ERROR: [twitter] 123: Video #1 is unavailable'):
            self.assertEqual(core.friendly_error(Exception(raw), 'https://x.com/a/status/123')[0], core.X_SENSITIVE)
        # X 连不上还是说要代理，不说敏感内容
        raw = 'ERROR: [twitter] 123: Unable to download JSON metadata: <urlopen error [Errno 11001] getaddrinfo failed>'
        self.assertEqual(core.friendly_error(Exception(raw), 'https://twitter.com/a/status/123')[0], core.NEED_PROXY)

    def test_extractor_chinese_message_is_used(self):
        raw = 'ERROR: [DouyinShare] 7311: 抖音未返回作品数据（可能已删除或设为私密）; please report this issue'
        self.assertEqual(core.friendly_error(Exception(raw))[0], '抖音未返回作品数据（可能已删除或设为私密）')
        raw = 'ERROR: [KuaishouShare] 没有找到视频地址'
        self.assertEqual(core.friendly_error(Exception(raw))[0], '没有找到视频地址')


def _login(state, who='', offline=False):
    """假的登录检查：不联网，直接说这个网站的登录是什么情况"""
    from app import login_check as lc
    return lambda key, settings, saved=False, log=None: lc.Login(key, lc.name_of(key), state, who, offline)


class ExplainTest(unittest.TestCase):
    """解析失败时：说清楚出了什么事、怎么办，给对的按钮；登录还有没有效要先问过再说"""
    IG = ('https://www.instagram.com/p/C0/', '[Instagram] C0: Check if this post is accessible in your browser without being logged-in. Use --cookies')

    @staticmethod
    def why(url, raw, state='none', who='', offline=False, phone=False):
        from app import explain
        msg, raw = core.friendly_error(Exception(raw), url)
        with mock.patch.object(explain, 'PHONE', phone):
            return explain.explain(url, core.parse_message(msg, raw), raw, None, check=_login(state, who, offline))

    def test_login_states(self):
        from app import explain as e
        for state, act, words in (('none', e.LOGIN, ('还没有在本软件里登录 Instagram', '浏览器、App 里登录过不算')), ('bad', e.AGAIN, ('它不认保存的登录了',)),
                                  ('saved', e.AGAIN, ('没法确认',)), ('ok', '', ('登录是有效的（@abc）', '不用重新登录'))):
            with self.subTest(state=state):
                w = self.why(*self.IG, state, '@abc' if state == 'ok' else '')
                self.assertEqual((w.act, w.site), (act, 'instagram.com'))
                for word in words:
                    self.assertIn(word, w.body)
        self.assertIn('没连上', self.why(*self.IG, 'saved', offline=True).body)

    def test_tweet_without_video(self):
        """X 只说「推文里没有视频」：可能是要登录的敏感内容，也可能本来就没有。登录着的别再叫人去登录"""
        from app import explain as e
        args = 'https://x.com/a/status/1', '[twitter] 1: No video could be found in this tweet'
        w = self.why(*args)
        self.assertEqual((w.head, w.act), ('这条推文里没有找到视频', e.LOGIN))
        self.assertIn('敏感内容', w.body)
        w = self.why(*args, 'ok', '@abc')
        self.assertEqual((w.head, w.act), ('这条推文里没有找到视频', ''))
        self.assertIn('显示可能含有敏感内容的媒体', w.body)
        self.assertEqual(self.why(*args, 'bad').head, 'X 的登录已经失效')

    def test_wrong_page(self):
        """复制的是首页、个人主页：说清楚要复制哪种链接，不去网页里瞎找，也不叫人重试"""
        from app import explain as e
        for url, kind in (('https://x.com/', 'home'), ('https://x.com/home', 'home'), ('https://twitter.com/elonmusk', 'user'), ('https://x.com/elonmusk/media', 'user'),
                          ('https://x.com/a/status/1', ''), ('https://x.com/i/status/1', ''), ('https://x.com/i/broadcasts/1abc', ''), ('https://www.douyin.com/', 'home'),
                          ('https://www.douyin.com/?recommend=1', 'home'), ('https://www.douyin.com/jingxuan?modal_id=123', ''), ('https://www.douyin.com/user/MS4?modal_id=7', ''),
                          ('https://www.douyin.com/user/MS4', 'user'), ('https://www.douyin.com/video/1', ''), ('https://v.douyin.com/abc/', ''),
                          ('https://www.instagram.com/instagram/', 'user'), ('https://www.instagram.com/p/C0/', ''), ('https://www.instagram.com/reel/C0/', ''),
                          ('https://www.xiaohongshu.com/explore', 'home'), ('https://www.xiaohongshu.com/explore/65f0', ''), ('https://www.bilibili.com/', 'home'),
                          ('https://space.bilibili.com/1', ''), ('https://www.bilibili.com/video/BV1', ''), ('https://weibo.com/u/1', 'user'), ('https://weibo.com/tv/show/1', ''),
                          ('https://www.youtube.com/', 'home'), ('https://www.youtube.com/@MrBeast', ''), ('https://www.tiktok.com/@tiktok', ''), ('https://abc.com/', '')):
            self.assertEqual(e.page_kind(url), kind, url)
        w = self.why('https://x.com/elonmusk', 'Unsupported URL: https://x.com/elonmusk')
        self.assertTrue(w.dead)
        self.assertIn('/status/', w.body)
        self.assertEqual(self.why('https://abc.com/v/1', 'Unsupported URL: https://abc.com/v/1').act, e.SNIFF)       # 别的网站照旧去网页里找
        self.assertTrue(self.why('https://www.instagram.com/instagram/', '[instagram:user] instagram: Unable to extract data; please report this issue on').dead)

    def test_wrong_page_is_not_parsed(self):
        """X 的个人主页里有时带着视频，通用解析器会随便抓一个出来，看着像解析成功：首页、个人主页不去解析，马上说复制错了。
        有专门解析器的（微博主页、YouTube 首页、B站 空间）照旧"""
        from app import config
        opts = core.base_options(config.Settings(), core._Logger())

        def offline(self, url, *a, **k):
            raise RuntimeError('联网了')
        with mock.patch.object(core.yt().YoutubeDL, 'extract_info', offline), mock.patch.object(core, 'folder_cookies', lambda: []):
            for url in ('https://x.com/NASA', 'https://x.com/', 'https://twitter.com/elonmusk/media', 'https://www.douyin.com/', 'https://www.douyin.com/user/MS4',
                        'https://www.kuaishou.com/profile/3x', 'https://www.xiaohongshu.com/explore', 'https://www.xiaohongshu.com/user/profile/65f0', 'https://www.bilibili.com/'):
                with self.assertRaisesRegex(Exception, 'Unsupported URL') as got:
                    core.extract(opts, url)
                self.assertTrue(self.why(url, str(got.exception)).dead, url)
            for url in ('https://x.com/a/status/1', 'https://weibo.com/u/2066652961', 'https://www.youtube.com/', 'https://space.bilibili.com/1', 'https://abc.com/'):
                with self.assertRaisesRegex(RuntimeError, '联网了'):
                    core.extract(opts, url)

    def test_hopeless_ones_say_so(self):
        for url, raw in (('https://www.iqiyi.com/v_1.html', "[iqiyi] Can't find any video; please report this issue on"),
                         ('https://open.spotify.com/track/4', '[DRM] The requested site is known to use DRM protection. It will NOT be supported.'),
                         ('https://abc.com/v/1', '[Abc] 1: This video is DRM protected')):
            w = self.why(url, raw)
            self.assertTrue(w.dead and not w.act and '不是软件坏了' in w.body, url)

    def test_every_failure_is_chinese(self):
        """没有现成说法的英文报错：也要有中文的一句话和「怎么办」，原话放在后面"""
        from app import explain as e
        for raw, head, act in (('[Foo] 1: Something odd happened', '没有解析出来', e.MAYBE), ("'NoneType' object is not subscriptable", '没有解析出来', e.MAYBE),
                               ('[twitch:vod] 1: Video 1 does not exist', '这个视频看不了', e.MAYBE), ('[Abc] 1: Unable to download webpage: HTTP Error 403: Forbidden', '网站不让访问（403）', e.MAYBE),
                               ('[x] 1: HTTP Error 404: Not Found', '没有找到这个页面（404）', ''), ('[x] 1: HTTP Error 429: Too Many Requests', '请求太频繁，网站暂时不让访问（429）', ''),
                               ('[x] 1: Unable to download JSON metadata: HTTP Error 412: Precondition Failed', '解析得太频繁，被网站拦下了（412）', ''),
                               ('[x] 1: Unable to download webpage: HTTP Error 503: Service Unavailable', '网站的服务器出错了', ''),
                               ('[x] 1: Unable to download webpage: HTTP Error 400: Bad Request', '网站不让访问', e.MAYBE)):
            w = self.why('https://abc.com/v/1', raw)
            self.assertEqual((w.head, w.act), (head, act), raw)
            self.assertTrue(w.body.endswith('。'), w.body)
            self.assertEqual(self.why('https://abc.com/v/1', raw, 'ok').act, '', raw)          # 登录着的不再提登录
            if act:
                w = self.why('https://abc.com/v/1', raw, 'bad')
                self.assertEqual((w.act, '登录也已经失效了' in w.body), (e.AGAIN, True), raw)
        self.assertIn('Something odd happened', self.why('https://abc.com/v/1', '[Foo] 1: Something odd happened').body)
        self.assertEqual(self.why('https://www.tiktok.com/@a/video/1', '[TikTok] 1: Your IP address is blocked from accessing this post').head, '网站不让当前的网络看这个视频')
        # 自己的提取器说的话已经很具体了：照原样，不换成笼统的
        self.assertEqual(self.why('https://www.douyin.com/video/1', '[DouyinShare] 1: 抖音未返回作品数据（可能已删除或设为私密）').head, '抖音未返回作品数据（可能已删除或设为私密）')

    def test_refused_is_not_offline(self):
        """yt-dlp 说「Unable to download …: HTTP Error 401」：服务器回了话，不是网络连接失败"""
        from app import explain as e
        raw = '[twitch:vod] 1: Unable to download JSON metadata: HTTP Error 401: Unauthorized (caused by <HTTPError 401: Unauthorized>)'
        w = self.why('https://www.twitch.tv/videos/1', raw)
        self.assertEqual((w.head, w.act, w.site), ('要登录 Twitch 才能看', e.LOGIN, 'twitch.tv'))
        self.assertTrue(core.worth_retry(*core.friendly_error(Exception('[x] 1: HTTP Error 503: Service Unavailable'))))
        self.assertTrue(core.worth_retry(*core.friendly_error(Exception('[x] 1: timed out'), 'https://x.com/a/status/1')))
        for text in (raw, '[x] 1: HTTP Error 404: Not Found', '[x] 1: No video could be found'):
            self.assertFalse(core.worth_retry(*core.friendly_error(Exception(text))), text)

    def test_unknown_site_refuses_us(self):
        """不认识的网站回 403：不直接报失败，先像浏览器那样打开网页找视频；找不到再说。弹出来的是人机验证就直说"""
        from app import explain as e
        url = 'https://abc.com/videos/1'
        for raw in ('[generic] Got HTTP Error 403 caused by Cloudflare anti-bot challenge; try again with  --extractor-args "generic:impersonate"',
                    '[generic] 1: Unable to download webpage: HTTP Error 503: Service Unavailable (caused by <HTTPError 503: Service Unavailable>)'):
            self.assertEqual(self.why(url, raw).act, e.SNIFF, raw)
        self.assertNotEqual(self.why(url, '[generic] 1: Unable to download webpage: HTTP Error 404: Not Found').act, e.SNIFF)
        self.assertNotEqual(self.why('https://www.tiktok.com/@a/video/1', '[TikTok] 1: HTTP Error 403: Forbidden').act, e.SNIFF)      # 有专门解析器的：不是这个问题
        msg, raw = core.friendly_error(Exception('[generic] 1: HTTP Error 403: Forbidden'), url)
        for phone in (False, True):
            with mock.patch.object(e, 'PHONE', phone):
                w = e.explain(url, msg, raw, None, check=_login('none'), looked=True)
                self.assertEqual((w.head, w.act, w.site, '电脑版' in w.body), ('网站不让访问（403）', e.MAYBE, 'abc.com', phone))
                for title in ('百度安全验证', '请稍候…', '請稍候...', 'Just a moment...', 'Attention Required! | Cloudflare', 'Verify you are human', 'Checking your browser'):
                    g = e.nothing_found(url, None, check=_login('none'), title=title)
                    self.assertEqual((g.head, g.act), ('这个网站要先做人机验证', e.MAYBE), title)
                    self.assertIn(title, g.body)
                for title in ('', '海边日落 免费视频', 'Are We There Yet? (2005)', '验证胶囊'):
                    self.assertEqual(e.nothing_found(url, None, check=_login('none'), title=title).head, '这个网页里没有找到视频', title)
        self.assertEqual(g.help, help_guide.FAIL)

    def test_channel_page(self):
        """YouTube 频道主页：视频、Shorts 各是一个列表，拆成一层才能在选集窗口里列出来（以前报「无法展开播放列表」）"""
        url = lambda i: {'_type': 'url', 'url': f'https://www.youtube.com/watch?v={i}', 'title': str(i)}
        info = {'_type': 'playlist', 'title': '频道', 'entries': [{'_type': 'playlist', 'entries': [url(1), url(2)]}, None, {'_type': 'playlist', 'entries': [url(3)]}, url(4)]}
        self.assertEqual([e['title'] for e in core.one_list(info)['entries']], ['1', '2', '3', '4'])
        self.assertEqual(len(core.collection.from_playlist(info)['entries']), 4)
        plain = {'_type': 'playlist', 'entries': [url(1)]}
        self.assertIs(core.one_list(plain), plain)
        self.assertEqual(core.one_list({'id': 'a'}), {'id': 'a'})
        one = {'extractor_key': 'HTML5MediaEmbed', 'title': '新闻标题 (1)'}              # 网页里只有一个视频
        self.assertEqual((core.one_list(one)['title'], core.platform_name(one)), ('新闻标题', '网页'))
        two = {'_type': 'playlist', 'extractor_key': 'Generic', 'entries': [dict(one, title='a (1)'), dict(one, title='a (2)')]}
        self.assertEqual([e['title'] for e in core.one_list(two)['entries']], ['a (1)', 'a (2)'])

    def test_network(self):
        from app import explain as e
        raw = '[youtube] a: Unable to download API page: timed out'
        w = self.why('https://www.youtube.com/watch?v=a', raw)
        self.assertEqual((w.head, w.act), ('连不上 YouTube', e.PROXY))
        w = self.why('https://www.youtube.com/watch?v=a', raw, phone=True)
        self.assertEqual(w.act, '')
        self.assertNotIn('代理', w.body)
        self.assertEqual(self.why('https://www.bilibili.com/video/BV1', '[BiliBili] 1: timed out').head, '网络连接失败')

    def test_phone_has_its_own_buttons(self):
        from app import explain as e
        yt = 'https://www.youtube.com/watch?v=a'
        self.assertEqual(self.why(yt, '[youtube] a: Sign in to confirm your age', phone=True).act, e.IMPORT)          # 谷歌不让在 App 里登录
        self.assertEqual(self.why(yt, "[youtube] a: Sign in to confirm you're not a bot", phone=True).act, e.IMPORT)
        self.assertEqual(self.why(yt, "[youtube] a: Sign in to confirm you're not a bot", 'ok').act, '')                # 登录着还被拦：换节点
        bili = 'https://www.bilibili.com/video/BV1', '[BiliBili] 1: This video is for premium members only'
        self.assertIn('扫码登录 B站', self.why(*bili).body)
        self.assertNotIn('扫码登录 B站', self.why(*bili, phone=True).body)
        for url, raw in (bili, self.IG, (yt, raw := '[youtube] a: timed out'), ('https://abc.com/v/1', '[x] HTTP Error 403: Forbidden')):
            for state in ('none', 'ok', 'bad', 'saved'):
                text = self.why(url, raw, state, phone=True).text
                for word in ('网络与登录', '系统代理', '代理设置', '代理插件', '内置浏览器'):
                    self.assertNotIn(word, text)

    def test_nothing_found_in_page(self):
        from app import explain as e
        f = lambda url, state, **k: e.nothing_found(url, None, check=_login(state), **k)
        self.assertEqual((f('https://abc.com/v/1', 'none').act, f('https://abc.com/v/1', 'bad').act, f('https://abc.com/v/1', 'ok').act), (e.MAYBE, e.AGAIN, ''))
        self.assertNotIn('登录', f('https://abc.com/v/1', 'ok').body)
        self.assertTrue(f('https://abc.com/v/1', 'none', drm=True).dead and f('https://v.qq.com/x/1', 'none').dead)
        self.assertIn('首页', f('https://abc.com/', 'none').head)


class BotCheckTest(unittest.TestCase):
    """YouTube 把当前网络当成机器人是碰运气的：自动再试两次，卡片上说一声；别的错、真的不行的不多试"""
    BOT = 'ERROR: [youtube] x: Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies for the authentication.'
    URL = 'https://www.youtube.com/watch?v=x'

    def setUp(self):
        self.now, self.said = 1000.0, []            # 假的钟：等的时候不用真的等

        def sleep(sec):
            self.now += sec
        for p in (mock.patch.object(core, '_bot_blocks', [0, 0.0]), mock.patch.object(core.time, 'sleep', sleep), mock.patch.object(core.time, 'monotonic', lambda: self.now)):
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def once(texts):
        """等的时候每半秒说一次同样的话：接连重复的只算一次"""
        return [t for i, t in enumerate(texts) if not i or t != texts[i - 1]]

    @staticmethod
    def results(*results):
        """依次给出 results 里的一个，字符串 = 报这个错。返回 (函数, 还没用掉的)"""
        left = list(results)

        def run(*_a):
            r = left.pop(0)
            if isinstance(r, str):
                raise RuntimeError(r)
            return r
        return run, left

    def go(self, *results, again=None):
        """返回 (结果, 一共试了几次)"""
        run, left = self.results(*results)
        try:
            got = core.past_bot_check(run, again or self.said.append)
        except RuntimeError as e:
            got = str(e)
        return got, len(results) - len(left)

    def test_tries_again(self):
        for results, want, waited in (([1], (1, 1), 0), ([self.BOT, 1], (1, 2), 2), ([self.BOT, self.BOT, 1], (1, 3), 6),
                                      ([self.BOT] * 4, (self.BOT, 3), 6)):
            t = self.now
            self.assertEqual((self.go(*results), self.now - t), (want, waited))
        self.assertEqual(self.once(self.said), ['YouTube 拦了一下，自动再试（2/3）…', 'YouTube 拦了一下，自动再试（3/3）…'] * 2)

    def test_only_this_error(self):
        for other in ('[youtube] x: Video unavailable', '[youtube] x: Sign in to confirm your age', 'timed out',
                      "[youtube] x: This content isn't available, try again later. The current session has been rate-limited by YouTube for up to an hour"):
            self.assertEqual(self.go(other, 1), (other, 1))
        self.assertEqual(self.go(self.BOT, '[youtube] x: Private video', 1), ('[youtube] x: Private video', 2))
        self.assertEqual(self.go(self.BOT, 1, again=lambda _t: False), (self.BOT, 1))           # 卡片移除了
        t = self.now
        self.assertEqual(self.go(self.BOT, 1, again=lambda _t: self.now < t + 1), (self.BOT, 1))         # 等到一半才移除的，也不再去试

    def test_hopeless(self):
        """接连被拦 8 次：后面的只试一次；歇一会儿（去换节点了）或者成功过一次，又照常多试"""
        for want in (3, 3, 2, 1, 1):
            self.assertEqual(self.go(*[self.BOT] * 4)[1], want)
        core._bot_blocks[1] -= core._BOT_FORGET
        self.assertEqual(self.go(self.BOT, 1), (1, 2))
        self.assertEqual(core._bot_blocks[0], 0)

    def parse(self, *results, logged_in=False, wanted=None):
        """返回 (解析成功没有, 失败的话, 卡片上说过什么, 重新读了几次 Cookie)"""
        run, _left = self.results(*results)
        ok, bad, said, fresh = [], [], [], []
        parser = core.Parser(core_settings, lambda *a: None)
        with mock.patch.object(core, '_extract', run), mock.patch.object(core, 'ensure_js_runtime'), \
                mock.patch.object(core, 'site_logged_in', lambda _u: logged_in), \
                mock.patch.object(core, 'site_cookies_fresh', lambda _u, _l=None, force=False: fresh.append(1) if force else None), \
                mock.patch.object(parser, '_make', lambda *a: types.SimpleNamespace(options=[1], info={})):
            parser.submit(self.URL, lambda *_a: ok.append(1), lambda _u, why, _raw: bad.append(why), probe=False,
                          on_status=lambda _u, text: said.append(text), wanted=wanted)
            parser.pool.shutdown()
        return bool(ok), bad, self.once(said), len(fresh)

    @needs('yt_dlp')
    def test_parser(self):
        info = {'id': 'x', 'title': 'x', 'extractor_key': 'Youtube'}
        said = ['YouTube 拦了一下，自动再试（2/3）…', 'YouTube 拦了一下，自动再试（3/3）…']
        self.assertEqual(self.parse(self.BOT, info), (True, [], said[:1], 0))
        self.assertEqual(self.parse(self.BOT, info, logged_in=True), (True, [], said[:1], 1))                  # 登录过的先换上新的 Cookie
        with mock.patch.object(core.explain.login_check, 'check', _login('none')), \
                mock.patch.object(core.explain, 'explain', lambda _u, msg, raw, *_a: (msg, raw)):
            ok, bad, texts, fresh = self.parse(self.BOT, self.BOT, self.BOT, info, logged_in=True)
        self.assertEqual((ok, len(bad), texts, fresh), (False, 1, said, 1))                                     # 一共就试三次，不会又从头来一遍
        core._bot_blocks[0] = 0
        seen = []

        def wanted():
            seen.append(1)
            return len(seen) == 1
        self.assertEqual(self.parse(self.BOT, info, wanted=wanted, logged_in=True), (False, [], [], 0))         # 卡片被移除了：什么都不再做

    @needs('yt_dlp')
    def test_download(self):
        """下载地址过期、重新解析时也会碰到：进度条那一行说一声；这时点了暂停就是「已暂停」，不是「失败」"""
        info = {'id': 'x', 'title': 'x', 'webpage_url': self.URL, 'extractor_key': 'Youtube', 'duration': 9,
                'formats': [{'format_id': '1', 'url': 'http://127.0.0.1:9/v', 'ext': 'mp4', 'protocol': 'https', 'vcodec': 'avc1', 'acodec': 'mp4a', 'height': 360}]}

        class Ydl:
            __enter__, __exit__ = lambda me: me, lambda me, *_a: False
            prepare_filename = staticmethod(lambda _i: os.path.join(_TMP, 'bot.mp4'))
            rounds = [core.yt().DownloadError('HTTP Error 403: Forbidden')]

            def process_ie_result(self, *_a, **_k):
                if self.rounds:
                    raise self.rounds.pop()
                return {'filepath': os.path.join(_TMP, 'bot.mp4')}

        for pause, want in ((False, (core.DONE, 2)), (True, (core.PAUSED, 1))):
            Ydl.rounds = [core.yt().DownloadError('HTTP Error 403: Forbidden')]
            opts = core.build_options(info)
            task = core.DownloadTask(core.ParsedVideo(url=self.URL, info=info, title='x', platform='YouTube', duration=9, uploader='', options=opts), opts[0], _TMP)
            said, tries = [], []

            def update(t):
                if t.retry and t.retry not in said:
                    said.append(t.retry)
                    t._stop = 'pause' if pause else None

            def extract(*_a):
                tries.append(1)
                if len(tries) == 1:
                    raise RuntimeError(self.BOT)
                return dict(info)
            m = core.DownloadManager(core_settings, update, lambda *a: None)
            with mock.patch.object(core, 'new_ydl', lambda *_a: Ydl()), mock.patch.object(core, '_extract', extract), mock.patch.object(core, 'ensure_js_runtime'), \
                    mock.patch.object(core, 'site_cookies_fresh'), mock.patch.object(core, 'pick_fast_urls', lambda *_a: []):
                m._download(task)
            self.assertEqual((task.status, len(tries)), want)
            self.assertEqual(said, ['YouTube 拦了一下，自动再试（2/3）…'])

    @needs('yt_dlp')
    def test_phone(self):
        """手机版：卡片上说一声，卡片移除了就不试了；下载地址过期、重新解析时点了取消也不试了"""
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b
        info = {'id': 'x', 'title': 'x', 'webpage_url': self.URL, 'formats': [{'format_id': '1'}]}
        for keep, want in ((True, ({'ok': 1}, 0)), (False, ('拦住了', 1))):
            run, left = self.results(self.BOT, info)
            said = []
            note = types.SimpleNamespace(show=lambda text, keep=keep: said.append(text) or keep)
            with mock.patch.object(b, '_core', core), mock.patch.object(b, '_plain_error', core.friendly_error), mock.patch.object(b, '_print'), \
                    mock.patch.object(core, '_extract', run), mock.patch.object(b, '_video_result', lambda *_a: {'ok': 1}), \
                    mock.patch.object(core.explain, 'explain', lambda *_a, **_k: core.explain.Why('拦住了')):
                r = json.loads(b.parse(self.URL, True, note))
            self.assertEqual((r.get('error', r), len(left), self.once(said)), (*want, ['YouTube 拦了一下，自动再试（2/3）…']))
        opt = types.SimpleNamespace(streams=[('1', 0)])
        for cancelled in (False, True):
            run, left = self.results(self.BOT, info)
            with mock.patch.object(b, '_core', core), mock.patch.object(core, '_extract', run), mock.patch.object(b, '_phone_options', lambda i: (i, [])), \
                    mock.patch.dict(b._infos, {'k': (info, [])}):
                new = b._refresh_info('k', opt, types.SimpleNamespace(is_cancelled=lambda c=cancelled: c))
            self.assertEqual((bool(new), len(left)), (not cancelled, int(cancelled)))

    @needs('yt_dlp')
    def test_comments(self):
        """抓评论也要先打开视频那一页：一样会碰到"""
        data = {'id': 'x', 'title': '视频', 'comment_count': 1,
                'comments': [{'id': 'c', 'author_id': 'a', 'author': '@a', 'text': '好', 'parent': 'root', 'like_count': 1, 'timestamp': 1}]}
        run, left = self.results(self.BOT, data)
        got = []

        class Ydl:
            __enter__, __exit__ = lambda me: me, lambda me, *_a: False
            extract_info = staticmethod(lambda *_a, **_k: run())
        with mock.patch.object(core, 'new_ydl', lambda opts: got.append(opts.pop('logger')) or Ydl()), mock.patch.object(core, 'ensure_js_runtime'):
            r = comments.Fetcher(comments.Options(), settings=core_settings())._yt_dlp(self.URL, 'x')
        self.assertEqual((r.comments[0]['text'], left, len(got)), ('好', [], 2))

    def test_words(self):
        from app import explain as e
        why = ExplainTest.why
        for raw, tried in ((self.BOT, True),
                           ("[youtube] x: Video unavailable. This content isn't available, try again later. The current session has been rate-limited by YouTube for up to an hour.", False),
                           ('[youtube] x: Video unavailable. YouTube is requiring a captcha challenge before playback', False)):
            for state, act in (('none', e.LOGIN), ('bad', e.AGAIN), ('ok', '')):
                w = why(self.URL, raw, state)
                self.assertEqual((w.head, w.act, '自动多试了几次' in w.body, w.help), ('YouTube 拦住了当前的网络', act, tried, help_guide.YT_BOT), raw)
                self.assertIn('换一个节点', w.body)


class LoginCheckTest(unittest.TestCase):
    """登录还有没有效：带着登录信息去问网站。没连上、说不准的不能说成「失效」"""

    class Net:
        def __init__(self, answers, cookies):
            self.answers, self.asked = answers, []
            self.jar = http.cookiejar.CookieJar()
            for domain, name in cookies:
                self.jar.set_cookie(http.cookiejar.Cookie(0, name, 'v', None, False, domain, True, True, '/', True, True, int(time.time()) + 9999, False, None, None, {}))

        def get(self, url, headers=None, data=None, size=0):
            self.asked.append((url, headers or {}))
            got = self.answers(url) if callable(self.answers) else self.answers
            if isinstance(got, Exception):
                raise got
            return (*got, url)[:3]

        def cookie(self, key, name):
            return 'v'

    def setUp(self):
        from app import login_check
        self.lc = login_check
        login_check.forget()
        self.addCleanup(login_check.forget)

    def ask(self, key, answers, cookies=None, **k):
        net = self.Net(answers, cookies if cookies is not None else [('.' + key, self.lc.SITES[key][2][0])])
        r = self.lc.check(key, None, net=net, **k)
        return r.state, r.who, r.offline

    def test_answers(self):
        for key, answer, want in (
                ('youtube.com', (200, '{"LOGGED_IN":true}'), ('ok', '')), ('youtube.com', (200, '{"LOGGED_IN": false}'), ('bad', '')), ('youtube.com', (200, '请同意条款'), ('saved', '')),
                ('x.com', (200, '{"users":[{"screen_name":"abc"}]}'), ('ok', '@abc')), ('x.com', (401, '{"errors":[{"code":32}]}'), ('bad', '')), ('x.com', (404, ''), ('saved', '')),
                ('tiktok.com', (200, '{"data":{"user_id_str":"1","username":"abc"},"message":"success"}'), ('ok', '@abc')),
                ('tiktok.com', (200, '{"data":{"name":"session_expired","error_code":13},"message":"error"}'), ('bad', '')), ('tiktok.com', (200, '<html>'), ('saved', '')),
                ('instagram.com', (200, '{"username":"a.b_c"}'), ('ok', '@a.b_c')), ('instagram.com', (200, '', 'https://www.instagram.com/'), ('bad', '')),
                ('instagram.com', (200, '', 'https://www.instagram.com/accounts/login/?next=x'), ('bad', '')), ('instagram.com', (200, '', 'https://www.instagram.com/challenge/'), ('saved', '')),
                ('vimeo.com', (200, '{"user":null,"jwt":"x"}'), ('bad', '')), ('vimeo.com', (200, '{"user":{"display_name":"小明"}}'), ('ok', '小明')), ('vimeo.com', (200, '{}'), ('saved', '')),
                ('facebook.com', (200, '"USER_ID":"0"'), ('bad', '')), ('facebook.com', (200, '"USER_ID":"123"'), ('ok', '')),
                ('twitch.tv', (200, '{"login":"abc"}'), ('ok', 'abc')), ('twitch.tv', (401, '{}'), ('bad', '')),
                ('weibo.com', (200, '{"data":{"login":false}}'), ('saved', '')), ('weibo.com', (200, '{"data":{"login":true}}'), ('ok', '')),
                ('xiaohongshu.com', (200, '"loggedIn":true'), ('ok', '')), ('xiaohongshu.com', (200, '', 'https://www.xiaohongshu.com/login?r=1'), ('bad', '')),
                ('tencent.com', (401, '{"error":{"code":"20000"}}'), ('bad', '')), ('tencent.com', (200, '{"code":0,"data":{}}'), ('ok', '')), ('tencent.com', (500, ''), ('saved', '')),
                ('reddit.com', (200, ''), ('saved', ''))):
            with self.subTest(key=key, answer=answer):
                self.lc.forget()
                self.assertEqual(self.ask(key, answer), (*want, False))

    def test_offline_is_not_expired(self):
        self.assertEqual(self.ask('x.com', OSError('timed out')), ('saved', '', True))
        self.assertEqual(self.ask('x.com', (200, '{"users":[{"screen_name":"abc"}]}')), ('ok', '@abc', False))       # 没连上的结果不留着

    def test_without_login_cookie(self):
        """有这个网站的 Cookie、可是没有登录的那一条：不用问网站。保存过登录信息的算失效（以前照样写「已登录」）"""
        boom = AssertionError('不该去问')
        self.assertEqual(self.ask('vimeo.com', boom, []), ('none', '', False))
        self.assertEqual(self.ask('vimeo.com', boom, [('.vimeo.com', 'vuid')]), ('none', '', False))
        self.assertEqual(self.ask('vimeo.com', boom, [('.vimeo.com', 'vuid')], saved=True), ('bad', '', False))
        self.assertEqual(self.ask('abc.com', boom, [('.abc.com', 'sid')]), ('saved', '', False))               # 不认得的网站：有 Cookie，说不准
        self.assertEqual(self.ask('abc.com', boom, []), ('none', '', False))

    def test_asked_once(self):
        """一批链接一起失败时只问一次；换了登录、点「重新检查」才再问"""
        asked = []

        def answer(url):
            asked.append(url)
            return 200, '{"users":[{"screen_name":"abc"}]}'
        for _ in range(3):
            self.ask('x.com', answer)
        self.assertEqual(len(asked), 1)
        self.ask('x.com', answer, force=True)
        self.ask('x.com', answer, [('.x.com', 'auth_token'), ('.twitter.com', 'auth_token')])
        self.assertEqual(len(asked), 2)
        net = self.Net(answer, [('.x.com', 'auth_token')])
        next(iter(net.jar)).value = '换了一个账号'
        self.lc.check('x.com', None, net=net)
        self.assertEqual(len(asked), 3)

    def test_dead_login_does_not_block_public_posts(self):
        """X 收到失效的登录，连公开的推文也不给看（Could not authenticate you）：不带登录再试一次；
        登录还有效、没登录过、没连上网的不多试。网站自己在回应里把登录那条 Cookie 删了，也算失效"""
        cookie = lambda name, domain: http.cookiejar.Cookie(0, name, 'v', None, False, domain, True, True, '/', True, True, int(time.time()) + 9999, False, None, None, {})

        def go(url, error, state, login=True, dropped=False, second=None):
            calls, asked = [], []

            class Ydl:
                urlopen, params = None, {}

                def __init__(self, opts):
                    self.cookiejar = http.cookiejar.CookieJar()
                    for d, n in (('.x.com', 'auth_token'), ('.twitter.com', 'auth_token'), ('.x.com', 'guest_id'), ('.twitch.tv', 'auth-token'), ('.bilibili.com', 'buvid3')):
                        if login or n in ('guest_id', 'buvid3'):
                            self.cookiejar.set_cookie(cookie(n, d))

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    pass

                def sanitize_info(self, info):
                    return info

                def extract_info(self, u, download):
                    have = sorted(f'{c.domain} {c.name}' for c in self.cookiejar)
                    calls.append(have)
                    if len(calls) > 1 and not second:
                        return {'id': 'ok'}
                    if dropped:
                        self.cookiejar.clear()
                    raise RuntimeError(second if len(calls) > 1 else error)

            def ask(net):
                asked.append(1)
                return state
            fake = type('M', (), {'YoutubeDL': staticmethod(lambda o, auto_init=False: Ydl(o)), 'extractors': type('E', (), {'register': staticmethod(lambda y: None)})})
            self.lc.forget()
            with mock.patch.object(core, 'yt', lambda: fake), mock.patch.object(core, 'folder_cookies', lambda: []), \
                    mock.patch.dict(self.lc._ASK, {'x.com': ask, 'twitch.tv': ask}):
                try:
                    r = core.extract({}, url, log=lambda *a: None)
                except RuntimeError as e:
                    r = str(e)
            return r, calls, len(asked)

        x, denied = 'https://x.com/a/status/1', '[twitter] 1: Error(s) while querying API: Could not authenticate you; please report this issue on'
        r, calls, asked = go(x, denied, 'saved')
        self.assertEqual((r, asked), ({'id': 'ok'}, 0))                                              # X 已经明说了：不用再问
        self.assertEqual(calls[1], ['.bilibili.com buvid3', '.twitch.tv auth-token'])                # 只去掉 X 的，别的网站照旧
        self.assertEqual(go('https://www.twitch.tv/videos/1', 'HTTP Error 401: Unauthorized', 'bad')[::2], ({'id': 'ok'}, 1))
        self.assertEqual(go(x, 'Something odd', 'ok')[0], 'Something odd')                           # 登录还有效：就是别的原因
        self.assertEqual(go(x, 'Something odd', 'saved')[0], 'Something odd')                        # 说不准
        self.assertEqual(go(x, 'Something odd', 'saved', dropped=True)[0], {'id': 'ok'})             # 网站自己删掉了登录
        r, calls, asked = go(x, 'Something odd', 'bad', login=False)
        self.assertEqual((r, len(calls), asked), ('Something odd', 1, 0))
        r, calls, asked = go(x, '[twitter] 1: timed out', 'bad')
        self.assertEqual((len(calls), asked), (1, 0))                                                # 没连上网：不用问，也不多试
        r, calls, asked = go('https://www.twitch.tv/videos/1', '[twitch:vod] 1: Unable to download JSON metadata: HTTP Error 401: Unauthorized (caused by <HTTPError 401>)', 'bad')
        self.assertEqual((r, len(calls), asked), ({'id': 'ok'}, 2, 1))                               # 「Unable to download」后面写着 401：不是网络问题
        self.assertEqual(go(x, denied, 'bad', second='[twitter] 1: No video could be found in this tweet')[0], '[twitter] 1: No video could be found in this tweet')

    def test_which_site(self):
        for url, key in (('https://t.co/abc', 'x.com'), ('https://twitter.com/a/status/1', 'x.com'), ('https://youtu.be/a', 'youtube.com'), ('https://b23.tv/a', 'bilibili.com'),
                         ('https://xhslink.com/a', 'xiaohongshu.com'), ('https://xhslink.cn/o/a', 'xiaohongshu.com'), ('https://weixin.qq.com/sph/A', 'tencent.com'), ('https://www.google.com/', 'google.com'),
                         ('https://box.com.cn/v', 'box.com.cn'), ('https://a.b.co.uk/v', 'b.co.uk'), ('', ''), ('不是网址', '')):
            self.assertEqual(self.lc.key_of(url), key, url)

    def test_same_table_everywhere(self):
        """电脑版的登录页、手机版 Kotlin 里的网站，认「已登录」用的 Cookie 要和 login_check.SITES 一致"""
        from app import site_login
        for s in site_login.SITES:
            self.assertEqual((s.name, s.domains, s.names), self.lc.SITES[s.key])
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'android', 'app', 'src', 'main', 'java', 'com', 'videodl', 'app', 'SiteLoginActivity.kt'), encoding='utf-8') as f:
            found = re.findall(r'LoginSite\("([\w.]+)", "([^"]+)", "[^"]+", listOf\(([^)]*)\), listOf\(([^)]*)\)', f.read())
        self.assertGreaterEqual(len(found), 5)
        for key, name, domains, names in found:
            self.assertEqual((name, tuple(re.findall(r'"([^"]+)"', domains)), tuple(re.findall(r'"([^"]+)"', names))), self.lc.SITES[key])


class DownloadRetryTest(unittest.TestCase):
    """下载断了不要立刻连试 10 次就放弃（电脑刚睡醒、网络还没连上时一两秒就试完了）：重试之间要等一会儿"""

    def test_sleep_grows_and_is_capped(self):
        self.assertEqual([core._retry_sleep(n) for n in range(7)], [1, 2, 4, 8, 10, 10, 10])

    @needs('yt_dlp')
    def test_broken_download_sleeps_then_resumes(self):
        data = os.urandom(200_000)

        def handle(h, n):
            rng = h.headers.get('Range')
            start = int(rng.split('=')[1].split('-')[0]) if rng else 0
            h.send_response(206 if start else 200)
            if start:
                h.send_header('Content-Range', f'bytes {start}-{len(data) - 1}/{len(data)}')
            h.send_header('Content-Length', str(len(data) - start))
            h.send_header('Accept-Ranges', 'bytes')
            h.end_headers()
            h.wfile.write(data[start:start + 80_000] if n == 1 else data[start:])   # 第一次只给一部分就断开
        srv = _Server(handle)
        slept = []
        out = tempfile.mkdtemp(dir=_TMP)
        try:
            class S:
                proxy, cookie_mode, cookie_browser, cookie_file = '', 'none', '', ''
            opts = core.base_options(S(), core._Logger())
            real = opts['retry_sleep_functions']['http']
            opts['retry_sleep_functions'] = {'http': lambda n: (slept.append(n), real(n) * 0.05)[1]}
            opts.update(outtmpl={'default': os.path.join(out, '%(id)s.%(ext)s')}, noprogress=True)
            with core.new_ydl(opts) as ydl:
                ydl.process_ie_result({'id': 'f', 'title': 'f', 'ext': 'bin', 'extractor': 'test', 'extractor_key': 'Test',
                                       'webpage_url': 'http://x', 'url': f'http://127.0.0.1:{srv.port}/f.bin'}, download=True)
            with open(os.path.join(out, 'f.bin'), 'rb') as f:
                self.assertEqual(f.read(), data)
            self.assertTrue(slept, '断线后没有按设置等待再重试')
        finally:
            srv.close()


class ProgressTest(unittest.TestCase):
    """HLS / DASH 的总大小是边下边估的，忽大忽小：进度条不往回退；从头重下时照实写"""
    def test_estimate_goes_up_and_down(self):
        task = types.SimpleNamespace(option=types.SimpleNamespace(streams=[('v', 0)], size=0), _stream_progress={}, section=None, live=False,
                                     stage='', progress=0.0, downloaded=0, total=0)

        def at(done, total):
            task._stream_progress['v'] = (done, total)
            core.DownloadManager._recalc(task)
            return round(task.progress, 3), task.downloaded, task.total
        self.assertEqual(at(310, 470), (0.66, 310, 470))
        self.assertEqual(at(330, 508), (0.66, 330, 508))            # 算出来是 0.65：停在原来的地方，大小照实写
        self.assertEqual(at(360, 500), (0.72, 360, 500))
        self.assertEqual(at(500, 500), (1.0, 500, 500))
        self.assertEqual(at(10, 500), (0.02, 10, 500))              # 从头重下


class PortableZipTest(unittest.TestCase):
    """免安装版 zip：程序文件夹里有个人数据（设置、登录、历史、日志……）就不生成"""

    def test_personal_files_are_found(self):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import make_portable_zip as mpz
        d = tempfile.mkdtemp(dir=_TMP)
        for rel in ('LinkDownloader.exe', '_internal/app/fonts/OFL.txt', '_internal/certifi/cacert.pem', 'ffmpeg/ffmpeg.exe'):
            os.makedirs(os.path.dirname(os.path.join(d, rel)) or d, exist_ok=True)
            open(os.path.join(d, rel), 'wb').close()
        self.assertEqual(mpz.find_personal(d), [])
        for rel in ('config.json', 'history.db', 'cookies/x.txt', 'logs/app.log'):
            os.makedirs(os.path.dirname(os.path.join(d, rel)) or d, exist_ok=True)
            open(os.path.join(d, rel), 'wb').close()
        found = {h.rstrip('\\/') for h in mpz.find_personal(d)}
        self.assertEqual(found, {'config.json', 'history.db', 'cookies', 'logs'})


class CodecPreferenceTest(unittest.TestCase):
    """同一清晰度有几种编码时选哪个：兼容 / 体积 / 画质 / 指定编码，电脑版和手机版一致（2-8）"""

    @staticmethod
    def info():
        def v(fid, codec, h, tbr, proto='https'):
            return {'format_id': fid, 'url': 'https://x/' + fid, 'ext': 'mp4', 'vcodec': codec, 'acodec': 'none',
                    'width': h * 16 // 9, 'height': h, 'tbr': tbr, 'protocol': proto}

        def a(fid, codec, ext, abr):
            return {'format_id': fid, 'url': 'https://x/' + fid, 'ext': ext, 'vcodec': 'none', 'acodec': codec, 'abr': abr,
                    'protocol': 'https'}
        return {'id': '1', 'duration': 100, 'formats': [
            a('m4a', 'mp4a.40.2', 'm4a', 129), a('opus', 'opus', 'webm', 140),
            v('h720', 'avc1.64', 720, 2000), v('v720', 'vp09.00', 720, 1500),
            v('h1080', 'avc1.64', 1080, 4000), v('v1080', 'vp09.00', 1080, 2500), v('a1080', 'av01.0', 1080, 1800),
            v('hls1080', 'avc1.64', 1080, 4300, 'm3u8_native'),          # 和 h1080 是同一个版本，列表里写的码率高一点
            v('premium', 'vp09.00', 1080, 6000, 'm3u8_native'),          # YouTube 的「1080p 高码率版」只有 HLS
            v('v2160', 'vp09.00', 2160, 18000), v('a2160', 'av01.0', 2160, 12000)]}

    def picks(self, options):
        return [o.streams[0][0] for o in options if o.kind == 'video']

    def test_desktop(self):
        info = self.info()
        for pref, want in {'compat': ['v2160', 'h1080', 'h720'],
                           'quality': ['a2160', 'a1080', 'v720'],
                           'best': ['v2160', 'premium', 'h720'],
                           'h264': ['v2160', 'h1080', 'h720'],           # 4K 没有 H.264：按兼容优先选
                           'h265': ['v2160', 'h1080', 'h720'],           # 这个视频没有 H.265
                           'av1': ['a2160', 'a1080', 'h720'],
                           'vp9': ['v2160', 'v1080', 'v720']}.items():
            self.assertEqual(self.picks(core.build_options(info, pref)), want, pref)
        # 没有高码率版时，画质优先不会为了虚高一点的码率去选 HLS
        info['formats'] = [f for f in info['formats'] if f['format_id'] != 'premium']
        self.assertEqual(self.picks(core.build_options(info, 'best')), ['v2160', 'h1080', 'h720'])
        # 有的格式不知道码率：没法比，直链优先
        next(f for f in info['formats'] if f['format_id'] == 'h1080')['tbr'] = None
        self.assertEqual(self.picks(core.build_options(info, 'best'))[1], 'v1080')

    def test_every_setting_is_known(self):
        from app.config import CODEC_PREFERENCES
        self.assertEqual(set(CODEC_PREFERENCES), set(core.CODEC_PREFS))

    def test_phone(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b

        class Caps:                             # 安卓 14 以上的手机：AV1 能装进 MP4，VP9 只能存成 WebM
            @staticmethod
            def container_for(codec, w, h, fps, hdr):
                return {'av1': 'mp4', 'vp9': 'webm'}[codec]

        saved = (b._core, b._media_caps, b._codec_pref)
        b._core, b._media_caps = core, Caps
        try:
            for pref, want in {'compat': ['a2160', 'v2160', 'h1080', 'h720'],
                               'quality': ['a2160', 'v2160', 'a1080', 'v720', 'h720'],
                               'best': ['v2160', 'a2160', 'premium', 'h1080', 'h720'],
                               'av1': ['a2160', 'v2160', 'a1080', 'h720'],
                               'vp9': ['v2160', 'a2160', 'v1080', 'h1080', 'v720', 'h720'],
                               '不认识的': ['a2160', 'v2160', 'h1080', 'h720']}.items():
                b.set_codec_pref(pref)
                options = b._phone_options(self.info())[1]
                self.assertEqual(self.picks(options), want, pref)
                for o in options:                   # VP9 配 Opus 存成 WebM，其余配 AAC
                    if o.kind == 'video':
                        self.assertEqual(o.streams[1][0], 'opus' if 'VP9' in o.label else 'm4a', o.label)
        finally:
            b._core, b._media_caps, b._codec_pref = saved


@needs('yt_dlp')
class XGifTest(unittest.TestCase):
    """X 的动图（2-10）：默认存成 GIF；普通视频不能出现任何 GIF 选项；修好让安卓不认文件的那处错误"""

    @staticmethod
    def tweet(url):
        return {'id': '1', 'title': '标题', 'extractor_key': 'Twitter', 'formats': [{'format_id': 'http', 'url': url, 'ext': 'mp4', 'protocol': 'https'}],
                'thumbnails': [{'id': 'small', 'width': 100, 'height': 80}, {'id': 'orig', 'width': 498, 'height': 280}]}

    class _IE:
        asked = []

        def _request_webpage(self, req, *_a, **_k):
            self.asked.append((req.method, req.url))
            return type('R', (), {'headers': {'Content-Length': '34790'}})()

    def test_only_gifs_are_marked(self):
        from app import extractors
        gif = self.tweet('https://video.twimg.com/tweet_video/AbC.mp4')
        video = self.tweet('https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/720x1280/x.mp4')
        photos = {'id': '1', 'vd_gallery': [{}], 'formats': [{'url': 'https://pbs.twimg.com/media/x.jpg', 'ext': 'jpg'}]}
        r = extractors._mark_tweet_gifs(self._IE(), {'_type': 'playlist', 'entries': iter([gif, video, photos])}, '1')
        self.assertEqual([bool(e.get('vd_gif')) for e in r['entries']], [True, False, False])
        self.assertEqual(self._IE.asked, [('HEAD', 'https://video.twimg.com/tweet_video/AbC.mp4')])     # 只有动图多问一次大小
        o = core.build_options(gif)
        self.assertEqual([(x.kind, x.convert, x.limit) for x in o], [('image', 'gif', 1_000_000), ('image', 'gif', 0), ('video', '', 0)])
        self.assertIn('498×280 · 34 KB', o[2].label)
        self.assertEqual(core.short_summary(gif, o), 'GIF 动图')
        o = core.build_options(video)
        self.assertFalse([x.label for x in o if 'GIF' in x.label or x.convert == 'gif'])

    def test_phone_options(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b
        from app import extractors
        gif = extractors._mark_tweet_gifs(self._IE(), self.tweet('https://video.twimg.com/tweet_video/AbC.mp4'), '1')
        saved, b._core = b._core, core
        try:
            self.assertEqual([o.convert for o in b._phone_options(gif)[1]], ['gif', 'gif', ''])
        finally:
            b._core = saved

    def test_fix_ctts(self):
        from app import extractors
        ff = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'ffmpeg', 'ffmpeg.exe')
        if not os.path.isfile(ff):
            self.skipTest('没有 ffmpeg')
        path = os.path.join(_TMP, 'x.mp4')
        subprocess.run([ff, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=10:duration=2', '-pix_fmt', 'yuv420p',
                        '-c:v', 'libx264', '-bf', '2', path], check=True)
        with open(path, 'rb') as f:
            good = f.read()
        i = good.index(b'ctts') + 4
        self.assertEqual(good[i:i + 4], b'\0\0\0\0')
        self.assertEqual(extractors.fix_mp4_ctts(path), 0)          # 没毛病的文件不动
        with open(path, 'wb') as f:
            f.write(good[:i] + b'\0\0\0\1' + good[i + 4:])
        self.assertEqual(extractors.fix_mp4_ctts(path), 1)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), good)                         # 改回来以后和原来一个字节都不差
        neg = good[:i] + b'\0\0\0\1' + good[i + 4:i + 12] + b'\xff\xff\xff\xf6' + good[i + 16:]     # 有负的偏移：必须是版本 1
        with open(path, 'wb') as f:
            f.write(neg)
        extractors.fix_mp4_ctts(path)
        with open(path, 'rb') as f:
            self.assertEqual(f.read()[i:i + 4], b'\1\0\0\0')
        with open(path, 'wb') as f:                                  # 不是 MP4：不动、不报错
            f.write(b'<html>not found</html>')
        self.assertEqual(extractors.fix_mp4_ctts(path), 0)

    def test_make_gif(self):
        from app import gif, proc_job
        ff = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'ffmpeg', 'ffmpeg.exe')
        if not os.path.isfile(ff):
            self.skipTest('没有 ffmpeg')
        src, dst = os.path.join(_TMP, 'g.mp4'), os.path.join(_TMP, 'g.gif')
        subprocess.run([ff, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'mandelbrot=size=320x240:rate=24', '-t', '2', '-pix_fmt', 'yuv420p', src],
                       check=True)
        w, h, size, text = gif.make(ff, src, dst, 0)
        self.assertEqual((w, h, size, text), (320, 240, os.path.getsize(dst), ''))
        self.assertGreater(size, 1_000_000)
        w, h, small, text = gif.make(ff, src, dst, 300_000)
        self.assertLessEqual(small, 300_000)
        self.assertEqual(small, os.path.getsize(dst))
        self.assertIn(f'从 320×240 缩小到 {w}×{h}', text)
        self.assertIn('ChatGPT', text)
        self.assertEqual(gif.note(498, 280, 10, 480, 270, 10), '')   # 没差多少就不提醒
        with self.assertRaises(InterruptedError):                    # 中途点取消：马上停（用一条自己不会结束的命令来试）
            proc_job.run_ffmpeg([ff, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=320x240:rate=24', '-f', 'null', '-'], _TMP, lambda: True)


class SeparateHlsAudioTest(unittest.TestCase):
    """HLS 把声音单独放、又没写编码：要和画面合并，不能下出没有声音的视频"""

    INFO = {'id': '1', 'title': 't', 'duration': 60, 'extractor_key': 'Generic', 'formats': [
        {'format_id': 'aud1', 'url': 'a1', 'ext': 'mp4', 'protocol': 'm3u8_native', 'vcodec': 'none', 'acodec': None, 'language': 'en'},
        {'format_id': 'aud2', 'url': 'a2', 'ext': 'mp4', 'protocol': 'm3u8_native', 'vcodec': 'none', 'acodec': None, 'language': 'en'},
        {'format_id': 'v720', 'url': 'v', 'ext': 'mp4', 'protocol': 'm3u8_native', 'vcodec': 'avc1.64001f', 'acodec': 'none', 'width': 1280, 'height': 720, 'tbr': 2000},
    ]}

    def test_merge(self):
        o = core.build_options(self.INFO)
        self.assertEqual(o[0].format, 'v720+aud2')
        self.assertNotIn('无音轨', o[0].label)
        self.assertEqual([x.label for x in o[1:]], ['仅音频 · 原始音轨 · MP4 · 约 938 KB', '仅音频 · 转为 MP3'])
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b
        saved, b._core = b._core, core
        try:
            self.assertEqual([len(x.streams) for x in b._phone_options(self.INFO)[1]], [2, 1])
        finally:
            b._core = saved

    def test_later_is_better_without_rate(self):
        """YouTube 的 233（低）、234（高）都没写码率：选后面的"""
        fs = [dict(f) for f in self.INFO['formats']]
        fs[0]['format_id'], fs[1]['format_id'] = '233', '234'
        self.assertEqual(core.build_options({**self.INFO, 'formats': fs})[0].format, 'v720+234')
        # 有写明编码和码率的 AAC 时还是选它
        fs.insert(2, {'format_id': '140', 'url': 'a', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'abr': 129, 'language': 'en'})
        self.assertEqual(core.build_options({**self.INFO, 'formats': fs})[0].format, 'v720+140')

    @needs('yt_dlp')
    def test_codec_from_master(self):
        """苹果的例子：aud1 是 AAC、aud2 是 AC-3、aud3 是 E-AC-3，yt-dlp 都没写编码"""
        master = '\n'.join(['#EXTM3U', *(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud{i}",NAME="English",DEFAULT=YES,URI="a{i}/prog.m3u8"' for i in (1, 2, 3)),
                            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="sub1",NAME="English",URI="s1/prog.m3u8"',
                            '#EXT-X-STREAM-INF:BANDWIDTH=2,CODECS="avc1.640020,mp4a.40.2",RESOLUTION=960x540,AUDIO="aud1",SUBTITLES="sub1"', 'v5/prog.m3u8',
                            '#EXT-X-STREAM-INF:BANDWIDTH=2,CODECS="avc1.640020,ac-3",RESOLUTION=960x540,AUDIO="aud2"', 'v5/prog.m3u8',
                            '#EXT-X-STREAM-INF:BANDWIDTH=2,CODECS="avc1.640020,ec-3",RESOLUTION=960x540,AUDIO="aud3"', 'v5/prog.m3u8'])
        asked = []

        class Ydl:
            def urlopen(self, req):
                asked.append(req.url)
                return types.SimpleNamespace(url='https://cdn.x/m/master.m3u8', read=lambda: master.encode())       # 跳转过：按跳转后的地址拼

            def write_debug(self, msg):
                raise AssertionError(msg)

        def info():
            return {'formats': [*({'format_id': f'aud{i}', 'vcodec': 'none', 'acodec': None, 'ext': 'mp4', 'protocol': 'm3u8_native',
                                   'url': f'https://cdn.x/m/a{i}/prog.m3u8', 'manifest_url': 'https://x/master.m3u8'} for i in (1, 3, 2)),
                                {'format_id': 'v', 'vcodec': 'avc1', 'acodec': 'none', 'ext': 'mp4', 'protocol': 'm3u8_native', 'height': 540, 'width': 960,
                                 'url': 'https://cdn.x/m/v5/prog.m3u8'}], 'duration': 10}
        got = core.name_hls_audio(Ydl(), info())
        self.assertEqual({f['format_id']: f['acodec'] for f in got['formats'][:3]}, {'aud1': 'mp4a.40.2', 'aud2': 'ac-3', 'aud3': 'ec-3'})
        self.assertEqual((core.build_options(got)[0].format, asked), ('v+aud1', ['https://x/master.m3u8']))
        known = info()
        known['formats'].append({'format_id': '140', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'ext': 'm4a', 'url': 'u'})
        core.name_hls_audio(Ydl(), known)
        core.name_hls_audio(Ydl(), {'formats': [{'format_id': 'h', 'vcodec': 'avc1', 'acodec': 'mp4a', 'ext': 'mp4', 'url': 'u'}]})
        core.name_hls_audio(Ydl(), {'_type': 'playlist', 'entries': []})
        self.assertEqual(len(asked), 1)                 # 有写明编码的声音、或者没有单独的声音：不多读

    def test_strip_id3(self):
        from app import fragfix
        tag = b'ID3\x03\x00\x00\x00\x00\x00\x0fPRIV\x00\x00\x00\x05\x00\x00owner'
        self.assertEqual(len(tag), 25)
        aac = [b'\xff\xf1' + bytes([i]) * 500 + b'ID3 not a tag' + b'x' * 30 for i in range(3)]
        path = os.path.join(_TMP, 'packed.aac')
        with open(path, 'wb') as f:
            f.write(b''.join(tag + a for a in aac) + tag)
        self.assertEqual(fragfix.strip_id3(path), 4)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), b''.join(aac))
        self.assertEqual(fragfix.strip_id3(path), 0)            # 没有标签的不动
        self.assertFalse(os.path.exists(path + '.noid3'))
        with open(path, 'wb') as f:
            f.write(tag + b'not audio')                         # 后面不是声音：不动
        self.assertEqual(fragfix.strip_id3(path), 0)

    def test_storyboards_are_not_audio(self):
        self.assertFalse(core._is_audio({'vcodec': 'none', 'acodec': 'none', 'ext': 'mhtml'}))
        self.assertFalse(core._is_audio({'vcodec': 'none', 'ext': 'jpg'}))
        self.assertTrue(core._is_audio({'vcodec': 'none', 'acodec': 'opus', 'ext': 'webm'}))


class HlsSubsTest(unittest.TestCase):
    """片头和正片拼在一起的 HLS 字幕（TED）：时间要加上片头的长度，第一句不能和占位的空字幕粘在一起"""

    LIST = '\n'.join(['#EXTM3U', '#EXT-X-VERSION:4', '#EXT-X-PLAYLIST-TYPE:VOD', '#EXTINF:3.5040,', 'en.vtt?segment=-2', '#EXT-X-DISCONTINUITY',
                      '#EXTINF:30.0,', 'en.vtt?segment=0', '#EXTINF:30.0,', 'en.vtt?segment=1', '#EXT-X-ENDLIST'])
    SEGS = {'en.vtt?segment=-2': 'WEBVTT\n\n00:00:00.000 --> 00:00:00.001\n\xa0',
            'en.vtt?segment=0': 'WEBVTT\n\n00:00:02.103 --> 00:00:04.678\nGood <c.x>morning</c>.\nHow &amp; <i>are</i> you?\n\n'
                                '00:29.000 --> 00:31.500 align:start\nacross',
            'en.vtt?segment=1': 'WEBVTT\r\n\r\n00:29.000 --> 00:31.500 align:start\r\nacross\r\n\r\n00:00:40.000 --> 00:00:41.000\r\nend\r\n'}

    def test_join(self):
        text = core._hls_srt(self.LIST, self.SEGS.__getitem__, True)
        self.assertEqual(text, '1\n00:00:05,607 --> 00:00:08,182\nGood morning.\nHow & <i>are</i> you?\n\n'
                               '2\n00:00:32,504 --> 00:00:35,004\nacross\n\n3\n00:00:43,504 --> 00:00:44,504\nend\n\n')
        self.assertIn('1\n00:00:02,103 --> 00:00:04,678\n', core._hls_srt(self.LIST, self.SEGS.__getitem__, False))       # 直链没有片头

    def test_left_alone(self):
        self.assertIsNone(core._hls_srt(self.LIST.replace('#EXT-X-DISCONTINUITY\n', ''), self.SEGS.__getitem__, True))
        stamped = {k: v.replace('WEBVTT', 'WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:900000,LOCAL:00:00:00.000') for k, v in self.SEGS.items()}
        self.assertIsNone(core._hls_srt(self.LIST, stamped.__getitem__, True))          # 自己写了时间对照的：yt-dlp 能处理

    @needs('yt_dlp')
    def test_replace_in_info(self):
        info = {'formats': [{'format_id': 'v', 'protocol': 'm3u8_native'}, {'format_id': 'd', 'protocol': 'https'}],
                'subtitles': {'en': [{'ext': 'vtt', 'protocol': 'm3u8_native', 'url': 'https://x/a/en.m3u8?z=1'}],
                              'fr': [{'ext': 'vtt', 'url': 'https://x/fr.vtt'}]}}
        asked = []

        class Ydl:
            def urlopen(self, req):
                asked.append(req.url)
                body = HlsSubsTest.LIST if 'm3u8' in req.url else HlsSubsTest.SEGS[req.url.rsplit('/', 1)[1]]
                return types.SimpleNamespace(read=lambda: body.encode())

            def write_debug(self, msg):
                raise AssertionError(msg)

        def opt(fid):
            return core.QualityOption('', '', fid, 'video', streams=[(fid, 0)])
        new = core.fix_hls_subs(Ydl(), info, ['en', 'fr', 'de'], opt('v'))
        self.assertIn('00:00:05,607', new['subtitles']['en'][0]['data'])
        self.assertEqual((new['subtitles']['en'][0]['ext'], new['subtitles']['fr']), ('srt', info['subtitles']['fr']))
        self.assertIn('https://x/a/en.vtt?segment=0', asked)
        self.assertIn('00:00:02,103', core.fix_hls_subs(Ydl(), info, ['en'], opt('d'))['subtitles']['en'][0]['data'])
        self.assertIs(core.fix_hls_subs(Ydl(), info, ['fr'], opt('v')), info)


class YouTubeLoginTest(unittest.TestCase):
    """YouTube 登录以后要算 JS 验证：算不出来时不带登录再试一次；手机的 JS 引擎缺的函数自己补"""

    def run_extract(self, url, error, login=True, second=None):
        calls = []

        class Ydl:
            urlopen, params = None, {}

            def __init__(self, opts):
                self.cookiejar = http.cookiejar.CookieJar()
                if login:
                    for d in ('.youtube.com', '.google.com', '.bilibili.com'):
                        self.cookiejar.set_cookie(http.cookiejar.Cookie(0, 'SID', 'v', None, False, d, True, True, '/', True, True, 9e9, False, '', '', {}))
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def sanitize_info(self, info):
                return info

            def extract_info(self, u, download):
                have = sorted(c.domain for c in self.cookiejar)
                calls.append(have)
                if '.youtube.com' in have or not login:
                    raise RuntimeError(error)
                if second:
                    raise RuntimeError(second)
                return {'id': 'ok'}

        real_yt, real_folder = core.yt, core.folder_cookies
        core.yt = lambda: type('M', (), {'YoutubeDL': staticmethod(lambda o, auto_init=False: Ydl(o)),
                                         'extractors': type('E', (), {'register': staticmethod(lambda y: None)})})
        core.folder_cookies = lambda: []
        try:
            return core.extract({}, url, log=lambda *a: None), calls
        except RuntimeError as e:
            return str(e), calls
        finally:
            core.yt, core.folder_cookies = real_yt, real_folder

    @needs('yt_dlp')
    def test_retry_without_login(self):
        none = 'ERROR: [youtube] x: Requested format is not available. Use --list-formats'
        r, calls = self.run_extract('https://www.youtube.com/watch?v=x', none)
        self.assertEqual(r, {'id': 'ok'})
        self.assertEqual(calls, [['.bilibili.com', '.google.com', '.youtube.com'], ['.bilibili.com']])     # 只去掉 YouTube 的，别的网站不动
        r, calls = self.run_extract('https://www.youtube.com/watch?v=x', none, second='Private video')
        self.assertEqual((r, len(calls)), (none, 2))                # 不登录也不行：报原来的错
        r, calls = self.run_extract('https://www.youtube.com/watch?v=x', none, login=False)
        self.assertEqual(len(calls), 1)
        r, calls = self.run_extract('https://www.youtube.com/watch?v=x', 'Video unavailable')
        self.assertEqual(len(calls), 1)
        r, calls = self.run_extract('https://www.bilibili.com/video/x', none)
        self.assertEqual(len(calls), 1)

    def test_v8_head(self):
        import shutil
        node = shutil.which('node') or r'D:\AI\nodejs\node.exe'
        if not os.path.isfile(node):
            self.skipTest('没有 node')
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b
        code = b.v8_script('''
            const a = {n: 1, s: "x", nil: null, list: [1, [2, 3]], r: /a+/gi, m: new Map([["k", {v: 1}]]), u: undefined};
            a.self = a;
            const c = structuredClone(a);
            c.list[1].push(4); c.m.get("k").v = 2;
            let bad = "";
            try { structuredClone({f: function () {}}); } catch (e) { bad = e.message; }
            console.log(JSON.stringify([a.list, c.list, a.m.get("k").v, c.self === c, c !== a, c.r.source + c.r.flags, "u" in c, bad, structuredClone(5)]));
            console.warn("不算结果");
        ''')
        path = os.path.join(_TMP, 'v8.js')
        with open(path, 'w', encoding='utf-8') as f:
            f.write('const vm = require("vm");\nconst ctx = vm.createContext(Object.create(null));\n'
                    f'process.stdout.write(String(vm.runInContext({json.dumps(code)}, ctx)));')
        r = subprocess.run([node, path], capture_output=True)
        self.assertEqual(json.loads(r.stdout or b'null'),
                         [[1, [2, 3]], [1, [2, 3, 4]], 1, True, True, 'a+gi', True, 'DataCloneError', 5], r.stderr.decode('utf-8', 'replace')[-400:])


class ClipTest(unittest.TestCase):
    """安卓「只下一段」（2-2）：裁分片列表、按需读取"""

    M3U8 = '\n'.join(['#EXTM3U', '#EXT-X-VERSION:6', '#EXT-X-TARGETDURATION:6', '#EXT-X-MEDIA-SEQUENCE:10', '#EXT-X-PLAYLIST-TYPE:VOD',
                      '#EXT-X-INDEPENDENT-SEGMENTS', '#EXT-X-KEY:METHOD=AES-128,URI="k1"', '#EXT-X-MAP:URI="init.mp4"',
                      *(x for i in range(10) for x in (
                          *(['#EXT-X-KEY:METHOD=AES-128,URI="k2"'] if i == 5 else []),
                          *(['#EXT-X-DISCONTINUITY'] if i == 6 else []), '#EXTINF:6.0,', f'seg{i}.m4s')), '#EXT-X-ENDLIST'])

    def test_m3u8(self):
        from app import clip
        text, offset = clip.trim_m3u8(self.M3U8, 31, 41)            # 第 5、6 片（30～42 秒）
        self.assertEqual(offset, 30.0)
        self.assertEqual([x for x in text.splitlines() if not x.startswith('#')], ['seg5.m4s', 'seg6.m4s'])
        self.assertIn('#EXT-X-MEDIA-SEQUENCE:15', text)             # 没写 IV 的加密分片用序号当 IV，不能变
        self.assertIn('k2', text)
        self.assertNotIn('k1', text)
        self.assertIn('init.mp4', text)
        self.assertLess(text.index('init.mp4'), text.index('seg5'))
        self.assertLess(text.index('DISCONTINUITY'), text.index('seg6'))
        self.assertTrue(text.startswith('#EXTM3U\n'))
        self.assertTrue(text.endswith('#EXT-X-ENDLIST\n'))
        text, offset = clip.trim_m3u8(self.M3U8, 0, 1000)
        self.assertEqual((offset, text.count('.m4s')), (0.0, 10))
        text, offset = clip.trim_m3u8(self.M3U8.replace('#EXT-X-INDEPENDENT-SEGMENTS', '#EXT-X-FOO'), 31, 41)
        self.assertEqual((offset, text.count('.m4s')), (24.0, 3))   # 没说每片都能单独解码：往前多留一片
        self.assertIsNone(clip.trim_m3u8(self.M3U8, 60, 70))        # 超出视频长度
        self.assertIsNone(clip.trim_m3u8(self.M3U8.replace('#EXT-X-ENDLIST', ''), 5, 9))         # 直播中
        self.assertIsNone(clip.trim_m3u8('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n#EXT-X-ENDLIST', 5, 9))

    def test_byterange(self):
        from app import clip
        src = '\n'.join(['#EXTM3U', '#EXT-X-INDEPENDENT-SEGMENTS', '#EXTINF:4,', '#EXT-X-BYTERANGE:100@50', 'a.ts', '#EXTINF:4,',
                         '#EXT-X-BYTERANGE:200', 'a.ts', '#EXTINF:4,', '#EXT-X-BYTERANGE:300', 'a.ts', '#EXT-X-ENDLIST'])
        text, offset = clip.trim_m3u8(src, 8.5, 9)
        self.assertEqual(offset, 8.0)
        self.assertIn('#EXT-X-BYTERANGE:300@350', text)             # 没写起点的接着上一片：裁掉前面的以后要写明白
        self.assertEqual(text.count('a.ts'), 1)

    def test_dash(self):
        from app import clip
        frags = [{'url': 'init'}] + [{'url': f's{i}', 'duration': 5.0} for i in range(6)]
        kept, offset = clip.trim_fragments(frags, 12, 16)
        self.assertEqual(([f['url'] for f in kept], offset), (['init', 's2', 's3'], 10.0))
        self.assertIsNone(clip.trim_fragments([{'url': 'a'}, {'url': 'b'}], 1, 2))
        self.assertIsNone(clip.trim_fragments(None, 1, 2))

    def test_mp4_start(self):
        from app import clip
        ff = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'ffmpeg', 'ffmpeg.exe')
        if not os.path.isfile(ff):
            self.skipTest('没有 ffmpeg')
        d = tempfile.mkdtemp(dir=_TMP)
        subprocess.run([ff, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=25:duration=12', '-g', '25', '-pix_fmt', 'yuv420p',
                        '-f', 'hls', '-hls_time', '3', '-hls_list_size', '0', '-hls_segment_type', 'fmp4', 'v.m3u8'], check=True, cwd=d)
        with open(os.path.join(d, 'v.m3u8'), encoding='utf-8') as f:
            text, offset = clip.trim_m3u8(f.read(), 7, 8)
        self.assertEqual(text.count('.m4s'), 2)                     # 没有 INDEPENDENT-SEGMENTS：多留前一片
        joined = os.path.join(d, 'cut.mp4')
        with open(joined, 'wb') as out:
            for name in ['init.mp4'] + [x for x in text.splitlines() if x.endswith('.m4s')]:
                with open(os.path.join(d, name), 'rb') as f:
                    out.write(f.read())
        self.assertAlmostEqual(clip.mp4_start(joined), offset, places=2)
        self.assertEqual(offset, 3.0)
        self.assertIsNone(clip.mp4_start(os.path.join(d, 'v.m3u8')))

    def test_range_reader(self):
        from app import clip
        data = bytes(range(256)) * 40
        asked = []

        class Resp:
            def __init__(self, status, body, headers):
                self.status, self.body, self.headers = status, body, headers

            def read(self, n):
                out, self.body = self.body[:n], self.body[n:]
                return out

            def close(self):
                pass

        def urlopen(url, headers):
            asked.append(url)
            self.assertNotEqual(headers['Range'], 'x')
            if url == 'bad':
                raise OSError('断开了')
            if url == 'whole':
                return Resp(200, data, {})
            a, b = re.match(r'bytes=(\d+)-(\d+)', headers['Range']).groups()
            a, b = int(a), min(int(b), len(data) - 1)
            return Resp(206, data[a:b + 1], {'Content-Range': f'bytes {a}-{b}/{len(data)}'})

        r = clip.RangeReader(['bad', 'good'], {'Range': 'x', 'User-Agent': 'u'}, urlopen)
        self.assertEqual(r.open(), len(data))
        self.assertEqual(asked, ['bad', 'good'])                    # 一个地址连不上换下一个
        self.assertEqual(r.read(1000, 3000), data[1000:3000])
        self.assertEqual(r.read(len(data) - 10, len(data) + 500), data[-10:])       # 最后一块不满
        with self.assertRaises(fastdl.RangeUnsupported):
            clip.RangeReader(['whole'], {}, urlopen).open()

    def reader(self, answers, **kw):
        """answers：每次请求依次怎么回（'ok'、状态码、异常）；返回 (reader, 请求过的地址, 重试时说的话)"""
        from app import clip
        asked, said = [], []

        class Resp:
            def __init__(self, a, b):
                self.status, self.body = 206, b'x' * (b - a + 1)
                self.headers = {'Content-Range': f'bytes {a}-{b}/5000'}

            def read(self, n):
                out, self.body = self.body[:n], self.body[n:]
                return out

            def close(self):
                pass

        def urlopen(url, headers):
            asked.append(url)
            a = answers.pop(0) if answers else 'ok'
            if a == 'ok':
                return Resp(*(int(x) for x in re.match(r'bytes=(\d+)-(\d+)', headers['Range']).groups()))
            if isinstance(a, int):
                e = OSError(f'HTTP Error {a}')
                e.status = a
                raise e
            raise a

        r = clip.RangeReader(kw.pop('urls', ['u1']), {}, urlopen, on_retry=lambda e, n, total: said.append((str(e), n, total)), **kw)
        r._wait = lambda sec: r._check()                            # 测试不真的等
        return r, asked, said

    def test_range_reader_retries(self):
        r, asked, said = self.reader([OSError('断开')] * 9)
        self.assertEqual(len(r.read(0, 100)), 100)                  # 断网一阵子：第 10 次连上了
        self.assertEqual((len(asked), said[0], said[-1]), (10, ('断开', 2, 10), ('断开', 10, 10)))
        self.assertIsNone(r.error)
        r, asked, said = self.reader([OSError('断开')] * 20)
        with self.assertRaises(OSError):
            r.read(0, 100)
        self.assertEqual((len(asked), str(r.error)), (10, '断开'))
        r, asked, said = self.reader([500] * 20)                    # 一开始服务器就报错：不用试那么多次
        with self.assertRaises(OSError):
            r.open()
        self.assertEqual(len(asked), 3)

    def test_range_reader_expired(self):
        new = []

        def renew():
            new.append(1)
            return ['v1']
        r, asked, said = self.reader([403, 403], urls=['u1', 'u2'], renew=renew)
        self.assertEqual(len(r.read(0, 100)), 100)
        self.assertEqual((asked, new, r.urls), (['u1', 'u2', 'v1'], [1], ['v1']))       # 两个地址都被拒绝了才重新解析
        self.assertEqual(len(r.read(100, 200)), 100)
        self.assertEqual(asked[-1], 'v1')
        r, asked, said = self.reader([403] * 9, renew=renew)
        with self.assertRaises(OSError):
            r.read(0, 100)
        self.assertEqual((asked, len(new)), (['u1', 'v1'], 2))      # 新地址也不行：不再折腾
        r, asked, said = self.reader([404])
        with self.assertRaises(OSError):
            r.read(0, 100)
        self.assertEqual(asked, ['u1'])

    def test_range_reader_stops(self):
        r, asked, said = self.reader([OSError('断开')] * 20)
        r.on_retry = lambda *a: setattr(r, 'closed', True)
        with self.assertRaises(fastdl.Cancelled):
            r.read(0, 100)
        self.assertEqual((len(asked), r.error), (1, None))
        r, asked, said = self.reader([], is_cancelled=lambda: True)
        with self.assertRaises(fastdl.Cancelled):
            r.read(0, 100)
        self.assertEqual(asked, [])

    def test_label(self):
        from app import clip
        self.assertEqual(clip.label((83, 125.7)), '1m23s-2m05s')
        self.assertEqual(clip.label((0, 3723)), '0m00s-1h02m03s')


class DetailsTest(unittest.TestCase):
    """下载好的视频的详细信息：下载时记什么、怎么显示（两端共用）"""

    INFO = {'id': 'BV1', 'title': '标题', 'extractor_key': 'BiliBili', 'uploader': 'UP主', 'timestamp': 1577835803, 'duration': 212.36,
            'view_count': 109477615, 'like_count': 9999, 'description': '  第一行\n第二行 ', 'tags': ['a', 'b', None], 'thumbnail': 'https://x/c.jpg',
            'webpage_url': 'https://b/BV1', 'formats': [
                {'format_id': 'v', 'vcodec': 'hvc1.1', 'acodec': 'none', 'width': 1920, 'height': 1080, 'fps': 29.97, 'dynamic_range': 'HDR10', 'url': 'u'},
                {'format_id': 'a', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'url': 'u'}]}

    def setUp(self):
        from app import details
        self.d = details
        self.opt = core.QualityOption('', '1080p', 'v+a', 'video', streams=[('v', 1), ('a', 1)])

    def test_collect(self):
        got = self.d.collect(self.INFO, self.opt)
        self.assertEqual((got['author'], got['pub'], got['dur'], got['desc'], got['tags']), ('UP主', 1577835803, 212.4, '第一行\n第二行', ['a', 'b']))
        self.assertEqual((got['w'], got['h'], got['vc'], got['ac'], got['hdr']), (1920, 1080, 'hvc1.1', 'mp4a.40.2', 'HDR10'))
        self.assertNotIn('date', got)
        self.assertEqual(self.d.loads(self.d.dumps(got)), got)
        # 只有日期；简介和标题一样（抖音）、B站 的「-」、B站 的透明封面都不记
        bare = self.d.collect({'id': 1, 'title': 't', 'description': 't', 'upload_date': '20240506', 'thumbnail': 'https://x/transparent.png'})
        self.assertEqual(bare, {'id': '1', 'date': '20240506'})
        self.assertNotIn('desc', self.d.collect({'title': 't', 'description': '-'}))
        self.assertEqual(len(self.d.collect({'description': 'x' * 9999})['desc']), self.d.MAX_DESC)

    def test_rows(self):
        rec = {'platform': 'B站', 'quality': '1080p] [片段 1m00s-1m20s', 'size': 50_000_000, 'ts': 1577835803, 'url': 'https://b/BV1',
               'filepath': r'D:\a.mp4', 'count': 0}
        meta = self.d.collect(self.INFO, self.opt)
        got = {name: value for name, value, _ in self.d.rows(rec, meta)}
        self.assertEqual((got['时长'], got['分辨率'], got['画面编码'], got['声音编码']), ('3:32', '1920×1080 · 30 帧', 'H.265 · HDR', 'AAC'))
        self.assertEqual((got['下载的是'], got['下载时的数据'], got['文件位置']), ('1080p · 片段 1m00s-1m20s', '播放 1.1 亿 · 点赞 9999', r'D:\a.mp4'))
        # 以文件为准：只下了一段、转过编码、没有声音
        media = {'dur': 20.02, 'w': 1280, 'h': 720, 'fps': 60.1, 'vc': 'h264', 'ac': '', 'rate': 0}
        got = {name: value for name, value, _ in self.d.rows(rec, meta, media, '「下载」文件夹')}
        self.assertEqual((got['时长'], got['分辨率'], got['画面编码'], got['声音编码'], got['总码率'], got['文件位置']),
                         ('0:20（完整视频 3:32）', '1280×720 · 60 帧', 'H.264', '没有声音', '20.0 Mbps', '「下载」文件夹'))
        # 旧版本的记录：有多少显示多少
        old = self.d.rows({**rec, 'uploader': '作者'}, {})
        self.assertEqual([n for n, _, _ in old], ['作者', '平台', '下载的是', '大小', '下载时间', '文件位置', '原链接'])
        self.assertIn('作者：作者\n平台：B站', self.d.as_text('标题', old))
        self.assertEqual([self.d.codec_name(x) for x in ('avc1.64', 'x-vnd', 'none', None, 'dvh1.08')], ['H.264', 'x-vnd', '', '', '杜比视界'])

    def test_history(self):
        """存进数据库再读出来；旧版本的数据库升级后照样能用"""
        from app.history import History
        box = tempfile.mkdtemp(prefix='vd_det_')
        self.addCleanup(shutil.rmtree, box, True)
        path = os.path.join(box, 'h.db')
        h = History(path)
        a = h.add_record('k:1', 't', 'B站', 'u', 'url', '1080p', 'p', 1, meta=self.d.collect(self.INFO, self.opt))
        b = h.add_record('k:2', 't2', 'X', 'u', 'url', '720p', 'p2', 1)
        self.assertEqual((h.details([a, b, 999])[a]['author'], h.details([b]), h.details([])), ('UP主', {b: {}}, {}))
        self.assertNotIn('meta', h.recent()[0])         # 列表里不带：简介可能很长
        self.assertEqual((h.record(a), h.record(999)), (h.recent()[1], None))
        h.conn.execute('ALTER TABLE downloads DROP COLUMN meta')
        h.conn.execute('PRAGMA user_version=7')
        h.conn.commit()
        h.conn.close()
        h = History(path)                               # 从旧版本升级
        c = h.add_record('k:3', 't3', 'X', 'u', 'url', '720p', 'p3', 1, meta={'dur': 5})
        self.assertEqual((h.details([a, c]), h.count()), ({a: {}, c: {'dur': 5}}, 3))
        h.conn.close()


@unittest.skipUnless(os.name == 'nt', '只有 Windows 电脑版有内置浏览器')
class LoginBrowserTest(unittest.TestCase):
    """登录网站用哪个浏览器（#20）：每个浏览器一个配置目录，每个网站记住是用哪个登录的"""

    def setUp(self):
        from app import browser, site_login
        self.b, self.sl = browser, site_login
        self.box = tempfile.mkdtemp(prefix='vd_lb_')
        self.have = [('Edge', 'e'), ('Chrome', 'c')]
        self.cookies, self.read = {}, []

        def read(name=''):
            self.read.append(name)
            if isinstance(self.cookies.get(name), Exception):
                raise self.cookies[name]
            return self.cookies.get(name) or []
        for target, name, value in ((browser, 'PROFILE_DIR', os.path.join(self.box, 'browser')), (browser, 'installed', lambda: list(self.have)),
                                    (browser, 'read_cookies', read), (site_login, 'COOKIE_DIR', os.path.join(self.box, 'cookies')),
                                    (site_login, 'META_PATH', os.path.join(self.box, 'cookies', 'sites.json')), (site_login, '_meta', None),
                                    (browser, '_prefer', '')):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.box, True)

    def test_choice(self):
        b = self.b
        self.assertEqual(b.find_browser(), ('e', 'Edge'))
        b.prefer('Chrome')
        self.assertEqual((b.find_browser(), b.find_browser('Edge')), (('c', 'Chrome'), ('e', 'Edge')))
        b.prefer('Brave')                   # 选了以后又卸载了：用第一个装了的
        self.assertEqual(b.find_browser(), ('e', 'Edge'))
        b.prefer('Firefox')                 # 不认识的当成自动
        self.assertEqual(b._prefer, '')
        self.have = []
        self.assertEqual(b.find_browser(), (None, ''))

    def test_profiles(self):
        """Cookie 是浏览器各自加密的：不能换一个浏览器打开同一个目录"""
        b = self.b
        self.assertEqual((b.owner(), b.profile_dir('Chrome')), ('', b.PROFILE_DIR))         # 全新的：谁先用归谁
        self.assertEqual(b._make_profile('Chrome'), b.PROFILE_DIR)
        self.assertEqual((b.owner(), b.profile_dir('Chrome'), b.profile_dir('Edge')), ('Chrome', b.PROFILE_DIR, b.PROFILE_DIR + '-edge'))
        b._make_profile('Edge')
        self.assertEqual((b.owner(), b.used('Chrome')), ('Chrome', False))
        os.makedirs(os.path.join(b.PROFILE_DIR, 'Default'))
        self.assertEqual((b.used('Chrome'), b.used('Edge')), (True, False))

    def test_old_profile(self):
        """以前的版本没有记是哪个浏览器的：那时自动挑 Edge，没有 Edge 才是 Chrome。登录信息不能丢"""
        b = self.b
        os.makedirs(os.path.join(b.PROFILE_DIR, 'Default'))
        self.assertEqual((b.owner(), b.profile_dir('Edge'), b.profile_dir('Brave')), ('Edge', b.PROFILE_DIR, b.PROFILE_DIR + '-brave'))
        self.have = [('Chrome', 'c'), ('Brave', 'x')]
        self.assertEqual((b.owner(), b.profile_dir('Chrome')), ('Chrome', b.PROFILE_DIR))

    def test_refresh(self):
        """刷新登录信息：每个网站从登录它的那个浏览器里读；换了设置、有一个浏览器打不开，都不影响别的"""
        sl, b = self.sl, self.b
        os.makedirs(os.path.join(b.PROFILE_DIR, 'Default'))
        c = lambda domain, value: {'name': 'n', 'value': value, 'domain': domain, 'path': '/'}
        saved = {}
        with mock.patch.object(sl.secure_store, 'save_cookies', lambda path, cs: saved.__setitem__(os.path.basename(path), [x.value for x in cs]) or
                               (os.makedirs(os.path.dirname(path), exist_ok=True), open(path, 'w').close())):
            sl.save(sl.get('x.com'), [c('.x.com', 'old')])                                  # 旧版本存的：没记浏览器
            sl._meta['sites']['x.com'].pop('browser')
            sl.save(sl.get('vimeo.com'), [c('.vimeo.com', 'old')], 'Chrome')
            self.assertEqual((sl.browser_of('x.com'), sl.browser_of('vimeo.com'), sl.browser_of('tiktok.com')), ('Edge', 'Chrome', ''))
            self.assertEqual((sl.browser_for('https://vimeo.com/1'), sl.browser_for('https://www.tiktok.com/@a')), ('Chrome', ''))
            b.prefer('Brave')
            self.cookies = {'Edge': [c('.x.com', 'new-e'), c('.vimeo.com', '错的')], 'Chrome': [c('.vimeo.com', 'new-c')]}
            self.assertTrue(sl.refresh(True))
            self.assertEqual((self.read, saved), (['Edge', 'Chrome'], {'site_x.com.bin': ['new-e'], 'site_vimeo.com.bin': ['new-c']}))
            self.cookies = {'Edge': b.BrowserError('打不开'), 'Chrome': [c('.vimeo.com', 'newer')]}
            self.assertTrue(sl.refresh(True))
            self.assertEqual(saved, {'site_x.com.bin': ['new-e'], 'site_vimeo.com.bin': ['newer']})
            self.cookies = {'Edge': b.BrowserError('打不开'), 'Chrome': b.BrowserError('打不开')}
            self.assertRaises(b.BrowserError, sl.refresh, True)
            self.assertEqual((sl.browser_of('x.com'), sl.browser_of('vimeo.com')), ('Edge', 'Chrome'))


class UnwrapLinksTest(unittest.TestCase):
    """迅雷链接、只有特征码的磁力，先还原成普通链接"""
    H = '08ada5a7a6183aae1e09d831df6748d566095a10'

    @staticmethod
    def thunder(s, enc='utf-8'):
        import base64
        return 'thunder://' + base64.b64encode(b'AA' + s.encode(enc) + b'ZZ').decode()

    def test_wrapped(self):
        self.assertEqual(core.unwrap_links('下载 ' + self.thunder('magnet:?xt=urn:btih:' + self.H)).strip(),
                         '下载  magnet:?xt=urn:btih:' + self.H)
        self.assertEqual(core.extract_urls(core.unwrap_links(self.thunder('http://a.com/电影 第1集.mp4', 'gbk'))),
                         ['http://a.com/%E7%94%B5%E5%BD%B1%20%E7%AC%AC1%E9%9B%86.mp4'])
        for bad in ('thunder://abcd', 'thunder://不是'):
            self.assertEqual(core.unwrap_links(bad), bad)

    def test_bare_hash(self):
        full = 'magnet:?xt=urn:btih:' + self.H
        for s in (self.H, f'  {self.H} ', f'特征码：{self.H}', f'magnet：？xt=urn:btih:{self.H}', f'urn:btih:{self.H}'):
            self.assertEqual(core.unwrap_links(s).strip(), full, s)
        self.assertEqual(core.unwrap_links('BCW2LJ5GDA5K4HQJ3AY56Z2I2VTASWQQ'), 'magnet:?xt=urn:btih:BCW2LJ5GDA5K4HQJ3AY56Z2I2VTASWQQ')
        # 不是磁力的：句子里的提交号、网址里的、普通英文；自动看剪贴板时连单独的 40 位也不认
        for s in (f'见提交 {self.H} 的改动', f'https://github.com/a/b/commit/{self.H}', 'abcdefghijklmnopqrstuvwxyzabcdef',
                  full + '&dn=Sintel&tr=udp%3A%2F%2Fa.org%3A6969', 'https://pan.baidu.com/s/1QwErTyUiOpAsDfGhJkLzX?pwd=ab12'):
            self.assertEqual(core.unwrap_links(s), s)
        self.assertEqual(core.unwrap_links(self.H, bare=False), self.H)

    def test_unsupported(self):
        self.assertIn('ed2k', core.no_link_reason('ed2k://|file|a.avi|1|' + self.H[:32] + '|/'))
        self.assertIn('FTP', core.no_link_reason(self.thunder('ftp://a:b@c.com/x.rmvb')))
        self.assertEqual(core.no_link_reason('随便一句话'), '')


@needs('PySide6')
class SettingsPanelTest(unittest.TestCase):
    """设置面板（不打开窗口）"""
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_pan_rows_refreshed_twice(self):
        """在设置里登录网盘，登录完会连着刷新两次：每一行还是只有一份按钮（#31：以前变成两份）"""
        import shiboken6
        from PySide6.QtWidgets import QHBoxLayout, QWidget

        from app import pan
        from app.settings_dialog import SettingsPanel, _Desc
        waiting, rows = [], {}
        for p in pan.LOGIN_PROVIDERS:
            host = QWidget()
            rows[p] = _Desc(), QHBoxLayout(host)
            for w in (host, rows[p][0]):
                self.addCleanup(shiboken6.delete, w)        # 留到程序退出时再删，顺序不对会崩
        eng = types.SimpleNamespace(alive=False, error='', call=lambda method, params, cb: waiting.append(cb))
        panel = self._pan_panel(eng, rows)

        def buttons(p):
            box = rows[p][1]
            return [box.itemAt(i).widget().text() for i in range(box.count())]

        def answer(logged_in):
            for cb in waiting:
                cb([{'provider': p, 'loggedIn': p == logged_in} for p in pan.LOGIN_PROVIDERS], None)
            waiting.clear()
        SettingsPanel.refresh_pan_accounts(panel)
        self.assertIn('正在启动', rows['quark'][0].text())
        eng.alive = True
        SettingsPanel.refresh_pan_accounts(panel)
        answer('')
        self.assertEqual(buttons('quark'), ['扫码登录'])
        SettingsPanel.refresh_pan_accounts(panel)
        SettingsPanel.refresh_pan_accounts(panel)
        answer('quark')
        self.assertEqual(buttons('quark'), ['重新扫码', '退出登录'])
        self.assertEqual(buttons('baidu'), ['扫码登录'])
        self.assertEqual(buttons('pikpak'), ['登录'])          # 在浏览器里登录，不是扫码
        SettingsPanel.refresh_pan_accounts(panel)
        answer('pikpak')
        self.assertEqual(buttons('pikpak'), ['重新登录', '退出登录'])

    @staticmethod
    def _pan_panel(eng, rows, page='别的页'):
        """只有网盘账号那几行的假设置面板"""
        from app.settings_dialog import SettingsPanel
        rechecked = []
        panel = types.SimpleNamespace(win=types.SimpleNamespace(pan=eng, rechecked=rechecked, pan_recheck_cards=rechecked.append),
                                      pan_rows=rows, pan_accounts={}, pan_busy=False,
                                      pages={'network': '网络与登录'}, stack=types.SimpleNamespace(currentWidget=lambda: page))
        panel._pan_login = panel._pan_logout = lambda p: None
        panel._show_pan_account = lambda a, offline=False: SettingsPanel._show_pan_account(panel, a, offline)
        panel._check_pans = lambda force=False: SettingsPanel._check_pans(panel, force)
        return panel

    def test_pan_login_checked(self):
        """设置里要真的去问网盘登录还有没有效：123云盘失效了一个月，以前一直写着「已登录」（2026-12-12）"""
        import shiboken6
        from PySide6.QtWidgets import QHBoxLayout, QWidget

        from app import pan
        from app.settings_dialog import SettingsPanel, _Desc
        asked, rows = [], {}
        for p in pan.LOGIN_PROVIDERS:
            host = QWidget()
            rows[p] = _Desc(), QHBoxLayout(host)
            for w in (host, rows[p][0]):
                self.addCleanup(shiboken6.delete, w)
        eng = types.SimpleNamespace(alive=True, error='', call=lambda m, params, cb: asked.append((m, params, cb)))
        panel = self._pan_panel(eng, rows, '网络与登录')

        def buttons(p):
            box = rows[p][1]
            return [(box.itemAt(i).widget().text(), box.itemAt(i).widget().objectName()) for i in range(box.count())]

        def acc(p, **k):
            return {'provider': p, 'loggedIn': True, 'nickname': '甲', 'vip': '', **k}
        SettingsPanel.refresh_pan_accounts(panel)
        self.assertEqual([m for m, *_ in asked], ['accounts'])
        asked.pop()[2]([acc('pan123'), acc('baidu'), acc('pikpak'), {'provider': 'quark', 'loggedIn': False},
                        {'provider': 'mega', 'loggedIn': False}], None)
        self.assertEqual(rows['pan123'][0].text(), '已登录：甲')                # 还没问到
        self.assertEqual([(m, p['provider'], p['force']) for m, p, _ in asked],    # 没登录的、Mega 不问
                         [('refreshAccount', x, False) for x in ('pan123', 'baidu', 'pikpak')])
        keep = rows['baidu'][1].itemAt(0).widget()
        asked[0][2](acc('pan123', checked=True, expired=True), None)
        asked[1][2](acc('baidu', checked=True, vip='普通用户'), None)
        asked[2][2](None, '连不上')
        self.assertEqual(rows['pan123'][0].text(), '登录已经失效（甲）：点右边的「重新扫码」再登一次')
        self.assertEqual(rows['pan123'][0].objectName(), 'metaError')               # 红字
        self.assertEqual(buttons('pan123'), [('重新扫码', 'primary'), ('退出登录', 'danger')])
        self.assertEqual(rows['baidu'][0].text(), '登录有效：甲 · 普通用户')
        self.assertIs(rows['baidu'][1].itemAt(0).widget(), keep)                    # 按钮没变就不重画
        self.assertEqual(rows['pikpak'][0].text(), '已登录：甲 · 没连上 PikPak，不知道登录还有没有效')
        self.assertEqual(rows['quark'][0].objectName(), 'rowDesc')
        asked.clear()
        # 登录窗口开着的时候问到了：不能重画（会删掉正在响应点击的按钮），记着，关了再刷新
        panel.pan_busy = True
        SettingsPanel._check_pans(panel, True)
        self.assertTrue(all(p['force'] for _, p, _ in asked))
        self.assertEqual(panel.win.rechecked, [])
        asked[0][2](acc('pan123', checked=True), None)
        asked[1][2](acc('baidu', checked=True, vip='普通用户'), None)
        self.assertEqual(panel.win.rechecked, ['pan123'])       # 原来以为失效、其实有效：已经打开的分享重新看一下
        self.assertIn('失效', rows['pan123'][0].text())
        panel.pan_busy = False
        panel._show_pan_account(panel.pan_accounts['pan123'])
        self.assertEqual(rows['pan123'][0].text(), '登录有效：甲')
        self.assertEqual(buttons('pan123'), [('重新扫码', ''), ('退出登录', 'danger')])
        # 问的时候退出了登录：结果回来不能又写成「登录有效」
        asked.clear()
        SettingsPanel._check_pans(panel)
        panel.pan_accounts['baidu'] = {'provider': 'baidu', 'loggedIn': False}
        panel._show_pan_account(panel.pan_accounts['baidu'])
        next(cb for _, p, cb in asked if p['provider'] == 'baidu')(None, '还没有登录')
        self.assertTrue(rows['baidu'][0].text().startswith('未登录'))

    def test_batch_login_button(self):
        """没登录、登录失效造成的失败：卡片上直接给登录按钮；登录好了只重试这些，别的原因失败的、别的网盘的不动"""
        import shiboken6
        from unittest import mock

        from app import pan, pan_ui
        sent = []

        def task(i, provider, status, err='', need=False):
            return {'id': i, 'provider': provider, 'name': f'{i}.zip', 'size': 10, 'status': status, 'error': err, 'needLogin': need}
        eng = types.SimpleNamespace(alive=True, error='', call=lambda *a: sent.append(a), tasks={
            'a': task('a', 'pan123', pan.FAILED, '123云盘登录已失效，请重新登录', True),
            'b': task('b', 'pan123', pan.FAILED, '123云盘：文件被删除了'),
            'c': task('c', 'baidu', pan.FAILED, '百度网盘需要登录后才能下载', True),
            'd': task('d', 'pan123', pan.RUNNING)})

        def batch(provider, *ids):
            return pan.Batch({'id': 1, 'provider': provider, 'share_id': '', 'title': '测试', 'url': '', 'save_dir': 'D:\\x',
                              'task_ids': ids, 'ts': 0, 'state': 'active', 'record_id': 0})
        logins = []
        win = types.SimpleNamespace(pan=eng, cloud_status=lambda g: ('', None), pan_login=logins.append)
        for compact in (True, False):
            view = pan_ui.PanBatchView(win, batch('pan123', 'a'), compact)
            self.addCleanup(shiboken6.delete, view)
            self.assertFalse(view.login_btn.isHidden())
            self.assertEqual(view.login_btn.text(), '登录 123云盘')
            self.assertIn('失效', view.reason.text())
            view.login_btn.click()
            self.assertEqual(logins.pop(), 'pan123')
            eng.tasks['a']['status'] = pan.QUEUED        # 登录好了，接着下
            view.refresh()
            self.assertTrue(view.login_btn.isHidden())
            eng.tasks['a']['status'] = pan.FAILED
            for ids in (('b',), ('a', 'd'), ('没有这个任务',)):      # 别的原因；还有在下的；任务已经删了
                view = pan_ui.PanBatchView(win, batch('pan123', *ids), compact)
                self.addCleanup(shiboken6.delete, view)
                self.assertTrue(view.login_btn.isHidden(), ids)

        class Dialog:
            account = {'nickname': '甲'}

            def __init__(self, *a):
                pass

            def exec(self):
                return True
        rechecked = []
        host = types.SimpleNamespace(pan=eng, settings_panel=None, pan_recheck_cards=rechecked.append, notify=lambda *a: None)
        with mock.patch.object(pan_ui, 'QRLoginDialog', Dialog):
            self.assertTrue(pan_ui.PanMixin.pan_login(host, 'pan123'))
        self.assertEqual(rechecked, ['pan123'])
        self.assertEqual(sent, [('resumeMany', {'ids': ['a']})])

    def test_browser_login(self):
        """PikPak 的登录窗口：在浏览器里授权；没给二维码时不留空白；没登录成写明原因、能重新开始"""
        import shiboken6

        from app import pan_ui
        waiting, opened = [], []
        eng = types.SimpleNamespace(call=lambda method, params, cb: waiting.append((method, cb)) or len(waiting))

        def answer(method, res, err=None):
            name, cb = waiting.pop()
            self.assertEqual(name, method)
            cb(res, err)
        desktop = types.SimpleNamespace(openUrl=lambda u: opened.append(u.toString()) or True)
        old, pan_ui.QDesktopServices = pan_ui.QDesktopServices, desktop
        self.addCleanup(setattr, pan_ui, 'QDesktopServices', old)
        dlg = pan_ui.QRLoginDialog(None, eng, 'pikpak')
        self.addCleanup(shiboken6.delete, dlg)
        dlg.show()          # 窗口关了以后不再理会查到的结果
        self.assertEqual((dlg.windowTitle(), dlg.open_btn.isEnabled()), ('登录 PikPak', False))
        page = 'https://example.com/auth?state=a%2Fb'
        answer('startQR', {'id': 'x', 'image': '', 'hint': '说明', 'link': page})
        self.assertEqual((dlg.open_btn.isEnabled(), dlg.img.isHidden(), dlg.or_scan.isHidden()), (True, True, True))
        dlg._open()
        self.assertEqual(opened, [page])
        dlg._poll()
        answer('pollQR', {'state': 'waiting'})
        self.assertIn('等你在浏览器里授权', dlg.status.text())
        self.assertTrue(dlg.refresh_btn.isHidden())
        dlg._poll()
        answer('pollQR', {'state': 'rejected', 'message': '授权页上的「管理文件」没有勾上'})
        self.assertEqual((dlg.status.text(), dlg.refresh_btn.isHidden(), dlg.open_btn.isEnabled()),
                         ('授权页上的「管理文件」没有勾上', False, False))
        dlg.start()
        answer('startQR', None, '连接不上')
        self.assertEqual((dlg.status.text(), dlg.refresh_btn.isHidden()), ('连不上：连接不上', False))
        dlg.start()
        gif = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=='
        answer('startQR', {'id': 'y', 'image': gif, 'hint': '说明', 'link': page})
        self.assertEqual((dlg.img.isHidden(), dlg.or_scan.isHidden()), (False, False))
        dlg.timer.stop()
        dlg._poll()
        answer('pollQR', {'state': 'expired'})
        self.assertIn('失效', dlg.status.text())
        self.assertEqual(waiting, [])

    def test_same_colors_not_redrawn(self):
        """浅色时开关「纯黑」看不出变化：不把整个界面重画一遍（卡片多、电脑慢时要卡好几秒，#31）"""
        from app import theme
        self.addCleanup(theme.apply, self.app, 'light', oled=False)
        theme.apply(self.app, 'light', oled=False)
        drawn = []
        theme.signals.changed.connect(lambda: drawn.append(dict(theme.P)))
        theme.apply(self.app, oled=True)
        theme.apply(self.app, 'light')
        self.assertEqual(drawn, [])
        theme.apply(self.app, 'dark')           # 刚才开的「纯黑」记着，换成深色时用上
        self.assertEqual([p['bg'] for p in drawn], [theme.OLED['bg']])
        theme.apply(self.app, oled=False)
        self.assertEqual([p['bg'] for p in drawn], [theme.OLED['bg'], theme.DARK['bg']])


class DanmakuAreaTest(unittest.TestCase):
    """弹幕显示范围（#37）：滚动、顶部弹幕不超出选的范围，底部弹幕从最下面往上排、行数一样多；两端用同一套规则"""
    # 滚动 1、底部 4、顶部 5、逆向 6：每种在同一时刻来一大堆，都能把轨道占满
    XML = '<i>' + ''.join(f'<d p="{mode * 20}.0,{mode},25,16777215,0,0,0,0">弹幕{mode}-{i}</d>' for mode in (1, 4, 5, 6) for i in range(60)) + '</i>'

    @staticmethod
    def boxes(ass):
        """ASS 里每条弹幕：(种类, 上边, 下边)"""
        for m in re.finditer(r'\\(?:move\((-?)\d+,(\d+),|an(8|2)\\pos\(\d+,(\d+)\))', ass):
            y = int(m[2] or m[4])
            kind = {'8': 'top', '2': 'bottom'}.get(m[3]) or ('rscroll' if m[1] else 'scroll')
            yield (kind, y - 46, y) if kind == 'bottom' else (kind, y, y + 46)

    @staticmethod
    def rows(h, area):
        """每种弹幕有几行。默认的 3/4 只管滚动弹幕，顶部、底部的不限（2.8.0 和更早就是这样）；选得更小才一起限制"""
        n = int(h * area / 100 // 52)
        fixed = n if area < 75 else h // 52
        return {'scroll': n, 'rscroll': n, 'top': fixed, 'bottom': fixed}

    def test_rows_stay_inside(self):
        from app import danmaku
        from app.config import DANMAKU_AREAS
        items = danmaku.parse_xml(self.XML)
        for w, h in ((1920, 1080), (1080, 1920)):
            for area in DANMAKU_AREAS:
                with self.subTest(size=(w, h), area=area):
                    ass = danmaku.to_ass(items, w, h, area=area)
                    seen = {}
                    for kind, top, bottom in self.boxes(ass):
                        seen.setdefault(kind, []).append((top, bottom))
                    self.assertEqual({k: len(set(v)) for k, v in seen.items()}, self.rows(h, area))     # 范围里都用上了
                    limit = h * area / 100
                    self.assertLessEqual(max(b for k in ('scroll', 'rscroll') for _, b in seen[k]), limit)
                    if area != 75:
                        self.assertLessEqual(max(b for _, b in seen['top']), limit)
                        self.assertGreaterEqual(min(t for t, _ in seen['bottom']), h - limit)
                    self.assertEqual(max(b for _, b in seen['bottom']), h)          # 底部弹幕还贴着最下面

    def test_default_is_three_quarters(self):
        from app import danmaku
        items = danmaku.parse_xml(self.XML)
        self.assertEqual(danmaku.to_ass(items), danmaku.to_ass(items, area=75))
        self.assertNotEqual(danmaku.to_ass(items), danmaku.to_ass(items, area=50))

    def test_phone_layout_same_rows(self):
        from app import danmaku
        for area in (10, 50, 75, 100):
            lay = danmaku.layout(self.XML, 1280, 720, area)
            rows = {}
            for _, kind, _, _, _, row, _ in lay['items']:
                rows.setdefault(kind, set()).add(row)
            want = self.rows(1080, area)
            self.assertEqual(rows, {i: set(range(want[k])) for i, k in enumerate(('scroll', 'rscroll', 'top', 'bottom'))})
        small = danmaku.layout(self.XML, 1920, 1080, 1)['items']
        self.assertEqual({row for *_, row, _ in small}, {0})           # 再小也留一行

    def test_file_and_setting(self):
        from app import config, core, danmaku
        folder = tempfile.mkdtemp(dir=_TMP)
        path = config.CONFIG_PATH
        config.CONFIG_PATH = os.path.join(folder, 'settings.json')
        self.addCleanup(setattr, config, 'CONFIG_PATH', path)
        self.assertEqual(config.Settings.load().danmaku_area, danmaku.AREA)
        for saved, want in ((10, 10), (100, 100), (33, 75), ('半屏', 75), (None, 75)):
            with open(config.CONFIG_PATH, 'w', encoding='utf-8') as f:
                json.dump({'danmaku_area': saved}, f, ensure_ascii=False)
            self.assertEqual(config.Settings.load().danmaku_area, want)

        # 下载的时候真的按设置来
        base = os.path.join(folder, '片')

        class Ydl:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def process_ie_result(self, info, download):
                with open(base + '.danmaku.xml', 'w', encoding='utf-8') as f:
                    f.write(DanmakuAreaTest.XML)
        s = config.Settings(save_danmaku=True, burn_danmaku=False, save_subs=False, danmaku_area=25)
        dl = types.SimpleNamespace(get_settings=lambda: s, on_update=lambda t: None, log=lambda *a: None,
                                   _stash_danmaku_xml=core.DownloadManager._stash_danmaku_xml)
        info = {'subtitles': {'danmaku': [{}]}, 'formats': [{'format_id': '80', 'width': 1920, 'height': 1080}]}
        task = types.SimpleNamespace(id=1, video=types.SimpleNamespace(info=info), filepath=base + '.mp4', section=None,
                                     save_subs=False, save_danmaku=True, danmaku_xml='', extras=[], stage='', status='',
                                     option=types.SimpleNamespace(kind='video', format='80', streams=[('80', '')]))
        with mock.patch.object(core, 'new_ydl', lambda opts: Ydl()), mock.patch.object(core, 'fix_hls_subs', lambda y, i, *a: i):
            core.DownloadManager._download_extras(dl, task, None)
        with open(base + '.danmaku.ass', encoding='utf-8-sig') as f:
            self.assertLessEqual(max(b for k, _, b in self.boxes(f.read()) if k != 'bottom'), 270)

        # 手机版也是
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b
        base = os.path.join(folder, 'dm')
        option = core.QualityOption('1080p', '1080p', '80', 'video', res=1080, streams=[('80', 0)])
        with mock.patch.object(b, '_core', core), mock.patch.dict(b._infos, {'dm': (info, [option])}), mock.patch.object(core, 'new_ydl', lambda opts: Ydl()):
            r = json.loads(b.danmaku_prepare('dm', 0, folder, area=25))
        with open(r['layout'], encoding='utf-8') as f:
            self.assertEqual({row for *_, row, _ in json.load(f)['items']}, set(range(5)))


@needs('PySide6')
class DanmakuHintTest(unittest.TestCase):
    """B站 默认下成弹幕版、不留原视频：要写明会下成什么、在哪改（#32：有人以为只能下弹幕版）"""
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from app.config import Settings
        self.s = Settings()
        self.changed = []
        self.win = types.SimpleNamespace(settings=self.s, setting_changed=self.changed.append, notify=lambda *_: None,
                                         _on_task_updated=lambda _t: None)

    @staticmethod
    def task(**k):
        return types.SimpleNamespace(**{'hint': '', 'extras': [], 'filepath': 'a.mp4', 'burned_path': '', 'subs_embedded': False, **k})

    def test_tag(self):
        from app import gui
        info, video = {'subtitles': {'danmaku': [1]}}, types.SimpleNamespace(kind='video')
        for keep, burn, save, text, tip in ((False, True, True, '弹幕版', '不另外留原视频'), (True, True, True, '弹幕版', '原视频也会留下'),
                                            (True, False, True, '弹幕', '.danmaku.ass'), (True, True, False, '有弹幕', '没有弹幕的原视频')):
            with self.subTest(keep=keep, burn=burn, save=save):
                self.s.keep_original, self.s.burn_danmaku, self.s.save_danmaku = keep, burn, save
                self.assertEqual(gui.danmaku_tag(self.s)[0], text)
                self.assertIn(tip, gui.danmaku_tag(self.s)[1])
                self.assertEqual(gui.will_burn(self.s, info, video), text == '弹幕版')
        self.s.save_danmaku = True
        self.assertFalse(gui.will_burn(self.s, {'subtitles': {}}, video))
        self.assertFalse(gui.will_burn(self.s, info, types.SimpleNamespace(kind='audio')))

    def test_off_by_default_for_new_users_only(self):
        """新安装的默认下没有弹幕的原视频；老用户（设置存过）不变，不能升级以后突然换了一种"""
        from app import config
        path = config.CONFIG_PATH
        config.CONFIG_PATH = os.path.join(tempfile.mkdtemp(dir=_TMP), 'settings.json')
        self.addCleanup(setattr, config, 'CONFIG_PATH', path)
        self.assertFalse(config.Settings.load().save_danmaku)
        for old in (True, False):
            with open(config.CONFIG_PATH, 'w', encoding='utf-8') as f:
                json.dump({'save_danmaku': old}, f)
            self.assertIs(config.Settings.load().save_danmaku, old)

    def test_said_once(self):
        from app import gui
        burned = dict(extras=['zh-Hans', 'danmaku', 'burned'], filepath='a [弹幕版].mp4', burned_path='a [弹幕版].mp4')
        said = []
        for k in ({}, dict(extras=['danmaku', 'burned'], burned_path='a [弹幕版].mp4'), burned, burned, burned):
            t = self.task(**k)
            gui.MainWindow._first_time_hint(self.win, t)
            said.append(t.hint)
        self.assertEqual(said, ['', '', 'burned', 'subs', ''])      # 原视频也留着的不用说；一次只说一件
        self.assertEqual(self.changed, ['burn_hint_shown', 'sub_hint_shown'])

    def test_buttons(self):
        import shiboken6

        from app import gui
        for i, key, value in ((0, 'save_danmaku', False), (1, 'keep_original', True), (2, '', None)):
            with self.subTest(button=i):
                self.changed.clear()
                t = self.task(hint='burned')
                hint = gui.TaskHint(self.win, t)
                self.addCleanup(shiboken6.delete, hint)
                hint.buttons[i].click()
                self.assertEqual(t.hint, '')
                self.assertEqual(self.changed, [key] if key else [])
                if key:
                    self.assertIs(getattr(self.s, key), value)


@needs('PySide6')
class MotionPhotoTest(unittest.TestCase):
    """照片 + 视频合成动态照片：照片还能正常打开，视频一个字节不差地接在后面，各家相册的标记都在"""
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.jpg, self.mp4 = os.path.join(self.dir, 'a.jpg'), os.path.join(self.dir, 'a.mp4')
        from PySide6.QtGui import QImage
        img = QImage(64, 48, QImage.Format_RGB32)
        img.fill(0xff3366cc)
        self.assertTrue(img.save(self.jpg, 'JPG'))
        self.video = b'\0\0\0\x18ftypmp42\0\0\0\0mp42isom' + os.urandom(3000)
        with open(self.mp4, 'wb') as f:
            f.write(self.video)

    @staticmethod
    def read(path):
        with open(path, 'rb') as f:
            return f.read()

    def test_join(self):
        from PySide6.QtGui import QImage

        from app import motion_photo
        dest = os.path.join(self.dir, 'a' + motion_photo.SUFFIX)
        motion_photo.join(self.jpg, self.mp4, dest)
        data = self.read(dest)
        self.assertTrue(data.endswith(self.video))
        photo = data[:-len(self.video)]
        self.assertTrue(photo.endswith(b'\xff\xd9'))
        img = QImage(dest)
        self.assertEqual((img.width(), img.height()), (64, 48))
        self.assertEqual(img.pixel(20, 20), QImage(self.jpg).pixel(20, 20))
        self.assertIn(f'Item:Semantic="MotionPhoto" Item:Length="{len(self.video)}"'.encode(), photo)
        for mark in (b'MicroVideo', b'OpCamera', b'Oplus', b'MPF\0'):       # 别家的标记不能混着写：一加的相册看到小米的就不认了
            self.assertNotIn(mark, photo)
        # 再合一次（原图已经带着这些标记）：不会越叠越多，旋转方向照旧
        turned = os.path.join(self.dir, 'turned.jpg')
        with open(turned, 'wb') as f:
            f.write(b'\xff\xd8' + motion_photo._segment(0xe1, motion_photo._exif(6, 'oplus')) + motion_photo._segment(0xe2, motion_photo._mpf(1))
                    + motion_photo._segment(0xe2, b'ICC_PROFILE\0abc') + self.read(self.jpg)[2:])
        for style in ('google', 'oplus', 'xiaomi', 'huawei'):
            with self.subTest(style=style):
                motion_photo.join(turned, self.mp4, dest, style=style)
                segs, _ = motion_photo._segments(self.read(dest))
                self.assertEqual(motion_photo._orientation(next(b for _, b in segs if b.startswith(b'Exif'))), 6)
                self.assertEqual(sum(b.startswith(b'Exif') for _, b in segs), 1)
                self.assertEqual(sum(b.startswith(b'MPF') for _, b in segs), style == 'oplus')
                self.assertTrue(any(b.startswith(b'ICC_PROFILE') for _, b in segs))

    def test_photo_is_webp(self):
        """网站给的照片是 WebP（或者 JPEG 的地址没连上、用了备用的 WebP）：先转成 JPEG 再合成；转不了才分开存两个文件"""
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b
        jobs = [(1, [], {}, 'jpg', False), (1, [], {}, 'mp4', True), (2, [], {}, 'jpg', False)]
        names = ('x_01.webp', 'x_01.mp4', 'x_02.webp')

        def files():
            out = [os.path.join(self.dir, n) for n in names]
            for p, body in zip(out, (b'RIFF\0\0\0\0WEBPVP8 ', self.video, b'RIFF\0\0\0\0WEBPVP8 ')):
                with open(p, 'wb') as f:
                    f.write(body)
            return out

        def convert(path):
            shutil.copy(self.jpg, path + '.jpg')
            return path + '.jpg'
        with mock.patch.object(b, '_as_jpeg', convert):
            got = b._join_motion(jobs, files())
        self.assertEqual([os.path.basename(p) for p in got], ['x_01.MP.jpg', 'x_02.webp'])       # 第 2 张没有实况视频，原样留着
        self.assertTrue(self.read(got[0]).endswith(self.video))
        self.assertEqual(sorted(os.listdir(self.dir)), ['a.jpg', 'a.mp4', 'x_01.MP.jpg', 'x_02.webp'])   # 中间文件没有留下来
        os.remove(got[0])
        with contextlib.redirect_stdout(io.StringIO()):
            got = b._join_motion(jobs, files())             # 电脑上没有系统的解码：和转不了时一样
        self.assertEqual([os.path.basename(p) for p in got], list(names))
        self.assertEqual(sorted(os.listdir(self.dir)), sorted(['a.jpg', 'a.mp4', *names]))

    def mp4_with_moov(self, moov_first=True, turn=False):
        """有目录的 MP4（只有用得到的几个盒子）：返回 (内容, 画面数据)"""
        import struct

        def box(name, *parts):
            body = b''.join(parts)
            return struct.pack('>I4s', len(body) + 8, name) + body
        frames = os.urandom(500)

        def moov(at):
            matrix = (0, 65536, 0, -65536, 0, 0, 0, 0, 1 << 30) if turn else (65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30)
            tkhd = box(b'tkhd', bytes(40), struct.pack('>9i', *matrix), struct.pack('>II', 1080 << 16, 1920 << 16))
            stco = box(b'stco', bytes(4), struct.pack('>III', 2, at, at + 200))
            return box(b'moov', box(b'trak', tkhd, box(b'mdia', box(b'minf', box(b'stbl', stco)))))
        ftyp = box(b'ftyp', b'mp42\0\0\0\0mp42isom')
        n = len(moov(0)) if moov_first else 0
        data = ftyp + (moov(len(ftyp) + n + 8) if moov_first else b'') + box(b'mdat', frames)
        return data if moov_first else data + moov(len(ftyp) + 8), frames

    def test_oneplus(self):
        """一加 / OPPO：真机（ColorOS 17）确认能动的写法。视频的目录里加了 lpex，画面的位置要跟着改"""
        import struct

        from app import motion_photo
        dest = os.path.join(self.dir, 'op' + motion_photo.SUFFIX)
        for first in (True, False):
            for turn in (False, True):
                with self.subTest(moov_first=first, turn=turn):
                    video, frames = self.mp4_with_moov(first, turn)
                    with open(self.mp4, 'wb') as f:
                        f.write(video)
                    motion_photo.join(self.jpg, self.mp4, dest, style='oplus')
                    data = self.read(dest)
                    at = data.index(b'ftypmp42') - 4
                    photo, got = data[:at], data[at:]
                    self.assertTrue(photo.endswith(b'\xff\xd9'))
                    for mark in (f'Item:Semantic="MotionPhoto" Item:Length="{len(got)}"', f'OpCamera:VideoLength="{len(got)}"',
                                 'OpCamera:MotionPhotoOwner="oplus"', 'OpCamera:OLivePhotoVersion="2"',
                                 'OpCamera:MotionPhotoFeatureFlag="1"', 'Oplus_8388608'):
                        self.assertIn(mark.encode(), photo)
                    self.assertNotIn(b'MicroVideo', photo)
                    mpf = next(b for _, b in motion_photo._segments(photo)[0] if b.startswith(b'MPF'))
                    self.assertEqual(struct.unpack('>I', mpf[-12:-8])[0], len(photo))
                    names = [b[0] for b in motion_photo._boxes(got, 0, len(got))]
                    self.assertEqual(names, [b'ftyp', b'moov', b'mdat'] if first else [b'ftyp', b'mdat', b'moov'])
                    moov = next(b for b in motion_photo._boxes(got, 0, len(got)) if b[0] == b'moov')
                    self.assertEqual([b[0] for b in motion_photo._boxes(got, moov[2], moov[3])], [b'trak', b'lpex'])
                    self.assertIn(b'"videoOrientation":%d,"videoSize":[1080,1920]' % (90 if turn else 0), got)
                    p = got.index(b'stco') + 12
                    a, b = struct.unpack('>II', got[p:p + 8])
                    self.assertEqual((got[a:a + 200], got[b:b + 300]), (frames[:200], frames[200:]))
        # 结构看不懂的视频：只按谷歌规范写（一加的相册也认），视频原样
        with open(self.mp4, 'wb') as f:
            f.write(self.video)
        motion_photo.join(self.jpg, self.mp4, dest, style='oplus')
        data = self.read(dest)
        self.assertTrue(data.endswith(self.video))
        self.assertNotIn(b'OpCamera', data)
        self.assertIn(b'Oplus_8388608', data)

    def test_other_brands(self):
        from app import motion_photo
        dest = os.path.join(self.dir, 'x' + motion_photo.SUFFIX)
        self.assertEqual([motion_photo.style_for(b) for b in ('OnePlus', 'OPPO', 'realme', 'Xiaomi', 'HONOR', 'HUAWEI', 'vivo', 'Google', '', None)],
                         ['oplus'] * 3 + ['xiaomi', 'huawei', 'huawei'] + ['google'] * 4)
        motion_photo.join(self.jpg, self.mp4, dest, style='xiaomi')
        data = self.read(dest)
        self.assertTrue(data.endswith(self.video))
        self.assertIn(f'GCamera:MicroVideoOffset="{len(self.video)}"'.encode(), data)
        motion_photo.join(self.jpg, self.mp4, dest, style='huawei')
        data = self.read(dest)
        n = len(self.video)
        self.assertEqual(data[-60:], b'v3_f0'.ljust(20) + b'0:0'.ljust(20) + f'LIVE_{n + 20}'.encode().ljust(20))
        self.assertEqual(data[-60 - n:-60], self.video)
        self.assertIn(f'Item:Semantic="MotionPhoto" Item:Length="{n + 60}"'.encode(), data)

    def test_refuse(self):
        from app import motion_photo
        with self.assertRaises(ValueError):
            motion_photo.join(self.mp4, self.mp4, os.path.join(self.dir, 'x.jpg'))
        with self.assertRaises(ValueError):
            motion_photo.join(self.jpg, self.jpg, os.path.join(self.dir, 'x.jpg'))


@needs('yt_dlp')
class DouyinLiveTest(unittest.TestCase):
    """抖音图文：网页版源码里找出实况图，和分享接口给的图片按编号对上"""
    PAGE = ('<script>self.__pace_f.push([1,"7:[{\\"awemeId\\":\\"123\\",\\"images\\":[{\\"uri\\":\\"p/a\\",\\"video\\":null},")])</script>'
            '<script>self.__pace_f.push([1,"{\\"uri\\":\\"p/b\\",\\"video\\":{\\"uri\\":\\"v0200fg\\",\\"duration\\":2900,'
            '\\"playAddr\\":[{\\"src\\":\\"https://v26-web.douyinvod.com/x\\"}]}}]}]"])</script>')

    def test_find_and_merge(self):
        page = self.PAGE.replace('")])', '"])')
        ex = core.yt().extractors
        self.assertEqual(ex.douyin_lives(page), {'p/b': {'video_id': 'v0200fg', 'duration': 2.9, 'url': 'https://v26-web.douyinvod.com/x'}})
        self.assertEqual(ex.douyin_lives(None), {})
        images = [{'uri': u, 'url_list': [f'https://p.com/{u}.jpeg'], 'width': 100, 'height': 50} for u in ('p/a', 'p/b')]
        asked = []

        def fetch(url, marks):
            asked.append((url, all(m in page for m in marks)))
            return page
        with core.new_ydl({'quiet': True}) as ydl:
            ie = ex.DouyinShareIE(ydl)
            with mock.patch.object(ex, 'page_fetch', fetch), mock.patch.object(ex, '_page_fails', 0):
                got = ie._images('123', images)
        self.assertEqual(asked, [('https://www.douyin.com/note/123', True)])
        self.assertEqual([bool(i.get('live')) for i in got], [False, True])
        info = ex.gallery_info({'id': '123', 'title': 'x'}, got)
        self.assertIn('1 段实况', core.gallery_summary(info))
        for pref, ratio in (('compat', '1080p'), ('best', 'default')):      # 看重兼容用 H.264，否则用原片；另一种做备用
            urls = core.gallery_files(info, True, None, pref)[2][1]
            self.assertTrue(urls[0].endswith('ratio=' + ratio) and 'video_id=v0200fg' in urls[0], urls)
            self.assertEqual(len(urls), 3)

    def test_give_up(self):
        """拿不到网页：照常只有图片；连着两次就歇半小时再试（软件可能在托盘里开好几天，不能一直不试）"""
        ex, n = core.yt().extractors, []
        images = [{'uri': 'p/a', 'url_list': ['https://p.com/a.jpeg']}]

        def fetch(url, marks):
            n.append(1)
            raise RuntimeError('浏览器打不开')
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ex, 'page_fetch', fetch), mock.patch.object(ex, '_page_fails', 0), \
                mock.patch.object(ex, '_page_again', 0.0):
            ie = ex.DouyinShareIE(ydl)
            for _ in range(4):
                self.assertEqual(len(ie._images('123', images)), 1)
            self.assertEqual(len(n), 2)
            ex._page_again -= 1801
            ie._images('123', images)
            self.assertEqual(len(n), 3)


@needs('yt_dlp')
class DouyinEmptyPageTest(unittest.TestCase):
    """抖音分享页：常常先给几个没有数据的空页面，要多试几次；真的没有时说实话"""
    EMPTY = '<script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":{"isSpider":false}}}</script>'
    DATA = '<script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":{"videoInfoRes":%s}}}</script>'
    pace = None

    def fetch(self, pages):
        ex, asked = core.yt().extractors, []

        def page(_self, url, *a, **k):
            asked.append(url)
            return pages[min(len(asked), len(pages)) - 1]
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ex.DouyinShareIE, '_download_webpage', page), mock.patch.object(ex.time, 'sleep'), \
                mock.patch.object(ex, '_douyin_visitor', {}), mock.patch.object(ex, '_douyin_pace', self.pace or ex._Pace(20, 4)):
            try:
                return ex.DouyinShareIE(ydl)._fetch_item('123'), len(asked)
            except Exception as e:  # noqa: BLE001
                return core.friendly_error(e)[0], len(asked)

    def test_retry(self):
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'
        self.assertEqual(self.fetch([self.EMPTY] * 5 + [good]), ({'aweme_id': '123'}, 6))
        msg, n = self.fetch([self.EMPTY])
        self.assertEqual(n, 8)
        self.assertIn('没有给出作品数据', msg)
        self.assertNotIn('已删除', msg)
        # 抖音明确说了没有这个作品：马上停，说原因
        self.assertEqual(self.fetch([self.EMPTY, self.DATA % '{"item_list":[],"filter_list":[{"detail_msg":"因作品权限或已被删除，无法观看"}]}']),
                         ('抖音未返回作品数据：因作品权限或已被删除，无法观看', 2))
        # 要求输验证码：马上停，别再请求
        msg, n = self.fetch(['<html><head><title>验证码中间页</title>'])
        self.assertEqual(n, 1)
        self.assertIn('人机验证', msg)

    def test_keep_visitor_id(self):
        """抖音第一次只发访客编号、不给数据：留着它，以后的作品（每次都是新的会话）请求一次就有"""
        ex, sent = core.yt().extractors, []
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'

        def page(ie, url, *a, **k):
            got = ie._get_cookies(url).get('ttwid')
            sent.append(got.value if got else '')
            ie._set_cookie('.iesdouyin.com', 'ttwid', got.value if got else '1%7Cabc%3D')
            return good if got else self.EMPTY
        with mock.patch.object(ex.DouyinShareIE, '_download_webpage', page), mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)), \
                mock.patch.object(ex, '_douyin_visitor', {}):
            for _ in range(3):
                with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
                    self.assertEqual(ex.DouyinShareIE(ydl)._fetch_item('123'), {'aweme_id': '123'})
        self.assertEqual(sent, ['', '1%7Cabc%3D', '1%7Cabc%3D', '1%7Cabc%3D'])

    def test_stale_visitor_id(self):
        """留着的访客编号失效了（带着它一直没有数据）：自己换一个新的，不能一直解析不了"""
        ex, sent = core.yt().extractors, []
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'

        def page(ie, url, *a, **k):
            got = ie._get_cookies(url).get('ttwid')
            sent.append(got.value if got else '')
            if not got:
                ie._set_cookie('.iesdouyin.com', 'ttwid', 'new')
            return good if got and got.value == 'new' else self.EMPTY
        with mock.patch.object(ex.DouyinShareIE, '_download_webpage', page), mock.patch.object(ex.time, 'sleep'), \
                mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)), mock.patch.object(ex, '_douyin_visitor', {'ttwid': 'old'}), \
                core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            self.assertEqual(ex.DouyinShareIE(ydl)._fetch_item('123'), {'aweme_id': '123'})
            self.assertEqual(ex._douyin_visitor, {'ttwid': 'new'})
        self.assertEqual(sent, ['old'] * 4 + ['', 'new'])

    def test_short_link(self):
        """短链接转过去的那一页就有数据：不再请求第二次；不是作品的链接说清楚"""
        ex, asked = core.yt().extractors, []
        good = self.DATA % '{"item_list":[{"aweme_id":"123","desc":"标题","images":[{"uri":"a","url_list":["https://p.com/a.jpeg"]}]}]}'
        to = {'a': ('https://www.iesdouyin.com/share/note/123/?region=CN', good), 'b': ('https://www.iesdouyin.com/share/video/123/', self.EMPTY),
              'c': ('https://www.iesdouyin.com/share/user/MS4wLj', '<html></html>'),
              'd': ('https://www.iesdouyin.com/share/mix/detail/77/', '<html></html>')}

        def opened(_ie, url, *a, **k):
            asked.append(url)
            return to[url[-1]][1], types.SimpleNamespace(url=to[url[-1]][0])

        def again(_ie, url, *a, **k):
            asked.append(url)
            return good
        with mock.patch.object(ex.DouyinShareIE, '_download_webpage_handle', opened), mock.patch.object(ex.DouyinShareIE, '_download_webpage', again), \
                mock.patch.object(ex, '_douyin_pace', ex._Pace(20, 4)), mock.patch.object(ex, '_douyin_visitor', {}), mock.patch.object(ex, 'page_fetch', None), \
                core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            ie = ex.DouyinShareIE(ydl)
            self.assertEqual(ie._real_extract('https://v.douyin.com/a')['id'], '123')
            self.assertEqual(len(asked), 1)
            self.assertEqual(ie._real_extract('https://v.douyin.com/b')['title'], '标题')
            self.assertEqual(len(asked), 3)
            with self.assertRaisesRegex(ex.ExtractorError, '不是作品'):
                ie._real_extract('https://v.douyin.com/c')
            self.assertEqual(ie._real_extract('https://v.douyin.com/d')['ie_key'], 'DouyinMix')

    def test_pace(self):
        """请求分享页：先放行一批，之后隔几秒一个；碰到验证页以后一阵子里不再请求"""
        ex = core.yt().extractors
        now, slept = [1000.0], []

        def sleep(sec):
            slept.append(round(sec, 3))
            now[0] += sec
        with mock.patch.object(ex.time, 'monotonic', lambda: now[0]), mock.patch.object(ex.time, 'sleep', sleep):
            pace = ex._Pace(5, 4)
            for _ in range(8):
                pace.wait()
            self.assertEqual(slept, [4, 4, 4])
            now[0] += 12                        # 歇了一会儿：攒下几次，又能连着来
            for _ in range(4):
                pace.wait()
            self.assertEqual(slept, [4, 4, 4, 4])
        self.pace = ex._Pace(20, 4)
        good = self.DATA % '{"item_list":[{"aweme_id":"123"}]}'
        self.assertEqual(self.fetch(['<title>验证码中间页</title>'])[1], 1)
        msg, n = self.fetch([good])
        self.assertEqual(n, 0)
        self.assertIn('人机验证', msg)
        self.pace.blocked -= ex._Pace.REST
        self.assertEqual(self.fetch([good])[1], 1)

    def test_queue(self):
        """抖音单独排队，别的网站不用等；卡片移除了就不解析；没料到的错误也要有结果"""
        ex = core.yt().extractors
        with mock.patch.dict(ex._douyin_items, {'7': (time.time(), {'aweme_id': '7'})}, clear=True):
            self.assertEqual([core.needs_queue(u) for u in (
                'https://v.douyin.com/AbCdEfGhIjK/', 'https://www.douyin.com/video/123', 'https://www.douyin.com/user/a?modal_id=123',
                'https://www.douyin.com/video/7', 'https://www.douyin.com/collection/123', 'https://www.bilibili.com/video/BV1GJ411x7h7')],
                [True, True, True, False, False, False])
        hold, seen, done = threading.Event(), [], threading.Semaphore(0)

        def run(_self, url, on_result, on_error, *a):
            seen.append(url)
            if 'douyin' in url:
                hold.wait(10)
            if 'bad' in url:
                raise ValueError('没料到')
            on_result(url, None)
        parser, errors, texts, gone = core.Parser(core_settings, lambda *a: None), [], [], set()

        def add(url):
            parser.submit(url, lambda *a: done.release(), lambda u, msg, raw: (errors.append((u, msg)), done.release()),
                          on_status=lambda u, t: texts.append((u[-1], t)), wanted=lambda: url not in gone)
        with mock.patch.object(core.Parser, '_run', run):
            dy = [f'https://www.douyin.com/video/{i}' for i in range(1, 7)]
            for u in dy + ['https://a.com/1', 'https://a.com/bad']:
                add(u)
            self.assertTrue(done.acquire(timeout=5) and done.acquire(timeout=5))        # 抖音还卡着，别的已经好了
            self.assertEqual([u for u, _ in errors], ['https://a.com/bad'])
            gone.update(dy[3:])
            hold.set()
            for _ in range(3):
                self.assertTrue(done.acquire(timeout=5))
            parser.slow.shutdown()
        self.assertEqual([u for u in seen if 'douyin' in u], dy[:3])
        self.assertEqual([t for k, t in texts if k == '1' and t != ''], ['排队中（抖音不能解析得太快）'])
        self.assertEqual(texts[-1], ('3', ''))

    def test_known_items(self):
        """合集列表里已经有视频的全部信息：公开免费的直接用，不再请求分享页"""
        ex = core.yt().extractors

        def item(aid, **kw):
            return {'aweme_id': aid, 'desc': '第一集', 'author': {'nickname': '作者', 'avatar': 'x' * 9999}, 'statistics': {'digg_count': 5},
                    'series_paid_info': {'series_paid_status': 0, 'item_price': 0}, 'status': {'is_delete': False, 'private_status': 0},
                    'video': {'play_addr': {'uri': 'v0200', 'url_list': []}, 'width': 1440, 'height': 1080, 'bit_rate': ['x'] * 99}, **kw}
        with mock.patch.dict(ex._douyin_items, clear=True):
            for a in (item('1'), item('2', series_paid_info={'series_paid_status': 1, 'item_price': 990}), item('3', status={'private_status': 1}),
                      item('4', is_charge_series=1), item('5', video={'vid': 'v2800'}), item('6', video={}, images=[{'uri': 'p/a', 'url_list': ['https://p/a.jpeg']}])):
                ex._keep_douyin_item(a)
            self.assertEqual(sorted(ex._douyin_items), ['1', '6'])
            self.assertLess(len(json.dumps(ex._douyin_items['1'][1])), 600)
            with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                    mock.patch.object(ex.DouyinShareIE, '_download_webpage', side_effect=AssertionError('不该请求分享页')):
                got = ex.DouyinShareIE(ydl)._fetch_item('1')
                self.assertEqual((got['author'], got['video']['play_addr']['uri']), ({'nickname': '作者'}, 'v0200'))
                with mock.patch.object(ex.time, 'time', return_value=time.time() + 7 * 3600), self.assertRaises(AssertionError):
                    ex.DouyinShareIE(ydl)._fetch_item('1')          # 放太久：图片地址可能过期了，重新去取

    def test_mp4_info_range(self):
        """画面信息不在文件开头 64 KB 里时，还要取哪一段"""
        rng = core.yt().extractors.mp4_info_range

        def box(kind, n, size=None):
            return struct.pack('>I4s', size or n, kind) + b'\0' * (n - 8)
        ftyp = box(b'ftyp', 32)
        self.assertEqual(rng(ftyp + box(b'moov', 65536 - 32, 209951), 20644366), (65536, 209982))      # 声音的表很长
        self.assertEqual(rng(ftyp + box(b'free', 8) + box(b'mdat', 1000, 5000), 9040), (5040, 9039))      # moov 在最后
        self.assertIsNone(rng(ftyp + box(b'moov', 500) + box(b'mdat', 100, 5000), 9999))
        self.assertIsNone(rng(ftyp + box(b'mdat', 100, 5000), 5032))        # 后面没有了
        self.assertIsNone(rng(b'\0' * 64, 1000))
        self.assertIsNone(rng(b'', None))

    def test_cover(self):
        """封面取最好的一张：作者传的原图 > 没裁过的截图 > 裁成 300×400 的；会动的不要"""
        pick = core.yt().extractors.DouyinShareIE._cover
        img = lambda uri, url: {'uri': uri, 'url_list': [url]}        # noqa: E731
        small, big, moving, shot = 'https://p/a~c5_300x400.jpeg', 'https://p/obj/a', 'https://p/obj/m', 'https://p/o~tplv-dy-360p.jpeg'
        self.assertEqual(pick({'cover': img('a', small), 'dynamic_cover': img('a', big), 'origin_cover': img('o', shot)}), big)
        self.assertEqual(pick({'cover': img('a', small), 'dynamic_cover': img('m', moving), 'origin_cover': img('o', shot)}), shot)
        self.assertEqual(pick({'cover': img('a', 'https://p/a~540.webp'), 'dynamic_cover': img('m', moving), 'origin_cover': img('o', shot)}), 'https://p/a~540.webp')
        self.assertEqual(pick({'cover': img('a', small)}), small)
        self.assertEqual(pick({'origin_cover': img('o', shot)}), shot)
        self.assertIsNone(pick({}))

    def test_which_is_original(self):
        """ratio=default 比别的档都好才叫「原画」（实测有的视频给的是 720p 的省流量版）"""
        ex = core.yt().extractors
        small, mid, big = (1440, 1080, 'h264', 45 << 20), (960, 720, 'h264', 30 << 20), (1440, 1080, 'h264', 494 << 20)

        def rows(**by_ratio):
            with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl, \
                    mock.patch.object(ex.DouyinShareIE, '_probe', lambda _s, _a, _u, ratio: (lambda v: (v[3], v[:3]) if v else (None, b''))(by_ratio.get('r' + ratio))), \
                    mock.patch.object(ex, 'probe_mp4_header', lambda head: head):
                return [(f['format_id'], f['format_note']) for f in ex.DouyinShareIE(ydl)._extract_formats('1', {'play_addr': {'uri': 'v'}})]
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=big), [('720p', None), ('1080p', None), ('original', '原画')])
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=small), [('720p', None), ('original', '原画')])      # 同一个文件
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=(960, 720, 'h265', 15 << 20)), [('720p', None), ('1080p', None), ('default', None)])
        self.assertEqual(rows(r720p=mid, r1080p=small, rdefault=(1440, 1080, 'h265', 15 << 20)), [('720p', None), ('1080p', None), ('default', None)])
        self.assertEqual(rows(rdefault=mid), [('original', '原画')])

    def test_original_is_separate(self):
        """「原画」和同分辨率的网页版各列一行"""
        fmt = {'ext': 'mp4', 'vcodec': 'h264', 'acodec': 'aac', 'width': 1440, 'height': 1080}
        info = {'duration': 230, 'extractor_key': 'DouyinShare', 'formats': [
            {**fmt, 'format_id': '720p', 'url': 'a', 'width': 960, 'height': 720, 'filesize': 32 << 20},
            {**fmt, 'format_id': '1080p', 'url': 'b', 'filesize': 43 << 20}, {**fmt, 'format_id': 'original', 'format_note': '原画', 'url': 'c', 'filesize': 494 << 20}]}
        self.assertEqual([o.format for o in core.build_options(info) if o.kind == 'video'], ['original', '1080p', '720p'])


@needs('yt_dlp')
class WeixinChannelsTest(unittest.TestCase):
    """视频号：分享链接 → 元宝给观看凭证 → 播放网页的接口给视频地址"""
    LINK = 'https://weixin.qq.com/sph/AbCdEf123'
    PLAY = 'https://channels.weixin.qq.com/finder-preview/pages/feed?entry_card_type=48&token=TOKEN%2B1&eid=export%2FabcDEF'
    FEED = {'description': '第一行\n第二行 #话题', 'createtime': 1795313226, 'favCountFmt': '2.9万', 'likeCountFmt': '3115',
            'commentCountFmt': '10万+', 'coverUrl': 'https://finder.video.qq.com/cover', 'picInfo': [],
            'h264VideoInfo': {'videoUrl': 'https://finder.video.qq.com/v?c=264'}, 'h265VideoInfo': {'videoUrl': 'https://finder.video.qq.com/v?c=265'}}

    @staticmethod
    def head(codec):
        import struct
        mvhd = b'\0\0\0\x6cmvhd' + bytes(4) + struct.pack('>IIII', 0, 0, 1000, 14397)
        tkhd = b'\0\0\0\x5ctkhd' + bytes(40) + struct.pack('>ii', 0x10000, 0) + bytes(28) + struct.pack('>II', 576 << 16, 1024 << 16)
        return mvhd + tkhd + b'\0\0\0\x60stsd' + bytes(8) + b'\0\0\0\x50' + codec

    def run_ie(self, url=LINK, feed=None, token='x', yuanbao=None, codecs=('h264', 'h265')):
        asked = []

        def download_json(ie, url, video_id, note=None, data=None, headers=None, **kw):
            body = json.loads(data)
            asked.append((url, body, headers))
            if 'yuanbao' in url:
                return yuanbao if yuanbao is not None else {'code': 0, 'data': {'playable_url': self.PLAY}}
            return {'data': {'authorInfo': {'nickname': '作者'}, 'feedInfo': self.FEED if feed is None else feed}, 'errCode': 0}

        def request_webpage(ie, url, video_id, note=None, errnote=None, fatal=True, headers=None, **kw):
            codec = 'h' + url[-3:]
            if codec not in codecs:
                return False
            return types.SimpleNamespace(headers={'Content-Range': 'bytes 0-65535/1084591'},
                                         read=lambda n: self.head({'h264': b'avc1', 'h265': b'hvc1'}[codec]))
        ex = core.yt().extractors
        with core.new_ydl({'quiet': True, 'no_warnings': True, 'logger': core._Logger()}) as ydl:
            ie = ex.WeixinChannelsIE(ydl)
            if token:
                ie._set_cookie('.tencent.com', 'hy_token', token)
            with mock.patch.object(ex.WeixinChannelsIE, '_download_json', download_json), \
                    mock.patch.object(ex.WeixinChannelsIE, '_request_webpage', request_webpage):
                return ie._real_extract(url), asked

    def test_video(self):
        info, asked = self.run_ie()
        self.assertEqual(asked[0][1], {'type': 'video_channel_url', 'url': self.LINK, 'scene': 1})
        self.assertEqual(asked[1][1], {'baseReq': {'generalToken': 'TOKEN+1'}, 'exportId': 'export/abcDEF'})
        self.assertTrue(asked[1][2]['Referer'].startswith('https://channels.weixin.qq.com/'))       # 不带来源页就是 401
        self.assertEqual((info['title'], info['uploader'], info['like_count'], info['comment_count'], info['duration'], info['webpage_url']),
                         ('第一行 第二行 #话题', '作者', 29000, 100000, 14.397, self.LINK))
        self.assertEqual([(f['format_id'], f['width'], f['height'], f['vcodec'], f['filesize']) for f in info['formats']],
                         [('h264', 576, 1024, 'h264', 1084591), ('h265', 576, 1024, 'h265', 1084591)])
        # 换一个人分享（短码不同）：还是同一个视频
        self.assertEqual(self.run_ie('https://channels.weixin.qq.com/finder-preview/pages/sph?id=ZZZ999')[0]['id'], info['id'])
        # 元宝给的播放网页地址直接粘贴：不用再问元宝，也不用登录
        info, asked = self.run_ie(self.PLAY, token='')
        self.assertEqual(len(asked), 1)
        self.assertEqual([f['format_id'] for f in self.run_ie(codecs=('h264',))[0]['formats']], ['h264'])       # H.265 列了地址却没有文件

    def test_pictures(self):
        info, _ = self.run_ie(feed={'mediaType': 2, 'description': '', 'picInfo': [{'url': 'https://finder.video.qq.com/1'}, {'url': 'https://finder.video.qq.com/2'}]})
        self.assertEqual((len(info['vd_gallery']), info['title']), (2, '作者的作品'))

    def test_errors(self):
        from app import site_login
        for kw, login, word in (({'token': ''}, True, '第一次解析'), ({'yuanbao': {'error': {'code': '20000'}}}, True, '过期'),
                                ({'yuanbao': {'code': 9, 'msg': '请求太频繁'}}, False, '请求太频繁'),
                                ({'yuanbao': {'data': {'playable_url': ''}}}, False, '没有找到'), ({'feed': {}}, False, '没有返回'),
                                ({'url': 'https://channels.weixin.qq.com/web/pages/feed?eid=export/x'}, False, '复制链接')):
            with self.assertRaises(Exception) as cm:
                self.run_ie(**kw)
            self.assertIn(word, str(cm.exception))
            self.assertEqual(core.needs_login(str(cm.exception)), login, kw)
        self.assertEqual(site_login.for_url(self.LINK).key, 'tencent.com')
        self.assertNotEqual((site_login.for_url('https://weixin.qq.com/') or site_login.SITES[0]).key, 'tencent.com')


class XiaoHongShuLinkTest(unittest.TestCase):
    """小红书 App 分享出来的短链接换过域名（xhslink.com → xhslink.cn）：都要认，不然会一路跳到登录页，报「暂不支持这个网站」"""

    def test_short_links(self):
        from app.extractors import XiaoHongShuNoteIE as IE
        note = '65f0a1b2c3d4e5f607182930'
        for url in ('https://xhslink.com/AbCdEf', 'http://xhslink.com/a/AbCdEfGh', 'https://xhslink.cn/o/AbCdEfGhIjK', 'https://www.xhslink.cn/m/Ab-Cd_1',
                    f'https://www.xiaohongshu.com/explore/{note}', f'https://www.xiaohongshu.com/discovery/item/{note}?xsec_token=x'):
            self.assertTrue(IE.suitable(url), url)
        for url in ('https://xhslink.com/', 'https://xhslink.cn.evil.com/o/a', 'https://xhslink.net/o/a', 'https://www.xiaohongshu.com/explore'):
            self.assertFalse(IE.suitable(url), url)


class SubtitlePickTest(unittest.TestCase):
    """选哪几种字幕、没写大小的声音怎么算（TED 上发现的）"""

    @staticmethod
    def info(*langs, **kw):
        return {'subtitles': {x: [{'url': 'u', 'ext': 'srt'}] for x in langs}, **kw}

    def test_case(self):
        """TED 的语言代码全是小写"""
        self.assertEqual(core.pick_subtitles(self.info('pt-br', 'en', 'zh-cn', 'zh-tw', language='en')), (['zh-cn', 'en'], []))
        self.assertEqual(core.pick_subtitles(self.info('en', 'zh_TW', language='en')), (['zh_TW', 'en'], []))
        self.assertEqual(core.pick_subtitles(self.info('zh-Hant', 'zh-Hans', 'ja', language='ja')), (['zh-Hans', 'ja'], []))
        self.assertEqual(core.pick_subtitles(self.info('en', 'zh-cn', language='en'), 'zh'), (['zh-cn'], []))
        self.assertEqual([core.sub_name(x) for x in ('zh-cn', 'zh_TW', 'zh-Hans', 'en-US', 'pt-br', 'en-orig', 'mfe')],
                         ['简中', '繁中', '简中', '英文', '葡文', '英文', 'mfe'])

    def test_original_language(self):
        """选中的格式没写语言时，从声音那条格式上看；好几种配音、没说哪个是原声时不猜"""
        audio = {'format_id': 'a', 'vcodec': 'none', 'acodec': 'mp4a'}
        got = core.pick_subtitles(self.info('pt-br', 'en', 'zh-cn', formats=[{**audio, 'language': 'en'}, {'format_id': 'v', 'vcodec': 'avc1'}]))
        self.assertEqual(got, (['zh-cn', 'en'], []))
        dubbed = [{**audio, 'language': 'fr', 'language_preference': -1}, {**audio, 'language': 'en-US', 'language_preference': 10}]
        self.assertEqual(core.pick_subtitles(self.info('fr', 'en', formats=dubbed)), (['en'], []))
        self.assertEqual(core._orig_lang({'formats': [{**audio, 'language': 'fr'}, {**audio, 'language': 'en'}]}), '')
        # 既有 pt 又有 pt-br：先要完全一样的
        self.assertEqual(core.pick_subtitles(self.info('pt-br', 'pt', language='pt'), 'zh_orig'), (['pt'], []))

    def test_all(self):
        """「全部」最多 20 种：中文、原语言、英文一定在里面"""
        langs = [f'x{i}' for i in range(30)] + ['en', 'ja', 'zh-cn']
        got = core.pick_subtitles(self.info(*langs, language='ja'), 'all')[0]
        self.assertEqual((got[:4], len(got)), (['zh-cn', 'ja', 'en', 'x0'], 20))
        self.assertEqual(core.pick_subtitles(self.info('en', 'fr'), 'all'), (['en', 'fr'], []))
        self.assertEqual(core.pick_subtitles(self.info('danmaku', 'live_chat'), 'all'), ([], []))

    def test_audio_size(self):
        """HLS 里单独放的声音不写码率：按 128 kbps 估，选项里的大小才和存下来的差不多"""
        hls = {'ext': 'mp4', 'protocol': 'm3u8_native', 'url': 'u'}
        info = {'duration': 1000, 'formats': [{**hls, 'format_id': 'a', 'vcodec': 'none', 'acodec': 'mp4a.40.2'},
                                              {**hls, 'format_id': 'd', 'vcodec': 'none', 'acodec': 'ec-3'},
                                              {**hls, 'format_id': 'v', 'vcodec': 'avc1', 'acodec': 'none', 'height': 360, 'width': 640, 'tbr': 800}]}
        best = core.build_options(info)[0]
        self.assertEqual((best.streams, best.size), ([('v', 100_000_000), ('a', 16_000_000)], 116_000_000))
        self.assertEqual(core._size(info['formats'][1], 1000), 0)       # 杜比的码率差很多：不猜
        self.assertEqual(core._size({'format_id': 'v', 'vcodec': 'avc1', 'height': 360}, 1000), 0)


class EmbedSubsTest(unittest.TestCase):
    """把字幕嵌入视频（2-4）：视频、声音、封面都不动，字幕按语言排好、第一条默认显示，放好后删掉单独的字幕文件"""

    FF = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'ffmpeg')

    def setUp(self):
        if not os.path.isfile(os.path.join(self.FF, 'ffmpeg.exe')):
            self.skipTest('没有 ffmpeg')
        self.dir = tempfile.mkdtemp(dir=_TMP)
        self.logs = []

    def ff(self, *args):
        subprocess.run([os.path.join(self.FF, 'ffmpeg.exe'), '-v', 'error', '-y', *args], check=True, cwd=self.dir)

    def make(self, name='片 [1080p].mp4', codec=('libx264', 'aac')):
        """和真下载的一样：先有视频，再把封面放进去（封面只有 MP4 有）"""
        self.ff('-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=10:duration=2', '-f', 'lavfi', '-i', 'sine=duration=2',
                '-pix_fmt', 'yuv420p', '-c:v', codec[0], '-c:a', codec[1], name)
        if name.endswith('.mp4'):
            self.ff('-f', 'lavfi', '-i', 'color=red:size=64x64', '-frames:v', '1', 'cover.jpg')
            self.ff('-i', name, '-i', 'cover.jpg', '-map', '0', '-map', '1', '-c', 'copy', '-disposition:v:1', 'attached_pic', 'tmp.mp4')
            os.replace(os.path.join(self.dir, 'tmp.mp4'), os.path.join(self.dir, name))
            os.remove(os.path.join(self.dir, 'cover.jpg'))
        path = os.path.join(self.dir, name)
        self.assertEqual([x['codec_type'] for x in self.streams(path)][:2], ['video', 'audio'])      # 素材本身要有画面和声音
        return path

    def sub(self, video, lang, text):
        path = f'{os.path.splitext(video)[0]}.{lang}.srt'
        with open(path, 'w', encoding='utf-8') as f:
            f.write(f'1\n00:00:00,500 --> 00:00:01,500\n{text}\n')
        return path

    def streams(self, path):
        out = subprocess.run([os.path.join(self.FF, 'ffprobe.exe'), '-v', 'error', '-show_streams', '-of', 'json', path],
                             capture_output=True, check=True).stdout
        return json.loads(out)['streams']

    def subs(self, path):
        return [x for x in self.streams(path) if x['codec_type'] == 'subtitle']

    def md5(self, path):
        return subprocess.run([os.path.join(self.FF, 'ffmpeg.exe'), '-v', 'error', '-i', path, '-map', '0:v:0', '-map', '0:a', '-c', 'copy',
                               '-f', 'streamhash', '-hash', 'md5', '-'], capture_output=True, check=True).stdout

    def embed(self, video, langs, autos=(), burned=''):
        from app.config import Settings
        m = core.DownloadManager(Settings, lambda t: None, lambda lv, msg: self.logs.append((lv, msg)))
        v = core.ParsedVideo(url='u', info={'id': '1'}, title='片', platform='X', duration=2, uploader='', options=[])
        t = core.DownloadTask(v, core.QualityOption('1080p', '1080p', 'x', 'video', streams=[('x', 0)]), self.dir)
        t.filepath, t.burned_path = video, burned
        m._embed_subs(t, list(langs), list(autos))
        return t

    def test_mp4(self):
        video = self.make()
        subs = [self.sub(video, 'zh-Hans', '你好'), self.sub(video, 'en', 'hello')]
        before = self.md5(video)
        t = self.embed(video, ['zh-Hans', 'en'], autos=['en'])
        self.assertTrue(t.subs_embedded, self.logs)
        self.assertEqual(self.md5(video), before)                       # 画面、声音一个字节都没变
        s = self.streams(video)                                         # 封面在 MP4 里不是一条轨道，ffprobe 总把它列在最后
        self.assertEqual([(x['codec_type'], x['codec_name']) for x in s],
                         [('video', 'h264'), ('audio', 'aac'), ('subtitle', 'mov_text'), ('subtitle', 'mov_text'), ('video', 'mjpeg')])
        self.assertEqual(s[4]['disposition']['attached_pic'], 1)        # 封面还在
        subs_in = self.subs(video)
        self.assertEqual([x['tags']['language'] for x in subs_in], ['chi', 'eng'])
        self.assertEqual([x['tags']['handler_name'] for x in subs_in], ['简中', '英文(自动)'])
        self.assertEqual([x['disposition']['default'] for x in subs_in], [1, 0])
        self.assertFalse([p for p in subs if os.path.exists(p)])
        self.assertEqual(os.listdir(self.dir), [os.path.basename(video)])      # 没留下临时文件
        self.sub(video, 'zh-Hans', '再来一次')                             # 重新下载：不会越放越多
        self.embed(video, ['zh-Hans'])
        self.assertEqual(len(self.subs(video)), 1)
        self.ff('-i', video, '-map', '0:s:0', 'out.srt')
        with open(os.path.join(self.dir, 'out.srt'), encoding='utf-8') as f:
            self.assertIn('再来一次', f.read())

    def test_only_burned_kept(self):
        video = self.make('片 [1080p] [弹幕版].mp4')
        self.sub(video, 'zh-CN', '你好')
        t = self.embed(video, ['zh-CN'], burned=video)
        self.assertTrue(t.subs_embedded)
        self.assertEqual([x['codec_name'] for x in self.subs(video)], ['mov_text'])

    def test_original_and_burned(self):
        video, burned = self.make(), self.make('片 [1080p] [弹幕版].mp4')
        self.sub(video, 'zh-CN', '你好')                                  # 两个都留时字幕和原视频同名
        self.embed(video, ['zh-CN'], burned=burned)
        for p in (video, burned):
            self.assertEqual([x['codec_name'] for x in self.subs(p)], ['mov_text'], p)

    def test_webm(self):
        video = self.make('片.webm', ('libvpx', 'libopus'))
        self.sub(video, 'zh-CN', '你好')
        self.embed(video, ['zh-CN'])
        self.assertEqual([x['codec_name'] for x in self.subs(video)], ['webvtt'])

    def test_failure_keeps_files(self):
        video = self.make()
        path = self.sub(video, 'en', 'x')
        with open(path, 'wb') as f:
            f.write(b'\0\1\2 not a subtitle')
        with open(video, 'rb') as f:
            before = f.read()
        t = self.embed(video, ['en'])
        self.assertFalse(t.subs_embedded)
        self.assertTrue(os.path.exists(path))
        with open(video, 'rb') as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(len(os.listdir(self.dir)), 2)
        self.assertEqual(self.logs[-1][0], 'warning')


class AndroidHintTest(unittest.TestCase):
    """手机上的报错不能写电脑版才有的位置（「设置 → 网络与登录」「程序目录」……）"""

    def test_places(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b
        errors = ['HTTP Error 403: Forbidden', 'Private video. Sign in', 'Private video', 'This video requires login', 'HTTP Error 404',
                  "Sign in to confirm you're not a bot", 'YouTube is requiring a captcha challenge before playback', 'timed out', '[Errno 13] Permission denied', 'Video unavailable',
                  'HTTP Error 429: Too Many Requests', 'No space left on device', 'geo restricted', 'Unsupported URL: x']
        saved = b._core, core.friendly_error
        b._core = core
        try:
            b._use_android_error_hints()
            self.assertIsNot(core.friendly_error, saved[1])
            for e in errors:
                for url in (None, 'https://www.youtube.com/watch?v=x', 'https://x.com/a/status/1', 'https://example.com/a'):
                    msg = core.friendly_error(Exception(e), url)[0]
                    for word in ('网络与登录', '程序目录', '下载文件夹', '代理设置', '代理地址', '内置浏览器'):
                        self.assertNotIn(word, msg, e)
            self.assertIn('设置 → 后台与网站登录 → 网站登录信息', core.friendly_error(Exception('HTTP Error 403: Forbidden'))[0])
        finally:
            b._core, core.friendly_error = saved


class PhoneLoginExpiryTest(unittest.TestCase):
    """手机版设置里「网站登录信息」那行的「已过期」：只看表示已登录的 Cookie，别的 Cookie 过期了不算"""

    def test_only_login_cookies_count(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b
        now = int(time.time())
        old, later = now - 600, now + 86400

        def jar(**kw):
            return [types.SimpleNamespace(name=n, expires=e) for n, e in kw.items()]
        self.assertEqual(b._login_expires('xiaohongshu.com', jar(acw_tc=old, web_session=later)), later)    # 统计用的过期了，登录还在
        self.assertEqual(b._login_expires('xiaohongshu.com', jar(acw_tc=later, web_session=old)), old)      # 登录真的过期了
        # 不认识的网站：看不出来，不说过期；全部过期很久了才说
        self.assertGreater(b._login_expires('example.com', jar(acw_tc=old)), now)
        self.assertEqual(b._login_expires('example.com', jar(token=None)), 0)
        self.assertLess(b._login_expires('zhihu.com', jar(z_c0=now - 90 * 86400, _xsrf=now - 60 * 86400)), now)
        self.assertEqual(b._login_expires('twitter.com', jar(auth_token=old, guest_id=later)), old)         # 就是 x.com
        self.assertEqual(b._login_expires('youtube.com', jar(SID=-1, SAPISID=old)), old)                    # -1 = 没写期限
        self.assertEqual(b._login_expires('youtube.com', jar(YSC=old, SAPISID=later)), later)



def _small_buffer(sock, addr, real=socket.socket.connect):
    """代替 socket.connect：收数据的缓冲改小。不改的话，Linux 上一条连接能堵好几 MB 软件还没收的，「服务器一共发了多少」就不准"""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
    return real(sock, addr)


class _FakeNet:
    """假的网站和网络：两个清晰度（hi / lo）和单独的声音（a），直链、HLS、DASH 三种给法。能在下到一半时出各种毛病：
    mode：'' 正常 / 'drop' 一连上就断（断网）/ 503、429 服务器忙 / 不管要什么都给登录网页（公共 Wi-Fi）：'page'、
    'bare' 没写类型的、'static' 跳转到支持分段的静态网页
    ip：手机现在的出口 IP。地址里带着解析时的 IP，对不上就 403（YouTube 这样）"""
    SIZE, SEGS, SEG = 12_000_000, 60, 20_000
    PAGE = ('<!DOCTYPE html><html><body>请先登录 Wi-Fi' + ' ' * 1500 + '</body></html>').encode()

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {q: os.urandom(self.SIZE) for q in ('hi', 'lo')}
        self.parts = {q: [bytes([i]) + os.urandom(self.SEG - 1) for i in range(self.SEGS)] for q in ('hi', 'lo', 'a')}
        self.mode, self.ip, self.refused = '', 0, 0
        self.at = []                # [(直链一共发了多少字节时, 做什么)]
        self.before = lambda q, name: None      # 每个请求回答之前
        self.gone = set()           # 服务器上没有的片
        self.cut = set()            # 一要这几片就断开（网络是好的）
        self.soft = set()           # 这几片（或者这个清晰度）给的是网页，不是 404
        self.empty = set()          # 这几片是空的
        self.init = b''             # 头部单独放（#EXT-X-MAP）
        self.tail_cut = ''          # 这个清晰度的后半截给不出来（网络是好的）
        self.hates_range = False    # 请求里有 Range 就断开
        self.page_if_range = False  # 请求里有 Range 就给网页
        self.free_list = False      # 换了出口 IP，列表（m3u8）还拿得到，只有分片 403
        self.sent = {'hi': 0, 'lo': 0, 'a': 0}
        self.asked = []
        self.srv = _Server(self.handle)
        self.srv.srv.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)      # 发数据的缓冲也改小，见 _small_buffer

    def formats(self, kind, ip=0):
        base, out = f'http://127.0.0.1:{self.srv.port}/{ip}', []
        for q in ('hi', 'lo', 'a'):
            f = {'format_id': q, 'ext': 'mp4', 'vcodec': 'none' if q == 'a' else 'avc1', 'acodec': 'mp4a'}
            if kind == 'direct':
                f.update(url=f'{base}/{q}/v.mp4', protocol='http')
            elif kind == 'hls':
                f.update(url=f'{base}/{q}/i.m3u8', protocol='m3u8_native')
            else:
                f.update(url=f'{base}/{q}/i.m3u8', protocol='http_dash_segments',
                         fragments=[{'url': f'{base}/{q}/s{i}', 'duration': 4.0} for i in range(self.SEGS)])
            out.append(f)
        return out

    @staticmethod
    def drop(h):
        h.close_connection = True
        try:
            h.connection.shutdown(2)
        except OSError:
            pass

    @staticmethod
    def reply(h, code, body=b'', ctype='video/mp4', extra=()):
        h.send_response(code)
        for k, v in (('Content-Type', ctype), ('Content-Length', str(len(body))), *extra):
            h.send_header(k, v)
        h.end_headers()

    def page(self, h, ctype, rng=''):
        m, size = re.match(r'bytes=(\d+)-(\d*)', rng), len(self.PAGE)
        a, z = (int(m[1]), min(int(m[2] or size), size - 1)) if m else (0, size - 1)
        if a >= size:
            return self.reply(h, 416, ctype=ctype)
        h.send_response(206 if m else 200)
        if ctype:
            h.send_header('Content-Type', ctype)
        h.send_header('Content-Length', str(z - a + 1))
        if m:
            h.send_header('Content-Range', f'bytes {a}-{z}/{size}')
        h.end_headers()
        h.wfile.write(self.PAGE[a:z + 1])

    def handle(self, h, _n):
        rng = h.headers.get('Range') or ''
        if h.path == '/login.html':
            return self.page(h, 'text/html', rng)
        _, ip, q, name = h.path.split('/')
        self.before(q, name)
        with self.lock:
            mode = self.mode
            self.refused += bool(mode)
            self.asked.append((q, name, rng))
        if mode == 'drop' or name in self.cut or self.hates_range and rng:
            return self.drop(h)
        if mode == 'static':
            return self.reply(h, 302, extra=[('Location', f'http://127.0.0.1:{self.srv.port}/login.html')])
        if mode in ('page', 'bare') or not mode and (name in self.soft or q in self.soft or self.page_if_range and rng):
            return self.page(h, '' if mode == 'bare' else 'text/html; charset=utf-8')
        if mode or int(ip) != self.ip and not (self.free_list and name == 'i.m3u8') or name in self.gone:
            return self.reply(h, mode or (404 if name in self.gone else 403))
        if name in self.empty:
            return self.reply(h, 200)
        if name == 'v.mp4':
            m, size = re.match(r'bytes=(\d+)-(\d*)', rng), self.SIZE
            a, z = (int(m[1]), min(int(m[2] or size), size - 1)) if m else (0, size - 1)
            body, off = memoryview(self.data[q])[a:z + 1], a
            self.reply(h, 206 if m else 200, body, extra=[('Content-Range', f'bytes {a}-{z}/{size}')] if m else ())
        else:
            off = 0
            body = self.init if name == 'init' else self.parts[q][int(name[1:])] if name[0] == 's' else (
                '#EXTM3U\n#EXT-X-TARGETDURATION:4\n' + '#EXT-X-MAP:URI="init"\n' * bool(self.init)
                + ''.join(f'#EXTINF:4,\ns{i}\n' for i in range(self.SEGS)) + '#EXT-X-ENDLIST\n').encode()
            self.reply(h, 200, body)
        for i in range(0, len(body), 65536):
            with self.lock:
                if self.mode or int(ip) != self.ip and not self.free_list or self.tail_cut == q and off + i >= self.SIZE // 2:
                    return self.drop(h)
                self.sent[q] += len(body[i:i + 65536])
                if self.at and sum(self.sent.values()) >= self.at[0][0]:
                    self.at.pop(0)[1]()
            h.wfile.write(body[i:i + 65536])


@needs('yt_dlp')
class PhoneOfflineTest(unittest.TestCase):
    """手机版下到一半网络出毛病（换 Wi-Fi、VPN 重连、服务器忙）：等一会儿接着下，已经下好的不重下、不换清晰度、一片都不能少；
    一直连不上才报错，下好的留着"""
    WAIT = '网络没有反应，正在重新连接'

    def setUp(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b
        self.b, self.net = b, _FakeNet()
        self.addCleanup(self.net.srv.close)
        self.dir = tempfile.mkdtemp(dir=_TMP)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(b._halfway.clear)
        self.stages, self.dones, self.said = [], [], 0
        self.back_after = 0         # 卡片上说了几次「正在重新连接」以后，网络恢复正常
        self.stop = lambda: False
        real, base = time.sleep, core.base_options
        core.yt()
        from yt_dlp.networking.exceptions import TransportError
        for p in (mock.patch.object(b, '_core', core), mock.patch.object(b, '_download_subs', lambda *a: []),
                  mock.patch.object(socket.socket, 'connect', _small_buffer),
                  mock.patch.object(core, 'extract', mock.Mock(side_effect=TransportError('getaddrinfo failed'))),     # 重新解析：默认连不上
                  mock.patch.object(core, '_retry_sleep', lambda n: 0.01),
                  mock.patch.object(core, 'base_options', lambda *a, **k: dict(base(*a, **k), fixup='never')),
                  mock.patch.object(time, 'sleep', lambda sec: real(min(sec, 0.01)))):
            p.start()
            self.addCleanup(p.stop)

    def say(self, stage):
        if stage == self.WAIT or stage.endswith('等一会儿接着下'):
            self.said += 1
            if self.said == self.back_after:
                self.net.mode = ''

    def run_phone(self, kind='direct', options=2, audio=False):
        size = self.net.SIZE if kind == 'direct' else self.net.SEGS * self.net.SEG

        def opt(tag, res, q):
            return core.QualityOption(tag, tag, q, 'video', res=res, streams=[(q, size)] + ([('a', size)] if audio else []))
        self.b._infos['off'] = ({'id': 'v', 'title': 'v', 'extractor': 't', 'extractor_key': 'T', 'webpage_url': 'http://x/v',
                                 'duration': 4 * self.net.SEGS, 'formats': self.net.formats(kind)},
                                [opt('1080p', 1080, 'hi'), opt('720p', 720, 'lo')][:options])
        self.addCleanup(self.b._infos.pop, 'off', None)
        return self.again()

    def again(self):
        """同一个任务接着下（暂停后继续、失败后点「重试」）"""
        outer = self

        class _Cb:
            def on_progress(self, done, total, speed, stage):
                outer.stages.append(stage)
                outer.dones.append(done)
                outer.say(stage)

            def is_cancelled(self):
                return outer.stop()
        return json.loads(self.b.download('off', 0, self.dir, _Cb()))

    def complete(self, r, kind='direct', audio=False):
        """选的那个清晰度，一个字节不少"""
        self.assertNotIn('error', r)
        self.assertEqual((r['tag'], r['fallback'], r['note']), ('1080p', '', ''))
        want = [self.net.data['hi'] if kind == 'direct' else self.net.init + b''.join(self.net.parts['hi'])] + (
            [b''.join(self.net.parts['a'])] if audio else [])
        for path, data in zip(r['files'], want, strict=True):
            with open(path, 'rb') as f:
                self.assertTrue(f.read() == data, f'{path} 的内容不对')
        self.assertFalse([x for x in self.stages if x.startswith('换成')])

    def drop_at(self, size, mode='drop'):
        self.net.at.append((size, lambda: setattr(self.net, 'mode', mode)))

    # ---------------------------------------------------------- 直链

    def test_network_comes_back(self):
        self.drop_at(6_000_000)
        self.back_after = 3
        self.complete(self.run_phone())
        self.assertLess(self.net.sent['hi'], 18_000_000)                    # 从头下的话至少要发 1800 万字节
        cut = next(i for i, d in enumerate(self.dones) if d > 3_000_000)
        self.assertGreater(min(self.dones[cut:]), 2_000_000)                # 进度没有回到 0

    def test_network_never_comes_back_then_retry(self):
        self.drop_at(6_000_000)
        with mock.patch.object(self.b, '_NET_WAIT', -1):
            r = self.run_phone()
        self.assertTrue(r['error'].startswith('网络连接失败'), r)
        self.assertTrue(self.b._half_done(self.dir))
        self.net.mode, self.dones = '', []                                  # 网络好了，用户点「重试」
        self.complete(self.again())
        self.assertLess(self.net.sent['hi'], 18_000_000)
        self.assertGreater(self.dones[0], 2_000_000)                        # 一开始就从原来的地方显示

    def test_no_network_at_the_start(self):
        """一开始就连不上：等网络好了还是选的那个清晰度、还是多连接；只断一下的也一样"""
        for says in (1, 5):
            with self.subTest(says=says):
                self.net.mode, self.back_after, self.said = 'drop', says, 0
                self.net.asked.clear()
                self.complete(self.run_phone())
                self.assertGreater(sum(r.startswith('bytes=') and r != 'bytes=0-0' for _q, _n, r in self.net.asked), 3)
                self.b._clear_dir(self.dir)

    def test_address_expires_twice(self):
        """地址绑着出口 IP：换了两次网络，其中一次重新解析时还没连上"""
        fails = [1]

        def extract(opts, url, **kw):
            if fails.pop() if fails else 0:
                from yt_dlp.networking.exceptions import TransportError
                raise TransportError('Network is unreachable')
            return {'id': 'v', 'title': 'v', 'webpage_url': url, 'formats': self.net.formats('direct', self.net.ip)}
        self.net.at += [(3_000_000, lambda: setattr(self.net, 'ip', 1)), (8_000_000, lambda: setattr(self.net, 'ip', 2))]
        with mock.patch.object(core, 'extract', extract), mock.patch.object(self.b, '_phone_options', lambda info: (info, [])):
            self.complete(self.run_phone())
        self.assertLess(self.net.sent['hi'], 18_000_000)

    def test_this_quality_cannot_be_finished(self):
        """网络是好的、就是这个清晰度的后半截给不出来：换低一档下完，不能一直等"""
        self.net.tail_cut = 'hi'
        r = self.run_phone()
        self.assertEqual((r.get('tag'), r.get('fallback')), ('720p', '1080p'), r)
        with open(r['files'][0], 'rb') as f:
            self.assertTrue(f.read() == self.net.data['lo'])

    def test_server_is_busy(self):
        for code, text in ((503, '服务器出错（503），等一会儿接着下'), (429, '请求太频繁，等一会儿接着下')):
            with self.subTest(code=code):
                self.drop_at(sum(self.net.sent.values()) + 6_000_000, code)
                self.back_after, self.said, before = 2, 0, self.net.sent['hi']
                self.complete(self.run_phone())
                self.assertIn(text, self.stages)
                self.assertLess(self.net.sent['hi'] - before, 18_000_000)
                self.b._clear_dir(self.dir)

    def test_wifi_login_page(self):
        """连上了要登录的公共 Wi-Fi：不能把登录网页存成视频，也不能盖掉下了一半的"""
        for at, mode in itertools.product((0, 6_000_000), ('page', 'bare', 'static')):
            with self.subTest(at=at, mode=mode):
                if at:
                    self.drop_at(sum(self.net.sent.values()) + at, mode)
                else:
                    self.net.mode = mode
                self.back_after, self.said, before = 2, 0, self.net.sent['hi']
                self.complete(self.run_phone())
                self.assertLess(self.net.sent['hi'] - before, 18_000_000)
                self.b._clear_dir(self.dir)

    def test_quality_is_always_a_page(self):
        """这个清晰度的地址给的总是网页（不是 Wi-Fi 的事，别的清晰度好好的）：换低一档，不能把网页存下来"""
        self.net.soft = {'hi'}
        r = self.run_phone()
        self.assertEqual((r.get('tag'), r.get('fallback')), ('720p', '1080p'), r)
        with open(r['files'][0], 'rb') as f:
            self.assertTrue(f.read() == self.net.data['lo'])

    def reparse(self, kind='direct', fails=(), have=('hi', 'lo', 'a')):
        """重新解析：前几次抛 fails 里的异常，之后给新地址（have：新的里还有哪几个格式）"""
        left, calls = list(fails), []

        def extract(opts, url, **kw):
            calls.append(url)
            if left:
                raise left.pop(0)
            return {'id': 'v', 'title': 'v', 'webpage_url': url, 'duration': 240,
                    'formats': [f for f in self.net.formats(kind, self.net.ip) if f['format_id'] in have]}
        for p in (mock.patch.object(core, 'extract', extract), mock.patch.object(self.b, '_phone_options', lambda info: (info, []))):
            p.start()
            self.addCleanup(p.stop)
        return calls

    def test_site_refuses_to_parse_again(self):
        """地址过期，重新解析时网站要验证「不是机器人」：已经下好的留着，说清楚原因，换了节点点「重试」接着下"""
        from yt_dlp.utils import DownloadError
        self.reparse(fails=[DownloadError('ERROR: [youtube] v: Sign in to confirm you are not a bot')])
        self.net.at.append((8_000_000, lambda: setattr(self.net, 'ip', 1)))
        r = self.run_phone()
        self.assertIn('拦截了当前网络', r['error'])
        self.assertTrue(self.b._half_done(self.dir))
        before = self.net.sent['hi']
        self.complete(self.again())
        self.assertLess(self.net.sent['hi'] - before, 9_000_000)

    def test_quality_is_gone_after_parsing_again(self):
        """地址过期，重新解析后没有这个清晰度了：换低一档，用的是新地址"""
        calls = self.reparse(have=('lo', 'a'))
        self.net.at.append((6_000_000, lambda: setattr(self.net, 'ip', 1)))
        r = self.run_phone()
        self.assertEqual((r.get('tag'), r.get('fallback'), len(calls)), ('720p', '1080p', 1), r)

    def test_every_quality_is_gone_after_parsing_again(self):
        """重新解析以后原来的清晰度一个都没有了：换哪一档都下不了，已经下好的要留着"""
        calls = self.reparse(have=('a',))
        self.net.at.append((8_000_000, lambda: setattr(self.net, 'ip', 1)))
        r = self.run_phone()
        self.assertIn('403', r['error'])
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.b._half_done(self.dir))
        self.net.ip, before = 0, self.net.sent['hi']        # 过一会儿又能下了，点「重试」
        self.complete(self.again())
        self.assertLess(self.net.sent['hi'] - before, 9_000_000)

    def test_range_gives_a_page(self):
        """请求里带 Range 就给网页、不带才给视频的服务器：单连接能下，不能当成登录网页"""
        self.net.page_if_range = True
        self.complete(self.run_phone())

    def test_cancel_while_parsing_again(self):
        """重新解析时网站不回应：点了取消马上停，已经下好的留着（暂停也是这样停的）"""
        hold, started = threading.Event(), threading.Event()
        self.addCleanup(hold.set)
        with mock.patch.object(core, 'extract', lambda *a, **k: started.set() or hold.wait(30)):
            self.net.at.append((6_000_000, lambda: setattr(self.net, 'ip', 1)))
            self.stop = started.is_set
            t0 = time.monotonic()
            r = self.run_phone()
        self.assertTrue(r.get('cancelled'), r)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIn(self.dir, self.b._halfway)

    def test_server_that_hates_range(self):
        """请求里有 Range 就断开的服务器：网络是好的，改用单连接下"""
        self.net.hates_range = True
        for options in (1, 2):
            with self.subTest(options=options):
                self.complete(self.run_phone(options=options))
                self.b._clear_dir(self.dir)

    def test_single_connection_can_be_resumed(self):
        """单连接下了一半的，接着下时换成多连接补剩下的"""
        with open(os.path.join(self.dir, 'v.hi.mp4.part'), 'wb') as f:
            f.write(self.net.data['hi'][:7_000_000])
        self.complete(self.run_phone())
        ranges = [rng for q, _, rng in self.net.asked if q == 'hi' and rng != 'bytes=0-0']      # 0-0：只是问文件多大
        self.assertGreaterEqual(min(int(rng[6:].split('-')[0]) for rng in ranges), 7_000_000)   # 已经有的没有再要
        self.assertGreaterEqual(min(self.dones), 7_000_000)

    # ---------------------------------------------------------- 分片

    def trap(self, seg=20, q='hi'):
        """第 seg 片正在下的时候断网；它后面的几片已经下好了，在磁盘上等着合并"""
        later, sent = threading.Event(), set()

        def before(qq, name):
            if qq != q or name[0] != 's' or self.net.mode:
                return
            sent.add(int(name[1:]))
            if seg + 4 in sent:
                later.set()
            if int(name[1:]) == seg and later.wait(5):
                self.net.mode, self.net.before = 'drop', lambda *a: None
        self.net.before = before

    def test_segments_lose_nothing(self):
        for kind in ('hls', 'dash'):
            with self.subTest(kind=kind):
                self.trap()
                self.back_after, self.said = 2, 0
                self.complete(self.run_phone(kind), kind)
                self.assertEqual(self.said, 2)
                self.b._clear_dir(self.dir)

    def test_audio_after_video_is_complete(self):
        """画面已经下完、声音刚开始时断网：画面不能重下"""
        self.trap(0, 'a')
        self.back_after = 2
        self.complete(self.run_phone('hls', audio=True), 'hls', True)
        self.assertEqual(self.net.sent['hi'], self.net.SEGS * self.net.SEG + len(self.playlist()))
        self.assertEqual(self.net.sent['lo'], 0)

    def playlist(self):
        return '#EXTM3U\n#EXT-X-TARGETDURATION:4\n' + ''.join(f'#EXTINF:4,\ns{i}\n' for i in range(self.net.SEGS)) + '#EXT-X-ENDLIST\n'

    def test_segments_behind_login_page(self):
        """下到第 20 片时连上了要登录的 Wi-Fi，之后每个请求（m3u8 也是）都回登录网页：不能混进视频里，也不能当成下完了"""
        def before(_q, name):
            if name == 's20' and not self.said:
                self.net.mode = 'page'
        for kind in ('hls', 'dash'):
            with self.subTest(kind=kind):
                self.net.before, self.back_after, self.said = before, 2, 0
                self.complete(self.run_phone(kind), kind)
                self.b._clear_dir(self.dir)

    def test_bad_segment_is_still_skipped(self):
        """网络是好的、就是某一片下不下来：跳过它，把别的都下完，并告诉用户（断网时不跳过，见上面几个）"""
        for kind in ('hls', 'dash'):
            for why, note in (('gone', '服务器上缺了 1 小段视频（约 4 秒），已跳过'),
                              ('cut', '有 1 小段视频（约 4 秒）一直下不下来，已跳过；想要完整的可以过会儿重新下载')):
                with self.subTest(kind=kind, why=why):
                    self.net.gone, self.net.cut = {'s12'} if why == 'gone' else set(), {'s12'} if why == 'cut' else set()
                    r = self.run_phone(kind)
                    self.assertEqual((r.get('tag'), r.get('note')), ('1080p', note), r)
                    with open(r['files'][0], 'rb') as f:
                        self.assertTrue(f.read() == b''.join(p for i, p in enumerate(self.net.parts['hi']) if i != 12))
                    self.b._clear_dir(self.dir)

    def test_segment_is_a_page_or_empty(self):
        """缺的那一片给的是网页（跳到首页）、或者是空的，不是 404：也跳过，不能当成断网一直等"""
        for kind, what in itertools.product(('hls', 'dash'), ('soft', 'empty')):
            with self.subTest(kind=kind, what=what):
                self.net.soft, self.net.empty = set(), set()
                setattr(self.net, what, {'s55'})
                r = self.run_phone(kind)
                self.assertEqual((r.get('tag'), r.get('note')), ('1080p', '有 1 小段视频（约 4 秒）一直下不下来，已跳过；想要完整的可以过会儿重新下载'), r)
                with open(r['files'][0], 'rb') as f:
                    self.assertTrue(f.read() == b''.join(p for i, p in enumerate(self.net.parts['hi']) if i != 55))
                self.b._clear_dir(self.dir)

    def test_header_segment_is_not_repeated(self):
        """头部单独放的 HLS（fMP4）：断网，刚连上又断一次。头部不能重复，前面下好的也不能再来一遍"""
        self.net.init = b'\0\0\0\x18ftypINIT' + os.urandom(100)
        for times in (1, 2):
            with self.subTest(times=times):
                cuts, self.said = [], 0

                def before(_q, name):
                    if name == 's24' and len(cuts) < 1 or name[0] == 's' and len(cuts) == 1 < times and self.said:
                        cuts.append(name)
                        self.net.mode = 'drop'

                def say(stage):
                    if stage == self.WAIT:
                        self.said += 1
                        self.net.mode = ''
                self.net.before = before
                with mock.patch.object(self, 'say', say):
                    self.complete(self.run_phone('hls'), 'hls')
                self.assertEqual(len(cuts), times)
                self.b._clear_dir(self.dir)

    def test_expired_segments_without_network(self):
        """换了出口 IP、分片全是 403，重新解析连着好几次没连上：等网络，不能清空换清晰度。
        列表还拿得到的也一样：列表给，不等于分片给"""
        from yt_dlp.networking.exceptions import TransportError
        for kind, free, fails in (('hls', False, 3), ('dash', False, 3), ('hls', True, 8), ('dash', True, 8)):
            with self.subTest(kind=kind, free=free):
                self.net.ip, self.net.before, self.net.free_list = 0, lambda q, name: name == 's20' and setattr(self.net, 'ip', 1), free
                calls = self.reparse(kind, [TransportError('Network is unreachable')] * fails)
                self.complete(self.run_phone(kind), kind)
                self.assertEqual(len(calls), fails + 1)
                self.b._clear_dir(self.dir)

    def test_empty_segments_for_a_while(self):
        """服务器有几秒给的分片全是空的：等一会儿接着下，不能当成这几片坏了"""
        def say(stage):
            if stage == self.WAIT:
                self.said += 1
                if self.said == 2:
                    self.net.empty = set()
        every = {f's{i}' for i in range(self.net.SEGS)}
        for kind in ('hls', 'dash'):
            with self.subTest(kind=kind), mock.patch.object(self, 'say', say):
                self.said, self.net.empty = 0, set()
                self.net.before = lambda q, name: name == 's20' and not self.said and setattr(self.net, 'empty', every)
                self.complete(self.run_phone(kind), kind)
                self.assertGreaterEqual(self.said, 2)
                self.b._clear_dir(self.dir)

    def test_clip_of_expired_segments(self):
        """只下一段（DASH）时地址过期：重新解析以后能接着下完"""
        calls = self.reparse('dash')
        self.net.ip = 1
        self.b._infos['off'] = ({'id': 'v', 'title': 'v', 'webpage_url': 'http://x/v', 'duration': 240, 'formats': self.net.formats('dash')},
                                [core.QualityOption('1080p', '1080p', 'hi', 'video', res=1080, streams=[('hi', 1)])])
        self.addCleanup(self.b._infos.pop, 'off', None)
        cb = types.SimpleNamespace(on_progress=lambda *a: None, on_retry=lambda *a: None, is_cancelled=lambda: False)
        r = json.loads(self.b.clip_prepare('off', 0, 10, 130, self.dir, cb))
        self.assertEqual((r.get('error'), len(calls)), (None, 1))

    def test_network_lost_before_the_first_segment(self):
        """刚拿到 m3u8 就断网，一片都还没下成：等网络好了接着下，不换清晰度"""
        self.net.before = lambda q, name: name[0] == 's' and not self.said and setattr(self.net, 'mode', 'drop')
        self.back_after = 2
        self.complete(self.run_phone('hls'), 'hls')

    def test_playlist_fails_once(self):
        self.net.mode, self.back_after = 'drop', 1
        self.complete(self.run_phone('hls'), 'hls')

    def test_missing_segments_are_still_told_after_pause(self):
        """跳过了一片以后暂停过（流量保护会自动暂停），下完还是要告诉用户缺了多少"""
        self.net.gone, pause = {'s12'}, []
        self.net.before = lambda q, name: pause.append(1) if name == 's40' else None
        self.stop = lambda: bool(pause)
        r = self.run_phone('hls')
        self.assertTrue(r.get('cancelled'), r)
        self.stop = lambda: False
        r = self.again()
        self.assertEqual((r.get('tag'), r.get('note')), ('1080p', '服务器上缺了 1 小段视频（约 4 秒），已跳过'), r)
        self.assertFalse(self.b._halfway)


class AndroidMultiVideoTest(unittest.TestCase):
    """手机版：一个链接里有好几个完整的视频（一条推文里的几个视频 / 动图）要直接变成几个解析结果，
    不能再弹出一个点了也解析不出来的选集；YouTube 播放列表这种只有地址的照旧弹选集"""

    def test_full_entries_become_videos(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b

        class _Ydl:
            @staticmethod
            def sanitize_info(info, remove=False):
                return dict(info)

        class _Core:
            @staticmethod
            def yt():
                return type('yt', (), {'YoutubeDL': _Ydl})

            @staticmethod
            def platform_name(info):
                return 'YouTube'

        saved = (b._core, b._video_result)
        b._core = _Core
        b._video_result = lambda info, url, s, logger, probe=True: {'key': info['id'], 'probe': probe}
        try:
            tweet = {'title': '推文', 'entries': [
                {'id': 'a', 'url': 'https://video.twimg.com/tweet_video/a.mp4', 'formats': [{'ext': 'mp4'}]},
                {'id': 'b', 'url': 'https://video.twimg.com/tweet_video/b.mp4', 'formats': [{'ext': 'mp4'}]},
                None]}
            r = b._playlist_result(tweet, 'https://x.com/u/status/1', None, None)
            self.assertEqual([v['key'] for v in r['videos']], ['a', 'b'])
            self.assertFalse(any(v['probe'] for v in r['videos']))     # 每个视频不再去查所属合集
            self.assertNotIn('playlist', r)
            flat = {'title': '播放列表', 'entries': [
                {'_type': 'url', 'id': 'v1', 'url': 'https://www.youtube.com/watch?v=v1', 'ie_key': 'Youtube'},
                {'_type': 'url', 'id': 'v2', 'url': 'https://www.youtube.com/watch?v=v2', 'ie_key': 'Youtube'}]}
            r = b._playlist_result(flat, 'https://www.youtube.com/playlist?list=x', None, None)
            self.assertNotIn('videos', r)
            self.assertEqual([e['url'] for e in r['playlist']['entries']],
                             ['https://www.youtube.com/watch?v=v1', 'https://www.youtube.com/watch?v=v2'])
            self.assertIn('error', b._playlist_result({'entries': []}, 'u', None, None))
        finally:
            b._core, b._video_result = saved


class TelegramRoutingTest(unittest.TestCase):
    """Telegram 链接交给 Telegram 部分（不交给视频解析）；文件夹名、卡片的键。"""

    def test_tg_urls(self):
        from app import tg as tg_ui
        for u in ('https://t.me/zsygr222', 'https://t.me/zsygr222/3894', 't.me/s/durov/1', 'https://telegram.me/x_y',
                  'https://t.me/+AbCdEfGhIjKl', 'https://t.me/joinchat/AbCdEfGhIjKl', 'https://t.me/c/123/45'):
            self.assertTrue(tg_ui.is_tg_url(u), u)
        for u in ('https://t.me/addstickers/abc', 'https://t.me/share/url?url=x', 'https://www.youtube.com/watch?v=1',
                  'https://example.com/t.me/x'):
            self.assertFalse(tg_ui.is_tg_url(u), u)
        self.assertTrue(tg_ui.has_tg_link('这是频道：https://t.me/zsygr222（51w订阅者）'))
        self.assertFalse(tg_ui.has_tg_link('https://b23.tv/abc'))
        # 粘贴的整段文字里，Telegram 链接不能被当成视频链接去解析
        urls = [u for u in core.extract_urls('看 https://t.me/zsygr222/3894 和 https://b23.tv/abc') if not tg_ui.is_tg_url(u)]
        self.assertEqual(urls, ['https://b23.tv/abc'])

    def test_keys_and_dir_names(self):
        from app import tg as tg_ui
        self.assertEqual(tg_ui.link_key({'username': 'ZsyGR222'}), 'u:zsygr222/0')
        self.assertEqual(tg_ui.link_key({'username': 'a', 'post': 5}), 'u:a/5')
        self.assertEqual(tg_ui.link_key({'channel': 42}), 'c:42/0')
        self.assertEqual(tg_ui.safe_dir_name('a/b:c*?.'), 'a b c')
        self.assertEqual(tg_ui.safe_dir_name('CON'), '_CON')
        self.assertEqual(tg_ui.safe_dir_name(''), 'Telegram 频道')
        self.assertEqual(len(tg_ui.safe_dir_name('长' * 100)), 60)

    def test_history_has_telegram_section(self):
        from app import history
        h = history.History(os.path.join(_TMP, 'tg-history.db'))
        names = {s['name'] for s in h.sections() if s.get('builtin')}
        self.assertIn('Telegram', names)
        h.add_parse(history.PAN, 'tg:123', '某频道', 'Telegram', '', 'https://t.me/x', '视频 3', 3, 0)
        sec = next(s for s in h.sections() if s.get('platform') == 'telegram')
        self.assertTrue(any(r['pkey'] == 'tg:123' for r in h.parses(section=sec['id'])))
        # 从 2.5.x（数据库版本 4，没有 Telegram 分区）升级：打开时补上
        h.conn.execute("DELETE FROM sections WHERE platform='telegram'")
        h.conn.execute('PRAGMA user_version=4')
        h.conn.commit()
        h.conn.close()
        h = history.History(os.path.join(_TMP, 'tg-history.db'))
        self.assertTrue(any(s.get('platform') == 'telegram' for s in h.sections()))
        h.conn.close()


class LogSafeTest(unittest.TestCase):
    def test_redact(self):
        """日志是让用户复制给别人看的：登录信息、签名参数、用户名都要打码，别的照样看得清"""
        from app import logsafe
        s = logsafe.redact('https://pan.baidu.com/api/list?dir=/a&bdstoken=T0K&sekey=K%2Be&num=100 '
                           'https://x/y?st=S1&uniID=99&design=ok C:\\Users\\Somebody\\x Cookie: a=1; b=2')
        for secret in ('T0K', 'K%2Be', 'S1', '99', 'Somebody', 'a=1'):
            self.assertNotIn(secret, s)
        for keep in ('dir=/a', 'num=100', 'design=ok', 'bdstoken=***', '%USERPROFILE%'):
            self.assertIn(keep, s)


class HelpGuideTest(unittest.TestCase):
    """新手帮助（长期要求：每次改功能都要同步帮助，使用文档/新手帮助.md 里有同样一份）"""

    def test_doc_is_in_sync(self):
        import gen_help
        self.assertEqual(gen_help.read_doc(), help_guide.markdown(),
                         '使用文档/新手帮助.md 不是最新的：运行 .venv\\Scripts\\python.exe tools\\gen_help.py')

    def test_doc_contents_links(self):
        """开头的目录：每一条都能跳到下面的标题，没有两个标题撞在一起"""
        titles = [e['t'] for e in (*help_guide.USAGE, *help_guide.FAQ)] + ['用法', '常见问题', '新手帮助']
        anchors = [help_guide.anchor(t) for t in titles]
        self.assertEqual(len(anchors), len(set(anchors)))
        self.assertEqual(help_guide.anchor('YouTube 提示人机验证（not a bot）/ 要登录 / 只有 360p'),
                         'youtube-提示人机验证not-a-bot-要登录--只有-360p')       # 和 GitHub 生成的一样
        doc = help_guide.markdown()
        for t in titles[:-3]:
            self.assertIn(f'- [{t}](#{help_guide.anchor(t)})', doc)
            self.assertIn(f'\n### {t}\n', doc)

    def test_every_entry_has_text_and_both_ends_have_content(self):
        for entries in (help_guide.TOUR, help_guide.USAGE, help_guide.FAQ):
            for e in entries:
                self.assertTrue(e.get('t'), e)
                self.assertTrue(e.get('both') or e.get('pc') or e.get('phone'), e['t'])
                self.assertFalse(e.get('both') and (e.get('pc') or e.get('phone')), f'{e["t"]}：both 和 pc/phone 只能二选一')
        for platform in ('pc', 'phone'):
            self.assertEqual(len(help_guide.items(help_guide.TOUR, platform)), 4)
            self.assertGreater(len(help_guide.items(help_guide.USAGE, platform)), 10)
            self.assertGreater(len(help_guide.items(help_guide.FAQ, platform)), 10)
            data = json.loads(help_guide.as_json(platform))
            self.assertEqual(data['qq'], '1139904997')
            # 分组显示：一条不多、一条不少，最常遇到的在最前面
            shown = [tuple(e) for _title, entries in data['groups'] for e in entries]
            self.assertEqual(sorted(shown), sorted(help_guide.items(help_guide.USAGE + help_guide.FAQ, platform)))
            self.assertEqual([e[0] for e in data['groups'][0][1]], list(help_guide.TOP))

    def test_failed_cards_point_to_real_entries(self):
        """卡片上「看详细步骤」打开的那一条，电脑版、手机版都要有；手机版的字里不能出现电脑版才有的位置"""
        from app import explain as e
        for w, title in ((e.Why('要登录 TikTok 才能看', 'x', e.LOGIN, 'tiktok.com'), help_guide.LOGIN), (e.Why('这条推文里没有找到视频', 'x', '', 'x.com'), help_guide.X_VIDEO),
                         (e.Why('连不上 X', 'x', e.PROXY), help_guide.PROXY), (e.Why('网络连接失败', 'x'), help_guide.PROXY), (e.Why('没有解析出来', 'x'), help_guide.FAIL),
                         (e.Why('YouTube 拦住了当前的网络', 'x', e.LOGIN, 'youtube.com'), help_guide.YT_BOT), (e.Why('解析视频号', 'x', e.LOGIN, 'tencent.com'), help_guide.CHANNELS),
                         (e.Why('要登录 B站 才能看', 'x', e.LOGIN, 'bilibili.com'), help_guide.BILI), (e.Why('加了密', 'x', dead=True), '')):
            self.assertEqual(w.help, title, w)
            for platform in ('pc', 'phone'):
                self.assertTrue(not title or help_guide.find(title, platform), (title, platform))
        for entry in help_guide.TOUR + help_guide.USAGE + help_guide.FAQ:
            self.assertNotRegex(entry.get('phone') or '', '网络与登录|左下角头像菜单', entry['t'])
            self.assertNotRegex(entry.get('pc') or '', '网站登录信息|后台与网站登录|网盘与 Telegram', entry['t'])

    def test_search_matches_all_words(self):
        self.assertTrue(help_guide.matches('网盘下载很慢', '百度 **非会员** 限速', '百度 非会员'))
        self.assertFalse(help_guide.matches('网盘下载很慢', '百度非会员限速', '百度 夸克'))
        self.assertTrue(help_guide.matches('X 提示要登录', '', 'x'))
        self.assertTrue(help_guide.matches('任何标题', '正文', ''))


class GalleryPickTest(unittest.TestCase):
    """图文帖只下勾选的几张（1-5）：序号不变、单独一张也放进文件夹"""

    def _info(self, n, live=()):
        imgs = [{'url': f'https://img.example.com/{i}.jpg', 'ext': 'jpg', 'thumb': f'https://img.example.com/{i}_s.webp',
                 **({'live': {'url': f'https://v.example.com/{i}.mp4', 'ext': 'mp4'}} if i in live else {})}
                for i in range(1, n + 1)]
        return {'id': 'g1', 'title': '图文标题', 'vd_gallery': imgs, 'extractor_key': 'Test', 'webpage_url': 'https://e/g1'}

    def test_files_follow_pick(self):
        info = self._info(12, live=(3,))
        self.assertEqual([j[0] for j in core.gallery_files(info, True, (2, 3, 11))], [2, 3, 3, 11])
        self.assertEqual([j[0] for j in core.gallery_files(info, False, (2, 3, 11))], [2, 3, 11])
        self.assertEqual(len(core.gallery_files(info, True)), 13)
        items = core.gallery_items(info)
        self.assertEqual(items[2]['i'], 3)
        self.assertTrue(items[2]['live'])
        self.assertEqual(items[0]['thumb'], 'https://img.example.com/1_s.webp')

    def test_label_follows_pick(self):
        """选了 2 张，清晰度框就不能还写「全部 12 张图片」"""
        info = self._info(12, live=(3, 4))
        live, only = (o.label for o in core.gallery_options(info)[:2])
        self.assertEqual(live, '全部 12 张图片 + 2 段实况视频 · JPG')
        self.assertEqual(core.picked_label(live, info, None), live)
        self.assertEqual(core.picked_label(live, info, (2, 3)), '所选 2 张图片 + 1 段实况视频 · JPG')
        self.assertEqual(core.picked_label(live, info, (1, 2)), '所选 2 张图片（都没有实况视频） · JPG')
        self.assertEqual(core.picked_label(only, info, (2, 3)), '所选 2 张图片（不要实况视频） · JPG')

    @needs('yt_dlp')
    def test_paths_keep_numbers_and_folder(self):
        info = self._info(12)
        with core.new_ydl({'quiet': True}) as ydl:
            tmpl = os.path.join(_TMP, '%(title)s [%(id)s].%(ext)s')
            jobs = core.gallery_files(info, True, (7,))
            paths, target = core.gallery_paths(ydl, info, info['title'], tmpl, jobs)
            self.assertEqual(os.path.basename(paths[0]), '图文标题_07.jpg')       # 只选一张也放进文件夹、保留序号
            self.assertTrue(os.path.isdir(target) or target.endswith('[g1]'))
            one = self._info(1)
            paths, target = core.gallery_paths(ydl, one, one['title'], tmpl, core.gallery_files(one, True))
            self.assertEqual(paths, [target])                                   # 帖子本来只有一张：一个文件
            self.assertTrue(paths[0].endswith('.jpg'))


class QrImportTest(unittest.TestCase):
    """识别图片里的二维码（1-6）"""

    @needs('PySide6', 'zxingcpp', 'segno')
    def test_decode_generated_qr(self):
        import io

        import segno
        from PySide6.QtGui import QImage
        from app import qr_import
        buf = io.BytesIO()
        segno.make('https://pan.baidu.com/p/s/1AbCdEf?pwd=ab12', error='m').save(buf, kind='png', scale=6, border=4)
        img = QImage.fromData(buf.getvalue())
        self.assertFalse(img.isNull())
        texts = qr_import.decode_qimage(img)
        self.assertEqual(texts, ['https://pan.baidu.com/p/s/1AbCdEf?pwd=ab12'])
        text, msg, kind = qr_import.explain(texts)
        self.assertEqual(text, texts[0])
        self.assertEqual(kind, 'ok')
        self.assertTrue(core_pan_url(texts[0]))

    def test_explain_non_link_and_empty(self):
        from app import qr_import
        text, msg, kind = qr_import.explain(['WIFI:S:home;T:WPA;P:secret;;'])
        self.assertEqual(text, '')
        self.assertIn('不是链接', msg)
        text, msg, kind = qr_import.explain([])
        self.assertIn('没有找到二维码', msg)


def core_pan_url(url):
    from app import pan
    return pan.is_pan_url(url)


class BiliSeasonPagesTest(unittest.TestCase):
    """B站 合集里某一集有分P时展开（1-8）"""

    def test_expand_multi_page_episode(self):
        from app import collection
        eps = [
            {'bvid': 'BV1aaaaaaaaa', 'title': '第一集', 'arc': {'duration': 60}, 'pages': [{'page': 1, 'part': 'x', 'duration': 60}]},
            {'bvid': 'BV1bbbbbbbbb', 'title': '第二集', 'pages': [{'page': 1, 'part': '上', 'duration': 30},
                                                                {'page': 2, 'part': '下', 'duration': 40}]},
        ]
        entries = collection._season_entries(eps)
        self.assertEqual([e['id'] for e in entries], ['BV1aaaaaaaaa', 'BV1bbbbbbbbb_p1', 'BV1bbbbbbbbb_p2'])
        self.assertNotIn('group', entries[0])
        self.assertEqual(entries[2]['group'], '第二集')
        self.assertEqual((entries[2]['no'], entries[2]['p']), (2, 2))
        self.assertEqual(entries[2]['url'], 'https://www.bilibili.com/video/BV1bbbbbbbbb/?p=2')
        col = {'kind': '合集', 'entries': entries, 'current': 2, 'episodes': 2}
        self.assertEqual(collection.position(col), '2/2 · P2')
        col['current'] = 0
        self.assertEqual(collection.position(col), '1/2')
        col['current'] = -1
        self.assertEqual(collection.position(col), '2 个')

    def test_page_from_short_link(self):
        from app import collection
        self.assertEqual(collection._page_of('https://b23.tv/abc', {'id': 'BV1MAaP6zEtP_p4'}), '4')
        self.assertEqual(collection._page_of('https://b23.tv/abc', {'webpage_url': 'https://www.bilibili.com/video/BV1/?p=3'}), '3')
        self.assertEqual(collection._page_of('https://www.bilibili.com/video/BV1/?p=2', {'id': 'BV1_p9'}), '2')
        self.assertEqual(collection._page_of('https://b23.tv/abc', {}), '1')


@needs('yt_dlp')
class DouyinMixTest(unittest.TestCase):
    """抖音合集 / 短剧（3-4）：模拟接口返回，不联网"""

    def _ie(self, pages):
        from app.extractors import DouyinMixIE
        import yt_dlp
        ie = DouyinMixIE(yt_dlp.YoutubeDL({'quiet': True}))
        calls = []

        def fake_json(url, vid, note=None, headers=None, query=None, fatal=True, **kw):
            calls.append((url, dict(query or {})))
            if url.endswith('/mix/detail/'):
                return {'mix_info': {'mix_name': '求生之路版', 'desc': '简介', 'author': {'nickname': '作者'},
                                     'statis': {'updated_to_episode': 3}}}
            if url.endswith('/playlet/detail/'):
                return {'playlet_info': {'playlet_name': '合集 · 丝丝小课堂', 'total_episode': 2}}
            return pages[int((query or {}).get('cursor', 0))]
        ie._download_json = fake_json
        return ie, calls

    def test_mix_pages(self):
        a = lambda i, d=1000: {'aweme_id': str(i), 'desc': f'第{i}个\n #标签', 'duration': d}  # noqa: E731
        pages = {0: {'aweme_list': [a(11), a(12)], 'cursor': 2, 'has_more': 1,
                     'item_id_to_episode': '{"11": 1, "12": 2}'},
                 2: {'aweme_list': [a(12), a(13, 0)], 'cursor': 4, 'has_more': 0, 'item_id_to_episode': '{"13": 3}'}}
        ie, calls = self._ie(pages)
        info = ie._real_extract('https://www.iesdouyin.com/share/mix/detail/76/?schema_type=24')
        self.assertEqual((info['_type'], info['title'], info['vd_kind'], info['uploader']), ('playlist', '求生之路版', '合集', '作者'))
        es = info['entries']
        self.assertEqual([e['id'] for e in es], ['11', '12', '13'])            # 翻页时重复的那个只留一次
        self.assertEqual([e['episode_number'] for e in es], [1, 2, 3])
        self.assertEqual(es[0]['url'], 'https://www.douyin.com/video/11')
        self.assertEqual((es[0]['title'], es[0]['duration']), ('第11个 #标签', 1.0))
        self.assertIsNone(es[2]['duration'])
        self.assertEqual([q.get('cursor') for u, q in calls if 'mix/aweme' in u], [0, 2])
        from app import collection
        col = collection.from_playlist(info)
        self.assertEqual((col['kind'], col['uploader'], [e.get('no') for e in col['entries']]), ('合集', '作者', [1, 2, 3]))

    def test_playlet_and_cursor_guard(self):
        pages = {0: {'aweme_list': [{'aweme_id': '5', 'desc': 'x', 'playlet_info': {'statis': {'current_episode': 1}}}],
                     'cursor': 0, 'has_more': True}}       # 游标不前进：不能死循环
        ie, calls = self._ie(pages)
        info = ie._real_extract('https://www.iesdouyin.com/share/playlet/detail/99/')
        self.assertEqual((info['title'], info['vd_kind'], len(info['entries'])), ('丝丝小课堂', '短剧', 1))
        self.assertEqual(info['entries'][0]['episode_number'], 1)
        self.assertEqual(len([u for u, q in calls if 'item/list' in u]), 1)

    def test_empty_mix(self):
        from yt_dlp.utils import ExtractorError
        ie, _ = self._ie({0: {'aweme_list': [], 'has_more': 0}})
        with self.assertRaises(ExtractorError):
            ie._real_extract('https://www.douyin.com/collection/76')

    def test_urls(self):
        from app.extractors import DouyinMixIE, DouyinShareIE
        self.assertTrue(DouyinMixIE.suitable('https://www.iesdouyin.com/share/mix/detail/7617836893459204122/?a=1'))
        self.assertTrue(DouyinMixIE.suitable('https://www.iesdouyin.com/share/playlet/detail/7672675170637350912/'))
        self.assertTrue(DouyinMixIE.suitable('https://www.douyin.com/collection/7617836893459204122'))
        self.assertFalse(DouyinMixIE.suitable('https://www.douyin.com/video/7585423646034873642'))
        self.assertTrue(DouyinShareIE.suitable('https://www.douyin.com/video/7585423646034873642'))

    def test_video_in_mix_chip(self):
        from app import collection
        info = {'extractor_key': 'DouyinShare', 'id': '12',
                'douyin_mix': {'id': '76', 'title': '求生之路版', 'no': 2, 'total': 120}}
        col = collection.probe(info, 'https://v.douyin.com/x/', None)
        self.assertEqual((col['kind'], col['entries'], col['lazy']),
                         ('合集', None, 'https://www.iesdouyin.com/share/mix/detail/76/'))
        self.assertEqual(collection.position(col), '2/120')
        # 点「选集」时才读整个合集，读完按 ID 找到当前这集
        flat = {'title': '求生之路版', 'vd_kind': '合集',
                'entries': [{'url': f'https://www.douyin.com/video/{i}', 'id': str(i), 'episode_number': i - 10}
                            for i in (11, 12, 13)]}
        collection.load_lazy(col, lambda u: flat)
        self.assertEqual((col['current'], collection.position(col)), (1, '2/120'))
        self.assertIsNone(collection.probe({'extractor_key': 'DouyinShare', 'id': '1'}, 'u', None))
        self.assertEqual(collection.position({'kind': '频道视频', 'entries': None}), '')


@unittest.skipUnless(os.name == 'nt', '只有 Windows 电脑版用')
class BackgroundPriorityTest(unittest.TestCase):
    """干重活的子进程用「低于正常」优先级（1-11）"""

    def test_flags(self):
        from app import proc_job
        self.assertEqual(proc_job._program([r'C:\a b\FFmpeg.EXE', '-i', 'x']), 'ffmpeg')
        self.assertEqual(proc_job._program('"C:/a b/ffprobe.exe" -v error'), 'ffprobe')
        self.assertEqual(proc_job._program(['D:/x/pan-engine.exe', '-data']), 'pan-engine')
        self.assertEqual(proc_job._program(None), '')
        no_window = 0x08000000
        self.assertEqual(proc_job.background_flags(['ffmpeg', '-i'], no_window), no_window | 0x4000)
        self.assertEqual(proc_job.background_flags(['ffmpeg'], 0x20), 0x20)          # 调用方自己指定了优先级：不动
        self.assertEqual(proc_job.background_flags(['msedge.exe', '--x'], 0), 0)      # 内置浏览器、Deno 等不改
        self.assertEqual(proc_job.background_flags(['deno', 'run'], 0), 0)


@needs('yt_dlp')
class FragFixTest(unittest.TestCase):
    """分片视频（HLS）：某一片一直下不下来时停在 98%（1-10）；暂停再继续丢段（断点文件记错）"""
    SEGS = 30

    def setUp(self):
        core.yt()
        self.dir = tempfile.mkdtemp(prefix='vd-frag-', dir=_TMP)
        self.parts = [(b'%03d-' % i) * 500 for i in range(1, self.SEGS + 1)]
        self.bad = {}               # 第几片 → 状态码 / 'cut'（传一半断开）
        self.lag = lambda i: 0
        self.token = [1, 10 ** 9]   # 地址里的令牌、还能用几次
        self.upto = self.SEGS       # 这个地址只给到第几片，再往后就过期了
        self.hits = {}
        self.srv = _Server(self.serve)
        self.addCleanup(self.srv.close)
        self.url = f'http://127.0.0.1:{self.srv.port}/index.m3u8'
        keep = core._retry_sleep
        core._retry_sleep = lambda n: 0
        self.addCleanup(lambda: setattr(core, '_retry_sleep', keep))

    def serve(self, h, _n):
        path, _, q = h.path.partition('?')
        if path.endswith('.m3u8'):
            body = '#EXTM3U\n#EXT-X-TARGETDURATION:2\n' + ''.join(
                f'#EXTINF:2,\n{i}.ts?{self.token[0]}\n' for i in range(1, self.SEGS + 1)) + '#EXT-X-ENDLIST\n'
            data, status = body.encode(), 200
        else:
            i = int(path.strip('/').split('.')[0])
            self.hits[i] = self.hits.get(i, 0) + 1
            time.sleep(self.lag(i))
            data, status = self.parts[i - 1], 200
            if q != str(self.token[0]) or self.token[1] <= 0 or i > self.upto:
                status = 403
            elif isinstance(self.bad.get(i), int):
                status = self.bad[i]
            self.token[1] -= 1
        h.send_response(status)
        h.send_header('Content-Type', 'application/vnd.apple.mpegurl' if path.endswith('.m3u8') else 'video/mp2t')
        cut = status == 200 and not path.endswith('.m3u8') and self.bad.get(i) == 'cut'
        h.send_header('Content-Length', str(len(data) if status == 200 else 0))
        h.end_headers()
        if status == 200:
            h.wfile.write(data[:len(data) // 2] if cut else data)

    def task(self, sniffed=False):
        info = {'id': 'sniff_1' if sniffed else 'v1', 'title': '测试', 'webpage_url': self.url, 'extractor': 'generic',
                'extractor_key': 'Generic', 'duration': 2 * self.SEGS,
                'formats': [{'format_id': '0', 'url': self.url, 'protocol': 'm3u8_native', 'ext': 'mp4'}]}
        opt = core.QualityOption('原画质', '原画质', '0', 'video', streams=[('0', 0)])
        v = core.ParsedVideo(url=self.url, info=info, title='测试', platform='网页', duration=2 * self.SEGS, uploader='',
                             options=[opt])
        return core.DownloadTask(v, opt, self.dir)

    def run_task(self, task, reparse=None):
        logs = []
        mgr = core.DownloadManager(lambda: core_settings(), lambda t: None, lambda lv, m: logs.append(m))
        opts = mgr._build_opts
        mgr._build_opts = lambda t, lg: dict(opts(t, lg), fixup='never')     # 测试数据不是真的视频
        mgr._reparse = reparse or (lambda t, info, lg: info)
        mgr._download_extras = lambda t, lg: None
        mgr._download(task)
        return logs

    def content(self):
        files = [f for f in os.listdir(self.dir)]
        self.assertEqual(len(files), 1, files)          # 没有留下临时文件
        with open(os.path.join(self.dir, files[0]), 'rb') as f:
            return f.read()

    def expect(self, missing=()):
        return b''.join(p for i, p in enumerate(self.parts, 1) if i not in missing)

    def test_missing_segments_are_skipped_and_reported(self):
        self.bad = {12: 404, 30: 404}
        t = self.task()
        self.run_task(t)
        self.assertEqual((t.status, t.error), (core.DONE, ''))
        self.assertEqual(self.content(), self.expect({12, 30}))
        self.assertEqual(t.note, '服务器上缺了 2 小段视频（约 4 秒），已跳过')

    def test_dash_bad_segments(self):
        """DASH 没有 m3u8 能重新拿：靠别的片判断网络是好的，照样跳过下不下来的那几片"""
        for bad, note in (({12: 404}, '服务器上缺了 1 小段视频（约 2 秒），已跳过'), ({12: 'cut'}, '有 1 小段视频（约 2 秒）一直下不下来')):
            with self.subTest(bad=bad):
                self.bad = bad
                t = self.task()
                t.video.info['formats'][0].update(protocol='http_dash_segments', fragments=[
                    {'url': f'http://127.0.0.1:{self.srv.port}/{i}.ts?1', 'duration': 2.0} for i in range(1, self.SEGS + 1)])
                self.run_task(t)
                self.assertEqual((t.status, t.error), (core.DONE, ''))
                self.assertEqual(self.content(), self.expect({12}))
                self.assertIn(note, t.note)
                for f in os.listdir(self.dir):
                    os.remove(os.path.join(self.dir, f))

    def test_segment_that_never_completes(self):
        self.bad = {30: 'cut'}                          # 每次都传到一半断开
        t = self.task(sniffed=True)
        self.run_task(t)
        self.assertEqual((t.status, t.error), (core.DONE, ''))
        self.assertEqual(self.content(), self.expect({30}))
        self.assertIn('有 1 小段视频（约 2 秒）一直下不下来', t.note)

    def test_expired_address_loses_nothing(self):
        self.upto = 12

        def reparse(task, info, logger):
            self.token[0] += 1
            self.upto += 12
            return info
        t = self.task()
        self.run_task(t, reparse)
        self.assertEqual((t.status, t.error, t.note), (core.DONE, '', ''))
        self.assertEqual(self.content(), self.expect())
        self.assertLess(max(self.hits.values()), 11)    # 不用每片试满 10 次才去拿新地址

    def test_late_segment_does_not_wait(self):
        """地址过期，别的片已经停下了：晚开始的那一片也试几次就停，不用试满 10 次（真的下载时要多等一分钟）"""
        st = fragfix.FragState()
        got = [[st.refused(('v', n), 403, 10) for n in (13, 15)] for _ in range(fragfix.DENIED_TRIES)]
        self.assertEqual(got, [[None, None]] * 3 + [['stop', 'stop']])
        st.done(('v', 12), 'http://x/12')               # 早就开始的一片这时才下完
        self.assertEqual([st.refused(('v', 14), 403, 10) for _ in range(4)], [None, None, None, 'stop'])
        st = fragfix.FragState()                        # 只有这一片被拒绝：照旧试满，可能只是服务器一时不给
        self.assertEqual([st.refused(('v', 14), 403, 10) for _ in range(11)], [None] * 10 + ['stop'])

    def test_expired_address_that_cannot_be_refreshed(self):
        self.token = [1, 12]
        t = self.task(sniffed=True)                     # 网页里找到的地址没法重新解析
        self.run_task(t)
        self.assertEqual(t.status, core.FAILED)         # 不能跳过一大段还说「下载完成」
        self.assertIn('过期', t.error)

    def test_first_segment_is_never_skipped(self):
        self.bad = {1: 404}
        t = self.task()
        self.run_task(t)
        self.assertEqual(t.status, core.FAILED)

    def test_no_skip_without_network(self):
        st, asked, up = fragfix.FragState(), [], ['down']

        def give_up(n):                                         # 第 n 片重试完了还是连不上
            return st.failed(('v', n), st.net('v', lambda *good: asked.append(good) or up[0]))
        st.seen('v', 30)
        self.assertEqual(give_up(30), 'stop')                   # 什么都没下成过、没有能拿来问的：看不出来，当成断网
        self.assertFalse(st.can_skip())
        self.assertEqual(st.retries(('v', 31), 'x', 10), 0)     # 别的片不用再等
        st.next_round()
        self.assertEqual(st.retries(('v', 31), 'x', 10), 10)
        st.done(('a', 30), 'http://x/a30')                      # 音频那一路通了，不代表视频这一路
        self.assertEqual((give_up(30), st.offline), ('stop', True))
        st.next_round()
        st.done(('v', 29))                                      # 本来就在磁盘上、等着合并的：没有联网
        self.assertEqual((give_up(30), st.offline, asked), ('stop', True, []))
        st.next_round()
        st.sample('v', 'http://x/index.m3u8', None)             # 还没有下成过，先拿 m3u8 的地址来问
        self.assertEqual((give_up(30), st.offline, asked.pop()), ('stop', True, ('http://x/index.m3u8', None)))
        st.next_round()
        st.done(('v', 28), 'http://x/28', {'a': '1'})           # 真的从网上下成了一片：以后拿它来问
        self.assertEqual((give_up(30), st.offline, asked), ('stop', True, [('http://x/28', {'a': '1'})]))
        self.assertFalse(st.can_skip())
        st.next_round()
        up[0] = 'ok'                                            # 那一片还给，就是第 30 片自己的毛病
        self.assertEqual((give_up(30), st.can_skip()), ('stop', True))
        st.next_round()
        up[0] = 'down'                                          # 再来一轮时又断网了：不跳过，前面记下的也不算
        self.assertEqual((give_up(30), st.can_skip()), ('stop', False))
        st.next_round()
        self.assertEqual(st.known, {})
        up[0] = 'ok'
        self.assertEqual((give_up(30), st.can_skip()), ('stop', True))
        st.next_round()
        self.assertEqual(give_up(30), 'skip')
        self.assertEqual(st.missing, {('v', 30): 'bad'})
        st.next_round()
        up[0] = 'refused'                                       # 那一片也被拒绝：地址过期了，不是这一片的毛病
        st.known = {('v', 29): 'bad'}
        self.assertEqual((give_up(29), st.can_skip(), st.offline), ('stop', False, False))
        saved = json.loads(json.dumps(st.dump()))               # 关掉软件再打开
        again = fragfix.FragState()
        again.load(saved)
        self.assertEqual(again.note(60), st.note(60))
        again.load(None)
        st.done(('v', 30))                                      # 后来又下成了
        self.assertEqual((st.missing, st.dump()), ({}, None))

    def test_lost_network_is_not_missing(self):
        """DASH：断网时正在下的那一片不能跳过（它后面的几片已经在磁盘上，接着下时不联网也算「下成了」）。
        电脑版报网络连接失败，点「重试」接着下完，一片不少；软件重开过也一样"""
        down, later = threading.Event(), threading.Event()
        serve = self.serve

        def handle(h, n):
            i = int(h.path.strip('/').split('.')[0])
            if i == 14:
                later.set()
            if i == 9 and not down.is_set() and not self.hits.get(9) and later.wait(5):
                down.set()
            if down.is_set():
                h.close_connection = True
                return h.connection.shutdown(2)
            serve(h, n)
        self.serve = handle
        self.srv.close()
        self.srv = _Server(lambda h, n: self.serve(h, n))
        self.addCleanup(self.srv.close)
        self.url = f'http://127.0.0.1:{self.srv.port}/index.m3u8'
        t = self.task()
        t.video.info['formats'][0].update(protocol='http_dash_segments', fragments=[
            {'url': f'http://127.0.0.1:{self.srv.port}/{i}.ts?1', 'duration': 2.0} for i in range(1, self.SEGS + 1)])
        self.run_task(t)
        self.assertEqual((t.status, t._frag.missing), (core.FAILED, {}))
        self.assertTrue(t.error.startswith('网络连接失败'), t.error)
        down.clear()
        self.hits[9] = 1
        self.run_task(t)
        self.assertEqual((t.status, t.error, t.note), (core.DONE, '', ''))
        self.assertEqual(self.content(), self.expect())

    def test_header_segment_is_not_repeated(self):
        """头部单独放的 HLS（fMP4）：断网、点重试时又断、再点重试。头部和前面下好的都不能重复"""
        header, st = b'\0\0\0\x18ftypINIT' + os.urandom(100), {'down': False, 'hit': False}

        def handle(h, n):
            path = h.path.partition('?')[0].strip('/')
            if path == 'index.m3u8':
                body = ('#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MAP:URI="init"\n' + ''.join(
                    f'#EXTINF:2,\n{i}.ts\n' for i in range(1, self.SEGS + 1)) + '#EXT-X-ENDLIST\n').encode()
            elif path == 'init':
                body = header
            else:
                i = int(path.split('.')[0])
                if i == 13 and not st['hit']:
                    st.update(hit=True, down=True)
                if st['down']:
                    h.close_connection = True
                    return h.connection.shutdown(2)
                body = self.parts[i - 1]
            h.send_response(200)
            h.send_header('Content-Length', str(len(body)))
            h.end_headers()
            h.wfile.write(body)
        self.srv.close()
        self.srv = _Server(handle)
        self.addCleanup(self.srv.close)
        self.url = f'http://127.0.0.1:{self.srv.port}/index.m3u8'
        t, got = self.task(), []
        for down in (True, True, False):
            st['down'] = down and st['hit']
            self.run_task(t)
            got.append(t.status)
        self.assertEqual(got, [core.FAILED, core.FAILED, core.DONE])
        self.assertEqual(self.content(), header + self.expect())

    def test_changed_playlist_is_not_complete(self):
        """接着下的时候，m3u8 变成了网页 / 一片都没有 / 片比已经下好的少（地址过期）：不能把已经下好的那半截当成下完了"""
        serve, fake = self.serve, []

        def handle(h, n):
            if h.path.endswith('.m3u8') and fake:
                h.send_response(200)
                h.send_header('Content-Length', str(len(fake[0])))
                h.end_headers()
                return h.wfile.write(fake[0])
            serve(h, n)
        self.srv.close()
        self.srv = _Server(handle)
        self.addCleanup(self.srv.close)
        self.url = f'http://127.0.0.1:{self.srv.port}/index.m3u8'
        t = self.task(sniffed=True)                     # 网页里找到的地址没法重新解析
        self.upto = done = 12                           # 下到第 12 片时过期
        self.run_task(t)
        self.assertEqual(t.status, core.FAILED)
        with open(os.path.join(self.dir, next(f for f in os.listdir(self.dir) if f.endswith('.ytdl'))), encoding='utf-8') as f:
            self.assertEqual(json.load(f)['downloader']['current_fragment']['index'], done)
        for body in (b'<!DOCTYPE html>\n<html>expired</html>', *(
                ('#EXTM3U\n' + ''.join(f'#EXTINF:2,\n{i}.ts?1\n' for i in range(1, n + 1)) + '#EXT-X-ENDLIST\n').encode()
                for n in (0, 1, done - 1))):
            fake[:] = [body]
            self.run_task(t)
            self.assertEqual(t.status, core.FAILED, body)
            self.assertIn('过期', t.error)
        fake.clear()
        self.upto = self.SEGS
        self.run_task(t)
        self.assertEqual((t.status, t.note), (core.DONE, ''))
        self.assertEqual(self.content(), self.expect())

    def test_file_is_busy_when_renaming(self):
        """下完改名时文件被别的程序占着（杀毒软件）超过 10 秒：再来一次直接改名。
        yt-dlp 这时已经删了断点文件，不补上的话会从第 1 片重下、接在后面，整个视频重复一遍"""
        real = os.replace
        for kind in ('hls', 'dash'):
            with self.subTest(kind=kind):
                busy = [7]                      # yt-dlp 自己试 6 次

                def replace(src, dst, **kw):
                    if str(src).endswith('.mp4.part') and busy[0]:      # 分片自己的临时文件是 .part-Frag1.part，不算
                        busy[0] -= 1
                        raise PermissionError(13, 'being used by another process', src)
                    return real(src, dst, **kw)
                self.hits.clear()
                t = self.task()
                if kind == 'dash':
                    t.video.info['formats'][0].update(protocol='http_dash_segments', fragments=[
                        {'url': f'http://127.0.0.1:{self.srv.port}/{i}.ts?1', 'duration': 2.0} for i in range(1, self.SEGS + 1)])
                with mock.patch.object(os, 'replace', replace), mock.patch.object(core, '_FILE_RETRY_WAIT', (0,) * 5), \
                        mock.patch.object(core.DownloadManager, '_wait', lambda *a: False):
                    self.run_task(t)
                self.assertEqual((t.status, t.error, busy), (core.DONE, '', [0]))
                self.assertEqual(self.content(), self.expect())
                self.assertEqual(max(self.hits.values()), 1)        # 没有重下
                for f in os.listdir(self.dir):
                    os.remove(os.path.join(self.dir, f))

    def test_part_without_its_marker(self):
        """半成品还在、断点文件没了（被清理软件删了）：不知道下到第几片，从头写，不能接在后面"""
        t = self.task(sniffed=True)
        self.upto = 12
        self.run_task(t)
        self.assertEqual(t.status, core.FAILED)
        os.remove(os.path.join(self.dir, next(f for f in os.listdir(self.dir) if f.endswith('.ytdl'))))
        self.upto = self.SEGS
        self.run_task(t)
        self.assertEqual((t.status, t.note), (core.DONE, ''))
        self.assertEqual(self.content(), self.expect())

    def test_refused_segment(self):
        """第二轮还是被拒绝的片：别的片下得到才跳过"""
        def verdict(status, ref, fresh=False, playlist=True):
            st = fragfix.FragState()
            st.done(('v', 3), 'http://x/3')
            st.next_round()
            st.known = {('v', 5): 'bad'}
            if playlist:
                st.alive('v')
            if fresh:
                st.done(('v', 4), 'http://x/4')
            self.assertIsNone(st.refused(('v', 5), status, 10))
            self.assertEqual(st.refused(('v', 5), status, 10), 'check')
            return st.net('v', lambda *a: ref, status)
        self.assertEqual(verdict(403, 'refused'), 'refused')            # 全都 403：地址过期
        self.assertEqual(verdict(403, 'refused', fresh=True), 'ok')     # 别的片这一轮刚下成
        self.assertEqual(verdict(403, 'ok'), 'ok')
        self.assertEqual(verdict(404, 'refused'), 'ok')                 # 刚拿到的 m3u8 里有、服务器说没有
        self.assertEqual(verdict(404, 'refused', playlist=False), 'refused')
        self.assertEqual(verdict(404, 'down'), 'down')

    def test_too_many_requests_is_not_missing(self):
        st = fragfix.FragState()
        st.known = {('v', 5): 'bad'}
        self.assertTrue(all(st.refused(('v', 5), 429, 10) is None for _ in range(10)))
        self.assertEqual(st.refused(('v', 5), 429, 10), 'stop')
        self.assertFalse(st.missing)

    def test_resume_marker_is_the_merged_segment(self):
        """几个线程一起下时，断点文件里要写真正合并到的那一片（yt-dlp 原来会写成「下完了几片」，接着下时中间的就丢了）"""
        import random

        from yt_dlp.downloader.fragment import FragmentFD
        core.new_ydl(core.base_options(core_settings(), core._Logger())).close()        # 打上补丁
        rnd = random.Random(1)
        lags = {i: rnd.uniform(0, 0.03) for i in range(1, self.SEGS + 1)}
        self.lag = lags.get
        seen, real = [], FragmentFD._write_ytdl_file

        def spy(fd, ctx):
            real(fd, ctx)
            with open(fd.ytdl_filename(ctx['filename']), encoding='utf-8') as f:
                seen.append(json.load(f)['downloader']['current_fragment']['index'])
        FragmentFD._write_ytdl_file = spy
        self.addCleanup(lambda: setattr(FragmentFD, '_write_ytdl_file', real))
        t = self.task()
        self.run_task(t)
        self.assertEqual(t.status, core.DONE)
        self.assertEqual(seen, list(range(0, self.SEGS + 1)))
        self.assertEqual(self.content(), self.expect())

    def phone_download(self, options=1):
        """手机版的下载（android_bridge.download）：返回 (结果, 进度里出现过的说明)"""
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                        'android', 'app', 'src', 'main', 'python'))
        import android_bridge as b
        stages = []

        class _Cb:
            def on_progress(self, done, total, speed, stage):
                stages.append(stage)

            def is_cancelled(self):
                return False

        saved = (b._core, b._refresh_info, b._download_subs, b._video_result)
        b._core = core
        b._refresh_info = lambda *a: None       # 假装拿不到新地址
        b._download_subs = lambda *a: []
        base = core.base_options
        core.base_options = lambda *a, **k: dict(base(*a, **k), fixup='never')
        try:
            t = self.task()
            info = t.video.info
            opts = [core.QualityOption('原画质', '原画质', '0', 'video', res=1080, streams=[('0', 0)])]
            if options > 1:
                info['formats'].append(dict(info['formats'][0], format_id='1'))
                opts.append(core.QualityOption('720p', '720p', '1', 'video', res=720, streams=[('1', 0)]))
            b._infos['k'] = (info, opts)
            return json.loads(b.download('k', 0, self.dir, _Cb())), stages
        finally:
            b._core, b._refresh_info, b._download_subs, b._video_result = saved
            core.base_options = base

    def test_phone_skips_missing_segments_too(self):
        self.bad = {12: 404, 30: 404}
        r, _ = self.phone_download(options=2)
        self.assertNotIn('error', r)
        self.assertEqual((r['tag'], r['fallback']), ('原画质', ''))        # 跳过缺的，不换成低一档的清晰度从头下
        self.assertEqual(r['note'], '服务器上缺了 2 小段视频（约 4 秒），已跳过')
        self.assertEqual(self.content(), self.expect({12, 30}))

    def test_phone_without_missing_segments_has_no_note(self):
        r, _ = self.phone_download()
        self.assertEqual((r['note'], r['fallback']), ('', ''))
        self.assertEqual(self.content(), self.expect())

    def test_existing_fragment_files_do_not_mean_already_downloaded(self):
        lg = core._Logger()
        lg.debug('[download] D:/x/a [原画质].mp4.part-Frag11 has already been downloaded')
        self.assertFalse(lg.already_downloaded)
        lg.debug('[download] D:/x/a [原画质].mp4 has already been downloaded')
        self.assertTrue(lg.already_downloaded)

    def test_retry_reason(self):
        for text, want in (('Got error: HTTP Error 503: x. Retrying (1/10)...', '服务器出错（503）'),
                           ('Read timed out.. Retrying (1/4)...', '服务器没响应'),
                           ('412190 bytes read, 412190 more expected. Retrying (2/10)...', '传到一半断开'),
                           ('HTTP Error 429: Too Many Requests', '请求太频繁'),
                           ('[WinError 10054] 远程主机强迫关闭了一个现有的连接。', '连接断开')):
            self.assertEqual(core.retry_reason(text), want)


@needs('yt_dlp')
class OldTlsTest(unittest.TestCase):
    """只会老式加密的服务器（斗鱼直播的 CDN）：自动换兼容的方式再连，别的错误、别的服务器不受影响"""
    def test_retry(self):
        from yt_dlp.networking.exceptions import RequestError, SSLError
        ydl = core.new_ydl(core.base_options(core_settings(), core._Logger()))
        seen = []

        def send(req):
            old = bool(req.extensions.get('legacy_ssl'))
            seen.append((req.url, old))
            if 'old.test' in req.url and not old:
                raise SSLError('[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] ssl/tls alert handshake failure')
            if 'bad.test' in req.url:
                raise SSLError('certificate verify failed')
            return 'ok'
        ydl._request_director.send = send
        self.addCleanup(core._old_tls.clear)
        self.assertEqual([ydl.urlopen(u) for u in ('https://old.test/1', 'https://old.test/2', 'https://new.test/1')], ['ok'] * 3)
        self.assertEqual(seen, [('https://old.test/1', False), ('https://old.test/1', True), ('https://old.test/2', True),
                                ('https://new.test/1', False)])
        seen.clear()
        self.assertRaises(RequestError, ydl.urlopen, 'https://bad.test/')       # 证书不对的不放宽
        self.assertEqual(seen, [('https://bad.test/', False)])


class LiveTest(unittest.TestCase):
    """直播：清晰度按档位列出来（GitHub #25），录的时候文件名不重复、不和别的下载抢名额"""
    @staticmethod
    def info(**kw):
        def f(name, note, q, proto='https', codec='avc'):
            return {'format_id': name, 'format_note': note, 'quality': q, 'ext': 'flv' if proto == 'https' else 'mp4',
                    'url': 'http://x/' + name, 'protocol': proto, 'vcodec': codec}
        return core.tidy_live({
            'id': '1', 'title': '某某的直播 2026-12-12 04:27', 'is_live': True, 'extractor_key': 'BiliLive', 'extractor': 'BiliLive',
            'webpage_url': 'https://live.bilibili.com/1',
            'formats': [f('blue-1', '蓝光', 3), f('source-0', '原画', 4, codec='hevc'), f('source-4', '原画', 4), f('4K-1', '4K', 5),
                        f('high-1', '超清', 2), f('high-2', '超清', 2, 'm3u8_native')], **kw})

    def test_qualities(self):
        info = self.info()
        o = core.build_options(info)
        self.assertEqual([x.label for x in o if x.kind == 'video'], ['4K · H.264', '原画 · H.264', '蓝光 · H.264', '超清 · H.264'])
        self.assertEqual([x.format for x in o if x.kind == 'video'][1], 'source-4')        # 兼容优先：不选 H.265 那个
        self.assertEqual(core.short_summary(info, o), '正在直播 · 最高 4K')
        self.assertEqual(core.platform_name(info), 'B站')

    def test_tidy(self):
        info = self.info()
        self.assertEqual((info['title'], info['vd_title']), ('某某的直播',) * 2)
        self.assertEqual({f['ext'] for f in info['formats']}, {'ts'})
        # 不是直播的不动
        video = {'title': '第 1 天 2026-12-12 04:27', 'formats': [{'ext': 'mp4', 'vcodec': 'avc1'}]}
        self.assertEqual(core.tidy_live(dict(video)), video)

    def task(self, info):
        o = core.build_options(info)
        return core.DownloadTask(core.ParsedVideo(url='u', info=info, title=info['title'], platform='B站', duration=None,
                                                  uploader='', options=o), o[0], _TMP)

    @needs('yt_dlp')
    def test_file_name(self):
        s = core_settings()
        for title in ('某某的直播', '很长的标题' * 30):      # 标题长的时候 yt-dlp 加在后面的时间会被截掉，两次录的就重名了
            info = self.info()
            info.update(title=title + ' 2026-12-12 04:27', vd_title=title)
            for s.filename_template in ('title_quality', 'title', 'title_id', 'uploader_title'):
                tmpl = core.DownloadManager._outtmpl(self.task(info), s)
                with core.new_ydl({**core.base_options(s, core._Logger()), 'outtmpl': {'default': tmpl}}) as ydl:
                    name = os.path.basename(ydl.prepare_filename({**info, 'ext': 'ts'}))
                self.assertRegex(name, r'[^\d] \d{4}-\d\d-\d\d \d\d_\d\d_\d\d( \[.+\])?\.ts$')
                self.assertEqual(len(re.findall(r'\d{4}-\d\d-\d\d', name)), 1, name)

    def test_does_not_wait_for_a_slot(self):
        s = core_settings()
        s.max_concurrent = 1
        go = threading.Event()
        m = core.DownloadManager(lambda: s, lambda t: None, lambda *a: None)
        m._download = lambda t: (go.wait(5), setattr(t, 'status', core.DONE))
        video = {'id': '2', 'title': 'v', 'formats': [{'format_id': '1', 'ext': 'mp4', 'vcodec': 'avc1', 'height': 720, 'url': 'http://x'}]}
        a, b, live = self.task(dict(video)), self.task(dict(video)), self.task(self.info())
        for t in (a, b, live):
            m.add(t)
        self.assertEqual([t.status for t in (a, b, live)], [core.RUNNING, core.QUEUED, core.RUNNING])
        go.set()
        for _ in range(100):
            if b.status == core.DONE and m._running == 0:
                break
            time.sleep(0.05)
        self.assertEqual((b.status, m._running), (core.DONE, 0))

    def test_slot_is_given_back(self):
        """录的中途重新解析、对方正好下播（is_live 没了）：「同时下载几个」的名额不能算错"""
        s = core_settings()
        m = core.DownloadManager(lambda: s, lambda t: None, lambda *a: None)
        m._download = lambda t: (t.video.info.update(is_live=False), setattr(t, 'status', core.DONE))
        live = self.task(self.info())
        with mock.patch.object(m, '_schedule', wraps=m._schedule) as again:
            m.add(live)
            for _ in range(100):
                if live.status == core.DONE and again.call_count > 1:
                    break
                time.sleep(0.05)
        self.assertEqual((live.status, m._running), (core.DONE, 0))

    @needs('yt_dlp')
    def test_convert_failed(self):
        """录好了、没能转成 MP4：存成 .ts，不算失败，也不算「已暂停」（对方断开的那一刻点了「结束录制」的也一样）；不要了的就删掉"""
        s = core_settings()
        for stop, want in ((None, (core.DONE, ['a.ts'])), ('finish', (core.DONE, ['a.ts'])), ('cancel', (core.CANCELED, ['a.mp4']))):
            t = self.task(self.info())
            t.out_dir = out = tempfile.mkdtemp(dir=_TMP)

            class Ydl:
                __enter__, __exit__ = lambda me: me, lambda me, *_a: False
                prepare_filename = staticmethod(lambda _i: os.path.join(out, 'a.ts'))

                @staticmethod
                def process_ie_result(*_a, **_k):
                    for name in ('a.ts', 'a.mp4'):
                        with open(os.path.join(out, name), 'wb') as f:
                            f.write(b'x')
                    t._stop = stop
                    raise core.yt().DownloadError('Conversion failed!')
            m = core.DownloadManager(lambda: s, lambda _t: None, lambda *a: None)
            with mock.patch.object(core, 'new_ydl', lambda *_a: Ydl()), mock.patch.object(core, 'site_cookies_fresh'), \
                    mock.patch.object(core, 'pick_fast_urls', lambda *_a: []):
                m._download(t)
            self.assertEqual((t.status, sorted(os.listdir(out))), want, stop)

    @needs('yt_dlp')
    def test_flv_address(self):
        """直播间网页里找到的 .flv 地址：服务器不说有多大的是直播，说了的是普通文件"""
        def handler(h, _n):
            whole = b'FLV' + bytes(4000)
            part = h.path == '/range.flv' and h.headers.get('Range')
            h.send_response(206 if part else 200)
            h.send_header('Content-Type', 'video/x-flv')
            if part:
                whole = whole[:2]
                h.send_header('Content-Range', 'bytes 0-1/4003')
            if h.path != '/live.flv':
                h.send_header('Content-Length', str(len(whole)))
            h.end_headers()
            h.wfile.write(whole)
            for _ in range(100 if h.path == '/live.flv' else 0):        # 一直有新内容，等对方断开
                time.sleep(0.05)
                h.wfile.write(whole)
        srv = _Server(handler)
        try:
            opts = core.base_options(core_settings(), core._Logger())
            got = {p: core.extract(opts, f'http://127.0.0.1:{srv.port}/{p}.flv') for p in ('live', 'range', 'file')}
        finally:
            srv.close()
        self.assertEqual({p: (bool(i.get('is_live')), i['formats'][0]['ext']) for p, i in got.items()},
                         {'live': (True, 'ts'), 'range': (False, 'flv'), 'file': (False, 'flv')})

    def test_not_saved_for_next_time(self):
        t = self.task(self.info())
        t.status = core.PAUSED
        self.assertEqual(task_store._snapshot([t]), [])             # 直播不能接着录：下次打开不恢复

    def test_hints(self):
        for raw, want in (('ERROR: [twitch:stream] x: The channel is not currently live', '现在没有在直播'),
                          ('ERROR: [youtube] x: This live event will begin in 3 hours.', '还没有开始播'),
                          ('ERROR: [youtube] x: Premieres in 2 hours', '还没有开始播'),
                          ('ERROR: [youtube] x: This live stream recording is not available.', '直播已经结束了')):
            self.assertTrue(core.friendly_error(Exception(raw))[0].startswith(want), raw)


@needs('yt_dlp')
class FfmpegDownloadTest(unittest.TestCase):
    """由 ffmpeg 下载的（片段、录直播）：要有进度，暂停、取消、结束录制马上生效。用一个假的 ffmpeg 代替"""
    FAKE = '''import sys, threading, time
mode = sys.argv[1]
quit = threading.Event()
threading.Thread(target=lambda: sys.stdin.read(1) == 'q' and quit.set(), daemon=True).start()
if mode == 'fail':
    print('[https @ 0] HTTP error 403 Forbidden', file=sys.stderr)
    sys.exit(1)
n = 0
while not quit.is_set() and not (mode == 'done' and n == 10):
    if mode != 'stall' or n < 3:
        n += 1
    print(f'total_size={n * 1000}\\nout_time_us={n * 1000000}\\nprogress=continue', flush=True)
    time.sleep(0.1)
'''

    def setUp(self):
        core.yt()
        ffdl.install()
        self.script = os.path.join(_TMP, 'fake_ffmpeg.py')
        with open(self.script, 'w', encoding='utf-8') as f:
            f.write(self.FAKE)
        p = mock.patch.object(ffdl, '_PROGRESS', [])        # 这几个参数是给真的 ffmpeg 的
        p.start()
        self.addCleanup(p.stop)
        self.seen = []

    def run_job(self, mode, info, stop=lambda: False, finish=None, stall=60):
        from yt_dlp.downloader import external
        test = self

        class FD:
            params = {'vd_should_stop': stop, 'vd_finish': finish}

            @staticmethod
            def undo_temp_name(name):
                return name.removesuffix('.part')

            @staticmethod
            def _hook_progress(d, _info):
                test.seen.append(d)
        ffdl._now.job = job = ffdl._Job(FD(), 'a.mp4.part', info)
        job.LIVE_STALL = stall
        try:
            with external.Popen([sys.executable, self.script, mode], stdin=subprocess.PIPE) as proc:
                try:
                    return proc.wait()
                except BaseException:
                    proc.kill()
                    raise
        finally:
            ffdl._now.job = None

    def test_section_progress(self):
        self.assertEqual(self.run_job('done', {'section_start': 100, 'section_end': 110}), 0)
        last = self.seen[-1]
        self.assertEqual(last['filename'], 'a.mp4')
        self.assertEqual(last['total_bytes_estimate'], 10000)        # 10 秒的片段、每秒 1000 字节
        self.assertGreater(last['downloaded_bytes'], self.seen[0]['downloaded_bytes'])
        self.assertTrue(any(d['speed'] and d['eta'] is not None for d in self.seen))

    def test_stops_at_once(self):
        t0 = time.monotonic()
        with self.assertRaises(core.yt().DownloadCancelled):
            self.run_job('forever', {'section_start': 0, 'section_end': 9999}, stop=lambda: time.monotonic() - t0 > 1)
        self.assertLess(time.monotonic() - t0, 4)

    def test_error_text(self):
        with self.assertRaises(core.yt().DownloadError) as e:
            self.run_job('fail', {'section_start': 0, 'section_end': 10})
        self.assertIn('HTTP Error 403: Forbidden', str(e.exception))        # 下载任务看到它会重新解析再试

    def test_live_finish_and_stall(self):
        t0 = time.monotonic()
        self.assertEqual(self.run_job('forever', {'is_live': True}, finish=lambda: time.monotonic() - t0 > 1), 0)
        self.assertGreater(self.seen[-1]['vd_seconds'], 2)
        t0 = time.monotonic()
        self.assertEqual(self.run_job('stall', {'is_live': True}, finish=lambda: False, stall=1), 0)       # 一直没有新数据：当成断了
        self.assertLess(time.monotonic() - t0, 6)


_FFMPEG = os.path.join(core.ffmpeg_dir() or '', 'ffmpeg.exe')


@unittest.skipUnless(importlib.util.find_spec('yt_dlp') and os.path.isfile(_FFMPEG), '要用到自带的 ffmpeg')
class DolbyVisionMergeTest(unittest.TestCase):
    """电脑版合并杜比视界：ffmpeg 默认会悄悄丢掉杜比视界标记（dvvC），存下来就只是普通 HDR"""

    @staticmethod
    def mark(data):
        """给普通 H.265 的 MP4 加上杜比视界标记（规格 8，能当 HLG 放）"""
        b = bytearray(data)
        boxes, at, end = [], 0, len(b)
        for name in (b'moov', b'trak', b'mdia', b'minf', b'stbl', b'stsd', b'hvc1'):
            while bytes(b[at + 4:at + 8]) != name:
                at += struct.unpack('>I', b[at:at + 4])[0]
                assert at < end
            end = at + struct.unpack('>I', b[at:at + 4])[0]
            boxes.append(at)
            at += 16 if name == b'stsd' else 8
        box = struct.pack('>I4s', 32, b'dvvC') + bytes([1, 0, 8 << 1, 4 << 3 | 0b101, 4 << 4]) + bytes(19)
        b[end:end] = box
        for i in boxes:
            b[i:i + 4] = struct.pack('>I', struct.unpack('>I', b[i:i + 4])[0] + len(box))
        return bytes(b)

    def setUp(self):
        core.yt()
        self.dir = tempfile.mkdtemp(prefix='vd-dv-', dir=_TMP)
        self.files = {}
        frag = ['-movflags', '+frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4']
        for name, args in (('v.mp4', ['testsrc2=size=160x90:rate=10', '-t', '4', '-pix_fmt', 'yuv420p10le', '-c:v', 'libx265',
                                      '-x265-params', 'log-level=error:keyint=10', '-tag:v', 'hvc1']),
                           ('a.m4a', ['sine=duration=4', '-c:a', 'aac'])):
            out = os.path.join(self.dir, name)
            subprocess.run([_FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', *args, *frag, out], check=True, stdin=subprocess.DEVNULL)
            with open(out, 'rb') as f:
                self.files[name] = f.read()
            os.remove(out)
        self.files['v.mp4'] = self.mark(self.files['v.mp4'])
        self.srv = _Server(self.serve)
        self.addCleanup(self.srv.close)

    def serve(self, h, _n):
        data = self.files[h.path.strip('/')]
        m = re.match(r'bytes=(\d+)-(\d*)', h.headers.get('Range') or '')
        a, z = (int(m[1]), min(int(m[2] or len(data)), len(data) - 1)) if m else (0, len(data) - 1)
        h.send_response(206 if m else 200)
        h.send_header('Accept-Ranges', 'bytes')
        h.send_header('Content-Length', str(z - a + 1))
        if m:
            h.send_header('Content-Range', f'bytes {a}-{z}/{len(data)}')
        h.end_headers()
        try:
            h.wfile.write(data[a:z + 1])
        except OSError:
            pass

    def download(self, section=None, precise=False, files=1):
        url = f'http://127.0.0.1:{self.srv.port}/'
        info = {'id': 'v1', 'title': '测试', 'webpage_url': url, 'extractor': 'generic', 'extractor_key': 'Generic', 'duration': 4,
                'formats': [{'format_id': 'a', 'url': url + 'a.m4a', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a.40.2'},
                            {'format_id': 'v', 'url': url + 'v.mp4', 'ext': 'mp4', 'vcodec': 'dvh1.08.01', 'acodec': 'none'}]}
        opt = core.QualityOption('杜比视界', '杜比视界', 'v+a', 'video', streams=[('v', 0), ('a', 0)])
        v = core.ParsedVideo(url=url, info=info, title='测试', platform='网页', duration=4, uploader='', options=[opt])
        t = core.DownloadTask(v, opt, self.dir)
        t.section, t.precise = section, precise
        mgr = core.DownloadManager(lambda: core_settings(), lambda t: None, lambda lv, m: None)
        mgr._download_extras = lambda t, lg: None
        mgr._download(t)
        self.assertEqual((t.status, t.error), (core.DONE, ''))
        self.assertEqual(len(os.listdir(self.dir)), files, os.listdir(self.dir))
        with open(t.filepath, 'rb') as f:
            return f.read()

    def test_merge_keeps_dolby_vision(self):
        self.assertIn(b'dvvC', self.download())

    def test_section_keeps_dolby_vision(self):
        self.assertIn(b'dvvC', self.download((1, 3)))

    def test_precise_section_is_another_file(self):
        # 同一段先下了快速剪的，再要一份精确剪的：是另一个文件，不能显示「已存在」了事
        self.assertNotEqual(self.download((1, 3)), self.download((1, 3), precise=True, files=2))


class SectionTwiceTest(unittest.TestCase):
    """同一段又点一次「下载片段」：正在下的提醒一声；下载过的先问；快速剪过、这次要精确剪的直接下"""

    def setUp(self):
        import types
        from unittest import mock
        try:
            from app import gui
        except ImportError:
            self.skipTest('没有界面库')
        self.gui = gui
        opt = core.QualityOption('1080P', '1080P', '1080P', 'video')
        video = core.ParsedVideo(url='https://x.com/v', info={'id': 'v1', 'extractor_key': 'Generic'}, title='测试', platform='网页',
                                 duration=100, uploader='', options=[opt])
        self.recs, self.said, self.asked, self.answer = [], [], [], None
        manager = types.SimpleNamespace(tasks=[])
        manager.add = manager.tasks.append
        self.win = types.SimpleNamespace(
            rows={1: types.SimpleNamespace(state='ok', video=video, combo=None)}, manager=manager, settings=core_settings(), task_row={},
            notify=lambda text, *a: self.said.append(text), cloud_wanted=lambda: False, _history_of=lambda v: self.recs)
        self.win._ask_again = lambda *a: gui.MainWindow._ask_again(self.win, *a)
        self.pick = dict(section=(10.0, 20.0), precise=False)

        class Dialog:
            option = opt
            section = property(lambda d: self.pick['section'])
            precise = property(lambda d: self.pick['precise'])

            def __init__(self, *a):
                pass

            def exec(self):
                return True

        def ask(_win, title, *a, **k):
            self.asked.append(title)
            return self.answer
        for target, new in ((gui, {'SectionDialog': Dialog}), (gui.ui, {'ask': ask})):
            p = mock.patch.multiple(target, **new)
            p.start()
            self.addCleanup(p.stop)

    def go(self):
        self.gui.MainWindow._download_section(self.win, 1)
        return self.win.manager.tasks

    def test_running(self):
        self.assertEqual(len(self.go()), 1)
        self.assertEqual(len(self.go()), 1)
        self.assertEqual(self.said[-1], '这一段已经在下载列表里了')
        self.pick['precise'] = True
        self.assertEqual(len(self.go()), 2)                    # 精确剪切的是另一个文件

    def test_done(self):
        t = self.go().pop()
        self.recs = [dict(quality=t.tag, filepath='D:/x.mp4', ts=0, exists=True)]
        self.assertEqual(self.go(), [])                        # 点了「取消」
        self.assertEqual(self.asked, ['「1080P · 片段 0m10s-0m20s」已经下载过了'])
        self.answer = 'again'
        self.assertTrue(self.go().pop().overwrite)
        self.pick['precise'] = True
        self.assertFalse(self.go().pop().overwrite)            # 只有快速剪的：精确的没下载过，不问
        self.assertEqual(len(self.asked), 2)


class AndroidSyncListTest(unittest.TestCase):
    """手机版只带上 build.gradle.kts 的 syncPythonCore 里列出的 app/*.py：共享模块开头 import 的同目录模块必须都在里面，
    漏了一个，手机版一启动就 ImportError"""

    def test_top_level_imports_are_listed(self):
        import ast
        import re
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'android', 'app', 'build.gradle.kts'), encoding='utf-8') as f:
            gradle = f.read()
        block = gradle[gradle.index('register<Sync>("syncPythonCore")'):]
        listed = set(re.findall(r'"(\w+)\.py"', block[:block.index('into(layout')]))
        self.assertIn('core', listed)
        for name in sorted(listed - {'__init__'}):
            with open(os.path.join(root, 'app', name + '.py'), encoding='utf-8') as f:
                tree = ast.parse(f.read())
            for node in tree.body:              # 只看文件开头的：函数里的 import 有的只在电脑上走到
                if isinstance(node, ast.ImportFrom) and node.level == 1:
                    mods = [node.module] if node.module else [x.name for x in node.names]
                    for m in mods:
                        if os.path.exists(os.path.join(root, 'app', m + '.py')):
                            self.assertIn(m, listed, f'app/{name}.py 用到 app/{m}.py，但 build.gradle.kts 的同步清单里没有')


@needs('PySide6', 'segno')
class DesktopUiPolishTest(unittest.TestCase):
    """电脑版界面细节回归：大字号适配、搜索面板顶栏避让与空态、OLED 图标缓存、封面点击与拖放提示。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _reset_fonts(self, scale=100, side=100):
        from app import theme, ui
        theme.set_font_prefs(scale=scale, side=side)
        ui._font_cache.clear()
        ui._metrics_cache.clear()

    def test_font_scale_heights(self):
        import shiboken6
        from app import gui, theme, ui
        from app.update_ui import UpdateHint

        self.addCleanup(self._reset_fonts, 100, 100)
        self._reset_fonts(100, 100)
        theme.apply(self.app, 'light', oled=False)
        win = types.SimpleNamespace(cloud_uploaded=lambda _p: False, cloud_watch_record=lambda *_: None, sections={})
        hrec = dict(id=1, platform='Instagram', title='t', url='u', filepath='', exists=False, quality='', size=0, ts=0)

        w100 = [ui.PlatformTag('Instagram'), ui.IconTag('check', '已下载'), ui.Chip('弹幕', 'danmaku'),
                ui.SelectButton('清晰度', 'folder'), gui.AccountButton(), UpdateHint(), gui.HistoryRow(win, hrec)]
        for w in w100:
            self.addCleanup(shiboken6.delete, w)
        self.assertEqual(w100[0].height(), 22)
        self.assertEqual(w100[1].sizeHint().height(), 22)
        self.assertEqual(w100[2].height(), 32)
        self.assertEqual(w100[3].height(), 30)
        self.assertEqual(w100[4].height(), 52)
        self.assertEqual(w100[5].height(), 34)
        self.assertEqual(w100[6].height(), 62)

        self._reset_fonts(150, 120)
        theme.apply(self.app, 'light', oled=False)
        w150 = [ui.PlatformTag('Instagram'), ui.IconTag('check', '已下载'), ui.Chip('弹幕', 'danmaku'),
                ui.SelectButton('清晰度', 'folder'), gui.AccountButton(), UpdateHint(), gui.HistoryRow(win, hrec)]
        for w in w150:
            self.addCleanup(shiboken6.delete, w)
        self.assertGreater(w150[0].height(), 22)
        self.assertGreater(w150[1].sizeHint().height(), 22)
        self.assertGreater(w150[2].height(), 32)
        self.assertGreater(w150[3].height(), 30)
        self.assertGreater(w150[4].height(), 52)
        self.assertGreater(w150[5].height(), 34)
        self.assertGreater(w150[6].height(), 62)

    def test_search_panel_layout_and_empty_state(self):
        import shiboken6
        from PySide6.QtWidgets import QLabel, QWidget
        from app import theme
        from app.history import History
        from app.search_panel import SearchPanel
        from app.titlebar import TITLE_H

        db = os.path.join(tempfile.mkdtemp(dir=_TMP), 'search.db')
        hist = History(db)
        self.addCleanup(hist.conn.close)
        win = types.SimpleNamespace(history=hist, ago=lambda _ts: '刚刚')
        host = QWidget()
        host.resize(860, 340)
        sp = SearchPanel(host, win)
        self.addCleanup(shiboken6.delete, host)

        sp.open_search()
        sp.edit.setText('B站')
        sp.refresh()
        self.assertGreaterEqual(sp.panel.y(), TITLE_H + 8)
        self.assertTrue(sp.rows)
        hints = [lab.text() for lab in sp.findChildren(QLabel) if lab.objectName() == 'hint']
        self.assertNotIn('没有找到相关的记录', hints)
        # 切换主题不报错且同步刷新图标
        theme.apply(self.app, 'dark', oled=False)
        theme.apply(self.app, 'light', oled=False)
        sp.close_panel()

    def test_oled_icon_cache_tags(self):
        from app import theme
        theme.apply(self.app, 'light', oled=False)
        light_icons = theme._make_icons()
        theme.apply(self.app, 'dark', oled=False)
        dark_icons = theme._make_icons()
        theme.apply(self.app, 'dark', oled=True)
        oled_icons = theme._make_icons()
        self.assertTrue(light_icons['check'].endswith('_l.png'))
        self.assertTrue(dark_icons['check'].endswith('_d.png'))
        self.assertTrue(oled_icons['check'].endswith('_o.png'))
        theme.apply(self.app, 'light', oled=False)

    def test_cover_view_and_drop_overlay(self):
        import shiboken6
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QPixmap
        from PySide6.QtWidgets import QWidget
        from app import ui
        from app.widgets import CoverView

        pm = QPixmap(32, 18)
        c_plain = CoverView(112, 63)
        c_click = CoverView(176, 99, clickable=True)
        self.addCleanup(shiboken6.delete, c_plain)
        self.addCleanup(shiboken6.delete, c_click)
        c_plain.set_pixmap(pm)
        c_click.set_pixmap(pm)
        self.assertEqual(c_plain.cursor().shape(), Qt.ArrowCursor)
        self.assertEqual(c_click.cursor().shape(), Qt.PointingHandCursor)
        self.assertEqual(c_click.toolTip(), '点击预览封面')

        host = QWidget()
        host.resize(800, 500)
        drop = ui.DropOverlay(host)
        self.addCleanup(shiboken6.delete, host)
        host.show()
        drop.show_kind('torrent', 2)
        self.assertTrue(drop.isVisible())
        drop.dismiss()
        self.assertFalse(drop.isVisible())

    def test_pan_batch_status_uses_object_name(self):
        import shiboken6
        from app import pan_ui

        eng = types.SimpleNamespace(alive=True, tasks={})
        batch = types.SimpleNamespace(
            id=1, provider='baidu', provider_name='百度网盘', title='测试', save_dir='',
            stats=lambda _e: dict(total=0, files=0, done=0, active=0, paused=0, failed=0,
                                  verified=0, progress=0, size=0, downloaded=0, speed=0, eta=0, unknown_size=False),
            tasks=lambda _e: [], location=lambda _e: '',
        )
        win = types.SimpleNamespace(pan=eng, cloud_status=lambda _k: ('', ''))
        view = pan_ui.PanBatchView(win, batch, compact=True)
        self.addCleanup(shiboken6.delete, view)
        self.assertEqual(view.status.objectName(), 'st_text3')
        self.assertEqual(view.status.styleSheet(), '')

    def test_rounded_popup_menu_and_combo(self):
        import shiboken6
        from PySide6.QtCore import Qt, QTimer
        from PySide6.QtWidgets import QStyle, QWidget
        from app import ui

        host = QWidget()
        host.resize(300, 300)
        self.addCleanup(shiboken6.delete, host)
        m = ui.popup_menu(host)
        self.addCleanup(shiboken6.delete, m)
        self.assertTrue(m.testAttribute(Qt.WA_TranslucentBackground))
        self.assertTrue(bool(m.windowFlags() & Qt.NoDropShadowWindowHint))
        sub = m.addMenu('子菜单')
        self.assertTrue(sub.testAttribute(Qt.WA_TranslucentBackground))
        h = m.addAction('名称\n状态')
        h.setEnabled(False)
        m.addAction('设置')
        self.assertGreater(m.sizeHint().height(), 70)
        # 实际执行一次 exec_above，防回归 PySide6 重写 QMenu.exec 崩溃
        QTimer.singleShot(40, m.close)
        m.exec_above(host, 6)

        style = ui.FluentStyle('Fusion')
        self.assertEqual(style.styleHint(QStyle.StyleHint.SH_ComboBox_Popup), 0)
        cb = ui.Combo(host)
        cb.addItems([f'选项 {i}' for i in range(16)])
        box = cb.view().window()
        self.assertTrue(box.testAttribute(Qt.WA_TranslucentBackground))
        self.assertFalse(cb.view().verticalScrollBar().testAttribute(Qt.WA_OpaquePaintEvent))
        self.assertFalse(cb.view().horizontalScrollBar().testAttribute(Qt.WA_OpaquePaintEvent))
        from PySide6.QtWidgets import QApplication
        self.assertFalse(QApplication.isEffectEnabled(Qt.UI_AnimateCombo))
        self.assertFalse(QApplication.isEffectEnabled(Qt.UI_AnimateMenu))
        self.assertFalse(QApplication.isEffectEnabled(Qt.UI_FadeMenu))
        self.assertFalse(QApplication.isEffectEnabled(Qt.UI_AnimateTooltip))
        self.assertFalse(QApplication.isEffectEnabled(Qt.UI_FadeTooltip))
        from PySide6.QtWidgets import QLabel
        tip = QLabel('气泡测试')
        self.addCleanup(shiboken6.delete, tip)
        ui.prep_tooltip(tip)
        self.assertTrue(tip.testAttribute(Qt.WA_TranslucentBackground))
        self.assertTrue(bool(tip.windowFlags() & Qt.NoDropShadowWindowHint))
        host.show()
        cb.showPopup()
        QApplication.processEvents()
        self.assertFalse(any(w.metaObject().className() == 'QRollEffect' for w in QApplication.topLevelWidgets()))
        cb.hidePopup()

    def test_history_row_with_cover(self):
        import shiboken6
        from PySide6.QtCore import QObject, Signal
        from PySide6.QtGui import QPixmap
        from app import gui, library_ui

        class _FakeCovers(QObject):
            ready = Signal(str)

            @staticmethod
            def key(rec):
                return str(rec.get('id'))

            def get(self, rec, meta):
                return QPixmap(84, 48)

        win = types.SimpleNamespace(cloud_uploaded=lambda _p: False, cloud_watch_record=lambda *_: None, sections={})
        hrec = dict(id=1, platform='B站', title='封面测试', url='u', filepath='', exists=True, quality='1080P', size=1024, ts=0)
        covers = _FakeCovers()
        row = gui.HistoryRow(win, hrec, covers=covers, meta={})
        self.addCleanup(shiboken6.delete, row)
        self.assertEqual(len(row.findChildren(library_ui.RowCover)), 1)
        self.assertGreaterEqual(row.height(), 64)

    def test_button_fx_hover_and_wiggle(self):
        import shiboken6
        from PySide6.QtCore import QAbstractAnimation
        from PySide6.QtWidgets import QPushButton
        from app import ui
        from app.update_ui import UpdateHint

        btn = QPushButton('全部暂停')
        fx = ui.attach_button_fx(btn, wiggle=True)
        chip = ui.Chip('弹幕', 'danmaku')
        sel = ui.SelectButton('清晰度：逐个选择')
        icb = ui.IconButton('plus', variant='outline')
        uh = UpdateHint()
        for w in (btn, chip, sel, icb, uh):
            self.addCleanup(shiboken6.delete, w)
        for w in (chip, sel, icb, uh):
            self.assertIsNotNone(getattr(w, '_vd_fx', None))
            self.assertTrue(w._vd_fx._wiggle_on)
        fx.trigger_wiggle()
        self.assertEqual(fx._wa.state(), QAbstractAnimation.Running)
        fx._wa.stop()
        # 透明色与不透明色混合必须单调过渡（不能在 t=0.5 处发红/发暗闪烁）
        from app import theme
        surf, tint = theme.c('surface'), theme.c('tint_err')
        hov = ui._over(surf, tint)
        self.assertEqual(hov.alpha(), 255)
        mid = ui._mix(surf, hov, 0.5)
        self.assertTrue(hov.green() <= mid.green() <= surf.green() or surf.green() <= mid.green() <= hov.green())
        pm0 = ui._over(surf, ui._mix(surf, tint, 0.0))
        pm5 = ui._over(surf, ui._mix(surf, tint, 0.5))
        pm1 = ui._over(surf, ui._mix(surf, tint, 1.0))
        self.assertTrue(min(pm0.green(), pm1.green()) - 1 <= pm5.green() <= max(pm0.green(), pm1.green()) + 1)

    def test_horizontal_only_scroll_area(self):
        import shiboken6
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QFrame, QHBoxLayout, QWidget
        from app import ui

        content = QWidget()
        content.setFixedHeight(40)
        lay = QHBoxLayout(content)
        lay.setContentsMargins(0, 4, 0, 4)
        for i in range(10):
            lay.addWidget(ui.Chip(f'网盘分区 {i}', 'folder'))
        sa = ui.SmoothScrollArea(bar=None)
        sa.setFrameShape(QFrame.NoFrame)
        sa.setWidgetResizable(True)
        sa.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        sa.setWidget(content)
        hbar_h = max(ui.SCROLL_LANE, sa.horizontalScrollBar().sizeHint().height())
        sa.setFixedSize(360, 40 + hbar_h + 2)
        self.addCleanup(shiboken6.delete, sa)
        sa.show()
        self.app.processEvents()
        self.assertIsNone(sa.overlay)
        self.assertEqual(sa.verticalScrollBar().maximum(), 0)
        self.assertGreater(sa.horizontalScrollBar().maximum(), 0)

    def test_rounded_dialogs_and_window_border(self):
        import shiboken6
        from PySide6.QtCore import QBuffer, QIODevice, Qt
        from PySide6.QtGui import QColor, QImage
        from PySide6.QtWidgets import QMainWindow
        from app import folder_dialog, titlebar, ui, widgets

        fd = folder_dialog.FolderDialog(title='新建视频分区')
        self.addCleanup(shiboken6.delete, fd)
        self.assertIsInstance(fd, ui.RoundedDialog)
        self.assertEqual(fd.objectName(), 'roundedDialog')
        self.assertTrue(fd.testAttribute(Qt.WA_TranslucentBackground))
        self.assertTrue(bool(fd.windowFlags() & Qt.FramelessWindowHint))
        self.assertEqual(fd.title_label.text(), '新建视频分区')
        self.assertGreaterEqual(fd.card.minimumWidth(), 480)

        td = folder_dialog.TextDialog(None, '重命名', '旧名字')
        self.addCleanup(shiboken6.delete, td)
        self.assertIsInstance(td, ui.RoundedDialog)
        self.assertEqual(td.title_label.text(), '重命名')

        img = QImage(120, 68, QImage.Format_RGB32)
        img.fill(QColor('#222222'))
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        img.save(buf, 'PNG')
        cd = widgets.CoverDialog(bytes(buf.data()), 'cover', '.')
        self.addCleanup(shiboken6.delete, cd)
        self.assertIsInstance(cd, ui.RoundedDialog)
        self.assertEqual(cd.title_label.text(), '封面预览')
        # 确认原有页内模态 ui.Dialog 未被遮蔽
        self.assertTrue(issubclass(ui.Dialog, ui.Overlay))
        self.assertTrue(hasattr(ui.Dialog, 'add_button'))

        mw = QMainWindow()
        mw.resize(400, 300)
        fl = titlebar.Frameless(mw)
        self.addCleanup(shiboken6.delete, mw)
        if titlebar._is_win10():
            self.assertIsNotNone(fl.border)
            self.assertTrue(fl.border.testAttribute(Qt.WA_TransparentForMouseEvents))
            self.assertTrue(mw.testAttribute(Qt.WA_TranslucentBackground))
            self.assertEqual(mw.objectName(), 'mainWin')

    def test_history_poster_card_and_parse_cover_lookup(self):
        import shiboken6, tempfile
        from PySide6.QtCore import QObject, Signal
        from PySide6.QtGui import QPixmap
        from app import history, library_ui

        class _FakeCovers(QObject):
            ready = Signal(str)
            key = staticmethod(library_ui.LibraryCovers.key)

            def get(self, rec, meta):
                return QPixmap(320, 180)

        # 解析记录（无 filepath）的缓存键互不冲突
        k1 = library_ui.LibraryCovers.key({'id': 1, 'pkey': 'bilibili:BV1a', 'filepath': ''})
        k2 = library_ui.LibraryCovers.key({'id': 2, 'pkey': 'bilibili:BV1b', 'filepath': ''})
        self.assertNotEqual(k1, k2)

        win = types.SimpleNamespace(_item_menu=lambda *_: None, _parse_menu=lambda *_: None,
                                    _reparse_record=lambda *_: None, notify=lambda *_: None)
        covers = _FakeCovers()
        dl_rec = dict(id=1, platform='B站', title='海报测试视频', url='https://b23.tv/x',
                      filepath='', exists=True, quality='1080P', size=6_000_000, ts=0)
        card = library_ui.VideoCard(win, covers, dl_rec, {'dur': 45}, ['B站', '1080P', '5.7 MB'])
        card.resize(280, library_ui.VideoCard.height_for(280))
        self.addCleanup(shiboken6.delete, card)
        self.assertEqual(card._hit(card._more_rect().center()), 'more')
        self.assertEqual(card._hit(card._play_rect().center()), 'play')

        p_rec = dict(id=2, kind='video', pkey='bilibili:BV1a', platform='B站', title='解析海报',
                     url='https://b23.tv/y', info='1080P', count=0, size=0, ts=0)
        pcard = library_ui.VideoCard(win, covers, p_rec, {'dur': 90}, ['B站', '1080P'], is_parse=True)
        pcard.resize(280, library_ui.VideoCard.height_for(280))
        self.addCleanup(shiboken6.delete, pcard)
        self.assertEqual(pcard._hit(pcard._folder_rect().center()), 'folder')
        self.assertEqual(pcard._hit(pcard._play_rect().center()), 'play')

        with tempfile.TemporaryDirectory() as td:
            h = history.History(os.path.join(td, 'h.db'))
            try:
                h.add_record('bilibili:BV1a', '测试', 'B站', 'up', 'https://b23.tv/x', '1080P', 'C:\\a.mp4', 1234,
                             meta={'dur': 45, 'thumb': 'https://img/a.jpg'})
                info = h.parse_download_info(['bilibili:BV1a', 'missing'])
                self.assertIn('bilibili:BV1a', info)
                self.assertEqual(info['bilibili:BV1a']['meta'].get('dur'), 45)
                self.assertNotIn('missing', info)
            finally:
                h.conn.close()

    def test_sidebar_collapsible_and_tree_animation(self):
        import shiboken6
        from PySide6.QtCore import QAbstractAnimation
        from app import ui

        hd = ui.SideHeader('视频分区', True)
        self.addCleanup(shiboken6.delete, hd)
        self.assertEqual(hd._rot, 0.0)
        hd._flip()
        self.assertFalse(hd.open)
        self.assertEqual(hd._ra.state(), QAbstractAnimation.Running)
        self.assertEqual(hd._ra.endValue(), -90.0)
        hd._ra.stop()

        tree = ui.TreeBox(open_=False)
        self.addCleanup(shiboken6.delete, tree)
        tree.resize(220, 0)
        for i in range(3):
            tree.items_layout.addWidget(ui.NavItem(f'条目 {i}', height=30, font_px=13))
        self.assertEqual(tree.height(), 0)
        tree.set_open(True, animate=True)
        self.assertEqual(tree._anim.state(), QAbstractAnimation.Running)
        self.assertGreater(tree._anim.endValue(), 80)
        # 中途反转收缩可正常打断
        closed = []
        tree.set_open(False, animate=False, on_collapsed=lambda: closed.append(True))
        self.assertEqual(tree.height(), 0)
        self.assertEqual(closed, [True])


def core_settings():
    from app import config
    return config.Settings()


if __name__ == '__main__':
    unittest.main()
