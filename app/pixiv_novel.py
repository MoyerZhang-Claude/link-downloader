"""Pixiv 公开小说。解析只留公开书目，下载时按作者的目录逐章读取、核对和输出 UTF-8 文本。

正文标记说明见 https://www.pixiv.help/hc/en-us/articles/235584168 。不访问正文中的链接或插图。
"""
import re
import urllib.parse

from .pixiv import REFERER, PixivError, PixivLoginRequired, PixivUnavailable, _description, is_image_url


_ID = re.compile(r'[1-9][0-9]{0,19}')
_INCOMPLETE = 'Pixiv 小说目录不完整或顺序已变化，请重新解析，未保存整本小说'
_HIDDEN = '作者可能没有公开，或只给好 P 友看。R-18 作品要先在 Pixiv 网站的设置里打开显示'


def match(url):
    """返回 ('novel', 单篇编号) 或 ('series', 系列编号)。"""
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if u.scheme not in ('http', 'https') or u.netloc.lower() not in ('pixiv.net', 'www.pixiv.net', 'touch.pixiv.net', 'm.pixiv.net'):
        return None
    path = re.sub(r'^/[a-z]{2}(?:-[a-z]{2})?/', '/', u.path, flags=re.I).rstrip('/')
    if path == '/novel/show.php':
        ids = urllib.parse.parse_qs(u.query, keep_blank_values=True).get('id', [])
        if len(ids) == 1 and _ID.fullmatch(ids[0]):
            return 'novel', ids[0]
    elif path.startswith('/novel/series/'):
        number = path[len('/novel/series/'):]
        if _ID.fullmatch(number):
            return 'series', number
    return None


def _url(kind, number):
    return 'https://www.pixiv.net/novel/' + ('show.php?id=' if kind == 'novel' else 'series/') + number


def series_url(info):
    """只有从单章元数据确认的系列才提供整本入口。"""
    book = info.get('vd_novel') or {}
    number = str(book.get('series_id') or '')
    if info.get('extractor_key') == 'PixivNovel' and book.get('kind') == 'novel' and _ID.fullmatch(number):
        return _url('series', number)
    return ''


def _line(value):
    return re.sub(r'[\x00-\x1f\x7f-\x9f\u2028\u2029]+', ' ', value).strip() if isinstance(value, str) else ''


def _plain(value):
    if not isinstance(value, str) or not value:
        return ''
    text = _description(re.sub(r'</(?:div|li)\s*>', '\n', value, flags=re.I))
    return '\n'.join(s for s in map(_line, text.splitlines()) if s)


def _notes(kind, row):
    # 单篇为 tags.tags[].tag，系列常为直接的字符串数组。
    raw = row.get('tags')
    if isinstance(raw, dict):
        raw = raw.get('tags')
    tags = []
    if isinstance(raw, list):
        for item in raw:
            tag = _line(_plain(item.get('tag') if isinstance(item, dict) else item))
            if tag and tag not in tags:
                tags.append(tag)
    # 同一系列的单章与整本可能有完全不同的简介和标签。空简介不拿另一篇补。
    desc = _plain(row.get('caption' if kind == 'series' else 'description'))
    nav = row.get('seriesNavData') if kind == 'novel' else None
    if not isinstance(nav, dict) or not _ID.fullmatch(str(nav.get('seriesId'))):
        return tags, desc, {}
    sid = str(nav['seriesId'])
    try:
        _public(nav)
    except PixivError:
        return tags, desc, {}
    return tags, desc, {'series_id': sid, 'series_title': _line(nav.get('title'))}


def _check(client, kind, number):
    if not _ID.fullmatch(str(client.uid)):
        raise PixivLoginRequired('请先登录 Pixiv，再解析或下载小说')
    if kind not in ('novel', 'series') or not _ID.fullmatch(number):
        raise PixivError('Pixiv 小说编号无效，请重新解析')


def _locked(row):
    # xRestrict 是分级。是否能读以当前登录用户实际得到的公开正文和可见性字段为准。
    if not isinstance(row, dict):
        raise PixivError(_INCOMPLETE)
    return (row.get('restrict') not in (None, 0, '0') or row.get('title') == '-----'
            or any(row.get(k) for k in ('isMasked', 'isUnavailable', 'isPrivate', 'isUnlisted', 'isDeleted',
                                        'isPaid', 'isLocked', 'isPreview', 'isSample', 'isPaywalled'))
            or any(k in row and row[k] not in (True, '1') for k in ('available', 'isAvailable', 'isReadable', 'isVisible', 'isFree')))


def _public(row):
    if _locked(row):
        raise PixivUnavailable('Pixiv 小说包含非公开、受限或付费内容，只能下载公开免费的完整正文')


def _stop(should_stop):
    if should_stop and should_stop():
        raise InterruptedError('已停止下载 Pixiv 小说')


def _get(client, path, should_stop=None, params=None):
    _stop(should_stop)
    result = client.get(path, params)
    _stop(should_stop)
    return result


def _detail(client, kind, number, should_stop=None):
    path = '/ajax/novel/' + ('series/' if kind == 'series' else '') + number
    row = _get(client, path, should_stop)
    _public(row)
    if str(row.get('id')) != number or not _line(row.get('title')):
        raise PixivError('Pixiv 返回的小说信息有误，请重新解析')
    if kind == 'novel':
        content = row.get('content')
        if not isinstance(content, str) or not content.strip():
            raise PixivUnavailable('Pixiv 没有返回可阅读的小说正文，请检查登录及作品公开状态')
        pages = row.get('pageCount')
        if pages is not None and (not _ID.fullmatch(str(pages)) or int(pages) > 1 + content.count('[newpage]')):
            raise PixivError('Pixiv 返回的小说正文缺页，请稍后重新解析')
    return row


def _entries(rows, *, paged=False):
    """[(顺序, 编号, 当前账号能不能看)]。看不了的章节，网站照样列出来：轻量目录标 available: false，
    分页接口的 viewableType 不是 0。轻量目录可能只有按阅读顺序排列的编号。分页接口必须使用明确的章节顺序。"""
    if not isinstance(rows, list):
        raise PixivError(_INCOMPLETE)
    entries = []
    for row in rows:
        locked = _locked(row)
        number = str(row.get('id'))
        nested = row.get('series')
        nested = nested if isinstance(nested, dict) else {}
        order = row.get('order', nested.get('contentOrder'))
        if not _ID.fullmatch(number) or (paged or order is not None) and not re.fullmatch(r'[0-9]{1,20}', str(order)):
            raise PixivError(_INCOMPLETE)
        entries.append((int(order) if order is not None else None, number,
                        not locked and nested.get('viewableType') in (None, 0, '0')))
    if all(order is not None for order, *_ in entries):
        entries.sort(key=lambda item: item[0])
    return entries


def _directory(client, series, should_stop=None):
    """按阅读顺序返回 [(章节编号, 当前账号能不能看)]。看不了的也占着位置，下载时跳过。"""
    sid = str(series['id'])
    expected = series.get('publishedContentCount', series.get('total'))
    if expected is not None and not _ID.fullmatch(str(expected)):
        raise PixivError('这个 Pixiv 系列还没有可下载的公开章节')
    entries = _entries(_get(client, f'/ajax/novel/series/{sid}/content_titles', should_stop))
    total = int(expected) if expected is not None else len(entries)
    # 作者设成私密的章节还列在轻量目录里，却不算进总数。所以目录可以比总数长，能看的不会比总数多。
    if not total or sum(ok for *_, ok in entries) > total:
        raise PixivError(_INCOMPLETE)
    # 轻量目录数量不足时用有序的作品列表补核。失效或登录失败直接报错，不换入口。
    if len(entries) < total:
        prefix = [number for _, number, ok in entries if ok]
        entries = []
        last = 0
        while len(entries) < total:
            page = _get(client, f'/ajax/novel/series_content/{sid}', should_stop,
                        {'limit': 30, 'order_by': 'asc', 'last_order': last})
            if not isinstance(page, dict) or not isinstance(page.get('page', page), dict):
                raise PixivError(_INCOMPLETE)
            batch = _entries(page.get('page', page).get('seriesContents'), paged=True)
            if not batch or entries and batch[0][0] <= last:
                raise PixivError(_INCOMPLETE)
            # 有的分页把可见性标记放在缩略信息中，目录本身只有编号和顺序。
            thumbs = page.get('thumbnails')
            locked = set()
            if isinstance(thumbs, dict):
                novels = thumbs.get('novel') or []
                if not isinstance(novels, list):
                    raise PixivError(_INCOMPLETE)
                locked = {str(item.get('id')) for item in novels if isinstance(item, dict) and _locked(item)}
            entries.extend((order, number, ok and number not in locked) for order, number, ok in batch)
            last = batch[-1][0]
        ids = [number for _, number, ok in entries if ok]
        if len(entries) != total or prefix and prefix not in (ids[:len(prefix)], ids[:-len(prefix) - 1:-1]):
            raise PixivError(_INCOMPLETE)
    chapters = [(number, ok) for _, number, ok in entries]
    ids = [number for number, _ in chapters]
    # 锁着的章节会让目录比总数长，只看数量发现不了后面少了几章。最新的一章也要在里面。
    latest = str(series.get('latestNovelId') or '')
    if len(set(ids)) != len(ids) or latest and latest not in ids:
        raise PixivError(_INCOMPLETE)
    first = str(series.get('firstNovelId') or '')
    if first:
        # 网站记的第一章是第一个公开过的，排在它前面的只能是作者设成私密的。反过来说明目录是倒着给的。
        at = ids.index(first) if first in ids else -1
        if at < 0 or any(ok for _, ok in chapters[:at]):
            if at < 0 or any(ok for _, ok in chapters[at + 1:]):
                raise PixivError(_INCOMPLETE)
            chapters.reverse()
    return chapters


def resolve(client, match):
    kind, number = match
    _check(client, kind, number)
    row = _detail(client, kind, number)
    tags, description, entry = _notes(kind, row)
    book = {'kind': kind, 'id': number, 'count': 1, **entry}
    if kind == 'series':
        chapters = _directory(client, row)
        # count 是能看的章数，也是成品里的章数。total 还包括看不了的。
        book['count'], book['total'] = sum(ok for _, ok in chapters), len(chapters)
        if not book['count']:
            raise PixivUnavailable(f'这个系列有 {len(chapters)} 章，当前账号一章也看不了：{_HIDDEN}')
        book['is_concluded'] = bool(row.get('isConcluded'))
        cover = row.get('cover') or {}
        urls = cover.get('urls') if isinstance(cover, dict) else None
        thumb = (urls.get('480mw') or urls.get('240mw')) if isinstance(urls, dict) else ''
    else:
        thumb = row.get('coverUrl')
    if not is_image_url(thumb) or '?' in thumb:
        thumb = ''
    # 单篇和系列可以重号，历史记录以 extractor_key + id 为键。
    return {'extractor_key': 'PixivNovel', 'id': f'{kind}-{number}', 'title': _line(row['title']),
            'uploader': _line(row.get('userName')), 'description': description, 'tags': tags,
            'webpage_url': _url(kind, number), 'thumbnail': thumb, 'http_headers': {'Referer': REFERER}, 'vd_novel': book}


_PAIRED = re.compile(r'\[\[(rb|jumpuri|emphasismark):([^\[\]\r\n]+)\]\]')
_TAG = re.compile(r'\[newpage\]|\[(chapter|jump|pixivimage|uploadedimage|b|i):([^\[\]\r\n]+)\]')


def _text(content):
    """保留作者原文的缩进、空行和未知标记。正文并非 HTML。"""
    page = 1

    def paired(m):
        label, sep, extra = m[2].partition('>')
        if not sep:
            return m[0]
        return label.strip() if m[1] == 'emphasismark' else f'{label.strip()}（{extra.strip()}）'

    def tag(m):
        nonlocal page
        if m[0] == '[newpage]':
            page += 1
            return f'\n\n—— 第 {page} 页 ——\n\n'
        key, value = m[1], m[2].strip()
        if key in ('b', 'i'):
            return m[2]
        if key == 'chapter':
            return f'\n\n{value}\n\n'
        if key == 'jump' and _ID.fullmatch(value):
            return f'（跳到第 {value} 页）'
        if key == 'uploadedimage' and _ID.fullmatch(value):
            return f'【文中插图 {value}】'
        if key == 'pixivimage' and re.fullmatch(r'[0-9]+(?:-[0-9]+)?', value):
            art, _, p = value.partition('-')
            suffix = f'，第 {p} 页' if p else ''
            return f'【插图 https://www.pixiv.net/artworks/{art}{suffix}】'
        return m[0]

    raw = content.replace('\r\n', '\n').replace('\r', '\n')
    return _TAG.sub(tag, _PAIRED.sub(paired, raw)).strip('\n')


def _chapter(client, number, should_stop=None):
    """目录写着能看的一章，看不了时返回 None。登录失效时网站也是这样回答，先核对登录，再读一次。"""
    try:
        return _detail(client, 'novel', number, should_stop)
    except PixivUnavailable:
        client.check_login()
    try:
        return _detail(client, 'novel', number, should_stop)
    except PixivUnavailable:
        return None


def _spans(numbers, limit=None):
    """[5, 6, 7, 9] 写成「第 5～7、9 章」。"""
    runs = []
    for n in numbers:
        if runs and runs[-1][1] == n - 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    text = '、'.join(str(a) if a == b else f'{a}～{b}' for a, b in runs[:limit])
    return f'第 {text} 章' + (f'等 {len(numbers)} 章' if limit and len(runs) > limit else '')


def skip_note(numbers):
    """下载完成后的说明。没有跳过的就返回空文字。"""
    return f'{_spans(numbers, 5)}当前账号看不了，已跳过' if numbers else ''


def _check_chapter(row, series, ids, index):
    nav = row.get('seriesNavData')
    _public(nav)
    if (str(nav.get('seriesId')) != str(series['id'])
            or series.get('userId') and str(row.get('userId')) != str(series['userId'])):
        raise PixivError(_INCOMPLETE)
    # 单章中的 order 不一定是从 1 开始的连续编号。只核对相邻作品，不依赖 prev / next 的方向。
    neighbors = {ids[n] for n in (index - 1, index + 1) if 0 <= n < len(ids)}
    for key in ('prev', 'next'):
        link = nav.get(key)
        if link:
            # 前后一章看不了，不影响这一章。分页接口不列作者设成私密的章节，导航里却有。
            hidden, number = _locked(link), str(link.get('id'))
            if number in neighbors:
                neighbors.remove(number)
            elif not hidden or number in ids:
                raise PixivError(_INCOMPLETE)


def write_txt(client, info, file, *, progress=None, should_stop=None):
    """逐章写入调用方的二进制临时文件。只有正常返回后调用方才能交付成品。
    系列里当前账号看不了的章节跳过，在原来的位置写明，返回跳过的是第几章。"""
    def write(text):
        data = text.encode('utf-8')
        if file.write(data) != len(data):
            raise OSError('小说文本未写完，请检查剩余空间和保存位置')

    book = info.get('vd_novel') or {}
    kind, number = book.get('kind'), str(book.get('id'))
    _check(client, kind, number)
    if 'vd_pixiv_uid' in info and str(info['vd_pixiv_uid']) != client.uid:
        raise PixivLoginRequired('Pixiv 登录账号已更换，请重新解析')
    if info.get('webpage_url') and match(info['webpage_url']) != (kind, number):
        raise PixivError('Pixiv 小说编号与原链接不符，请重新解析')
    root = _detail(client, kind, number, should_stop)
    series = kind == 'series'
    chapters = _directory(client, root, should_stop) if series else [(number, True)]
    ids = [n for n, _ in chapters]
    count, total = sum(ok for _, ok in chapters), len(chapters)
    # 排队时多锁或解锁了几章没有关系，按现在能看的下。增减过章节要重新解析。
    if book.get('total', book.get('count')) != total:
        raise PixivError(_INCOMPLETE)
    tags, description, entry = _notes(kind, root)
    header = [_line(root['title'])]
    if entry.get('series_title') and entry['series_title'] != header[0]:
        header.append(f'所属系列：{entry["series_title"]}')
    if author := _line(root.get('userName')):
        header.append(f'作者：{author}')
    if tags:
        header.append('标签：' + '、'.join(tags))
    if description:
        header.append(f'简介：\n{description}\n')
    if series:
        # 有的打开时才知道看不了，开头还列不全是哪几章
        header.append(f'共 {total} 章' + ('，当前账号看不了的没有保存，在原来的位置写明' if count < total else ''))
    header.append(_url(kind, number))
    write('\n'.join(header) + '\n\n')
    saved, skipped, gap = 0, [], []

    def mark_gap():
        if gap:
            write(f'{_spans(gap)}  当前账号看不了，没有保存\n\n')
            skipped.extend(gap)
            gap.clear()

    for index, (chapter, ok) in enumerate(chapters):
        _stop(should_stop)
        if series:
            try:
                row = _chapter(client, chapter, should_stop) if ok else None
                if row:
                    _check_chapter(row, root, ids, index)
            except PixivLoginRequired:
                raise
            except PixivError as exc:
                raise PixivError(f'第 {index + 1} 章无法保存：{exc}') from exc
            if not row:
                gap.append(index + 1)
                continue
            mark_gap()
            write(f'第 {index + 1} 章  {_line(row["title"])}\n\n')
        else:
            row = root
        write(_text(row['content']) + '\n\n')
        saved += 1
        _stop(should_stop)
        if progress and saved < count:
            progress(saved, count)
        _stop(should_stop)
    mark_gap()
    if not saved:
        raise PixivUnavailable(f'这个系列有 {total} 章，当前账号一章也看不了：{_HIDDEN}')
    # 读完再对一遍目录，总数也要重新问：作者设成私密的不算在总数里，这时又公开了就会多出来。
    # 中途只是多锁或解锁了几章没有关系，增减或调换过章节就不能交付。
    if series and [n for n, _ in _directory(client, _detail(client, kind, number, should_stop), should_stop)] != ids:
        raise PixivError(_INCOMPLETE)
    if progress:
        progress(saved, saved)
    _stop(should_stop)
    return skipped
