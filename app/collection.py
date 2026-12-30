"""合集 / 分P / 播放列表：识别视频所属的列表，返回可以勾选下载的各集。

返回格式：{'kind': '合集'|'分P'|'播放列表', 'title': 列表名, 'current': 当前视频在列表中的下标（-1 表示没有）,
          'entries': [{'url', 'title', 'duration', 'id'}]}。抖音的付费内容带着 'paid': True，选不了
抖音视频属于某个合集时先不读整个合集（'entries': None，点「选集」时才用 'lazy' 地址去读），卡片上用 'no' / 'episodes' 显示第几集。
B站 合集里某一集自己有好几个分P时，这一集展开成每个分P一行：这些行带 'group'（这一集的标题）、'no'（第几集）、'p'（第几P），
界面上按集分组显示（点组名整集勾选）；合集里每一行都带 'no'，列表带 'episodes'（一共几集）。
"""
import re
import time
import urllib.parse

from . import bilibili
from .details import episode_label, valid_episode

MAX_ENTRIES = 1000
MAX_PAGES = 3000        # B站 合集里每集的分P都展开时，最多列这么多行


def asks(info):
    """所属的合集要不要另外去问网站：B站、YouTube 要；抖音的就写在作品里，别的网站没有"""
    return (info.get('extractor_key') or '').startswith(('BiliBili', 'Youtube'))


def probe(info, url, flat_extract):
    """flat_extract(url) -> yt-dlp 平铺解析的播放列表 info（只取标题/链接，不解析每个视频）。
    不属于哪个合集是 None；没查成（网络不稳）是 False：只是不显示「选集」，不影响当前视频，下次解析再查"""
    key = info.get('extractor_key') or ''
    try:
        if key.startswith('BiliBili'):
            return _bilibili(info, url)
        if key == 'Youtube':
            return _youtube(info, url, flat_extract)
        if key == 'DouyinShare':
            return _douyin(info)
    except Exception:  # noqa: BLE001
        return False
    return None


def kept(col, at, url):
    """早先解析时一起读到的列表（parse_cache）：记下是什么时候、照哪个链接查的"""
    return col and {**col, 'read': at, 'link': url}


def outdated(col):
    """列表是早先读的，过了一个多小时，也许又多了几集：打开选集以前先 renew"""
    return col.get('entries') is not None and bool(col.get('read')) and not 0 <= time.time() - col['read'] < 3600


def renew(col, info, flat_extract):
    """再查一次所属的合集，直接改 col。没查成的照旧用原来的"""
    new = probe(info, col['link'], flat_extract)
    if new and new['entries'] is None:          # 抖音合集、YouTube 频道：里面有哪些视频要另外去读，不能拿空的换掉已经读好的
        try:
            load_lazy(new, flat_extract)
        except Exception:  # noqa: BLE001
            return
    if new:
        col.update({'episodes': None, **new})
        col['read'] = time.time()


def _bilibili(info, url):
    m = re.search(r'BV[0-9A-Za-z]{10}', url) or re.search(r'BV[0-9A-Za-z]{10}', info.get('webpage_url') or '')
    if not m:
        return None
    bvid = m.group(0)
    answer = bilibili._session_with_cookies().get('https://api.bilibili.com/x/web-interface/view', params={'bvid': bvid}, timeout=10).json()
    if answer.get('code'):              # 问得太频繁之类的：没问成，不是没有合集
        raise RuntimeError(f'B站返回错误 {answer["code"]}')
    data = answer.get('data') or {}
    p = _page_of(url, info)
    season = data.get('ugc_season')
    if season:
        eps = [e for sec in season.get('sections') or [] for e in sec.get('episodes') or []]
        if len(eps) > 1:
            entries = _season_entries(eps)
            cur = next((i for i, e in enumerate(entries) if e['id'] in (bvid, f'{bvid}_p{p}')), -1)
            return {'kind': '合集', 'title': season.get('title') or '', 'current': cur, 'entries': entries,
                    'episodes': len(eps)}
    pages = data.get('pages') or []
    if len(pages) > 1:
        entries = [{'url': f'https://www.bilibili.com/video/{bvid}/?p={pg["page"]}', 'id': f'{bvid}_p{pg["page"]}',
                    'title': f'P{pg["page"]}  {pg.get("part") or ""}'.strip(), 'duration': pg.get('duration')}
                   for pg in pages][:MAX_ENTRIES]
        cur = next((i for i, pg in enumerate(pages) if str(pg.get('page')) == p), 0)
        return {'kind': '分P', 'title': data.get('title') or '', 'current': cur, 'entries': entries}
    return None


def _page_of(url, info):
    """当前是第几P：链接里的 ?p=；b23.tv 短链没有，就看解析出来的网址和 id（BV…_p4）"""
    for u in (url, info.get('webpage_url') or ''):
        p = urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get('p', [''])[0]
        if p.isdigit():
            return p
    m = re.search(r'_p(\d+)$', info.get('id') or '')
    return m.group(1) if m else '1'


def _season_entries(eps):
    """B站 合集的各集。某一集自己有好几个分P时展开成每个分P一行（用户反馈：合集里的分P选不到）"""
    entries = []
    for no, e in enumerate(eps, 1):
        if not e.get('bvid'):
            continue
        title = e.get('title') or e['bvid']
        pages = e.get('pages') or []
        if len(pages) > 1:
            for pg in pages:
                entries.append({'url': f'https://www.bilibili.com/video/{e["bvid"]}/?p={pg["page"]}',
                                'id': f'{e["bvid"]}_p{pg["page"]}',
                                'title': f'P{pg["page"]}  {pg.get("part") or ""}'.strip(), 'duration': pg.get('duration'),
                                'group': title, 'no': no, 'p': pg['page']})
        else:
            entries.append({'url': f'https://www.bilibili.com/video/{e["bvid"]}/', 'id': e['bvid'], 'title': title,
                            'duration': (e.get('arc') or {}).get('duration'), 'no': no})
        if len(entries) >= MAX_PAGES:
            break
    for entry in entries:
        entry['numbering'] = {'episode': episode_label(entry['no'], entry.get('p'), len(eps))}
    return entries[:MAX_PAGES]


def _douyin(info):
    """抖音视频属于合集：先只记下合集 ID 和第几集，点「选集」时再读整个合集（合集接口一页只给 15 个，读完要好几秒）"""
    mix = info.get('douyin_mix') or {}
    if not mix.get('id') or (mix.get('total') or 0) == 1:
        return None
    return {'kind': '合集', 'title': mix.get('title') or '', 'current': -1, 'entries': None,
            'lazy': f'https://www.iesdouyin.com/share/mix/detail/{mix["id"]}/', 'video_id': info.get('id'),
            'no': mix.get('no'), 'episodes': mix.get('total')}


def position(col):
    """卡片上的位置：「5/51」，合集里有分P时「4/32 · P4」（第几集 / 一共几集）；没有当前视频时「51 个」。
    还没读的列表（'entries' 为 None）：知道第几集就是「2/120」，不知道是空的"""
    if col.get('entries') is None:
        no, n = col.get('no'), col.get('episodes')
        return f'{no}/{n}' if no and n else (f'{n} 个' if n else '')
    entries = col.get('entries') or []
    cur = col.get('current', -1)
    n_eps = col.get('episodes')
    if 0 <= cur < len(entries):
        e = entries[cur]
        if n_eps and e.get('no'):
            return f'{e["no"]}/{n_eps}' + (f' · P{e["p"]}' if e.get('p') else '')
        return f'{cur + 1}/{len(entries)}'
    return f'{n_eps or len(entries)} 个'


def _youtube(info, url, flat_extract):
    lst = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get('list', [''])[0]
    if not lst or lst.startswith(('RD', 'UL')):      # RD = 自动生成的「合辑」电台，没有尽头
        # YouTube 的「分享」按钮会去掉 list 参数：退而提供频道全部视频，点按钮时才去获取（不拖慢解析）
        cid = info.get('channel_id') or ''
        if cid.startswith('UC'):
            return {'kind': '频道视频', 'title': info.get('channel') or '', 'current': -1, 'entries': None,
                    'lazy': f'https://www.youtube.com/playlist?list=UU{cid[2:]}', 'video_id': info.get('id')}
        return None
    pl = flat_extract(f'https://www.youtube.com/playlist?list={lst}')
    col = from_playlist(pl)
    if col:
        col['current'] = next((i for i, e in enumerate(col['entries']) if e['id'] == info.get('id')), -1)
    return col


def load_lazy(col, flat_extract):
    """获取「频道视频」这类延迟加载的列表，填好 entries / current。"""
    full = from_playlist(flat_extract(col['lazy']), col['kind'])
    if not full:
        raise RuntimeError('没有获取到视频列表')
    col['entries'] = full['entries']
    col['current'] = next((i for i, e in enumerate(full['entries']) if e['id'] == col.get('video_id')), -1)
    if col.get('read'):                 # 早先解析时只记着属于哪个合集，里面有哪些是现在才读的（outdated）
        col['read'] = time.time()
    return col


KIND_LABELS = {'UP 主': 'UP 主主页', '频道视频': '频道'}


def kind_label(col):
    """列表卡片上的类型：UP 主主页 / 收藏夹 / 合集 / 系列 / 稍后再看 / 播放列表…"""
    k = col.get('kind') or '播放列表'
    return KIND_LABELS.get(k, k)


def summary(col):
    """列表卡片 / 解析记录里的一行说明：「投稿视频 305 个 · 共 19 个列表」「51 个视频」"""
    entries = col.get('entries') or []
    srcs = col.get('sources') or []
    if col.get('source', '').startswith('pixiv:'):
        title = next((x['label'] for x in srcs if x['key'] == col['source']), '作品')
        if col.get('private'):
            return title
        total = (col.get('posts') or {}).get('total')
        return f'{title}已读 {len(entries)}' + (f' / {total}' if total else '') + ' 个'
    if col.get('posts') and col.get('source', '').startswith(('douyin:', 'up:', 'opus:')):
        total = col['posts']['total']
        what = {'douyin': '作品', 'up': '投稿视频', 'opus': '图文投稿'}[col['source'].partition(':')[0]]
        return f'{what}已读 {len(entries)}' + (f' / {total}' if total else '') + ' 个'
    if len(srcs) > 1:
        cur = next((x for x in srcs if x.get('key') == col.get('source')), srcs[0])
        n = cur.get('count') or len(entries)
        name = cur.get('label') or cur.get('title') or '当前列表'
        return f'{name} {n} 个 · 共 {len(srcs)} 个列表'
    n = (srcs[0].get('count') if srcs else 0) or len(entries)
    paid = sum(1 for e in entries if e.get('paid'))
    return (f'{n} 个视频' + (f'，{paid} 个要付费' if paid else '')) if n else ''


def paid_part(entries):
    """列表里哪几集是付费内容：「第 6～73 集」，挨着的连起来写。不知道是第几集的、太零散的只说有几个。没有的是空的。手机上是 Models.kt 的 paidPart"""
    paid = [e.get('no') or 0 for e in entries or () if e.get('paid')]
    spans = []
    for no in sorted(set(paid)):
        if spans and no == spans[-1][1] + 1:
            spans[-1][1] = no
        else:
            spans.append([no, no])
    if not paid or 0 in paid or len(spans) > 4:
        return f'有 {len(paid)} 个' if paid else ''
    return '第 ' + '、'.join(f'{a}～{b}' if a < b else str(a) for a, b in spans) + ' 集'


def post_page(source, cursor, seen, proxy=None):
    """选集只接收当前这一页，调用方确认没有停止后再追加。"""
    if source['key'].startswith('pixiv:'):
        from . import pixiv_lists
        return pixiv_lists.post_page(source, cursor, seen, proxy=proxy)
    if source['key'].startswith('douyin:'):
        from . import douyin_posts
        return douyin_posts.more(source['uid'], cursor, seen)
    from . import bili_lists
    return bili_lists.post_page(source, cursor, seen, proxy=proxy)


def playlet_title(title, no, total):
    """只格式化作品自己带的集号。放在标题前，文件名截短后仍能辨认。"""
    width = max(2, len(str(total or 0)))
    label = f'第{no:0{width}d}集'
    text = re.sub(rf'第\s*0*{no}\s*集', ' ', title, count=1)
    return (label + ' ' + ' '.join(text.split())).strip()


def apply_selection(info, selected):
    """选集时附带的命名信息只给这张卡片用。普通合集不改动网站标题。"""
    if set(selected) == {'episode'}:
        if valid_episode(selected['episode']):
            info['vd_episode'] = selected['episode']
        return True
    return apply_playlet(info, selected)


def apply_playlet(info, selected):
    """单条重新解析后先核对作品，再沿用选集标题。"""
    if str(info.get('id')) != selected['id']:
        return False
    info['title'] = selected['title']
    label = info['title'].split(' ', 1)[0]
    if valid_episode(label):
        info['vd_episode'] = label
    return True


def playlist_items(pl):
    """返回非空项和原列表长度，保留链接位置。完整视频留给调用方分流。"""
    items, pos = [], 0
    for pos, entry in enumerate(pl.get('entries') or [], 1):
        if not entry:
            continue
        if entry.get('_type') in ('url', 'url_transparent') and not entry.get('playlist_index'):
            entry = dict(entry, playlist_index=pos)
        items.append(entry)
    return items, pos


def from_playlist(pl, kind=None, *, original_count=0):
    """把 yt-dlp 平铺的播放列表 info 转成选集格式。类型默认用提取器给的 vd_kind（抖音的「合集」「短剧」），没有就是「播放列表」；
    每一项带 episode_number 时记成 'no'（选集窗口里显示真正的集数）"""
    kind = kind or (pl or {}).get('vd_kind') or '播放列表'
    entries = []
    items = (pl or {}).get('entries') or []
    # 百集以上的列表按总数补零，避免「第100集」排在「第10集」前。不要为计数耗尽迭代器。
    total = (pl or {}).get('playlist_count') or original_count or (len(items) if isinstance(items, (list, tuple)) else 0)
    for pos, e in enumerate(items, 1):
        if not e:
            continue
        u = e.get('url') or e.get('webpage_url')
        if not u:
            continue
        if not u.startswith('http') and e.get('ie_key') == 'Youtube':
            u = f'https://www.youtube.com/watch?v={u}'
        entries.append({'url': u, 'id': e.get('id') or u, 'title': e.get('title') or e.get('id') or u,
                        'duration': e.get('duration')})
        if kind == '抖音主页':
            entries[-1].update({k: e.get(k) for k in ('date', 'image', 'thumbnail')})
        if e.get('episode_number'):
            entries[-1]['no'] = e['episode_number']
        if kind in ('合集', '播放列表'):
            # 使用原列表里的位置，不按过滤后或仅勾选的几项重新编号。
            no = e.get('episode_number') or e.get('playlist_index') or pos
            entries[-1]['numbering'] = {'episode': episode_label(no, total=total)}
        if e.get('vd_paid'):
            entries[-1]['paid'] = True
        if len(entries) >= MAX_ENTRIES:
            break
    if len(entries) < 1:
        return None
    col = {'kind': kind, 'title': (pl or {}).get('title') or '', 'current': -1, 'entries': entries}
    if kind == '抖音主页' and pl.get('vd_posts'):
        key = 'douyin:' + pl['id']
        state = pl['vd_posts']
        src = dict(key=key, uid=pl['id'], kind='作者作品', label='作品', count=state['total'])
        col.update(platform='抖音', source=key, sources=[src], posts=state)
    if kind == '短剧':
        total = pl.get('playlist_count')
        if type(total) is not int or total < 1:
            total = len(entries)
        col['episodes'] = total
        # 列表可能不完整。只用真实集号决定补零宽度，不把最高集号当成已知总集数。
        largest = max((e['no'] for e in entries if type(e.get('no')) is int), default=0)
        padding = max(total, largest)
        for e in entries:
            no = e.get('no')
            if type(no) is int and no > 0 and e['url'] == f'https://www.douyin.com/video/{e["id"]}':
                e['title'] = playlet_title(e['title'], no, padding)
                e['playlet'] = {'id': str(e['id']), 'title': e['title']}
    if (pl or {}).get('uploader'):
        col['uploader'] = pl['uploader']
    return col
