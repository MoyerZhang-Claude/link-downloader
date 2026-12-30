"""安卓解析结果。每次解析独立存放，最后一个使用者归还才失效。"""
import functools
import itertools
import json
import threading

_users = {}
_pending = threading.local()
_serial = itertools.count(1)
_infos = {}          # key -> (info, options)
_cols = {}           # key -> 所属合集/播放列表（见 app/collection.py）
_lock = threading.Lock()


def remember(video=None, col=None):
    """初始一份由解析调用持有，Kotlin 接收完（包括丢弃的卡片）在 finally 归还。"""
    if video and col:
        from app.details import file_episode
        info, options = video
        if episode := file_episode(info, col):
            video = (dict(info, vd_episode=episode), options)
    with _lock:
        key = f'parse:{next(_serial)}'
        _users[key] = 1
        if video:
            _infos[key] = video
        if col:
            _cols[key] = col
    if getattr(_pending, 'keys', None) is not None:
        _pending.keys.append(key)
    return key


def retain_result(key):
    with _lock:
        if key not in _users:
            return False
        _users[key] += 1
        return True


def release_result(key):
    with _lock:
        if key not in _users:
            return
        _users[key] -= 1
        if not _users[key]:
            del _users[key]
            _infos.pop(key, None)
            _cols.pop(key, None)


def publishing(func):
    """同一链接可能解析出多张卡片。中途出错、JSON 没交出去时由 Python 归还。"""
    @functools.wraps(func)
    def run(*args, **kwargs):
        previous = getattr(_pending, 'keys', None)
        _pending.keys = []
        try:
            return func(*args, **kwargs)
        except BaseException:
            for key in _pending.keys:
                release_result(key)
            raise
        finally:
            _pending.keys = previous
    return run


def file_info(info):
    """保存时取原解析里的命名信息。旧卡片、重启续传和只下一段也走这里，任务快照不必再存一份。"""
    from app.details import file_episode, publication_date
    work = str(info.get('id') or '')
    return {'author': info.get('uploader') or info.get('channel') or info.get('creator') or '',
            'workId': work if '://' not in work else '', 'published': publication_date(info),
            'episode': file_episode(info)}


def _choice(opt):
    """只认音视频流和存法，不依赖清晰度列表的顺序、显示文字、临时网址或预估大小。"""
    return json.dumps([opt.kind, opt.format, [fid for fid, _ in opt.streams], opt.convert, opt.limit])


def selection(key, choice):
    with _lock:
        info, options = _infos.get(key, (None, ()))
    # 整数只供旧的 Python 调用方使用，限本次解析的列表。
    index = choice if isinstance(choice, int) else next((i for i, o in enumerate(options) if _choice(o) == choice), -1)
    return (info, options, index) if 0 <= index < len(options) else (None, (), -1)


def collection(key):
    with _lock:
        return _cols.get(key)


def video(key):
    with _lock:
        return _infos.get(key, (None, None))


def refresh(key, new, options):
    with _lock:
        if key not in _infos:
            return False
        _infos[key] = (new, options)
        return True
