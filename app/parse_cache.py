"""解析过的链接留一份：同一个链接再解析，直接用上次读到的，不用再去问网站（X-204）。两端都用，哪个网站的都一样。

一个链接一行，放在 parsed.db 里。和 results.db 分开：那一份跟着首页的卡片走，卡片移除了就没有了。留多久在设置里选，到时间自己清掉。
- 认错比多解析一次糟得多：说得准是统计、分享用的参数才去掉，拿不准的算两个链接（link_key）。
- 没解析成的、过一会儿就不一样的（直播、小说）、没查全的都不留，下次重新解析（_lasting）。刚发布的、图片地址快过期的，少留一会儿（_until）。
- 登录、退出、换账号以后，那个网站的不算数了：一起记着是哪份登录解析的，取的时候对一下。不存登录内容、私密收藏、带着账号密码的网址，和 result_store.py 一样。
- 存的是网站给的原样：清晰度列表、下载过没有，用的时候按当时的设置重新算。软件、解析内核换了版本，以前的全不要。
"""
import logging
import re
import threading
import time
import zlib
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

from . import APP_VERSION, collection, core, core_update, explain, pacing
from .login_check import host_key, match
from .result_store import Store, has_password, pack, public, slim, unpack

log = logging.getLogger(__name__)
HOUR, DAY = 3600, 86400
FAVORITE_MOST = 100 << 20      # 收藏夹另算，超限只淘汰缓存，不删链接
MOST = 30 << 20                 # 最多占多大，超了从最早的开始清

# 是哪个作品全写在路径里的网址，后面的参数只留真正管用的，别的都是从哪里点开的、谁分享的：(域名, 路径, 留哪些参数)
_EXACT = [(domain, re.compile(path), frozenset(keep.split())) for domain, path, keep in (
    ('bilibili.com', r'/video/\w+', 'p t'), ('bilibili.com', r'/bangumi/play/ep\d+', 't'), ('b23.tv', r'/\w+', 'p t'), ('bili2233.cn', r'/\w+', 'p t'),
    ('youtube.com', r'/watch', 'v list t start end'), ('youtube.com', r'/(?:shorts|live|embed)/[\w-]{11}', 'list t start end'), ('youtu.be', r'/[\w-]{11}', 'list t'),
    ('douyin.com', r'/(?:share/)?(?:video|note|slides)/\d+', ''), ('iesdouyin.com', r'/share/(?:video|note|slides)/\d+', ''), ('v.douyin.com', r'/[\w-]+', ''),
    ('tiktok.com', r'/@[^/]*/(?:video|photo)/\d+', ''), ('tiktok.com', r'/t/\w+', ''), ('vm.tiktok.com', r'/\w+', ''), ('vt.tiktok.com', r'/\w+', ''),
    ('kuaishou.com', r'/(?:short-video|f)/[\w-]+', ''), ('v.kuaishou.com', r'/[\w-]+', ''),
    ('xiaohongshu.com', r'/(?:explore|discovery/item)/[\da-f]{24}', ''), ('xhslink.com', r'/(?:[a-z]/)?[\w-]+', ''), ('xhslink.cn', r'/(?:[a-z]/)?[\w-]+', ''),
    ('x.com', r'/\w+/status/\d+(?:/(?:video|photo)/\d+)?', ''), ('twitter.com', r'/\w+/status/\d+(?:/(?:video|photo)/\d+)?', ''),
    ('instagram.com', r'/(?:[\w.]+/)?(?:p|reels?|tv)/[\w-]+', 'img_index'))]
_VIDEO_ID = re.compile(r'(?:^|&)v=[\w-]{11}(?:&|$)')           # YouTube 的 /watch 后面没有完整编号的（& 复制成了 &amp; 之类），不能当成认得
_TRACKING = re.compile(r'utm_\w+|fbclid|gclid|igshid|igsh|spm_id_from|vd_source')       # 哪个网站都一样，说得准没有用的
# 这几个网站的作品有一个固定的地址，短链接解析出来的、选集里的、历史记录里的都是它
_NAMED = {'DouyinShare', 'KuaishouShare', 'BiliBili', 'BiliBiliBangumi', 'Youtube', 'TikTok', 'XiaoHongShuNote', 'XiaoHongShu'}
# 地址里写着的有效期：抖音 x-expires，B站 deadline，YouTube expire（也有写在路径里的），Instagram、Facebook 的 oe 是十六进制
_ENDS = re.compile(r'[?&/](?:(?:x-)?expires?|deadline)[=/](\d{10})(?!\d)|[?&]oe=([\da-f]{8})(?![\da-f])', re.I)
_ENTRY = '/aweme/v1/play/'      # 抖音的播放入口，不过期，每次都转到新的地址。别的抖音地址只管三个多小时


def _exact(u):
    """是哪个作品全写在网址里的，后面的参数留哪几个；不是的 None"""
    path = u.path.rstrip('/')
    if path == '/watch' and not _VIDEO_ID.search(u.query):
        return None
    return next((keep for domain, shape, keep in _EXACT if match(u.netloc.rpartition('@')[2].lower(), domain) and shape.fullmatch(path)), None)


def link_key(url):
    """同一个链接写成一样的。拿不准的一律算两个：多解析一次没关系，认错了会下错东西"""
    url = (url or '').strip()
    try:
        u = urlsplit(url)
    except ValueError:
        return url
    user, at, host = u.netloc.rpartition('@')
    host, path, scheme, keep = host.lower(), u.path, u.scheme, _exact(u)
    if keep is not None:
        path, scheme = path.rstrip('/'), 'https'

    def matters(param):
        name = param.partition('=')[0]
        return name in keep if keep is not None else name and not _TRACKING.fullmatch(name)
    query = '&'.join(filter(matters, u.query.split('&')))
    # 作品写在 # 后面的网站（网易云）很多，这一段原样留着
    return f'{scheme}://{user}{at}{host}{path}' + ('?' + query if query else '') + ('#' + u.fragment if u.fragment else '')


class Kept(NamedTuple):
    """上次读到的。at：什么时候解析的；videos：[(info, 要登录、要会员才有的清晰度)]；col：所属的合集"""
    at: float
    videos: list
    col: dict | None


class _Row(NamedTuple):
    link: str
    pages: str          # 里面的作品自己的地址，一行一个
    named: int          # 作品的地址也算数：短链接解析过的，从选集里勾、从历史记录里点（都是作品的地址）也认得到
    sites: str          # 链接、视频各是哪个网站的、解析时是哪份登录（core.login_marks），空格隔开：哪个的登录变了都不算数
    at: float
    until: float        # 最多能用到什么时候，0 = 只看设置里选的
    good: float         # 视频地址管到什么时候，0 = 不过期。过了也能用，下载时会自动重新解析
    deadline: float     # 媒体链接明确写出的到期时间，区别于 good 中的估计值
    probed: int         # 所属合集：0 没查过，1 查过，2 查过、是照这个链接查的（链接里带着播放列表），换一个链接就不对了
    size: int

    def logins(self):
        return {site: int(mark) for site, _, mark in (s.rpartition('=') for s in self.sites.split())}


def _lasting(info):
    """过一会儿就不一样的、没查全的、从网页里找到的，不留"""
    return not (info.get('is_live') or info.get('live_status') in ('is_live', 'is_upcoming', 'post_live') or info.get('vd_novel')
                or core.unseen(info) or info.get('vd_partial') or str(info.get('id') or '').startswith('sniff_'))


def _ends(url):
    """这个地址写着管到什么时候，没写的是 0"""
    m = _ENDS.search(url or '')
    return 0 if m is None else int(m[1]) if m[1] else int(m[2], 16)


def _until(info, now):
    """最多能用到什么时候：[时刻]"""
    if now - (info.get('timestamp') or 0) < DAY:            # 刚发布的，更清楚的几档网站常常过几个小时才转好
        yield now + HOUR
    pictures = [info.get('thumbnail'), *(i.get(k) for i in info.get('vd_gallery') or () for k in ('url', 'thumb'))]
    pictures.extend((i.get('compressed') or {}).get('url') for i in info.get('vd_gallery') or ())
    # 实况片段和兼容版的有效期可能比照片短。仍独立计算未给期限的图片的站点上限。
    for image in info.get('vd_gallery') or ():
        live = image.get('live') or {}
        for key in ('url', 'h264'):
            if end := _ends(live.get(key)):
                yield end
    ends = [end for end in map(_ends, pictures) if end]
    yield from ends                                         # 过期了卡片上的图就是空白，选图片时也看不到
    site = pacing.site(info.get('webpage_url') or '')
    if not ends and site in (pacing.DOUYIN, 'xiaohongshu.com'):         # 没写，可是只管几个小时
        yield now + 6 * HOUR
    if site == pacing.DOUYIN and not info.get('vd_gallery') and any(_ENTRY not in (f.get('url') or '') for f in info.get('formats') or ()):
        yield now + 2.5 * HOUR                              # 过期了下载时要重新去问，抖音这时候最容易要人机验证


def _good(info, now):
    """各档视频的地址，最早的管到什么时候。没写的当成只管两个小时"""
    if pacing.site(info.get('webpage_url') or '') == 'tiktok.com':
        yield now                                           # 要和当时的 Cookie 一起给它看，存的时候去掉了（slim）
    for f in info.get('formats') or ():
        if _ENTRY not in (f.get('url') or ''):
            yield _ends(f.get('url')) or now + 2 * HOUR


class ParseCache(Store):
    """has、forget、drop 只动内存，界面线程可以直接用；别的都碰磁盘，要在后台。forget、drop 以后在后台叫一次 sweep，文件里的才跟着删"""
    TABLE = ('works', 'link TEXT PRIMARY KEY, pages TEXT, named INTEGER, sites TEXT, at REAL, until REAL, good REAL, deadline REAL, probed INTEGER, body BLOB')

    def __init__(self, path, minutes, logins=dict):
        super().__init__(path)
        # 换了软件、解析内核的版本，_open 就整个重来：以前解析得不全的，也许正是新版修好的
        self.VERSION = zlib.crc32(f'{self.TABLE} {APP_VERSION} {core_update.loaded_version()}'.encode()) >> 1 | 1
        self.favorites = None
        self._recent = {}               # 普通缓存关着时只在内存短暂保留，点星标才落盘
        self._minutes = minutes         # () -> 留几分钟，0 是不留。改了设置马上照新的来
        self._logins = logins           # () -> {网站: 现在是哪份登录}（core.login_marks）
        self._index = threading.RLock()  # 只管下面这几个，不在里面碰磁盘
        self._rows = {}                 # {整理过的链接: _Row}
        self._names = {}                # {链接、作品的地址: 是哪几行}
        self._gone = set()              # 不要了，可是文件里还没删掉的
        self.mark = 0                   # 登录变了、清空了就加一：在这之前开始解析的，读回来也不留
        self._cleared = [0, 0]          # 普通、收藏各自上一次清理的序号

    def begin(self):
        """开始解析以前叫一次，要留的时候交给 pack：解析到一半登录变了、清空了，看得出来"""
        return self.mark, self._logins()

    def count(self):
        return len(self._rows)

    @staticmethod
    def _names_of(row):
        return {row.link, row.pages} if row.named else {row.link}

    def _add(self, row):
        with self._index:
            self._cut(row.link)
            self._rows[row.link] = row
            for name in self._names_of(row):
                self._names.setdefault(name, set()).add(row.link)

    def _cut(self, link):
        with self._index:
            row = self._rows.pop(link, None)
            for name in self._names_of(row) if row else ():
                self._names[name].discard(link)
                if not self._names[name]:
                    del self._names[name]

    def _favorite(self, row):
        links = self.favorites.links if self.favorites is not None else ()
        return row.link in links or bool(row.named and row.pages in links)

    def _alive(self, row):
        now = time.time()
        if now < row.at or row.until and now >= row.until:
            return False
        if self._favorite(row):
            # 已知的媒体和图片期限都要遵守。网站没有给出任何期限时最多保留 30 天。
            return now < (row.deadline or row.until or row.at + 30 * DAY)
        return now - row.at < self._minutes() * 60

    def favorite_size(self):
        return sum(row.size for row in list(self._rows.values()) if self._favorite(row) and self._alive(row))

    def pending_delete(self):
        return bool(self._gone)

    def clear(self, favorites):
        """仅清理指定区域。登录变化仍调用 forget，两个区域一起失效。"""
        with self._index:
            self.mark += 1
            self._cleared[favorites] = self.mark
            self._recent = {k: p for k, p in self._recent.items() if self._favorite(p[0]) != favorites}
            self._toss([r.link for r in self._rows.values() if self._favorite(r) == favorites])

    def promote(self, url):
        """普通缓存关闭时，用户刚点了收藏的结果也可以直接留下。原始时间、登录与截止时间均不改。"""
        with self._index:
            packed = self._recent.pop(link_key(url), None)
        if packed and time.time() - packed[0].at < HOUR and self._alive(packed[0]):
            self.save(packed)

    def _find(self, url, probe, fresh):
        key, soon = link_key(url), time.time() + 600
        with self._index:
            rows = [self._rows[link] for link in self._names.get(key, ())]
            if probe and rows and 'list' in parse_qs(urlsplit(key).query):
                # 选集要用链接指定的播放列表，同一视频的频道即使更新也不能替代它。
                rows = [r for r in rows if r.link == key]
            else:
                rows += [self._rows[link] for r in rows if r.named for link in self._names.get(r.pages, ())]        # 短链接、作品自己的地址各解析过一次的，哪个新用哪个
        return max((r for r in rows if self._alive(r) and (not probe or r.probed == 1 or r.probed and r.link == key)
                    and not (fresh and r.good and r.good < soon)), key=lambda r: r.at, default=None)

    def load(self):
        """软件打开时读一次有哪些，顺便把到时间的清掉"""
        for row in [] if self._empty() else self._run(
                lambda db: db.execute('SELECT link, pages, named, sites, at, until, good, deadline, probed, length(body) FROM works').fetchall(), []):
            row = _Row(*row)
            with self._index:
                if row.link in self._rows or row.link in self._gone:         # 还没读完就又解析了一次的，用新的
                    continue
                if self._cleared[self._favorite(row)]:
                    self._gone.add(row.link)
                else:
                    self._add(row)
        self.sweep()

    def has(self, url, probe=True, fresh=False):
        """有没有能用的。probe：卡片上要不要显示所属的合集（从选集里勾的不用）。fresh：视频地址过期的不要。解析完自动下载的、这个网站要隔一会儿才问一次的都要给：
        不然一批一起过期，下载时各自去重新解析，中间没有间隔"""
        return self._find(url, probe, fresh) is not None

    def get(self, url, probe=True, fresh=False):
        """上次读到的，没有的是 None。has 说有，这里也可能没有：登录变了要在这里才看得出来"""
        row = self._find(url, probe, fresh)
        if row is None:
            return None
        now = self._logins()
        if any(now.get(site, 0) != mark for site, mark in row.logins().items()):
            with self._index:
                if self._rows.get(row.link) is row:
                    self._toss([row.link])
            return None
        found = self._run(lambda db: db.execute('SELECT body FROM works WHERE link=?', (row.link,)).fetchone())
        try:
            body = unpack(found[0])
            if self._rows.get(row.link) is not row or not self._alive(row):
                return None
            return Kept(row.at, [tuple(v) for v in body['videos']], body['col'] if probe else None)
        except (KeyError, TypeError, ValueError):
            with self._index:
                if self._rows.get(row.link) is row:
                    self._cut(row.link)
            return None

    def pack(self, url, videos, col=None, probe=True, since=None):
        """要留的样子，交给 save；不该留的是 None。videos：[(info, locked)]，一个链接里的全部；probe：查过所属的合集没有；since：开始解析时的 begin()。
        网站给的东西样子不对、存不下来的也是 None：只是下次要重新解析，这一次已经解析好了，不能连累它"""
        try:
            return self._pack(url, videos, col, probe, since)
        except Exception:
            log.exception('这个解析结果存不下来')
            return None

    def _pack(self, url, videos, col, probe, since):
        mark, logins = since or self.begin()
        if not probe and not any(collection.asks(info) for info, _ in videos):      # 从选集里勾的，解析时没查；不用另外去问的现在补上，单独贴它、从历史记录里点也用得上
            col, probe = videos and collection.probe(videos[0][0], url, None) or None, True
        if (not self._minutes() and self.favorites is None or not videos or mark < min(self._cleared) or has_password(url) or explain.page_kind(url) or col and public(col) is not col
                or not all(_lasting(info) for info, _ in videos)):
            return None
        body = pack({'videos': [(slim(info), locked) for info, locked in videos], 'col': col})
        now, pages = time.time(), {info['webpage_url'] for info, _ in videos if info.get('webpage_url')}
        sites = {pacing.site(u) for u in (url, *pages)} - {''}
        named = len(videos) == len(pages) == len(sites) == 1 and videos[0][0].get('extractor_key') in _NAMED      # 里面嵌着别的网站的，标题常常是这个网页自己的，不算
        until = [end for info, _ in videos for end in _until(info, now)]
        if len(videos) > 1 and _exact(urlsplit(url)) is None:       # 帖子、网页里的好几个视频：说不准过一会儿又添了一个
            until.append(now + HOUR)
        good = [end for info, _ in videos for end in _good(info, now)]
        deadlines = [end for info, _ in videos for f in (info.get('formats') or [info])
                     if (end := _ends(f.get('url')))]
        probed = 0 if not probe else 2 if 'list' in parse_qs(urlsplit(url).query) else 1
        row = _Row(link_key(url), '\n'.join(sorted(map(link_key, pages))), int(named), ' '.join(f'{s}={logins.get(s, 0)}' for s in sorted(sites)),
                   now, min(until, default=0), min(good, default=0), min(deadlines, default=0), probed, len(body))
        f'{row.link}{row.pages}{row.sites}'.encode()            # 链接里有写不进数据库的字：在这里就说存不下来
        return row, body, mark

    def save(self, packed):
        """存上了没有"""
        if packed is None:
            return False
        row, body, mark = packed

        def stale():
            old = self._rows.get(row.link)
            return mark < self._cleared[self._favorite(row)] or bool(old and old.at > row.at)

        with self._index:
            if stale():
                return False
            recent = self._recent.get(row.link)
            if recent and recent[0].at <= row.at:
                del self._recent[row.link]
            if not self._minutes() and not self._favorite(row):
                if row.link in self._recent:
                    return False
                # 不用于普通解析，也不写盘。避免长批次无上限地多占内存。
                self._recent[row.link] = packed
                while sum(p[0].size for p in self._recent.values()) > 6 << 20:
                    del self._recent[next(iter(self._recent))]
                return False

        def work(db):
            with self._index:
                if stale():
                    return False
            db.execute('INSERT OR REPLACE INTO works VALUES (?,?,?,?,?,?,?,?,?,?)', (*row[:-1], body))
            if mark < self._cleared[self._favorite(row)]:
                db.rollback()
                return False
            db.commit()  # 提交成功以后才让界面读到。等磁盘期间也可能已经点过清理。
            with self._index:
                if stale():
                    self._toss([row.link])
                    return False
                self._add(row)
                self._gone.discard(row.link)
                return True
        if not self._run(work, False):
            return False
        starred = self._favorite(row)
        if sum(r.size for r in list(self._rows.values()) if self._favorite(r) == starred) > (FAVORITE_MOST if starred else MOST):
            self.sweep()
        return True

    def put(self, *args, **kw):
        return self.save(self.pack(*args, **kw))

    def _toss(self, links):
        with self._index:
            for link in links:
                self._cut(link)
            self._gone.update(links)

    def forget(self, site=''):
        """这个网站的登录变了（登录、退出、换账号）：看得到的可能不一样了，都重新解析。空的是全部"""
        key = host_key(site)
        with self._index:
            self.mark += 1
            self._cleared = [self.mark, self.mark]
            self._recent.clear()
            self._toss([r.link for r in self._rows.values() if not site or key in r.logins()])

    def drop(self, *urls):
        """这几个链接、作品的旧结果不能再用。删历史不影响这里。"""
        gone = set(map(link_key, urls))
        with self._index:
            self._recent = {k: p for k, p in self._recent.items() if gone.isdisjoint(self._names_of(p[0]))}
            self._toss([r.link for r in self._rows.values() if not gone.isdisjoint((r.link, *r.pages.split('\n')))])

    def sweep(self):
        """到时间的清掉；占得太多了，从最早的开始清。没有要清的不碰磁盘。删文件里的要等磁盘，这时候不能拿着 _index：界面线程在等它"""
        gone, total = [], [0, 0]
        with self._index:
            self._recent = {k: p for k, p in self._recent.items() if time.time() - p[0].at < HOUR}
        for row in sorted(list(self._rows.values()), key=lambda r: -r.at):
            starred = self._favorite(row)
            if not self._alive(row) or total[starred] + row.size > (FAVORITE_MOST if starred else MOST):
                gone.append(row)
            else:
                total[starred] += row.size
        with self._index:
            self._toss([r.link for r in gone if self._rows.get(r.link) is r])

        def work(db):
            with self._index:
                taken.update(self._gone)
                self._gone.clear()
            db.executemany('DELETE FROM works WHERE link=?', [(link,) for link in taken])
            return True
        taken = set()
        if self._gone and not self._run(work, False):           # 盘正忙，没删成：过一会儿再删。这期间又解析了一次的是新的，不能跟着删
            with self._index:
                self._gone.update(taken - set(self._rows))
