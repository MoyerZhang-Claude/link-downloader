"""错误提示"""
from dataclasses import dataclass, field
import errno
import logging
import os
import re
import urllib.parse
from .. import bilibili, fastdl, fragfix, core
from ..config import ROOT, ffmpeg_dir
from ..login_check import QISHUI


FORMAT_GONE = '所选清晰度已不可用，请重新解析'
FILE_LOCKED = '文件被别的程序占用（多半是杀毒软件在检查刚下好的文件，或者播放器开着它）：稍等一下再点重试'
NO_WRITE_ACCESS = '没有权限写入下载文件夹：换一个下载文件夹试试，或者看看文件是不是被设成了只读'

DISK_FULL = '磁盘空间不足'
FILE_TOO_BIG = '文件太大，超出磁盘支持的大小'
DISK_ERROR = '写入磁盘失败：请检查保存位置和磁盘连接'
PLACE_AWAY = '保存位置打不开（盘没插好、没解锁，或者网络盘没连上）'
NO_PLACE = PLACE_AWAY + '：弄好以后点重试'        # 下到一半断开的要从头下，别说「会接着下」

NETWORK_FAIL = '网络连接失败：请检查网络或代理设置'
# 国内要开代理（VPN）才能连上的网站：连不上时直接这么说（以前只说「网络连接失败」，很多人不知道要开代理）
NEED_PROXY = ('网络连接失败：这个网站在国内要开代理（VPN）才能连上，请确认代理已打开、节点能用后重试'
              '（也可以在 设置 → 网络与登录 里填代理地址）')
_PROXY_HOST_RE = re.compile(
    r'(?:^|\.)(?:youtube\.com|youtu\.be|youtube-nocookie\.com|googlevideo\.com|google\.com|x\.com|twitter\.com|twimg\.com|'
    r'tiktok\.com|tiktokv\.com|instagram\.com|facebook\.com|fb\.watch|threads\.net|reddit\.com|redd\.it|'
    r'vimeo\.com|twitch\.tv|dailymotion\.com|soundcloud\.com|pixiv\.net|nicovideo\.jp|bilibili\.tv|'
    r't\.me|telegram\.org|telegram\.me|mega\.nz|mega\.io|mypikpak\.com|bsky\.app|tumblr\.com|pinterest\.com)$', re.I)
# X（推特）：「可能含有敏感内容」的推文没登录拿不到视频，yt-dlp 只说找不到视频 / 要登录（反馈里 3 人 7 条）
X_SENSITIVE = ('这条推文的视频要登录 X 才能看（多半是要点「显示敏感内容」的推文）：在 设置 → 网络与登录 里登录 X，'
               '并在 X 的「设置 → 隐私和安全 → 你看到的内容」里打开「显示可能含有敏感内容的媒体」，再重试')
_X_HOST_RE = re.compile(r'(?:^|\.)(?:x\.com|twitter\.com)$', re.I)

YUANBAO_PAGE = '腾讯元宝网页'


def _ffmpeg():
    """正在用的 ffmpeg 在软件文件夹里的哪儿。每一版放在自己的文件夹里，更新以后位置会变，把旧的加进信任不管用"""
    d = ffmpeg_dir()
    return os.path.join(os.path.relpath(d, ROOT), 'ffmpeg.exe') if d else 'ffmpeg.exe'


# 按顺序决定短提示和解析卡片。登录、X 敏感内容、内核过期等可以同时命中。
@dataclass(frozen=True)
class Rule:
    key: str
    pattern: str
    hint: str = ''
    head: str = ''
    body: str = ''
    tags: tuple = ()
    regex: re.Pattern = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, 'regex', re.compile(self.pattern, re.I))


RULES = (
    Rule('full', r'No space left|disk (?:is )?full|磁盘空间不足|\[Errno 28\]|\[WinError (?:39|112)\]', DISK_FULL),
    Rule('size', r'File too large|文件太大|\[Errno 27\]|\[WinError 223\]', FILE_TOO_BIG),
    Rule('io', r'Input/output error|\[Errno (?:5|19)\]|\[WinError (?:21|1117|1167)\]', DISK_ERROR),
    Rule('unsupported', r'Unsupported URL', '暂不支持这个网站/链接'),
    Rule('format', r'Requested format is not available', FORMAT_GONE, tags=('old',)),
    Rule('offline', r'(?:not|isn.t) (?:currently )?live|is offline', '现在没有在直播：等开播了再解析'),
    Rule('soon', r'live event will begin|Premieres? (?:in|will)|will begin (?:in|shortly)', '还没有开始播（预告）：等开播 / 首播以后再解析'),
    Rule('ended', r'live (?:event has ended|stream recording is not available)', '直播已经结束了，没有能下载的回放（有的要等网站处理一阵才出来）'),
    Rule('lock', r'WinError 32|being used by another process|另一个程序正在使用此文件', FILE_LOCKED),
    Rule('blocked', r'(?:Pre|Post)processing:.*Permission denied',
         '下载完了，但 ffmpeg 往下载文件夹里写不了文件，没法合并：多半是安全软件拦了它，或者开了 Windows 的「受控制的文件夹访问」。'
         f'把软件文件夹里的 {_ffmpeg()} 加进信任，再点重试（软件更新以后要重新加一次）；或者换一个下载文件夹，重新下载'),
    Rule('access', r'\[WinError 5\]|\[Errno 13\]', NO_WRITE_ACCESS),
    Rule('bot', r'not a bot', 'YouTube 暂时拦截了当前网络（多半是代理 / VPN 节点被风控）：换一个节点后重试；经常出现的话，在 设置 → 网络与登录 里登录 YouTube', tags=('login', 'yt')),
    Rule('limited', r'rate-limited by YouTube|captcha challenge before playback',
         'YouTube 暂时拦截了当前网络（多半是代理 / VPN 节点被风控）：换一个节点后重试；经常出现的话，在 设置 → 网络与登录 里登录 YouTube', tags=('yt',)),
    Rule('login', r'Log ?in|login|logged|sign in|cookies|authentication|premium member|会员',
         '该内容需要登录：在 设置 → 网络与登录 里登录这个网站', tags=('login', 'x')),
    Rule('private', r'Private video', '视频为私密内容：需要用有权限的账号登录（设置 → 网络与登录）', tags=('login',)),
    Rule('member', r'age.?restrict|members.only', tags=('login', 'x')),
    Rule('yuanbao', YUANBAO_PAGE, tags=('login',)),
    Rule('ambiguous', r'may be deleted or geo.?restricted', '视频可能已经删除，或者这个地区看不了', '视频可能已经删除，或者这个地区看不了', '在浏览器里打开这个链接，看看视频还在不在。'),
    Rule('geo', r'geo.?restrict|not available in your (?:country|region)|in your country',
         '地区限制：请尝试更换代理节点', '这个地区看不了', '视频限制了地区：把代理 / VPN 换成能看这个视频的国家，再点「重试」。'),
    Rule('drm', r'DRM', '这个视频加了密（DRM 版权保护），下不了'),
    Rule('ip', r'IP address is blocked|blocked from accessing',
         '网站不让当前的网络看这个视频：换一个代理 / VPN 节点再试（TikTok 用美国、日本、新加坡的，香港的不行）', '网站不让当前的网络看这个视频', '多半是代理 / VPN 节点的地区不对：换一个节点再点「重试」（TikTok 用美国、日本、新加坡的，香港的不行）。'),
    # 剪一段是从头剪的，没有断点可接（ffdl.py）
    Rule('cut', r'section cut short(?!.*HTTP Error 5)', '服务器给的数据不完整（传到一半就断开），接着要了几次还是这样：过一会儿再点重试，一直这样就换一个清晰度'),
    Rule('empty', r'nothing in this section', '这一段里什么也没有：开头可能超过了视频的结尾，或者服务器不让从中间读。看一下视频有多长，或者先下载整个视频'),
    Rule('partial', r'bytes read, \d+ more expected|IncompleteRead', '服务器给的数据不完整（传到一半就断开），重试了多次还是这样：点重试会从断点接着下，一直这样就换一个清晰度'),
    Rule('403', r'HTTP Error 403|Forbidden',
         '服务器拒绝访问 (403)：可以稍后重试，或在 设置 → 网络与登录 里登录这个网站', '网站不让访问（403）', '过一会儿再点「重试」{node}。', tags=('maybe',)),
    Rule('404', r'HTTP Error 404', '资源不存在 (404)', '没有找到这个页面（404）', '链接可能复制得不完整，或者视频已经删了。在浏览器里打开这个链接看看；能看到视频的话，点「分享」重新复制一次。'),
    Rule('410', r'HTTP Error 410', '这个视频已经删除（410）', '这个视频已经删除（410）', ''),
    Rule('429', r'HTTP Error 429|Too Many Requests', '请求过于频繁 (429)，请稍后再试', '请求太频繁，网站暂时不让访问（429）', '等几分钟再点「重试」{node}。'),
    Rule('401', r'HTTP Error 401|\bUnauthorized\b', '该内容需要登录：在 设置 → 网络与登录 里登录这个网站', tags=('login',)),
    Rule('412', r'HTTP Error 412', '请求太频繁，被网站拦下了 (412)：等几分钟再重试', '解析得太频繁，被网站拦下了（412）', '等几分钟再点「重试」{node}。'),
    Rule('5xx', r'HTTP Error 5\d\d', '网站的服务器出错了：过一会儿再重试', '网站的服务器出错了', '不是软件的问题：过一会儿再点「重试」。在浏览器里也打不开的话，就是网站那边坏了。', tags=('retry',)),
    Rule('4xx', r'HTTP Error 4\d\d', '网站不让访问：过一会儿再重试', '网站不让访问', '链接可能复制得不完整：在浏览器里打开看看，能看到视频的话，点「分享」重新复制一次{node}。', tags=('maybe',)),
    Rule('network', r'timed out|Timeout|Connection|getaddrinfo|Network|SSL|EOF occurred|ProxyError|Unable to download',
         'NETWORK_FAIL', tags=('retry',)),
    Rule('processing', r'(?:Pre|Post)processing:.*Conversion failed!', '下载完了，但是合并 / 转换没有成功：点重试会接着处理，不用重新下'),
    Rule('ffmpeg', r'ffmpeg|ffprobe', 'ffmpeg 处理失败（请确认程序目录下的 ffmpeg 文件夹完整）'),
    Rule('missing', r'unavailable|has been (?:removed|deleted)|was deleted|not available|no longer (?:available|exist)|does not exist|doesn.t exist|已删除|不存在',
         '视频不可用（可能已删除、私密或地区限制）', '这个视频看不了', '可能已经删除、设成了私密，或者当前的地区不能看。在浏览器里打开这个链接看看{node2}。', tags=('maybe',)),
    Rule('structure', r'\b\w*(?:Type|Key|Index|Attribute|Value|Assertion)Error\b|object is not|object has no attribute|list index out of range',
         '', '没有解析出来', '网站给的内容和平时不一样：链接可能不对、视频可能已经删了，也可能是网站改版了。在浏览器里打开这个链接看看。', tags=('maybe',)),
    Rule('outdated', r'nsig|n-sig|signature|Unable to extract|No video formats found|Failed to (?:parse|extract)|please report this issue|challenge solving failed|player response',
         tags=('old',)),
    Rule('hidden', r'NSFW|sensitive|No video could be found|Video #\d+ is unavailable', tags=('x',)),
)


def matching(raw):
    return (r for r in RULES if r.regex.search(raw or ''))


def _patterns(tag):
    return '|'.join(r.pattern for r in RULES if tag in r.tags)


# 保留旧模块导出名，全部由上表生成。
YT_BLOCK = _patterns('yt')
_ERROR_HINTS = [(r.pattern, r.hint) for r in RULES if r.hint]
_LOGIN_RE = re.compile(_patterns('login'), re.I)
_OUTDATED_RE = re.compile(_patterns('old'), re.I)
_X_HIDDEN_RE = re.compile(_patterns('x'), re.I)
HINTS = {h for _, h in _ERROR_HINTS} | {NETWORK_FAIL, NEED_PROXY, X_SENSITIVE}


def looks_outdated(raw):
    return bool(raw and _OUTDATED_RE.search(raw) and not re.search(r'not a bot|Sign in to confirm', raw, re.I))


def _url_host(url):
    try:
        return (urllib.parse.urlsplit(url or '').hostname or '').lower()
    except ValueError:
        return ''


def needs_login(raw):
    """这个报错是不是「要登录才能看」一类（卡片上给「去登录」按钮用）"""
    return bool(raw) and bool(_LOGIN_RE.search(raw))


def site_cookies_fresh(url, log=None, force=False):
    """解析 / 下载之前：这个网站是用内置浏览器登录的话，Cookie 有一阵没读了就从浏览器再读一次（见 site_login.py）。
    返回是否重新读了。只有 Windows 电脑版有内置浏览器。"""
    if os.name != 'nt':
        return False
    try:
        from .. import site_login
        return site_login.ensure_fresh(url, force)
    except Exception as e:  # noqa: BLE001 - 刷新失败就用上次保存的
        if log:
            log('warning', f'从内置浏览器刷新登录信息失败：{e}')
        return False


def site_logged_in(url):
    if os.name != 'nt':
        return False
    try:
        from .. import site_login
        site = site_login.for_url(url)
        return bool(site and site_login.logged_in(site.key))
    except Exception as fallback:  # noqa: BLE001
        logging.getLogger(__package__).info('查询登录状态失败：%s', type(fallback).__name__)
        return False


def login_saved(key):
    """保存过这个网站（主域名）的登录信息没有：浏览器 / App 里登录的、导入的、B站扫码的。只看有没有，不管还有没有效"""
    if key == 'bilibili.com':
        return bool(bilibili.load_cookies())
    names = core.cookie_file_names()
    return key in names or core.SITE_PREFIX + key in names


def friendly_error(exc, url=None):
    """把报错换成用户看得懂的话，返回 (提示, 原始报错)。给了链接时按网站补充说明（要代理的网站、X 敏感内容）。"""
    msg = re.sub(r'\x1b\[[0-9;]*m', '', str(exc)).strip()
    msg = re.sub(r'^ERROR:\s*', '', msg)
    raw = msg
    # yt-dlp 有时只在内层保留了系统错误。先用错误码，外面包了一层网络提示也能认出来。
    cause, seen = exc, set()
    while isinstance(cause, BaseException) and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, OSError):
            win = getattr(cause, 'winerror', None)
            if cause.errno == errno.ENOSPC or win in (39, 112):
                return DISK_FULL, raw
            if cause.errno == errno.EFBIG or win == 223:
                return FILE_TOO_BIG, raw
            if cause.errno in (errno.EIO, errno.ENODEV, errno.ENXIO) or win in (21, 1117, 1167):
                return DISK_ERROR, raw
        cause = cause.__cause__ or (None if cause.__suppress_context__ else cause.__context__)
    # 自定义提取器抛出的中文提示直接使用（「[DouyinShare] 编号: 中文提示」）。方括号里必须是提取器名：
    # 中文 Windows 的网络报错里有「[WinError 10061] 由于目标计算机积极拒绝，无法连接。」，不能当成提示原样显示
    m = re.search(r'\[[A-Za-z][\w:.-]*\]\s*(?:[A-Za-z0-9_-]+:)?\s*([^\x00-\x7f].*)$', msg)
    if m and re.search(r'[一-鿿]', m.group(1)):
        return m.group(1).split('; please report')[0].strip(), raw
    for text in (fragfix.TOO_MANY, fragfix.CHANGED, fragfix.LOCKED, fastdl.PAGE_TEXT):
        if text in msg:
            return text, raw
    host = _url_host(url)
    if host and _X_HOST_RE.search(host) and _X_HIDDEN_RE.search(msg) and not re.search(r'timed out|getaddrinfo|ProxyError', msg):
        return X_SENSITIVE, raw
    for rule in matching(msg):
        if hint := rule.hint:
            if hint == 'NETWORK_FAIL':
                hint = NEED_PROXY if host and _PROXY_HOST_RE.search(host) else NETWORK_FAIL
            if host in QISHUI and '里登录' in hint:        # 汽水音乐没有登录的地方
                hint = next(r.hint for r in RULES if r.key == '4xx')
            return hint, raw
    return (msg[:120] + '…' if len(msg) > 120 else msg) or '未知错误', raw


def worth_retry(msg, raw):
    """解析失败：多半再试一次就好了（偶发的超时、断连，服务器一时出错）"""
    rule = next((r for r in matching(raw) if r.hint), None)
    return bool(rule and 'retry' in rule.tags and (rule.key == '5xx' or msg.startswith('网络连接失败')))


def retry_reason(text):
    """正在重试时给用户看的原因（卡片上「服务器没响应，正在重试（3/10）」）"""
    m = re.search(r'HTTP Error (\d{3})', text or '')
    if m:
        return {'429': '请求太频繁'}.get(m.group(1), f'服务器出错（{m.group(1)}）' if m.group(1) >= '500' else f'服务器拒绝（{m.group(1)}）')
    if re.search(r'more expected|IncompleteRead', text or ''):
        return '传到一半断开'
    if re.search(r'Read timed out|read operation timed out|Operation timed out', text or '', re.I):
        return '服务器没响应'
    return '连接断开'


OUTDATED_TEXT = '网站可能改版了：更新解析内核后才能解析'
OUTDATED_LATEST_TEXT = '网站可能改版了，最新的解析内核也还解析不了，过几天再试'     # 手机卡片上最多 3 行


def parse_message(msg, raw):
    """解析失败时卡片上的话。解析时还没选清晰度，「所选清晰度已不可用」说不通：解析时报
    Requested format is not available，多半是内核过期、网站只给了几张预览图。报错像是内核过期、
    又没有更具体的中文提示（要登录、403、网络…）时，直接说要更新内核。"""
    if core.looks_outdated(raw) and (msg == FORMAT_GONE or not re.search(r'[一-鿿]', msg)):
        return OUTDATED_TEXT
    return msg
