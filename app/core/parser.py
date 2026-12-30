"""解析"""
import math
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from .. import collection, explain, core, human_check, pacing
from ..history import video_key


@dataclass
class ParsedVideo:
    url: str
    info: dict
    title: str
    platform: str
    duration: float
    uploader: str
    options: list
    locked: str = ''       # 需要登录/会员才能获取的清晰度（B站）
    collection: dict = None    # 所属的合集/分P/播放列表（见 collection.py）
    cached: float = 0          # 直接用了上次读到的（parse_cache.py）：那是什么时候解析的。0 = 刚去网站读的


def needs_queue(url):
    """这个链接要单独排队慢慢解析（抖音，见 extractors.needs_queue）。解析内核还没加载时不为了这个去加载它。"""
    if 'douyin.com' not in url or 'qishui.douyin.com/' in url or 'music.douyin.com/' in url:        # 汽水音乐不用排
        return False
    ex = sys.modules.get('app.extractors')
    return ex is None or ex.needs_queue(url)


def try_now(urls):
    """用户自己点了再试这几个：里面有抖音、快手的，前面碰到人机验证、没拿到时歇着的就不接着歇（extractors.try_now）"""
    ex = sys.modules.get('app.extractors')
    for key in {human_check.key_of(u) for u in urls} if ex else ():
        ex.try_now(key)


def moved():
    """换了网络：在原来那个网络上要人机验证、歇着的都不算数了（extractors.moved）"""
    if ex := sys.modules.get('app.extractors'):
        ex.moved()


def at_hand(url):
    """网站正要人机验证，这个链接也照样解析得出来（extractors.at_hand）"""
    ex = sys.modules.get('app.extractors')
    return bool(ex and ex.at_hand(url))


def verified(key, cookies, logged=False, at=''):
    """用户自己在网页里做完了人机验证（extractors.verified）"""
    return core.yt().extractors.verified(key, cookies, logged, at)


@dataclass
class _Job:
    """队里的一个链接（见 Parser._line）"""
    url: str
    many: int
    run: object
    wanted: object
    on_status: object
    text: str = ''

    def say(self, text):
        if text != self.text:
            self.text = text
            if self.on_status:
                self.on_status(self.url, text)


class Parser:
    """在线程池里解析链接；播放列表会展开成多个视频。"""

    def __init__(self, get_settings, log, workers=4):
        self.get_settings = get_settings
        self.log = log
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='parse')
        self.slow = ThreadPoolExecutor(max_workers=2, thread_name_prefix='parse-slow')
        self.quick = ThreadPoolExecutor(max_workers=1, thread_name_prefix='parse-kept')     # 读留着的，不和正在解析的抢位置；一个一个读，出来的先后不乱
        self._lines, self._lock = {}, threading.Lock()      # {网站: 排着的链接}，见 _line
        self.cache = None           # 解析过的链接留着的那一份（parse_cache.ParseCache），没有就每次都去问网站

    def _line(self, site, jobs):
        """一次加进来很多个时，一个网站一队，隔一会儿轮到一个（隔多久、要不要等前一个完，见 pacing.py）。
        全部解析完了才没有这条线程：最后一个还没完时又加进来的，也得等它"""
        busy, done = 0, threading.Event()

        def run(job):
            nonlocal busy
            try:
                job.run()
            finally:
                with self._lock:
                    busy -= 1
                done.set()
        while True:
            done.clear()
            with self._lock:
                for job in [j for j in jobs if j.wanted and not j.wanted()]:        # 卡片移除了的不占时间
                    jobs.remove(job)
                if not jobs and not busy:
                    del self._lines[site]
                    return
                job = jobs[0] if jobs else None
            left = pacing.turn(job.url, site, job.many, self.get_settings().parse_gap, busy) if job else 1
            with self._lock:
                if not left:
                    jobs.popleft().say('')
                    busy += 1
                for i, j in enumerate(jobs, busy):
                    j.say(f'排队中，前面还有 {i} 个' if i else f'{math.ceil(left)} 秒后开始解析')
            if left:
                done.wait(min(left, 1))
            else:
                threading.Thread(target=run, args=(job,), name='parse-line', daemon=True).start()

    def recall(self, url, on_result, on_missing, probe=True, wanted=None, fresh=False):
        """解析过、结果还留着的（self.cache.has）：在后台读出来，不排队。清晰度按现在的设置重新列。
        on_missing()：正好到时间清掉了、登录变了、读不出来，要照常去解析"""
        def run():
            if wanted and not wanted():
                return
            videos = []
            try:
                settings, kept = self.get_settings(), self.cache.get(url, probe, fresh)
                for info, locked in kept.videos if kept else ():
                    video = self._make(url, info, settings, locked)
                    video.cached, video.collection = kept.at, collection.kept(kept.col, kept.at, url)
                    if not core.needs_hdr(video.info, video.options, settings.show_hdr):
                        videos.append(video)
            except Exception as e:  # noqa: BLE001 - 换了版本、存着的对不上：当成没有
                self.log('warning', f'上次的解析结果用不了，重新解析：{type(e).__name__}')
                videos = []
            for video in videos:
                on_result(url, video)
            if not videos:
                on_missing()
        self.quick.submit(run)

    def submit(self, url, on_result, on_error, on_expand=None, probe=True, on_status=None, extra=None, wanted=None, line=None, on_begin=None, private=False, only=''):
        """on_status(url, 文字)：解析前要等一会儿的准备工作（如第一次解析 YouTube 时下载组件）显示在卡片上。
        wanted()：轮到它时还要不要（卡片可能已经被移除了）。on_begin()：轮到了，开始解析，返回 False 是正好又不要了。on_error(链接, explain.Why, 原始报错)。
        line：一次加进来很多个时，排在哪个网站的队里、那一队有几个（pacing.plan 给的）；('', 0) 或 None 是不用排。
        private：私密收藏里的，结果不留。only：一条链接里有好几个视频，重新解析的是其中哪一张卡片上的（history.video_key），别的卡片都在，不用再给。
        extra：网页嗅探到的资源地址，解析 / 下载时要带上浏览器里那个页面的东西：
               {'headers': 请求头, 'cookies': [Cookie], 'title': 页面标题, 'page': 页面地址, 'id': 稳定的 ID}"""
        site, many = line or ('', 0)
        slow = not site and needs_queue(url)
        if slow and on_status:
            on_status(url, '排队中（抖音不能解析得太快）')

        def fail(url, why, raw):
            if not isinstance(why, explain.Why):
                msg = core.parse_message(why, raw)
                try:
                    why = explain.explain(url, msg, raw, self.get_settings(), core.login_saved, self.log)
                except Exception as e:  # noqa: BLE001 - 说明没拼出来：至少把报错告诉用户，不能让卡片一直停在「正在解析」
                    self.log('warning', f'整理失败原因时出错：{e!r}')
                    why = explain.Why(msg)
            if self.cache is not None and not explain.passing(why, raw):        # 作品没有了、看不了了：上次解析的那一份也不能再用
                self.cache.drop(url)
                self.cache.sweep()
            on_error(url, why, raw)

        def run():
            if wanted and not wanted():
                return
            if on_begin and on_begin() is False:
                return
            if slow and on_status:
                on_status(url, '')
            try:
                self._run(url, on_result, fail, on_expand, probe, on_status, extra, wanted, bool(site) or not probe, private, only)
            except Exception as e:  # noqa: BLE001 - 没料到的错误也要告诉用户，不能让卡片一直停在「正在解析」
                fail(url, *core.friendly_error(e, url))
        if not site:
            (self.slow if slow else self.pool).submit(run)
            return
        with self._lock:
            jobs, job = self._lines.get(site), _Job(url, many, run, wanted, on_status)
            if jobs is not None:
                job.say(f'排队中，前面还有 {len(jobs) + 1} 个')
                jobs.append(job)
                return
            self._lines[site] = jobs = deque([job])
        threading.Thread(target=self._line, args=(site, jobs), name='parse-line', daemon=True).start()

    def _run(self, url, on_result, on_error, on_expand, probe=True, on_status=None, extra=None, wanted=None, more=False, private=False, only=''):
        """more：后面还有别的要解析（一次加进来很多个，或者从合集、主页里勾的）；private：不留一份；only：见 submit"""
        settings = self.get_settings()
        logger = core._Logger(self.log)
        extra = extra or {}
        cache = None if extra or private else self.cache
        since = None if cache is None else cache.begin()

        def done(videos, known=probe):
            """交给界面，再留一份。要留的先抄好：界面拿到以后会接着改它"""
            kept = None if cache is None or wanted and not wanted() else cache.pack(url, [(v.info, v.locked) for v in videos], videos[0].collection, known, since)
            mine = only and [v for v in videos if video_key(v.info) == only] or videos
            given = [v for v in mine if not core.needs_hdr(v.info, v.options, settings.show_hdr)]        # 关着「显示 HDR」、又只有 HDR 的不列，和手机一样
            for v in given:
                on_result(url, v)
            if kept:
                cache.save(kept)
            return given
        if not extra and self._bili_list(url, settings, on_expand, on_error, on_status):
            return
        if not extra and 'pixiv.net' in url.lower() and self._pixiv(url, settings, lambda video: done([video]), on_expand, on_error, on_status, wanted):
            return
        core.ensure_js_runtime(url, settings, (lambda text: on_status(url, text)) if on_status else None, self.log)
        core.site_cookies_fresh(url, self.log)       # 用内置浏览器登录过这个网站：Cookie 有一阵没读了就先刷新
        if cache is not None:
            since = cache.begin()
        opts = core.base_options(settings, logger)
        opts['extract_flat'] = 'in_playlist'
        opts.update(writesubtitles=True, vd_more=more)      # 只取字幕/弹幕列表，不会下载
        if extra.get('headers'):
            # 防盗链的网站要看 Referer / Origin：这些请求头会被 yt-dlp 记进每个格式里，下载时也带着
            opts['http_headers'] = dict(extra['headers'])
        refreshed = False

        def again(text):
            """YouTube 拦了一下，要再试了：卡片上说一声。在内置浏览器里登录过的，先重新读一次 Cookie（旧的可能已经被换掉了）"""
            nonlocal refreshed
            if wanted and not wanted():
                return False
            if on_status:
                on_status(url, text)
            if not refreshed and core.site_logged_in(url):
                refreshed = True
                core.site_cookies_fresh(url, self.log, force=True)
            return True
        for attempt in (1, 2, 3):
            try:
                info = core.extract(opts, url, extra.get('cookies') or (), self.log, again)
                break
            except Exception as e:  # noqa: BLE001 - 任何异常都要回到界面
                if wanted and not wanted():
                    return
                msg, raw = core.friendly_error(e, url)
                if '抖音主页' in raw:
                    on_error(url, msg, raw)
                    return
                # 网络偶发超时 / 断连、服务器一时出错：自动再试一次
                if attempt == 1 and core.worth_retry(msg, raw):
                    self.log('warning', f'解析 {url} 网络错误，重试中：{raw[:120]}')
                    time.sleep(1.5)
                    continue
                # 报「需要登录」而这个网站登录过：从内置浏览器重新读一次 Cookie 再试；还不行就去问网站登录还有没有效（explain.py）
                if (core.needs_login(raw) or msg == core.X_SENSITIVE) and not refreshed and core.site_logged_in(url):
                    refreshed = True
                    self.log('info', f'解析 {url} 提示需要登录，从内置浏览器刷新登录信息后重试')
                    if core.site_cookies_fresh(url, self.log, force=True):
                        continue
                on_error(url, msg, raw)
                return
        if info.get('_type') == 'playlist':
            entries, count = collection.playlist_items(info)
            if not entries:
                on_error(url, '播放列表为空', '')
                return
            videos, refs = [], []
            for e in entries:
                if e.get('formats') or (e.get('url') and e.get('_type', 'video') == 'video'):
                    # 已经是完整视频（如一条推文里的多个视频、抖音图集）：直接作为结果
                    videos.append(self._make(url, core.yt().YoutubeDL.sanitize_info(e, True), settings))
                elif e.get('url'):
                    refs.append(e)
            if refs:                        # 还要弹出选集的，每次都重新读
                cache = None
            given = videos and done(videos)
            col = collection.from_playlist(dict(info, entries=refs), original_count=count) if refs else None
            if col:
                col['platform'] = core.platform_name(info)
            if col and on_expand:
                on_expand(url, col)         # 交给界面弹出选集窗口，用户勾选后再逐个解析
            elif not refs and not given:
                on_error(url, core.HDR_ONLY_MSG if videos else '无法展开播放列表', '')
            return
        if extra:
            # 直接给地址解析出来的标题是文件名（index、master…），ID 也容易撞：换成页面标题和按地址算的稳定 ID
            info = dict(info, **{k: v for k, v in (('title', extra.get('title')), ('id', extra.get('id')),
                                                 ('webpage_url', extra.get('page'))) if v})
            if info.get('is_live'):
                info['vd_title'] = info['title']
            core._apply_sniff_hint(info, extra)
        video = self._make(url, core.yt().YoutubeDL.sanitize_info(info, True), settings, logger.locked_formats)
        if core.needs_hdr(video.info, video.options, settings.show_hdr):
            on_error(url, core.HDR_ONLY_MSG, '')
            return
        col = collection.probe(info, url, lambda u: self._flat(u, settings)) if probe else None     # 从选集里加入的视频不用再查一遍所属合集
        video.collection = col or None
        done([video], probe and col is not False)

    def _pixiv(self, url, settings, done, on_expand, on_error, on_status, wanted):
        """Pixiv 使用已登录的账号读取。权限不足时保留站点的提示，不转入网页视频嗅探。"""
        from .. import pixiv, pixiv_lists
        home = pixiv_lists.match(url)
        item = None if home else pixiv.match(url)
        if not (home or item):
            return False
        core.site_cookies_fresh(url, self.log)
        if on_status:
            on_status(url, '正在读取 Pixiv 主页…' if home else '正在读取 Pixiv 作品…')
        try:
            if home:
                if on_expand is None:
                    raise pixiv.PixivError('请在解析页打开 Pixiv 主页，勾选需要的作品')
                col = pixiv_lists.collection(home, settings)
                if not wanted or wanted():
                    on_expand(url, col)
            else:
                with pixiv.PixivClient(settings, should_stop=(lambda: not wanted()) if wanted else None) as client:
                    info = pixiv.resolve(client, item)
                if not wanted or wanted():
                    done(self._make(url, info, settings))
        except pixiv.PixivError as e:
            why = explain.Why(str(e))
            if isinstance(e, pixiv.PixivLoginRequired):
                act = explain.AGAIN if core.login_saved('pixiv.net') else explain.LOGIN
                why = explain.Why(str(e), '请在软件里登录 Pixiv，登录好会自动重新解析。', act, 'pixiv.net')
            if not wanted or wanted():
                on_error(url, why, str(e))
        return True

    def _bili_list(self, url, settings, on_expand, on_error, on_status=None):
        """B站 UP 主主页 / 收藏夹 / 合集 / 系列 / 稍后再看：自己读列表、弹选集窗口（yt-dlp 的这几个提取器慢、
        容易被风控，也看不到私密收藏夹）。返回 True 表示这个链接已经处理了。"""
        if on_expand is None or 'bilibili.com' not in url and 'b23.tv' not in url and 'bili2233.cn' not in url:
            return False
        from .. import bili_lists
        m = bili_lists.match(url)
        if m is None and bili_lists.is_short(url):
            m = bili_lists.match(bili_lists.resolve_short(url, settings.proxy))
        if m is None:
            return False
        if on_status:
            on_status(url, '正在读取 B站 列表…')
        try:
            col = bili_lists.collection(m, settings.proxy)
        except Exception as e:  # noqa: BLE001
            self.log('warning', f'读取 B站 列表失败 {url}：{e}')
            on_error(url, f'读取 B站 列表失败：{e}', str(e))
            return True
        if not col.get('entries') and len(col.get('sources') or []) <= 1:
            on_error(url, '这个列表是空的（或者全是音频 / 课程，不是视频）', '')
            return True
        on_expand(url, col)
        return True

    @staticmethod
    def _flat(url, settings, quick=False):
        """quick：手里已经有一份了，只是看看有没有变：连不上的（忘了开代理）不反复试，不然要等一两分钟"""
        opts = {**core.base_options(settings, core._Logger()), 'extract_flat': True, 'noplaylist': False,
                'playlistend': collection.MAX_ENTRIES}
        if quick:
            opts.update(socket_timeout=8, extractor_retries=0)
        with core.new_ydl(opts) as ydl:
            return ydl.extract_info(url, download=False)

    @staticmethod
    def _make(url, info, settings, locked=''):
        return ParsedVideo(
            url=url, info=info,
            title=info.get('title') or info.get('id') or url,
            platform=core.platform_name(info),
            duration=info.get('duration') or 0,
            uploader=info.get('uploader') or info.get('channel') or '',
            options=core.build_options(info, settings.codec_preference, hdr=settings.show_hdr),
            locked=locked,
        )
