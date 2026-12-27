"""在后台用电脑上的浏览器打开一个网页，拿它的内容（没有窗口，几秒就好）。只有电脑版有。

有的网页只给真的浏览器看：抖音网页版要先跑一段脚本才给数据，直接去请求只会得到验证页。
这里不模仿也不破解，就是让真的浏览器去打开；碰到要人来点的验证码就算了，返回 None。

用一个单独的配置目录（browser-page-edge 这样的）：里面没有用户的登录信息，也不会和登录窗口、资源嗅探抢同一个目录。
连着解析好几个时浏览器先留着，IDLE 秒没人用再关。"""
import base64
import logging
import os
import queue
import threading
import time

from . import browser
from .config import DATA

log = logging.getLogger(__name__)
IDLE = 20
# 只要网页本身：图片、视频、字体都不下。抖音的视频地址没有后缀，认里面的 mime_type
_BLOCK = ['*.jpg*', '*.jpeg*', '*.png*', '*.webp*', '*.gif*', '*.avif*', '*.heic*', '*.mp4*', '*.mp3*', '*.m4a*', '*.woff*', '*.ttf*',
          '*mime_type=video*', '*mime_type=audio*']
_ARGS = ('--disable-extensions', '--disable-sync', '--disable-component-update', '--disk-cache-size=20971520',
         '--blink-settings=imagesEnabled=false')
_lock = threading.Lock()        # 一次只开一个网页
_browser = None
_timer = None
_posts = set()


def available():
    return browser.available()


def _get():
    global _browser
    if _browser is not None and not _browser.alive:
        _browser.kill()
        _browser = None
    if _browser is None:
        name = browser.find_browser()[1]
        _browser = browser.Browser(headless=True, profile=os.path.join(DATA, f'browser-page-{name.lower()}'), extra=_ARGS)
    return _browser


def _close():
    global _browser
    b, _browser = _browser, None
    if b is not None:
        b.close(wait=2)


def _idle():
    if _lock.acquire(blocking=False):       # 正好又在用：那一次用完会重新计时
        try:
            if not _posts:
                _close()
        finally:
            _lock.release()


def fetch(url, marks, timeout=15):
    """打开 url，等到网页源码里 marks 这几段文字都有了，返回源码。timeout 秒内没有、浏览器用不了、碰到验证码都返回 None。"""
    global _timer
    if not available():
        return None
    with _lock:
        if _timer is not None:
            _timer.cancel()
        t0 = time.monotonic()
        try:
            html = _load(_get(), url, marks, timeout)
            log.info('后台打开网页 %s：%s（%.1f 秒）', url.split('?')[0], f'{len(html)} 字' if html else '没有拿到',
                     time.monotonic() - t0)
            return html
        except (browser.BrowserError, OSError) as e:
            log.warning('后台打开网页失败：%s', e)
            _close()
            return None
        finally:
            _timer = threading.Timer(IDLE, _idle)
            _timer.daemon = True
            _timer.start()


def _load(b, url, marks, timeout):
    cdp = b.cdp
    tid = cdp.call('Target.createTarget', {'url': 'about:blank'})['targetId']
    sid = cdp.call('Target.attachToTarget', {'targetId': tid, 'flatten': True})['sessionId']
    docs, done = set(), queue.Queue()

    def on_response(p, session):
        if session == sid and p.get('type') == 'Document':
            docs.add(p['requestId'])

    def on_finished(p, session):        # 回调在读线程里，不能在这里面发命令：交给下面的循环
        if session == sid and p.get('requestId') in docs:
            done.put(p['requestId'])
    cdp.on('Network.responseReceived', on_response)
    cdp.on('Network.loadingFinished', on_finished)
    try:
        cdp.call('Network.enable', {'maxTotalBufferSize': 64 << 20, 'maxResourceBufferSize': 32 << 20}, sid)
        cdp.call('Network.setBlockedURLs', {'urls': _BLOCK}, sid)
        cdp.call('Page.navigate', {'url': url}, sid)
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return None
            try:
                rid = done.get(timeout=min(left, 1))
            except queue.Empty:
                if cdp.closed:
                    raise browser.BrowserError('浏览器已经关闭') from None
                continue
            try:
                res = cdp.call('Network.getResponseBody', {'requestId': rid}, sid)
            except browser.BrowserError:        # 网页已经跳走了，这一份内容没留住：等下一份
                continue
            body = res.get('body') or ''
            if res.get('base64Encoded'):
                body = base64.b64decode(body).decode('utf-8', 'replace')
            if all(m in body for m in marks):
                return body
    finally:
        cdp.off('Network.responseReceived', on_response)
        cdp.off('Network.loadingFinished', on_finished)
        try:
            cdp.call('Target.closeTarget', {'targetId': tid}, timeout=3)
        except browser.BrowserError:
            pass


def _cookie(c, url):
    """登录信息里的一条 → 浏览器要的样子。没有名字的（网站只写了内容）存下来是 name=内容、value=None：
    照这样交过去，浏览器会把整批都退回来"""
    name, value = (c.name, c.value) if c.value is not None else ('', c.name)
    return dict(name=name, value=value, url=url, path=c.path or '/', secure=bool(c.secure), httpOnly=c.has_nonstandard_attr('HttpOnly'),
                **({'domain': c.domain} if c.domain_specified else {}))


class PostsTab:
    """单个抖音网页，在独立的临时浏览器环境中打开、翻页，不改登录窗口或其他网页的会话。
    observer：网页打开前先放进去的脚本。watch：想看的接口（网址里的路径），网页自己请求到的内容用 next() 一份一份取。"""
    def __init__(self, url, cookies, observer='', watch=()):
        self.watch, self.asked, self.done, self.sid = watch, {}, queue.Queue(), ''
        with _lock:
            self.cdp = _get().cdp
            self.context = self.cdp.call('Target.createBrowserContext', {'disposeOnDetach': True})['browserContextId']
            _posts.add(self.context)
        try:
            if cookies:
                values = [_cookie(c, url) for c in cookies if c.domain.lstrip('.') in ('douyin.com', 'www.douyin.com') and (c.name or c.value)]
                if values:
                    self._put(values)
            tid = self.cdp.call('Target.createTarget', {'url': 'about:blank', 'browserContextId': self.context})['targetId']
            self.sid = self.cdp.call('Target.attachToTarget', {'targetId': tid, 'flatten': True})['sessionId']
            if watch:
                self.cdp.on('Network.responseReceived', self._on_response)
                self.cdp.on('Network.loadingFinished', self._on_finished)
            # 空间给大一点：默认的不够留，后面的内容一多，还没来得及取的那一份就没了
            self.cdp.call('Network.enable', {'maxTotalBufferSize': 64 << 20, 'maxResourceBufferSize': 32 << 20} if watch else {}, self.sid)
            self.cdp.call('Network.setBlockedURLs', {'urls': _BLOCK}, self.sid)
            self.cdp.call('Page.enable', {}, self.sid)
            if observer:
                self.cdp.call('Page.addScriptToEvaluateOnNewDocument', {'source': observer}, self.sid)
            self.cdp.call('Page.navigate', {'url': url}, self.sid)
        except Exception:
            self.closePosts('')
            raise

    def _put(self, cookies):
        try:
            self.cdp.call('Storage.setCookies', {'browserContextId': self.context, 'cookies': cookies})
        except browser.BrowserError as e:       # 有一条不合规矩（名字和域名对不上之类），浏览器会把整批都退回来：一条一条放，只少那一条
            if 'Invalid cookie' not in str(e):
                raise
            for c in cookies if len(cookies) > 1 else ():
                self._put([c])

    def _on_response(self, p, session):         # 这两个在读线程里调用，不能在里面发命令：交给 next
        r = p.get('response') or {}
        # 翻页的数据在另一个域名上（www-hj.douyin.com），浏览器会先发一个探路的请求（Preflight），那个是空的
        if session == self.sid and p.get('type') in ('XHR', 'Fetch') and (r.get('url') or '').partition('?')[0].endswith(self.watch):
            self.asked[p['requestId']] = r['url'], r.get('status') or 0

    def _on_finished(self, p, session):
        if session == self.sid and p.get('requestId') in self.asked:
            self.done.put(p['requestId'])

    def next(self, timeout):
        """网页下一次请求到的：(网址, 状态码, 内容)。timeout 秒里没有，返回 None。内容是 None = 没留住（网页已经跳走了）"""
        try:
            rid = self.done.get(timeout=timeout)
        except queue.Empty:
            if self.cdp.closed:
                raise browser.BrowserError('浏览器已经关闭') from None
            return None
        try:
            res = self.cdp.call('Network.getResponseBody', {'requestId': rid}, self.sid)
            body = res.get('body') or ''
            if res.get('base64Encoded'):
                body = base64.b64decode(body).decode('utf-8', 'replace')
        except browser.BrowserError:
            body = None
        return *self.asked.pop(rid), body

    def readPosts(self, key, script):
        result = self.cdp.call('Runtime.evaluate', {'expression': script, 'returnByValue': True}, self.sid)
        return result['result'].get('value', '')

    def press(self, x, y, *_window):
        """用鼠标在网页的 (x, y) 点一下"""
        for kind, button in (('mouseMoved', 'none'), ('mousePressed', 'left'), ('mouseReleased', 'left')):
            self.cdp.call('Input.dispatchMouseEvent', {'type': kind, 'x': x, 'y': y, 'button': button, 'clickCount': int(button == 'left')}, self.sid)
            time.sleep(.1)

    def closePosts(self, key):
        global _timer
        self.cdp.off('Network.responseReceived', self._on_response)
        self.cdp.off('Network.loadingFinished', self._on_finished)
        try:
            self.cdp.call('Target.disposeBrowserContext', {'browserContextId': self.context}, timeout=3)
        except browser.BrowserError:
            pass
        with _lock:
            _posts.discard(self.context)
            if not _posts and _browser is not None:
                if _timer is not None:
                    _timer.cancel()
                _timer = threading.Timer(IDLE, _idle)
                _timer.daemon = True
                _timer.start()


def shutdown():
    """软件退出时调用"""
    if _timer is not None:
        _timer.cancel()
    b = _browser            # 可能正在用：不等它，直接关（用它的那一边会得到「浏览器已经关闭」）
    if b is not None:
        b.close(wait=2)
