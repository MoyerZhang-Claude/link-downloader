"""Pixiv 的只读网页接口，电脑和手机共用。列表和下载分别核验当前账号。"""
import hashlib
import html
import json
import re
import threading
import time
from contextlib import ExitStack
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urlsplit

SITE = 'https://www.pixiv.net'
REFERER = SITE + '/'
_LOGIN = '请先登录 Pixiv，再重新解析'
_CHANGED = 'Pixiv 登录账号已更换，请重新解析'
_ID = re.compile(r'[1-9][0-9]{0,19}')
_PAGES = re.compile(r'/ajax/(?:illust|user|novel)/[0-9a-zA-Z_/-]+')
_MAX = 16 << 20


class PixivError(ValueError):
    """可以直接在卡片上显示，不包含 Cookie、响应正文或内部网址。"""


class PixivLoginRequired(PixivError):
    pass


class PixivUnavailable(PixivError):
    """这一篇当前账号看不了：没有公开、只给好友看或已经删除。断网、限速、被网站拦下都不算。"""


def match(url):
    """只认作品、单篇和系列的网页地址。作者及收藏列表另由 pixiv_lists 识别。"""
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    if u.scheme not in ('http', 'https') or u.netloc.lower() not in ('pixiv.net', 'www.pixiv.net', 'touch.pixiv.net', 'm.pixiv.net'):
        return None
    path = re.sub(r'^/[a-z]{2}(?:-[a-z]{2})?/', '/', u.path, flags=re.I).rstrip('/')
    found = re.fullmatch(r'/(?:artworks|i)/([1-9][0-9]{0,19})', path)
    if found:
        return 'artwork', found[1]
    if path == '/member_illust.php':
        ids = parse_qs(u.query, keep_blank_values=True).get('illust_id', [])
        if len(ids) == 1 and _ID.fullmatch(ids[0]):
            return 'artwork', ids[0]
    if path.startswith('/novel/'):
        from . import pixiv_novel
        return pixiv_novel.match(url)
    return None


def is_image_url(url, work_id=None, page=None):
    """封面只核对图床，原图还要逐页核对作品编号、页码和源文件类型。"""
    if not isinstance(url, str) or any(ord(c) < 33 or c == '\\' for c in url):
        return False
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    if u.scheme != 'https' or not re.fullmatch(r'(?:[a-z0-9-]+\.)+pximg\.net', u.netloc, re.I) or u.fragment:
        return False
    if work_id is None and page is None:
        return True
    # Pixiv 有的原图在作品号和页码之间还带一个版本标识。按网站返回的 URL 原样下载。
    img = re.fullmatch(r'/img-original/img/(?:[0-9]+/)+([1-9][0-9]*)(?:-[a-z0-9]{1,64})?_p([0-9]+)\.(jpg|jpeg|png|webp|gif|avif)', u.path, re.I)
    return bool(img and img[1] == str(work_id) and img[2] == str(page))


def _read(ydl, path, params=None):
    from yt_dlp.networking import Request
    from yt_dlp.networking.exceptions import HTTPError
    target = SITE + path + ('?' + urlencode(params, doseq=True) if params else '')
    headers = {'Referer': REFERER, 'Accept': 'text/html' if path == '/' else 'application/json'}
    try:
        with ydl.urlopen(Request(target, headers=headers, extensions={'timeout': 20})) as r:
            final = urlsplit(r.url or target)
            if final.hostname == 'accounts.pixiv.net' or final.path.startswith(('/login', '/auth/')):
                raise PixivLoginRequired(_LOGIN)
            if final.scheme != 'https' or final.netloc.lower() != 'www.pixiv.net' or path != '/' and final.path != path:
                raise PixivError('Pixiv 返回了其他页面，请检查登录和网络')
            # 可取消的网络层可能在首批数据到达后提前返回。短读并不表示已到结尾。
            data = bytearray()
            while len(data) <= _MAX:
                block = r.read(min(256 << 10, _MAX + 1 - len(data)))
                if not block:
                    break
                data.extend(block)
    except HTTPError as e:
        status = e.status
        e.response.close()
        if status == 401:
            raise PixivLoginRequired(_LOGIN) from None
        if status == 429:
            raise PixivError('Pixiv 请求过于频繁，请稍后再试') from None
        if status in (403, 404):
            # 看不了的作品，网站回的是 404。403 也可能是整个网站拦下了请求，首页打不开更不是某一篇的事
            kind = PixivUnavailable if status == 404 and path != '/' else PixivError
            raise kind('当前账号无法查看，作品可能已删除或限制访问') from None
        raise PixivError(f'Pixiv 请求失败（HTTP {status}），请稍后再试') from None
    except PixivError:
        raise
    except Exception:
        raise PixivError('未能连接 Pixiv，请检查网络或代理后重试') from None
    if len(data) > _MAX:
        raise PixivError('Pixiv 返回的内容过大，未能完整读取')
    try:
        return data.decode('utf-8-sig')
    except UnicodeError:
        raise PixivError('Pixiv 返回的内容无法识别，请重试') from None


class _LoginPage(HTMLParser):
    """只读取网站给当前用户的登录状态，不从推荐用户或页面链接猜测身份。"""

    def __init__(self):
        super().__init__()
        self.next_data = []
        self.inside = False
        self.legacy = ''

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and attrs.get('id') == '__NEXT_DATA__':
            self.inside = True
        if tag == 'meta' and attrs.get('name') == 'global-data':
            self.legacy = attrs.get('content') or ''

    def handle_endtag(self, tag):
        if tag == 'script':
            self.inside = False

    def handle_data(self, data):
        if self.inside:
            self.next_data.append(data)

    def account(self):
        try:
            if self.next_data:
                props = json.loads(''.join(self.next_data))['props']['pageProps']
                if props.get('isLoggedIn') is False or props.get('noLoginIndex') is True:
                    raise PixivLoginRequired(_LOGIN)
                state = props['serverSerializedPreloadedState']
                if isinstance(state, str):
                    state = json.loads(state)
                user = state['userData']['self']
            elif self.legacy:
                user = json.loads(self.legacy)['userData']
            else:
                raise KeyError
            if not user:
                raise PixivLoginRequired(_LOGIN)
            uid = str(user.get('id') or user.get('userId') or '')
            if _ID.fullmatch(uid):
                return uid
        except (AttributeError, TypeError, KeyError, json.JSONDecodeError):
            pass
        raise PixivError('Pixiv 未返回可核对的登录身份，请检查网站状态后重试')


def _signature(ydl):
    # 会话标识只用于区分本机不同的登录，不能从 Cookie 里的数字推断当前账号。
    text = ydl.cookiejar.get_cookie_header(REFERER) or ''
    active = [v[10:] for v in map(str.strip, text.split(';')) if v.startswith('PHPSESSID=') and v[10:]]
    if len(set(active)) != 1:
        raise PixivLoginRequired(_LOGIN)
    return hashlib.sha256(active[0].encode()).digest()


def verify_login(ydl):
    _signature(ydl)
    page = _LoginPage()
    page.feed(_read(ydl, '/'))
    page.close()
    return page.account()


_identity_lock = threading.Lock()
_verified = None


def _current_user(ydl):
    # 同一批勾选的几十个作品共用最近验证过的身份。换账号或退出时旧结果不会匹配。
    global _verified
    sig = _signature(ydl)
    with _identity_lock:
        if _verified and _verified[0] == sig and time.monotonic() < _verified[1]:
            return _verified[2]
        uid = verify_login(ydl)
        _verified = (_signature(ydl), time.monotonic() + 45, uid)
        return uid


class PixivClient:
    """每次操作使用应用已有的登录、代理和证书配置，公开查询只接受本站的只读路径。"""

    def __init__(self, proxy=None, *, should_stop=None):
        from .config import Settings
        self.settings = Settings(proxy=proxy or '') if proxy is None or isinstance(proxy, str) else proxy
        self._stop = should_stop
        self._stack = ExitStack()

    def __enter__(self):
        from . import core
        try:
            options = core.base_options(self.settings, core._Logger())
            if self._stop:
                options['vd_cancel_http'] = self._stop
            self.ydl = self._stack.enter_context(core.new_ydl(options))
            self.uid = _current_user(self.ydl)
            self._sig = _signature(self.ydl)
            return self
        except BaseException:
            self._stack.close()
            raise

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)

    def check_login(self):
        """不用前面记住的结果，重新向网站核对现在登录的还是不是同一个账号。"""
        if verify_login(self.ydl) != self.uid:
            raise PixivLoginRequired(_CHANGED)

    def get(self, path, params=None):
        if not _PAGES.fullmatch(path) or '//' in path:
            raise PixivError('无法识别 Pixiv 请求地址')
        if self._sig != _signature(self.ydl):
            raise PixivLoginRequired(_CHANGED)
        if path.endswith('/bookmarks'):
            visibility = parse_qs(urlencode(params or {}, doseq=True), keep_blank_values=True).get('rest')
            if visibility not in (['show'], ['hide']):
                raise PixivError('无法确认 Pixiv 收藏列表的可见范围')
            if visibility == ['hide']:
                if path not in (f'/ajax/user/{self.uid}/illusts/bookmarks', f'/ajax/user/{self.uid}/novels/bookmarks'):
                    raise PixivError('只能访问当前登录账号自己的私密收藏')
                self.check_login()
        try:
            response = json.loads(_read(self.ydl, path, params))
        except json.JSONDecodeError:
            raise PixivError('Pixiv 未返回预期的数据，请检查网站状态后重试') from None
        if self._sig != _signature(self.ydl):
            raise PixivLoginRequired(_CHANGED)
        if not isinstance(response, dict) or response.get('error') is not False or response.get('body') is None:
            msg = response.get('message') if isinstance(response, dict) else ''
            if re.search(r'login|log in|ログイン|登录|登入', str(msg or ''), re.I):
                raise PixivLoginRequired(_LOGIN)
            raise PixivError('Pixiv 未返回内容，请确认作品存在且当前账号能查看')
        return response['body']


def _description(value):
    text = re.sub(r'<(?:br\s*/?|/p)>', '\n', value if isinstance(value, str) else '', flags=re.I)
    text = re.sub(r'<(script|style)\b[^>]*>.*?</\1\s*>', '', text, flags=re.I | re.S)
    return html.unescape(re.sub(r'<[^>]*>', '', text)).strip()


def _artwork(client, work):
    from . import core
    core.yt()
    from .extractors import gallery_info
    data = client.get(f'/ajax/illust/{work}')
    if not isinstance(data, dict) or str(data.get('id') or data.get('illustId')) != work:
        raise PixivError('Pixiv 返回了其他作品，请重新解析')
    if any(data.get(k) for k in ('isMasked', 'isUnavailable', 'isDeleted', 'isLocked', 'isPaid')):
        raise PixivError('当前账号无法查看这篇作品的原图')
    if type(data.get('illustType')) is not int or data.get('illustType') not in (0, 1):
        raise PixivError('目前支持 Pixiv 插画和漫画，暂不支持动图')
    count = data.get('pageCount')
    rows = client.get(f'/ajax/illust/{work}/pages')
    if type(count) is not int or count <= 0 or not isinstance(rows, list) or len(rows) != count:
        raise PixivError('Pixiv 没有返回完整页数，请重新解析')
    images = []
    for index, row in enumerate(rows):
        urls = row.get('urls') if isinstance(row, dict) else None
        original = urls.get('original') if isinstance(urls, dict) else ''
        if not is_image_url(original, work, index):
            raise PixivError(f'Pixiv 第 {index + 1} 页的原图缺失或页码不一致，请重新解析')
        thumb = next((urls[k] for k in ('small', 'regular') if is_image_url(urls.get(k))), original)
        sizes = {k: v for k in ('width', 'height') if type(v := row.get(k)) is int and v > 0}
        images.append(dict(url=original, ext=urlsplit(original).path.rsplit('.', 1)[-1].lower(),
                           thumb=thumb, http_headers={'Referer': REFERER}, **sizes))
    labels = data.get('tags')
    if isinstance(labels, dict):
        labels = labels.get('tags')
    tags = []
    for item in labels if isinstance(labels, list) else ():
        tag = item.get('tag') if isinstance(item, dict) else item
        if isinstance(tag, str) and tag.strip():
            tags.append(tag.strip())
    info = dict(extractor_key='Pixiv', id=work, webpage_url=f'{SITE}/artworks/{work}',
                title=str(data.get('title') or data.get('illustTitle') or f'Pixiv {work}').strip(),
                uploader=str(data.get('userName') or ''), uploader_id=str(data.get('userId') or ''),
                description=_description(data.get('description')), tags=list(dict.fromkeys(tags)),
                thumbnail=images[0]['thumb'], http_headers={'Referer': REFERER})
    try:
        stamp = datetime.fromisoformat(data.get('createDate') or '')
        info.update(timestamp=int(stamp.timestamp()), upload_date=stamp.strftime('%Y%m%d'))
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    return gallery_info(info, images)


def resolve(client, item):
    """单项保留可重新解析的标准网页链接。作品与系列的 ID 分开用于历史去重。"""
    kind, number = item
    if not _ID.fullmatch(number) or kind not in ('artwork', 'series', 'novel'):
        raise PixivError('无法识别 Pixiv 作品链接')
    if kind == 'artwork':
        info = _artwork(client, number)
    else:
        from . import pixiv_novel
        info = pixiv_novel.resolve(client, item)
    info['vd_pixiv_uid'] = client.uid
    return info


def checked_pages(ydl, info, jobs):
    """排队期间可能退出或换号。旧任务只认原账号和原作品的页码，不继承任意请求头。"""
    if _current_user(ydl) != info.get('vd_pixiv_uid'):
        raise PixivLoginRequired(_CHANGED)
    work = info.get('id')
    if match(info.get('webpage_url') or '') != ('artwork', work):
        raise PixivError('Pixiv 作品链接与编号不一致，请重新解析')
    pages = []
    for i, urls, _, _, live in jobs:
        if live or len(urls) != 1 or not is_image_url(urls[0], work, i - 1):
            raise PixivError('Pixiv 原图页码与作品不符，请重新解析')
        ext = urlsplit(urls[0]).path.rsplit('.', 1)[-1].lower()
        pages.append((i, urls, {'Referer': REFERER}, ext, False))
    ydl.vd_pixiv_images = True
    return pages


def check_image_response(url, response):
    """登录页、占位图和只传了一段的原图都不能成为可跳过的已下载文件。"""
    final = response.url or url
    if not is_image_url(final) or urlsplit(final).path != urlsplit(url).path:
        raise PixivError('Pixiv 未返回对应页的原图，请重新解析')
    if response.status != 200 or response.headers.get('Content-Range'):
        raise PixivError('Pixiv 未返回完整图片，请重试')
    length = response.headers.get('Content-Length')
    if length is not None and response.headers.get('Content-Encoding', 'identity').lower() == 'identity':
        if not str(length).isdigit() or int(length) <= 0:
            raise PixivError('Pixiv 图片大小异常，请重试')
        return int(length)
