"""网站登录的界面：用普通的浏览器窗口打开网站的登录页，用户登录好后关掉窗口（或者点「完成」），
软件读出 Cookie 加密保存。浏览器相关的操作都在后台线程里做，界面不等它。"""
import threading

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QLabel

from . import browser, login_check, site_login, ui


class _Signals(QObject):
    opened = Signal(str)            # 浏览器打开了（参数是错误信息，空 = 成功）
    polled = Signal(bool)           # 登录窗口还开着吗
    say = Signal(str)               # 做到哪一步了
    saved = Signal(int, bool, str)  # (保存了多少条 Cookie, 有没有「已登录」标志, 错误信息)


class LoginDialog(ui.Dialog):
    """exec() 返回 'ok'（已保存登录信息）/ 'none'（没有检测到登录）/ None（取消）。

    浏览器用最普通的方式打开（不带调试端口），网站看到的就是一个正常的浏览器，谷歌、X、TikTok 都能登录。
    这样打开的浏览器开着时读不了它的 Cookie，所以：用户登录好后关掉浏览器窗口（或者点「完成」，由软件替他正常关闭），
    软件再在后台无界面地读出 Cookie、加密保存，然后问一下网站认不认（login_check.py）：结果在 self.login 里。"""
    scrim_closes = False        # 登录到一半，不小心点到对话框外面不要取消

    def __init__(self, host, site, settings):
        self.browser = browser.find_browser()[1]        # 设置里选的；从打开窗口到读登录信息都用它
        name = self.browser or '浏览器'
        super().__init__(host, f'登录 {site.name}', width=500)
        self.site, self.settings, self.login = site, settings, None
        if site.key == 'tencent.com':
            self.set_text('微信不在网页上放视频号的视频，要借腾讯元宝的网页来解析，所以要登录一次元宝。\n'
                          f'已经在 {name} 窗口里打开元宝的网页：弹出了登录框，就登录一下（微信扫码、QQ、手机号都行）；'
                          f'没有弹出来，说明不用登录。然后关掉那个 {name} 窗口，或者回到这里点「完成」。')
        elif not site.names:            # 用户自己填的网址、卡片上的「登录这个网站」：也可能只是要做一下人机验证
            self.set_text(f'已经在 {name} 窗口里打开 {site.name}。\n'
                          f'在那个窗口里登录，或者做完网站弹出来的验证，看得到视频就行。然后关掉那个 {name} 窗口，'
                          '或者回到这里点「完成」：软件会读取登录信息、加密保存，再重新解析。')
        else:
            self.set_text(f'已经在 {name} 窗口里打开 {site.name} 的登录页。\n'
                          f'在那个窗口里正常登录，看到自己的头像或者网站首页，就是登录好了。然后关掉那个 {name} 窗口，'
                          '或者回到这里点「完成」：软件会读取登录信息、加密保存，再告诉你有没有登录成功。')
        self.status = QLabel('正在打开浏览器…')
        self.status.setObjectName('dialogSub')
        self.status.setWordWrap(True)
        self.body.addSpacing(6)
        self.body.addWidget(self.status)
        other = [n for n, _ in browser.installed() if n != self.browser]
        note = QLabel(f'这个 {name} 窗口用的是本软件自己的配置，和你平时用的浏览器互不影响。登录信息加密保存在本机。'
                      + (f'\n想用 {" / ".join(other)} 登录：设置 → 网络与登录 → 登录用的浏览器。' if other else ''))
        note.setObjectName('dialogSub')
        note.setWordWrap(True)
        self.body.addWidget(note)
        self.cancel_btn = self.add_button('取消')
        self.done_btn = self.add_button('完成', 'done', 'primary')
        self.done_btn.clicked.disconnect()
        self.done_btn.clicked.connect(self._save)
        self.cancel_btn.clicked.disconnect()
        self.cancel_btn.clicked.connect(self._cancel)
        self.done_btn.setEnabled(False)
        self.sig = _Signals()
        self.sig.opened.connect(self._on_opened)
        self.sig.polled.connect(self._on_polled)
        self.sig.say.connect(self._say)
        self.sig.saved.connect(self._on_saved)
        self._busy = False
        self._saving = False
        self._ended = False
        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self._poll)
        self.closed.connect(self._on_closed)
        threading.Thread(target=self._open, daemon=True).start()

    # 后台线程 ----------------------------------------------------------
    def _open(self):
        try:
            browser.open_plain(self.site.url, self.browser)
            self.sig.opened.emit('')
        except Exception as e:  # noqa: BLE001
            self.sig.opened.emit(str(e) or type(e).__name__)

    def _poll_work(self):
        self.sig.polled.emit(browser.plain_open())

    def _save_work(self):
        try:
            browser.close_plain()                   # 正常关闭：浏览器把 Cookie 写回磁盘
            cookies = browser.read_cookies(self.browser)        # 后台无界面地启动一下读出来，读完立即退出
            logged = site_login.has_login(self.site, cookies) if self.site.names else True
            if logged and self.site.key == 'pixiv.net':
                self.sig.say.emit('正在向 Pixiv 确认本次登录…')
                logged = site_login.validate_pixiv_login(self.site, cookies, self.settings)
            n = site_login.save(self.site, cookies, self.browser) if logged else 0
            if n:
                self.sig.say.emit(f'登录信息保存好了，正在问 {self.site.name} 认不认这个登录…')
                self.login = login_check.check(self.site.key, self.settings, saved=True, force=True)
            self.sig.saved.emit(n, logged, '')
        except Exception as e:  # noqa: BLE001
            self.sig.saved.emit(0, False, str(e) or type(e).__name__)

    # 界面线程 ----------------------------------------------------------
    def _say(self, text):
        self.status.setText(text)
        if self.isVisible():            # 行数可能变了：对话框跟着变高
            self._layout()

    def _on_opened(self, error):
        if self._ended:
            return
        if error:
            self._say(f'浏览器没有打开：{error}')
            return
        self._say('等待登录…（登录好以后关掉浏览器窗口，或者点「完成」）')
        self.done_btn.setEnabled(True)
        QTimer.singleShot(4000, self._timer.start)  # 浏览器刚启动时进程还在交接，等一下再开始看它在不在

    def _poll(self):
        if self._busy or self._saving or self._ended:
            return
        self._busy = True
        threading.Thread(target=self._poll_work, daemon=True).start()

    def _on_polled(self, alive):
        self._busy = False
        if self._saving or self._ended:
            return
        if not alive:                               # 用户把浏览器关了：读一下登录上了没有
            self._save()

    def _save(self):
        if self._saving or self._ended:
            return
        self._saving = True
        self._timer.stop()
        self.done_btn.setEnabled(False)
        self.cancel_btn.setEnabled(False)
        self._say('正在关闭浏览器、读取登录信息…')
        threading.Thread(target=self._save_work, daemon=True).start()

    def _on_saved(self, n, logged, error):
        if self._ended:
            return
        if error:
            self._saving = False
            self.cancel_btn.setEnabled(True)
            self._say(f'读取登录信息失败：{error}')
            return
        self.finish('ok' if n and logged else 'none')

    def _cancel(self):
        self.finish(None)

    def _on_closed(self):
        """对话框关了：取消 / Esc 时浏览器窗口还开着的话关掉（完成时已经关了）。"""
        self._ended = True
        self._timer.stop()
        if not self._saving:
            threading.Thread(target=browser.close_plain, daemon=True).start()


def login(win, site):
    """打开浏览器窗口登录 site，告诉用户登录成功没有。返回能不能用（网站明确说没登录上的返回 False）。"""
    if not browser.available():
        ui.alert(win, '没有找到能用的浏览器',
                 '网站登录要用到电脑上的 Edge、Chrome 或 Brave 浏览器，这台电脑上都没有找到。\n'
                 '可以改用 cookies.txt：在平时用的浏览器里装扩展「Get cookies.txt LOCALLY」，登录网站后导出，'
                 '放进 设置 → 网络与登录 → 高级 里的 cookies 文件夹。')
        return False
    dlg = LoginDialog(win.central, site, win.settings)
    res, got = dlg.exec(), dlg.login
    if res == 'ok' and got.state != login_check.BAD:
        if site.key == 'pixiv.net':
            win.drop_pixiv_results(keep_login=True)
        if got.state == login_check.OK:
            win.notify(f'{site.name} 登录成功' + (f'：{got.who}' if got.who else '') + '。登录信息已加密保存', 'ok')
        elif got.detail:
            win.notify(f'{site.name} 的登录信息已加密保存。{got.detail}', 'info')
        elif got.offline:
            win.notify(f'{site.name} 的登录信息已加密保存。刚才没连上 {site.name}，没法确认有没有效', 'info')
        else:
            win.notify(f'{site.name} 的登录信息已加密保存。这个网站没法自动确认，解析一个要登录才能看的视频就知道了', 'info')
        return True
    if res == 'ok':
        ui.alert(win, f'{site.name} 说还没有登录',
                 f'读到了登录信息，但是带着它去问 {site.name}，回答是没有登录。多半是最后一步没走完（验证码、邮箱或短信确认）。\n'
                 '请再点一次「登录」，在打开的浏览器窗口里看到自己的头像或者网站首页，再关掉窗口。')
    elif res == 'none':
        ui.alert(win, f'没有检测到 {site.name} 的登录',
                 '浏览器里没有这个网站的登录信息：可能还没登录完，窗口就关了。\n'
                 '请再点一次「登录」，在打开的浏览器窗口里看到自己的头像或者网站首页，再关掉窗口（或者回到这里点「完成」）。')
    return False


def logout(win, site, done=None):
    if not ui.confirm(win, f'退出 {site.name}', f'删除本机保存的 {site.name} 登录信息？软件用的浏览器配置里也会退出这个网站。',
                      ok='退出登录', danger=True):
        return

    def work():
        try:
            site_login.logout(site)
        finally:
            if site.key == 'pixiv.net':
                win.bridge.ui_call.emit(win.drop_pixiv_results)
            if done:
                win.bridge.ui_call.emit(done)
    threading.Thread(target=work, daemon=True).start()
