"""两端共用的 Pixiv 作者主页。预览只读列表，选中的作品另按作品地址解析。

作者作品先取得 ID 快照，按 ID 分批获取标题。收藏的 offset 则由服务器返回的原始行数推进。
每个来源分别保存读取进度，私密收藏只交给当前窗口，不在来源里留第二份。
"""
import re
from urllib.parse import parse_qs, urlsplit

from .pixiv import SITE, PixivClient, PixivError, PixivLoginRequired, is_image_url, match as match_item

_PAGE = 48
_ID = r'[1-9][0-9]{0,19}'
_PATH = re.compile(rf'/(?:[a-z]{{2}}(?:-[a-z]{{2}})?/)?users/({_ID})'
                   r'(?:/(artworks|illustrations|manga|bookmarks(?:/(?:artworks|novels))?|novels|featured))?/?', re.I)
_LABELS = {'works': '插画·漫画', 'featured': '精选', 'novels': '小说',
           'bookmarks': '公开画作收藏', 'private': '我的私密画作收藏',
           'novels:bookmarks': '公开小说收藏', 'novels:private': '我的私密小说收藏'}
_BOOKMARKS = {'bookmarks': 'illusts', 'private': 'illusts', 'novels:bookmarks': 'novels', 'novels:private': 'novels'}


def is_private_tab(tab):
    # 手机选集也用来源键末尾的 :private 区分临时页面和可缓存的公开页面。
    return tab in ('private', 'novels:private')


def match(url):
    """作品、小说单篇及系列留给 pixiv.match。只认主页和能准确表示的整个列表。"""
    try:
        u = urlsplit(url.strip())
    except ValueError:
        return None
    if u.scheme not in ('http', 'https') or u.netloc.lower() not in ('pixiv.net', 'www.pixiv.net', 'm.pixiv.net', 'touch.pixiv.net'):
        return None
    m = _PATH.fullmatch(u.path)
    if not m:
        return None
    part = (m[2] or '').lower()
    if part.startswith('bookmarks'):
        tab = 'private' if 'hide' in parse_qs(u.query).get('rest', []) else 'bookmarks'
        if part.endswith('/novels'):
            tab = 'novels:' + tab
    else:
        tab = part if part in ('novels', 'featured') else 'works'
    return {'uid': m[1], 'tab': tab}


def _id(value):
    text = str(value or '')
    return text if re.fullmatch(_ID, text) else ''


def _items(data):
    """空列表可能是 []。非空时有按 ID 索引的对象，也有带 id 的对象数组。"""
    if isinstance(data, dict):
        return [(n, item) for key, item in data.items() if (n := _id(key))]
    if isinstance(data, list):
        return [(n, item) for item in data if (n := _id(item.get('id') if isinstance(item, dict) else item))]
    return []


def _positive(value):
    return int(_id(value) or 0)


def _sources(client, uid, profile, requested):
    def source(tab, count=0, **fields):
        return dict(key=f'pixiv:{uid}:{tab}', uid=uid, account=client.uid, tab=tab, kind=_LABELS[tab],
                    label=_LABELS[tab], count=count, private=is_private_tab(tab), **fields)

    art = {n for key in ('illusts', 'manga') for n, _ in _items(profile.get(key))}
    out = [source('works', len(art), ids=sorted(art, key=int, reverse=True))]
    # pickup 才是作者自己设置的精选。其中也可能有 FANBOX、外部链接，不能拿去当作品下载。
    pickup = []
    for n, item in _items(profile.get('pickup')):
        if not isinstance(item, dict):
            continue
        kind = str(item.get('type') or '').lower()
        if kind in ('novel', 'novelseries'):
            pickup.append((kind, item))
        elif kind in ('illust', 'manga', 'artwork') or not kind and ('illustType' in item or n in art):
            pickup.append(('artwork', item))
        elif n in art and isinstance(item.get('contentUrl'), str) and match_item(item['contentUrl']) == ('artwork', n):
            pickup.append(('artwork', item))
    out.append(source('featured', len(pickup), pickup=pickup))
    novels = {n for n, _ in _items(profile.get('novels'))}
    series = {n: item for n, item in _items(profile.get('novelSeries')) if isinstance(item, dict)}
    if novels or series or requested == 'novels':
        # 有逐章编号就按章节里的归属合并。网站只列系列时直接分页显示书名。
        out.append(source('novels', ids=sorted(novels, key=int, reverse=True) or list(series),
                          series=series, series_only=not novels))
    # profile/all 的 bookmarkCount 可能只给出 0 或 1。切到对应收藏后才用该列表的 total。
    out.extend((source('bookmarks'), source('novels:bookmarks')))
    if uid == client.uid:
        out.extend((source('private'), source('novels:private')))
    return out


def _novel(item, n, series, whole):
    # seriesId 可能在各页重复。统一用系列链接去重，整本和其中每一章不会同时出现在全选结果里。
    nav = item.get('seriesNavData') or item.get('series')
    nav = nav if isinstance(nav, dict) else {}
    sid = n if whole else _id(item.get('seriesId') or nav.get('seriesId') or nav.get('id'))
    if not sid:
        return n, f'{SITE}/novel/show.php?id={n}', item.get('title'), '单篇'
    book = series.get(sid) or {}
    title = book.get('title') or item.get('seriesTitle') or nav.get('title') or (item.get('title') if whole else '')
    count = _positive(book.get('publishedContentCount'))
    return sid, f'{SITE}/novel/series/{sid}', title, f'整本 · {count} 章' if count else '整本'


def _entry(src, kind, item):
    n = _id(item.get('id'))
    if not n or item.get('title') == '-----' or item.get('restrict') not in (None, 0, '0') or any(
            item.get(k) for k in ('isMasked', 'isUnlisted', 'isMuted', 'isPrivate', 'isDeleted', 'isPaid', 'isLocked', 'isUnavailable')):
        return None
    if src['tab'] not in _BOOKMARKS and item.get('userId') and str(item['userId']) != src['uid']:
        return None
    image = kind == 'artwork'
    if image:
        pages = _positive(item.get('pageCount'))
        label = '漫画' if str(item.get('illustType')) == '1' else '插画'
        if pages:
            label += f' · {pages} 页'
        url, title = f'{SITE}/artworks/{n}', item.get('title')
    else:
        from .pixiv_novel import _public
        try:
            _public(item)
        except PixivError:
            return None
        if src['tab'] in _BOOKMARKS:
            # 收藏的对象是具体章节，不将一次勾选扩成整本。单章卡片仍能单独选择解析整本。
            url, title = f'{SITE}/novel/show.php?id={n}', item.get('title')
            label = '单章' if item.get('seriesId') or item.get('seriesNavData') or item.get('series') else '单篇'
        else:
            n, url, title, label = _novel(item, n, src.get('series', {}), kind == 'novelseries')
    date = str(item.get('createDate') or '')[:10]
    row = dict(id=n, url=url, image=image, title=' '.join(str(title or '').split()) or f'Pixiv {n}',
               date=' · '.join(s for s in (label, date) if s))
    if src['private']:
        row['private'] = True
    elif is_image_url(item.get('url')):
        row['thumbnail'] = item['url']
    return row


def _works(client, src, offset):
    tab, uid = src['tab'], src['uid']
    if tab == 'featured':
        data = src['pickup']
        rows = data[offset:offset + _PAGE]
        return rows, len(rows), len(data)
    if tab in _BOOKMARKS:
        category = _BOOKMARKS[tab]
        data = client.get(f'/ajax/user/{uid}/{category}/bookmarks',
                          {'tag': '', 'offset': offset, 'limit': _PAGE, 'rest': 'hide' if src['private'] else 'show'})
        raw = data.get('works') if isinstance(data, dict) else None
        if not isinstance(raw, list):
            raise PixivError('Pixiv 没有返回收藏列表，请稍后重试')
        total = _positive(data.get('total'))
        kind = 'novel' if category == 'novels' else 'artwork'
        return [(kind, r) for r in raw], len(raw), total
    ids = src['ids'][offset:offset + _PAGE]
    novel = tab == 'novels'
    if novel and src['series_only']:
        return [('novelseries', src['series'][n]) for n in ids], len(ids), len(src['ids'])
    rows = []
    if ids:
        params = {'ids[]': ids, 'is_first_page': int(not offset)}
        if not novel:
            params['work_category'] = 'illustManga'
        path = 'novels' if novel else 'illusts'
        data = client.get(f'/ajax/user/{uid}/profile/{path}', params)
        raw = data.get('works') if isinstance(data, dict) else None
        if not isinstance(raw, (dict, list)):
            raise PixivError('Pixiv 没有返回作品列表，请稍后重试')
        works = dict(_items(raw))
        for n in ids:
            item = works.get(n)
            if isinstance(item, dict) and _id(item.get('id')) == n:
                rows.append(('novel' if novel else 'artwork', item))
    return rows, len(ids), len(src['ids'])


def _check_account(client, source):
    if client.uid != source['account']:
        raise PixivLoginRequired('Pixiv 登录账号已更换，请重新解析作者主页')
    if source['private'] and source['uid'] != client.uid:
        raise PixivError('只能查看自己账号的私密收藏')


def verify_private(source, proxy=None):
    """选集可能开着很久，提交私密勾选前须向网站重新核实，不沿用批量解析的短期缓存。"""
    from .pixiv import verify_login
    if not source or not source.get('private') or not is_private_tab(source.get('tab')):
        raise PixivLoginRequired('请重新打开自己的 Pixiv 私密收藏')
    with PixivClient(proxy) as client:
        _check_account(client, source)
        if verify_login(client.ydl) != source['uid']:
            raise PixivLoginRequired('Pixiv 登录账号已更换，请重新解析作者主页')
        return client.uid


def _page(client, src, cursor, seen):
    offset = cursor.get('offset', 0)
    if type(offset) is not int or offset < 0:
        raise PixivError('翻页位置不正确，请重新解析作者主页')
    raw, scanned, total = _works(client, src, offset)
    tab = src['tab']
    rows, added, skipped = [], set(), 0
    for kind, item in raw:
        if not isinstance(item, dict):
            continue
        if kind == 'artwork' and str(item.get('illustType')) == '2':
            skipped += 1
            continue
        row = _entry(src, kind, item)
        if row and row['url'] not in seen and row['url'] not in added:
            rows.append(row)
            added.add(row['url'])
    position = offset + scanned
    # 缺总数又返回上一页时，不能让「读取剩余全部」一直重复请求。
    more = scanned > 0 and (position < total if total else scanned >= _PAGE and bool(rows))
    if tab == 'novels' and not src['series_only']:
        # 主页给的是章节个数。合并同系列后，读完才知道实际书目数。
        total = 0 if more else len(seen) + len(rows)
    note = f'已跳过 {skipped} 个暂不支持的动图' if skipped else ''
    if not rows and not note:
        if more:
            note = '本页没有新作品，可继续读取下一页'
        elif not seen:
            note = f'没有可下载的{src["label"]}作品'
        elif not scanned and position < total:
            note = 'Pixiv 没有返回更多作品，已保留读到的内容'
        elif not total and scanned:
            note = '本页没有新作品，已停止读取'
    return rows, {'next': cursor.get('next', 1) + 1 if more else 0, 'offset': position, 'total': total, 'note': note}


def post_page(source, cursor, seen, proxy=None):
    """一次只读一页。请求失败或旧请求被丢弃时，调用方的已读列表和进度都不变。"""
    if cursor.get('next', 1) == 0:
        return [], cursor
    with PixivClient(proxy) as client:
        _check_account(client, source)
        return _page(client, source, cursor, seen)


def _select(client, col, src):
    _check_account(client, src)
    if not src['private'] and src.get('posts'):
        rows, state = src['post_entries'], src['posts']
    else:
        rows, state = _page(client, src, {}, set())
        if not src['private']:
            src.update(post_entries=rows, posts=state, count=state['total'], loaded=len(rows))
    col.update(source=src['key'], entries=rows, posts=state, private=src['private'])
    return rows


def collection(m, proxy=None):
    """主页链接同时提供多个可切换来源，只读打开的那个来源的第一页。"""
    uid, tab = m['uid'], m['tab']
    with PixivClient(proxy) as client:
        if is_private_tab(tab) and uid != client.uid:
            raise PixivError('只能查看自己账号的私密收藏')
        user = client.get(f'/ajax/user/{uid}')
        if not isinstance(user, dict) or str(user.get('userId')) != uid:
            raise PixivError('Pixiv 未返回这位作者的信息，请检查主页链接')
        profile = client.get(f'/ajax/user/{uid}/profile/all')
        if not isinstance(profile, dict) or not any(k in profile for k in ('illusts', 'manga', 'novels', 'pickup')):
            raise PixivError('Pixiv 没有返回作者作品列表，请稍后重试')
        sources = _sources(client, uid, profile, tab)
        name = user.get('name') or f'Pixiv 用户 {uid}'
        col = dict(kind='Pixiv 主页', platform='Pixiv', title=name, uploader=name, current=-1,
                   sources=sources, pkey=f'pixiv:user:{uid}')
        if is_private_tab(tab):
            # 选集关闭后，主页卡片只能重新打开公开入口。私密列表要用户再点一次。
            col['public_url'] = f'{SITE}/users/{uid}'
        first = next((s for s in sources if s['tab'] == tab), sources[0])
        if tab == 'works' and not first['count']:
            first = next((s for s in sources if s['tab'] == 'novels'), first)
        _select(client, col, first)
        return col


def switch(col, key, proxy=None):
    src = next((s for s in col['sources'] if s['key'] == key), None)
    if not src:
        raise PixivError('没有这个 Pixiv 列表')
    with PixivClient(proxy) as client:
        return _select(client, col, src)
