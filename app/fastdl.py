"""通用加速下载：多连接分段下载 + 测速看门狗。

- 服务器支持断点续传（Range）时，把文件切成小块，用几个连接同时下载；
  每块都是一次新请求，也顺便绕开「单个连接越下越慢」的限速。
- 某个连接持续太慢（看门狗）：丢掉这条连接，从断点重新请求，并换到下一个候选地址。
- 有多个候选地址（如 B站 的官方 CDN 节点）时，先花一两秒测速，挑最快的用。
- 服务器不支持 Range 时退回普通单连接下载。

网络请求统一走传入的 urlopen(url, headers) —— 安卓/电脑版都传 yt-dlp 的 ydl.urlopen，
这样代理、Cookie、证书等设置和解析时完全一致。
"""
import collections
import errno
import hashlib
import json
import os
import re
import shutil
import sys
import queue
import weakref
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from urllib.parse import urlsplit

from . import fsutil

KB = 1024
MB = 1024 * KB
RETRY_STEP = 0.5            # 一条连接断了：第几次连着断，就隔几个这么多秒再连（最多 6 个）
GOT_SOME = 16 * KB          # 一条连接断之前至少收到这么多，才算有进展（每次只给几个字节就断的，不能一直试下去）


class Cancelled(Exception):
    pass


class DownloadFailed(Exception):
    pass


class ChangedPart(Exception):
    """临时文件不能安全接管，需保留旧件并由用户决定是否重下。"""


class ChangedStream(Exception):
    """实测档位与下载地址不符，仅可刷新同档链接。"""


class Broken(DownloadFailed):
    """连上了，可是数据没给完就断了，一直这样。等一会儿再试可能就好了"""


class Starved(Broken):
    """每次都连得上，就是一直不给剩下的数据（见 GIVE_UP）"""


class RangeUnsupported(DownloadFailed):
    """探测时说支持分段，真下载时却不按分段给（返回 200 和整个文件）：调用方可以改用单连接下载"""


def _status(resp):
    return getattr(resp, 'status', None) or getattr(resp, 'code', None) or 200


def _header(resp, name):
    h = getattr(resp, 'headers', None)
    return (h.get(name) if h is not None else None) or ''


# 公共 Wi-Fi 没登录时，http:// 的地址不管要什么都给登录网页：存成视频放不了，还会把下了一半的文件盖掉
PAGE_TEXT = '收到的是一个网页或者一句提示，不是要下载的文件：公共 Wi-Fi 要先在浏览器里登录；不是的话，重新解析后再试'
_PAGE_RE = re.compile(rb'(?:\xef\xbb\xbf)?\s*<(?:!doctype\s+html|html|head|body|script|meta)\b', re.I)


def is_page(head):
    """开头这些字节是不是一个网页"""
    return bool(_PAGE_RE.match(head))


def is_reply(head):
    """该是画面、声音的，给的却是网页，或者一句出错的话：服务器忙、地址过期时，有的照样回 200，内容是一句 JSON。
    画面、声音里总有读不成文字的字节；不到 1 KB、全是文字的就是一句话（只有一个字节的看不出来）。字幕、普通文件不能这样看"""
    try:
        return is_page(head) or 1 < len(head) < 1024 and not re.search('[\x00-\x08\x0b\x0c\x0e-\x1f]', head.decode())
    except UnicodeDecodeError:
        return False


def maybe_page(resp):
    """从类型看可能是网页：写着网页，或者没写。写着网页、内容不是的也有（有的网站用程序输出视频，忘了改类型），所以还要看内容"""
    kind = _header(resp, 'Content-Type').lower()
    return not kind or 'html' in kind


def got_page(resp, media=False):
    """服务器给的是不是网页。media：该给画面、声音的，只给一句出错的话也算"""
    return (media or maybe_page(resp)) and (is_reply if media else is_page)(resp.read(1024))


def use_proxy(session, proxy):
    """软件里填了代理的，requests 就走它。不关 trust_env 的话，Windows 开着的系统代理会盖过它"""
    proxy = (proxy or '').strip()
    if proxy:
        session.proxies, session.trust_env = {'http': proxy, 'https': proxy}, False


def cancellable(work, is_cancelled, drop=None):
    """做一件可能要等很久的事（连服务器、重新解析），返回它的结果。点了取消马上抛 Cancelled，不等它做完；
    drop(结果)：取消以后它才做完的，把结果收拾掉"""
    box, ready, left = [], threading.Event(), threading.Event()

    def clean():
        if drop and box and not isinstance(box[0], BaseException):
            drop(box[0])

    def run():
        try:
            box.append(work())
        except BaseException as e:  # noqa: BLE001 - 交给等着的那边
            box.append(e)
        ready.set()
        if left.is_set():
            clean()
    threading.Thread(target=run, daemon=True, name='fastdl-wait').start()
    while not ready.wait(0.1):
        if is_cancelled and is_cancelled():
            left.set()
            if ready.is_set():
                clean()
            raise Cancelled()
    r = box.pop()
    if not isinstance(r, BaseException):
        return r
    try:
        raise r
    finally:
        del r


class Pace:
    """一个任务里的连接平常一秒下多少，用来看哪条慢得离谱。有的连接会突然变得极慢，一秒只给几 KB：
    一直有数据，不算超时，也没有别的连接接手，几条都这样进度条就停在那不走了（2026-12 有用户反馈停在四分之三）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._speeds = collections.deque(maxlen=16)
        self._spares = 0
        self._data_at = 0.0             # 随便哪条连接上次收到数据的时间
        self._told = False

    def heard(self, now):
        self._data_at, self._told = now, False

    def silent(self, since):
        """从 since 起，所有连接都好几秒没有数据了：界面上说一声，不然像是软件卡住了。来数据之前只说一次"""
        with self._lock:
            if self._told or time.monotonic() - max(since, self._data_at) < STALL:
                return False
            self._told = True
            return True

    def add(self, size, seconds, times=1):
        with self._lock:
            self._speeds.extend([size / max(seconds, 0.05)] * times)

    def usual(self):
        """平常的速度：最近量过的 16 次里排在前四分之一的那次。还不知道是 0"""
        with self._lock:
            known = sorted(self._speeds)
        return known[len(known) * 3 // 4] if len(known) >= 3 else 0

    def crawling(self, speed, left, age, usual=0):
        """这条连接是不是慢得离谱：照现在的速度，剩下的要等很久，另开一条早就下完了。
        网络本来就慢、大家都慢的不算；还没有可比的，慢到一秒几 KB、又等了十秒才算。usual：和这个速度比，不给就和平常的比"""
        usual = usual or self.usual()
        if not usual:
            return age >= CRAWL_WAIT and speed < CRAWL
        return speed < usual / 4 and left > speed * max(4.0, 4 * (left / usual + 1))

    def take(self):
        """同一时间最多多开几条：有的服务器限制连接数。满了返回 None，没满返回用完以后怎么还（叫几次都只算一次）"""
        with self._lock:
            if self._spares >= SPARES:
                return None
            self._spares += 1
        taken = [1]

        def give():
            with self._lock:
                if taken:
                    taken.pop()
                    self._spares -= 1
        return give


_DONE = object()


class _Reader:
    """一个响应配一个读线程，到手一点交一点：没有数据时，要数据的那边照样能停下、能看看要不要换连接。
    取消时不跨线程 close（它也可能等待读锁）。
    connect：还没连上的，在这个线程里连，返回 (响应, 开头要跳过多少)；ended：这条连接关掉以后叫"""

    def __init__(self, response, connect=None, ended=None):
        asks, out, left = queue.SimpleQueue(), queue.SimpleQueue(), threading.Event()

        def finish():
            left.set()
            asks.put(_DONE)
        self._asks, self._out, self._busy = asks, out, False        # busy：上次要的还没给完
        self.finish = weakref.finalize(self, finish)
        threading.Thread(target=self._run, args=(response, asks, out, left, connect, ended), name='download-read', daemon=True).start()

    def get(self, size, timeout):
        """要 size 个字节，最多等 timeout 秒，返回先到手的一块。还没有是 None，到头了是 b''，断了是那个异常"""
        end = time.monotonic() + timeout
        while True:
            if not self._busy:
                self._asks.put(size)
                self._busy = True
            try:
                data = self._out.get(timeout=max(0, end - time.monotonic()))
            except queue.Empty:
                return None
            self._busy = data is not _DONE and data != b''
            if data is not _DONE:
                return data

    @staticmethod
    def _run(response, asks, out, left, connect, ended):
        step = KB               # 从小的收起：很慢的网，头一块就要 16 KB 的话几秒都收不齐，会当成没有动静
        try:
            if connect:
                response, skip = connect()
                while skip and not left.is_set():       # 不支持从中间要的服务器：前面的收下来不要
                    block = response.read(min(skip, 64 * KB))
                    if not block:
                        raise Broken('连接提前断开')
                    skip -= len(block)
            while (size := asks.get()) is not _DONE and not left.is_set():
                if size is None or size <= KB:          # 要全部的（清单、密钥）、要得少的（看是不是网页）：照原样一次给齐
                    out.put(block := response.read(size))
                    if block:
                        out.put(b'' if size is None else _DONE)
                    continue
                while size > 0 and not left.is_set():
                    began = time.monotonic()
                    out.put(block := response.read(min(step, size)))
                    if not block:
                        break
                    size -= len(block)
                    # 一小块要收齐才算到手，大小跟着速度走：突然变慢时不会等太久，快的时候也不用一直忙着交接
                    step = max(KB, min(256 * KB, 2 * step, int(len(block) / max(time.monotonic() - began, 1e-4) / 100)))
                else:
                    out.put(_DONE)
        except BaseException as e:  # noqa: BLE001 - 交给要数据的那边
            out.put(e)
        finally:
            if response is not None:
                response.close()
            if ended:
                ended()


class _Spare:
    """替补：另开一条连接，从第 at 个字节接着要，先和原来那条比一比。give：不再多占一条连接时叫"""

    def __init__(self, again, at, give):
        self.at, self.give, self.began = at, give, time.monotonic()
        self.data, self.first, self.over = bytearray(), 0.0, False
        self.reader = _Reader(None, lambda: again(at), give)

    def look(self, now):
        """收下到手的，不等"""
        while not self.over and (data := self.reader.get(MB, 0)) is not None:
            if isinstance(data, BaseException) or not data:
                self.over = True            # 没连上、断了，或者给完了
            else:
                self.first = self.first or now
                self.data += data


class InterruptibleResponse:
    """只让后台线程接触网络，文件、进度和清理仍由下载线程负责。要得多的，到手多少先给多少，最多攒半秒：
    yt-dlp 一次最多要 4 MB，等收齐了才给的话，慢的时候进度条几分钟不动。
    给了 again（见 continuation）和 pace 的，连接慢得离谱、几秒没有数据时另开一条接着要：新的追上了旧的才换过去；
    没连上、服务器不肯、追不上、旧的自己缓过来了，都照旧用旧的。
    """

    def __init__(self, response, stopped, again=None, pace=None, size=0, on_stall=None):
        self._response = response
        self._stopped = stopped
        self._reader = _Reader(response)
        self._blocks, self._have, self._end = [], 0, None       # 到手了还没交出去的、一共多少；到头了是 b''，断了是那个异常
        self._again, self._pace, self._size, self._on_stall = again, pace, size, on_stall
        self._spare, self._opened = None, 0
        self._got = self._base = self._window = 0       # 一共到手多少、上次记速度时是多少、这一小段时间里到手多少
        self._born = self._since = self._mark = self._last = self._next = self._look = time.monotonic()
        self._hold = SPARE_WAIT

    def read(self, size=None):
        if not self._reader.finish.alive:
            raise ValueError('响应已关闭')
        some, began = size is not None and size >= 0, time.monotonic()      # 要全部的：不能先给一半，中途也没法换连接
        while not some or self._have < size:
            if self._stopped():
                self.close()
                raise Cancelled()
            data = self._reader.get(size if some else None, 0.1) if self._end is None else self._end
            now, dead = time.monotonic(), isinstance(data, BaseException)
            if data and not dead:
                self._take(data, now)
            elif data is not None:
                self._end = data
            if some and self._have and (not data or dead or now - began >= 0.5):
                break                       # 先把到手的交出去
            if self._end is None:
                if some and self._again:
                    self._relieve(now)
            elif some and (dead or self._got < self._size) and self._rescued():
                self._end = None
            elif dead:
                self.close()                # 读线程已经退出，再次读取应立即报错
                raise data
            else:
                break
        part, self._blocks, self._have = b''.join(self._blocks), [], 0
        if some and len(part) > size:
            part, rest = part[:size], part[size:]
            self._blocks, self._have = [rest], len(rest)
        return part

    def _take(self, data, now):
        self._blocks.append(data)
        self._have += len(data)
        if self._pace:
            self._got += len(data)
            self._window += len(data)
            self._last = now
            self._pace.heard(now)
            over, size = self._got >= self._size, self._got - self._base
            if size >= 4 * MB or over and size >= 64 * KB:      # 太小的一下就到，算出来的速度没有意义
                self._pace.add(size, now - self._since)
                self._base, self._since = self._got, now
            if over:
                self._drop_spare()

    def _relieve(self, now):
        """每 0.1 秒看一次：连接是不是没有数据、慢得离谱，要不要另开一条"""
        if now < self._look:
            return
        self._look = now + 0.1
        if self._on_stall and self._pace.silent(self._last):
            self._on_stall()
        if self._spare:
            if not self._race(now) and self._spare and now - self._mark >= SPARE_WAIT and not self._pace.crawling(
                    self._window / (now - self._mark), self._size - self._got, CRAWL_WAIT):
                # 旧的缓过来了，新的还没追上：不要新的。服务器不让从中间接着要的，新的得从头重下，留着会一直抢网速，抢到旧的下完
                self._drop_spare()
                self._mark, self._window, self._next = now, 0, now + self._hold
            return
        if self._opened >= SPARE_MAX or now < self._next:
            return
        if now - self._last < STALL:
            if now - self._mark < self._hold:
                return
            speed = self._window / (now - self._mark)
            self._mark, self._window = now, 0
            if not self._pace.crawling(speed, self._size - self._got, now - self._born):
                return
        give = self._pace.take()
        if give:
            self._opened += 1
            self._hold *= 2                     # 换过还慢：下次多看一会儿，免得网慢的时候反复重连
            self._mark, self._window = now, 0   # 从现在起重新量旧的：看它有没有缓过来
            self._spare = _Spare(self._again, self._got, give)

    def _race(self, now):
        """新的追上旧的了就换过去，返回 True；没连上、给了它几秒还在后面，就不要它"""
        spare = self._spare
        spare.look(now)
        ahead = self._got - spare.at            # 新的在连的时候，旧的又给了这么多
        if len(spare.data) > ahead and (not spare.over or spare.at + len(spare.data) == self._size):
            self._spare = None
            self._reader.finish()
            spare.give()
            self._reader, self._end = spare.reader, b'' if spare.over else None
            self._base, self._since = spare.at, spare.began
            self._mark, self._window = now, 0
            self._take(bytes(spare.data[ahead:]), now)
            return True
        if spare.over or spare.first and now - spare.first > SPARE_RACE:
            self._drop_spare()
            if not spare.over:                  # 新开的也一样慢：现在就是这个速度，记重一点，后面的不用再试
                self._pace.add(ahead, now - spare.began, 4)
            self._mark, self._window, self._next = now, 0, now + self._hold
        return False

    def _rescued(self):
        """旧的断了，正好有一条新的在连：等它一小会儿，不用从重试那一步再来"""
        end = time.monotonic() + 3
        while self._spare and time.monotonic() < end:
            if self._stopped():
                self.close()
                raise Cancelled()
            if self._race(time.monotonic()):
                return True
            time.sleep(0.05)
        return False

    def _drop_spare(self):
        spare, self._spare = self._spare, None
        if spare:
            spare.reader.finish()

    def close(self):
        self._reader.finish()
        self._drop_spare()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def __getattr__(self, name):
        return getattr(self._response, name)


def _open_response(urlopen, url, headers):
    try:
        return urlopen(url, headers)
    except Exception as e:
        # urllib 和 yt-dlp 都把 HTTP 错误正文交给调用者。这里只需要错误状态，
        # 在发起请求的线程关闭，以便取消后才到的错误、探测和测速也不留连接。
        if _http_code(e) is not None and hasattr(e, 'close'):
            with suppress(Exception):
                e.close()
        raise


def continuation(request, response, send):
    """这个响应下到一半时，怎么另开一条接着要：返回 (again, 一共多大)，看不出能接着要的是 (None, 0)。
    again(第几个字节) → (新的响应, 开头要跳过多少)。大小、位置、内容标记有一样对不上就不要，不能把两份内容拼在一起"""
    status, length = _status(response), _header(response, 'Content-Length')
    if request.method != 'GET' or not length.isdecimal() or not int(length) or _header(response, 'Content-Encoding'):
        return None, 0
    size, first, whole = int(length), 0, length
    if status == 206:
        span = _CONTENT_RANGE.fullmatch(_header(response, 'Content-Range').strip())
        if not span or int(span[2]) - int(span[1]) + 1 != size:
            return None, 0
        first, whole = int(span[1]), span[3]
    elif status != 200:
        return None, 0
    last, tag = first + size - 1, _strong_tag(response)

    def again(at):
        fresh = request.copy()
        fresh.headers['Range'] = f'bytes={first + at}-{last}'
        new = send(fresh)
        try:
            if tag and _strong_tag(new) and not _same_tag(tag, _strong_tag(new)):
                raise DownloadFailed('服务器上的文件和刚才的不一样')
            if _status(new) == 206:
                span = _CONTENT_RANGE.fullmatch(_header(new, 'Content-Range').strip())
                if span and (int(span[1]), int(span[2])) == (first + at, last) and (span[3] == whole or '*' in (span[3], whole)):
                    return new, 0
            elif _status(new) == status == 200 and _header(new, 'Content-Length') == length and not _header(new, 'Content-Encoding'):
                return new, at          # 不理会从中间要，又从头给了一遍
            raise DownloadFailed('另开的连接接不上')
        except BaseException:
            new.close()
            raise
    return again, size


def in_pieces(request, response, send):
    """从中间要到末尾，服务器只肯先给一截（206 里写着 a-b/总大小，b 没到头）：返回一个能一直读到末尾的响应，别的情况是 None"""
    asked = re.fullmatch(r'bytes=(\d+)-', request.headers.get('Range') or '')
    span = _CONTENT_RANGE.fullmatch(_header(response, 'Content-Range').strip())
    if (asked and span and _status(response) == 206 and span[1] == asked[1] and span[3] != '*'
            and int(span[2]) + 1 < int(span[3])):
        return _Pieces(request, response, send, int(span[1]), int(span[3]))


class _Pieces:
    """收完一截自己接着要下一截，读的那边看起来和一次给完一样。yt-dlp 只核对 Content-Length，不管的话收完一截就当成下完了；
    只把长度改对，让它自己接着要，一截又算一次重试，十来截就放弃了"""

    def __init__(self, request, response, send, at, end):
        self._request, self._now, self._send, self._at, self._end = request, response, send, at, end
        self._got = 0           # 这一截到手多少：一点都没给的不接着要，免得没完没了
        del response.headers['Content-Length']          # 有的服务器不写，没有也不报错
        response.headers['Content-Length'] = str(end - at)

    def read(self, size=None):
        if size is None:
            return b''.join(iter(lambda: self.read(MB), b''))
        data = self._now.read(size)
        while not data and self._got and self._at < self._end:
            from yt_dlp.networking.exceptions import HTTPError, IncompleteRead
            self._now.close()
            fresh = self._request.copy()
            fresh.headers['Range'] = f'bytes={self._at}-'
            try:
                self._now, self._got = self._send(fresh), 0
            except HTTPError as e:                  # 偶尔忙一次（502）：读的那边只认「断了」，别的错会让整个任务失败
                e.close()
                raise IncompleteRead(partial=0) from None
            span = _CONTENT_RANGE.fullmatch(_header(self._now, 'Content-Range').strip())
            if _status(self._now) != 206 or not span or (int(span[1]), span[3]) != (self._at, str(self._end)):
                raise IncompleteRead(partial=0)         # 当成断了：由 yt-dlp 从这里重试
            data = self._now.read(size)
        self._at += len(data)
        self._got += len(data)
        return data

    def __getattr__(self, name):
        return getattr(self._now, name)


def connect(urlopen, url, headers, is_cancelled):
    """urlopen(url, headers)，但是能马上取消：连着网却没有回应时（Wi-Fi 上不了网、VPN 卡住）要等满 20 秒，
    好几个候选地址一个个试就是一两分钟，这期间点「取消」「暂停」也得有反应"""
    return cancellable(lambda: _open_response(urlopen, url, headers), is_cancelled, lambda r: r.close())


_CONTENT_RANGE = re.compile(r'bytes\s+(\d+)-(\d+)/(\d+|\*)', re.I)


def _check_range(resp, start, total):
    """206 回来的是不是要的那一段：起点和文件总大小都要对上，不然写进去的是别的位置（大小对、内容错）。
    没有 Content-Range 或格式看不懂时不拦（个别服务器不规范）。"""
    m = _CONTENT_RANGE.search(_header(resp, 'Content-Range'))
    if not m:
        return
    if int(m.group(1)) != start or (m.group(3) != '*' and total and int(m.group(3)) != total):
        raise DownloadFailed(f'服务器返回的分段位置不对（要 {start} 起，给的是 {m.group(0)}）')


def _http_code(err):
    for attr in ('status', 'code'):
        v = getattr(err, attr, None)
        if isinstance(v, int):
            return v
    resp = getattr(err, 'response', None)
    return getattr(resp, 'status', None) if resp is not None else None


# ---------------------------------------------------------------- 候选地址测速

def rank_urls(urls, headers, urlopen, probe_bytes=MB, timeout=4.0, is_cancelled=None, known=None):
    """并行请求每个地址的前 probe_bytes 字节，按实测速度从快到慢排序（失败的排最后）。
    known：{主机: 速度}，测到的记在里面；主机都测过的直接按它排（同一个视频的画面和声音在同一批节点上，不用测两遍）。"""
    urls = list(dict.fromkeys(u for u in urls if u))
    if len(urls) <= 1:
        return urls
    hosts = [urlsplit(u).hostname for u in urls]
    if known and all(h in known for h in hosts):
        return [urls[i] for i in sorted(range(len(urls)), key=lambda i: -known[hosts[i]])]
    enough = threading.Event()

    def probe(url):
        h = dict(headers or {})
        h['Range'] = f'bytes=0-{probe_bytes - 1}'
        t0 = time.monotonic()
        got = 0
        try:
            resp = _open_response(urlopen, url, h)
            try:
                while got < probe_bytes and time.monotonic() - t0 < timeout and not enough.is_set():
                    if is_cancelled and is_cancelled():
                        break
                    block = resp.read(64 * KB)
                    if not block:
                        break
                    got += len(block)
            finally:
                resp.close()
        except Exception:  # noqa: BLE001 - 测速失败的地址直接排到最后
            return -1.0
        return got / max(time.monotonic() - t0, 1e-3)

    # 总时限：连不上的节点会一直卡到网络超时（20 秒），不等它，直接当作最慢。有一个测完了，别的最多再等一样久：
    # 到那时还没测完的肯定慢得多（以前只要有一个节点连不上，每次下载前都干等 5.5 秒）
    pool = ThreadPoolExecutor(max_workers=min(6, len(urls)))
    futures = [pool.submit(probe, u) for u in urls]
    t0 = time.monotonic()
    end, left = t0 + timeout + 1.5, set(futures)
    while left and time.monotonic() < end and not (is_cancelled and is_cancelled()):
        done, left = wait(left, timeout=min(0.2, max(0.0, end - time.monotonic())), return_when=FIRST_COMPLETED)
        if any(f.result() > 0 for f in done):
            now = time.monotonic()
            end = min(end, now + max(0.5, now - t0))
    enough.set()
    pool.shutdown(wait=False, cancel_futures=True)
    speeds = [f.result() if f.done() and not f.cancelled() else -1.0 for f in futures]
    if known is not None:
        known.update((h, max(v, known.get(h, v))) for h, v in zip(hosts, speeds))
    order = sorted(range(len(urls)), key=lambda i: -speeds[i])
    return [urls[i] for i in order]


# ---------------------------------------------------------------- 分段下载
#
# 和 AB Download Manager、我们自己的 Go 网盘引擎（pan/internal/engine/download.go）同一套做法：
# - 开始时按连接数把文件平均分成几段，每条连接负责一段；
# - 一条连接下完自己那段，就把别人剩下最多的那段从中间劈开、接走后一半（动态拆分），所有连接一直忙到最后；
# - 收尾时如果某条连接明显拖后腿（速度不到平均的 1/4，或者 2 秒没数据），空闲的连接把它剩下的整个接过来；
# - 某条连接一直很慢（看门狗）：断开、从断点换下一个候选地址重连（B站 PCDN → 官方节点）；
# - 某条连接卡死（连着，但是没有数据了；代理不稳时很常见）：几秒后就另开一条接着下它剩的，不等网络超时。
#   以前要等满 20 秒：几条连接一起卡死时，进度条窜一截、停 20 秒、再窜一截（2026-12 有人在评论里问）；
# - 某条连接还有数据，但是突然比平常慢得离谱：也另开一条。几条一起变慢时没有空闲的连接来接手，不换就要等很久；
# - 进度（还没下完的各段）写进 state_path，暂停 / 出错后再下，只补没下完的部分（断点续传）。

_WAIT = object()
STEAL_MIN_AGE = 3.0         # 一条连接下了这么久以后才判断它是不是拖后腿
STEAL_IDLE = 2.0            # 这么久没收到数据算卡住
STEAL_MIN_BYTES = 64 * KB
STALL = 4.0                 # 下着下着没有数据了：等这么久就换一条连接
STALL_FIRST = 8.0           # 刚连上、还没收到过数据的多等一会儿（走代理时几秒才有回应很正常）；换了还没有，每次再多等一倍
STALL_MAX = 20.0
SPARE_WAIT = 2.5            # 一条连接连着慢这么多秒才另开一条；换过还慢，下次多看一倍的时间
GIVE_UP = 60.0              # 服务器每次都有回应、就是不给新数据（前三条连接要等 8、16、20 秒，得比它们加起来久）：当成断开，由外面按次数重试，最后报错，不一直换下去
CROWD = 16 * KB             # 平均每条连接一秒不到这么多，又有一直等不到数据的：网太慢，开多了互相抢，谁都收不到。先少开几条，快起来再加回去
MORE_WAIT = 30.0            # 少开了以后一直不快，隔这么久加一条试试
DEAF = 60.0                 # 有好几个地址时，没有回应的那个隔这么久才再试：每试一次要白等好几秒
TRY_GAP = 10.0              # 所有连接都慢得离谱时，隔这么久换一遍看看是不是每条都被卡住了；没用的话下次隔一倍，最多 6 倍
SPARE_MAX = 3               # 分片视频：一片最多另开几回
SPARE_RACE = 4.0            # 新的一条开始有数据以后，这么多秒还追不上旧的就不要它
SPARES = 4                  # 一个任务同时最多多开几条
CRAWL = 8 * KB              # 还不知道平常多快时，一秒不到这么多才算慢得离谱
CRAWL_WAIT = 10.0
FRONT_CHUNK = 8 * MB        # 不能用稀疏文件的磁盘（U 盘、移动硬盘常用的 exFAT）：每段这么大，从前往后领


class _Seg:
    """文件里 [start, end) 这一段，前 done 个字节已经写进文件。writing：正在写的数据的结束位置（拆分要从它之后劈）。
    want：正在等服务器给多少字节；first：什么时候开始有数据的；patience：还没收到过数据时最多等几秒；by：负责它的连接；
    mark、seen：从什么时候、收到多少起算现在的速度；hold：看多少秒才下结论；trial：试着多开的那条在下（见 _try_more）"""
    __slots__ = ('start', 'end', 'done', 'writing', 'busy', 'fetch_start', 'recv', 'last_recv', 'want', 'first', 'patience', 'by',
                 'mark', 'seen', 'hold', 'trial')

    def __init__(self, start, end, done=0):
        self.start, self.end, self.done = start, end, done
        self.writing = 0
        self.busy = False
        self.fetch_start = 0.0
        self.recv = 0
        self.last_recv = 0.0
        self.want = 0
        self.first = 0.0
        self.patience = STALL_FIRST
        self.by = None
        self.mark, self.seen, self.hold = 0.0, 0, SPARE_WAIT
        self.trial = False

    def pos(self):
        return self.start + self.done

    def remaining(self):
        return self.end - self.pos()

    def splittable(self):
        return self.end - max(self.pos(), self.writing)

    def stuck(self, now, reply=0.0):
        """连着，但是等得太久了。网速很慢时几条连接轮流才有数据，隔十几秒很平常：等到平常收 16 KB 的 4 倍才算。
        reply：平常几秒才有回应。延迟很大的网络，数据也是隔这么久才来一阵"""
        if not self.busy or not self.fetch_start or self.writing:
            return False
        limit = self.patience
        if self.recv:
            size = max(self.want, min(self.recv, 16 * KB))
            limit = max(STALL, min(reply, STALL_MAX), 4 * size * max(self.last_recv - self.fetch_start, 0.001) / self.recv)
        return now - self.last_recv >= limit


class _Conn:
    """一条连接（一个线程）。dropped：卡死了，不等它了；file：它打开的文件，url_i：在用第几个地址"""
    __slots__ = ('url_i', 'file', 'dropped')

    def __init__(self, url_i):
        self.url_i, self.file, self.dropped = url_i, None, False


class _Slow(Exception):
    """看门狗：这条连接太慢，换线路"""


def _set_sparse(f):
    """把文件标成「稀疏」：先撑到完整大小、再往后面写时，不用把中间全填上零（不然大文件一开始要等很久，机械硬盘尤其明显）。
    返回能不能随便往后写。手机（Linux）的文件系统本来就这样；Windows 只有 NTFS 行，U 盘、移动硬盘常用的 exFAT 不行。"""
    if sys.platform != 'win32':
        return True
    import ctypes
    import msvcrt
    from ctypes import wintypes
    k32 = ctypes.WinDLL('kernel32')
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
                                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    n = wintypes.DWORD()
    return bool(k32.DeviceIoControl(msvcrt.get_osfhandle(f.fileno()), 0x900C4, None, 0, None, 0, ctypes.byref(n), None))


def _local_disk(path):
    import ctypes
    return ctypes.WinDLL('kernel32').GetDriveTypeW(os.path.splitdrive(os.path.abspath(path))[0] + os.sep) == 3


def _check_room(path, size):
    """盘里放不下就一开始说。稀疏文件撑多大都行，不先看的话要等下到一半、真的写满了才知道。
    只看电脑自己的硬盘：网络盘报的剩余空间不一定准（有的报的是系统盘的），不拿它来拦"""
    if sys.platform != 'win32' or not _local_disk(path):
        return
    try:
        free = shutil.disk_usage(os.path.dirname(os.path.abspath(path))).free
    except OSError:
        return
    if free < size:
        raise OSError(errno.ENOSPC, '磁盘空间不足')


def _grow(f, size):
    """把文件撑到 size 这么大，后面先不写。Windows 上 Python 的 truncate 是一块一块地写零，标成稀疏的也照样写：
    1 GB 要写二十几万次，保存在 NAS 上时几个 GB 要在 0% 停几十分钟，点取消也要等它写完（DL-97）"""
    if sys.platform != 'win32':
        f.truncate(size)
        return
    import ctypes
    import msvcrt
    from ctypes import wintypes
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    f.flush()
    if not k32.SetFileInformationByHandle(msvcrt.get_osfhandle(f.fileno()), 6, ctypes.byref(ctypes.c_longlong(size)), 8):     # FileEndOfFileInfo
        code = ctypes.get_last_error()
        if code in (39, 87, 112, 223):      # 放不下、文件太大
            raise ctypes.WinError(code)
        f.truncate(size)                    # 有的 NAS 不认这个办法：用原来的，慢，但是能下


def _strong_tag(resp):
    tag = _header(resp, 'ETag').strip()
    return tag if len(tag) >= 2 and tag.startswith('"') and tag.endswith('"') else ''


_MD5_TAG = re.compile(r'"[0-9A-Fa-f]{32}"')


def _same_tag(a, b):
    """同一个文件放在几家云存储上时（B站 的阿里、腾讯、华为节点），ETag 都是内容的 MD5，只是大小写不同。
    两边都是 32 位十六进制时不分大小写，其余的标记一字不差才算相同。"""
    return a == b or bool(_MD5_TAG.fullmatch(a or '') and _MD5_TAG.fullmatch(b or '') and a.lower() == b.lower())


def park_partial(path, state):
    """不确定是否同一份资源，保留旧文件和它的进度，不覆盖已有备份。"""
    suffix = '.old-' + uuid.uuid4().hex
    for p in (path, state, state + '.tmp'):
        if os.path.lexists(p):
            if not os.path.isfile(p) or os.path.islink(p):
                raise DownloadFailed('临时路径已被占用')
            os.rename(p, p + suffix)


def part_identity(path):
    s = os.fstat(path.fileno()) if hasattr(path, 'fileno') else os.stat(path, follow_symlinks=False)
    return [s.st_dev, s.st_ino] if s.st_ino and s.st_nlink == 1 else None


class FastDownloader:
    def __init__(self, urls, headers, path, urlopen, on_progress=None, is_cancelled=None,
                 connections=4, chunk_size=4 * MB, slow_bps=150 * KB, slow_window=8.0, total_hint=0,
                 state_path=None, min_split=1 * MB, max_request=0, adopt_partial=False, spread=0, on_stall=None, resource=None, expected_digest=None,
                 bind_part=False, restored=False, expected_size=None, on_verify=None, media=False):
        self.urls = list(dict.fromkeys(u for u in urls if u))
        self.headers = {k: v for k, v in (headers or {}).items() if k.lower() not in ('range', 'cookie')}
        if not any(k.lower() == 'accept-encoding' for k in self.headers):
            # 不要压缩：分段的位置是按原始文件算的，压缩过的内容对不上（yt-dlp 自己的下载器也是这样）
            self.headers['Accept-Encoding'] = 'identity'
        self.path = path
        self.urlopen = urlopen
        self.on_progress = on_progress
        self.on_stall = on_stall        # 所有连接都好几秒没有数据时叫一次：界面上说一声正在重新连接，不然像是软件卡住了
        self.is_cancelled = is_cancelled or (lambda: False)
        self.connections = max(1, int(connections or 1))
        self.min_split = max(256 * KB, int(min_split or chunk_size or MB))     # 开始分段时每段至少这么大
        self.split_min = 256 * KB       # 收尾时还能再劈的最小粒度：剩下不到 2 × 256KB 的段不再劈
        self.slow_bps = slow_bps
        self.slow_window = slow_window
        self.state_path = state_path
        self.max_request = int(max_request or 0)       # 每次请求最多要这么多字节（0 = 不限；YouTube 一次要太多会被限速）
        # 地址里的签名会变，不把它写进进度文件。能拿到视频和流编号时优先用它们。
        self.resource = hashlib.sha256(json.dumps(resource, sort_keys=True).encode()).hexdigest() if resource else ''
        self.expected_digest = expected_digest   # 安装包由调用方在完成后核对整个文件
        self.bind_part, self.restored = bind_part, restored
        self.part_id = None
        self.on_verify = on_verify
        self.media = media              # 下的是画面、声音：给一句出错的话也不收
        self.expected_size = expected_size  # 只传已由同档实际响应核实的精确大小
        self.etag = ''
        self.adopt_partial = adopt_partial
        # 各连接从前几个候选地址轮流开始（0 = 全部候选地址轮流；1 = 都从第一个开始，适合已经测速排好序的地址）
        self.spread = int(spread or 0)
        self.total = int(total_hint or 0)
        self.done = 0
        self.fetched = 0                # 这一次 run() 实际从网上收到的字节（不算续传前已有的）
        self.switches = 0               # 太慢了换掉的次数（日志用）
        self.steals = 0                 # 动态拆分 / 接管次数（日志用）
        self.stalls = 0                 # 卡死了、换掉的连接数（日志用）
        self._lock = threading.Lock()
        self._pace = Pace()
        self._best = self._try_at = 0.0         # 平常最快的时候一条一秒多少；都慢下来以后，下次什么时候换一遍试试
        self._gap, self._tried, self._try_done = TRY_GAP, 0.0, 0        # 隔多久；上次是什么时候换的、那时一共下了多少
        self._try_before = 0.0         # 这一轮只换在这个时间点或更早开始的连接
        self._samples = collections.deque()   # (时间, 累计字节) 用来算速度
        self._last_report = 0.0
        self._last_save = 0.0
        self._error = None
        self._segs = []
        self._fatal = None
        self._alive = 0                 # 最多开几条。服务器不喜欢太多连接时会减少
        self._live = 0                  # 正在干活的连接（不算卡死了、不等它的）
        self._zombies = 0               # 不等它了、但是还没醒过来的连接
        self._idle = threading.Event()  # 干活的连接都结束了
        self._written = threading.Event()  # 最后一块已写完，叫醒等着领活的连接
        self._last_data = self._answered = 0.0          # _answered：上次有服务器回应（给数据、拒绝都算）的时间，断网时不会变
        self._refused = None                            # 上次有新数据以后，最近一次被拒绝时说的什么
        self._reply = 0.0               # 平常从开始请求到有数据要几秒
        self._deaf = []                 # 每个地址：到什么时候为止先不用；已经过去的，是上次没给数据的时间
        self._fed = set()               # 现在好好的地址（第几个）：给过数据，后来也没有变坏（见 _lost）
        self._run_start = 0.0
        self._run_done = 0

    # ---------------------------------------------------------- 公共
    def check_part(self, file=None, create=False):
        if not self.bind_part:
            return
        try:
            if create:
                self.part_id = part_identity(file)
            if (self.part_id and not os.path.islink(self.path) and self.part_id == part_identity(self.path)
                    and (file is None or self.part_id == part_identity(file))):
                return
        except OSError:
            pass
        raise ChangedPart('临时文件已变动，已停止写入')

    def run(self):
        if not self.urls:
            raise DownloadFailed('没有可用的下载地址')
        info = self._probe()
        if info and info['ranges'] and info['total'] > 0:
            self.total = info['total']
            self._ranged(info['url'])
        else:
            if (self.bind_part or self.restored) and os.path.lexists(self.path):
                raise ChangedPart('服务器暂不支持续传，已保留进度')
            self._single()
        self._report(force=True)
        self.check_part()
        return self.path

    # ---------------------------------------------------------- 探测
    def _probe(self):
        """用 Range: bytes=0-0 问服务器：文件多大、能不能断点续传；顺便拿到跳转后的真实地址。"""
        for i, url in enumerate(self.urls):
            h = dict(self.headers, Range='bytes=0-0')
            try:
                resp = connect(self.urlopen, url, h, self.is_cancelled)
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                self._error = e
                continue
            try:
                code = _status(resp)
                cr = _header(resp, 'Content-Range')
                m = re.search(r'/(\d+)', cr)
                final = getattr(resp, 'url', None) or url
                if self.expected_size and (int(m[1]) if m else int(_header(resp, 'Content-Length') or 0)) != self.expected_size:
                    self._error = ChangedStream('返回的文件大小与所选画质不符')
                    continue
                if code == 206 and m and (maybe_page(resp) or self.media and int(m[1]) < 1024) and self._is_page(final):
                    self._error = DownloadFailed(PAGE_TEXT)
                    continue
                if code == 206 and m:
                    # 能用的地址放最前面；有跳转（如抖音播放接口 → CDN）时直接用跳转后的地址，省掉每块一次跳转
                    self.urls.pop(i)
                    self.urls[:0] = [final] if final == url else [final, url]
                    self.etag = _strong_tag(resp)
                    return {'ranges': True, 'total': int(m.group(1)), 'url': final}
                # 收到响应头后，识别登录网页用的开头几个字节也可能一直不来。
                resp = InterruptibleResponse(resp, self.is_cancelled)
                if got_page(resp, self.media):
                    self._error = DownloadFailed(PAGE_TEXT)
                    continue
                return {'ranges': False, 'total': int(_header(resp, 'Content-Length') or 0), 'url': final}
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001 - 正好在这时候断开
                self._error = e
            finally:
                resp.close()
        if self._error:
            raise self._error
        return None

    def _is_page(self, url):
        """登录网页放在支持分段的服务器上（nginx 的静态网页）：只要一个字节看不出来，再要开头一小段。
        不查的话会以为文件变成了一千多字节，把下了一半的清空"""
        resp = connect(self.urlopen, url, dict(self.headers, Range='bytes=0-1023'), self.is_cancelled)
        with InterruptibleResponse(resp, self.is_cancelled) as reader:
            return (is_reply if self.media else is_page)(reader.read(1024))

    # ---------------------------------------------------------- 进度
    def _report(self, force=False):
        now = time.monotonic()
        with self._lock:
            self._samples.append((now, self.done))
            while len(self._samples) > 2 and now - self._samples[0][0] > 3.0:
                self._samples.popleft()
            if not force and now - self._last_report < 0.3:
                return
            self._last_report = now
            t0, d0 = self._samples[0]
            speed = (self.done - d0) / (now - t0) if now - t0 > 0.2 else 0
            done, total = self.done, self.total
        if self.on_progress:
            self.on_progress(done, total, int(speed))
        self._save_state()

    def _check_cancel(self):
        if self.is_cancelled():
            raise Cancelled()

    # ---------------------------------------------------------- 续传进度文件
    def _matches(self, segs):
        """进度记的是还没下的洞。只核对洞之间真正写过的区间，不能拿稀疏文件的零来比。"""
        cursor = 0
        with open(self.path, 'rb') as f:
            for start, end in sorted((s.pos(), s.end) for s in segs) + [(self.total, self.total)]:
                if start < cursor:
                    return False
                if start > cursor:
                    length = start - cursor
                    # 电脑端传了资源标识或安装包摘要。没有可靠的共同校验标记时，已写过的全部重读。
                    if self.expected_digest or (self.resource and (not self.bind_part or self.restored)):
                        window = min(self.max_request or 4 * MB, 4 * MB)
                        ranges = ((p, min(window, start - p)) for p in range(cursor, start, window))
                    else:  # 手机同一次运行期间的普通重连仍然只抽样
                        size = length if length <= 384 else 128
                        ranges = [(p, size) for p in sorted({cursor, (cursor + start - size) // 2, start - size})]
                    for offset, size in ranges:
                        if not self._compare(f, offset, size):
                            return False
                cursor = end
        return True

    def _compare(self, f, offset, size):
        end = offset + size
        f.seek(offset)
        while offset < end:
            self._check_cancel()
            h = dict(self.headers, Range=f'bytes={offset}-{end - 1}')
            resp = InterruptibleResponse(connect(self.urlopen, self.urls[0], h, self.is_cancelled), self.is_cancelled)
            try:
                if _status(resp) != 206:
                    if got_page(resp, self.media):
                        raise DownloadFailed(PAGE_TEXT)
                    return False
                _check_range(resp, offset, self.total)
                match = _CONTENT_RANGE.search(_header(resp, 'Content-Range'))
                if not match or not offset <= int(match.group(2)) < end:
                    return False
                stop = int(match.group(2)) + 1
                while offset < stop:
                    self._check_cancel()
                    block = resp.read(min(128 * KB, stop - offset))
                    if not block:
                        raise DownloadFailed('核对已下载部分时连接中断')
                    if block != f.read(len(block)):
                        return False
                    offset += len(block)
            finally:
                resp.close()
        return True

    def _load_state(self):
        if not self.state_path or not os.path.isfile(self.path) or os.path.islink(self.path) or os.path.islink(self.state_path):
            return None
        size = os.path.getsize(self.path)
        if not os.path.exists(self.state_path):
            # 单连接留下的前缀没有进度文件，先对过内容才能补齐。
            segs = [_Seg(0, self.total, size)]
            if self.adopt_partial and 0 < size < self.total and self._matches(segs):
                with open(self.path, 'r+b') as f:
                    sparse = _set_sparse(f)
                    _grow(f, self.total)
                if not sparse:              # 和从头下的一样：从前往后一小段一小段地下
                    cut = min((size // FRONT_CHUNK + 1) * FRONT_CHUNK, self.total)
                    segs = [_Seg(0, cut, size)] + [_Seg(a, min(a + FRONT_CHUNK, self.total)) for a in range(cut, self.total, FRONT_CHUNK)]
                return segs
            return None
        try:
            with open(self.state_path, encoding='utf-8') as f:
                st = json.load(f)
            if not isinstance(st, dict) or st.get('version', 0) not in (0, 1):
                return None
            if st.get('total') != self.total or size != self.total or not isinstance(st.get('segments'), list):
                return None
            segs = [_Seg(a, b, d) for a, b, d in st['segments']]
            last = 0
            for s in sorted(segs, key=lambda x: x.start):
                if not all(type(i) is int for i in (s.start, s.end, s.done)) or not (last <= s.start <= s.pos() <= s.end <= self.total):
                    return None
                last = s.end
        except (OSError, ValueError, TypeError):
            return None
        if (self.bind_part or self.restored) and (not st.get('file') or st['file'] != part_identity(self.path)
                                                or st.get('resource') != self.resource):
            return None
        if self.bind_part:
            self.part_id = st['file']
        if self.expected_digest and st.get('digest') == self.expected_digest:
            return segs
        if st.get('resource') and self.resource and st['resource'] != self.resource:
            return None
        if st.get('etag') and self.etag and not _same_tag(st['etag'], self.etag):
            return None
        unchanged = not self.bind_part or os.stat(self.path).st_mtime_ns == st.get('mtime_ns')
        if self.bind_part and not unchanged and not self.restored:
            return None
        if unchanged and self.resource and self.resource == st.get('resource') and self.etag and _same_tag(self.etag, st.get('etag')):
            return segs
        if self.restored and self.on_verify:
            self.on_verify()
        return segs if self._matches(segs) else None

    def progress_data(self, total, segments):
        return {'version': 1, 'resource': self.resource, 'etag': self.etag, 'digest': self.expected_digest,
                **({'file': part_identity(self.path), 'mtime_ns': os.stat(self.path).st_mtime_ns} if self.bind_part else {}),
                'total': total, 'segments': segments}

    def _save_state(self, force=False):
        if not self.state_path or not self._segs:
            return
        now = time.monotonic()
        with self._lock:
            if not force and now - self._last_save < 1.0:
                return
            if self.total - sum(s.remaining() for s in self._segs) != self.done:
                return                  # 对不上：有一段漏了。不能存，不然接着下的时候以为那段早就有了。留着上次对得上的
            self._last_save = now
            segs = [[s.start, s.end, s.done] for s in self._segs if s.remaining() > 0]
            total = self.total
        try:
            self.check_part()
            fsutil.write_json(self.state_path, self.progress_data(total, segs))
        except OSError:
            pass

    def _drop_state(self):
        if self.state_path:
            for p in (self.state_path, self.state_path + '.tmp'):
                try:
                    os.remove(p)
                except OSError:
                    pass

    # ---------------------------------------------------------- 不支持 Range：单连接
    def _single(self):
        last_err = None
        for url in self.urls:
            self.done = 0
            try:
                resp = InterruptibleResponse(connect(self.urlopen, url, dict(self.headers), self.is_cancelled), self.is_cancelled)
                try:
                    # 服务器给的 Content-Length 才是准数；total_hint 只是估算（如 filesize_approx），
                    # 不能拿来判断下没下完：实际 17 字节、估算 19 时，下完了也会报「下载不完整」
                    length = _header(resp, 'Content-Length')
                    exact = int(length or 0)
                    if _status(resp) == 206:
                        # 顺序下载不再补下一段。即使这段的长度正确，也得覆盖整个文件。
                        span = _CONTENT_RANGE.fullmatch(_header(resp, 'Content-Range').strip())
                        if (not span or span[3] == '*' or int(span[1]) != 0 or int(span[2]) + 1 != int(span[3])
                                or (length and exact != int(span[3]))):
                            raise DownloadFailed('服务器只返回了部分文件，无法顺序下载')
                        exact = int(span[3])
                    if self.expected_size and exact != self.expected_size:
                        raise ChangedStream('返回的文件大小与所选画质不符')
                    if exact:
                        self.total = exact
                    block = resp.read(1024)         # 要得少，会一次给齐：不能只看到半个 <html 就当成文件
                    if (is_reply if self.media else is_page)(block):
                        raise DownloadFailed(PAGE_TEXT)
                    if self.bind_part and os.path.lexists(self.path):
                        raise ChangedPart()
                    if self.state_path and (os.path.exists(self.state_path) or (os.path.isfile(self.path) and os.path.getsize(self.path))):
                        park_partial(self.path, self.state_path)
                    with open(self.path, 'xb' if self.bind_part else 'wb') as f:
                        self.check_part(f, create=True)
                        while block:
                            self._check_cancel()
                            f.write(block)
                            with self._lock:
                                self.done += len(block)
                                self.fetched += len(block)
                            self._report()
                            block = resp.read(256 * KB)
                finally:
                    resp.close()
                if exact and self.done != exact:
                    raise DownloadFailed(f'下载不完整（{self.done}/{exact}）')
                if not exact:
                    self.total = self.done          # 不知道总大小：下完的就是全部
                return
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                last_err = e
        raise last_err or DownloadFailed('下载失败')

    # ---------------------------------------------------------- 支持 Range：多连接分段
    def _ranged(self, first_url):
        total = self.total
        segs = self._load_state()
        if segs is None:
            if (self.bind_part or self.restored) and (os.path.lexists(self.path) or os.path.lexists(self.state_path)):
                raise ChangedPart('文件或下载内容发生变化，已保留原来的进度')
            if self.state_path and (os.path.lexists(self.state_path) or
                                    (os.path.lexists(self.path) and (os.path.islink(self.path) or os.path.getsize(self.path)))):
                park_partial(self.path, self.state_path)
            _check_room(self.path, total)
            with open(self.path, 'xb' if self.bind_part else 'wb') as f:
                self.check_part(f, create=True)
                sparse = _set_sparse(f)
                _grow(f, total)
            n = max(1, min(self.connections, total // self.min_split or 1))
            part = total // n
            if not sparse and part > FRONT_CHUNK:       # 往后面写之前系统要把中间全填上零：从前往后一小段一小段地下，就不用填
                n, part = total // FRONT_CHUNK, FRONT_CHUNK
            segs = [_Seg(i * part, total if i == n - 1 else (i + 1) * part) for i in range(n)]
        self._segs = segs
        self._deaf, self._fed = [0.0] * len(self.urls), set()
        self.done = total - sum(s.remaining() for s in segs)
        self._run_start, self._run_done = time.monotonic(), self.done
        self._fatal = None
        n = min(self.connections, max(1, total // self.min_split))
        self._alive = self._live = n
        self._last_data = self._run_start
        self._idle.clear()
        self._written.clear()
        for i in range(n):
            self._start(i)
        self._watch()
        self._save_state(force=True)
        if self._fatal:
            raise self._fatal
        if self.done < total or any(s.remaining() > 0 for s in self._segs):
            if self.is_cancelled():
                raise Cancelled()
            raise DownloadFailed(f'下载不完整（{self.done}/{total}）')
        self._drop_state()

    def _stopping(self):
        return self._fatal is not None or self.is_cancelled()

    def _start(self, url_i, seg=None):
        threading.Thread(target=self._worker, args=(url_i, seg), daemon=True, name=f'fastdl-{url_i}').start()

    def _watch(self):
        """等所有连接干完活。哪条卡死了、慢得离谱就另开一条接着下它剩的；停下时还在等数据的最多再给 1 秒，不等它们超时。"""
        stop_at = told = tried = 0.0
        mark, moved = self.done, time.monotonic()
        flow, changed, goal = collections.deque([(moved, mark)]), moved, 0.0    # 最近几秒一共收到多少；上次加减连接的时间；快到多少说明上次没白加
        try_at, gap = moved + CRAWL_WAIT, TRY_GAP       # 一直都很慢时：什么时候多开一条试试，没用的话再隔多久
        while not self._idle.wait(0.2):
            now = time.monotonic()
            flow.append((now, self.done))
            while now - flow[1][0] > STALL_FIRST:
                flow.popleft()
            speed = (self.done - flow[0][1]) / (now - flow[0][0])
            if self.done - mark >= GOT_SOME or now - self._answered > GIVE_UP / 2:      # 后一种：断网了、电脑睡了一觉，等它有回应了再从头数
                mark, moved, self._refused = self.done, now, None
            elif now - moved > GIVE_UP and not self._stopping():
                self._fatal = self._refused or Starved('一直收不到剩下的数据（网太慢，或者服务器不给）：过一会儿点重试会接着下，一直这样就换一个清晰度')
            stopping = self._stopping()
            if stopping:
                stop_at = stop_at or now + 1.0
            elif self.done >= self.total:       # 都下完了：还在等回应的，活已经被别的连接干了，不等它们
                stopping, stop_at = True, now
            if stopping:
                self._written.set()             # 断了、隔几秒再连的马上醒过来结束
            fresh = []
            with self._lock:
                for s in list(self._segs):
                    if stopping:
                        if now >= stop_at and s.busy and s.fetch_start and not s.writing:
                            self._drop(s)
                    elif s.trial and not s.recv and self._live > 1 and s.stuck(now, self._reply):
                        self._give_back(self._drop(s))
                    elif ((stuck := s.stuck(now, self._reply)) or self._crawls(s, now)) and self._zombies < max(24, 3 * self.connections):
                        i = s.by.url_i % len(self.urls)
                        if stuck and not s.recv:
                            nobody = self._last_data <= s.fetch_start       # 大家都没有数据：不能怪它（多半是断网了），只记下来，下次先问别的
                            if nobody and s.patience > STALL_FIRST:
                                self._lost(i, now)
                            self._deaf[i] = now + (0 if nobody and (i in self._fed or not self._fed) else DEAF)
                        url_i = self._next(i, not stuck)
                        # 另开一条，还是少开一条。有好的地址就换过去；谁都没数据时先当成断网，平常一两秒就有回应的先当成就这条没连好，照样另开；
                        # 等得更久还没有才算网太慢
                        again = (not stuck or bool(s.recv) or self._deaf[url_i] <= now < self._deaf[i] or self._live <= 1 or speed >= CROWD * self._live
                                 or s.patience <= STALL_FIRST and (not speed or self._reply < STALL_FIRST / 4))
                        if not again and s.patience < min(2 * self._reply, STALL_MAX):
                            s.patience = min(2 * self._reply, STALL_MAX)        # 平常就要等这么久的：接着等，先不少开
                            continue
                        self._live += again
                        rest = self._drop(s)
                        rest.busy = again
                        if stuck:
                            if not s.recv:
                                rest.patience = min(2 * s.patience, STALL_MAX)
                            self.stalls += 1
                        else:
                            rest.hold = min(2 * s.hold, STALL_MAX)
                            self.switches += 1
                        if again:
                            fresh.append((url_i, rest))
                        else:
                            changed, goal = now, float('inf') if speed else 0.0
                quiet = not stopping and now - self._last_data >= STALL and not any(s.writing for s in self._segs)
                if not speed:
                    changed, try_at = now, max(try_at, now + CRAWL_WAIT)        # 有数据了再从头看
                    if not stopping and 0 < self._live < min(3, self._alive) and now - tried > STALL_FIRST:
                        # 断网了：错开着多试一两条，网一好总有一条正好赶上，不用等仅剩的那条到点
                        fresh.append((self._live, None))
                        self._live += 1
                        tried = now
                elif not stopping and 0 < self._live < self._alive:
                    if not goal and speed >= min(CROWD, self._pace.usual() / 2 or CROWD) * self._live:      # 断网时少开的，网好了一起加回去
                        more = self._alive
                    elif speed >= CROWD * (self._live + 1) or now - changed > MORE_WAIT:
                        more = 1
                    else:       # 有的服务器每条连接只给一点点，开得多才快：加一倍试试，真的快了接着加；没快的隔半分钟再加一条
                        more = self._live if now - changed > STALL_FIRST and speed >= goal else 0
                    more = min(more, self._alive - self._live)
                    if more:
                        changed, goal = now, speed * (1 + more / self._live / 2)
                        fresh += [(self._live + i, None) for i in range(more)]
                        self._live += more
                elif speed >= 4 * CRAWL * self._live:       # 快过一下：再慢下来多半是又被卡住了，马上再试
                    try_at, gap = now, TRY_GAP
                elif (not stopping and now >= try_at and self._best < 2 * CRAWL and speed < CRAWL * self._live
                      and self._reply < STALL_FIRST / 2 and self.total - self.done > 30 * speed):       # 平常好几秒才有回应的是真慢，不去试
                    fresh += self._try_more()
                    try_at, gap = now + gap, min(2 * gap, 6 * TRY_GAP)
            for url_i, seg in fresh:
                self._start(url_i, seg)
            if quiet and self.on_stall and told != self._last_data:     # 卡死了在换，或者服务器忙、断了在重试
                told = self._last_data
                self.on_stall()

    def _try_more(self):
        """从一开始每条就都只有一秒几 KB（调用时拿着锁）：也许是网慢，也许是开头那几条被卡住了（换了代理的节点，老的连接还走老的）。
        多开一条试试，分一半给它，原来的不动：换掉的话，网慢时白白重连一次。真的快了，它下完会去接别人剩下的。
        已经多开着一条的，换掉最后开的那条。返回要开的（第几个地址、哪一段）"""
        busy = [s for s in self._segs if s.busy and s.recv and not s.writing]
        if not busy:
            return []
        if self._live > self._alive:
            s = max(busy, key=lambda s: s.fetch_start)
            rest = self._drop(s)
        else:
            s = max(busy, key=lambda s: s.splittable())
            rest = _Seg(s.end - s.splittable() // 2, s.end)
            s.end = rest.start
            self._segs.append(rest)
        rest.busy = rest.trial = True
        self._live += 1
        return [(self._next(s.by.url_i, True), rest)]

    def _give_back(self, seg):
        """试着多开的那条没有连上（调用时拿着锁）：它那一段还给前面那条，那条的请求本来就要到结尾，接着收就行。
        前面那条已经收完了的，留着谁有空谁下"""
        before = next((s for s in self._segs if s.busy and s.end == seg.start and s.splittable() > 0), None)
        if before:
            before.end = seg.end
            self._segs.remove(seg)

    def _crawls(self, s, now):
        """还有数据，但是比平常慢得离谱（调用时拿着锁）。大家本来就慢的不算，见 Pace.crawling"""
        if not s.busy or not s.fetch_start or s.writing:
            return False
        if not s.recv:
            s.mark = now            # 收到第一块才开始算：连得慢不等于下得慢，一直没有数据的归 stuck 管
        usual = self._pace.usual()
        # 平常一条就一秒不到 16 KB 的：数据一阵一阵地来，看几秒分不出谁慢，换了只是又多连一次。看够平常收 64 KB 的时间，最多 20 秒
        if now - s.mark < max(s.hold, min(self._reply, STALL_MAX), min(4 * CROWD / usual, 20.0) if 0 < usual < CROWD else 0):
            return False
        size, speed, left, age = s.recv - s.seen, (s.recv - s.seen) / (now - s.mark), s.remaining(), now - s.first
        warming = self._warming(s, now)
        slow = not warming and speed < self.slow_bps and self._pace.crawling(speed, left, age)
        if usual >= self._best / 2:
            self._best, self._gap = max(usual, self._best), TRY_GAP
        elif not slow and not warming and speed < self.slow_bps and self._pace.crawling(speed, left, age, self._best):
            # 大家都比以前慢得多：也许是网慢了，也许是每条都被卡住了。隔一阵子每条都换一次试试；换完一下子多了很多，说明新开的能快，接着换
            improved = self.done - self._try_done >= max(self._best / 2, 4 * speed * self._live * (now - self._tried))
            if improved:
                self._try_at, self._gap = now, TRY_GAP
            if now >= self._try_at:
                self._tried, self._try_done, self._try_at, self._gap = now, self.done, now + self._gap, min(2 * self._gap, 6 * TRY_GAP)
                # 各条连接不是同时量完的：这次测速期间已经换过的，就算这轮试过了。换完确实变快时，立刻接着试其余的。
                self._try_before = now if improved else s.mark
            slow = s.fetch_start <= self._try_before
        self._pace.add(size, now - s.mark, 4 if s.hold > SPARE_WAIT and not s.seen else 1)      # 刚换过来的还这么慢：现在就是这个速度，记重一点，别的不用再试
        if not slow:
            s.hold = SPARE_WAIT         # 换好了，以后照常看。不还原的话越换越迟钝，要看一分多钟才下结论
        s.mark, s.seen = now, s.recv
        return slow

    def _drop(self, s):
        """不等这条连接了（调用时拿着锁）：它没下完的部分改成新的一段返回。它哪天醒过来，发现没活干，自己就结束"""
        cur = s.end - s.splittable()
        rest = _Seg(cur, s.end)
        s.end = cur
        self._segs.remove(s)
        self._segs.append(rest)
        self._leave(s.by)
        return rest

    def _leave(self, conn):
        """这条连接不算数了（调用时拿着锁），它的线程什么时候结束都行"""
        conn.dropped = True
        conn.file.close()           # 不然文件一直被它占着，下完了改不了名
        self._zombies += 1
        self._gone()

    def _lost(self, i, now):
        """第 i 个地址现在不行了（马上就拒绝，或者大家都没有数据、又接连两次没等到回应）：以前给过数据，也不能再当它是好的。
        一个好的都没有了，先不用的那些也得再问"""
        self._fed.discard(i)
        if not self._fed:
            self._deaf = [min(at, now) for at in self._deaf]

    def _next(self, i, slow=False):
        """第 i 个地址不行，换哪个：没有别的可用才接着用它。slow：它还能用，只是嫌慢"""
        k, now = self._pick(i + 1, i % len(self.urls), slow), time.monotonic()
        if slow and now - DEAF < self._deaf[k] <= now:
            self._deaf[k] = now + STALL_FIRST       # 刚刚还没有回应的：先让这一条去试，有数据了别的再跟过去，不要大家一起白等
        return k

    def _pick(self, first, using=None, slow=False):
        """从第 first 个起按顺序挑一个地址。刚刚没有回应过的排后面，先不用的（_deaf）更后面，其中从来没给过数据的最后。
        只按顺序挑不行：剩最后一点时总是去问第一个，它要是一直不回应，就永远停在 99%。
        嫌慢要换的（slow），刚刚没有回应过的也试：也许只是断了一阵网，不试的话网好了还一直用慢的"""
        n, now = len(self.urls), time.monotonic()

        def rank(k):
            k %= n
            at = now if k == using and self._deaf[k] <= now else self._deaf[k]
            return at > now and k not in self._fed, at if at > (now if slow else now - DEAF) else 0
        return min(range(first, first + n), key=rank) % n

    def _gone(self):
        """少了一条干活的连接（调用时拿着锁）"""
        self._live -= 1
        if self._live <= 0:
            self._idle.set()

    def _claim(self):
        """领一段活：① 没人负责的段 ② 把剩余最多的段劈成两半、领后半段 ③ 接管拖后腿的连接剩下的部分
        ④ 都没有：还有段在下载时返回 _WAIT（等一会儿再看），全部下完返回 None"""
        with self._lock:
            busy = False
            for s in self._segs:
                if s.remaining() <= 0:
                    continue
                if not s.busy:
                    s.busy = True
                    return s
                busy = True
            if not busy:
                return None
            best = max((s for s in self._segs if s.busy), key=lambda s: s.splittable(), default=None)
            if best is not None and best.splittable() >= 2 * self.split_min:
                cur = best.end - best.splittable()
                mid = cur + best.splittable() // 2
                mid -= mid % (64 * KB)
                if mid > cur:
                    ns = _Seg(mid, best.end)
                    ns.busy = True
                    best.end = mid          # 原来那条连接下到 mid 就会自己停下
                    self._segs.append(ns)
                    self.steals += 1
                    return ns
            s = self._straggler()
            if s is not None:
                cur = s.end - s.splittable()
                ns = _Seg(cur, s.end)
                ns.busy = True
                if not s.recv:
                    ns.patience = min(2 * s.patience, STALL_MAX)
                s.end = cur                 # 慢连接写完手头这一块就停
                self._segs.append(ns)
                self.steals += 1
                return ns
            return _WAIT

    def _warming(self, s, now):
        """刚开始有数据：速度是一个来回一个来回涨起来的，延迟越大涨得越久。这时候慢很正常，换一条又要从头涨，越换越慢"""
        return 0 < s.recv < MB and now - s.first <= 5 * self._reply

    def _straggler(self):
        """拖后腿的那条连接的那一段。接手的也要从头等服务器回应：算下来不会更快的不接。
        还在等回应的，接手等于再要一份：原来那条接着等，谁先等到归谁（见 _fetch），接了几次的隔久一点再接"""
        now = time.monotonic()
        elapsed = now - self._run_start
        if elapsed <= 0:
            return None
        avg = (self.done - self._run_done) / elapsed / max(1, self._live)
        worst, worst_speed = None, 0.0
        for s in self._segs:
            if not s.busy or not s.fetch_start or s.splittable() < (STEAL_MIN_BYTES if s.recv else 1):
                continue
            if not s.recv:
                # 平常很快就有回应的，隔 3 秒就再要一份；本来就慢的，越隔越久
                if now - s.fetch_start < min(STEAL_MIN_AGE * s.patience / STALL_FIRST, max(STEAL_MIN_AGE, 4 * self._reply)):
                    continue
                speed = 0.0
            else:
                age = now - s.first
                if age < STEAL_MIN_AGE or self._warming(s, now):
                    continue
                speed = s.recv / age
                worth = self._reply if speed < avg / 4 else max(2 * self._reply, 5)     # 只慢一点的，要能早好几秒才接：估得不准，接手的也不一定更快
                if now - s.last_recv <= max(STEAL_IDLE, self._reply) and (speed >= avg or s.splittable() * (1 / speed - 1 / avg) <= worth):
                    continue
            if worst is None or speed < worst_speed:
                worst, worst_speed = s, speed
        return worst

    def _release(self, seg):
        with self._lock:
            if seg.recv - seg.seen >= 64 * KB and seg in self._segs:        # 一次要得少的（YouTube）、下得快的，看够几秒之前就下完了
                self._pace.add(seg.recv - seg.seen, time.monotonic() - seg.mark)
            seg.busy = False
            seg.fetch_start = 0.0
            if seg.remaining() <= 0 and seg in self._segs:
                self._segs.remove(seg)
            elif seg.trial and not seg.recv and seg in self._segs:
                self._give_back(seg)
            seg.trial = False

    def _worker(self, n, seg=None):
        """一条连接。seg：接着下卡死的那条剩下的这一段（用第 n 个地址）"""
        if seg is None:                     # 各连接从不同的候选地址开始
            n = self._pick(n % (min(self.spread, len(self.urls)) if self.spread else len(self.urls)))
        me = _Conn(n)
        try:
            with open(self.path, 'r+b', buffering=0) as me.file:    # 不缓冲：写进去的就在系统里了，保存的进度不会比文件超前
                self.check_part(me.file)
                self._work(me, seg)
        except Exception as e:  # noqa: BLE001 - 文件打不开之类
            with self._lock:
                if not me.dropped:
                    self._fatal = self._fatal or e
        finally:
            with self._lock:
                if me.dropped:
                    self._zombies -= 1
                else:
                    self._gone()

    def _work(self, me, first):
        window = self.slow_window
        failures = no_range = 0
        while not self._stopping():
            seg, first = first or self._claim(), None
            if seg is None:
                return
            if seg is _WAIT:
                self._written.wait(0.25)
                if me.url_i % len(self.urls) not in self._fed:      # 等着的时候也许已经知道它不行了
                    me.url_i = self._pick(me.url_i)
                continue
            err, began = None, time.monotonic()
            try:
                self._fetch(seg, me, self.urls[me.url_i % len(self.urls)], window)
            except Exception as e:  # noqa: BLE001
                err = e
            progressed, patience, trial = seg.recv >= GOT_SOME, seg.patience, seg.trial and not seg.recv     # 放回去之前看：放回去以后别的连接会接着用这一段
            self._release(seg)
            if me.dropped:
                return                          # 卡死过，剩下的已经有别的连接在下了
            if err is None:
                failures = 0
                window = self.slow_window
                continue
            if isinstance(err, Cancelled) or self._stopping():
                return
            if isinstance(err, ChangedStream):
                with self._lock:
                    self._fatal = self._fatal or err
                return
            if trial:                           # 试着多开的没有连上：不试了。不怪地址，也不少开别的。只剩它了的，照平常的办
                with self._lock:
                    if self._live > 1:
                        self._leave(me)
                        return
            if isinstance(err, RangeUnsupported):
                # 这个地址不按分段给：换下一个地址；所有地址都这样就停下，交给调用方改用单连接
                no_range += 1
                me.url_i += 1
                if no_range >= len(self.urls):
                    with self._lock:
                        self._fatal = self._fatal or err
                    return
                continue
            if isinstance(err, _Slow):
                me.url_i = self._next(me.url_i, True)
                self.switches += 1
                window = min(window * 2, 60.0)      # 换了还慢：放宽判定，避免在慢网下反复重连
                continue
            i, now, useless = me.url_i % len(self.urls), time.monotonic(), False
            if progressed:
                failures = 0                    # 断之前下到了东西（有的网络每条连接只让下几 MB）：接着下，不算连续失败
            else:
                if now - began < STALL or patience > STALL_FIRST and self._last_data <= began:
                    self._lost(i, now)
                useless = bool(self._fed) and i not in self._fed        # 别的好好的，就它不行：先用别的，白等得越久躲得越久
                self._deaf[i] = max(self._deaf[i], now + (max(TRY_GAP / 2, 6 * (now - began)) if useless else 0))
            failures += not useless             # 有别的能用时，不算这条连接失败，不然连接会越来越少
            me.url_i = self._next(i)
            code = _http_code(err)
            if code:                            # 地址过期了、别的又都不回应：不是断网，过一分钟还这样就报出去，由外面重新解析（见 _watch）
                self._answered, self._refused = now, err
            with self._lock:
                others = self._live - 1
                if (code in (403, 429, 503) and failures >= 2) or failures >= 8:
                    if others > 0:          # 服务器不喜欢太多连接：减少连接数，交给其余连接
                        self._alive = max(1, self._alive - 1)
                        self._leave(me)     # 现在就算走了：等线程退出再算，几条同时被拒绝时都以为还有别人，会一起走光
                        return
                    if failures >= (3 if code in (403, 404, 410) else 8):
                        self._fatal = err or DownloadFailed('连接反复中断')
                        return
            # 其他连接可能已经接手这段。全部写完就结束等待，仍由原流程检查缺段和错误。
            self._written.wait(RETRY_STEP * min(failures, 6))

    def _fetch(self, seg, me, url, window):
        """下载这一段剩下的部分，直到这段结束（可能被别的连接劈走了后半段）。收到了多少记在 seg.recv 里。"""
        now = time.monotonic()
        with self._lock:
            start, end = seg.pos(), seg.end
            seg.fetch_start, seg.recv, seg.last_recv, seg.by = now, 0, now, me
            seg.mark, seg.seen = now, 0
            seg.patience = max(seg.patience, min(1.5 * self._reply, STALL_MAX))     # 延迟很大的网络，平常就要等这么久
        if start >= end:
            return
        if self.max_request:
            end = min(end, start + self.max_request)    # 这次只要一块，下完这块再接着要（还是这条连接）
        try:
            resp = _open_response(self.urlopen, url, dict(self.headers, Range=f'bytes={start}-{end - 1}'))
        except Exception as e:
            if _http_code(e) == 416:
                # 要的位置超出了文件：这个地址现在给的是别的东西（多半是登录网页）。等一会儿重新问，已经下好的先不动
                raise DownloadFailed('服务器上的文件和刚才的不一样') from e
            raise
        try:
            if _status(resp) != 206:
                if got_page(resp, self.media):
                    raise DownloadFailed(PAGE_TEXT)     # 下到一半换到了要登录的 Wi-Fi、服务器忙：不是不支持分段，已经下好的不能丢
                raise RangeUnsupported(f'服务器没有按分段返回（HTTP {_status(resp)}）')
            if self.expected_size:
                span = _CONTENT_RANGE.fullmatch(_header(resp, 'Content-Range').strip())
                if not span or int(span[1]) != start or span[3] == '*' or int(span[3]) != self.expected_size:
                    raise ChangedStream('分段与所选画质不符')
            _check_range(resp, start, self.total)
            self._answered = time.monotonic()
            if self.etag and _strong_tag(resp) and not _same_tag(_strong_tag(resp), self.etag):
                raise DownloadFailed('服务器上的文件和刚才的不一样')
            w_t, w_bytes = time.monotonic(), 0
            bs = KB                     # 一块收完才算收到：从小的收起，网很慢时也看得出来有数据，不会当成卡死、断开重来
            while True:
                if self._stopping():
                    if self.is_cancelled():
                        raise Cancelled()
                    return
                seg.want = bs
                t_read = time.monotonic()
                block = resp.read(bs)
                if not block:
                    break
                dt = time.monotonic() - t_read
                # 读取块大小自适应：慢时用小块（能及时发现），快时用大块（省 CPU）。最大 256KB：突然变慢时，一块也不会等太久
                if dt > 0.4:
                    bs = KB
                elif dt < 0.05 and bs < 256 * KB:
                    bs *= 2
                with self._lock:
                    wpos = seg.pos()
                    if not seg.recv and seg.end <= wpos and not me.dropped:
                        # 等回应的时候，活被空闲的连接接走了，它也还没等到：还给先等到的。不然几条接来接去，每次都从头等，回应慢的服务器就一直停在 99%。
                        # 已经不要的连接（dropped）不能再拿：它的文件关了，这一段也不在 _segs 里，拿了就没人下了
                        other = next((s for s in self._segs if s.start == wpos < s.end and not (s.recv or s.done or s.writing)), None)
                        if other:
                            seg.end, other.end = other.end, wpos
                    n = min(len(block), seg.end - wpos, end - wpos)
                    if n > 0:
                        seg.writing = wpos + n
                if n <= 0:
                    break           # 这段的后半截被别的连接接走了，到头了
                try:
                    me.file.seek(wpos)
                    left = memoryview(block)[:n]
                    while left:
                        written = me.file.write(left)
                        if not written:
                            raise OSError(errno.EIO, '写入磁盘失败')
                        left = left[written:]     # 空间快用光时可能只写了一部分
                except OSError as exc:
                    # 文件操作失败，换下载地址也没用。不能把连接中断的 OSError 一起拦下来。
                    with self._lock:
                        if not me.dropped:
                            self._fatal = self._fatal or exc
                    return
                now = time.monotonic()
                with self._lock:
                    seg.done += n
                    seg.writing = 0
                    if not seg.recv:
                        seg.first, took = now, now - seg.fetch_start
                        # 断了一阵网，那几条等的时间不能算数：偶尔一次特别久的记轻一点，快起来马上跟上
                        self._reply += (took - self._reply) / (1 if not self._reply else 2 if took < self._reply else 4)
                        seg.patience = STALL_FIRST
                        self._deaf[me.url_i % len(self.urls)] = 0.0
                        self._fed.add(me.url_i % len(self.urls))
                    seg.recv += n
                    seg.last_recv = self._last_data = now
                    self.done += n
                    self.fetched += n
                    if self.done == self.total:
                        self._written.set()
                w_bytes += n
                self._report()
                if n < len(block) or wpos + n >= end:
                    break
                # 看门狗：这条连接连续 window 秒都低于 slow_bps，而且还有别的线路可换 → 断开换线
                el = now - w_t
                if el >= window:
                    if w_bytes / el < self.slow_bps and self._next(me.url_i) != me.url_i % len(self.urls) and seg.remaining() > 0:
                        raise _Slow()
                    w_t, w_bytes = now, 0
        finally:
            resp.close()
        if seg.remaining() > 0 and seg.pos() < end and not self._stopping():
            raise Broken('连接提前断开')


def saved_progress(path, state_path):
    """上次下了一半的文件：(已经下好的字节, 总大小)；没有能接着下的进度返回 (0, 0)"""
    try:
        with open(state_path, encoding='utf-8') as f:
            st = json.load(f)
        total = int(st.get('total') or 0)
        if total <= 0 or os.path.getsize(path) != total:
            return 0, 0
        left = sum(int(b) - int(a) - int(d) for a, b, d in st.get('segments') or [])
        return max(0, total - left), total
    except (OSError, ValueError, TypeError, AttributeError):
        return 0, 0


def download(urls, headers, path, urlopen, **kw):
    return FastDownloader(urls, headers, path, urlopen, **kw).run()
