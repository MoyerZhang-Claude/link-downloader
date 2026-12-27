"""登录到底成功没有、还有没有效：带着保存的登录信息去问网站「我是谁」。电脑版、手机版共用。

只看「保存过 Cookie」不算数：网站那边早就让它失效了，或者最关键的那条 Cookie 已经没了，以前照样显示「已登录」，
解析失败时用户分不清是没登录、登录过期，还是这个账号本来就看不了（2026-12 反馈）。
问的都是网站自己的网页平时也会打开的地址，只读、不改任何东西；同一份登录信息 10 分钟内不重复问。"""
import json
import re
import threading
import time
import urllib.parse
import zlib
from dataclasses import dataclass, replace

NONE, OK, BAD, SAVED = 'none', 'ok', 'bad', 'saved'     # 没登录过 / 有效 / 失效了 / 有登录信息，但没法确认有没有效
TTL = 600
TIMEOUT = 12

# 主域名: (名字, 这些域名的 Cookie 都属于它, 主域名上有其中一条就说明登录过的 Cookie)
SITES = {
    # YouTube 的登录在 google.com 上完成，再跳回 youtube.com：两个域名的 Cookie 都要
    'youtube.com': ('YouTube', ('youtube.com', 'google.com'), ('LOGIN_INFO', 'SAPISID', '__Secure-3PAPISID')),
    'tiktok.com': ('TikTok', ('tiktok.com',), ('sessionid',)),
    'x.com': ('X', ('x.com', 'twitter.com'), ('auth_token',)),
    'instagram.com': ('Instagram', ('instagram.com',), ('sessionid',)),
    'vimeo.com': ('Vimeo', ('vimeo.com',), ('vimeo',)),
    'facebook.com': ('Facebook', ('facebook.com',), ('c_user',)),
    'twitch.tv': ('Twitch', ('twitch.tv',), ('auth-token',)),
    'nicovideo.jp': ('niconico', ('nicovideo.jp',), ('user_session',)),
    'pixiv.net': ('Pixiv', ('pixiv.net',), ('PHPSESSID',)),
    'weibo.com': ('微博', ('weibo.com', 'weibo.cn', 'sina.com.cn'), ('SUB',)),
    'xiaohongshu.com': ('小红书', ('xiaohongshu.com',), ('web_session',)),
    'douyin.com': ('抖音', ('douyin.com',), ('sessionid',)),
    'reddit.com': ('Reddit', ('reddit.com',), ('reddit_session',)),
    # 微信视频号要借腾讯元宝的网页来解析（extractors.WeixinChannelsIE）
    'tencent.com': ('腾讯元宝', ('tencent.com',), ('hy_token',)),
    'bilibili.com': ('B站', ('bilibili.com',), ('SESSDATA',)),
}
# 不用登录、或者没有单独处理登录的网站：只是为了说话时用它的名字
_NAMES = {'kuaishou.com': '快手', 'pinterest.com': 'Pinterest', 'threads.net': 'Threads', 'threads.com': 'Threads', 'zhihu.com': '知乎',
          'baidu.com': '百度', 'ixigua.com': '西瓜视频', 'acfun.cn': 'AcFun', 'dailymotion.com': 'Dailymotion',
          'soundcloud.com': 'SoundCloud', 'google.com': '谷歌', 'bsky.app': 'Bluesky', 'tumblr.com': 'Tumblr', 'qq.com': 'QQ'}
_SHORT = {'youtu.be': 'youtube.com', 'b23.tv': 'bilibili.com', 'bili2233.cn': 'bilibili.com', 'bilibili.tv': 'bilibili.com',
          'fb.watch': 'facebook.com', 'redd.it': 'reddit.com', 't.co': 'x.com', 't.cn': 'weibo.com',
          'xhslink.com': 'xiaohongshu.com', 'xhslink.cn': 'xiaohongshu.com', 'rednote.com': 'xiaohongshu.com'}
_CHANNELS_RE = re.compile(r'https?://(?:weixin\.qq\.com/sph/|channels\.weixin\.qq\.com/)', re.I)
# 两段式的公共后缀（a.example.co.uk 的主域名是 example.co.uk，不是 co.uk）
_SUFFIX2 = {'co.uk', 'org.uk', 'ac.uk', 'com.cn', 'net.cn', 'org.cn', 'gov.cn', 'edu.cn', 'com.hk', 'com.tw', 'co.jp', 'ne.jp', 'or.jp',
            'co.kr', 'com.au', 'com.br', 'com.sg', 'co.in', 'com.mx', 'com.tr', 'com.ru'}


@dataclass(frozen=True)
class Login:
    """key：主域名；name：给用户看的名字；state：见上面四种；who：账号名（问得到的话）；offline：没连上，所以没法确认"""
    key: str
    name: str
    state: str = NONE
    who: str = ''
    offline: bool = False
    when: float = 0.0
    detail: str = ''

    @property
    def text(self):
        if self.state == OK:
            return '登录有效' + (f'（{self.who}）' if self.who else '')
        if self.state == BAD:
            return '登录已失效，请重新登录'
        if self.state == SAVED:
            if self.detail:
                return f'有登录信息，{self.detail}'
            return f'有登录信息，刚才没连上 {self.name}，没法确认' if self.offline else '有登录信息，这个网站没法确认有没有效'
        return '未登录'


def main_domain(host):
    """www.m.example.com → example.com"""
    parts = (host or '').lower().strip('.').split('.')
    if len(parts) >= 3 and '.'.join(parts[-2:]) in _SUFFIX2:
        return '.'.join(parts[-3:])
    return '.'.join(parts[-2:]) if len(parts) >= 2 else (host or '').lower()


def match(host, domain):
    host = (host or '').lower().lstrip('.')
    return host == domain or host.endswith('.' + domain)


# 汽水音乐的分享网页在抖音的域名下面，可是它不用登录，也没有登录的地方
QISHUI = ('qishui.douyin.com', 'music.douyin.com')


def key_of(url):
    """链接 → 网站的主域名（短链接、x.com / twitter.com 算成同一个；视频号算腾讯元宝）。不用登录的（汽水音乐）是空的"""
    if _CHANNELS_RE.match(url or ''):
        return 'tencent.com'
    try:
        host = (urllib.parse.urlsplit(url or '').hostname or '').lower()
    except ValueError:
        return ''
    return '' if host in QISHUI else host_key(host)


# 同一个主域名下的别名和短链只用于判断归属，不放宽发送 Cookie 的域名限制。
ALIASES = {**_SHORT, **{d: key for key, (_, domains, _) in SITES.items() for d in domains if d not in (key, 'google.com')}}


def host_key(host):
    key = main_domain(host)
    return ALIASES.get(key, key)


def name_of(key):
    return SITES[key][0] if key in SITES else _NAMES.get(key, key)


def of_site(key, cookies):
    domains = SITES[key][1] if key in SITES else (key,)
    return [c for c in cookies if any(match(c.domain, d) for d in domains)]


def login_cookies(key, cookies):
    """主域名上、没过期的「已登录」Cookie。认不出来的网站返回空的"""
    names = SITES[key][2] if key in SITES else ()
    return [c for c in cookies if c.name in names and c.value and match(c.domain, key) and not c.is_expired()]


def sites_in(cookies):
    """这份 Cookie 里有哪些网站的登录信息（导入 cookies.txt 以后告诉用户）：[(主域名, 名字)]"""
    return [(key, SITES[key][0]) for key in SITES if login_cookies(key, cookies)]


# ---------------------------------------------------------------- 问网站

class _Net:
    """用解析时同一套网络（代理、Cookie、浏览器伪装）去问"""

    def __init__(self, settings=None, ydl=None):
        from . import core
        self.ydl = ydl or core.new_ydl(core.base_options(settings, core._Logger()))
        self.jar = self.ydl.cookiejar

    def get(self, url, headers=None, data=None, size=2_000_000):
        """返回 (状态码, 内容, 最后停在哪个地址)。连不上抛异常"""
        from yt_dlp.networking import Request
        from yt_dlp.networking.exceptions import HTTPError
        try:
            r = self.ydl.urlopen(Request(url, data=data, headers=headers or {}, extensions={'timeout': TIMEOUT}))
            code = r.status
        except HTTPError as e:
            r, code = e.response, e.status
        return code, r.read(size).decode('utf-8', 'replace'), r.url or url

    def cookie(self, key, name):
        return next((c.value for c in of_site(key, self.jar) if c.name == name and c.value), '')


def _json(text):
    try:
        d = json.loads(text)
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def _youtube(net):
    m = re.search(r'"LOGGED_IN":\s*(true|false)', net.get('https://www.youtube.com/')[1])
    return (OK if m.group(1) == 'true' else BAD) if m else SAVED


def _x(net):
    from yt_dlp.extractor.twitter import TwitterBaseIE
    auth = getattr(TwitterBaseIE, '_AUTH', '') or getattr(TwitterBaseIE, '_LEGACY_AUTH', '')
    code, text, final = net.get('https://api.x.com/1.1/account/multi/list.json', {
        'Authorization': f'Bearer {auth}', 'x-csrf-token': net.cookie('x.com', 'ct0'),
        'x-twitter-auth-type': 'OAuth2Session', 'x-twitter-active-user': 'yes'})
    data = _json(text) if urllib.parse.urlsplit(final).hostname == 'api.x.com' else {}
    users = data.get('users')
    if code == 200 and isinstance(users, list) and users and isinstance(users[0], dict):
        handle = users[0].get('screen_name')
        if isinstance(handle, str) and re.fullmatch(r'[A-Za-z0-9_]{1,15}', handle):
            return OK, '@' + handle
    errors = data.get('errors')
    if code == 401 and isinstance(errors, list) and any(
            isinstance(e, dict) and e.get('code') in (32, 89) for e in errors):
        return BAD
    detail = 'X 暂未允许检查' if code in (401, 403, 429) or code >= 500 else '无法识别 X 的检查结果'
    return Login('x.com', 'X', SAVED, detail=detail + '，登录状态未确认，请稍后重新检查', when=time.time())


def _tiktok(net):
    d = _json(net.get('https://www.tiktok.com/passport/web/account/info/?aid=1459')[1])
    data = d.get('data') or {}
    if d.get('message') == 'success' and data.get('user_id_str'):
        return OK, '@' + data['username'] if data.get('username') else ''
    return BAD if data.get('name') == 'session_expired' or data.get('error_code') == 13 else SAVED


def _instagram(net):
    _code, text, url = net.get('https://www.instagram.com/accounts/edit/')
    path = urllib.parse.urlsplit(url).path
    if path.startswith('/accounts/edit'):
        m = re.search(r'"username":"([\w.]+)"', text)
        return OK, '@' + m.group(1) if m else ''
    return BAD if path == '/' or path.startswith('/accounts/login') else SAVED       # 停在别的地方（要验证身份等）：说不准


def _vimeo(net):
    d = _json(net.get('https://vimeo.com/_next/viewer')[1])
    if 'user' not in d:
        return SAVED
    user = d['user']
    return (OK, str(user.get('display_name') or user.get('name') or '') if isinstance(user, dict) else '') if user else BAD


def _facebook(net):
    m = re.search(r'"USER_ID":"(\d+)"', net.get('https://www.facebook.com/me')[1])
    return (BAD if m.group(1) == '0' else OK) if m else SAVED


def _twitch(net):
    code, text, _ = net.get('https://id.twitch.tv/oauth2/validate', {'Authorization': f'OAuth {net.cookie("twitch.tv", "auth-token")}'})
    return (OK, _json(text).get('login') or '') if code == 200 else BAD if code == 401 else SAVED


def _weibo(net):
    # 游客也有 SUB 这条 Cookie，只能确认「登录着」：没有 weibo.cn 的 Cookie 时这里会说没登录，不能当成失效
    return OK if (_json(net.get('https://m.weibo.cn/api/config')[1]).get('data') or {}).get('login') is True else SAVED


def _xiaohongshu(net):
    _code, text, url = net.get('https://www.xiaohongshu.com/explore')
    m = re.search(r'"loggedIn":(true|false)', text)
    return BAD if '/login' in urllib.parse.urlsplit(url).path else (OK if m.group(1) == 'true' else BAD) if m else SAVED


def _yuanbao(net):
    """和 WeixinChannelsIE 解析时问的是同一个地址，只是链接是假的：没登录时它回 401 和 error，登录着时说找不到这个视频"""
    code, text, _ = net.get('https://yuanbao.tencent.com/api/weixin/get_parse_result', {
        'Content-Type': 'application/json', 'Origin': 'https://yuanbao.tencent.com', 'Referer': 'https://yuanbao.tencent.com/'},
        json.dumps({'type': 'video_channel_url', 'url': 'https://weixin.qq.com/sph/A', 'scene': 1}).encode())
    d = _json(text)
    return BAD if code == 401 and d.get('error') else OK if code == 200 and d and not d.get('error') else SAVED


def _pixiv(net):
    from .pixiv import PixivLoginRequired, verify_login
    try:
        verify_login(net.ydl)
    except PixivLoginRequired:
        return BAD
    return OK


def _bilibili(_net):
    from . import bilibili
    info = bilibili.account_info(TIMEOUT)
    return (OK, (info['name'] + '，' if info['name'] else '') + (info['vip_label'] or '不是大会员')) if info else BAD


_ASK = {'youtube.com': _youtube, 'x.com': _x, 'tiktok.com': _tiktok, 'instagram.com': _instagram, 'vimeo.com': _vimeo,
        'facebook.com': _facebook, 'twitch.tv': _twitch, 'weibo.com': _weibo, 'xiaohongshu.com': _xiaohongshu,
        'tencent.com': _yuanbao, 'bilibili.com': _bilibili, 'pixiv.net': _pixiv}

_cache = {}             # 主域名 -> (登录信息的指纹, Login)
_locks = {}
_lock = threading.Lock()


def check(key, settings, saved=False, force=False, log=None, net=None):
    """这个网站的登录怎么样 → Login。saved：保存过它的登录信息（用来区分「没登录过」和「登录过、后来没了」）。
    force：不用 10 分钟内的旧结果，马上再问一次。要联网，别在界面线程里叫"""
    name = name_of(key)
    with _lock:
        one = _locks.setdefault(key, threading.Lock())
    with one:                   # 一批链接同时失败时只问一次
        net = net or _Net(settings)
        mine = of_site(key, net.jar)
        have = login_cookies(key, mine)
        if not mine:
            return Login(key, name, BAD if saved else NONE, when=time.time())
        if key in SITES and not have:       # 有这个网站的 Cookie，可是没有登录的那一条
            return Login(key, name, BAD if saved else NONE, when=time.time())
        ask = _ASK.get(key)
        if ask is None:
            return Login(key, name, SAVED, when=time.time())
        mark = zlib.crc32('\n'.join(sorted(f'{c.name}={c.value}' for c in have)).encode())
        old = _cache.get(key)
        if old and not force and old[0] == mark and time.time() - old[1].when < TTL:
            return old[1]
        try:
            res = ask(net)
            if isinstance(res, Login):
                got = res
            else:
                state, who = res if isinstance(res, tuple) else (res, '')
                got = Login(key, name, state, who, when=time.time())
        except Exception as e:  # noqa: BLE001 - 检查失败不代表登录失效，异常正文可能含网址或账号
            if log:
                log('warning', f'检查 {name} 的登录未完成（{type(e).__name__}）')
            timeout = isinstance(e, TimeoutError) or isinstance(e, OSError) and 'timed out' in str(e).lower()
            offline = key != 'x.com' or timeout or isinstance(e, ConnectionError)
            detail = ''
            if key == 'x.com':
                detail = ('检查超时' if timeout else '检查未完成') + '，登录状态未确认，请稍后重新检查'
            got = Login(key, name, SAVED, offline=offline, when=time.time(), detail=detail)
        if log:
            log('info', f'{name}：{replace(got, who="").text}')         # 日志会被复制出去反馈问题：不写账号名
        if key == 'x.com' and got.state == SAVED:
            _cache.pop(key, None)       # 强制检查未确认时，不能再显示上次的有效或失效
        elif not got.offline:
            _cache[key] = (mark, got)
        return got


def check_all(keys, settings, saved, force=False, log=None, on_result=None):
    """同时问好几个网站（设置里打开登录那一页时）→ [Login]。除了 keys，cookies.txt、浏览器里读来的登录信息也一起问。
    on_result(Login)：问到一个报一个。要联网，别在界面线程里叫"""
    net, out = _Net(settings), []
    keys = list(dict.fromkeys([*keys, *(k for k, _ in sites_in(net.jar) if k != 'bilibili.com')]))      # B站 有自己的扫码登录

    def one(key):
        res = check(key, settings, saved(key), force, log, net)
        out.append(res)
        if on_result:
            on_result(res)
    threads = [threading.Thread(target=one, args=(k,), daemon=True, name=f'login-{k}') for k in keys]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sorted(out, key=lambda r: keys.index(r.key))


def dead_login(url, ydl, had, error='', log=None):
    """解析失败以后：保存的登录是不是失效了。有的网站（X、Twitch）收到失效的登录，连不用登录的内容也不给看，要去掉它再试一次。
    had：解析之前有没有登录信息（网站不认时常常在回应里就把那条 Cookie 删了）。
    返回要去掉哪些域名的 Cookie；没有失效、说不准时返回空的"""
    key = key_of(url)
    if not had or key not in SITES or key == 'tencent.com':
        return ()
    if 'Could not authenticate you' not in error and login_cookies(key, ydl.cookiejar):        # 前一句是 X 说的「不认这个登录」
        if check(key, None, saved=True, log=log, net=_Net(ydl=ydl)).state != BAD:
            return ()
    return SITES[key][1]


def forget(key=None):
    """登录 / 退出以后：旧的检查结果作废"""
    if key is None:
        _cache.clear()
    else:
        _cache.pop(key, None)
