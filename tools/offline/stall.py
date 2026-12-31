"""连接没断，但是没有数据、或者一秒只给几 KB：以前几条都这样，进度条就停住不走，点取消也要等很久（2.9.5）。
分片视频走完整流程的在 fragments.py，这里是底下的零件和多连接直链。"""
import os
import tempfile
import threading
import time
import unittest
from unittest import mock
from testkit import needs
from app import core, fastdl, task_store
from .support import _Server, _urlopen, core_settings
from . import _TMP

KB = 1024


class _Body:
    """假的响应：从第 at 个字节给起，第 slow 个字节以前每 1 KB 等 0.02 秒（一秒 50 KB），后面不等；
    给到第 hang 个就不给了（连着，也没断），给到第 cut 个就断。和真的一样，要多少就等收齐多少才返回"""

    def __init__(self, data, at=0, slow=0, hang=None, cut=None):
        self.data, self.at, self.slow, self.hang, self.cut, self.gone = data, at, slow, hang, cut, threading.Event()

    def read(self, size):
        begin, end = self.at, min(len(self.data), self.at + size)
        while self.at < end and not self.gone.is_set():
            if self.at == self.hang:
                self.gone.wait(5)
            elif self.at == self.cut:
                raise ConnectionResetError('断了')
            else:
                creep = self.at < self.slow and not self.gone.wait(0.02)
                self.at = min(x for x in (end, self.at + KB if creep else end, self.hang, self.cut) if x is not None and x > self.at)
        return self.data[begin:self.at]

    def close(self):
        self.gone.set()


class StallTest(unittest.TestCase):
    DATA = os.urandom(600 * KB)

    def setUp(self):
        self.enterContext(mock.patch.multiple(fastdl, STALL=0.8, SPARE_WAIT=0.4, SPARE_RACE=0.8))
        self.pace, self.asked, self.told = fastdl.Pace(), [], []
        self.pace.add(1024 * KB, 1, 4)              # 平常一秒 1 MB

    def reader(self, old, other=None, stopped=None):
        """other(从第几个字节)：另开的那条连接。9 秒还没读完的就算没过"""
        def again(at):
            self.asked.append(at)
            return other(at), 0
        end = time.monotonic() + 9
        self.addCleanup(old.close)
        return fastdl.InterruptibleResponse(old, stopped or (lambda: time.monotonic() > end), other and again, self.pace, len(old.data),
                                            lambda: self.told.append(1))

    def read(self, old, other=None):
        with self.reader(old, other) as reader:
            return b''.join(iter(lambda: reader.read(4096 * KB), b''))

    def test_what_arrived_is_handed_over(self):
        """要 4 MB，只到了一点：先交出来，进度条才会走"""
        began, got = time.monotonic(), b''
        with self.reader(_Body(self.DATA, hang=300 * KB)) as reader:
            while len(got) < 200 * KB:
                got += reader.read(4096 * KB)
        self.assertEqual(got, self.DATA[:len(got)])
        self.assertLess(time.monotonic() - began, 2)

    def test_crawling_connection_is_replaced(self):
        self.assertEqual(self.read(_Body(self.DATA, slow=1 << 30), lambda at: _Body(self.DATA, at)), self.DATA)     # 不换要 12 秒
        self.assertEqual((len(self.asked), self.told), (1, []))

    def test_silent_connection_is_replaced(self):
        self.assertEqual(self.read(_Body(self.DATA, hang=100 * KB), lambda at: _Body(self.DATA, at)), self.DATA)
        self.assertEqual((len(self.asked), self.told), (1, [1]))            # 界面上说一声正在重新连接，只说一次

    def test_slow_network_is_left_alone(self):
        """网络本来就这么慢：另开一条也不会快，只会更挤"""
        self.pace.add(50 * KB, 1, 16)
        old, sizes = _Body(self.DATA, slow=100 * KB), []
        read = old.read
        old.read = lambda size: sizes.append(size) or read(size)
        self.assertEqual(self.read(old, lambda at: _Body(self.DATA, at)), self.DATA)
        self.assertEqual(self.asked, [])
        self.assertEqual(sizes[0], KB)          # 头一块就要 16 KB 的话，一秒几 KB 的网几秒都收不齐，会当成没有动静

    def test_new_connection_is_no_better(self):
        """新开的也一样慢、也不给数据、连不上：照旧用旧的下完，内容不能乱"""
        for other in (lambda at: _Body(self.DATA, at, slow=1 << 30), lambda at: _Body(self.DATA, at, hang=at), mock.Mock(side_effect=OSError('连不上'))):
            self.asked.clear()
            self.assertEqual(self.read(_Body(self.DATA, slow=100 * KB), other), self.DATA)
            self.assertIn(len(self.asked), range(1, fastdl.SPARE_MAX + 1))

    def test_broken_while_the_new_one_connects(self):
        """旧的断了，新的正在连：等它一下，不用回到重试那一步。新的也不行，照旧报原来的错"""
        def late(at):
            time.sleep(0.4)
            return _Body(self.DATA, at)
        self.assertEqual(self.read(_Body(self.DATA, slow=1 << 30, cut=32 * KB), late), self.DATA)
        self.assertEqual(len(self.asked), 1)
        with self.assertRaisesRegex(ConnectionResetError, '断了'):
            self.read(_Body(self.DATA, slow=1 << 30, cut=32 * KB), mock.Mock(side_effect=OSError('连不上')))

    def test_cancel_while_both_are_silent(self):
        end = time.monotonic() + 1.5
        reader = self.reader(_Body(self.DATA, hang=100 * KB), lambda at: _Body(self.DATA, at, hang=at), lambda: time.monotonic() > end)
        with self.assertRaises(fastdl.Cancelled):
            while reader.read(4096 * KB):
                pass
        self.assertLess(time.monotonic() - end, 1)
        self.assertEqual(len(self.asked), 1)

    def test_not_too_many_at_once(self):
        """有的服务器限制连接数：同一时间最多多开几条"""
        gives = [self.pace.take() for _ in range(fastdl.SPARES + 1)]
        self.assertIsNone(gives.pop())
        gives[0]()
        gives[0]()                      # 还两次只算一次
        self.assertEqual([bool(self.pace.take()) for _ in range(2)], [True, False])

    def test_old_one_recovers(self):
        """旧的缓过来了、新的还没追上：不要新的。服务器不让从中间接着要的，新的得从头重下，留着会一直抢网速，抢到旧的下完。
        旧的还是慢、一点都没有的，接着等新的。几点几分是直接给的，不真的等"""
        fresh = fastdl.Pace()                   # 还不知道平常多快
        for pace, got, kept in ((self.pace, 300, False), (self.pace, 8, True), (self.pace, 0, True), (fresh, 300, False), (fresh, 0, True)):
            self.pace = pace
            with self.subTest(known=bool(pace.usual()), got=got), self.reader(_Body(self.DATA, hang=0), lambda at: _Body(self.DATA, at, hang=at)) as reader:
                reader._take(self.DATA[:200 * KB], reader._born)        # 一下子来了这么多，然后就没动静了
                now = reader._born + 1
                reader._relieve(now)
                self.assertTrue(reader._spare)
                if got:
                    reader._take(self.DATA[:got * KB], now + 0.5)
                reader._relieve(now + 1)
                self.assertEqual(bool(reader._spare), kept)

    @needs('yt_dlp')
    def test_where_to_continue(self):
        """从半路接着要：大小、位置、内容标记有一样对不上就不要，不能把两份内容拼在一起"""
        from yt_dlp.networking import Request

        def reply(status, length, tag='"a"', span='', **more):
            return mock.Mock(status=status, headers={'Content-Length': length, 'ETag': tag, 'Content-Range': span, **more})
        whole, part = reply(200, '1000'), reply(206, '1000', span='bytes 100-1099/5000')
        for request, first in ((Request('http://a/', data=b'x'), whole), (Request('http://a/'), reply(200, '')), (Request('http://a/'), reply(206, '1000')),
                               (Request('http://a/'), reply(200, '1000', **{'Content-Encoding': 'gzip'}))):
            self.assertEqual(fastdl.continuation(request, first, None), (None, 0))
        for first, second, skip in (
                (whole, reply(206, '700', span='bytes 300-999/1000'), 0), (whole, reply(206, '700', '', 'bytes 300-999/1000'), 0),
                (whole, reply(200, '1000'), 300),               # 不理会从中间要，又从头给：前面 300 个跳过
                (part, reply(206, '700', span='bytes 400-1099/5000'), 0),
                (whole, reply(206, '700', '"b"', 'bytes 300-999/1000'), None), (whole, reply(206, '700', span='bytes 0-699/1000'), None),
                (whole, reply(206, '700', span='bytes 300-999/2000'), None), (whole, reply(200, '999'), None), (part, reply(200, '1000'), None)):
            with self.subTest(second=second.headers, status=second.status):
                send = mock.Mock(return_value=second)
                again, size = fastdl.continuation(Request('http://a/', headers={'Referer': 'r'}), first, send)
                self.assertEqual(size, 1000)
                if skip is None:
                    self.assertRaises(fastdl.DownloadFailed, again, 300)
                    second.close.assert_called_once()
                else:
                    self.assertEqual(again(300), (second, skip))
                sent = send.call_args[0][0].headers
                self.assertEqual((sent['Range'], sent['Referer']), ('bytes=300-999' if first is whole else 'bytes=400-1099', 'r'))


class StallDirectTest(unittest.TestCase):
    """多连接下载直链：正在下的几条一起变慢，没有空闲的连接来接手"""
    DATA = os.urandom(8 * KB * KB)

    def run_direct(self, everything, seconds, wait=0.4):
        """下到一半，正在下的连接都变成一秒 20 KB；everything：以后新开的也一样；wait：慢多久才换。返回 (下载器, 内容, 变慢以后又请求了几次)"""
        bad, sent, late = threading.Event(), [0], []

        def serve(h, _n):
            a, b = map(int, h.headers['Range'][6:].split('-'))
            fine = bad.is_set() and not everything
            if bad.is_set():
                late.append(a)
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(self.DATA)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            while a <= b:
                step = KB if bad.is_set() and not fine else 32 * KB
                h.wfile.write(self.DATA[a:min(a + step, b + 1)])
                a += step
                sent[0] += step
                if sent[0] > len(self.DATA) / 2:
                    bad.set()
                time.sleep(0.05 if step == KB else 0.01)
        srv = _Server(serve)
        self.addCleanup(srv.close)
        path, end = os.path.join(tempfile.mkdtemp(dir=_TMP), 'a.bin'), time.monotonic() + seconds
        dl = fastdl.FastDownloader([f'http://127.0.0.1:{srv.port}/a'], {}, path, _urlopen, connections=4, is_cancelled=lambda: time.monotonic() > end)
        with mock.patch.multiple(fastdl, SPARE_WAIT=wait, STALL=30):         # 一直有数据：不能靠「好几秒没有数据」来换
            try:
                dl.run()
            except fastdl.Cancelled:
                return dl, None, len(late)
        with open(path, 'rb') as f:
            return dl, f.read(), len(late)

    def test_all_connections_crawl_at_once(self):
        dl, got, _ = self.run_direct(False, 12)             # 不换要 50 秒
        self.assertTrue(got == self.DATA)
        self.assertGreater(dl.switches, 0)

    def test_staggered_reconnect_counts_toward_network_retry(self):
        """前几条在最后一条测速期间已经换过：等到下一轮再试，除非换完以后确实快起来了。"""
        def segment(started, hold):
            seg = fastdl._Seg(0, len(self.DATA))
            seg.busy = True
            seg.fetch_start = seg.first = seg.mark = started
            seg.hold = hold
            return seg

        def check(dl, seg, now):
            seg.recv += round(20 * KB * (now - seg.mark))
            return dl._crawls(seg, now)

        with mock.patch.object(fastdl, 'SPARE_WAIT', 0.4):
            for improved in (False, True):
                with self.subTest(improved=improved):
                    dl = fastdl.FastDownloader(['http://127.0.0.1/'], {}, None, _urlopen, connections=4)
                    dl._best, dl._live = 1024 * KB, 4
                    dl._pace.add(20 * KB, 1, 16)
                    # 11 秒开始整轮试探：10 秒开始测速的这条、之前就开着的要换；10.8 秒已经换过的不要再换。
                    self.assertTrue(check(dl, segment(10, 0.8), 11))
                    self.assertTrue(check(dl, segment(9, 0.8), 11))
                    recent = segment(10.8, 1.6)
                    self.assertFalse(check(dl, recent, 12.5))
                    if improved:
                        dl.done += 4 * KB * KB
                    self.assertTrue(check(dl, recent, 14 if improved else 22))

    def test_whole_network_becomes_slow(self):
        """换了还是慢：就是网络慢，每条最多换三回，不能反复重连。几条不是同时换的：先换的要再跟着大家试一回，所以不是两回。
        没有学会「现在就是这么慢」的话，这段时间里每条要换四回以上"""
        dl, got, late = self.run_direct(True, 5, 0.2)
        self.assertIsNone(got)
        self.assertLessEqual(late, 3 * dl.connections)


@needs('yt_dlp')
class StallCancelTest(unittest.TestCase):
    """服务器不回话、忙着，点取消马上停，不等它超时、不等那几秒过去"""

    def start(self, handler, info, ready):
        """下载 info，ready(任务, 服务器) 了再点取消。返回 (任务, 服务器)"""
        srv = _Server(handler)
        self.addCleanup(srv.close)
        url, folder = f'http://127.0.0.1:{srv.port}/', tempfile.mkdtemp(dir=_TMP)
        info = {'title': '样品', 'extractor': 'generic', 'extractor_key': 'Generic', 'webpage_url': url, **info(url)}
        opt = core.gallery_options(info)[0] if 'vd_gallery' in info else core.QualityOption('原画', '原画', '0', 'video', streams=[('0', 0)])
        task = core.DownloadTask(core.ParsedVideo(url, info, '样品', '网页', 0, '', [opt]), opt, folder)
        manager = core.DownloadManager(core_settings, lambda t: None, lambda *_: None)
        worker = threading.Thread(target=manager._download, args=(task,))
        worker.start()
        end = time.monotonic() + 8
        while not ready(task, srv) and time.monotonic() < end:
            time.sleep(0.02)
        self.assertLess(time.monotonic(), end)
        time.sleep(0.3)
        task._stop = 'cancel'
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual((task.status, os.listdir(folder)), (core.CANCELED, []))
        return srv

    def test_picture_and_cover(self):
        hold = threading.Event()
        self.addCleanup(hold.set)
        video = {'id': 'v1', 'formats': [{'format_id': '0', 'url': 'http://127.0.0.1:9/a.mp4', 'protocol': 'http', 'ext': 'mp4'}]}
        for what in (lambda url: {'id': 'g1', 'vd_gallery': [{'url': url + 'a.jpg', 'ext': 'jpg'}]}, lambda url: {**video, 'thumbnail': url + 'a.jpg'}):
            srv = self.start(lambda h, n: hold.wait(20), what, lambda t, s: s.count)
            self.assertEqual([path for _, path, _ in srv.seen], ['/a.jpg'])

    def test_direct_link_server_busy(self):
        """直链，一开始就忙，或者下到一半忙：都接着试，卡片上说一声。以前前一种直接算失败，后一种什么都不说"""
        data = os.urandom(3 * KB * KB)
        for after, says in ((0, '服务器出错（503），正在重试（1/10）'), (5, '网络没有反应，正在重新连接')):
            def busy(h, n, after=after):
                if n > after:
                    h.send_response(503)
                    h.end_headers()
                    return
                a, b = map(int, h.headers['Range'][6:].split('-'))
                h.send_response(206)
                h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
                h.send_header('Content-Length', str(b - a + 1))
                h.end_headers()
                h.wfile.write(data[a:min(b + 1, a + 100 * KB)])     # 给一点就断
            with self.subTest(says=says), mock.patch.object(core, '_retry_sleep', lambda n: 6), mock.patch.object(fastdl, 'STALL', 1):
                self.start(busy, lambda url: {'id': 'v1', 'formats': [{'format_id': '0', 'url': url + 'a.mp4', 'protocol': 'http', 'ext': 'mp4'}]},
                           lambda t, s, says=says: t.retry == says)


@needs('yt_dlp')
class StallExitTest(unittest.TestCase):
    def test_quit_while_one_connection_is_silent(self):
        """直链下到一半，有一条连接没动静了，这时候退出软件：重新打开以后只下没下完的，不留下旧的临时文件夹。
        这种要一秒多才停稳，原来只等 1 秒就存清单，下好的几个 GB 全部从头下"""
        data, quiet, sent = os.urandom(24 * KB * KB), threading.Event(), [0]

        def serve(h, _n):
            a, b = map(int, h.headers['Range'][6:].split('-'))
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('ETag', '"1"')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            silent = a >= len(data) * 3 // 4 and not quiet.is_set()     # 最后一条：给一点就没动静了
            while a <= b:
                if silent and sent[0] > len(data) // 2:
                    quiet.wait(20)
                    return
                h.wfile.write(data[a:min(a + 64 * KB, b + 1)])
                a += 64 * KB
                sent[0] += 64 * KB
                if not quiet.is_set():
                    time.sleep(0.03)
        srv = _Server(serve)
        self.addCleanup(srv.close)
        self.addCleanup(quiet.set)
        url, folder = f'http://127.0.0.1:{srv.port}/a.mp4', tempfile.mkdtemp(dir=_TMP)
        info = {'id': 'v1', 'title': '样品', 'extractor': 'generic', 'extractor_key': 'Generic', 'webpage_url': url,
                'formats': [{'format_id': '0', 'url': url, 'protocol': 'http', 'ext': 'mp4'}]}
        opt = core.QualityOption('原画', '原画', '0', 'video', streams=[('0', 0)])
        task = core.DownloadTask(core.ParsedVideo(url, info, '样品', '网页', 0, '', [opt]), opt, folder)
        settings = core_settings()
        settings.connections = 4
        manager = core.DownloadManager(lambda: settings, lambda t: None, lambda *_: None)

        def until(ready):
            end = time.monotonic() + 15
            while not ready() and time.monotonic() < end:
                time.sleep(0.02)
            self.assertLess(time.monotonic(), end, (task.status, task.downloaded, task.error))
        with mock.patch.object(task_store, 'PATH', os.path.join(tempfile.mkdtemp(dir=_TMP), 'tasks.json')):
            manager.add(task)
            until(lambda: sent[0] > len(data) * 5 // 8)
            manager.pause_for_exit()
            self.assertEqual(task_store.save(manager.tasks), 1)
            task, = task_store.load()
        had, sent[0] = task.downloaded, 0
        self.assertGreater(had, len(data) // 2)
        quiet.set()
        manager.tasks.clear()
        manager.restore(task)
        with mock.patch.object(manager, '_reparse', lambda t, i, log: i):
            manager.resume(task)
            until(lambda: task.status in (core.DONE, core.FAILED))
        self.assertEqual((task.status, [n for n in os.listdir(folder) if n.startswith('.vd-')]), (core.DONE, []), task.error)
        with open(task.filepath, 'rb') as f:
            self.assertTrue(f.read() == data)
        self.assertLess(sent[0], len(data) // 2)


if __name__ == '__main__':
    unittest.main()
