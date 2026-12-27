"""抖音作品的完整清晰度，两端共用。

分享页只给一个播放入口，多数最高 1080p。再高的（2K、4K）只写在作品网页自己请求到的详情里，不登录也给：
在后台打开作品的网页（电脑上是浏览器，手机上是系统的网页组件），看它请求到的那一份，挑出更高的。不拼请求、不算签名。
碰到人机验证，或者连着两次没拿到，半小时里不再打开，照旧只列分享页给的。"""
import json
import logging
import threading
import time
from urllib.parse import parse_qs, urlparse

from . import douyin_comments, douyin_posts

log = logging.getLogger(__name__)
_DETAIL = '/aweme/v1/web/aweme/detail/'
_REST, _KEEP = 1800, 3600
_lock = threading.Lock()        # 一次只开一个网页
_seen = {}                      # {作品编号: (什么时候记下的, 长几秒, 各档)}：重试、刷新下载地址时不用再打开
_fails, _again = 0, 0.0


def _gears(video):
    """详情里的各档 → [{…}]，从低到高。只要能直接用的：dash 那一份没有声音，H.266 还没有播放器能放。
    同样大小、帧率、编码的有好几档，留码率最高的"""
    best = {}
    for g in video.get('bit_rate') or []:
        addr = g.get('play_addr') or {}
        w, h, size, fps, rate = (int(x or 0) for x in (addr.get('width'), addr.get('height'), addr.get('data_size'), g.get('FPS'), g.get('bit_rate')))
        codec = {0: 'h264', 1: 'h265'}.get(g.get('is_bytevc1') or g.get('is_h265') or 0)
        # 带签名的播放入口每次转到新的地址，放前面；直接的地址三个多小时就过期
        urls = sorted((u for u in addr.get('url_list') or [] if urlparse(u).scheme == 'https'), key=lambda u: '/aweme/v1/play/' not in u)
        if g.get('format') != 'mp4' or not (codec and w and h and size and urls):
            continue
        side, high, hdr = min(w, h), fps > 32, bool(g.get('HDR_type') or g.get('HDR_bit'))
        key = side, high, codec == 'h265', hdr
        if rate > best.get(key, {'rate': 0})['rate']:
            best[key] = {'format_id': f'{side}p{fps if high else ""}-{codec}{"-hdr" if hdr else ""}', 'width': w, 'height': h, 'vcodec': codec,
                         'fps': fps or None, 'filesize': size, 'rate': rate, 'dynamic_range': 'HDR10' if hdr else 'SDR', 'urls': urls}
    return [best[k] for k in sorted(best)]


def _look(aweme_id):
    """打开作品的网页，等它请求到这个作品的详情 → (长几秒, 各档)。网页不给，返回 None"""
    tab = douyin_comments.open_tab('https://www.douyin.com/video/' + aweme_id, (), (_DETAIL,))
    try:
        left = 15 if douyin_posts.phone is None else 20
        while left > 0:
            start = time.monotonic()
            got = tab.next(0.5)
            if got and got[2] is not None and parse_qs(urlparse(got[0]).query).get('aweme_id', [aweme_id]) == [aweme_id]:
                try:
                    data = json.loads(got[2])
                    item = data['aweme_detail']
                except (ValueError, KeyError, TypeError):       # 空白、只有一句报错：再等也没有
                    return None
                if not item:                    # 说了这个作品为什么不给看：不是网页不给了
                    return (0, []) if data.get('filter_detail') else None
                video = item.get('video') or {}
                if str(item.get('aweme_id')) == aweme_id:
                    locked = any(video.get(k) for k in ('is_drm_source', 'is_drm', 'is_encrypted', 'drm_type'))
                    return (video.get('duration') or 0) / 1000, [] if locked else _gears(video)
            elif not got and tab.readPosts('', douyin_comments.CAPTCHA):
                raise douyin_comments.Blocked('verify')
            left -= min(time.monotonic() - start, 4)    # 手机切到后台，网页和这里会一起停住：停住的那段不算
    finally:
        tab.closePosts('')


def rest():
    """要人机验证了：半小时里不再打开网页"""
    global _fails, _again
    _fails, _again = 0, time.monotonic() + _REST


def higher(aweme_id, seconds, above, want=()):
    """比短边 above 更清楚的各档，还有 want 里的那几档，从低到高。这个作品的网页没有打开、没有给，都是空的"""
    global _fails
    from .extractors import _douyin_pace
    with _lock:
        row = _seen.get(aweme_id)
        if not row or time.time() - row[0] > _KEEP:
            if time.monotonic() < _again:
                return []
            try:
                _douyin_pace.wait()
                got = _look(aweme_id)
                _fails = 0 if got else _fails + 1
            except douyin_comments.Blocked:
                got, _fails = None, 2
            except Exception as e:  # noqa: BLE001 - 浏览器用不了、打开不了：照旧列分享页给的
                log.info('后台打开抖音作品的网页失败：%s', type(e).__name__)
                got, _fails = None, _fails + 1
            if _fails >= 2:
                rest()
            if not got:
                return []
            while len(_seen) >= 200:
                _seen.pop(next(iter(_seen)))
            row = _seen[aweme_id] = time.time(), *got
    _at, length, gears = row
    return [g for g in gears if min(g['width'], g['height']) > above or g['format_id'] in want] if abs(length - seconds) <= 1 else []
