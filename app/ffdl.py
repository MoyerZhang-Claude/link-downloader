"""由 ffmpeg 直接下载的两种任务（电脑版）：「下载片段」和录直播。

yt-dlp 把它们整个交给 ffmpeg，然后一直等到它结束：界面上没有进度；点暂停 / 取消也要等整段下完才停（实测 30 分钟的片段
要再等 54 秒，文件还留在硬盘上），直播就是永远停不下来。这里换掉它启动 ffmpeg 用的 Popen：
- 让 ffmpeg 报进度（-progress），转成 yt-dlp 平常的进度回调：界面照常显示百分比和速度，暂停、取消马上生效；
- 录直播时点「结束录制」：让 ffmpeg 正常收尾（按 q），后面照常处理；对方断开了也一样，录到的都留着；
- 出错时带上 ffmpeg 说的原因（yt-dlp 只说「exited with code 1」）。地址过期写成「HTTP Error 403」，
  下载任务看到它会重新解析再试。
只在下载任务传了 vd_should_stop 时生效。"""
import collections
import os
import re
import subprocess
import threading
import time

from .config import ffmpeg_executable
from .ffmpeg_runner import PROGRESS as _PROGRESS, progress_fields, start_readers, wait_with_poll

_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
_now = threading.local()
# 服务器没说有多长：正常下完，ffmpeg 也会说「没给完就断了，应该有这么多」和 I/O error
_NO_LENGTH = 'should be 18446744073709551615'
# HLS、DASH 少了一片、一片没给完：ffmpeg 跳过去接着下，也不算出错
_HOLE_RE = re.compile(r'Segment \d+ of playlist \d+ failed too many times, skipping|Failed to open fragment of playlist|Stream ends prematurely')
_OPENING_RE = re.compile(r'\[in#\d+ @')      # 还在打开，从头读几片认格式（真的开始剪以后是 [in#0/hls @）：不从头剪的用不着这几片，缺了也没关系
_DENIED_RE = re.compile(r'(?:HTTP error|Server returned)\s+4', re.I)
_NOTHING = 'unable to download video data: nothing in this section'
_HTTP_RE = re.compile(r'(?:HTTP error|Server returned)\s+([45][\dX]{2})\s*([^\r\n(]*)', re.I)


def input_args(formats, crashed=False):
    """剪一段时加在每一路 -i 前面的参数，交给 yt-dlp 的 external_downloader_args。crashed：上一次 ffmpeg 自己崩溃了"""
    out = {}
    for i, f in enumerate(formats, 1):
        protocol = f.get('protocol') or ''
        if protocol in ('http', 'https'):
            # 20 秒不给数据、半路断开、服务器一时出错：从断的地方接着要，隔 0、1、3、7 秒各一次。不加的话第一种一直等，第二种当成到头了，退出码还是 0
            out[f'ffmpeg_i{i}'] = ['-rw_timeout', '20000000', '-reconnect', '1', '-reconnect_on_network_error', '1',
                                   '-reconnect_on_http_error', '5xx', '-reconnect_delay_max', '8']
        elif 'm3u8' in protocol:
            # 列表里没有结束标记：ffmpeg 当成直播，从头剪的拿到的是最后三片，剪到结尾时一直重读列表等下一片（默认 1000 次）。
            # 这里不能加 -rw_timeout：一片超时了它直接跳过去，中间悄悄少一段
            out[f'ffmpeg_i{i}'] = ['-live_start_index', '0', '-m3u8_hold_counters', '3']
            if crashed:         # 最后一片没了、又剪到结尾，ffmpeg 接着用同一条连接时会崩溃；每片各开一条就不会（慢一点，所以平时不加）
                out[f'ffmpeg_i{i}'] += ['-http_persistent', '0']
    # HLS 从要剪的那一片开头读起，一片 10 秒以上的，要扔掉的超过 10 秒，ffmpeg 就当成时间乱了，剪出来早一整片。这个参数管所有的输入，写一次就行
    out['ffmpeg_i1'] = ['-dts_delta_threshold', '30', *out.get('ffmpeg_i1', [])]
    return out


class _Job:
    """一次 ffmpeg 下载"""
    END_WAIT = 10           # 结束录制后最多等它收尾多少秒
    LIVE_STALL = 60         # 直播这么久没有新数据：当成断了，把录到的存好（连接没断时 ffmpeg 会一直等下去）
    SAY, STALL = 5, 60      # 剪一段：这么久没有新数据就在卡片上说一声 / 不等了，报错
    HOLES = 3               # 剪一段最多缺几片，不到半分钟的按 10 秒一片算：再多的多半是地址过期了，算失败，重新解析再来
    REDO = 180              # 断了一下、只缺一两片：已经下了这么多秒的就不从头再来了，说一声

    def __init__(self, fd, tmp, info):
        self.fd, self.tmp, self.info = fd, tmp, info
        self.live = bool(info.get('is_live'))
        self.start, end = info.get('section_start') or 0, info.get('section_end')
        self.length = end - self.start if end else 0
        self.most = min(self.HOLES, max(1, int(self.length // 10))) if self.length else self.HOLES
        # fresh：上次有新数据的时间；moved：上次真的往前走了一点的时间；seen：上次来看的时间
        self.began = self.fresh = self.moved = self.seen = time.monotonic()
        self.size, self.pos, self.mark = 0, 0.0, 0.0    # 写了多少字节、下到第几秒、moved 那时候的第几秒
        self.last = 0.0                                 # 最后一次报的第几秒：画面、声音分开的，写完时报的是长的那一路
        self.recent = collections.deque(maxlen=20)      # 最近 5 秒的 (时间, 字节, 第几秒)，算速度用
        self.errors, self.codes = collections.deque(maxlen=12), set()       # codes：服务器回过哪些错误码
        self.over = self.told = self.endless = False    # endless：服务器没说有多长
        self.deadline = 0
        self.first = 0.0                                # 从开始到头一次有数据用了多久
        dur = info.get('duration')
        self.want = max(0, min(end, dur or end) - self.start) if end else 0     # 该剪出多少秒：选到结尾以后的，最多到结尾
        self.lost, self.holes = '', []                  # 读网络出过错、少了一截；跳过了哪几片。这两种 ffmpeg 都照样当成做完了
        self.torn = []                                  # 还没出数据，有一片没给完就断了：可能是打开时读的那片（用不着），也可能是要剪的第一片
        self.inside, self.shift = False, []             # HLS 的 fMP4 分片：跳到要剪的地方了；断在半路，往后的全读错位了，不只少这一片
        self.unsought, self.refused = set(), 0          # 哪几路找不到要剪的地方；服务器说可以从中间读、给的却是开头，有几次了
        state = fd.params.get('vd_frag')
        self.cut = state.cut if state else {}           # 前几次剪成什么样，见 fragfix.FragState
        if state:                                       # 每次都从头下：这一路以前缺的不算了（重来时临时文件夹会换）。剪一段是几路一起剪的
            name = os.path.basename(tmp)
            state.missing = {k: why for k, why in state.missing.items() if os.path.basename(k[0]) != name and not (self.start or end)}
        self.tail = {}                                  # DASH 每一路最后要不到的那一片，见 read_errors
        self.pieces = any(re.search('m3u8|dash', f.get('protocol') or '') for f in info.get('requested_formats') or [info])

    def read(self, pipe):
        try:
            for key, value in progress_fields(pipe):
                if key in ('total_size', 'out_time_us') and value.isdigit():        # 刚开始时是 N/A 或者负数
                    if key == 'total_size':
                        if int(value) > self.size:
                            self.size = int(value)
                            self.fresh = self.moved = time.monotonic()
                            self.first = self.first or self.fresh - self.began
                        continue
                    self.last = int(value) / 1e6
                    if self.last > self.pos:                # 写文件是攒够 256 KB 才写一次，只有声音的要看时间
                        self.pos, self.fresh = self.last, time.monotonic()
                        if self.pos - self.mark >= 0.5:     # 一秒只给一两 KB 的，十几秒才多一帧：不算往前走
                            self.mark, self.moved = self.pos, self.fresh
        except (OSError, ValueError):       # 已经关掉了
            pass

    def read_errors(self, pipe):
        try:
            for line in pipe:
                if text := line.decode('utf-8', 'replace').strip():
                    self.errors.append(text)
                    if (m := _HTTP_RE.search(text)) and m[1].isdigit():
                        self.codes.add(m[1])
                    if _NO_LENGTH in text:
                        self.endless = True
                    elif 'Error during demuxing' in text:
                        self.lost = '' if self.endless and 'I/O error' in text else text
                    elif 'Error when loading first fragment' in text:
                        # DASH 的片是按编号算出来的，剪到结尾时 ffmpeg 会多要一片（404），跟着报读取出错；真的缺最后一片也是这样。剪完看够不够长再说
                        who = text.split('/')[0]
                        self.tail.update({who: x for x in self.holes if x.startswith(who)})
                    elif 'could not seek to position' in text and '/flv ' not in text:         # FLV 会从头读到要剪的地方，剪得出来
                        self.unsought.add(text.split('/')[0])
                    elif 'Unexpected offset' in text and text.endswith('got 0'):
                        self.refused += 1
                    elif 'duplicated MOOV' in text:         # fMP4 分片换了地方，开头又读了一遍：打开时用的那几片已经读完了
                        self.inside = True
                    elif self.pieces and _HOLE_RE.search(text) and not (self.start and _OPENING_RE.match(text)):
                        if self.start and 'prematurely' in text and not self.size and not self.inside:
                            self.torn.append(text)
                        else:
                            self.holes.append(text)
                            if 'prematurely' in text and ' at 0,' not in text and (self.inside or not self.start):
                                self.shift.append(text)
                    elif 'Packet corrupt' in text:          # TS、DASH 会说哪里坏了，只少断的那一片
                        self.shift = []
                    elif self.torn and 'corrupt input packet' in text:      # 真的开始剪以后才说这句：断的就是要剪的那一片
                        self.holes += self.torn
                        self.torn = []
                    elif 'Will reconnect at' in text:       # 断的是另一条直链（声音），会从断的地方接着要，不缺
                        who = text.split(']')[0]
                        self.holes, self.torn, self.shift = ([x for x in xs if x.split(']')[0] != who] for xs in (self.holes, self.torn, self.shift))
        except (OSError, ValueError):
            pass

    def check(self, proc):
        """每 0.25 秒一次：该停就停，有进度就报"""
        from yt_dlp.utils import DownloadCancelled, DownloadError
        params, now = self.fd.params, time.monotonic()
        if now - self.seen > 5:
            self.fresh = self.moved = now           # 电脑睡了一觉，从醒来重新算
        self.seen = now
        if self.deadline:
            if now > self.deadline:
                subprocess.Popen.kill(proc)
        elif self.live and (self.size and now - self.fresh > self.LIVE_STALL or params.get('vd_finish') and params['vd_finish']()):
            self.deadline = now + self.END_WAIT
            try:
                proc.stdin.write(b'q')
                proc.stdin.flush()
            except OSError:
                pass
        elif params['vd_should_stop']():
            raise DownloadCancelled('cancelled')
        elif not self.live:
            # 还没开始出数据：长视频在慢的网络上光读目录就要一两分钟；服务器不让从中间读的，要从头读到这一段，更久。
            # 直链真的不给数据了 ffmpeg 自己会停（input_args），HLS、DASH 不会
            waits = self.cut.get('waits', 1)        # 一直没有数据，也可能是网太慢、一片又太大：下一次多等一倍
            if now - self.moved > (max(self.STALL, 1.5 * self.first) if self.pos else 5 * self.STALL * waits if self.pieces else float('inf')):
                if not self.pos:
                    self.cut['waits'] = waits + 1
                raise DownloadError('unable to download video data: The read operation timed out')
            if self.length and self.refused > 3 and not self.pos:       # 隔 0、1、3 秒再要都是从头给：ffmpeg 会一直这样重连下去
                raise DownloadError(_NOTHING)
            if self.length and (self.inside and self.shift or self.again() or self.missed() > self.most):       # 不用等整段下完
                raise self.cut_short(0)
            # 网慢、一片又大的，平常就隔很久才有一次数据，不能说没有反应
            quiet = now - self.fresh > (max(self.SAY, 1.5 * self.first) if self.pos else 6 * self.SAY)
            if quiet and not self.told and params.get('vd_on_stall'):
                params['vd_on_stall'](*(() if self.pos else ('还没读到要剪的地方：网络很慢，或者没有反应',)))
            self.told = quiet
        if self.size:
            self.report(now)

    def report(self, now):
        self.recent.append((now, self.size, self.pos))
        t0, size0, pos0 = self.recent[0]
        gone = now - t0
        d = {'status': 'downloading', 'filename': self.fd.undo_temp_name(self.tmp), 'tmpfilename': self.tmp,
             'downloaded_bytes': self.size, 'elapsed': now - self.began, 'speed': (self.size - size0) / gone if gone > 0 else None,
             'eta': None}
        if self.live:
            d['vd_seconds'] = self.pos
        elif self.length and self.pos > 0:
            pos = min(self.pos, self.length)
            d['total_bytes_estimate'] = int(self.size * self.length / pos)
            if gone > 0 and self.pos > pos0:
                d['eta'] = int((self.length - pos) * gone / (self.pos - pos0))
        self.fd._hook_progress(d, self.info)

    def shortest(self):
        """画面、声音分开的，短的那一路剪到第几秒。有一路什么都没有的算 0.5 秒"""
        parts = self.info.get('requested_formats') or []
        if len(parts) < 2:
            return self.last
        try:
            out = subprocess.run([ffmpeg_executable('ffprobe'), '-v', 'error', '-show_entries', 'stream=start_time,duration', '-of', 'csv=p=0', self.tmp],
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, creationflags=_NO_WINDOW).stdout
            ends = [sum(map(float, x.split(',')[:2])) for x in out.split()]
        except (OSError, ValueError, subprocess.SubprocessError):       # 量不出来的（MKV 里没有写）照旧
            ends = []
        return 0.5 if 0 < len(ends) < len(parts) else min([self.last, *ends])

    def missed(self):
        """缺了几片。画面、声音是两路，打开一次、开始剪又一次：同一片会说好几遍，各数各的，取多的那个"""
        by = collections.Counter(m[0] if (m := re.match(r'\[in#\d+', x)) else '' for x in self.holes)
        return max(by.values(), default=0)

    def again(self):
        """有一片断了、没给完、没连上，又不是服务器说没有（4xx）：ffmpeg 不会回头补，从头再剪一次多半就全了。
        只再来一次，还是这样就照旧：缺得少的说一声，缺得多的报错。整个下载的（X 的 Space 回放）没有人会从头再来，缺多少都照样下完"""
        if (not self.length or not (self.torn or self.holes) or self.cut.get('again') or time.monotonic() - self.began > self.REDO
                or _DENIED_RE.search('\n'.join(self.errors))):
            return False
        self.cut['again'] = True
        return True

    def short(self):
        """剪出来的比要的短了一大截：服务器没说有多长、半路断开的，ffmpeg 当成到头了；HLS 有一片没给完，后面的也可能跟着没了。
        也要从头再剪；两次都到同一个地方，就是服务器上只有这么多"""
        was, self.cut['short'] = self.cut.get('short', 0), 0
        if self.want < 1 or self.pos and self.want - self.last <= max(5, self.want / 20) + 6 * self.missed():     # 最后一项：缺的正好是最后几片
            return False
        self.cut['short'] = self.last
        return not self.pos or not was or abs(was - self.last) > 1

    def cut_short(self, code):
        from yt_dlp.utils import DownloadError
        why = self.why(code)
        if not why.startswith('HTTP Error 4'):
            why = f'section cut short: {self.lost or why} ({self.last:.1f} of {self.want:.1f} s)'
        return DownloadError(f'unable to download video data: {why}')

    def why(self, code):
        text = '\n'.join(self.errors)
        http = _HTTP_RE.search(text)
        if http:
            return f'HTTP Error {http.group(1)}: {http.group(2).strip()}'
        return (self.errors[-1] if self.errors else '') or f'ffmpeg exited with code {code}'


def install():
    """给 yt-dlp 的 ffmpeg 下载器打补丁（整个程序只打一次）"""
    from . import extractors
    extractors.install_once('ffmpeg', _install)


def _install():
    from yt_dlp.downloader import external
    from yt_dlp.utils import DownloadCancelled, DownloadError
    FFmpegFD = external.FFmpegFD
    if getattr(FFmpegFD, '_vd_ffdl', False):
        return
    call, Base = FFmpegFD._call_downloader, external.Popen

    class Popen(Base):
        def __init__(self, args, *rest, **kw):
            self._vd_job = job = getattr(_now, 'job', None)
            if job is not None:
                level = 'error' if job.live else 'warning'      # 缺了哪一片、服务器回了 403 都是按警告说的
                args = [level if a == 'quiet' and args[i - 1] == '-loglevel' else a for i, a in enumerate(args)]
                args[1:1] = _PROGRESS
                kw.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            super().__init__(args, *rest, **kw)
            if job is not None:
                self._vd_readers = start_readers((job.read, self.stdout), (job.read_errors, self.stderr))

        def wait(self, timeout=None):
            job = self._vd_job
            if job is None or job.over or timeout is not None:
                return super().wait(timeout)
            job.over = True             # 后面再等它（结束进程、with 收尾）就照原来的
            code = wait_with_poll(super().wait, 0.25, lambda: job.check(self))
            for t in self._vd_readers:
                t.join(2)
            if job.live and job.size:
                return 0                # 直播：不管是点了结束、对方下播还是断开，录到的都留着
            if job.deadline:
                raise DownloadCancelled('cancelled')        # 还没录到东西就点了结束
            if code:
                if not job.live and not job.cut.get('crashed') and any('Assertion' in x for x in job.errors):
                    job.cut['crashed'] = True
                    raise DownloadError(f'unable to download video data: section cut short: ffmpeg crashed ({code})')
                if job.length and (job.torn or job.holes):          # 一片断在声音一帧的中间，ffmpeg 认不出后面的，自己退出了
                    raise job.cut_short(code)
                raise DownloadError(f'unable to download video data: {job.why(code)}')
            if job.live:
                return code
            if job.lost.split('/')[0] in job.tail:
                job.lost = ''
                if job.pos >= job.want - 1:         # 该有的都有了，只是最后多要了一片
                    for x in set(job.holes) & set(job.tail.values()):
                        job.holes.remove(x)
            if job.torn or job.holes or job.endless:        # 出过毛病的才量，平时不用
                job.last = job.shortest()
            elif job.want >= 1 and not job.lost and (not job.pos or job.start and len(job.unsought) >= len(job.info.get('requested_formats') or [0])):
                raise DownloadError(_NOTHING)       # 再来几遍也一样
            if job.length or job.last < 0.9 * (job.info.get('duration') or 0):      # 整个下载的：往后真的少了一大截才算
                job.lost = job.lost or ''.join(job.shift[:1])
            if job.lost or job.length and job.missed() > job.most or job.holes and not job.pos or job.again() or job.short():
                raise job.cut_short(code)
            state = job.fd.params.get('vd_frag')
            if job.holes and state:         # 下完以后在卡片上说一声
                gone = job.codes and job.codes <= {'404', '410'}            # 服务器说没有的才算没有，别的过会儿再下可能就全了
                state.missing.update({(job.tmp, n): 'gone' if gone and 'prematurely' not in x else 'bad' for n, x in enumerate(job.holes[:job.missed()], 2)})
            elif job.torn and state and not job.inside:
                state.cut['torn'] = True    # 又断了一次，断的是不是要剪的，ffmpeg 没说
            return code

    def _call_downloader(self, tmpfilename, info_dict):
        if not (self.params or {}).get('vd_should_stop'):
            return call(self, tmpfilename, info_dict)
        _now.job = _Job(self, tmpfilename, info_dict)
        try:
            return call(self, tmpfilename, info_dict)
        finally:
            _now.job = None

    external.Popen = Popen
    FFmpegFD._call_downloader = _call_downloader
    FFmpegFD._vd_ffdl = True
