"""合并、转换时干到哪了、还要多久（电脑版；手机版的同一套在 Format.kt 的 EtaMeter 和 Ffmpeg.kt 里）。

合并音视频、修复封装、转音频格式这些都是 yt-dlp 的后处理器去跑 ffmpeg：它跑完才回来，中间界面上只有一句
「合并音视频…」和来回走的进度条。几小时的合集要等好几分钟，用户不知道是卡住了还是快好了。

办法：给 ffmpeg 加 -progress，它每半秒往一个小文件里添一段（写到片子的第几秒、写了多少字节）；
另开一个线程读这个文件的结尾，报给任务。ffmpeg 的命令和输出都不动。

出错时 yt-dlp 只报 ffmpeg 说的最后一行，常常是没有用的「Conversion failed!」：把前面几行写进日志，认得的原因补在报错后面。
"""
import functools
import inspect
import os
import re
import subprocess
import tempfile
import threading
import time

from . import VERSION_PATTERN

# MP4 写完以后还要把索引挪到文件开头（faststart，整个文件再过一遍），这一步 ffmpeg 不报进度。大约占整个过程这么多
TAIL = 0.2
# 只换封装、不重新编码的后处理器：不知道片子多长时，可以拿「写出来的大小 / 原文件的大小」当进度
COPY = {'Merger', 'FixupM3u8', 'FixupM4a', 'FixupDuplicateMoov', 'FixupStretched', 'FixupTimestamp', 'VideoRemuxer'}
_FASTSTART = ('.mp4', '.m4a', '.mov', '.m4v')
_now = threading.local()        # 本线程正在做的版本检测、后处理进程
_PROBE_TIMEOUT = 5
_REPAIR = '请用完整安装包修复，免安装版请重新解压整个压缩包'
_STARTUP_ERRORS = {
    0xc0000135: 'ffmpeg 依赖的组件缺失或版本不匹配，' + _REPAIR,
    0xc0000139: 'ffmpeg 依赖的组件缺失或版本不匹配，' + _REPAIR,
    0xc000007b: 'ffmpeg 依赖的组件缺失或版本不匹配，' + _REPAIR,
    0xc000001d: '当前处理器可能不支持这一版 ffmpeg，请反馈错误详情',
}


class Unavailable(Exception):
    """启动合并工具失败。保留相对路径和系统错误码，不记用户的绝对路径。"""

    def __init__(self, exe, message, code):
        super().__init__(message)
        folder = os.path.basename(os.path.dirname(os.path.dirname(exe)))
        name = os.path.join('ffmpeg', os.path.basename(exe))
        if re.fullmatch('_internal-' + VERSION_PATTERN, folder):
            name = os.path.join(folder, name)
        self.detail = f'{name} · {code}'


def _start_error(exe, exc):
    if isinstance(exc, subprocess.TimeoutExpired):
        return Unavailable(exe, 'ffmpeg 启动超时，请稍后重试', '启动超时')
    win = getattr(exc, 'winerror', None)
    if win in (2, 3) or isinstance(exc, FileNotFoundError):
        message = '找不到随软件安装的 ffmpeg，' + _REPAIR
    elif win in (32, 33):
        message = 'ffmpeg 正被其他程序占用，请稍后重试'
    elif win in (5, 225, 226, 1260) or isinstance(exc, PermissionError):
        message = '系统拒绝启动 ffmpeg，请查看安全软件的拦截记录和执行权限后重试'
    elif win in (193, 216):
        message = 'ffmpeg 文件损坏或与系统不兼容，' + _REPAIR
    else:
        message = 'ffmpeg 无法启动，请查看错误详情'
    return Unavailable(exe, message, f'WinError {win}' if win else f'Errno {exc.errno}')


def _exit_error(exe, code):
    code &= 0xffffffff
    message = _STARTUP_ERRORS.get(code, 'ffmpeg 启动失败，请查看错误详情' if code else 'ffmpeg 已能启动，请点重试')
    return Unavailable(exe, message, f'退出码 0x{code:08X}')


def _diagnose(exe):
    """内核未返回检测结果（例如文件不存在、没有调用探测函数）时再核对一次。"""
    try:
        r = subprocess.run([exe, '-bsfs'], input=b'', stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=_PROBE_TIMEOUT, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _start_error(exe, exc)
    return _exit_error(exe, r.returncode)


def _probe_output(exe, stopped):
    """检测子进程也可能卡在启动阶段。超时或取消时回收它，版本和功能仍交给内核解析。"""
    from yt_dlp.utils import DownloadCancelled
    try:
        with subprocess.Popen([exe, '-bsfs'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
            end = time.monotonic() + _PROBE_TIMEOUT
            try:
                while True:
                    if stopped and stopped():
                        raise DownloadCancelled()
                    try:
                        output, _ = proc.communicate(timeout=min(0.2, max(0, end - time.monotonic())))
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= end:
                            raise
            finally:
                if proc.returncode is None:
                    proc.kill()
                    proc.communicate()
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _start_error(exe, exc) from None
    if proc.returncode:
        raise _exit_error(exe, proc.returncode)
    return output.decode('utf-8', 'replace')


def _bundled_exe():
    from .config import bundled_ffmpeg_dir, exe_name
    return os.path.join(bundled_ffmpeg_dir(), exe_name('ffmpeg'))


def _install_probe(module):
    read = getattr(module, '_get_exe_version_output', None)
    if not callable(read) or getattr(read, '_vd_probe', False):
        return
    try:
        if tuple(inspect.signature(read).parameters) != ('exe', 'args', 'ignore_return_code'):
            return
    except (TypeError, ValueError):
        return

    @functools.wraps(read)
    def bounded(*args, **kwargs):
        # 只接管自带的 ffmpeg 和已知参数。ffprobe、外部工具和内核的新调用方式照原样执行。
        if kwargs or len(args) != 2 or args[1] != ['-bsfs'] or args[0] != _bundled_exe():
            return read(*args, **kwargs)
        probe = getattr(_now, 'probe', None)
        if probe and args[0] == probe[0]:
            return _probe_output(*probe)
        try:
            return _probe_output(args[0], None)
        except Unavailable:
            return False        # 仅解析时保留内核的行为，单流照样可选。必要的合并在下载前单独重试。
    bounded._vd_probe = True
    module._get_exe_version_output = bounded


def prepare_merge(ydl, wait):
    """合并前重查失败过的 ffmpeg。只重试本地检测，网络请求和下载都还没开始。"""
    exe = _bundled_exe()
    if getattr(ydl, 'params', {}).get('ffmpeg_location') != exe:
        return
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
    from yt_dlp.utils import DownloadCancelled
    # 不能从共享字典删键，别的线程可能刚查过这个键，正要取值。只在新实例上跳过失败缓存，
    # 成功了才把它检测到的功能和版本按顺序交还。内核以后改了缓存结构就照常让它自己处理。
    versions = getattr(FFmpegPostProcessor, '_version_cache', None)
    features = getattr(FFmpegPostProcessor, '_features_cache', None)
    if not isinstance(versions, dict) or not isinstance(features, dict):
        return
    for retry in (False, True):
        if retry and wait(0.4):
            raise DownloadCancelled()
        if versions.get(exe) and os.path.isfile(exe):
            return
        fresh = FFmpegPostProcessor(ydl)
        fresh._version_cache, fresh._features_cache = {None: None}, {}
        _now.probe = exe, ydl.params.get('vd_should_stop')
        try:
            available = fresh.available
        except Unavailable:
            if retry:
                raise
            continue
        finally:
            _now.probe = None
        if available:
            if fresh._version_cache.get(exe):
                features[exe] = fresh._features_cache.get(exe, {})
                versions[exe] = fresh._version_cache[exe]
            return
    raise _diagnose(exe)


class Eta:
    """从第一次报进度那一刻起，看这段时间干了百分之几，照这个速度估剩下的（这种活速度很稳）。
    不从任务一开始算：前面等合并位置、启动 ffmpeg 要一两秒，算进去的话开头会估大好几倍。
    进度没动的时候（最后挪索引那一步）接着往下倒数。头半秒和头 1% 先不估：那时候一除，数字大得离谱。"""

    def __init__(self, now=time.monotonic):
        self._now = now
        self._t0 = self._end = None
        self._f0 = 0.0
        self.fraction = 0.0

    def update(self, f):
        """干到 f（0 到 1）了 → 还要几秒；还估不出来是 None"""
        t = self._now()
        if f > self.fraction:
            self.fraction = min(f, 1.0)
            if self._t0 is None:
                self._t0, self._f0 = t, self.fraction
            elif t - self._t0 >= 0.5 and self.fraction - self._f0 >= 0.01:
                self._end = t + (t - self._t0) * (1 - self.fraction) / (self.fraction - self._f0)
        if self._end is None:
            return None
        return max(1, int(-(-(self._end - t) // 1)))


def fraction(steps, seconds, size):
    """ffmpeg 进度文件的结尾 → 干到百分之几。优先按时间（转音频、只取声音时大小对不上）；不知道片子多长才按大小"""
    def last(key):
        found = re.findall(rf'(?m)^{key}=(\d+)\s*$', steps or '')
        return float(found[-1]) if found else None
    at, written = last('out_time_us'), last('total_size')
    if at is not None and seconds and seconds > 0:
        value = at / 1e6 / seconds
    elif written is not None and size and size > 0:
        value = written / size
    else:
        value = 0.0
    return min(max(value, 0.0), 1.0)


def left_text(sec):
    """「还要约 12 秒」「还要约 3 分 5 秒」里的那段时间"""
    sec = max(1, int(sec))
    if sec < 60:
        return f'{sec} 秒'
    if sec < 3600:
        return f'{sec // 60} 分' + (f' {sec % 60} 秒' if sec % 60 else '')
    return f'{sec // 3600} 小时' + (f' {sec // 60 % 60} 分' if sec // 60 % 60 else '')


def post_text(progress, left):
    """任务卡片上跟在「合并音视频」后面的进度：「 43% · 还要约 12 秒」。还不知道干到哪了是空的"""
    if not progress or progress <= 0:
        return ''
    return f' {min(int(progress * 100), 99)}%' + (f' · 还要约 {left_text(left)}' if left else '')


def _tail(path, size=600):
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - size))
            return f.read().decode('utf-8', 'replace')
    except OSError:
        return ''


# 说得清原因的几句话，电脑的问题排在文件的问题前面。只取这几个字：整行里有文件路径，标题里的字会让 core/errors.py 认错
_REASONS = ('No space left on device', 'Permission denied', 'Cannot allocate memory', 'File too large', 'Input/output error',
            'Invalid PNG signature', 'chunk too big', 'No JPEG data found', 'image data not found', 'Invalid data found')


def reason(output):
    """ffmpeg 输出的一大段话 → 真正的原因；认不出是空的"""
    return next((x for x in _REASONS if x in (output or '')), '')


def _keep_process(module):
    """yt-dlp 启动 ffmpeg 以后就一直等着，不把进程交出来：合并几个 GB 的视频要好几分钟，这期间点取消没有反应。"""
    base = getattr(module, 'Popen', None)
    if not isinstance(base, type) or hasattr(base, 'vd_kept'):
        return

    class Popen(base):
        vd_kept = True

        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            getattr(_now, 'procs', []).append(self)
    module.Popen = Popen


def install():
    """给 yt-dlp 跑 ffmpeg 的后处理器打补丁（整个程序只打一次）"""
    from . import extractors
    extractors.install_once('ffprog', _install)


def _install():
    from yt_dlp.postprocessor import ffmpeg
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor, FFmpegPostProcessorError
    from yt_dlp.utils import DownloadCancelled
    if getattr(FFmpegPostProcessor, '_vd_ffprog', False):
        return
    run = FFmpegPostProcessor.real_run_ffmpeg
    _install_probe(ffmpeg)
    _keep_process(ffmpeg)

    def real_run_ffmpeg(self, input_path_opts, output_path_opts, **kw):
        report, stopped = self.get_param('vd_post_progress'), self.get_param('vd_post_stop') or (lambda: False)
        inputs = [p for p, _ in input_path_opts if p]
        if not report or not inputs or self.basename != 'ffmpeg':
            return run(self, input_path_opts, output_path_opts, **kw)
        try:
            fd, steps = tempfile.mkstemp(prefix='vd_', suffix='.ffprog')
            os.close(fd)
        except OSError:
            return run(self, input_path_opts, output_path_opts, **kw)
        # -progress 是全局选项，放在第一个输入的选项里（排在它的 -i 前面）
        first, opts = next((i, o) for i, (p, o) in enumerate(input_path_opts) if p)
        patched = list(input_path_opts)
        patched[first] = (patched[first][0], ['-progress', self._ffmpeg_filename_argument(steps), *opts])
        size = 0
        for p in inputs:
            try:
                size += os.path.getsize(p)
            except OSError:
                pass
        tail = any(str(p).lower().endswith(_FASTSTART) for p, _ in output_path_opts if p)
        fresh = [p for p, _ in output_path_opts if p and not os.path.lexists(p)]
        done = threading.Event()
        _now.procs = procs = []

        def watch():
            while not done.wait(0.3):
                if stopped():
                    for proc in procs:
                        proc.kill()
                    continue
                try:
                    report({'pp': self.pp_key(), 'steps': _tail(steps), 'size': size, 'tail': tail})
                except Exception:  # noqa: BLE001  报进度出什么岔子都不能碍着 ffmpeg
                    return
        threading.Thread(target=watch, daemon=True, name='ffprog').start()
        said, debug = [], self.write_debug

        def listen(text, *args, **kwargs):          # 出错时，ffmpeg 说的话 yt-dlp 只交给它
            said.append(str(text))
            return debug(text, *args, **kwargs)
        self.write_debug = listen
        try:
            return run(self, patched, output_path_opts, **kw)
        except (FFmpegPostProcessorError, IndexError) as e:
            for p in fresh:             # 做到一半的放不了，也没有人认得它：留着的话，临时文件夹清不掉，重试还要从头下
                try:
                    os.remove(p)
                except OSError:
                    pass
            if stopped():
                raise DownloadCancelled() from None         # 是我们结束的它
            # 成功缓存还在，下载期间 DLL 可能已被隔离。进程甚至来不及写错误，内核取最后一行会抛 IndexError。
            code = procs[-1].returncode if procs else None
            if code is not None and code & 0xffffffff in _STARTUP_ERRORS:
                raise _exit_error(self.executable, code) from None
            if not isinstance(e, FFmpegPostProcessorError):
                raise
            output = said[-1] if said else ''
            self.to_screen('ffmpeg 出错了，最后说的是：\n' + '\n'.join([x.strip() for x in output.splitlines() if x.strip()][-12:]))
            why = reason(output)
            if why and why not in str(e):
                raise FFmpegPostProcessorError(f'{e}（{why}）') from None
            raise
        finally:
            del self.write_debug
            done.set()
            _now.procs = []
            try:
                os.remove(steps)
            except OSError:
                pass

    FFmpegPostProcessor.real_run_ffmpeg = real_run_ffmpeg
    FFmpegPostProcessor._vd_ffprog = True
