"""片段读取。"""
import itertools
import json
import os
import threading
import parse_results as results
from parse_results import _choice


# ---------------------------------------------------------------- 只下载其中一段（2-2，Kotlin 那边见 Clip.kt）

_clips = {}             # 正在按需读取的网上文件：编号 → clip.RangeReader
_clip_no = itertools.count(1)       # 编号不重复用：几个任务可能同时在准备


def clip_prepare(key, index, start, end, out_dir, callback):
    """只下载 [start, end) 秒这一段的准备工作。

    返回 {title, tag, index, ext, note, streams}，streams 每条流一项（视频在前）：
      {kind, id, size}      单个文件的直链：Kotlin 用 clip_read 要哪一块读哪一块
      {kind, path, offset}  HLS / DASH：只下了用得到的分片，文件开头是整个视频的第 offset 秒
      kind：video / audio / both（音视频在一个文件里）
    或 {error, cancelled?, whole}；whole = 这个视频没法只下一段，要下完整个再剪
    """
    core = bridge._core
    from app import clip, fastdl
    callback = bridge._SafeCallback(callback)
    start, end = float(start), float(end)
    info, options, index = results.selection(key, index)
    if not info:
        return json.dumps({'error': '所选格式已失效，请重新解析'}, ensure_ascii=False)
    opt = options[index]
    os.makedirs(out_dir, exist_ok=True)
    kinds = ('video', 'audio') if len(opt.streams) == 2 else ('audio' if opt.kind == 'audio' else 'both',)
    frag = core.fragfix.FragState()
    for attempt in (0, 1):
        frag.next_round()
        fmts = {f.get('format_id'): f for f in info.get('formats') or []}
        streams, ids = [], []
        try:
            for (fid, _est), kind in zip(opt.streams, kinds):
                f = fmts.get(fid) or {}
                if bridge._is_direct(f):
                    r = bridge._clip_reader(key, opt, info, f, callback)
                    n = next(_clip_no)
                    _clips[n] = r
                    ids.append(n)
                    streams.append({'kind': kind, 'id': n, 'size': r.total})
                else:
                    path, offset = _clip_fragments(info, f, fid, start, end, out_dir, callback, frag)
                    streams.append({'kind': kind, 'path': path, 'offset': offset})
        except Exception as e:  # noqa: BLE001
            for n in ids:
                _clips.pop(n, None)
            if isinstance(e, (bridge._Cancelled, fastdl.Cancelled)) or callback.is_cancelled():
                return json.dumps({'error': '已取消', 'cancelled': True}, ensure_ascii=False)
            new = bridge._refresh_info(key, opt, callback) if attempt == 0 and bridge._EXPIRED_RE.search(str(e)) else None
            if callback.is_cancelled():
                return json.dumps({'error': '已取消', 'cancelled': True}, ensure_ascii=False)
            if new is None:
                return _clip_failed(e, info)
            info = new          # 下载地址过期：重新解析，用新地址再来
            continue
        f = fmts.get(opt.streams[0][0]) or {}
        ext = bridge._merged_ext(info, opt) if len(opt.streams) == 2 else \
            f.get('ext') if f.get('ext') in ('webm', 'mp3') else 'm4a' if opt.kind == 'audio' else 'mp4'
        return json.dumps({'title': info.get('title') or info.get('id'), 'index': index, 'choice': _choice(opt), 'ext': ext,
                           'tag': f'{opt.tag}] [片段 {clip.label((start, end))}', 'note': frag.note(end - start),
                           'streams': streams, 'cover': bool(bridge._cover_url(info))}, ensure_ascii=False)


class _NoClip(Exception):
    """没法只下载一段（直播回放没有分片时长、分片列表看不懂…）"""


def _clip_failed(e, info):
    """whole：服务器不让只读一段（或者看不懂分片列表），下整个再剪还有希望。
    断网、超时不算：这时改成下整个视频，网一恢复就白白多用流量——报错，用户点「重试」接着下"""
    from app import fastdl
    whole = isinstance(e, (fastdl.RangeUnsupported, _NoClip)) or fastdl._http_code(e) is not None
    return json.dumps({'error': bridge._core.friendly_error(e, info.get('webpage_url'))[0], 'whole': whole}, ensure_ascii=False)


_clip_renew_lock = threading.Lock()


def _clip_reader(key, opt, info, f, callback):
    from app import clip, fastdl
    core = bridge._core

    class Pace(fastdl.Pace):
        def heard(self, now):
            if self._told:
                callback.on_retry('')       # 又有数据了就收回那句话，不然网慢时要等这一块（1 MB）收齐才消失
            super().heard(now)
    # 服务器不回应时，点取消、不要了（closed）都马上停，不等它超时。连接慢得离谱、不给数据：和平常下载一样另开一条接着要
    ydl = core.new_ydl(dict(core.base_options(bridge._settings(), core._Logger()), vd_cancel_http=lambda: r.closed or callback.is_cancelled(),
                            vd_pace=Pace(), vd_on_stall=lambda: callback.on_retry('网络没有反应，正在重新连接')))

    def urls(x):
        return (x.get('url_candidates') or [x['url']]) if x else []

    def renew():
        """读到一半地址过期（暂停了很久）：重新解析。画面和声音分开时两条流一起过期，后来的直接用先解析好的"""
        with _clip_renew_lock:
            now = results.video(key)[0]
            if now is info:
                now = bridge._refresh_info(key, opt, callback)
            return urls(next((x for x in (now or {}).get('formats') or [] if x.get('format_id') == f['format_id']), None))

    def on_retry(e, n, total):
        callback.on_retry(f'{core.retry_reason(str(e))}，正在重试（{n}/{total}）')

    r = clip.RangeReader(urls(f), bridge._headers(info, f), core.ydl_opener(ydl), renew, on_retry, callback.is_cancelled)
    r.info = info
    r.open()
    return r


def _clip_fragments(info, f, fid, start, end, out_dir, callback, frag):
    """HLS / DASH：只下载用得到的分片。返回 (文件, 文件开头是整个视频的第几秒)"""
    from app import clip
    from yt_dlp.networking import Request
    core = bridge._core
    f = dict(f)
    if f.get('fragments'):
        cut = clip.trim_fragments(f['fragments'], start, end)
        if cut:
            f['fragments'] = cut[0]
    elif (f.get('protocol') or '').startswith('m3u8'):
        with core.new_ydl(dict(core.base_options(bridge._settings(), core._Logger()), vd_cancel_http=callback.is_cancelled)) as ydl:
            resp = ydl.urlopen(Request(f['url'], headers=bridge._headers(info, f)))
            cut = clip.trim_m3u8(resp.read().decode('utf-8', 'ignore'), start, end)
            if cut:
                f.update(url=resp.url, hls_media_playlist_data=cut[0], protocol='m3u8_native')
    else:
        cut = None
    if not cut:
        raise _NoClip('这个视频没法只下载一段')
    one = bridge._core.QualityOption('', '', fid, 'video', streams=[(fid, 0)])
    files, _ = bridge._download_option({**info, 'formats': [f]}, one, out_dir, callback, frag)
    exact = clip.mp4_start(files[0])         # 播放列表里的时长是约数：文件里写着准确时间时用准确的
    return files[0], exact if exact is not None and abs(exact - cut[1]) < 3 else cut[1]


def clip_read(n, start, end):
    """Kotlin 要网上文件的 [start, end) 这一块"""
    return _clips[int(n)].read(int(start), int(end))


def clip_error(n):
    """clip_read 出的错：{error, whole}（和 clip_prepare 一样）。没出错返回空字符串"""
    r = _clips.get(int(n))
    return _clip_failed(r.error, r.info) if r and r.error else ''


def clip_close(n):
    """不要了：正在读的、等着重试的马上停下"""
    r = _clips.pop(int(n), None)
    if r:
        r.closed = True


# 定义完成后再取共享入口，单独导入本模块也不会拿到一半的定义。
import android_bridge as bridge  # noqa: E402
