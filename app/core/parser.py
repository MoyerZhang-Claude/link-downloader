"""解析"""
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from .. import collection, explain, core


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


def needs_queue(url):
    """这个链接要单独排队慢慢解析（抖音，见 extractors.needs_queue）。解析内核还没加载时不为了这个去加载它。"""
    if 'douyin.com' not in url or 'qishui.douyin.com/' in url or 'music.douyin.com/' in url:        # 汽水音乐不用排
        return False
    ex = sys.modules.get('app.extractors')
    return ex is None or ex.needs_queue(url)


class Parser:
    """在线程池里解析链接；播放列表会展开成多个视频。"""

    def __init__(self, get_settings, log, workers=4):
        self.get_settings = get_settings
        self.log = log
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='parse')
        self.slow = ThreadPoolExecutor(max_workers=2, thread_name_prefix='parse-slow')

    def submit(self, url, on_result, on_error, on_expand=None, probe=True, on_status=None, extra=None, wanted=None):
        """on_status(url, 文字)：解析前要等一会儿的准备工作（如第一次解析 YouTube 时下载组件）显示在卡片上。
        wanted()：轮到它时还要不要（卡片可能已经被移除了）。on_error(链接, explain.Why, 原始报错)。
        extra：网页嗅探到的资源地址，解析 / 下载时要带上浏览器里那个页面的东西：
               {'headers': 请求头, 'cookies': [Cookie], 'title': 页面标题, 'page': 页面地址, 'id': 稳定的 ID}"""
        slow = needs_queue(url)
        if slow and on_status:
            on_status(url, '排队中（抖音不能解析得太快）')

        def fail(url, msg, raw):
            if isinstance(msg, explain.Why):
                on_error(url, msg, raw)
                return
            msg = core.parse_message(msg, raw)
            try:
                why = explain.explain(url, msg, raw, self.get_settings(), core.login_saved, self.log)
            except Exception as e:  # noqa: BLE001 - 说明没拼出来：至少把报错告诉用户，不能让卡片一直停在「正在解析」
                self.log('warning', f'整理失败原因时出错：{e!r}')
                why = explain.Why(msg)
            on_error(url, why, raw)

        def run():
            if wanted and not wanted():
                return
            if slow and on_status:
                on_status(url, '')
            try:
                self._run(url, on_result, fail, on_expand, probe, on_status, extra, wanted)
            except Exception as e:  # noqa: BLE001 - 没料到的错误也要告诉用户，不能让卡片一直停在「正在解析」
                fail(url, *core.friendly_error(e, url))
        (self.slow if slow else self.pool).submit(run)

    def _run(self, url, on_result, on_error, on_expand, probe=True, on_status=None, extra=None, wanted=None):
        settings = self.get_settings()
        logger = core._Logger(self.log)
        extra = extra or {}
        if not extra and self._bili_list(url, settings, on_expand, on_error, on_status):
            return
        if not extra and 'pixiv.net' in url.lower() and self._pixiv(url, settings, on_result, on_expand, on_error, on_status, wanted):
            return
        core.ensure_js_runtime(url, settings, (lambda text: on_status(url, text)) if on_status else None, self.log)
        core.site_cookies_fresh(url, self.log)       # 用内置浏览器登录过这个网站：Cookie 有一阵没读了就先刷新
        opts = core.base_options(settings, logger)
        opts['extract_flat'] = 'in_playlist'
        opts['writesubtitles'] = True      # 只取字幕/弹幕列表，不会下载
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
            entries = [e for e in (info.get('entries') or []) if e]
            if not entries:
                on_error(url, '播放列表为空', '')
                return
            refs = []
            for e in entries:
                if e.get('formats') or (e.get('url') and e.get('_type', 'video') == 'video'):
                    # 已经是完整视频（如一条推文里的多个视频、抖音图集）：直接作为结果
                    on_result(url, self._make(url, core.yt().YoutubeDL.sanitize_info(e, True), settings))
                elif e.get('url'):
                    refs.append(e)
            col = collection.from_playlist(dict(info, entries=refs)) if refs else None
            if col:
                col['platform'] = core.platform_name(info)
            if col and on_expand:
                on_expand(url, col)         # 交给界面弹出选集窗口，用户勾选后再逐个解析
            elif not refs and not any(e.get('formats') for e in entries):
                on_error(url, '无法展开播放列表', '')
            return
        if extra:
            # 直接给地址解析出来的标题是文件名（index、master…），ID 也容易撞：换成页面标题和按地址算的稳定 ID
            info = dict(info, **{k: v for k, v in (('title', extra.get('title')), ('id', extra.get('id')),
                                                 ('webpage_url', extra.get('page'))) if v})
            if info.get('is_live'):
                info['vd_title'] = info['title']
            core._apply_sniff_hint(info, extra)
        video = self._make(url, core.yt().YoutubeDL.sanitize_info(info, True), settings, logger.locked_formats)
        if not settings.show_hdr and not any(o.kind == 'video' for o in video.options) and core.hdr_only(video.info):
            on_error(url, core.HDR_ONLY_MSG, '')
            return
        if probe:      # 从选集里加入的视频不用再查一遍所属合集
            video.collection = collection.probe(info, url, lambda u: self._flat(u, settings))
        on_result(url, video)

    def _pixiv(self, url, settings, on_result, on_expand, on_error, on_status, wanted):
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
                    on_result(url, self._make(url, info, settings))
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
    def _flat(url, settings):
        opts = {**core.base_options(settings, core._Logger()), 'extract_flat': True, 'noplaylist': False,
                'playlistend': collection.MAX_ENTRIES}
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
