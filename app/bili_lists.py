"""B站 的作品列表：UP 主主页（视频 / 图文投稿 / 合集 / 系列 / 公开收藏夹）、收藏夹、稍后再看，以及「我的收藏夹」。

和界面无关（电脑版、安卓版共用）。用 bilibili 模块里保存的登录信息请求 B站 接口：登录了就能看到自己的私密收藏夹。

一个列表 = 一个「来源」source：{'key', 'kind', 'label', 'title', 'count', ...}；load(source) 返回
[{'url', 'id', 'title', 'duration', 'invalid'?}]。match(url) 认出链接是哪种列表，collection(m) 把它做成选集窗口用的
{'kind', 'title', 'current': -1, 'entries', 'sources', 'source'}（entries 是当前来源的，切换来源时再 load）。

接口（2026-12 实测）：
- UP 主名字 / 投稿数   /x/web-interface/card?mid=
- 投稿视频            /x/space/wbi/arc/search（WBI 签名，每页最多 50；仅首屏普通兼容错误试一次备用来源，遇限制即停）
- 图文投稿            /x/polymer/web-dynamic/v1/opus/feed/space（图文动态和专栏，按返回的 offset 继续）
- 合集和系列          /x/polymer/web-space/seasons_series_list → seasons_archives_list / /x/series/archives
- 收藏夹列表          /x/v3/fav/folder/created/list-all?up_mid=（别人的只返回公开的；attr 最低位 = 私密）
- 收藏夹内容          /x/v3/fav/resource/list（每页最多 20；type 2 = 视频；失效视频 attr != 0）
- 收藏的合集 / 收藏夹  /x/v3/fav/folder/collected/list（type 21 = 合集，11 = 别人的收藏夹）
- 稍后再看            /x/v2/history/toview（要登录）
"""
import hashlib
import re
import threading
import time
import urllib.parse

from . import bilibili, fastdl

API = 'https://api.bilibili.com'
MAX_ENTRIES = 1000          # 一个列表最多取多少个（和其它选集一样）
POST_KINDS = ('投稿视频', '图文投稿')

_MIXIN_TAB = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14,
              39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6,
              63, 57, 62, 11, 36, 20, 34, 44, 52]
# 投稿列表接口要的「浏览器指纹」参数（不带会报 -352 风控）：固定值即可
_DM = {'dm_img_list': '[]', 'dm_img_str': 'V2ViR0wgMS4wIChPcGVuR0wgRVMgMi4wIENocm9taXVtKQ',
       'dm_cover_img_str': 'QU5HTEUgKEludGVsLCBJbnRlbChSKSBVSEQgR3JhcGhpY3MgNjIwIERpcmVjdDNEMTEgdnNfNV8wIHBzXzVfMCwgRDN'
                           'EMTEpR29vZ2xlIEluYy4gKEludGVsKQ'}
_mixin = {'key': '', 'at': 0.0}
_lock = threading.Lock()


class ListError(Exception):
    def __init__(self, message, partial=None):
        super().__init__(message)
        self.partial = partial


class Restricted(ListError):
    """明确的站点限制，不能换入口尝试。"""


_ERRORS = {-101: '要先登录 B站（左下角头像菜单里扫码登录）', -352: 'B站暂时拦截了请求（风控），过一会儿再试',
           -412: 'B站暂时限制了访问（请求太频繁），过一会儿再试', -404: '列表不存在或已删除',
           11010: '收藏夹不存在或已删除', -403: '没有权限查看（私密收藏夹只有主人登录后能看）',
           53013: '对方设置了隐私，看不到这个列表'}


def _response(r):
    status = getattr(r, 'status_code', 200)
    if status in (401, 403, 412, 429):
        raise Restricted({401: _ERRORS[-101], 403: '没有权限查看此列表', 412: _ERRORS[-412], 429: _ERRORS[-412]}[status])
    j = r.json()
    message = str(j.get('message') or j.get('msg') or '')
    code = j.get('code')
    if code in _ERRORS:
        raise Restricted(_ERRORS[code])
    if code in (-105, -111, -351, -353, -509, 401, 403, 412, 429) or re.search(
            r'风控|登录|登陆|验证|权限|访问受限|限制访问|拦截|频繁|限流|captcha|forbidden|access denied|blocked|sign in', message, re.I):
        raise Restricted(f'B站限制了请求（{code}）' + (f'：{message}' if message else '，请稍后再试'))
    return j


def _session(proxy=None):
    s = bilibili._session_with_cookies()
    fastdl.use_proxy(s, proxy)
    return s


def _wbi(s, params):
    with _lock:
        if not _mixin['key'] or time.time() - _mixin['at'] > 3600:
            nav = _response(s.get(API + '/x/web-interface/nav', timeout=12)).get('data') or {}
            img = nav.get('wbi_img') or {}
            lookup = ''.join(u.rpartition('/')[2].partition('.')[0] for u in (img.get('img_url', ''),
                                                                           img.get('sub_url', '')))
            if len(lookup) < 64:
                raise ListError('B站接口有变化，暂时拿不到列表（签名参数获取失败）')
            _mixin['key'] = ''.join(lookup[i] for i in _MIXIN_TAB)[:32]
            _mixin['at'] = time.time()
        key = _mixin['key']
    p = dict(params, wts=round(time.time()))
    p = {k: ''.join(ch for ch in str(v) if ch not in "!'()*") for k, v in sorted(p.items())}
    p['w_rid'] = hashlib.md5((urllib.parse.urlencode(p) + key).encode()).hexdigest()
    return p


def _get(s, path, params, sign=False, tries=3, *, posts=False):
    """投稿明确受限立即停止。其他列表的 412 仍按原次数退避。"""
    last = None
    for attempt in range(tries):
        try:
            r = s.get(API + path, params=_wbi(s, params) if sign else params, timeout=15)
            if not posts and r.status_code == 412:
                raise ListError(_ERRORS[-412])
            j = _response(r) if posts else r.json()
        except Restricted:
            raise
        except ListError as e:
            last = e
            if attempt == tries - 1:
                raise
            time.sleep(2 + 3 * attempt)
            continue
        except Exception as e:  # noqa: BLE001 - 网络错误
            last = ListError(f'连不上 B站：{e.__class__.__name__}')
            time.sleep(1)
            continue
        code = j.get('code', 0)
        if code == 0:
            return j.get('data') or {}
        if code == -412 and attempt < tries - 1:
            time.sleep(2 + 3 * attempt)
            continue
        raise ListError(_ERRORS.get(code) or f'B站返回错误 {code}：{j.get("message") or ""}'.strip())
    raise last or ListError('B站没有响应')


# ---------------------------------------------------------------- 认链接

_SPACE = re.compile(r'(?:space\.bilibili\.com|m\.bilibili\.com/space)/(\d+)', re.I)
_ML = re.compile(r'bilibili\.com/(?:medialist/(?:detail|play)/|list/)ml(\d+)', re.I)
_LISTS = re.compile(r'space\.bilibili\.com/(\d+)/lists/(\d+)', re.I)
_CHANNEL = re.compile(r'space\.bilibili\.com/(\d+)/channel/(collectiondetail|seriesdetail)\?(?:[^#]*&)?sid=(\d+)', re.I)


def is_short(url):
    host = (urllib.parse.urlparse(url).hostname or '').lower()
    return host in ('b23.tv', 'bili2233.cn', 'www.b23.tv')


def resolve_short(url, proxy=None):
    """b23.tv 短链接 → 跳转后的地址（不是列表的短链接返回原样，交给视频解析）"""
    try:
        r = _session(proxy).get(url, timeout=10, allow_redirects=True, stream=True)
        r.close()
        return r.url or url
    except Exception:  # noqa: BLE001
        return url


def match(url):
    """认出 B站 列表链接。返回 {'type': 'space'|'fav'|'season'|'series'|'watchlater', ...} 或 None（普通视频链接）"""
    u = url.strip()
    q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
    if re.search(r'bilibili\.com/(?:list/)?watchlater', u, re.I):
        return {'type': 'watchlater'}
    m = _ML.search(u)
    if m:
        return {'type': 'fav', 'fid': m.group(1)}
    m = _LISTS.search(u)
    if m:
        kind = (q.get('type') or ['season'])[0]
        return {'type': 'series' if kind == 'series' else 'season', 'mid': m.group(1), 'sid': m.group(2)}
    m = _CHANNEL.search(u)
    if m:
        return {'type': 'season' if m.group(2).lower() == 'collectiondetail' else 'series',
                'mid': m.group(1), 'sid': m.group(3)}
    m = _SPACE.search(u)
    if m:
        fid = (q.get('fid') or [''])[0]
        if fid.isdigit() and '/favlist' in u:
            if (q.get('ftype') or [''])[0] == 'collect' and (q.get('ctype') or ['21'])[0] == '21':
                return {'type': 'season', 'mid': m.group(1), 'sid': fid}
            return {'type': 'fav', 'fid': fid, 'mid': m.group(1)}
        space = {'type': 'space', 'mid': m.group(1)}
        if re.fullmatch(r'/(?:space/)?\d+/(?:dynamic|(?:upload/)?(?:opus|article|album))/?',
                        urllib.parse.urlparse(u).path, re.I):
            space['opus'] = True
        return space
    return None


# ---------------------------------------------------------------- 来源（列表）

def _video_entry(bvid, title, duration=None, invalid=False):
    e = {'url': f'https://www.bilibili.com/video/{bvid}/', 'id': bvid, 'title': title or bvid,
         'duration': duration or None}
    if invalid:
        e['invalid'] = True
    return e


def _dur(text):
    """「12:36」「1:02:03」→ 秒"""
    try:
        parts = [int(x) for x in str(text).split(':')]
    except ValueError:
        return None
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec or None


def _fav_source(f, owner=''):
    private = bool((f.get('attr') or 0) & 1)
    return {'key': f'fav:{f["id"]}', 'kind': '收藏夹', 'fid': str(f['id']), 'count': f.get('media_count') or 0,
            'title': f.get('title') or '', 'private': private,
            'label': f'收藏夹 · {f.get("title") or ""}' + ('（私密）' if private else '')}


def space_sources(mid, s=None):
    """UP 主主页：投稿视频 + 图文投稿 + 合集 + 系列 + 公开的收藏夹。返回 (UP 主名字, [来源])"""
    s = s or _session()
    card = _get(s, '/x/web-interface/card', {'mid': mid})
    name = (card.get('card') or {}).get('name') or f'UID {mid}'
    sources = [{'key': f'up:{mid}', 'kind': '投稿视频', 'mid': str(mid), 'title': name,
                'count': card.get('archive_count') or 0, 'label': '投稿视频'},
               {'key': f'opus:{mid}', 'kind': '图文投稿', 'mid': str(mid), 'title': name,
                'count': 0, 'label': '图文投稿（含动态）'}]  # article_count 只数专栏
    try:
        lists = _get(s, '/x/polymer/web-space/seasons_series_list', {'mid': mid, 'page_num': 1, 'page_size': 20})
        items = lists.get('items_lists') or {}
        for x in items.get('seasons_list') or []:
            m = x.get('meta') or {}
            if m.get('season_id'):
                sources.append({'key': f'season:{mid}:{m["season_id"]}', 'kind': '合集', 'mid': str(mid),
                                'sid': str(m['season_id']), 'title': m.get('name') or '', 'count': m.get('total') or 0,
                                'label': f'合集 · {m.get("name") or ""}'})
        for x in items.get('series_list') or []:
            m = x.get('meta') or {}
            if m.get('series_id'):
                sources.append({'key': f'series:{mid}:{m["series_id"]}', 'kind': '系列', 'mid': str(mid),
                                'sid': str(m['series_id']), 'title': m.get('name') or '', 'count': m.get('total') or 0,
                                'label': f'系列 · {m.get("name") or ""}'})
    except ListError:
        pass            # 合集 / 系列读不到不影响投稿列表
    try:
        favs = _get(s, '/x/v3/fav/folder/created/list-all', {'up_mid': mid})
        sources += [_fav_source(f) for f in favs.get('list') or [] if f.get('id')]
    except ListError:
        pass
    return name, sources


def my_sources(s=None):
    """登录账号自己的：全部收藏夹（含私密）、收藏的合集 / 别人的收藏夹、稍后再看。返回 (账号名, [来源])"""
    if not bilibili.is_logged_in():
        raise ListError(_ERRORS[-101])
    s = s or _session()
    nav = _get(s, '/x/web-interface/nav', {})
    if not nav.get('isLogin'):
        raise ListError('B站 登录已过期：左下角头像菜单里重新扫码登录')
    mid, name = nav.get('mid'), nav.get('uname') or '我'
    favs = _get(s, '/x/v3/fav/folder/created/list-all', {'up_mid': mid})
    sources = [_fav_source(f) for f in favs.get('list') or [] if f.get('id')]
    try:
        pn = 1
        while pn <= 5:
            col = _get(s, '/x/v3/fav/folder/collected/list', {'up_mid': mid, 'pn': pn, 'ps': 20, 'platform': 'web'})
            for f in col.get('list') or []:
                if f.get('type') == 21 and f.get('id'):          # 收藏的合集
                    sources.append({'key': f'season:{f.get("mid") or 0}:{f["id"]}', 'kind': '合集',
                                    'mid': str(f.get('mid') or ''), 'sid': str(f['id']), 'title': f.get('title') or '',
                                    'count': f.get('media_count') or 0,
                                    'label': f'收藏的合集 · {f.get("title") or ""}'})
                elif f.get('type') == 11 and f.get('id'):        # 收藏的别人的收藏夹
                    src = _fav_source(f)
                    src['label'] = f'收藏的收藏夹 · {f.get("title") or ""}'
                    sources.append(src)
            if not col.get('has_more'):
                break
            pn += 1
    except ListError:
        pass
    try:
        tv = _get(s, '/x/v2/history/toview', {'ps': 1})
        sources.append({'key': 'watchlater', 'kind': '稍后再看', 'title': '稍后再看', 'count': tv.get('count') or 0,
                        'label': '稍后再看'})
    except ListError:
        pass
    return name, sources


def _opus_page(s, mid, pn, offset, seen):
    """列表只有预览。勾选后用原帖地址解析正文和全部原图，不直接下载列表封面。"""
    data = _get(s, '/x/polymer/web-dynamic/v1/opus/feed/space',
                {'host_mid': mid, 'page': pn, 'offset': offset, 'type': 'all'}, tries=1, posts=True)
    raw = data.get('items') if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise ListError('B站没有返回图文投稿列表，请稍后再试')
    rows, added = [], set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        oid = str(item.get('opus_id') or '')
        if not re.fullmatch(r'[1-9][0-9]*', oid):
            continue
        url = f'https://www.bilibili.com/opus/{oid}'
        if url in seen or url in added:
            continue
        added.add(url)
        title = ' '.join(str(item.get('content') or '').split())[:120] or f'B站图文_{oid}'
        row = {'id': oid, 'url': url, 'title': title, 'image': True, 'date': str(item.get('pub_time') or '')}
        cover = item.get('cover')
        if isinstance(cover, dict):
            pic = re.match(r'^(?:https?:)?//(i\d+\.hdslb\.com/[^@?#\s]+)', str(cover.get('url') or ''))
            if pic:
                row['thumbnail'] = f'https://{pic[1]}@160w.webp'
        rows.append(row)
    # offset 常是 19 位编号。在两端始终按字符串原样传回，不能拿勾选数或已读数代替。
    following = str(data.get('offset') or '')
    more = bool(data.get('has_more'))
    note = ''
    if more and (not following or following == offset):
        more, note = False, 'B站没有返回新的翻页位置，已停止读取'
    elif more and not rows:
        # 置顶或删帖可能造成整页重复。保留新游标，由用户决定要不要继续，避免空页循环。
        note = '这一页没有新图文，可点「继续读」查看下一页'
    elif not rows and raw:
        note = '这一页没有新图文，已停止读取'
    elif not rows and not seen:
        note = '没有找到公开的图文投稿'
    return rows, {'next': pn + 1 if more else 0, 'offset': following, 'total': 0, 'note': note}


def post_page(source, cursor, seen, s=None, proxy=None):
    """读取一页投稿，不修改调用方的进度。两端只在本次请求仍然有效时接收结果。"""
    pn = cursor.get('next', 1)
    if not pn:
        return [], cursor
    if s is None:
        with _session(proxy) as client:
            return post_page(source, cursor, seen, s=client)
    if source.get('kind') == '图文投稿':
        return _opus_page(s, source['mid'], pn, cursor.get('offset', ''), seen)
    mid, alt = source['mid'], cursor.get('alt', False)
    if not alt:
        try:
            d = _get(s, '/x/space/wbi/arc/search', {'mid': mid, 'ps': 50, 'pn': pn, 'order': 'pubdate',
                                                    'platform': 'web', **_DM}, sign=True, tries=1, posts=True)
        except ListError as e:
            # 只在第一页沿用原有的兼容来源。遇到站点限制停下，不反复请求。
            if pn != 1 or isinstance(e, Restricted) or str(e) in _ERRORS.values():
                raise
            alt = True
    if alt:
        d = _get(s, '/x/series/recArchivesByKeywords', {'mid': mid, 'keywords': '', 'ps': 100, 'pn': pn}, tries=1, posts=True)
    raw = (d.get('archives') if alt else (d.get('list') or {}).get('vlist'))
    if not isinstance(raw, list):
        raise ListError('B站没有返回投稿列表，请稍后再试')
    count = (d.get('page') or {}).get('total' if alt else 'count')
    total = count if type(count) is int and count >= 0 else 0
    added, rows = set(), []
    for v in raw:
        if not v.get('bvid'):
            continue
        row = _video_entry(v['bvid'], v.get('title'), v.get('duration') if alt else _dur(v.get('length')))
        if row['url'] not in seen and row['url'] not in added:
            added.add(row['url'])
            rows.append(row)
    have = len(seen) + len(rows)
    note = ''
    if not rows:
        if raw:
            note = '这一页没有新投稿，已停止读取'
        elif total > have:
            note = '网站没有返回更多投稿，已保留读到的内容'
    more = bool(rows) and (have < total if total else len(raw) >= (100 if alt else 50))
    return rows, {'next': pn + 1 if more else 0, 'total': total, 'alt': alt, 'note': note}


def load(source, s=None, should_stop=None, limit=MAX_ENTRIES):
    """读出一个来源里的作品。返回 [{'url', 'id', 'title', 'duration'?, 'invalid'?}]"""
    s = s or _session()
    kind = source.get('kind')
    out = []

    def stop():
        return bool(should_stop and should_stop())

    if kind in POST_KINDS:
        posts, seen = {}, set()
        while len(out) < limit and not stop():
            try:
                rows, posts = post_page(source, posts, seen, s=s)
            except ListError as err:
                if not out:
                    raise
                raise ListError(f'第 {posts["next"]} 页未读到，已保留前 {len(out)} 条。{err}', out) from err
            seen.update(e['url'] for e in rows)
            out.extend(rows)
            source['count'] = posts['total']
            if not posts['next']:
                break
    elif kind == '合集':
        pn = 1
        while len(out) < limit and not stop():
            d = _get(s, '/x/polymer/web-space/seasons_archives_list',
                     {'mid': source.get('mid') or 0, 'season_id': source['sid'], 'page_num': pn, 'page_size': 100,
                      'sort_reverse': 'false'})
            arcs = d.get('archives') or []
            out += [_video_entry(a['bvid'], a.get('title'), a.get('duration')) for a in arcs if a.get('bvid')]
            page = d.get('page') or {}
            if not arcs or len(out) >= (page.get('total') or 0):
                break
            pn += 1
    elif kind == '系列':
        pn = 1
        while len(out) < limit and not stop():
            d = _get(s, '/x/series/archives', {'mid': source['mid'], 'series_id': source['sid'], 'pn': pn, 'ps': 100,
                                               'sort': 'desc'})
            arcs = d.get('archives') or []
            out += [_video_entry(a['bvid'], a.get('title'), a.get('duration')) for a in arcs if a.get('bvid')]
            page = d.get('page') or {}
            if not arcs or len(out) >= (page.get('total') or 0):
                break
            pn += 1
    elif kind == '收藏夹':
        pn = 1
        while len(out) < limit and not stop():
            d = _get(s, '/x/v3/fav/resource/list', {'media_id': source['fid'], 'pn': pn, 'ps': 20, 'platform': 'web'})
            if pn == 1 and d.get('info'):
                source.setdefault('title', (d['info'] or {}).get('title') or '')
                source['count'] = (d['info'] or {}).get('media_count') or source.get('count') or 0
            for m in d.get('medias') or []:
                if m.get('type') != 2 or not m.get('bvid'):
                    continue            # 音频、课程等不是视频
                out.append(_video_entry(m['bvid'], m.get('title'), m.get('duration'), invalid=m.get('attr', 0) != 0))
            if not d.get('has_more'):
                break
            pn += 1
    elif kind == '稍后再看':
        d = _get(s, '/x/v2/history/toview', {'ps': 1000})
        out = [_video_entry(v['bvid'], v.get('title'), v.get('duration')) for v in d.get('list') or [] if v.get('bvid')]
    else:
        raise ListError(f'不认识的列表：{kind}')
    return out[:limit]


def _fav_info(s, fid):
    d = _get(s, '/x/v3/fav/resource/list', {'media_id': fid, 'pn': 1, 'ps': 1, 'platform': 'web'})
    info = d.get('info') or {}
    return {'key': f'fav:{fid}', 'kind': '收藏夹', 'fid': str(fid), 'title': info.get('title') or '',
            'count': info.get('media_count') or 0, 'label': f'收藏夹 · {info.get("title") or ""}',
            'owner': (info.get('upper') or {}).get('name') or '', 'private': bool((info.get('attr') or 0) & 1)}


def collection(m, proxy=None, should_stop=None):
    """match() 的结果 → 选集窗口用的列表（第一个来源已经读好）。"""
    s = _session(proxy)
    t = m['type']
    if t == 'space':
        name, sources = space_sources(m['mid'], s)
        kind, title = 'UP 主', name
    elif t == 'fav':
        src = _fav_info(s, m['fid'])
        sources = [src]
        kind, title = '收藏夹', src['title'] + (f'（{src["owner"]}）' if src.get('owner') else '')
    elif t in ('season', 'series'):
        kind = '合集' if t == 'season' else '系列'
        sources = [{'key': f'{t}:{m.get("mid") or 0}:{m["sid"]}', 'kind': kind, 'mid': m.get('mid') or '0',
                    'sid': m['sid'], 'title': '', 'count': 0, 'label': kind}]
        title = ''
        if t == 'season':
            try:
                d = _get(s, '/x/polymer/web-space/seasons_archives_list',
                         {'mid': m.get('mid') or 0, 'season_id': m['sid'], 'page_num': 1, 'page_size': 1})
                title = (d.get('meta') or {}).get('name') or ''
            except ListError:
                pass
        else:
            try:
                d = _get(s, '/x/series/series', {'series_id': m['sid']})
                title = (d.get('meta') or {}).get('name') or ''
            except ListError:
                pass
        sources[0]['title'] = title
    elif t == 'watchlater':
        if not bilibili.is_logged_in():
            raise ListError(_ERRORS[-101])
        sources = [{'key': 'watchlater', 'kind': '稍后再看', 'title': '稍后再看', 'count': 0, 'label': '稍后再看'}]
        kind, title = '稍后再看', '我的稍后再看'
    else:
        raise ListError('不认识的 B站 链接')
    # pkey：解析记录用的唯一键（同一个主页 / 收藏夹只留一条记录，链接后面的 spm 等参数不同也算同一个）
    pkey = {'space': f'bililist:space:{m.get("mid")}', 'fav': f'bililist:fav:{m.get("fid")}',
            'watchlater': 'bililist:watchlater'}.get(t) or f'bililist:{t}:{m.get("sid")}'
    uploader = title if t == 'space' else sources[0].get('owner') or ''
    first = next(src for src in sources if src['kind'] == '图文投稿') if m.get('opus') else sources[0]
    return _with_entries({'kind': kind, 'title': title, 'current': -1, 'sources': sources, 'platform': 'B站',
                          'pkey': pkey, 'uploader': uploader}, first, s, should_stop)


def my_collection(proxy=None, should_stop=None):
    """「我的收藏夹」：自己的收藏夹 / 收藏的合集 / 稍后再看，先显示第一个（默认收藏夹）"""
    s = _session(proxy)
    name, sources = my_sources(s)
    if not sources:
        raise ListError('这个账号还没有收藏夹')
    return _with_entries({'kind': '我的收藏', 'title': name, 'current': -1, 'sources': sources}, sources[0], s,
                         should_stop)


def _with_entries(col, source, s, should_stop=None):
    col['source'] = source['key']
    if source.get('kind') in POST_KINDS:
        if should_stop and should_stop():
            col['entries'], col['posts'] = [], {'total': 0, 'next': 0, 'note': ''}
            return col
        elif source.get('posts'):
            col['entries'], col['posts'] = source['post_entries'], source['posts']
        else:
            try:
                col['entries'], col['posts'] = post_page(source, {}, set(), s=s)
            except ListError as e:
                if len(col['sources']) <= 1:
                    raise
                # 一个来源需要登录或暂时不可读，也应能手动切到另一个来源。不要自动改用其他接口。
                note = str(e)
                if source['kind'] == '投稿视频' and note == _ERRORS[-101]:
                    note = f'查看视频{note}，图文可单独打开'
                col['entries'], col['posts'] = [], {'total': source.get('count') or 0, 'next': 1, 'note': note}
        source.update(post_entries=col['entries'], posts=col['posts'], count=col['posts']['total'])
    else:
        col.pop('posts', None)
        col['entries'] = load(source, s, should_stop)
    source['loaded'] = len(col['entries'])
    return col


def switch(col, key, proxy=None, should_stop=None):
    """选集窗口里换了来源。投稿视频和图文投稿分别保留已读页和翻页位置。"""
    src = next((x for x in col.get('sources') or [] if x['key'] == key), None)
    if src is None:
        raise ListError('没有这个列表')
    if src.get('posts'):
        return _with_entries(col, src, None, should_stop)['entries']
    with _session(proxy) as s:
        return _with_entries(col, src, s, should_stop)['entries']
