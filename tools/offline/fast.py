"""多连接直链和下载器接入。"""
import contextlib
import errno
import hashlib
import io
import json
import os
import re
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from testkit import needs
from app import core, fastdl, fragfix
from .support import _Server, _urlopen, slow_suite
from .phone import _FakeNet
from . import _TMP


@slow_suite
class FastDownloadTest(unittest.TestCase):
    def test_connect_closes_http_error(self):
        from urllib.error import HTTPError
        data = io.BytesIO(b'expired')
        error = HTTPError('https://offline.invalid', 403, 'expired', {}, data)
        with self.assertRaises(HTTPError) as got:
            fastdl.connect(mock.Mock(side_effect=error), error.url, {}, lambda: False)
        self.assertIs(got.exception, error)
        self.assertEqual(error.code, 403)
        self.assertTrue(data.closed)

    def test_read_failure_closes_response(self):
        response = mock.Mock()
        response.read.side_effect = OSError('断流')
        stop = threading.Event()
        reader = fastdl.InterruptibleResponse(response, stop.is_set)
        with self.assertRaises(OSError):
            reader.read(1)
        timer = threading.Timer(0.6, stop.set)
        timer.start()
        try:
            with self.assertRaises(ValueError):
                reader.read(1)
        finally:
            timer.cancel()
        response.read.assert_called_once()

    def test_last_write_wakes_retrying_connection(self):
        """一条连接进入退避，另一条接手并写完全部字节后，不应再等重试计时。"""
        retrying = threading.Event()
        data = b'a' * (256 * 1024) + b'b' * (256 * 1024)
        attempts = []

        def serve(h, _):
            a, b = map(int, h.headers['Range'][6:].split('-'))
            if a:
                attempts.append(a)
                if len(attempts) == 1:
                    _FakeNet.reply(h, 503)
                    return
            elif b:
                retrying.wait(3)
            body = data[a:b + 1]
            _FakeNet.reply(h, 206, body, extra=[('Content-Range', f'bytes {a}-{b}/{len(data)}')])
            h.wfile.write(body)

        errors = []

        def opener(url, headers):
            from urllib.error import HTTPError
            try:
                return _urlopen(url, headers)
            except HTTPError as exc:
                errors.append(exc)
                self.addCleanup(exc.close)
                raise

        srv = _Server(serve)
        self.addCleanup(srv.close)
        root = Path(tempfile.mkdtemp(dir=_TMP))
        (root / 'neighbor').write_bytes(b'keep')
        dl = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/a'], {}, str(root / 'owned'), opener,
                                   connections=2, min_split=len(data) // 2)
        wait = dl._written.wait
        resumed = []

        def observe(timeout):
            if timeout != fastdl.RETRY_STEP:
                return wait(timeout)
            retrying.set()
            woke = wait(timeout)
            resumed.append(woke)
            return woke

        with mock.patch.object(fastdl, 'RETRY_STEP', 5), mock.patch.object(dl._written, 'wait', observe):
            dl.run()
        self.assertEqual(resumed, [True])
        self.assertEqual([e.closed for e in errors], [True])
        self.assertEqual((root / 'owned').read_bytes(), data)
        self.assertEqual((root / 'neighbor').read_bytes(), b'keep')
        self.assertEqual(attempts, [len(data) // 2] * 2)

    def test_last_write_wakes_idle_connections(self):
        """第二段等第一条连接闲下来才返回，合并不该再等它睡完固定的 250 毫秒。"""
        from pathlib import Path
        waiting = threading.Event()
        size = 256 * 1024
        data = b'a' * size + b'b' * size
        requests = []

        def serve(h, _):
            a, b = map(int, h.headers['Range'][6:].split('-'))
            requests.append((a, b))
            if a:
                waiting.wait(3)
            h.send_response(206)
            h.send_header('Content-Type', 'video/mp4')
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.write(data[a:b + 1])
        srv = _Server(serve)
        self.addCleanup(srv.close)
        path = Path(tempfile.mkdtemp(dir=_TMP)) / 'video.mp4'
        dl = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/a'], {}, str(path), _urlopen,
                                     connections=2, min_split=size)
        claim = dl._claim

        def observe():
            result = claim()
            if result is fastdl._WAIT:
                waiting.set()
            return result
        dl._claim = observe
        with mock.patch.object(fastdl, 'time', wraps=time) as clock:
            dl.run()
        self.assertTrue(waiting.is_set())
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(dl.fetched, len(data))
        self.assertCountEqual(requests, [(0, 0), (0, size - 1), (size, len(data) - 1)])
        clock.sleep.assert_not_called()

    def test_cancel_stalled_last_bytes_releases_slot(self):
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        data = b'a' * (4 * 256 * 1024) + b'last'
        stop, reached, release = (threading.Event() for _ in range(3))

        def serve(h, n):
            h.send_response(200)          # 不支持 Range，末尾不返回
            h.send_header('Content-Type', 'video/mp4')
            h.send_header('Content-Length', str(len(data)))
            h.end_headers()
            if h.path == '/a' and 'Range' not in h.headers:
                h.wfile.write(data[:-4])
                reached.set()
                release.wait(8)
                h.wfile.write(data[-4:])
            else:
                h.wfile.write(data)
        srv = _Server(serve)
        self.addCleanup(srv.close)
        root = Path(tempfile.mkdtemp(dir=_TMP))
        neighbors = [root / x for x in ('a.mp4', 'a.mp4.b.part', 'mine.txt')]
        for f in neighbors:
            f.write_bytes(b'keep')

        def run(n):
            return fastdl.download([f'http://127.0.0.1:{srv.port}/{n}'], {}, str(root / (n + '.part')),
                                   _urlopen, is_cancelled=stop.is_set if n == 'a' else None)
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                first, second = pool.submit(run, 'a'), pool.submit(run, 'b')
                self.assertTrue(reached.wait(4))
                time.sleep(0.2)
                stop.set()
                with self.assertRaises(fastdl.Cancelled):
                    first.result(timeout=2)
                self.assertTrue(Path(second.result(timeout=3)).read_bytes() == data)
                (root / 'a.part').write_bytes(b'new task')
            finally:
                release.set()
        self.assertEqual((root / 'a.part').read_bytes(), b'new task')
        self.assertTrue(all(f.read_bytes() == b'keep' for f in neighbors))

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

    def test_cancel_stalled_page_probe(self):
        """探测已拿到响应头，识别登录网页时收不到正文。取消应释放下载位并保留已有进度。"""
        from concurrent.futures import ThreadPoolExecutor

        for status in (200, 206):
            with self.subTest(status=status), ThreadPoolExecutor(max_workers=1) as pool:
                reached, release, stop, closed = (threading.Event() for _ in range(4))
                root = Path(tempfile.mkdtemp(dir=_TMP))
                before = {'a.part': b'partial', 'a.part.vdstate': b'progress', 'b.part': b'neighbor'}
                for name, data in before.items():
                    (root / name).write_bytes(data)

                def read(size):
                    reached.set()
                    release.wait(5)
                    return b'<html>'

                def opener(url, headers):
                    if status == 206 and headers['Range'] == 'bytes=0-0':
                        return mock.Mock(status=206, url=url, headers={'Content-Type': 'text/html',
                                                                    'Content-Range': 'bytes 0-0/5000'})
                    return mock.Mock(status=status, url=url, headers={}, read=read, close=closed.set)

                try:
                    result = pool.submit(fastdl.download, ['https://example.invalid/a'], {}, str(root / 'a.part'),
                                         opener, is_cancelled=stop.is_set, state_path=str(root / 'a.part.vdstate'))
                    self.assertTrue(reached.wait(2))
                    stop.set()
                    with self.assertRaises(fastdl.Cancelled):
                        result.result(timeout=1)
                    self.assertEqual(pool.submit(lambda: 'next').result(timeout=1), 'next')
                finally:
                    release.set()
                self.assertTrue(closed.wait(2))
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)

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

    def closed_event(self, body):
        closed = threading.Event()
        close = body.close

        def finish():
            close()
            closed.set()
        body.close = finish
        return closed

    def test_short_sequential(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        user = folder / 'movie.mp4'
        user.write_bytes(b'keep')
        for code, size, span in [(200, 8, ''), (206, 4, 'bytes 0-3/8'), (206, 4, 'bytes 4-7/8')]:
            with self.subTest(code=code, span=span):
                path = folder / 'movie.mp4.part'
                body = io.BytesIO(b'abcd')
                closed = self.closed_event(body)
                body.status = code
                body.headers = {'Content-Length': str(size), 'Content-Range': span}
                dl = fastdl.FastDownloader(['demo'], {}, str(path), lambda *_: body)
                with self.assertRaises(fastdl.DownloadFailed):
                    dl._single()
                self.assertTrue(closed.wait(2))
                self.assertEqual(user.read_bytes(), b'keep')
        body = io.BytesIO(b'abcdefgh')
        body.status = 206
        body.headers = {'Content-Range': 'bytes 0-7/8'}
        fastdl.FastDownloader(['demo'], {}, str(path), lambda *_: body)._single()
        self.assertEqual(path.read_bytes(), b'abcdefgh')

    def test_compare_rejects_longer_range(self):
        body = io.BytesIO(b'abcde')
        closed = self.closed_event(body)
        body.status = 206
        body.headers = {'Content-Range': 'bytes 0-4/8'}
        dl = fastdl.FastDownloader(['demo'], {}, '', lambda *_: body)
        dl.total = 8
        self.assertFalse(dl._compare(io.BytesIO(b'abcdefgh'), 0, 4))
        self.assertTrue(closed.wait(2))

    def test_tag_switch_at_second_chunk(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        user, path = folder / 'file', folder / 'file.part'
        user.write_bytes(b'user')
        seen = []

        def open_part(url, headers):
            a, b = map(int, headers['Range'][6:].split('-'))
            seen.append(a)
            body = io.BytesIO((b'A' if a == 0 else b'B') * (b - a + 1))
            body.status = 206
            body.headers = {'Content-Type': 'video/mp4', 'Content-Range': f'bytes {a}-{b}/8',
                            'ETag': '"first"' if a == 0 else '"second"'}
            return body
        dl = fastdl.FastDownloader(['demo'], {}, str(path), open_part, connections=1, max_request=4)
        with mock.patch.object(fastdl, 'RETRY_STEP', .001), self.assertRaisesRegex(fastdl.DownloadFailed, '刚才的不一样'):
            dl.run()
        self.assertEqual(seen, [0, 0, 4])
        self.assertEqual(path.read_bytes(), b'AAAA' + bytes(4))
        self.assertEqual(user.read_bytes(), b'user')

    def test_range_unavailable_keeps_progress_for_the_same_file(self):
        """原地址上的第二段已取不到。保留第一段，核对一致后才从第二段接着下。"""
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'file.part'
        seen = []

        def open_part(url, headers):
            a, b = map(int, headers['Range'][6:].split('-'))
            seen.append((url, a))
            if url == 'old' and a:
                raise urllib.error.HTTPError(url, 416, 'Range Not Satisfiable', {}, io.BytesIO())
            body = io.BytesIO(b'abcdefgh'[a:b + 1])
            body.status = 206
            body.headers = {'Content-Type': 'application/octet-stream', 'Content-Range': f'bytes {a}-{b}/8',
                            'ETag': '"other"' if url == 'other' else '"same"'}
            return body

        def fetch(url):
            fastdl.download([url], {}, str(path), open_part, connections=1, max_request=4, resource='video',
                            state_path=str(path) + '.vdstate', bind_part=True)

        with mock.patch.object(fastdl, 'RETRY_STEP', 0), self.assertRaisesRegex(fastdl.DownloadFailed, '刚才的不一样'):
            fetch('old')
        self.assertEqual(fastdl.saved_progress(str(path), str(path) + '.vdstate'), (4, 8))
        with self.assertRaises(fastdl.ChangedPart):
            fetch('other')
        self.assertEqual(path.read_bytes(), b'abcd' + bytes(4))
        fetch('new')
        self.assertEqual(path.read_bytes(), b'abcdefgh')
        self.assertEqual(seen, [('old', 0), ('old', 0), ('old', 4), ('other', 0), ('new', 0), ('new', 4)])

    def test_out_of_order_with_clock_jumps(self):
        from itertools import cycle
        size = 256 * 1024
        data = b'a' * size + b'b' * size
        later = threading.Event()
        replies = []

        def serve(h, _):
            a, b = map(int, h.headers['Range'][6:].split('-'))
            if not a and b:
                later.wait(3)
            h.send_response(206)
            h.send_header('Content-Type', 'video/mp4')
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            if b:
                replies.append((a, clock.time()))
            h.wfile.write(data[a:b + 1])
            if a:
                later.set()

        srv = _Server(serve)
        self.addCleanup(srv.close)
        path = Path(tempfile.mkdtemp(dir=_TMP)) / 'video.mp4'
        with mock.patch.object(fastdl, 'time', wraps=time) as clock:
            clock.time.side_effect = cycle((10_000, 1))
            for _ in range(3):
                later.clear()
                replies.clear()
                dl = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/a'], {}, str(path), _urlopen,
                                            connections=2, min_split=size)
                dl.run()
                self.assertEqual(replies, [(size, 10_000), (0, 1)])
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(dl.fetched, len(data))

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
    def _range_server(data, delay=lambda start: 0.0, sent=None, strong=False, busy=lambda a, b: False):
        """支持 Range 的服务器：每 64KB 停 delay(这一段的起点) 秒（模拟慢线路），sent 记下一共发了多少字节。busy(起点, 终点)：这次只回一句话"""
        def handle(h, n):
            rng = h.headers.get('Range', '') or f'bytes=0-{len(data) - 1}'
            a, b = rng.replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            if busy(a, b):
                h.send_response(200)
                h.send_header('Content-Type', 'application/json')
                h.end_headers()
                h.wfile.write(b'{"code":50013,"msg":"busy"}')
                return
            h.send_response(206)
            if strong:
                h.send_header('ETag', '"same"')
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

    def test_resume_on_another_mirror_with_same_md5_tag(self):
        """同一个文件放在几家云上（B站）：各家的 ETag 都是内容的 MD5，只是大小写不同。
        暂停、重开后测速选中另一家节点，要接着下，不能当成内容变了。MD5 不同或不是 MD5 的标记，照旧不续用。"""
        data = os.urandom(6 * 1024 * 1024 + 77)
        tags = {'/ali': '"27A310F5E2D15CBFD9A15B592BC7CC9F"', '/cos': '"27a310f5e2d15cbfd9a15b592bc7cc9f"',
                '/other': '"37a310f5e2d15cbfd9a15b592bc7cc9f"', '/multi': '"27a310f5e2d15cbfd9a15b592bc7cc9f-1"'}
        sent = []

        def handle(h, n):
            a, b = h.headers['Range'].replace('bytes=', '').split('-')
            a, b = int(a), min(int(b), len(data) - 1)
            h.send_response(206)
            h.send_header('ETag', tags[h.path])
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            for i in range(a, b + 1, 64 * 1024):
                chunk = data[i:min(i + 64 * 1024, b + 1)]
                h.wfile.write(chunk)
                sent.append(len(chunk))
                time.sleep(0.03)
        srv = _Server(handle)
        self.addCleanup(srv.close)
        self.assertTrue(fastdl._same_tag(tags['/ali'], tags['/cos']))
        for other in ('/other', '/multi'):
            self.assertFalse(fastdl._same_tag(tags['/cos'], tags[other]), other)
        self.assertFalse(fastdl._same_tag('"Abc"', '"abc"'))       # 不是 MD5 的标记要一字不差
        for second, resumes in (('/cos', True), ('/other', False), ('/multi', False)):
            with self.subTest(second=second):
                path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'v.mp4.part')
                state = path + '.vdstate'
                stop = threading.Event()
                kw = dict(connections=4, state_path=state, bind_part=True, resource=('video', 'fmt'))
                with self.assertRaises(fastdl.Cancelled):
                    fastdl.download([f'http://127.0.0.1:{srv.port}/ali'], {}, path, _urlopen, is_cancelled=stop.is_set,
                                    on_progress=lambda done, *_: stop.set() if done > len(data) // 3 else None, **kw)
                first = sum(sent)
                before = Path(path).read_bytes()
                sent.clear()
                run = lambda: fastdl.download([f'http://127.0.0.1:{srv.port}{second}'], {}, path, _urlopen, restored=True, **kw)  # noqa: E731
                if resumes:
                    run()
                    with open(path, 'rb') as f:
                        self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())
                    self.assertLess(sum(sent), len(data) - first // 2)       # 只补没下完的，没有整份重读
                else:
                    with self.assertRaises(fastdl.ChangedPart):
                        run()
                    self.assertEqual(Path(path).read_bytes(), before)
                    self.assertTrue(os.path.exists(state))
                sent.clear()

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

    def test_tail_that_never_comes(self):
        """最后一点一直不给，可每次都连得上：以前一直换连接，停在 99% 没完没了。只卡几次的照常下完"""
        data, tail, sick, asked, hold, busy = os.urandom(900 * 1024), 800 * 1024, [3], [], threading.Event(), [0]

        def handle(h, n):
            a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
            b = min(b, len(data) - 1)
            if b > 1023 and busy[0]:            # 开头试探的那次不算
                busy[0] -= 1
                h.send_response(403)
                h.send_header('Content-Length', '0')
                h.end_headers()
                return
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            if b >= tail:
                asked.append(a)
                if len(asked) <= sick[0]:
                    h.wfile.write(data[a:max(a, tail)])
                    h.wfile.flush()
                    hold.wait(30)
                    return
            h.wfile.write(data[a:b + 1])
        srv = _Server(handle)
        self.addCleanup(srv.close)
        self.addCleanup(hold.set)
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 't.bin')
        for name, value in (('STALL', 0.2), ('STALL_FIRST', 0.2), ('STALL_MAX', 0.3), ('GIVE_UP', 2.0)):
            self.enterContext(mock.patch.object(fastdl, name, value))

        def run(to, until=float('inf')):
            fastdl.download([f'http://127.0.0.1:{srv.port}/t'], {}, to, _urlopen, connections=2, state_path=to + '.state',
                            is_cancelled=lambda: time.monotonic() > until)
        run(path)
        with open(path, 'rb') as f:
            self.assertTrue(f.read() == data)
        sick[0], busy[0] = 10 ** 6, 1                   # 一开头拒绝过一次，后来好好的：不能说成是因为拒绝
        with self.assertRaises(fastdl.Broken):          # 平时两三秒，机器很忙时十几秒。以前永远不停，一分钟后被这里取消
            run(path + '2', time.monotonic() + 60)
        got, total = fastdl.saved_progress(path + '2', path + '2.state')
        self.assertTrue(700 * 1024 < got < total, got)              # 下好的留着，再来时只补剩下的
        sick[0] = 0
        run(path + '2')
        with open(path + '2', 'rb') as f:
            self.assertTrue(f.read() == data)

    def test_idle_connections_do_not_fight_over_the_tail(self):
        """每次都要等一会儿才有回应（走代理时常见）：最后只剩一两段时，空闲的连接不能把还在等回应的抢过来，那样谁都得从头等，一直停在 99%"""
        data = os.urandom(6 * 1024 * 1024)

        def handle(h, n):
            a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
            b = min(b, len(data) - 1)
            time.sleep(0.9 if b else 0)
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            for i in range(a, b + 1, 16 * 1024):
                h.wfile.write(data[i:min(i + 16 * 1024, b + 1)])
                time.sleep(0.004 * (1 + n % 4))         # 有快有慢，不会一起下完
        srv = _Server(handle)
        self.addCleanup(srv.close)
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'f.bin')
        for name in ('STEAL_MIN_AGE', 'STEAL_IDLE', 'STALL', 'STALL_FIRST', 'STALL_MAX', 'GIVE_UP'):
            self.enterContext(mock.patch.object(fastdl, name, getattr(fastdl, name) / 5))       # 都按一样的比例缩短
        end = time.monotonic() + 60         # 平时三四秒。以前永远下不完，到这时被取消，抛 Cancelled
        fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/f'], {}, path, _urlopen, connections=6, min_split=512 * 1024,
                              is_cancelled=lambda: time.monotonic() > end).run()
        with open(path, 'rb') as f:
            self.assertTrue(f.read() == data)

    def test_first_reply_wins_the_tail(self):
        """最后一段还在等回应，空闲的连接又要了一份：哪份先等到用哪份。只认后要的那份的话，它没有回应就一直停在 99%。
        下完马上结束，不等还没有回应的那条"""
        data, hold, asked = os.urandom(600 * 1024), threading.Event(), []

        def handle(h, _n):
            a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
            b = min(b, len(data) - 1)
            if a:
                asked.append(a)
                if len(asked) > 1:
                    hold.wait(60)       # 后来再要的都没有回应
                    return
                time.sleep(2)           # 第一次要的，两秒才有回应
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.write(data[a:b + 1])
        srv = _Server(handle)
        self.addCleanup(srv.close)
        self.addCleanup(hold.set)
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'r.bin')
        for name, value in (('STEAL_MIN_AGE', 0.2), ('STALL_FIRST', 200.0), ('STALL_MAX', 200.0)):
            self.enterContext(mock.patch.object(fastdl, name, value))
        end = time.monotonic() + 30         # 平时两秒多。以前永远下不完，到这时被取消，抛 Cancelled
        fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/r'], {}, path, _urlopen, connections=2, min_split=256 * 1024,
                              is_cancelled=lambda: time.monotonic() > end).run()
        self.assertLess(time.monotonic(), end - 20)     # 没有回应的那条要等满十秒才会超时，不能等它
        with open(path, 'rb') as f:
            self.assertTrue(f.read() == data)
        self.assertEqual((len(asked), len(set(asked))), (2, 1))

    def test_who_takes_over_the_tail(self):
        """快下完时，哪条的活可以给空闲的连接。接手的也要从头等服务器回应，算下来不会更快的不接"""
        now = 1000.0
        self.enterContext(mock.patch.object(fastdl, 'time', mock.Mock(monotonic=lambda: now)))
        d = fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(_TMP, 'c.bin'), _urlopen, connections=8)
        d._run_start, d._run_done, d._alive = now - 100, 0, 8

        def claim(speed, live=4, reply=1.0, left=400, patience=8.0, waited=30.0, age=20.0, got=0.0, quiet=0.0):
            """平均每条一秒 speed KB；这一条等回应等了 waited 秒，从有数据起过了 age 秒、一秒 got KB，上次有数据是 quiet 秒前，还剩 left KB"""
            s = fastdl._Seg(0, int(age * got + left) * 1024, int(age * got) * 1024)
            s.busy, s.patience, s.recv, s.fetch_start, s.first, s.last_recv = True, patience, s.done, now - waited, now - age, now - quiet
            d._segs, d._live, d._reply, d.done = [s], live, reply, speed * live * 100 * 1024
            other = d._claim()
            return None if other is fastdl._WAIT else other
        # 还在等回应的：平常要等的时间过了再要一份，再要的那份等得更久，隔得也更久
        self.assertIsNone(claim(1000, waited=2.9))
        self.assertEqual([claim(1000, waited=w, patience=p).patience for w, p in ((3.1, 8.0), (6.1, 16.0))], [16, 20])
        self.assertIsNone(claim(1000, waited=5.9, patience=16.0, reply=5.0))
        self.assertIsNotNone(claim(1000, waited=3.1, patience=16.0, reply=0.1))     # 平常马上就有回应的，不越隔越久
        self.assertIsNotNone(claim(1000, waited=3.1, left=1))       # 只剩一点点也要，不然最后几 KB 要一直等它
        for name, taken, args in (
                ('慢得多', True, {'got': 100}), ('不算慢', False, {'got': 300}), ('慢，可是只剩一点，自己下完更快', False, {'got': 100, 'left': 100}),
                ('等了很久才有数据，刚开始下', False, {'got': 100, 'age': 2.0}), ('没有数据了', True, {'got': 1000, 'quiet': 2.5}),
                ('有数据，只剩一点', False, {'got': 1000, 'quiet': 2.5, 'left': 60}),
                ('延迟大，数据一阵一阵地来', False, {'got': 1000, 'quiet': 2.5, 'reply': 3.0}),
                ('只剩两条在下，和它们比', True, {'got': 100, 'live': 2, 'speed': 500}), ('大家都这么慢', False, {'got': 100, 'live': 8, 'speed': 125}),
                ('只慢一点，可是能早十秒下完', True, {'got': 20, 'speed': 40}), ('只慢一点，早不到五秒', False, {'got': 50, 'speed': 100}),
                ('只慢一点，早的几秒全花在等回应上', False, {'got': 20, 'speed': 40, 'reply': 6.0, 'age': 60.0})):
            with self.subTest(name):
                self.assertEqual(claim(**{'speed': 1000, **args}) is not None, taken)

    def test_late_reply_of_a_replaced_connection(self):
        """等太久换掉的连接，后来才有回应：不能再把那一段拿回去。它的文件已经关了，拿了就没人下，文件中间缺一块"""
        data, late = os.urandom(300 * 1024), threading.Event()
        asked = []

        def handle(h, _n):
            a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
            b = min(b, len(data) - 1)
            if b:
                asked.append(a)
                if len(asked) == 1:
                    late.wait(20)           # 第一条：等到换了第二条才有回应
                else:
                    late.set()
                    time.sleep(1)           # 第二条晚一点才有回应
            h.send_response(206)
            h.send_header('Content-Type', 'video/mp4')
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.write(data[a:b + 1])
        srv = _Server(handle)
        self.addCleanup(srv.close)
        self.addCleanup(late.set)
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'l.bin')
        for name, value in (('STALL_FIRST', 0.6), ('STALL_MAX', 30.0)):
            self.enterContext(mock.patch.object(fastdl, name, value))
        fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/l'], {}, path, _urlopen, connections=1).run()
        self.assertEqual(len(asked), 2)
        with open(path, 'rb') as f:
            self.assertTrue(f.read() == data)

    def test_a_lost_piece_is_not_called_finished(self):
        """万一漏了一段（没有连接管，也没记着没下完）：不能当成下完了，也不能把这样的进度存下来，不然接着下时以为那段早就有了"""
        srv = self._range_server(os.urandom(600 * 1024))
        self.addCleanup(srv.close)
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'h.bin')
        d = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/h'], {}, path, _urlopen, connections=2, min_split=256 * 1024, state_path=path + '.state')
        start = d._start

        def lose(url_i, seg=None):
            if len(d._segs) > 1:
                d._segs.pop()
            start(url_i, seg)
        d._start = lose
        with self.assertRaisesRegex(fastdl.DownloadFailed, '下载不完整'):
            d.run()
        self.assertFalse(os.path.exists(path + '.state'))

    def test_address_that_never_replies_is_left_alone(self):
        """两个地址，一个除了第一次询问都没有回应，另一个每条连接给一点就卡住：换连接时不再换回没有回应的那个，不然每次都要白等好几秒"""
        data, hold, asked = os.urandom(1280 * 1024), threading.Event(), {'dead': 0, 'live': 0}

        def server(name, give):
            def handle(h, _n):
                a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
                b = min(b, len(data) - 1)
                asked[name] += bool(b)
                if b and not give:
                    hold.wait(60)
                    return
                h.send_response(206)
                h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
                h.send_header('Content-Length', str(b - a + 1))
                h.end_headers()
                h.wfile.write(data[a:min(b + 1, a + max(give, 1))])
                h.wfile.flush()
                if b + 1 > a + give > a:
                    hold.wait(60)
            srv = _Server(handle)
            self.addCleanup(srv.close)
            return f'http://127.0.0.1:{srv.port}/{name}'
        urls = [server('dead', 0), server('live', 112 * 1024)]
        self.addCleanup(hold.set)
        for name, value in (('STALL', 0.3), ('STALL_FIRST', 0.8), ('STALL_MAX', 1.6), ('GIVE_UP', 30.0)):
            self.enterContext(mock.patch.object(fastdl, name, value))
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.bin')
        end = time.monotonic() + 60
        fastdl.FastDownloader(urls, {}, path, _urlopen, connections=4, min_split=256 * 1024, is_cancelled=lambda: time.monotonic() > end).run()
        with open(path, 'rb') as f:
            self.assertTrue(f.read() == data)
        self.assertGreater(asked['live'], 10)
        self.assertLess(asked['dead'], 7)           # 一开始分给它的两条，加上还没看出来它不回应时换过去的

    def test_address_that_always_refuses(self):
        """三个地址，两个一直拒绝，能用的那个有几条连接没有回应：不能躲开它、只试拒绝的那两个，不然连接一条条减少，最后报 403"""
        data, hold, lock, asked = os.urandom(3 << 20), threading.Event(), threading.Lock(), {'bad': 0, 'good': 0}

        def bad(h, _n):
            asked['bad'] += 1
            hold.wait(0.3)                  # 这时候能用的那个已经给过数据了
            h.send_response(403)
            h.send_header('Content-Length', '0')
            h.end_headers()

        def good(h, _n):
            a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
            b = min(b, len(data) - 1)
            with lock:
                asked['good'] += b - a > 1024       # 开头要一个字节、1 KB 的是核对
                n = asked['good'] if b - a > 1024 else 0
            if n in (2, 3, 4):
                hold.wait(60)
                return
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            if n == 1:                      # 慢慢给一点，那几条才看得出来是没有回应；然后断开
                h.wfile.write(data[a:a + 128 * 1024])
                for i in range(a + 128 * 1024, a + 368 * 1024, 8 * 1024):
                    h.wfile.write(data[i:i + 8 * 1024])
                    h.wfile.flush()
                    hold.wait(0.1)
                h.close_connection = True
                return
            h.wfile.write(data[a:b + 1])
        urls = []
        for name, handle in (('good', good), ('bad', bad), ('bad2', bad)):
            srv = _Server(handle)
            self.addCleanup(srv.close)
            urls.append(f'http://127.0.0.1:{srv.port}/{name}')
        self.addCleanup(hold.set)
        for name, value in (('STALL', 0.3), ('STALL_FIRST', 0.8), ('STALL_MAX', 1.6), ('GIVE_UP', 30.0), ('RETRY_STEP', 0.05)):
            self.enterContext(mock.patch.object(fastdl, name, value))
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.bin')
        end = time.monotonic() + 60
        d = fastdl.FastDownloader(urls, {}, path, _urlopen, connections=4, min_split=256 * 1024, is_cancelled=lambda: time.monotonic() > end)
        d.run()
        with open(path, 'rb') as f:
            self.assertTrue(f.read() == data)
        self.assertLessEqual(asked['bad'], 4)       # 一开始分给它们各一条，换着再各试一次，以后有别的就不再找它们
        self.assertEqual(d._alive, 4)               # 不是连接太多，不能少开

    def test_good_address_goes_bad(self):
        """好的那个地址下到一半不行了（开始拒绝，或者再也不回应），另一个头一次又正好没有回应：不能一直回头问坏的，马上去试另一个"""
        data = os.urandom(1 << 20)
        for how in ('拒绝', '不回应'):
            hold, asked = threading.Event(), {'a': 0, 'b': 0}

            def handle(h, name, how=how, hold=hold, asked=asked):
                a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
                b = min(b, len(data) - 1)
                asked[name] += b - a > 1024             # 开头要一个字节、1 KB 的是核对
                n = asked[name] if b - a > 1024 else 0
                if name == 'a' and n > 1 and how == '拒绝':
                    h.send_response(403)
                    h.send_header('Content-Length', '0')
                    h.end_headers()
                    return
                if n > 1 if name == 'a' else n == 1:
                    hold.wait(60)
                    return
                h.send_response(206)
                h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
                h.send_header('Content-Length', str(b - a + 1))
                h.end_headers()
                h.wfile.write(data[a:b + 1 if name == 'b' or not n else a + 256 * 1024])       # 第一个给一点就断开
                h.close_connection = True
            with self.subTest(how):
                urls = []
                for name in 'ab':
                    srv = _Server(lambda h, _n, name=name, handle=handle: handle(h, name))
                    self.addCleanup(srv.close)
                    urls.append(f'http://127.0.0.1:{srv.port}/{name}')
                self.addCleanup(hold.set)
                path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'g.bin')
                with mock.patch.multiple(fastdl, STALL=0.3, STALL_FIRST=0.8, STALL_MAX=1.6, RETRY_STEP=0.05):
                    end = time.monotonic() + 20         # 平时一两秒、四五秒
                    fastdl.FastDownloader(urls, {}, path, _urlopen, connections=1, is_cancelled=lambda end=end: time.monotonic() > end).run()
                with open(path, 'rb') as f:
                    self.assertTrue(f.read() == data)
                self.assertLessEqual(asked['a'], 4)
                hold.set()

    def test_which_address_next(self):
        """有好几个地址时先问哪个：现在好好的 → 很久没问过的 → 刚刚没有回应过的 → 先不用的（其中从来没给过数据的最后）"""
        now = [1000.0]
        self.enterContext(mock.patch.object(fastdl, 'time', mock.Mock(monotonic=lambda: now[0])))
        self.enterContext(mock.patch.object(fastdl, 'RETRY_STEP', 0.0))

        def make(deaf, fed):
            now[0] = 1000.0
            d = fastdl.FastDownloader([str(i) for i in range(len(deaf))], {}, os.path.join(_TMP, 'w.bin'), _urlopen, connections=4)
            d._deaf, d._fed, d._live, d._alive, d._last_data = list(deaf), set(fed), 4, 4, 990.0
            return d
        for deaf, fed, first, using, want in (
                ([0, 0, 0], (), 0, None, 0), ([0, 0, 0], (), 2, None, 2), ([0, 0, 0], (), 1, 0, 1),
                ([990, 0], (), 0, None, 1), ([990, 980], (), 0, None, 1), ([930, 0], (), 0, None, 0),       # 太久以前的不算
                ([1060, 0, 0], (0,), 0, None, 1), ([1060, 1050, 1005], (0, 1), 0, None, 1),
                ([0, 990], (), 1, 0, 1), ([0, 1060], (), 1, 0, 0), ([990], (), 1, 0, 0)):       # 正在用的不行了，换一个；没有别的才接着用
            with self.subTest(deaf=deaf, fed=fed, first=first, using=using):
                self.assertEqual(make(deaf, fed)._pick(first, using), want)
        # 断了一阵网，第一个地址当时没有回应；网好了以后另外两个能用、但是慢：嫌慢要换时，也回头试试第一个
        for deaf, slow, want in (([990, 0, 0], False, 1), ([990, 0, 0], True, 0), ([1005, 0, 0], True, 1), ([1060, 0, 990], True, 1)):
            with self.subTest('嫌慢换', deaf=deaf, slow=slow):
                self.assertEqual(make(deaf, (1,))._next(2, slow), want)
        with self.subTest('刚刚没有回应过的，先让一条去试，别的不跟着白等'):
            d = make([990, 0, 930], (1,))
            self.assertEqual([d._next(1, True), d._next(1, True), d._next(0, True), d._deaf], [2, 2, 1, [990, 0, 930]])
            self.assertEqual([d._next(2, True), d._next(2, True), d._deaf], [0, 1, [1008, 0, 930]])
            now[0] = 1009.0
            self.assertEqual([d._next(2, True), d._next(2, True)], [0, 1])
            d = make([1060, 1050], ())                      # 都先不用的：不改
            self.assertEqual((d._next(0, True), d._deaf), (1, [1060, 1050]))

        def ask(d, answer, waits=0, patience=fastdl.STALL_FIRST):
            """一条连接从第一个地址问起。answer：每个地址怎么样，'403'、几秒没有回应、None（好好的）"""
            asked, me = [], fastdl._Conn(0)
            me.file = mock.Mock()

            def fetch(_seg, _me, url, _window):
                asked.append(int(url))
                got = answer[int(url)]
                if got == '403':
                    raise urllib.error.HTTPError(url, 403, 'no', {}, None)
                if got == '慢':
                    raise fastdl._Slow()
                if got:
                    now[0] += got
                    raise TimeoutError()

            def claim():
                if len(asked) >= 20 or asked and answer[asked[-1]] is None:
                    return None
                if len(waited) < waits:
                    waited.append(1)
                    return fastdl._WAIT
                seg = fastdl._Seg(0, 1 << 20)
                seg.patience = patience
                return seg
            waited, d._fetch, d._claim = [], fetch, claim
            d._work(me, None)
            return asked, [max(0, round(at - now[0])) for at in d._deaf], d._fed, d._alive
        for name, d, args, want in (
                ('都拒绝：换着试，两次就少开一条', make([0, 0], ()), (['403', '403'],), ([0, 1], [0, 0], set(), 3)),
                ('以前给过数据，现在也拒绝了', make([0, 0, 0], (0, 2)), (['403', '403', '403'],), ([0, 1, 2, 0], [0, 0, 0], set(), 3)),
                ('别的好好的，就它拒绝：不算这条连接失败', make([0, 1060, 0], (1,)), (['403', None, '403'],), ([0, 2, 1], [5, 60, 5], {1}, 4)),
                ('白等得越久，躲得越久', make([0, 0], (1,)), ([10, None],), ([0, 1], [60, 0], {1}, 4)),
                ('好的那个拒绝了，先不用的也得问', make([0, 1060], (0,)), (['403', None],), ([0, 1], [0, 0], set(), 4)),
                ('好的那个偶尔没回应，还是它', make([0, 1060], (0,)), ([10, None],), ([0] * 6 + [1], [0, 0], {0}, 4)),
                ('接连两次都没有回应：不再当它是好的', make([0, 1060], (0,)), ([10, None], 0, 16.0), ([0, 1], [0, 0], set(), 4)),
                ('等着的时候知道它不行了，换一个问', make([995, 0], ()), ([10, None], 1), ([1], [0, 0], set(), 4)),
                ('等着的时候它好好的，不换', make([995, 0], (0,)), ([None, 10], 1), ([0], [0, 0], {0}, 4)),
                ('嫌慢换掉：刚才断过的也试试', make([0, 995, 0], (0,)), (['慢', None, None],), ([0, 1], [0, 8, 0], {0}, 4)),
                ('断了换掉：先用没断过的', make([0, 995, 0], (0,)), (['403', None, None],), ([0, 2], [0, 0, 0], set(), 4))):
            with self.subTest(name):
                now[0] = 1000.0
                self.assertEqual(ask(d, *args), want)
        with self.subTest('新开的连接也先看哪个能用'):
            d, began = make([995, 0], ()), []
            Path(d.path).write_bytes(b'')
            d._work = lambda me, _seg: began.append(me.url_i)
            for n in (0, 1):
                d._worker(n)
            d._worker(0, fastdl._Seg(0, 9))         # 接着下别人剩下的：用指定的那个
            self.assertEqual(began, [1, 1, 0])

    def test_which_address_after_no_reply(self):
        """一条连接等了 8 秒没有回应，换一条：哪个地址先不用、换哪个"""
        now = [0.0]

        def clock():
            now[0] += 0.001
            return now[0]
        self.enterContext(mock.patch.object(fastdl, 'time', mock.Mock(monotonic=clock)))
        for name, deaf, fed, last_data, patience, want in (
                ('别的都有数据，就它没有：先不用', [0, 0], {0, 1}, 995, 8.0, (1, [60, 0], {0, 1})),
                ('大家都没有数据，多半是断网了：不怪它', [0, 0], {0}, 990, 8.0, (1, [0, 0], {0})),
                ('谁都还没给过数据：不怪它', [0, 0], set(), 990, 8.0, (1, [0, 0], set())),
                ('只有它从来没给过：先不用', [0, 0], {1}, 990, 8.0, (1, [60, 0], {1})),
                ('以前给过数据，偶尔没回应：另一个更不行，还是它', [0, 1050], {0}, 990, 8.0, (0, [0, 50], {0})),
                ('接连两次都没有：另一个也得试试', [0, 1050], {0}, 980, 16.0, (1, [0, 0], set()))):
            with self.subTest(name):
                now[0] = 1000.0
                d = fastdl.FastDownloader(['0', '1'], {}, os.path.join(_TMP, 'n.bin'), _urlopen, connections=1)
                d.total, d._live, d._alive, d._last_data, d._answered, started = 1 << 20, 1, 1, last_data, 1000.0, []
                d._deaf, d._fed, s = list(deaf), set(fed), fastdl._Seg(0, 1 << 20)
                s.busy, s.by, s.patience, s.fetch_start = True, fastdl._Conn(0), patience, 1000 - patience
                s.by.file, s.last_recv, d._segs = mock.Mock(), s.fetch_start, [s]

                def start(url_i, _seg=None, d=d, started=started):
                    started.append(url_i)
                    d._idle.set()
                d._start = start
                d._watch()
                self.assertEqual((*started, [max(0, round(at - 1000)) for at in d._deaf], d._fed), want)
        for name, got, want in (('一直没有回应，换没断过的', 0, 2), ('只是慢，刚才断过的也试试', 1 << 16, 1)):
            with self.subTest(name):
                now[0] = 1000.0
                d = fastdl.FastDownloader(['0', '1', '2'], {}, os.path.join(_TMP, 'n.bin'), _urlopen, connections=1)
                d.total, d._live, d._alive, d._last_data, d._answered, started = 1 << 20, 1, 1, 999.0, 1000.0, []
                d._deaf, d._fed, s = [0, 995, 0], {0}, fastdl._Seg(0, 1 << 20)
                s.busy, s.by, s.patience, s.fetch_start, s.recv = True, fastdl._Conn(0), 8.0, 991.0, got
                s.by.file, s.last_recv, s.first, d._segs = mock.Mock(), 999.5 if got else 991.0, 992.0, [s]

                def start(url_i, seg, d=d, started=started):
                    started.append((url_i, seg.hold))
                    d._idle.set()
                d._start, d._crawls = start, lambda s, now: bool(s.recv)
                d._watch()
                self.assertEqual(started, [(want, 5.0 if got else 2.5)])    # 换过一次还慢的，下次看久一点再下结论，最多 20 秒
                d._idle.clear()
                s = fastdl._Seg(0, 1 << 20)
                s.busy, s.by, s.fetch_start, s.first, s.last_recv, s.recv, s.hold = True, fastdl._Conn(0), 991.0, 992.0, 1e9, 1 << 16, 16.0
                s.by.file, d._segs, d._crawls = mock.Mock(), [s], lambda *_: True
                d._watch()
                self.assertEqual(started[1][1], 20.0)

    def test_all_refused_at_once(self):
        """几条连接同时被拒绝：不能都以为还有别的连接在，一起走光，最后只说一句「下载不完整」"""
        size = 4 << 20

        class Probe(io.BytesIO):
            status, headers = 206, {'Content-Range': f'bytes 0-0/{size}', 'Content-Type': 'video/mp4'}

        def opener(url, headers):
            if headers['Range'] == 'bytes=0-0':
                return Probe(b'x')
            time.sleep(0.02 - time.monotonic() % 0.02)      # 同时醒来
            raise ConnectionRefusedError(10061, 'refused')
        self.enterContext(mock.patch.object(fastdl, 'RETRY_STEP', 0.0))
        for i in range(12):
            with self.subTest(i), self.assertRaises(ConnectionRefusedError):
                fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(tempfile.mkdtemp(dir=_TMP), 'q.bin'), opener, connections=4,
                                      min_split=256 * 1024).run()

    def test_pause_does_not_wait_for_the_next_retry(self):
        """连不上、正隔几秒再试的时候点暂停：马上停，不等下一次重试"""
        stop = threading.Event()

        class Probe(io.BytesIO):
            status, headers = 206, {'Content-Range': 'bytes 0-0/4194304', 'Content-Type': 'video/mp4'}

        def opener(url, headers):
            if headers['Range'] == 'bytes=0-0':
                return Probe(b'x')
            threading.Timer(0.5, stop.set).start()
            raise ConnectionResetError(10054, 'reset')
        self.enterContext(mock.patch.object(fastdl, 'RETRY_STEP', 30.0))
        t0 = time.monotonic()
        with self.assertRaises(fastdl.Cancelled):
            fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(tempfile.mkdtemp(dir=_TMP), 'z.bin'), opener, connections=2,
                                  is_cancelled=stop.is_set).run()
        self.assertLess(time.monotonic() - t0, 20)

    def test_finds_crawling_connections(self):
        """有数据、但是慢得离谱的连接要换掉。平常就慢的看久一点再下结论；换好了以后照常看，不能越换越迟钝；
        所有连接一起慢下来，也要隔一阵子换一遍试试，不能当成网就这么慢，一直停在那"""
        clock = [1000.0]
        self.enterContext(mock.patch.object(fastdl, 'time', mock.Mock(monotonic=lambda: clock[0])))

        def make(n, usual):
            d = fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(_TMP, 'c.bin'), _urlopen, connections=n)
            d._pace.add(usual * 1024, 1, 16)
            for i in range(n):
                s = fastdl._Seg(i << 24, (i + 1) << 24)
                s.busy, s.fetch_start, s.last_recv, s.mark, s.recv = True, clock[0], clock[0], clock[0], 1024
                d._segs.append(s)
            return d

        def run(d, seconds, speed):
            """过这么久，每条一秒收 speed(第几段) KB。返回第几秒看出第几段慢得离谱"""
            found = []
            for _ in range(int(seconds * 5)):
                clock[0] += 0.2
                for i, s in enumerate(d._segs):
                    s.recv += int(speed(i) * 1024 / 5)
                    if d._crawls(s, clock[0]):
                        found.append((round(clock[0] - began), i))
                        s.hold, s.seen, s.recv, s.mark, s.fetch_start = min(2 * s.hold, 20), 0, 1024, clock[0], clock[0]        # 换了一条
            return found
        began = clock[0]
        d = make(4, 200)
        self.assertEqual(run(d, 6, lambda i: 200 if i else 1), [(3, 0)])            # 平常很快：两三秒就看得出来
        self.assertEqual(run(d, 30, lambda i: 200), [])
        began = clock[0]
        self.assertEqual(run(d, 4, lambda i: 200 if i else 1)[:1], [(3, 0)])        # 换好了的，下次还是两三秒
        began = clock[0]
        self.assertEqual(run(make(4, 8), 24, lambda i: 8 if i else 0.5), [(8, 0), (16, 0)])     # 平常一秒 8 KB：看八秒
        began = clock[0]
        self.assertEqual(run(make(4, 1), 30, lambda i: 1 if i else 0.1), [(20, 0)])     # 平常一秒 1 KB：最多看二十秒
        began, d = clock[0], make(8, 100)
        run(d, 20, lambda i: 0.5)                       # 一起慢下来，换了也没用：越隔越久，最后约一分钟换一遍，一遍里每条只换一次
        began = clock[0]
        found = run(d, 600, lambda i: 0.5)
        self.assertTrue(all(9 <= sum(i == k for _at, i in found) <= 13 for k in range(8)), found)
        for got, best, again in ((0, 100, False), (200, 100, False), (400, 1000, False), (5000, 100, True)):       # 换完一下子多了很多：新开的能快，马上再换一遍
            with self.subTest('换完多了多少', got=got):
                d._best = best << 10
                d._tried, d._try_done, d._try_at, d._gap, d._live, began = clock[0], d.done, clock[0] + 60, 60.0, 8, clock[0]
                for s in d._segs:                       # 都是刚换过的
                    s.fetch_start, s.mark, s.seen, s.hold = clock[0], clock[0], s.recv, 5.0
                d.done += got << 10
                self.assertEqual((len(run(d, 21, lambda i: 0.5)), d._gap), (8, 20.0) if again else (0, 60.0))
        began = clock[0]
        fixed = set()
        for _ in range(100):                            # 换一条就好：别的也很快跟着换好
            fixed |= {i for _at, i in run(d, 4, lambda i: 100 if i in fixed else 0.5)}
        self.assertEqual(len(fixed), 8)

    def _slow_server(self, data, rate, before=lambda: None):
        """一共就这么快（rate[0] 字节/秒，None 不限），几条连接分着用。before：回了头、给数据之前"""
        lock, at = threading.Lock(), [0.0]

        def handle(h, _n):
            a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
            b = min(b, len(data) - 1)
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.flush()
            if b:
                before()
            while a <= b:
                n = min(b + 1 - a, 512 if rate[0] else len(data))
                with lock:
                    at[0] = max(at[0], time.monotonic()) + (n / rate[0] if rate[0] else 0)
                    until = at[0]
                time.sleep(max(0, until - time.monotonic()))
                h.wfile.write(data[a:a + n])
                a += n
        srv = _Server(handle)
        self.addCleanup(srv.close)
        return f'http://127.0.0.1:{srv.port}/s'

    def test_far_away_is_not_slow(self):
        """延迟很大（转了几道的代理、卫星）：几秒才有回应，刚开始每隔一个来回才来一小点，后面越来越快。
        不能当成慢、当成卡住去换：换一条又从头涨起，几条连接在最后一段上抢来抢去，一直停在 99%"""
        clock = [1000.0]
        self.enterContext(mock.patch.object(fastdl, 'time', mock.Mock(monotonic=lambda: clock[0])))
        d = fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(_TMP, 'c.bin'), _urlopen, connections=4)
        d._pace.add(2 << 20, 1, 16)
        d._run_start, d._run_done, d.done, d.total, d._live, d._best = 900.0, 0, 200 << 20, 201 << 20, 4, 8 << 20
        for reply, warm in ((3.0, True), (0.1, False)):
            with self.subTest(reply=reply):
                s = fastdl._Seg(0, 1 << 20)
                s.busy, s.fetch_start, s.first, s.last_recv, s.mark, s.recv = True, 996.0, 1000.0, 1003.5, 1000.0, 44 * 1024
                clock[0], d._reply, d._segs = 1004.0, reply, [s]
                self.assertEqual((d._straggler() is None, d._crawls(s, clock[0])), (warm, not warm))
                clock[0] = s.last_recv = 1016.0         # 十几秒了还是这么慢，就是真的慢
                self.assertTrue(d._straggler() is s and d._crawls(s, clock[0]))
        s.recv, s.fetch_start = 4 << 20, 1014.0
        self.assertEqual([s.stuck(1021.0, reply) for reply in (0.1, 6.0)], [True, False])       # 平常很快的，5 秒没有数据
        for d._reply, slow in (3.0, False), (0.1, True):        # 数据一阵一阵地来：看的时间不能比一个来回还短
            s.recv = s.seen = 4 << 20
            s.mark, s.first = 1000.0, 900.0
            self.assertEqual(d._crawls(s, 1002.7), slow)

        took = [0.0]

        def opener(_url, _headers):
            clock[0] += took[0]
            return mock.MagicMock(status=206, headers={'Content-Range': f'bytes 0-1023/{d.total}'}, read=mock.Mock(side_effect=[b'x' * 1024, b'']))
        d.urlopen, d._reply, got = opener, 0.0, []
        for took[0] in (1.0, 25.0, 1.0, 1.0):           # 中间断了一次网：等的那 25 秒不能让以后都等很久
            s = fastdl._Seg(0, 1024)
            s.patience, d._deaf = 20.0, [clock[0] + 60]
            d._segs, me = [s], fastdl._Conn(0)
            me.file = mock.Mock(write=len)
            d._fetch(s, me, 'http://127.0.0.1:1/x', 8)
            got.append(round(d._reply, 1))
            self.assertEqual((s.patience, d._deaf), (8, [0]))       # 有回应了：以后照常等，也不用再躲着它
        self.assertEqual(got, [1.0, 7.0, 4.0, 2.5])
        d._reply, took[0], d.urlopen = 10.0, 0, mock.Mock(side_effect=OSError)
        s = fastdl._Seg(0, 1024)
        self.assertRaises(OSError, d._fetch, s, fastdl._Conn(0), 'http://127.0.0.1:1/x', 8)
        self.assertEqual(s.patience, 15)                # 平常十秒才有回应的，不能还是八秒就换

    def test_reads_little_at_a_time_when_slow(self):
        """快的时候一次收得多，省电；一慢下来马上退回 1 KB，不然一块要收很久，看着像没有数据"""
        clock, asked, data = [1000.0], [], bytes(1 << 20)
        self.enterContext(mock.patch.object(fastdl, 'time', mock.Mock(monotonic=lambda: clock[0], sleep=time.sleep)))

        def opener(_url, headers):
            a, b = (int(x) for x in headers['Range'][6:].split('-'))
            body = io.BytesIO(data[a:b + 1])

            def read(n):
                asked.append(n)
                clock[0] += 0.5 if n == 32 * 1024 and asked.count(n) == 1 else 0
                return body.read(n)
            return mock.MagicMock(status=206, headers={'Content-Range': f'bytes {a}-{b}/{len(data)}'}, read=read)
        d = fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(_TMP, 'c.bin'), opener, connections=1)
        s, me = fastdl._Seg(0, len(data)), fastdl._Conn(0)
        d._segs, d._deaf, d.total, me.file = [s], [0], len(data), mock.Mock(write=len)
        d._fetch(s, me, 'http://127.0.0.1:1/x', 8)
        self.assertEqual((asked[:2], asked[asked.index(32 * 1024) + 1], max(asked)), ([1024, 2048], 1024, 256 * 1024))

    def test_very_slow_network_keeps_going(self):
        """网很慢，几条连接分着用：哪一条都要好一会儿才收满 16 KB，可一直有数据。不能当成卡死，断开重来，那样永远下不动"""
        data, rate = os.urandom(1200 * 1024), [160 * 1024]
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'v.bin')
        for name, value in (('STALL', 0.3), ('STALL_FIRST', 0.3), ('STALL_MAX', 0.3), ('GIVE_UP', 1.5)):
            self.enterContext(mock.patch.object(fastdl, name, value))

        def progress(done, _total, _speed):
            if done > 400 * 1024:           # 看够了：剩下的快点下完
                rate[0] = None
        d = fastdl.FastDownloader([self._slow_server(data, rate)], {}, path, _urlopen, connections=4, min_split=256 * 1024, on_progress=progress)
        d.run()
        with open(path, 'rb') as f:
            self.assertTrue(f.read() == data)
        self.assertLess(d.stalls, 4)

    def test_one_address_expired_and_the_other_never_answers(self):
        """下到一半，一个地址过期了（403），另一个从来不回应：以前当成断网，一直等下去。要报出来，由外面重新解析"""
        data, left, hold = os.urandom(3 << 20), [1 << 20], threading.Event()
        self.addCleanup(hold.set)

        def serve(h, _n):
            a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
            b = min(b, len(data) - 1)
            h.close_connection = True
            if h.path == '/b':
                hold.wait(30)
                return
            if left[0] <= 0:
                h.send_response(status)
                h.send_header('Content-Length', '0')
                h.end_headers()
                return
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.write(data[a:min(b + 1, a + 200_000)])
            left[0] -= min(b + 1 - a, 200_000)
        srv = _Server(serve)
        self.addCleanup(srv.close)
        for name, value in (('STALL', 0.3), ('STALL_FIRST', 0.3), ('STALL_MAX', 0.3), ('GIVE_UP', 1.5), ('RETRY_STEP', 0.05)):
            self.enterContext(mock.patch.object(fastdl, name, value))
        for status, conns in ((403, 4), (403, 1), (503, 2)):
            with self.subTest(status=status, conns=conns):
                left[0], end = 1 << 20, time.monotonic() + 20       # 平时三四秒
                path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'g.bin')
                d = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/{x}' for x in 'ab'], {}, path, _urlopen, connections=conns, min_split=256 << 10,
                                          state_path=path + '.state', is_cancelled=lambda end=end: time.monotonic() > end)
                with self.assertRaises(urllib.error.HTTPError) as e:
                    d.run()
                self.assertEqual(e.exception.code, status)
                self.assertGreater(d.done, 900_000)                 # 下好的都留着，重新解析以后接着下
                self.assertTrue(os.path.exists(path + '.state'))

    def test_weak_network_uses_fewer_connections(self):
        """网慢到光是几条连接握手就把它占满：以前谁也等不到数据，到点一起断开、再一起重连，一个字节都下不动。
        要自己少开几条；网好了再加回去，还和原来一样快"""
        data, rate, lock, at = os.urandom(3 * 1024 * 1024), [90 * 1024], threading.Lock(), [0.0]
        now_open, most = [0], [0]

        def queue(size):
            with lock:
                at[0] = max(at[0] if rate[0] else 0, time.monotonic()) + (size / rate[0] if rate[0] else 0)
                until = at[0]
            time.sleep(max(0, until - time.monotonic()))

        def handle(h, _n):
            a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
            b = min(b, len(data) - 1)
            with lock:
                now_open[0] += 1
                most[0] = max(most[0], now_open[0]) if not rate[0] else 0
            try:
                queue(2 * 1024 if b else 0)                 # 加密握手
                h.send_response(206)
                h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
                h.send_header('Content-Length', str(b - a + 1))
                h.end_headers()
                while a <= b:
                    n = min(b + 1 - a, 32 * 1024)           # 一次来一阵
                    queue(n)
                    h.wfile.write(data[a:a + n])
                    a += n
                    time.sleep(0 if rate[0] else 0.03)
            finally:
                with lock:
                    now_open[0] -= 1
        srv = _Server(handle)
        self.addCleanup(srv.close)
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'w.bin')
        for name in ('STALL', 'STALL_FIRST', 'STALL_MAX', 'GIVE_UP', 'MORE_WAIT', 'SPARE_WAIT', 'CRAWL_WAIT'):
            self.enterContext(mock.patch.object(fastdl, name, getattr(fastdl, name) / 10))      # 时间都缩成十分之一，速度放大十倍
        self.enterContext(mock.patch.object(fastdl, 'CROWD', fastdl.CROWD * 10))
        self.enterContext(mock.patch.object(fastdl, 'CRAWL', fastdl.CRAWL * 10))
        fewest = [8]

        def progress(done, _total, _speed):
            fewest[0] = min(fewest[0], d._live or 8)
            if done > 300 * 1024:                           # 这么慢也下了这么多，够了：网好了
                rate[0] = None
        end = time.monotonic() + 60
        d = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/w'], {}, path, _urlopen, connections=8, min_split=256 * 1024,
                                  on_progress=progress, is_cancelled=lambda: time.monotonic() > end)
        d.run()
        with open(path, 'rb') as f:
            self.assertTrue(f.read() == data)
        self.assertLess(fewest[0], 6)
        self.assertGreaterEqual(most[0], 6)

    def test_one_less_connection_only_when_too_slow(self):
        """一条连接一直等不到数据：断网、别的都很快时照样另开一条；只有网太慢才少开一条，它那一段放回去等别人领；
        平常就要等这么久的，先接着等"""
        for name, recent, patience, reply, more, urls in (
                ('刚断网', 0, 8.0, 3.0, True, 1), ('等了更久还是谁都没有', 0, 16.0, 0.1, False, 1), ('别的有一点', 4 * 1024, 8.0, 3.0, False, 1),
                ('别的有一点，平常回应很快：只是这条没连好', 4 * 1024, 8.0, 0.1, True, 1), ('别的都很快', 1 << 20, 16.0, 3.0, True, 1),
                ('别的有一点，平常就要九秒才有回应', 4 * 1024, 8.0, 9.0, None, 1), ('平常要十五秒：最多等二十秒', 4 * 1024, 16.0, 15.0, None, 1),
                ('等了二十秒还没有', 4 * 1024, 20.0, 15.0, False, 1), ('要九秒才有回应，可是别的都很快', 1 << 20, 8.0, 9.0, True, 1),
                ('别的有一点，换一个地址试试', 4 * 1024, 8.0, 3.0, True, 2)):
            with self.subTest(name):
                d = fastdl.FastDownloader([f'http://127.0.0.1:1/{i}' for i in range(urls)], {}, os.path.join(_TMP, 'l.bin'), _urlopen, connections=4)
                now, started = time.monotonic(), []
                s, other = fastdl._Seg(0, 1 << 20), fastdl._Seg(1 << 20, 2 << 20)
                for x in (s, other):
                    x.by = fastdl._Conn(0)
                    x.by.file = mock.Mock()
                    x.busy, x.fetch_start, x.last_recv = True, now - patience - 1, now - patience - 1
                s.patience, other.recv, other.last_recv, other.first, other.mark, other.seen = patience, 1 << 20, now, now - 9, now, 1 << 20
                d._segs, d._live, d._alive, d._answered, d.total, d._deaf = [s, other], 4, 4, now, 2 << 20, [0] * urls
                d._reply, d._last_data = reply, now if recent else now - 60
                d._start = lambda url_i, seg=None, started=started: started.append(seg)

                looks = []

                def wait(seconds, d=d, recent=recent, looks=looks):
                    time.sleep(seconds)     # _watch 隔一会儿看一次：第一次看之前到了这么多，看三次就停
                    d.done += 0 if looks else recent
                    looks.append(1)
                    return len(looks) > 3
                d._idle = mock.Mock(wait=wait)
                d._watch()
                rest = next(x for x in d._segs if x.start == 0)
                self.assertEqual((len(started), d._live, rest.busy), {True: (1, 4, True), False: (0, 3, False), None: (0, 4, True)}[more])
                self.assertEqual((rest.patience, rest is s), (min(2 * reply, 20), True) if more is None else (min(2 * patience, 20), False))
                self.assertEqual([x > now + 50 for x in d._deaf], [recent > 0] + [False] * (urls - 1))     # 别的都有数据，就它没有回应：先不用；断网的时候不能怪它

    def test_connections_come_back(self):
        """少开了以后怎么加回去：断网时少开的，网好了一起加；网慢时少开的隔半分钟加一条试试，真的快了加一倍接着试，没快就再隔半分钟"""
        clock = [1000.0]
        self.enterContext(mock.patch.object(fastdl, 'time', mock.Mock(monotonic=lambda: clock[0])))
        for name, reply, speed, want in (
                ('断网，恢复以后每条一秒 20 KB', 1.0, lambda at, n: 20 * n if at > 30 else 0, [(0, 1), (8, 1), (36, 5)]),
                ('每条只给 5 KB', 8.0, lambda at, n: 5 * n, [(30, 1), (38, 2), (46, 4)]), ('一共就 5 KB', 8.0, lambda at, n: 5, [(30, 1), (60, 1), (90, 1)])):
            with self.subTest(name):
                d = fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(_TMP, 'l.bin'), _urlopen, connections=8)
                s = fastdl._Seg(0, 1 << 30)
                s.by, s.busy, s.patience = fastdl._Conn(0), True, 16.0
                s.by.file, s.fetch_start, s.last_recv = mock.Mock(), clock[0] - 17, clock[0] - 17
                d._segs, d._live, d._alive, d.total, d._deaf, d._reply, began, added = [s], 2, 8, 1 << 30, [0], reply, clock[0], []
                if speed(0, 1):
                    d._last_data = began
                d._start = lambda *_: added.append(round(clock[0] - began))

                def wait(_seconds, d=d, speed=speed, began=began):
                    clock[0] += 0.2
                    d.done += int(speed(clock[0] - began, d._live) * 1024 / 5)
                    d._answered = clock[0]
                    return clock[0] - began > 99
                d._idle = mock.Mock(wait=wait)
                d._watch()
                self.assertEqual([(at, added.count(at)) for at in sorted(set(added))], want)

    def test_everything_was_stuck_from_the_start(self):
        """开头连上的那几条全被卡在一秒 4 KB、后来新开的正常（换了代理的节点）：不能一直守着那几条。真的连一遍，内容不错"""
        data, began = os.urandom(3 << 20), []

        def serve(h, _n):
            a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
            b = min(b, len(data) - 1)
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.close_connection = True
            if b - a > 1024:                            # 开头要一个字节、1 KB 的是核对
                began.append(time.monotonic())
                if began[-1] - began[0] < 0.4:
                    for i in range(a, b + 1, 400):
                        h.wfile.write(data[i:i + 400])
                        time.sleep(0.1)
            h.wfile.write(data[a:b + 1])
        srv = _Server(serve)
        self.addCleanup(srv.close)
        for conns in (2, 4):
            with self.subTest(conns=conns):
                path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'e.bin')
                began.clear()
                with mock.patch.multiple(fastdl, STALL_FIRST=1.0, CRAWL_WAIT=1.0, TRY_GAP=1.0, SPARE_WAIT=0.25):
                    end = time.monotonic() + 15         # 平时两三秒
                    d = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/e'], {}, path, _urlopen, connections=conns,
                                              state_path=path + '.state', is_cancelled=lambda end=end: time.monotonic() > end)
                    d.run()
                with open(path, 'rb') as f:
                    self.assertTrue(f.read() == data)
                self.assertFalse(os.path.exists(path + '.state'))

    def test_tries_one_more_when_all_crawl(self):
        """每条都只有一秒几 KB：隔一阵多开一条试试，越隔越久。原来的不动；没连上就把那一段还回去，不算地址的错。
        本来就快的、快下完的、平常好几秒才有回应的（真慢的网）不去试"""
        clock = [1000.0]
        self.enterContext(mock.patch.object(fastdl, 'time', mock.Mock(monotonic=lambda: clock[0])))
        for name, reply, each, left, connects, want in (
                ('每条 1 KB，试的那条没连上', 0.5, 1, 1 << 30, False, [(10, 3), (20, 3), (40, 3), (80, 3), (140, 3)]),
                ('每条 1 KB，试的那条也这么慢：下次换掉它', 0.5, 1, 1 << 30, True, [(10, 3), (20, 3), (40, 3), (80, 3), (140, 3)]),
                ('第 14 秒快过一下', 0.5, 1, 1 << 30, False, [(10, 3), (22, 3), (32, 3), (52, 3), (92, 3)]),
                ('第 45 秒快过一下：再慢下来马上再试', 0.5, 1, 1 << 30, False, [(10, 3), (20, 3), (40, 3), (53, 3), (63, 3), (83, 3), (123, 3)]),
                ('停了一阵，第 14 秒才又有数据：先看 10 秒', 0.5, 1, 1 << 30, False, [(23, 3), (33, 3), (53, 3), (93, 3)]),
                ('停了一阵，第 57 秒才又有数据：不提前', 0.5, 1, 1 << 30, False, [(10, 3), (20, 3), (40, 3), (80, 3), (140, 3)]),
                ('以前很快：归「每条都换一遍」管', 0.5, 1, 1 << 30, False, []), ('都在写盘', 0.5, 1, 1 << 30, False, []),
                ('每条 7 KB', 3.9, 7, 1 << 30, False, [(10, 3), (20, 3), (40, 3), (80, 3), (140, 3)]), ('每条 9 KB', 0.5, 9, 1 << 30, False, []),
                ('平常四秒才有回应', 4.0, 1, 1 << 30, False, []), ('半分钟就能下完', 0.5, 1, 55 << 10, False, [])):
            with self.subTest(name):
                clock[0] = 1000.0
                d = fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(_TMP, 'l.bin'), _urlopen, connections=2)
                d.total, d._live, d._alive, d._reply, d._deaf, d._last_data, started = left, 2, 2, reply, [0], clock[0], []
                d._segs, began, d._crawls = [fastdl._Seg(0, left // 2), fastdl._Seg(left // 2, left)], clock[0], lambda *_: False
                d._best = 200 << 10 if '以前很快' in name else 0
                for s in d._segs:
                    s.by, s.busy, s.fetch_start, s.last_recv, s.recv = fastdl._Conn(0), True, clock[0] - 5, clock[0], 1024
                    s.by.file, s.writing = mock.Mock(), left * ('写盘' in name)
                old = list(d._segs)

                def start(_i, seg, d=d, old=old, began=began, started=started):
                    started.append((int(clock[0] - began), d._live))
                    self.assertTrue(seg.trial and seg.busy and seg in d._segs and all(s in d._segs and s.busy for s in old))
                    self.assertEqual(d.done + sum(s.remaining() for s in d._segs), d.total)
                    seg.by, seg.fetch_start, seg.last_recv, seg.patience = fastdl._Conn(0), clock[0], clock[0], 8.0
                    seg.by.file = mock.Mock()

                at = int(re.search(r'第 (\d+) 秒|$', name)[1] or 0)

                def wait(_seconds, d=d, old=old, each=each, connects=connects, began=began, left=left, name=name, at=at):
                    clock[0] += 0.2
                    for s in d._segs:
                        if '停了一阵' in name and at - 13 < clock[0] - began < at:
                            s.last_recv = clock[0]
                        elif s in old or connects and clock[0] - s.fetch_start > 0.5:
                            s.recv, s.last_recv = s.recv + each * 205, clock[0]
                            s.done += each * 205
                            d.done += each * 205
                    if '快过一下' in name and abs(clock[0] - began - at) < 0.1:
                        old[0].done, d.done = old[0].done + (2 << 20), d.done + (2 << 20)
                    d._last_data = d._answered = clock[0]
                    return clock[0] - began > min(150, left / 2300)
                d._start, d._idle = start, mock.Mock(wait=wait)
                d._watch()
                self.assertEqual((started, d._alive, d._deaf, d.stalls), (want, 2, [0], 0))
                self.assertEqual((d._live, len(d._segs), all(s in d._segs for s in old)), (3, 3, True) if want and connects else (2, 2, True))
                self.assertEqual(d.done + sum(s.remaining() for s in d._segs), d.total)

    def test_where_the_extra_one_goes(self):
        """多开的那条分哪一段、连哪个地址；没用上的那一段怎么还回去；停下时不开；收过数据再卡住的照平常的办"""
        clock = [1000.0]
        self.enterContext(mock.patch.object(fastdl, 'time', mock.Mock(monotonic=lambda: clock[0])))

        def make(*sizes):
            d = fastdl.FastDownloader(['0', '1', '2'], {}, os.path.join(_TMP, 'l.bin'), _urlopen, connections=len(sizes))
            d._live = d._alive = len(sizes)
            d._deaf, d.total, d._last_data, d._answered, at = [0, 995.0, 0], sum(sizes), clock[0], clock[0], 0
            for size in sizes:
                s = fastdl._Seg(at, at + size)
                at, s.busy, s.by, s.recv, s.fetch_start, s.last_recv = at + size, True, fastdl._Conn(0), 1, 990.0 + at / 1e6, clock[0]
                s.by.file = mock.Mock()
                d._segs.append(s)
            return d
        d = make(1000, 5000, 3000)
        (url_i, seg), = d._try_more()                       # 分最大的那段的一半；刚刚没有回应过的地址也试
        self.assertEqual((url_i, seg.start, seg.end, d._live, [s.end for s in d._segs]), (1, 3500, 6000, 4, [1000, 3500, 9000, 6000]))
        for s in d._segs:
            s.writing = 1
        self.assertEqual((d._try_more(), d._live), ([], 4))
        for name, change, merged in (('还在下', {}, True), ('没有人在下', {'busy': False}, False), ('已经收完了', {'done': 1000}, False),
                                     ('正在写最后一块', {'writing': 1000}, False), ('不挨着', {'end': 900}, False)):
            with self.subTest(name):
                d = make(1000, 1000)
                first, seg = d._segs
                for k, v in change.items():
                    setattr(first, k, v)
                d._give_back(seg)
                self.assertEqual((first.end, seg in d._segs), (2000, False) if merged else (change.get('end', 1000), True))
        d = make(1000, 1000)                                # 已经不等它了，它才醒过来：那一段早就还掉了
        late = fastdl._Seg(1000, 1000)
        late.trial = late.busy = True
        d._release(late)
        self.assertEqual([(s.start, s.end) for s in d._segs], [(0, 1000), (1000, 2000)])
        for name, live, recv, stop, want in (
                ('没有连上：还回去', 2, 0, False, ([], 1, [(0, 2000)], 0)), ('本来就有的那条没连上：换一条接着连', 2, 0, False, ([(1000, False)], 2, [(0, 1000), (1000, 2000)], 1)),
                ('只剩它了：换一条接着连', 1, 0, False, ([(1000, False)], 1, [(0, 1000), (1000, 2000)], 1)),
                ('收过数据再卡住：换一条接着下', 2, 1, False, ([(1000, False)], 2, [(0, 1000), (1000, 2000)], 1)), ('要停下了：不开', 1, 9, True, ([], 0, [(0, 1000), (1000, 2000)], 0))):
            with self.subTest(name):
                clock[0] = 1000.0
                d, started = make(1000, 1000), []
                old, seg = d._segs
                seg.trial, seg.recv, seg.last_recv, seg.fetch_start, d._live, d._alive = '本来' not in name, recv, 980.0, 979.0, live, 1
                old.last_recv = 1e9
                if stop:
                    seg.last_recv, d.is_cancelled, d._best = 1e9, lambda: clock[0] >= 1009.5, 0
                    d.total, old.end, old.done, seg.start, seg.end = 1 << 30, 1 << 29, 0, 1 << 29, 1 << 30

                def start(_i, s, started=started):
                    started.append((s.start, s.trial))
                    s.by, s.fetch_start, s.last_recv = fastdl._Conn(0), clock[0], 1e9
                    s.by.file = mock.Mock()

                def wait(_seconds, d=d, stop=stop):
                    clock[0] += 0.2
                    d.done += 200 * stop
                    d._last_data = d._answered = clock[0]
                    return clock[0] > (1012 if stop else 1000.3)
                d._start, d._idle, d._crawls = start, mock.Mock(wait=wait), lambda *_: False
                d._watch()
                if stop:
                    self.assertEqual((started, d._live), ([], -1))      # 两条都不等了
                else:
                    self.assertEqual((started, d._live, sorted((s.start, s.end) for s in d._segs), d.stalls), want)

    def test_the_extra_connection_is_refused(self):
        """试着多开的那条被拒绝、断开：把那一段还给原来的那条，它自己走掉，不少开别的，也不怪那个地址"""
        for how in ('拒绝', '断开', '不按分段给'):
            with self.subTest(how):
                d = fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(_TMP, 'l.bin'), _urlopen, connections=4)
                old, rest = fastdl._Seg(0, 5 << 20), fastdl._Seg(5 << 20, 9 << 20)
                old.busy = rest.busy = rest.trial = True
                d._segs, d._live, d._alive, d.total, d._deaf, asked = [old, rest], 5, 4, 9 << 20, [0], []

                def refuse(seg, _me, _url, _window, asked=asked, how=how):
                    asked.append(seg)
                    raise {'拒绝': urllib.error.HTTPError('http://127.0.0.1:1/x', 403, 'no', {}, None), '断开': ConnectionResetError(),
                           '不按分段给': fastdl.RangeUnsupported()}[how]
                d._fetch = refuse
                with open(d.path, 'wb'):
                    pass
                d._worker(0, rest)
                self.assertEqual((asked, d._segs, old.start, old.end, d._live, d._alive, d._deaf, d._fatal),
                                 ([rest], [old], 0, 9 << 20, 4, 4, [0], None))
        with self.subTest('只剩它了：不能走，再要几次还是拒绝才报错'):
            d = fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(_TMP, 'l.bin'), _urlopen, connections=1)
            rest = fastdl._Seg(5 << 20, 9 << 20)
            rest.busy = rest.trial = True
            d._segs, d._live, d._alive, d.total, d._deaf = [rest], 1, 1, 9 << 20, [0]
            d._fetch = mock.Mock(side_effect=urllib.error.HTTPError('http://127.0.0.1:1/x', 403, 'no', {}, None))
            with mock.patch.object(fastdl, 'RETRY_STEP', 0.0):
                d._worker(0, rest)
            self.assertEqual((d._fetch.call_count, d._segs, d._live, getattr(d._fatal, 'code', None)), (3, [rest], 0, 403))
        with self.subTest('下过一点再被拒绝：照平常的办，至少还算有一条能用'):
            d = fastdl.FastDownloader(['http://127.0.0.1:1/x'], {}, os.path.join(_TMP, 'l.bin'), _urlopen, connections=1)
            old, rest = fastdl._Seg(0, 5 << 20), fastdl._Seg(5 << 20, 9 << 20)
            old.busy = rest.busy = rest.trial = True
            d._segs, d._live, d._alive, d.total, d._deaf, asked = [old, rest], 2, 1, 9 << 20, [0], []

            def refuse_later(seg, _me, _url, _window):
                asked.append((seg.start, seg.trial))
                seg.recv = 1024
                raise urllib.error.HTTPError('http://127.0.0.1:1/x', 403, 'no', {}, None)
            d._fetch = refuse_later
            with mock.patch.object(fastdl, 'RETRY_STEP', 0.0):
                d._worker(0, rest)
            self.assertEqual((asked, d._segs, d._live, d._alive, d._fatal), ([(5 << 20, True), (5 << 20, False)], [old, rest], 1, 1, None))

    def test_waiting_for_the_network_is_not_the_servers_fault(self):
        """断网好一阵子才恢复：刚连上、数据还在路上，不能算成「服务器一直不给」"""
        data, down, slow = os.urandom(900 * 1024), threading.Event(), threading.Event()
        path = os.path.join(tempfile.mkdtemp(dir=_TMP), 'n.bin')
        for name, value in (('STALL', 0.3), ('STALL_FIRST', 0.6), ('STALL_MAX', 0.9), ('GIVE_UP', 1.5)):
            self.enterContext(mock.patch.object(fastdl, name, value))
        url = self._slow_server(data, [None], lambda: slow.is_set() and time.sleep(0.4))

        def opener(url, headers):
            while down.is_set():
                time.sleep(0.02)
            return _urlopen(url, headers)

        def progress(done, _total, _speed):
            if not slow.is_set():
                slow.set()
                down.set()
                threading.Timer(2.5, down.clear).start()
        d = fastdl.FastDownloader([url], {}, path, opener, connections=1, max_request=300 * 1024, on_progress=progress)
        d.run()
        with open(path, 'rb') as f:
            self.assertTrue(f.read() == data)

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
            d._segs, d._live, d._last_data, d.total, d._deaf = [s], 1, now - ago, 1 << 20, [0]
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
        s.want, s.recv, s.last_recv = 1024, 1024, 103.0     # 3 秒才连上，刚收到一点：还不知道多快，等 12 秒
        self.assertFalse(s.stuck(114.9))
        self.assertTrue(s.stuck(115.1))
        s.recv, s.last_recv = 32768, 132.0              # 几条连接轮流有数据，平均 1 KB/s：停十几秒很平常
        self.assertFalse(s.stuck(190.0))
        self.assertTrue(s.stuck(197.0))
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

    class _Zeros:
        """很大的文件，内容用到时才生成"""
        def __init__(self, size):
            self.size = size

        def __len__(self):
            return self.size

        def __getitem__(self, s):
            return bytes(s.stop - s.start)

    def _start_big(self, path, total, **kw):
        """开始下一个很大的文件，一有数据就取消。返回 (用了几秒, 往磁盘写了多少)"""
        import ctypes

        def written():
            box = (ctypes.c_ulonglong * 6)()        # 读几次、写几次、别的几次，再是各多少字节
            k = ctypes.WinDLL('kernel32')
            k.GetCurrentProcess.restype = ctypes.c_void_p
            k.GetProcessIoCounters.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            self.assertTrue(k.GetProcessIoCounters(k.GetCurrentProcess(), box))
            return box[4]
        stop = threading.Event()
        srv = self._range_server(self._Zeros(total), delay=lambda a: .01)
        self.addCleanup(srv.close)
        before, t = written(), time.monotonic()
        with self.assertRaises(fastdl.Cancelled):
            fastdl.download([f'http://127.0.0.1:{srv.port}/x'], {}, path, _urlopen, connections=4, is_cancelled=stop.is_set,
                            on_progress=lambda done, *_: done and stop.set(), **kw)
        self.assertEqual(os.path.getsize(path), total)
        return time.monotonic() - t, written() - before

    @unittest.skipUnless(os.name == 'nt', '别的系统撑大文件本来就不写')
    def test_big_file_does_not_start_with_writing_zeros(self):
        """先把文件撑到完整大小时不能真的写那么多零：保存在 NAS 上，几个 GB 要在 0% 停几十分钟，这期间点取消也不理（#81）"""
        total = 3 << 30
        with tempfile.TemporaryDirectory(dir=_TMP) as td:
            _, wrote = self._start_big(os.path.join(td, 'new.part'), total)
            self.assertLess(wrote, 64 << 20)
            path = os.path.join(td, 'old.part')         # 单连接下了一截留下的，接着用几条连接下
            with open(path, 'wb') as f:
                f.write(bytes(3 << 20))
            _, wrote = self._start_big(path, total, adopt_partial=True, state_path=path + '.vdstate', min_split=1 << 20)
            self.assertLess(wrote, 64 << 20)

    def test_no_sparse_file_goes_on_front_to_back(self):
        """不能用稀疏文件的盘上，单连接留下的一截接着下时也要从前往后，不能一上来就写到后半截去"""
        data, starts = os.urandom(3 * 1024 * 1024), []
        srv = self._range_server(data, delay=lambda a: starts.append(a) or 0.1)         # 几条连接的头一次请求都到了，才有哪一条先下完
        self.addCleanup(srv.close)
        with mock.patch.object(fastdl, '_set_sparse', lambda f: False), mock.patch.object(fastdl, 'FRONT_CHUNK', 256 * 1024), \
                tempfile.TemporaryDirectory(dir=_TMP) as td:
            path = os.path.join(td, 'x.part')
            with open(path, 'wb') as f:
                f.write(data[:300 * 1024])
            fastdl.download([f'http://127.0.0.1:{srv.port}/x'], {}, path, _urlopen, connections=3, state_path=path + '.vdstate',
                            adopt_partial=True, min_split=256 * 1024)
            with open(path, 'rb') as f:
                self.assertEqual(f.read(), data)
        asked = [a for a in starts if a >= 300 * 1024]
        self.assertEqual(sorted(set(asked)), [300 * 1024] + [i * 256 * 1024 for i in range(2, 12)])
        self.assertLess(max(asked[:3]), 5 * 256 * 1024)

    @unittest.skipUnless(os.name == 'nt', '只有 Windows 换了撑大文件的办法')
    def test_disk_too_small_is_said_at_once(self):
        """盘里放不下：一开始就说磁盘空间不足，不等下到一半写满了才发现。网络盘报的剩余空间不一定准，不拿它来拦"""
        data = os.urandom(3 << 20)
        srv = self._range_server(data)
        self.addCleanup(srv.close)
        with tempfile.TemporaryDirectory(dir=_TMP) as td, \
                mock.patch.object(fastdl.shutil, 'disk_usage', lambda folder: SimpleNamespace(free=1 << 20)):
            path = os.path.join(td, 'x.part')
            for local in (True, False):
                with mock.patch.object(fastdl, '_local_disk', lambda p: local), \
                        self.assertRaises(OSError) if local else contextlib.nullcontext() as got:
                    fastdl.download([f'http://127.0.0.1:{srv.port}/x'], {}, path, _urlopen, connections=3)
                self.assertEqual(os.path.exists(path), not local)
                if local:
                    self.assertEqual(got.exception.errno, errno.ENOSPC)
        self.assertTrue(fastdl._local_disk(_TMP))
        self.assertFalse(fastdl._local_disk(r'\\127.0.0.1\share\x'))

    @unittest.skipUnless(os.name == 'nt', '只有 Windows 换了撑大文件的办法')
    def test_growing_when_the_share_refuses(self):
        """有的 NAS 不认新办法：退回原来的（慢，但是能下）。说放不下、文件太大的不能再硬写"""
        import ctypes
        for code, falls_back in ((5, True), (50, True), (112, False), (223, False)):
            with tempfile.TemporaryDirectory(dir=_TMP) as td, open(os.path.join(td, 'x'), 'wb') as f, \
                    mock.patch.object(ctypes, 'WinDLL', lambda *a, **kw: mock.Mock(SetFileInformationByHandle=mock.Mock(return_value=0))), \
                    mock.patch.object(ctypes, 'get_last_error', lambda: code), \
                    contextlib.nullcontext() if falls_back else self.assertRaises(OSError):
                fastdl._grow(f, 5)
                self.assertEqual(os.fstat(f.fileno()).st_size, 5)

    def test_grow_keeps_the_place(self):
        """撑大以后，写到哪了没有变，后面都是零"""
        with tempfile.TemporaryDirectory(dir=_TMP) as td, open(os.path.join(td, 'x'), 'wb') as f:
            f.write(b'ab')
            fastdl._grow(f, 5)
            f.write(b'cd')                  # 写到哪了没有变
            f.flush()
            with open(f.name, 'rb') as g:
                self.assertEqual(g.read(), b'abcd\0')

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

    def test_parse_gap_is_capped(self):
        """「批量解析间隔」以前能写到 60 秒，现在的滑块最多 30 秒：以前写得更大的按 30 秒算，两端一样"""
        from app import config
        with mock.patch.object(config, 'CONFIG_PATH', os.path.join(tempfile.mkdtemp(dir=_TMP), 'settings.json')):
            for saved, want in ((0, 0), (1, 1), (13, 13), (20, 20), (21, 21), (30, 30), (31, 30), (60, 30), (-1, 0)):
                with open(config.CONFIG_PATH, 'w', encoding='utf-8') as f:
                    json.dump({'parse_gap': saved}, f)
                self.assertEqual(config.Settings.load().parse_gap, want)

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
class ChangedFileTest(unittest.TestCase):
    """服务器给的已不是刚才那份文件。换一次地址，仍对不上就停下（#99）。"""

    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory(dir=_TMP))
        self.info = {'id': 'v', 'title': 'v', 'webpage_url': 'https://example.invalid/v', 'extractor_key': 'Test'}
        self.opt = core.QualityOption('hi', 'hi', 'hi', 'video', streams=[('hi', 8)])
        req = mock.Mock(method='GET')
        req.copy.return_value.headers = {}
        first = mock.Mock(status=200, headers={'Content-Length': '8', 'ETag': '"one"'})
        second = mock.Mock(headers={'ETag': '"two"'})
        again, _ = fastdl.continuation(req, first, lambda _: second)
        with self.assertRaisesRegex(fastdl.DownloadFailed, '刚才的不一样') as err:
            again(4)
        second.close.assert_called_once()
        self.changed = err.exception

    def test_phone_stops_after_one_refresh_even_if_more_bytes_arrive(self):
        import sys
        from testkit import BRIDGE
        sys.path.insert(0, BRIDGE)
        self.addCleanup(sys.path.pop, 0)
        import android_bridge as b
        import bridge_download
        self.info['_vd_restored'] = True
        key = b.results.remember((self.info, [self.opt]))
        self.addCleanup(b.release_result, key)
        self.addCleanup(b._halfway.pop, self.folder, None)
        cb = mock.Mock()
        cb.is_cancelled.return_value = False

        def interrupted(info, cand, out_dir, callback, *args, **kwargs):
            callback.on_progress(4 if tried.call_count == 1 else 6, 8, 0)
            raise self.changed

        with mock.patch.object(b, '_core', core), mock.patch.object(b, '_NET_WAIT', -1), \
                mock.patch.object(b, '_download_option', side_effect=interrupted) as tried, \
                mock.patch.object(b, '_refresh_info', return_value=self.info) as fresh, \
                mock.patch.object(bridge_download, '_answers', return_value=False) as asked:
            result = json.loads(b.download(key, b.results._choice(self.opt), self.folder, cb))
        self.assertIn('刚才的不一样', result['error'])
        self.assertEqual((tried.call_count, fresh.call_count, asked.call_count), (2, 1, 0))
        self.assertIn(self.folder, b._halfway)
        self.assertFalse(b._try_later(self.changed))
        self.assertTrue(b._try_later(fastdl.Broken('断流')))

    def test_desktop_stops_after_one_refresh(self):
        from .support import core_settings
        video = core.ParsedVideo(url=self.info['webpage_url'], info=self.info, title='v', platform='Test',
                                 duration=1, uploader='', options=[self.opt])
        task = core.DownloadTask(video, self.opt, self.folder)
        manager = core.DownloadManager(core_settings, lambda _: None, lambda *a: None)
        ydl = mock.Mock()
        ydl.prepare_filename.return_value = os.path.join(self.folder, 'v.mp4')
        ydl.process_ie_result.side_effect = self.changed
        with mock.patch.object(core, 'new_ydl', side_effect=lambda *_: contextlib.nullcontext(ydl)), \
                mock.patch.object(core, 'site_cookies_fresh'), mock.patch.object(core, 'pick_fast_urls', return_value=[]), \
                mock.patch.object(manager, '_reparse', return_value=self.info) as fresh:
            manager._download(task)
        self.assertEqual((task.status, ydl.process_ie_result.call_count, fresh.call_count), (core.FAILED, 2, 1))

    def test_desktop_does_not_retry_an_invalid_range(self):
        from app import fastfd
        from .support import core_settings
        opts = core.base_options(core_settings(), core._Logger())
        opts.update(vd_connections=2, retries=1, retry_sleep_functions={'http': lambda n: 0})
        with core.new_ydl(opts) as ydl, mock.patch.object(fastdl.FastDownloader, 'run', side_effect=self.changed) as run:
            fd = fastfd.fd_class()(ydl, opts)
            with self.assertRaisesRegex(fastdl.DownloadFailed, '刚才的不一样'):
                fd.real_download(os.path.join(self.folder, 'a.mp4'), dict(self.info, url='https://example.invalid/a', format_id='hi'))
            self.assertEqual(run.call_count, 1)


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

    def test_retry_only_resets_on_saved_progress(self):
        """反复从头收到相同前缀要限次。每次续传都能多下一段时可继续重连。"""
        from app import fastfd
        data = b'\0aaabbbbcccc'         # 开头有个不是文字的，不然像是一句出错的话
        for mode in ('single', 'changed', 'resume'):
            with self.subTest(mode=mode):
                root = Path(tempfile.mkdtemp(dir=_TMP))
                target = root / 'a.mp4'
                neighbor = root / 'b.mp4.part'
                neighbor.write_bytes(b'keep')
                attempts, received = [], []

                def serve(req):
                    span = req.headers.get('Range')
                    if span == 'bytes=0-0':
                        attempts.append(span)
                    if mode == 'single':
                        response = io.BytesIO(data[:4])
                        response.status = 200
                        response.headers = {'Content-Type': 'video/mp4', 'Content-Length': str(len(data))}
                        return response
                    start = int(span[6:].split('-')[0])
                    probe = span == 'bytes=0-0'
                    limit = 4 * len(attempts) if mode == 'resume' else 4
                    if start >= limit:
                        raise ConnectionError('断流')
                    end = 1 if probe else limit
                    if not probe and span != 'bytes=0-1023':        # 不到 1 KB 的多要一次开头，看是不是一句出错的话
                        received.append(start)
                    response = io.BytesIO(data[start:end])
                    response.status = 206
                    response.headers = {'Content-Type': 'video/mp4', 'Content-Range': f'bytes {start}-{end-1}/{len(data)}',
                                        'ETag': f'"{len(attempts)}"' if mode == 'changed' else '"same"'}
                    return response

                opts = core.base_options(self._S(), core._Logger())
                opts.update(vd_connections=2, retries=1, retry_sleep_functions={'http': lambda n: 0},
                            vd_should_stop=lambda: len(attempts) > 3)  # 旧版无限重试时也能结束测试
                with core.new_ydl(opts) as ydl, mock.patch.object(fastdl, 'RETRY_STEP', 0):
                    ydl.urlopen = serve
                    fd = fastfd.fd_class()(ydl, opts)
                    info = {'url': 'https://example.invalid/a', 'id': 'a', 'format_id': 'v'}
                    if mode == 'resume':
                        self.assertTrue(fd.real_download(str(target), info))
                        self.assertEqual(received, [0, 4, 8])
                        self.assertEqual(target.read_bytes(), data)
                    else:
                        with self.assertRaises((fastdl.DownloadFailed, ConnectionError)):
                            fd.real_download(str(target), info)
                        self.assertEqual(len(attempts), 2)
                        self.assertFalse(target.exists())
                        self.assertEqual(len(list(root.glob('a.mp4.part.old-*'))), 1)
                        self.assertEqual((root / 'a.mp4.part').read_bytes()[:4], data[:4])
                self.assertEqual(neighbor.read_bytes(), b'keep')

    def test_server_that_never_gives_the_rest(self):
        """每次都连得上、就是不给剩下的数据，一次就等了一分钟：再来三次还没有就报错，不试满十次。中间又下到了一些的重新数"""
        from app import fastfd
        for error, gains, runs in ((fastdl.Starved('不给'), (), 4), (fastdl.Starved('不给'), (3, 5), 8), (fastdl.Broken('断开'), (), 11)):
            with self.subTest(error=error, gains=gains):
                target, tried, said = Path(tempfile.mkdtemp(dir=_TMP)) / 'a.mp4', [], []

                def run(dl, tried=tried, error=error):
                    tried.append(1)
                    dl.fetched = 1
                    raise error
                saved = lambda *a, tried=tried, gains=gains: (sum(n <= len(tried) for n in gains), 100)
                opts = dict(core.base_options(self._S(), core._Logger()), vd_connections=2, retries=10, retry_sleep_functions={'http': lambda n: 0})
                with core.new_ydl(opts) as ydl, mock.patch.object(fastdl.FastDownloader, 'run', run), mock.patch.object(fastdl, 'saved_progress', saved):
                    fd = fastfd.fd_class()(ydl, opts)
                    fd.to_screen = said.append
                    with self.assertRaises(type(error)):
                        fd.real_download(str(target), {'url': 'https://example.invalid/a', 'id': 'a', 'format_id': 'v'})
                self.assertEqual(len(tried), runs)
                self.assertIn('Retrying (1/3)' if runs < 11 else 'Retrying (1/10)', next(x for x in said if 'Retrying' in x))

    def test_reply_or_media(self):
        """该是视频、声音的，不到 1 KB 又全是文字的，就是一句出错的话。很短的一小段声音、只有一个字节的不能认错"""
        for head in (b'{"code":50013}', b'<?xml version="1.0"?>\n<Error/>', b'busy\r\n', '请稍后再试'.encode(), b'<html>' + b' ' * 2000):
            self.assertTrue(fastdl.is_reply(head), head)
        for head in (b'', b'G', b'G@\0\x10\0' + b'\xff' * 183, b'\0\0\0\x18ftypmp42', b'ID3\x03\0\0\0\0\0#TSSE', b'\xff\xfb\x90d' * 9, b'\xff\xf1P\x80%?\xfc!!!',
                     b'\x1aE\xdf\xa3', b'fLaC\0\0\0"', b'RIFFaaaaWAVEfmt \x10\0', b'a' * 1024):
            self.assertFalse(fastdl.is_reply(head), head)

    def test_busy_once_loses_nothing(self):
        """服务器忙了一次，回 200 加一句话：等会儿再试。以前当成「不支持分段」，已经下好的扔掉，改成一条连接从头下"""
        from yt_dlp.utils import DownloadCancelled
        data, half = os.urandom(6 * 1024 * 1024), 3 * 1024 * 1024
        for name, size, strong in (('再继续时，问文件多大', True, True), ('接着下', False, True), ('核对已经下好的', False, False)):
            with self.subTest(name), mock.patch.object(core, '_retry_sleep', lambda n: 0):
                said, seen, stop, on = [], [], threading.Event(), threading.Event()

                def busy(a, b):
                    if on.is_set() and not said and (a == b) == size:
                        said.append((a, b))
                        return True

                def hook(d):
                    if d['status'] == 'downloading':
                        seen.append(d['downloaded_bytes'])
                        if seen[-1] > half:
                            stop.set()
                srv = FastDownloadTest._range_server(data, delay=lambda a: 0.02, strong=strong, busy=busy)
                self.addCleanup(srv.close)
                out, url = tempfile.mkdtemp(dir=_TMP), f'http://127.0.0.1:{srv.port}/v'
                with self.assertRaises(DownloadCancelled):
                    self._run(url, out, should_stop=stop.is_set, hook=hook)
                on.set()
                seen.clear()
                self.assertEqual(self._sha(self._run(url, out, hook=hook)), hashlib.sha256(data).hexdigest())
                self.assertTrue(said)
                self.assertGreater(min(seen), half // 2)        # 从停下的地方接着，没有从头

    def test_error_text_is_not_the_video(self):
        """地址过期了，有的服务器照样回 200，内容是一句 JSON：以前存成一个几十字节的 .mp4，还显示「下载完成」"""
        say, ranges = b'{"code":403,"msg":"sign expired"}', False

        def handle(h, n):
            m = ranges and re.match(r'bytes=(\d+)-(\d+)', h.headers.get('Range') or '')
            a, b = (int(m[1]), min(int(m[2]), len(say) - 1)) if m else (0, len(say) - 1)
            h.send_response(206 if m else 200)
            if m:
                h.send_header('Content-Range', f'bytes {a}-{b}/{len(say)}')
            h.send_header('Content-Type', 'video/mp4')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.write(say[a:b + 1])
        srv = _Server(handle)
        self.addCleanup(srv.close)
        for conns, ranges in ((4, False), (4, True), (1, False)):
            with self.subTest(conns=conns, ranges=ranges), mock.patch.object(core, '_retry_sleep', lambda n: 0):
                out = tempfile.mkdtemp(dir=_TMP)
                with self.assertRaises(Exception) as e:
                    self._run(f'http://127.0.0.1:{srv.port}/a.mp4', out, conns)
                self.assertIn(fastdl.PAGE_TEXT, str(e.exception))
                self.assertFalse(os.path.exists(os.path.join(out, 'v.mp4')))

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
        srv = FastDownloadTest._range_server(data, delay=lambda a: 0.03, sent=sent, strong=True)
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
        srv = FastDownloadTest._range_server(data, sent=sent, strong=True)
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
        self.assertLess(sum(sent), 2000)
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
            # 没有可靠标记，要把前面已有的字节全部重读比对，再接着下。
            self.assertGreaterEqual(sum(sent), len(data))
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
