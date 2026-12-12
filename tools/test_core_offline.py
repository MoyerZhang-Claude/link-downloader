"""共享 Python 核心（电脑版、手机版都用）的离线回归测试：不联网、不碰真实账号，外部服务用本地服务器或替身代替。

运行：.venv\\Scripts\\python.exe tools\\test_core_offline.py
"""
import csv
import hashlib
import http.cookiejar
import http.server
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

_TMP = tempfile.mkdtemp(prefix='vd-test-')
os.environ['APPDATA'] = _TMP          # 数据目录放到临时文件夹：不动本机的设置和历史
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import comments, core, fastdl, gdrive, page_sniff, task_store  # noqa: E402


# ---------------------------------------------------------------- 工具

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


@unittest.skipUnless(importlib.util.find_spec('yt_dlp'), '没装 yt-dlp（GitHub 上的自动检查只装了 requests）')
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

    def test_extractor_chinese_message_is_used(self):
        raw = 'ERROR: [DouyinShare] 7311: 抖音未返回作品数据（可能已删除或设为私密）; please report this issue'
        self.assertEqual(core.friendly_error(Exception(raw))[0], '抖音未返回作品数据（可能已删除或设为私密）')
        raw = 'ERROR: [KuaishouShare] 没有找到视频地址'
        self.assertEqual(core.friendly_error(Exception(raw))[0], '没有找到视频地址')


class DownloadRetryTest(unittest.TestCase):
    """下载断了不要立刻连试 10 次就放弃（电脑刚睡醒、网络还没连上时一两秒就试完了）：重试之间要等一会儿"""

    def test_sleep_grows_and_is_capped(self):
        self.assertEqual([core._retry_sleep(n) for n in range(7)], [1, 2, 4, 8, 10, 10, 10])

    @unittest.skipUnless(importlib.util.find_spec('yt_dlp'), '没装 yt-dlp（GitHub 上的自动检查只装了 requests）')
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


class DanmakuModeTest(unittest.TestCase):
    def setUp(self):
        from app.config import Settings
        self.s = Settings()
        self.manager = core.DownloadManager(lambda: self.s, lambda t: None, lambda *args: None)

    def task(self, mode, url='http://127.0.0.1'):
        self.s.danmaku_mode = mode
        info = dict(title='test', id='1', ext='mp4', url=url + '/video.mp4', duration=10,
                    subtitles={'danmaku': [{'url': url + '/dm.xml', 'ext': 'xml'}]})
        option = core.QualityOption('高清', '720p', 'best', 'video')
        video = core.ParsedVideo(url, info, 'test', 'B站', 10, 'up', [option])
        task = core.DownloadTask(video, option, tempfile.mkdtemp(dir=_TMP))
        task.set_danmaku(self.s)
        return task

    def test_modes(self):
        from app.config import Settings
        self.assertEqual(Settings().danmaku_mode, 'burn')
        self.assertEqual(Settings(save_danmaku=False).danmaku_mode, 'clean')
        self.assertEqual(Settings(burn_danmaku=False).danmaku_mode, 'sidecar')
        self.assertEqual(Settings(keep_original=True).danmaku_mode, 'both')
        task = self.task('only')
        self.s.danmaku_mode = 'burn'
        self.assertEqual(task_store._snapshot([task])[0]['danmaku_mode'], 'only')
        self.assertEqual(task.estimated_size(), 0)
        self.assertFalse(task.save_subs)
        self.s.filename_template = 'title'
        self.assertIn('[无弹幕]', self.manager._outtmpl(self.task('clean'), self.s))

    @unittest.skipUnless(importlib.util.find_spec('yt_dlp'), '需要 yt-dlp')
    def test_requests(self):
        def serve(req, n):
            data = b'<i><d p="3,1,25,16777215,0,0,0,0">hello</d></i>' if req.path == '/dm.xml' else b'video'
            req.send_response(200)
            req.send_header('Content-Length', str(len(data)))
            req.end_headers()
            req.wfile.write(data)

        server = _Server(serve)
        self.addCleanup(server.close)
        missing = self.task('only', f'http://127.0.0.1:{server.port}')
        missing.video.info.pop('subtitles')
        self.manager._download(missing)
        self.assertEqual(missing.status, core.FAILED)
        self.assertFalse(server.seen)
        for mode, expected in [('only', {'/dm.xml'}), ('clean', {'/video.mp4'}),
                               ('sidecar', {'/video.mp4', '/dm.xml'})]:
            with self.subTest(mode=mode):
                server.seen.clear()
                task = self.task(mode, f'http://127.0.0.1:{server.port}')
                if mode == 'only':
                    task.section = (2, 5)
                self.s.danmaku_mode = 'burn'
                self.manager._download(task)
                self.assertEqual(task.status, core.DONE, task.error_raw)
                self.assertEqual({path for _, path, _ in server.seen}, expected)
                self.assertTrue(os.path.isfile(task.filepath))
                if mode == 'only':
                    self.assertTrue(task.filepath.endswith('.danmaku.ass'))
                    self.assertTrue(os.path.isfile(task.danmaku_xml))
                    with open(task.filepath, encoding='utf-8-sig') as f:
                        self.assertIn('0:00:01.00', f.read())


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


if __name__ == '__main__':
    unittest.main()
