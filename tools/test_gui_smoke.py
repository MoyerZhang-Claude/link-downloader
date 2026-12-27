"""主窗口冒烟测试：不用屏幕，真的建一个主窗口（guikit.py 搭的台），每一页、每个弹窗、每个菜单、每种卡片都开一遍，能点的都点一遍再关。

为什么要有：界面代码里「方法改了名、函数搬走忘了带 import、属性写错」这类毛病，要点到那一下才报错，而且 Qt 会把错吞掉
（软件不崩，只是点了没反应）。拆 app/gui.py 之前先有这一份，搬丢了什么一跑就知道。

两道兜底：
- app/ 里每个弹窗类都要在 DIALOGS 里有一段真的打开它的步骤，新加了弹窗没登记 test_every_dialog_is_listed 会不过；
- 点不到的地方由 NameTest 管：代码里用到的每个 self.xxx、模块.xxx 真的要有。

只跑一部分：python -X utf8 tools/test_gui_smoke.py -k settings
看样子：设环境变量 VD_SHOTS=某个文件夹，看过的每一页、每个弹窗都存一张图。
"""
import ast
import collections
import contextlib
import ctypes
import dataclasses
import inspect
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import weakref
from unittest import mock

import guikit as kit
from testkit import BRIDGE, ROOT, needs, unplugged

if kit.HAVE_QT:
    import shiboken6
    from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent, QGuiApplication, QImage
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QAbstractSpinBox, QComboBox, QDialog, QLabel, QLineEdit, QPushButton, QSystemTrayIcon, QWidget

    from app import (
        ai_assistant, app_update, avatar, bili_dialog, bili_lists, bilibili, browser, cloud_help, collection, comment_ui, config, core,
        episode_dialog, explain, folder_dialog, gallery_ui, gdrive, gui, help_guide, help_ui, history, library_ui, login_check, login_ui,
        pan, pan_ui, runtime_update, search_panel, section_dialog, settings_dialog, site_login, task_files, taskbar, tg_ui, theme, ui, update_ui,
        widgets,
    )
    from link_agent import workspace
    from link_agent.runtime import execution_lock

WIN = ENGINE = None


def setUpModule():
    global WIN, ENGINE
    if kit.HAVE_QT:
        WIN, ENGINE = kit.start(), kit.ENGINE


# ------------------------------------------------------------ 每个弹窗怎么打开
DIALOGS = {}            # 弹窗类 → 打开它的那一段
REL = {'version': '99.0.0', 'published': '2030-01-01T00:00:00Z', 'size': 200 << 20, 'page': 'https://a/page', 'mirror': 'https://a/m',
       'mirror_zip': 'https://a/z', 'digest': 'sha256:' + '0' * 64, 'download': 'https://a/d', 'name': 'x.exe',
       'sections': [{'title': '新功能', 'items': ['一条 `代码` **粗体**', '又一条']}, {'title': '', 'items': []}]}      # 一个软件新版本


def opens(*names):
    """登记：下面这一段会把这几个弹窗真的打开一遍（每一段都成为 DialogTest 里的一个测试）"""
    def mark(fn):
        DIALOGS.update(dict.fromkeys(names, fn))
        return fn
    return mark


def token_of(row):
    return next(t for t, r in WIN.rows.items() if r is row)


@opens('avatar.AvatarEditor')
def open_avatar():
    kit.FILES[:] = [kit.picture()]

    def play(d):
        kit.hover(d.view)
        kit.wheel(d.view)
        kit.drag(d.slider, 30)
        kit.drag(d.view, 20, 10)
        for key in (Qt.Key_Left, Qt.Key_Plus, Qt.Key_Minus, Qt.Key_A):
            QTest.keyClick(d.view, key)
        d.view.rotate()
        kit.look(d, 'avatar')
        QTest.mouseDClick(d.view, Qt.LeftButton)
        d._other()
        kit.spin(least=10)
        d.accept()
    kit.step(WIN._change_avatar, (avatar.AvatarEditor, play))
    assert avatar.exists(), '头像没有存下来'
    WIN._open_settings('general')
    panel = WIN.settings_panel
    kit.look(panel)
    kit.step(panel._avatar_adjust, (avatar.AvatarEditor, lambda d: d.accept()))
    kit.FILES[:] = [__file__]                                   # 不是图片
    kit.step(panel._avatar_change, ui.Dialog)
    kit.step(panel._avatar_remove, (ui.Dialog, kit.agree))
    assert not avatar.exists(), '头像没有移除'
    panel.close_panel()


@opens('bili_dialog.BiliLoginDialog')
def open_bili_login():
    def play(d):
        for state in ('scanned', 'expired', 'error'):
            d._show_status(state, '')
        d._start()
        kit.spin(least=10)
    for long_term in (True, False):
        kit.step(lambda: WIN._bili_login(long_term), (bili_dialog.BiliLoginDialog, play))

    def scan(d):
        kit.BILI_QR[0] = bilibili.SUCCESS
        kit.spin(lambda: not kit.shown(d), why='扫码成功以后自己关掉')
    kit.step(lambda: WIN._bili_login(True), (bili_dialog.BiliLoginDialog, scan), loose=True)


@opens('cloud_help.CloudHelpDialog')
def open_cloud_help():
    kit.step(lambda: cloud_help.show_help(WIN, WIN.notify), (cloud_help.CloudHelpDialog, lambda d: kit.click_all(lambda: d, skip=('关闭',))))


@opens('comment_ui.CommentDialog')
def open_comment():
    progress = {'count': 10, 'count_goal': 100, 'main': 3, 'main_target': 10, 'main_total': 100, 'sub': 2, 'sub_target': 9,
                'media': 1, 'media_total': 4, 'wait': 0}

    def play(d):
        for cb in d.findChildren(QComboBox):
            kit.each_item(cb)
        d._start()
        kit.spin(lambda: d.done_info is not None, why='评论抓完')
        kit.look(d, 'comment-done')
        for stage in ('start', 'all', 'main', 'sub', 'media', 'export'):
            d._on_progress({**progress, 'stage': stage, 'wait': 5 if stage == 'sub' else 0})
        d._go()
        d._open_root()
        d._mid()
        d._on_failed('没有网络')
        kit.look(d, 'comment-failed')
        if d.yt:
            kit.step(d._edit_key, (folder_dialog.TextDialog, lambda t: (t.edit.setText('AIza'), t.accept())))
        if d.dy:                        # 抖音：没有排序可选；没登录的先登录，登录好了提示就收起来
            assert [w.isVisibleTo(d) for w in (d.sort, d.subm, d.images, d.login)] == [False, True, True, True]
            with mock.patch.object(login_ui, 'login', lambda *_: True):
                d.login_btn.click()
                assert not d.login.isVisibleTo(d) and not d.login_btn.isVisibleTo(d)
                assert (d.status.text(), d.status.objectName()) == ('登录好了，再抓一次', 'rowDesc'), '旧的红字还挂着'
                for need in (True, False):          # 没登录、没抓全的也要提醒；抓全了的不动
                    d._on_done(comment_ui.comments.Result({}, [], None, need_login=need))
                    d.login_btn.click()
                    assert (d.status.text() == '登录好了，再抓一次') == need
            saved = WIN.settings.extra
            assert saved['comments_douyin']['sub_mode'] == 'none' != saved['comments']['sub_mode'], '抖音的选择单独记，不盖掉 B站的'
            took = []
            d.sub_n.setValue(1)
            for i in range(3):                  # 要楼中楼的要一层一层点开：预计的时间也要跟着长
                d.subm.setCurrentIndex(i)
                took.append(int(''.join(filter(str.isdigit, d.est.text())) or 1))
            assert took[0] > took[1] > took[2], took
        d._show_done({'files': {}, 'out_dir': ''}, '上次抓过')
        d.running = True
        d._left()                       # 停止
        d.close()                       # 在后台继续
        d.running = False
        d.show()
    for url in (kit.VIDEO['webpage_url'], 'https://www.youtube.com/watch?v=dQw4w9WgXcQ', kit.INFOS['douyin']['webpage_url']):
        kit.step(lambda: WIN.open_comments(url, '标题', 243000), (comment_ui.CommentDialog, play))
        kit.clean(url)
    row, = kit.parse('douyin')          # 抖音的卡片和 B站一样有「评论」，点了打开的是抖音的窗口
    chip = next(b for b in row.card.findChildren(ui.Chip) if b.text() == '评论 1165')
    assert '楼中楼' in chip.toolTip()

    def douyin(d):
        assert d.dy and d.count == 1165
        kit.look(d, 'comment-douyin')
    kit.step(chip.click, (comment_ui.CommentDialog, douyin))


@opens('episode_dialog.EpisodeDialog')
def open_episodes():
    def play(d):
        d._set_all(True)
        d._invert()
        d._after_current()
        d._filter('第 3')
        d._filter('')
        d._toggle(d.list.item(2))
        if d.sources is not None:
            d._switch(1)
            kit.spin(lambda: d._loading is None, why='换了一个列表')
        d._set_all(True)
        kit.look(d, 'episodes')
        d._accept()
    parts = [{'title': f'P{i}', 'url': f'https://example.com/p{i}', 'group': f'第 {i // 3} 集', 'no': i // 3 + 1} for i in range(6)]
    cols = kit.collection_info(), kit.collection_info(sources=True), kit.collection_info(entries=parts, episodes=2, current=-1)
    with (mock.patch.object(bili_lists, 'switch', lambda col, key, proxy: [{'title': '别的', 'url': 'https://example.com/b1'}]),
          mock.patch.dict(kit.INFOS, {e['url'].rsplit('/', 1)[-1]: kit.VIDEO for col in cols for e in col['entries']}, b1=kit.VIDEO)):
        for col in cols:
            kit.step(lambda: WIN._choose_episodes(col), (episode_dialog.EpisodeDialog, play))
            kit.parsed()
            WIN._clear_results()
        row, = kit.parse('video')           # 粘贴的就是主页、收藏夹：先出一张列表卡片，再弹选集
        row.state = 'parsing'
        kit.step(lambda: WIN._on_expanded(token_of(row), kit.collection_info(sources=True)), episode_dialog.EpisodeDialog)
        assert row.state == 'list'
    d = episode_dialog.EpisodeDialog(cols[-1], (), WIN)
    d._group_clicked(d.list.item(0))
    assert len(d._checked()) == 3, '点组名要整组勾上'
    d.deleteLater()


@opens('folder_dialog.FolderDialog', 'folder_dialog.TextDialog')
def open_folder():
    old = kit.seed()

    def name(d):
        for b in kit.buttons(d)[2:6]:           # 换几个图标
            b.click()
        d.edit.setText('新分区')
        kit.look(d, 'folder-filled')
        d.accept()
    WIN._hide_section(old.section)
    kit.settle()

    def restore(d):
        kit.MENU.pick = 1                       # 第 0 项是说明文字
        d._restore_menu()
    kit.step(lambda: WIN._new_section(kind='video'), (folder_dialog.FolderDialog, restore))
    for kind in ('video', 'pan'):
        kit.step(lambda: WIN._new_section(kind=kind), (folder_dialog.FolderDialog, name))
    kit.step(lambda: WIN._edit_section(old.section), (folder_dialog.FolderDialog, name))

    def rename(d):
        d.edit.setText('新名字')
        d.accept()
    kit.step(lambda: WIN._rename_record(old.here), (folder_dialog.TextDialog, rename))
    kit.step(lambda: WIN._rename_parse(old.parses['video']), (folder_dialog.TextDialog, rename))
    kit.settle()
    assert WIN.history.record(old.here['id'])['title'] == '新名字'
    for s in WIN.history.sections():
        if s['name'] == '新分区':
            WIN.history.delete_section(s['id'])


@opens('gallery_ui.GalleryPicker', 'gallery_ui.ImagePreview')
def open_gallery():
    row, = kit.parse('gallery')

    def big(d):
        d.go(1)
        d.go(-1)
        d._toggle()
        kit.spin(least=10)
        for key in (Qt.Key_Right, Qt.Key_Left, Qt.Key_Space):
            QTest.keyClick(d, key)

    def pick(d):
        kit.spin(least=20)
        d._none()
        d._all()
        d._invert()
        d._flip(1)
        d._flip(2)
        tile = next(b for b in kit.buttons(d) if isinstance(b, gallery_ui._Tile))
        kit.step(lambda: QTest.mouseDClick(tile, Qt.LeftButton), (gallery_ui.ImagePreview, big))
        kit.look(d, 'gallery')
        d._confirm()
    kit.step(lambda: gallery_ui.open_picker(WIN, token_of(row)), (gallery_ui.GalleryPicker, pick))
    assert row.pick, '勾选的图片没有记下来'


@opens('help_ui.TourPanel')
def open_tour():
    def play(d):
        for i in range(len(d.pages)):
            d.go(i)
            kit.look(d, f'tour-{i}')
        d.prev.click()
    kit.step(lambda: help_ui.show_tour(WIN, force=True), (help_ui.TourPanel, play))
    for _group, entries in help_guide.groups('pc'):
        kit.step(lambda: WIN._show_help(entries[0][0]), ui.Dialog)


@opens('library_ui.DetailsDialog')
def open_details():
    old = kit.seed()

    def play(d):
        d.fill(kit.MEDIA)
        next(b for b in d.findChildren(QPushButton) if b.text() == '复制全部').click()
        assert '原链接：' in QGuiApplication.clipboard().text()
        for v in [v for v in d.findChildren(library_ui._Value) if v.isVisible()][:3]:
            kit.MENU.pick = 0
            v.contextMenuEvent(types.SimpleNamespace(globalPos=lambda: QPoint(0, 0)))
            v.setSelection(0, 1)
            QTest.keyClick(v, Qt.Key_C, Qt.ControlModifier)
            assert len(QGuiApplication.clipboard().text()) == 1, '选中的字没有复制出来'
    for h in (old.here, old.gone):
        kit.step(lambda: WIN._show_details(h), (library_ui.DetailsDialog, play))

    # 解析卡片上点标题打开。文案很长（抖音图文能有上千字）、窗口最小时也不挤在一起；每一段都能单独复制
    text = '\n'.join(f'{i}、今天去了一趟山里，路上下着小雨，雾很大，走到半山腰的时候太阳突然出来了。' for i in range(40))
    clip = QGuiApplication.clipboard()
    WIN.resize(WIN.minimumSize())
    for title, desc, want in ((' '.join(text.split()), text, {'复制文案': text}), ('字' * 600, text, {'复制标题': '字' * 600, '复制简介': text}),
                              ('标题', '-', {'复制标题': '标题'})):
        def parsed(d):
            d.fill({})
            kit.spin()
            names = [b.text() for b in d.findChildren(QPushButton)]
            assert names == ['复制全部', *want, '关闭'], names
            for b in [b for b in d.findChildren(QPushButton) if b.text() in want]:
                name = b.text()
                b.click()
                assert (clip.text(), b.text()) == (want[name], '已复制'), name
            assert [b.text() for b in d.findChildren(QPushButton)].count('已复制') == 1, '看不出刚才复制的是哪一段'
            top = lambda w: w.mapTo(d, QPoint()).y()            # noqa: E731
            assert top(d.title) + d.title.height() <= top(d.area) and top(d.area) + d.area.height() <= top(b), '挤在一起了'
            assert d.title.height() < 60, '标题占了太多地方'
            shown = [v.value for v in d.findChildren(library_ui._Value) if v.isVisible()]
            assert title == '标题' or title in shown or desc in shown, '看不到完整的标题'
        with mock.patch.dict(kit.INFOS, {'video': dict(kit.VIDEO, title=title, description=desc)}):
            row, = kit.parse('video')
            head, = row.card.findChildren(widgets.TitleLink)
            kit.step(lambda: QTest.mouseClick(head, Qt.LeftButton), (library_ui.DetailsDialog, parsed))
        kit.reset()
    WIN.resize(1280, 860)


@opens('login_ui.LoginDialog', 'ui.Dialog')
def open_login():
    url = 'https://www.youtube.com/watch?v=x'
    say = {state: login_check.Login('youtube.com', 'YouTube', state, '小明') for state in (login_check.OK, login_check.SAVED, login_check.BAD)}

    def finish(d):
        kit.spin(lambda: d.done_btn.isEnabled(), why='浏览器打开了')
        d._poll()                                       # 浏览器还开着
        kit.spin(lambda: not d._busy, why='看完浏览器在不在')
        d.done_btn.click()
        kit.spin(lambda: not kit.shown(d), why='读完登录信息')
    kit.step(lambda: WIN.login_for_url(url), (login_ui.LoginDialog, lambda d: d.cancel_btn.click()))
    kit.step(lambda: WIN.login_for_url(url), (login_ui.LoginDialog, finish), ui.Dialog)       # 没读到登录：再告诉一声
    with mock.patch.object(site_login, 'has_login', lambda *_: True), mock.patch.object(site_login, 'save', lambda *_: 1):
        for state, got in say.items():
            with mock.patch.object(login_check, 'check', lambda *_a, **_k: got):
                kit.step(lambda: WIN.login_for_url(url), (login_ui.LoginDialog, finish), *[ui.Dialog] * (state == login_check.BAD))
    with mock.patch.object(browser, 'available', lambda: False):
        kit.step(lambda: WIN.login_for_url(url), ui.Dialog)
    kit.step(lambda: WIN.login_for_url(kit.VIDEO['webpage_url']), bili_dialog.BiliLoginDialog)          # B站有自己的扫码登录


@opens('pan_ui.QRLoginDialog')
def open_pan_login():
    def token(d):
        d.edit.setText('x=1')
        d.accept()

    def play(d):
        kit.spin(lambda: d.qr_id, why='二维码来了')
        kit.look(d, 'pan-qr')
        for ENGINE.qr in ('scanned', 'expired'):
            d._poll()
            kit.spin(least=6)
        d.start()
        kit.spin(least=6)
        if d.provider == 'uc':
            # 换成网页登录时，迟到的扫码确认不能再关闭新窗口或替换账号。
            ENGINE.hold, ENGINE.qr = 'pollQR', 'confirmed'
            d._poll()
            kit.spin(lambda: ENGINE.held)
            late = ENGINE.held.pop()
            ENGINE.hold = ''
            with mock.patch('app.uc_login.login', return_value=''):
                d._uc_login()
            assert late['id'] in ENGINE.stopped
            WIN.pan._message.emit(late)
            kit.spin(lambda: d.qr_id)
            assert kit.shown(d) and not d.account
            with mock.patch('app.uc_login.login', return_value='sample'):
                d._uc_login()
            kit.spin(lambda: not kit.shown(d), why='UC 官网登录验证成功')
            return
        d._open()
        d._copy()
        kit.step(d._token, (folder_dialog.TextDialog, token))
    for provider in pan.LOGIN_PROVIDERS:
        if provider == 'xunlei':
            continue
        kit.step(lambda: WIN.pan_login(provider), (pan_ui.QRLoginDialog, play))
        kit.clean(provider)
    # 因为没登录没下成的：登录好了自动接着下
    ENGINE.qr = 'confirmed'
    kit.pan_card()
    kit.pan_batch('failed', needLogin=True)
    kit.step(lambda: WIN.pan_login('quark'), (pan_ui.QRLoginDialog, lambda d: kit.spin(lambda: not kit.shown(d), why='扫码成功以后自己关掉')))
    assert 'resumeMany' in [m for m, _ in ENGINE.calls]
    # 二维码还没来就关掉了：来了以后不能再对着看不见的窗口一直查
    ENGINE.qr, ENGINE.hold = 'waiting', 'startQR'
    old = []
    kit.step(lambda: WIN.pan_login('quark'), (pan_ui.QRLoginDialog, old.append))
    WIN.pan._message.emit(ENGINE.held.pop())
    kit.spin()
    assert not (shiboken6.isValid(old[0]) and old[0].timer.isActive()), '关掉以后又查了起来'


@opens('pan_ui.XunleiLoginDialog')
def open_xunlei_login():
    def finish(d):
        kit.look(d, 'xunlei-login')
        kit.spin(lambda: not kit.shown(d), why='在独立官网窗口登录后自动关闭')

    def cancel(d):
        kit.spin(lambda: not d.timer.isActive(), why='取消登录后不再验证')
        assert not d.account

    with mock.patch('app.xunlei.login', return_value=''):
        kit.step(lambda: WIN.pan_login('xunlei'), (pan_ui.XunleiLoginDialog, cancel))
    assert not [m for m, _ in ENGINE.calls if m == 'loginToken']
    with mock.patch('app.xunlei.login', return_value='a' * 32):
        kit.step(lambda: WIN.pan_login('xunlei'), (pan_ui.XunleiLoginDialog, finish))
    assert ('loginToken', {'provider': 'xunlei', 'token': 'a' * 32}) in ENGINE.calls


@opens('pan_ui.CaptchaDialog')
def open_captcha():
    def answer(d):
        d.edit.setText('abcd')
        d.accept()
    for i, act in enumerate((answer, lambda d: d._change(), None)):
        ENGINE.captchas = [ENGINE.captcha(f'c{i}')]
        kit.step(lambda: ENGINE.event('captcha', None), (pan_ui.CaptchaDialog, act), wait=0.3)
        ENGINE.captchas = []
    asked = [m for m, _ in ENGINE.calls if 'Captcha' in m and m != 'pendingCaptchas']
    assert asked == ['submitCaptcha', 'refreshCaptcha', 'cancelCaptcha'], asked


@opens('search_panel.SearchPanel')
def open_search():
    kit.seed()

    def play(d):
        for q in ('', '视频', '自己的', '没有这种东西'):
            d.edit.setText(q)
            d.refresh()
            kit.look(d, f'search-{q}')
        d.edit.setText('')
        d.refresh()
        for key in (Qt.Key_Down, Qt.Key_Up, Qt.Key_Return):
            QTest.keyClick(d.edit, key)
    kit.step(WIN._open_search, (search_panel.SearchPanel, play), loose=True)

    def make():                     # 搜出来的每一行都点一遍
        kit.reset()
        kit.seed()
        WIN._open_search()
        WIN.search_panel.edit.setText('视频')
        WIN.search_panel.refresh()
        return WIN.search_panel
    kit.click_all(make)


@opens('section_dialog.SectionDialog')
def open_section():
    row, = kit.parse('video')

    def play(d):
        d.start.setText('abc')
        assert not d.ok.isEnabled()
        d.start.setText('0:10')
        d.end.setText('0:30')
        d.precise_box.setChecked(True)
        kit.look(d, 'section')
        d._accept()
    for _ in range(2):              # 第二次：这一段已经在下载列表里了
        kit.step(lambda: WIN._download_section(token_of(row)), (section_dialog.SectionDialog, play))
        assert len(WIN.manager.tasks) == 1


@opens('settings_dialog.SettingsPanel')
def open_settings():
    kit.step(WIN._open_settings, settings_dialog.SettingsPanel)
    WIN._open_settings()
    QTest.mouseClick(WIN.settings_panel, Qt.LeftButton, pos=QPoint(2, 2))           # 点面板外面：关掉
    assert not kit.shown(WIN.settings_panel)


@opens('tg_ui.TgLoginDialog')
def open_tg_login():
    def play(d):
        kit.spin(least=6)
        d._mode('phone')
        d.phone.setText('+8613000000000')
        d._send_code()
        kit.spin(least=6)
        kit.look(d, 'tg-code')
        d._resend()
        kit.spin(least=6)
        d._apply({'stage': 'code', 'codeVia': 'sms', 'codeLen': 5, 'nextVia': ''})
        d.code.setText('12345')
        d._sign_in()
        kit.spin(least=6)
        kit.look(d, 'tg-password')
        d._apply({'stage': 'error', 'error': '出错了'})
        d._show_api()
        kit.look(d, 'tg-api')
        d._save_api()                               # 没填：提示一下
        d.api_id.setText('123')
        d.api_hash.setText('a' * 32)
        d._save_api()
        kit.spin(least=6)
        d._save_api(reset=True)
        kit.spin(least=6)
        d._mode('qr')
        d._restart()
        kit.spin(least=6)
        d._poll()
        kit.spin(least=6)

    def done(d):
        d._apply({'stage': 'password', 'hint': '提示'})
        d.pw.setText('x')
        d._password()
        kit.spin(lambda: not kit.shown(d), why='登录成功以后自己关掉')
    ENGINE.fails['tgOpen'] = '请先登录 Telegram'
    card = kit.tg_card()
    ENGINE.fails.clear()
    ENGINE.status = {**ENGINE.status, 'loggedIn': False, 'user': None}
    kit.step(WIN.tg_login, (tg_ui.TgLoginDialog, play))
    kit.step(WIN.tg_login, (tg_ui.TgLoginDialog, done))
    kit.spin(lambda: card.state == 'list', why='登录好了，频道自动重新打开')


@opens('tg_ui.TgPickerDialog')
def open_tg_picker():
    def play(d):
        kit.spin(lambda: d.tree.topLevelItemCount() == 5, why='对话列表来了')
        d._filter('对话 3')
        d._filter('')
        d.tree.topLevelItem(1).setCheckState(0, Qt.Checked)
        kit.look(d, 'tg-picker')
        d.accept()
    kit.step(WIN.tg_pick_channel, (tg_ui.TgPickerDialog, play))
    assert len(WIN.tg_cards) == 1
    kit.step(WIN.tg_pick_channel, (tg_ui.TgPickerDialog, lambda d: d._double(d.tree.topLevelItem(2), 0)))
    assert len(WIN.tg_cards) == 2
    ENGINE.fails['tgDialogs'] = '没有网络'
    kit.step(WIN.tg_pick_channel, tg_ui.TgPickerDialog)


@opens('update_ui.UpdateDialog')
def open_update():
    def play(d):
        d._go_mirror()
        d._download(REL, 'GitHub')
        d._on_progress(d._run, 0.5)
        kit.look(d, 'update-downloading', now=True)
        kit.spin(lambda: not d._busy, why='下不动')
        kit.look(d, 'update-failed')
        d._download(REL, '镜像')
        d._later()                      # 下载中：这个按钮是「取消」
    kit.step(lambda: WIN.show_update(REL), (update_ui.UpdateDialog, play))
    kit.step(lambda: WIN.show_update(REL), (update_ui.UpdateDialog, lambda d: d._go()))          # 免安装版：去网页下载
    kit.look(WIN, 'update-hint')
    kit.step(lambda: WIN.show_update(), (update_ui.UpdateDialog, lambda d: d.skip_btn.click()))
    assert WIN.settings.skip_app_version == '99.0.0'
    WIN.settings.skip_app_version = ''


@opens('widgets.CoverDialog')
def open_cover():
    row, = kit.parse('video')
    kit.spin(lambda: WIN.thumbs.has_raw(row.cover_url), why='封面下好')

    def play(d):
        next(b for b in kit.buttons(d) if b.text() == '复制图片').click()
        d._save()
    kit.step(lambda: WIN._preview_cover(token_of(row)), (widgets.CoverDialog, play))
    assert [n for n in os.listdir(kit.SAVE) if n.endswith('[封面].jpg')], '封面没有存下来'


# ------------------------------------------------------------ 测试
class SnapshotTextTest(unittest.TestCase):
    def test_temp_path_with_spaces(self):
        box = r'C:\测试 Temp [QA]\vd-test-a_b'
        with mock.patch.object(kit, 'BOX', box):
            self.assertEqual(kit._plain(r'C:\测试 T…A]\vd-test-a_b\下载\评论'), '<路径>')
            self.assertEqual(kit._plain(r'C:\测… Temp [QA]\vd-test-a_b\下载 [灰]'), '<路径> [灰]')
            details = box.replace('_', '_\u200b')
            self.assertEqual(kit._plain(f'{details} 下一步'), '<路径> 下一步')
            with mock.patch.object(kit, 'BOX', box + '_'):
                self.assertEqual(kit._plain(f'{details}_\u200b\\下载 下一步'), '<路径> 下一步')
            url = 'https:/\u200b/\u200bexample.com/\u200bpage'
            self.assertEqual(kit._plain(url), url)
            self.assertEqual(kit._plain(f'{box} {url}'), f'<路径> {url}')
            wrapped = box.replace('\\', '\\\u200b')
            self.assertEqual(kit._plain(f'位置 {wrapped}\\设置 下一步'), '位置 <路径> 下一步')
            self.assertEqual(kit._plain(rf'已存到 {box}\下载 打开文件夹'), '已存到 <路径> 打开文件夹')
            self.assertEqual(kit._plain(f'<b>{box}</b> 再试'), '<路径> 再试')
            self.assertEqual(kit._plain('c:/测试 Temp [QA]/vd-test-a_b/下载，继续'), '<路径>，继续')
            self.assertEqual(kit._plain(rf'{box}-other\下载'), r'<路径> Temp [QA]\vd-test-a_b-other\下载')
            self.assertEqual(kit._plain(r'D:\下载 打开 取消'), '<路径> 打开 取消')


@needs('PySide6')
class DialogTest(kit.Smoke):
    def test_every_dialog_is_listed(self):
        """app/ 里每个弹窗类（直接、间接继承 QDialog、ui.Overlay 的）都在 DIALOGS 里有一段真的打开它的步骤"""
        bases = {}
        for mod, tree in app_code().items():
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    bases[f'{mod}.{node.name}'] = {b.attr if isinstance(b, ast.Attribute) else getattr(b, 'id', '') for b in node.bases}
        found, names = set(), {'QDialog', 'Overlay'}
        while True:
            more = {full for full, b in bases.items() if b & names} - found
            if not more:
                break
            found |= more
            names |= {full.split('.')[1] for full in more}
        self.assertEqual(found - {'ui.Overlay', 'ui.Modal'}, set(DIALOGS))


def _dialog_test(fn):
    def test(self):
        kit.SEEN.clear()
        fn()
        self.assertEqual({n for n, f in DIALOGS.items() if f is fn} - kit.SEEN, set(), '登记了，但是没有真的打开')
        kit.spin()
        self.assertEqual({type(d).__name__ for d in WIN.findChildren(QDialog)} - {'CommentDialog'}, set(), '关掉了却没有删，要用 ui.Modal')
    return test


for _fn in dict.fromkeys(DIALOGS.values()):
    setattr(DialogTest, 'test_' + _fn.__name__, _dialog_test(_fn))


@needs('PySide6')
class PageTest(kit.Smoke):
    def test_pages(self):
        """四个页面各开一遍，再用「后退 / 前进」（快捷键、鼠标侧键）走回来"""
        kit.seed()
        self.assertEqual(set(WIN.pages), {'parse', 'tasks', 'history', 'log'})
        for page in WIN.pages:
            with self.subTest(page):
                WIN._go(page)
                kit.settle()
                self.assertEqual(WIN.page, page)
                kit.look(WIN, f'page-{page}')
                kit.clean(page)
        for go, page in (lambda: WIN.nav_step(-1), 'history'), (lambda: WIN.nav_step(1), 'log'), \
                (lambda: QTest.mouseClick(WIN.sidebar, Qt.BackButton), 'history'):
            go()
            self.assertEqual(WIN.page, page)

    def test_click_around(self):
        """侧边栏、每一页上能点的都点一遍（历史里有记录、下载页有任务的时候）"""
        def expand():
            for s in WIN.history.sections():
                if s['count']:
                    WIN._toggle_section(s['id'])

        def grid():
            WIN._show_downloads_here()
            WIN._set_library_view('grid')
        nothing = lambda: None      # noqa: E731
        for what, page, then in (('侧边栏', 'history', expand), ('首页', 'parse', nothing), ('下载页', 'tasks', nothing), ('日志', 'log', nothing),
                                 ('解析过的', 'history', nothing), ('下载过的', 'history', WIN._show_downloads_here), ('大封面', 'history', grid)):
            def make():
                kit.reset()
                kit.seed(more=8 if what == '侧边栏' else 0)
                kit.download(core.DONE, filepath=kit.saved_file())
                kit.pan_batch('completed')
                WIN._go(page)
                then()
                kit.settle()
                for cls in (gui.HistoryRow, gui.ParseRow):
                    for row in WIN.pages['history'].findChildren(cls):
                        row.ops.show()          # 鼠标移上去才出来的那几个按钮
                return WIN.sidebar if what == '侧边栏' else WIN.pages[page]
            with self.subTest(what):
                kit.click_all(make)

    def test_history_batch(self):
        kit.seed()
        WIN._go('history')
        WIN._filter_kind(None)
        kit.settle()
        rows = WIN.pages['history'].findChildren(gui.ParseRow)
        self.assertEqual(len(rows), 2)
        with mock.patch.object(WIN, '_submit_text') as old:
            for r in rows:
                QTest.mouseClick(r, Qt.LeftButton)
            self.assertEqual(old.call_count, 2)
        WIN.hist_pick.click()
        self.assertEqual(WIN.hist_send.text(), '全部解析')
        for r in reversed(rows):
            QTest.mouseClick(r, Qt.LeftButton)
        self.assertTrue(WIN.hist_send.isEnabled())
        self.assertTrue(WIN.hist_clear_btn.isHidden())
        with mock.patch.object(WIN, '_submit_text') as send:
            WIN.hist_send.click()
            WIN.hist_send.click()
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[0].splitlines(), [r.rec['url'] for r in rows])
            send.call_args.args[1]((0, 2))
        WIN._go('history')
        kit.settle()
        WIN.hist_pick.click()
        WIN.pages['history'].findChildren(gui.ParseRow)[0].pick.click()
        WIN._filter_kind('video')
        kit.settle()
        self.assertFalse(WIN.hist_send.isEnabled())
        self.assertFalse(WIN.hist_picking)
        WIN._show_downloads_here()
        kit.settle()
        self.assertFalse(WIN.hist_pick.isHidden())

    def test_history_sections_selection(self):
        old = kit.seed(more=160)
        WIN._go('history')
        WIN._show_downloads_here()
        kit.settle()
        WIN.hist_pick.click()
        WIN.hist_all.click()
        kit.settle()
        self.assertEqual(len(WIN.hist_selected), 162)
        WIN._more_history()
        kit.settle()
        self.assertTrue(all(row.pick.isChecked() for row in WIN.hist_rows))
        WIN.hist_rows[0].pick.click()
        self.assertEqual(len(WIN.hist_selected), 161)
        WIN._filter_history(old.section['id'])
        kit.settle()
        self.assertFalse(WIN.hist_picking)
        self.assertTrue(WIN.hist_clear_btn.isHidden())
        WIN._set_library_view('grid')
        kit.settle()
        WIN.hist_pick.click()
        card, = WIN.hist_rows
        QTest.mouseClick(card, Qt.LeftButton)
        self.assertEqual(WIN.hist_selected, {old.here['id']})
        with mock.patch.object(WIN, '_submit_text') as send:
            WIN.hist_send.click()
            self.assertEqual(send.call_args.args[0], old.here['url'])
            send.call_args.args[1]((0, 0))
        WIN._set_library_view('list')
        kit.settle()
        WIN.hist_pick.click()
        QTest.mouseClick(WIN.hist_rows[0], Qt.LeftButton)
        kit.step(WIN.hist_delete.click, ui.Dialog)
        self.assertEqual(WIN.history.count(), 162)
        kit.step(WIN.hist_delete.click, (ui.Dialog, kit.agree))
        kit.settle()
        self.assertEqual(WIN.history.count(), 161)
        self.assertTrue(os.path.isfile(old.here['filepath']))
        WIN._filter_history(old.parses['pan']['section_id'])
        kit.settle()
        WIN.hist_pick.click()
        kit.step(WIN.hist_delete.click, (ui.Dialog, kit.agree))
        kit.settle()
        self.assertEqual(WIN.history.parse_count(), 1)
        self.assertEqual(WIN.history.parse_count('video'), 1)

    def test_history_selection_disappears(self):
        kit.seed()
        WIN._go('history')
        WIN._show_downloads_here()
        kit.settle()
        WIN.hist_pick.click()
        WIN.hist_rows[0].pick.click()
        self.assertEqual(len(WIN.hist_selected), 1)
        WIN.history.delete_selected(*WIN.hist_scope, WIN.hist_selected)
        WIN._refresh_history()
        kit.settle()
        self.assertTrue(WIN.hist_rows)
        self.assertFalse(WIN.hist_picking)
        self.assertTrue(WIN.hist_actions.isHidden())

    def test_history_clear_preserves_new_rows(self):
        """顶部清空按钮与多选一样，只删除确认时看到的范围。"""
        old = kit.seed()
        h = WIN.history
        legacy = h.add_record('legacy', '旧记录', '网盘', '', 'old', '', 'other', 2, kind='pan')
        WIN._go('history')
        WIN._show_downloads_here()
        kit.settle()

        def save_download(d):
            h.add_record('fresh', '刚完成', 'B站', '', 'new', '720p', 'keep', 1)
            kit.agree(d)

        kit.step(WIN._clear_history, (ui.Dialog, save_download))
        kit.settle()
        self.assertEqual([r['url'] for r in h.recent(kind='video')], ['new'])
        self.assertIsNotNone(h.record(legacy))
        self.assertTrue(os.path.isfile(old.here['filepath']))

        WIN._filter_kind('pan')
        kit.settle()

        def save_share(d):
            h.add_parse('pan', 'new', '新解析', '测试', '', 'new')
            kit.agree(d)

        kit.step(WIN._clear_history, (ui.Dialog, save_share))
        kit.settle()
        self.assertEqual([r['url'] for r in h.parses(kind='pan')], ['new'])
        self.assertEqual(h.parse_count('video'), 1)

    def test_history_mixed_append(self):
        kit.seed()
        previous, = kit.parse('video')
        WIN._new_parse()
        for i, url in enumerate(('bad', 'https://example.com/page', 'https://example.com/page')):
            WIN.history.add_parse('video', f'same{i}', '同名', '测试', '', url)
        WIN._go('history')
        WIN._filter_kind(None)
        kit.settle()
        WIN.hist_pick.click()
        for row in WIN.hist_rows:
            if row.rec['kind'] == 'pan' or row.rec['title'] == '同名':
                row.pick.click()
        pending = WIN._new_row('https://example.com/pending')
        WIN.rows[pending].state = 'parsing'
        with mock.patch.object(WIN, '_go', wraps=WIN._go) as nav, mock.patch.object(WIN, 'notify') as messages:
            WIN.hist_send.click()
            WIN.hist_send.click()
            kit.spin(lambda: not WIN.hist_submitting)
            kit.settle()
            self.assertIn(previous.token, WIN.rows)
            self.assertIn(pending, WIN.rows)
            self.assertEqual(len(WIN.pan_cards), 1)
            self.assertEqual(sum(r.url == 'https://example.com/page' for r in WIN.rows.values()), 1)
            self.assertEqual([c.args for c in nav.call_args_list], [('parse',)])
            self.assertTrue(any('未识别 1' in c.args[0] and '重复或已有 1' in c.args[0] for c in messages.call_args_list))
            self.assertFalse(WIN.task_views)

    def test_history_late_reply(self):
        kit.seed()
        WIN._go('history')
        kit.settle()
        bg, replies = WIN._bg, []

        def hold(work, done=None, what=''):
            if what == '读取历史记录':
                replies.append((done, work()))
            else:
                return bg(work, done, what)

        with mock.patch.object(WIN, '_bg', hold):
            for first, last, mode in ((2, 3, 'downloads'), (3, 0, 'parses')):
                WIN.hist_filters.itemAt(first).widget().click()
                WIN.hist_filters.itemAt(last).widget().click()
                self.assertEqual(len(replies), 2)
                with mock.patch.object(WIN, '_apply_history', wraps=WIN._apply_history) as apply:
                    for done, result in reversed(replies):
                        done(result)
                    apply.assert_called_once_with(replies[-1][1])
                self.assertEqual(WIN.hist_mode, mode)
                replies.clear()
            # 点击遍历每次都重置窗口。上次的下载记录可能在重置后才送到。
            WIN._show_downloads_here()
            done, result = replies[-1]
            self.assertTrue(result['recs'])
            kit.reset()
            self.assertEqual(WIN.hist_mode, 'parses')
            with mock.patch.object(WIN, '_apply_history') as apply:
                done(result)
                apply.assert_not_called()
        kit.settle()

    def test_history_views(self):
        old = kit.seed(more=80)
        WIN._go('history')
        for what, how in (('全部', lambda: WIN._filter_kind(None)), ('视频', lambda: WIN._filter_kind('video')),
                          ('网盘', lambda: WIN._filter_kind('pan')), ('下载好的', WIN._show_downloads_here),
                          ('更多', WIN._more_history), ('画面墙', lambda: WIN._set_library_view('grid')), ('更多画面', WIN._more_history),
                          ('搜索', lambda: WIN._filter_history('旧')), ('列表', lambda: WIN._set_library_view('list')),
                          ('下载过的', WIN._show_downloads), ('分区', lambda: WIN._show_section(old.section['id'])),
                          ('分区里的下载', WIN._show_downloads_here), ('不看分区', lambda: WIN._filter_history(None))):
            with self.subTest(what):
                how()
                kit.settle()
                kit.spin(least=10)
                kit.look(WIN, f'history-{what}')
                area = WIN.hist_scroll
                for how in (lambda: kit.wheel(area.viewport()), lambda: kit.wheel(area.viewport(), 0, -30),
                            lambda: kit.drag(area.overlay, 0, 40), lambda: kit.drag(area.overlay, 0, -40)):
                    how()
                    kit.spin(least=6)
                kit.clean(what)
        for mode in ('downloads', 'parses'):            # 清空：问一声；取消的还在，确定的没了
            with self.subTest('清空', mode=mode):
                kit.seed()
                WIN._filter_kind(None) if mode == 'parses' else WIN._show_downloads()
                kit.settle()
                self.assertTrue(left(mode))
                kit.step(WIN._clear_history, ui.Dialog)
                self.assertTrue(left(mode))
                kit.step(WIN._clear_history, (ui.Dialog, kit.agree))
                kit.settle()
                self.assertFalse(left(mode))

    def test_settings_pages(self):
        """设置每一页：每个开关、下拉框、数字、按钮都动一遍，动完恢复原样"""
        keep = dataclasses.asdict(WIN.settings)
        WIN._open_settings()
        panel = WIN.settings_panel
        self.addCleanup(lambda: kit.shown(panel) and panel.close_panel())

        def make(key):
            if not kit.shown(panel):                    # 「再看一遍新手引导」会把设置关掉
                WIN._open_settings(key)
            panel.show_page(key)
            kit.spin(least=6)
            return panel.pages[key]
        for key, *_ in panel._page_list:
            with self.subTest(key):
                page = make(key)
                kit.look(panel, f'settings-{key}')
                kit.clean(key)
                for cb in page.findChildren(QComboBox):
                    kit.step(lambda: kit.each_item(cb), loose=True)
                    kit.clean(f'下拉框 {[cb.itemText(i) for i in range(cb.count())][:4]}')
                for sp in page.findChildren(QAbstractSpinBox):
                    sp.stepUp()
                    sp.stepDown()
                    kit.spin()
                for ed in page.findChildren(QLineEdit):
                    if not isinstance(ed.parent(), (QComboBox, QAbstractSpinBox)):
                        was = ed.text()
                        for text in ('abc', was):
                            ed.setText(text)
                            ed.editingFinished.emit()
                            kit.spin(least=45)          # 帮助页边打字边搜，停 150 毫秒才开始搜
                            kit.look(panel)
                kit.clean('数字、输入框')
                # 不点的：「检查并更新」要跑 pip（test_settings_core 里单独测）；退出登录 test_settings_accounts 里测
                kit.click_all(lambda: make(key), skip=('检查并更新',))
        for name, value in keep.items():
            setattr(WIN.settings, name, value)
        WIN._save_settings()

    def test_settings_accounts(self):
        """设置里的账号：网站、网盘、Telegram、B站、谷歌云盘各种登录状态都显示一遍，重新登录、退出登录都点一遍"""
        site = site_login.listed()[0]
        said = [login_check.Login(site.key, site.name, s, '小明') for s in (login_check.OK, login_check.BAD, login_check.SAVED)]
        said.append(dataclasses.replace(said[-1], offline=True))
        gone = []
        with (mock.patch.object(site_login, 'status', lambda: {site.key: {'browser': 'Edge'}}),
              mock.patch.object(site_login, 'logout', gone.append),
              mock.patch.object(login_check, 'check_all', lambda keys, _s, _saved, _force, _log, got: [got(x) for x in said])):
            WIN._open_settings('network')
            panel = WIN.settings_panel
            self.addCleanup(panel.close_panel)
            kit.spin(least=10)
            panel._recheck_logins()
            kit.spin(least=10)
            for x in said:
                panel._show_site(x)
                kit.look(panel, f'site-{x.state}')
            kit.click_all(panel.sites_box.parentWidget, skip=('退出登录', '浏览'))
            kit.step(lambda: panel._site_logout(site), (ui.Dialog, kit.agree))
            kit.spin(lambda: gone, why='退出网站登录')
            panel.site_other.setText('https://www.example.com/x')
            kit.step(panel._site_other, login_ui.LoginDialog)
        for account in (ENGINE.account('baidu'), {**ENGINE.account('baidu'), 'expired': True},
                        {**ENGINE.account('baidu'), 'expiresAt': int(time.time()) + 9999}, ENGINE.account('baidu', False)):
            panel._show_pan_account(account)
            panel._show_pan_account(account, offline=True)
            kit.look(panel, 'pan-account')
        for info in ({'name': '小明', 'vip': True}, {'name': '', 'expired': True}, None):
            WIN.bili_account = info
            panel.refresh_account()
            kit.look(panel, 'bili-account')
        kit.step(WIN.tg_logout, (ui.Dialog, kit.agree))
        self.assertIn(('tgLogout', {}), ENGINE.calls)
        kit.clean('账号')
        panel.show_page('cloud')
        key = os.path.join(kit.BOX, 'client_secret.json')
        with open(key, 'w', encoding='utf-8') as f:
            json.dump({'installed': {'client_id': 'x', 'client_secret': 'y'}}, f)
        kit.FILES[:] = [__file__]
        kit.step(panel._cloud_import, ui.Dialog)                # 不是密钥文件
        with mock.patch.object(gdrive, 'CLIENT_PATH', os.path.join(kit.BOX, 'client.json')), kit.cloud_on('running'):
            kit.FILES[:] = [key]
            with mock.patch.object(gdrive, 'Auth', lambda _s: WIN.cloud_drive.auth):
                panel._cloud_import()
            panel._cloud_login_clicked()                        # 换了密钥：重新连接
            kit.spin(lambda: WIN.cloud_drive.auth.logged_in and panel.cloud_btn.text() == '断开', why='连上谷歌云盘')
            kit.look(panel, 'cloud-on')
            kit.step(panel._cloud_login_clicked, (ui.Dialog, kit.agree))
            self.assertFalse(WIN.cloud_drive.auth.logged_in)

    def test_settings_ai(self):
        """设置里的 AI 助手：准备对话文件夹、复制命令、移除，被人改过的文件不覆盖；正在下载几个显示出来"""
        WIN._open_settings('ai')
        panel = WIN.settings_panel
        self.addCleanup(panel.close_panel)
        folder = pathlib.Path(WIN.ai.folder)
        self.assertTrue(folder.is_relative_to(config.DATA))                 # 测试时不许碰到真的对话文件夹
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)

        def buttons():
            return [b.text() for b in panel.pages['ai'].findChildren(QPushButton) if kit.shown(b)]

        def press(text):
            kit.spin(lambda: text in buttons(), why=text)
            kit.press(next(b for b in panel.pages['ai'].findChildren(QPushButton) if kit.shown(b) and b.text() == text))
        self.assertIn('准备并打开', buttons())
        kit.OPENED.clear()
        with mock.patch.object(WIN.ai, 'prepare', side_effect=ai_assistant.Problem('unsafe_path', '请使用普通本地目录。')):
            kit.step(lambda: press('准备并打开'), ui.Dialog)
        self.assertFalse(kit.OPENED)
        with mock.patch.object(runtime_update, 'ensure', side_effect=OSError) as ensure:
            press('准备并打开')
            kit.spin(lambda: ensure.called, why='顺便准备 YouTube 组件')
        self.assertIn(('startfile', str(folder)), kit.OPENED)
        self.assertTrue((folder / '.mcp.json').is_file() and (folder / '.codex' / 'config.toml').is_file())
        self.assertNotIn('准备并打开', buttons())
        self.assertEqual(panel.ai_desc._status, str(folder))
        kit.look(panel, 'ai')

        press('复制路径')
        self.assertEqual(QGuiApplication.clipboard().text(), str(folder))
        for name, start in (('Claude Code', 'claude mcp add --scope user link_downloader -- '),
                            ('Codex', 'codex mcp add link_downloader -- '), ('通用配置', '{')):
            press(name)
            self.assertTrue(QGuiApplication.clipboard().text().startswith(start), name)

        # 改过的文件不覆盖，文件夹照样打开。软件带了新的说明才提一句，不是每次都提
        rules = folder / 'AGENTS.md'
        rules.write_text('我改过', encoding='utf-8')
        ensure = self.enterContext(mock.patch.object(runtime_update, 'ensure', side_effect=OSError))
        render = workspace.render
        for text, hint in ((workspace.RULES, False), ('新的说明', True)):
            kit.OPENED.clear()
            with mock.patch.object(workspace, 'render', lambda command, rules, text=text: render(command, rules=text)):
                press('打开')
            self.assertEqual(kit.OPENED, [('startfile', str(folder))])
            self.assertEqual(rules.read_text(encoding='utf-8'), '我改过')
            self.assertEqual('AGENTS.md 改过' in panel.ai_desc._status, hint)
        kit.look(panel, 'ai-kept')
        with mock.patch.object(WIN.ai, 'prepare', side_effect=OSError), kit.expect('说明没有更新'):    # 原来的照样能用
            kit.OPENED.clear()
            press('打开')
            self.assertEqual(kit.OPENED, [('startfile', str(folder))])
        with mock.patch.object(WIN.ai, 'remove', side_effect=OSError('正被占用')):
            kit.step(lambda: press('移除'), (ui.Dialog, kit.agree), ui.Dialog)
        kit.step(lambda: press('移除'), (ui.Dialog, kit.agree))
        self.assertEqual([p.name for p in folder.iterdir()], ['AGENTS.md'])
        self.assertIn('AGENTS.md 改过，留着没有删', WIN.toast._text)
        self.assertIn('准备并打开', buttons())
        rules.unlink()
        press('准备并打开')
        self.assertIn('link_downloader', rules.read_text(encoding='utf-8'))
        kit.step(lambda: press('移除'), (ui.Dialog, kit.agree))
        self.assertFalse(folder.exists())
        kit.spin(lambda: ensure.call_count == 4, why='每次打开都顺便准备 YouTube 组件')

        kit.OPENED.clear()
        with mock.patch.object(WIN.ai, 'installed', lambda: False):         # 助手被杀毒软件删了：先说清楚，不给用不了的配置
            for text in ('准备并打开', 'Codex'):
                QGuiApplication.clipboard().setText('原来的')
                kit.step(lambda: press(text), ui.Dialog)
                self.assertEqual(QGuiApplication.clipboard().text(), '原来的')
        self.assertFalse(kit.OPENED or folder.exists())

        self.assertNotIn('最近一天', panel.ai_files._status)
        with mock.patch.object(WIN.ai, 'jobs', lambda: {'running': 1, 'queued': 2, 'completed': 3, 'interrupted': 1, 'canceled': 5}):
            kit.spin(lambda: '最近一天' in panel.ai_files._status, why='正在下载的个数自己更新')
            self.assertIn('正在下载 1 个 · 排队 2 个 · 完成 3 个 · 失败 1 个', panel.ai_files._status)
            kit.look(panel, 'ai-jobs')

    def test_ai_downloads(self):
        """AI 工具请软件下载：启动下载进程，起不来只记日志；没下完时退出要问，也不能装新版本"""
        started = []

        def start(mode):
            started.append(mode)
            if len(started) == 1:
                raise OSError('没有权限')
            return types.SimpleNamespace(poll=lambda: None, kill=lambda: started.append('kill'), wait=lambda _t: 0)
        runtime = dataclasses.replace(WIN.ai.runtime)
        object.__setattr__(runtime, 'start', start)
        with mock.patch.object(WIN, 'ai', ai_assistant.Assistant(runtime)):
            WIN._ai_tick(False)
            self.assertEqual(started, [])
            with kit.expect('没能替 AI 工具下载'):
                WIN._ai_tick(True)
            WIN._ai_tick(True)
            WIN._ai_tick(False)
            self.assertEqual(started, ['app-drain'] * 2)
            before = WIN._update_busy_count()
            with mock.patch.object(WIN.ai, 'jobs', lambda: {'running': 1, 'queued': 1, 'completed': 9}):
                self.assertEqual(WIN._update_busy_count(), before + 2)
                with mock.patch.object(WIN.ai, 'downloading', lambda: False), tempfile.TemporaryDirectory() as home:
                    # AI 工具自己在下的：退出软件不影响它，更新软件要等它下完。没人在下时，断电留下的「下载中」不算
                    object.__setattr__(runtime, 'home', pathlib.Path(home))
                    lock = runtime.home / 'executor.lock'
                    self.assertEqual((WIN.ai.pending(), WIN._update_busy_count()), (0, before))
                    lock.touch()
                    self.assertEqual((WIN.ai.pending(), WIN._update_busy_count()), (0, before))
                    with execution_lock(lock) as mine:
                        self.assertTrue(mine)
                        self.assertEqual((WIN.ai.pending(), WIN._update_busy_count()), (0, before + 2))

                def asked(d):
                    said.append(' '.join(x.text() for x in d.findChildren(QLabel)))
                said = []
                kit.step(WIN._quit, (ui.Dialog, asked))
                self.assertFalse(getattr(WIN, '_shutting_down', False))
                self.assertIn('AI', said[0])
            WIN.ai.stop()
            self.assertEqual(started[-1], 'kill')

    def test_settings_core(self):
        """设置里的解析内核、YouTube 组件、软件更新：每种结果都显示一遍"""
        WIN._open_settings('core')
        panel = WIN.settings_panel
        self.addCleanup(panel.close_panel)
        for code, out in ((0, 'Successfully installed yt-dlp-2099.1.1'), (0, '没有新的'), (1, '没有网络')):
            panel._proc = types.SimpleNamespace(readAll=lambda: out.encode())
            panel._update_done(code, None)
            kit.look(panel, 'core')
        for result in ((True, '1', '2', True, ''), (True, '1', '1', False, ''), (False, '', '', False, '没有网络')):
            panel._frozen_update_done(*result)
            kit.look(panel, 'core')
        for ver in ('', '2.0.0'):
            with mock.patch('app.runtime_update.installed_version', lambda: ver):
                panel._refresh_deno()
                panel._deno_clicked()
                kit.spin(lambda: panel.deno_btn.isEnabled(), why='YouTube 组件查完')
        with mock.patch.object(app_update, 'check', lambda *_a, **_k: REL):
            kit.step(panel._check_app, update_ui.UpdateDialog)
            kit.step(panel._check_app, update_ui.UpdateDialog)          # 查到了：按钮变成「查看更新」
            WIN._check_app_update()
            kit.spin(lambda: WIN.update_hint.isVisible(), why='左下角提示新版本')
        WIN._app_rel = None
        WIN.update_hint.hide()
        with mock.patch('app.core_update.reset_frozen', lambda: None):
            panel._reset_core()
        WIN._core_new, WIN._core_pending, WIN._core_latest = '', False, False

    def test_import_legacy(self):
        """设置 → 关于 → 导入旧版数据：选错文件夹要说，选对了先问一声，问完先放在一边（重开软件才生效）"""
        WIN._open_settings('about')
        panel = WIN.settings_panel
        self.addCleanup(panel.close_panel)
        old = os.path.join(kit.BOX, '旧版')
        os.makedirs(old, exist_ok=True)
        kit.FILES[:] = [old]
        kit.step(panel._import_legacy, ui.Dialog)
        with open(os.path.join(old, 'config.json'), 'w', encoding='utf-8') as f:
            f.write('{}')
        kit.step(panel._import_legacy, (ui.Dialog, kit.agree), ui.Dialog)            # 第二次问「现在退出吗」：先不退
        self.assertEqual(os.listdir(config.PENDING), ['config.json'])
        os.remove(os.path.join(config.PENDING, 'config.json'))
        os.rmdir(config.PENDING)


def left(mode):
    """历史里还有几条：'downloads' 下载过的，'parses' 解析过的"""
    return WIN.history.count() if mode == 'downloads' else WIN.history.parse_count()


@needs('PySide6')
class MenuTest(kit.Smoke):
    """每个菜单的每一项都点一遍"""

    def test_account_menu(self):
        for info in (None, {'name': '小明', 'vip': True, 'vip_label': '年度大会员', 'expired': False}):
            def show():
                WIN._on_bili_status(info)
                WIN._account_menu_closed = 0
                WIN._account_menu()
            with self.subTest(info):
                kit.menu(show, skip=('退出程序',), wait=0.2)         # 退出在 QuitTest 里测
        WIN._on_bili_status({'name': '小明', 'expired': True})
        kit.step(WIN._bili_clicked, loose=True)
        WIN._on_bili_status(None)

    def test_sidebar_menus(self):
        make = {
            '视频记录': lambda old: WIN._item_menu(old.here, QPoint()), '文件不在的记录': lambda old: WIN._item_menu(old.gone, QPoint()),
            '视频解析记录': lambda old: WIN._parse_menu(old.parses['video'], QPoint()),
            '网盘解析记录': lambda old: WIN._parse_menu(old.parses['pan'], QPoint()),
            '自己的分区': lambda old: WIN._section_menu(old.section, QPoint()),
            '自带的分区': lambda old: WIN._section_menu(next(s for s in WIN.history.sections() if s['id'] != old.section['id']), QPoint()),
            '视频标题': lambda _: WIN._side_header_menu('video', QPoint()), '网盘标题': lambda _: WIN._side_header_menu('pan', QPoint())}
        for what, show in make.items():
            with self.subTest(what):
                kit.menu(lambda: show(kit.seed()))
        for s in WIN.history.sections():            # 「从侧边栏移除」点过了：放回来
            WIN.history.set_section_hidden(s['id'], False)

    def test_composer_menus(self):
        def folder_menu():
            # 每次点完移除或清空，下一轮仍要能点同一份菜单。
            WIN.settings.recent_dirs = [kit.SAVE]
            WIN._folder_menu()

        def plus():
            QGuiApplication.clipboard().setText('https://example.com/page')
            WIN._plus_menu()
        for what, show in (('清晰度', WIN._preset_menu), ('保存位置', folder_menu), ('加号', plus)):
            with self.subTest(what):
                kit.FILES[:] = [kit.SAVE] if what == '保存位置' else []
                kit.menu(show)
        WIN._set_preset('best')
        WIN._set_dir(kit.SAVE)

    def test_result_menus(self):
        def error():
            row, = kit.parse('video')
            kit.fail(row)
            return row
        for what, make in (('视频', lambda: kit.parse('video')[0]), ('图文', lambda: kit.parse('gallery')[0]),
                           ('直播', lambda: kit.parse('live')[0]), ('没解析成功', error), ('列表', kit.list_row)):
            with self.subTest(what):
                def show():
                    kit.reset()
                    row = make()
                    if row.cover_url:
                        kit.spin(lambda: WIN.thumbs.has_raw(row.cover_url), why='封面下好')
                    WIN._result_menu(token_of(row), QPoint())
                kit.menu(show)

    def test_task_menus(self):
        for what, make in kit.task_states():
            for cloud in (None, 'failed') if what.startswith('下好') else (None,):
                with self.subTest(what, cloud=cloud), kit.cloud_on(cloud) if cloud else contextlib.nullcontext():
                    def show():
                        kit.reset()
                        WIN._task_menu(make(), QPoint())
                    kit.menu(show)

    def test_pan_menus(self):
        def card_menu():
            kit.reset()
            kit.pan_card()._menu(QPoint())

        def folder_menu():
            kit.reset()
            kit.FILES[:] = [kit.SAVE]
            WIN.settings.recent_dirs = [kit.SAVE]
            kit.pan_card()._folder_menu()
        for show in (card_menu, folder_menu):
            with self.subTest(show.__name__):
                kit.menu(show)
        for status, cloud in (('running', None), ('paused', None), ('failed', None), ('completed', None), ('completed', 'failed')):
            with self.subTest(status, cloud=cloud), kit.cloud_on(cloud) if cloud else contextlib.nullcontext() as up:
                def batch_menu():
                    kit.reset()
                    WIN.pan_batch_menu(kit.pan_batch(status, filePath=kit.saved_file()), QPoint())
                self.assertEqual('重试上传到云盘' in kit.menu(batch_menu), bool(up and up.retried))

    def test_telegram_menus(self):
        def card_menu():
            kit.reset()
            kit.tg_card()._menu(QPoint())

        def folder_menu():
            kit.reset()
            kit.FILES[:] = [kit.SAVE]
            WIN.settings.recent_dirs = [kit.SAVE]
            kit.tg_card()._folder_menu()

        def row_menu():
            kit.reset()
            files = kit.tg_card().list
            files._menu(files.visualItemRect(files.topLevelItem(0)).center())
        for show in (card_menu, folder_menu, row_menu):
            with self.subTest(show.__name__):
                kit.menu(show)


@needs('PySide6')
class CardTest(kit.Smoke):
    @staticmethod
    def _pixiv_book(count=1):
        chapter = count == 1
        url = 'https://www.pixiv.net/novel/' + ('show.php?id=21' if chapter else 'series/35')
        book = dict(kind='novel', id='21', series_id='35', count=1) if chapter else dict(kind='series', id='35', count=count)
        info = dict(extractor_key='PixivNovel', id='novel-21' if chapter else 'series-35', title='山中游记',
                    webpage_url=url, vd_novel=book, vd_pixiv_uid='456', tags=['旅行'], description='书的简介')
        return core.ParsedVideo(url, info, info['title'], 'Pixiv', 0, '作者', core.build_options(info))

    def test_pixiv_chapter_opens_series_and_refreshes_updated_book(self):
        WIN._set_preset('audio')
        chapter = self._pixiv_book()
        whole = self._pixiv_book(6)
        token = WIN._new_row(chapter.url)
        WIN._on_parsed(token, chapter)
        kit.parsed()
        row = WIN.rows[token]
        self.assertEqual('单章 TXT', row.combo.currentText())
        chip, = [b for b in row.card.body.findChildren(ui.Chip) if b.text() == '解析整本']
        with mock.patch.object(WIN.parser, 'submit') as submit:
            chip.click()
            self.assertEqual(whole.url, submit.call_args.args[0])
            series, = [r for r in WIN.rows.values() if r.url == whole.url]
            WIN._on_parsed(series.token, whole)
            kit.parsed()
            self.assertFalse(any(b.text() == '解析整本' for b in series.card.body.findChildren(ui.Chip)))
            self.assertEqual('整本 TXT', series.combo.currentText())
            chip.click()
            self.assertEqual(2, submit.call_count)
            self.assertEqual(2, len(WIN.rows))
            WIN._on_parsed(series.token, self._pixiv_book(7))
            kit.parsed()
        self.assertEqual('TXT · 7 章', series.combo.currentData().tag)
        self.assertTrue(WIN._download_row(series.token))
        task, = WIN.manager.tasks
        self.assertEqual(('text', 'txt', False), (task.option.kind, task.option.format, task.save_cover))

    def test_pixiv_chapter_locked_before_download(self):
        """下载前又锁了一章：卡片、任务和记录都写实际存下的，「全部下载」不会每次再下一份"""
        book = self._pixiv_book(3)
        token = WIN._new_row(book.url)
        WIN._on_parsed(token, book)
        kit.parsed()
        row = WIN.rows[token]
        self.assertTrue(WIN._download_row(token))
        task, = WIN.manager.tasks
        kit.spin(lambda: task.id in WIN.task_lines and task.id in WIN.task_views, why='任务显示出来')
        tag = 'TXT · 2 章（共 3 章）'
        # manager._download_novel 下完以后换的就是这三样
        info = core.novel_saved(book.info, [2])
        book.info, book.options = info, core.build_options(info)
        task.option, = book.options
        task.filepath, task.status = os.path.join(kit.SAVE, '山中游记.txt'), core.DONE
        pathlib.Path(task.filepath).write_text('正文', encoding='utf-8')
        with mock.patch.object(WIN, '_history_of', return_value=[dict(quality=tag, exists=True, ts=time.time(), filepath=task.filepath)]):
            WIN._on_task_updated(task)
            kit.spin(lambda: row.combo.currentText() == '能看的 2 章 TXT', why='卡片跟着改')
            kit.spin(lambda: bool(row.hist), why='查到刚下的这一份')
            for view in (WIN.task_lines[task.id], WIN.task_views[task.id]):
                view.refresh()
                self.assertEqual(tag, view.tag._full)
            WIN._remove_task(task)
            WIN._download_all()
            kit.settle()
        self.assertFalse(WIN.manager.tasks)

    def test_pixiv_early_parse_and_late_history_autodownload_once(self):
        book = self._pixiv_book(6)
        token = WIN._new_row(book.url)
        row = WIN.rows[token]
        row.auto_download = True
        self.assertTrue(row.pending_render)
        WIN._on_parsed(token, book)
        self.assertTrue(row.auto_download)
        kit.spin(lambda: not row.auto_download, why='等绘制与历史查询后自动下载')
        self.assertEqual(1, len(WIN.manager.tasks))
        WIN._render_result(row)
        kit.settle()
        self.assertFalse(row.auto_download)
        self.assertEqual(1, len(WIN.manager.tasks))
        self.assertEqual('TXT · 6 章', WIN.manager.tasks[0].tag)

    def test_pixiv_automatic_download_waits_for_existing_history(self):
        book = self._pixiv_book(6)
        record = dict(quality='TXT · 6 章', exists=True, ts=time.time(), filepath='book.txt')
        with mock.patch.object(WIN, '_history_of', return_value=[record]):
            token = WIN._new_row(book.url)
            row = WIN.rows[token]
            row.auto_download = True
            WIN._on_parsed(token, book)
            kit.spin(lambda: not row.auto_download, why='已有整本时跳过本次下载')
        self.assertFalse(WIN.manager.tasks)
        self.assertEqual([record], row.hist)
        with mock.patch.object(WIN, '_history_of', return_value=[dict(record, exists=False)]):
            WIN._download_all()
            kit.spin(lambda: bool(WIN.manager.tasks), why='移走文件后再点全部下载')
        self.assertEqual(1, len(WIN.manager.tasks))

    def test_pixiv_bulk_reselect_clears_old_page_numbers(self):
        row, = kit.parse('gallery')
        row.url = 'https://www.pixiv.net/artworks/123'
        row.video.platform, row.pick = 'Pixiv', (2,)
        with mock.patch.object(WIN.parser, 'submit') as submit:
            self.assertEqual(1, WIN._submit_urls([row.url], from_collection=True, auto_download=True))
            submit.assert_called_once()
        self.assertEqual('parsing', row.state)
        self.assertIsNone(row.pick)
        self.assertTrue(row.auto_download)
        self.assertEqual(1, len(WIN.rows))

    def check(self, what, make, skip=()):
        """make() 造出一张卡片：画一遍，再把上面能点的都点一遍"""
        looked = []

        def fresh():
            kit.reset()
            card = make()
            if not looked:
                looked.append(kit.look(WIN, f'card-{what}'))
                kit.clean(what)
            return card
        kit.click_all(fresh, skip)

    def test_narrow_result_height(self):
        """长标题、换行标签和失败原因不能被下载栏和操作按钮盖住。"""
        from PySide6.QtWidgets import QPushButton
        old = WIN.size()
        self.addCleanup(WIN.resize, old)
        WIN.resize(980, 700)
        video, gallery, page = kit.parse('video', 'gallery', 'page')
        video.video.title = '很长的标题' * 40
        video.video.collection = kit.collection_info(entries=None)
        WIN._render_result(video)
        kit.settle()
        WIN._show_badge(video.token, [dict(exists=True, quality='1080p 弹幕版 ' * 12, ts=1, filepath='test')])
        with mock.patch.object(WIN, '_core_new', '2099.01.01'):
            kit.fail(page, explain.MAYBE, outdated=True)
            page.why = explain.Why('加载失败', '请检查网络连接并稍后重试。' * 26, explain.MAYBE, 'x.com')
            WIN._render_result(page)
            cards = (video.card, gallery.card, page.card)
            for width in (None, 560, 820, 560):
                if width:
                    for card in cards:
                        card.setFixedWidth(width)
                kit.spin(least=12)
                if not width:
                    self.assertLessEqual(page.card.width(), WIN.res_scroll.viewport().width())
                self.assertFalse(any(a.geometry().intersects(b.geometry()) for a in cards for b in cards if a is not b))
                for row in (video, gallery, page):
                    with self.subTest(width=width, url=row.url):
                        body = row.card.body
                        self.assertGreaterEqual(body.height(), body.layout().totalHeightForWidth(body.width()))
                buttons = page.card.body.findChildren(QPushButton)
                self.assertGreaterEqual(len(buttons), 5)
                for btn in buttons:
                    with self.subTest(width=width, button=btn.text()):
                        self.assertGreaterEqual(btn.width(), btn.sizeHint().width())

    def test_result_cards(self):
        """解析结果：视频、图文、直播、普通网页、带合集的、列表"""
        more = {'song': kit.SONG, 'series': {**kit.VIDEO, 'id': 's', 'collection': kit.collection_info()},
                'lazy': {**kit.VIDEO, 'id': 'z', 'collection': kit.collection_info(entries=None, current=-1)}}
        with (mock.patch.dict(kit.INFOS, more),
              mock.patch.object(collection, 'load_lazy', lambda col, _flat: col.update(entries=kit.collection_info()['entries']))):
            for key in kit.INFOS:
                def make():
                    row, = kit.parse(key)
                    self.assertEqual(row.state, 'ok')
                    return row.card
                with self.subTest(key):
                    self.check(key, make)
                    row, = kit.parse(key)
                    notes = [x.text() for x in row.card.findChildren(QLabel) if '只有一段试听' in x.text()]
                    self.assertEqual(notes, ['这首歌要会员才能听整首，下载下来只有一段试听：1:00（整首 3:20）'] if key == 'song' else [])
                    kit.each_item(row.combo)

        def parsing():
            row, = kit.parse('video')
            row.state = 'parsing'
            WIN._render_result(row)
            WIN.bridge.parse_status.emit(token_of(row), '正在重试')
            self.assertEqual(row.status_label.text(), '正在重试')
            return row.card
        for what, make in (('列表', lambda: kit.list_row().card), ('正在解析', parsing)):
            with self.subTest(what):
                self.check(what, make)

    def test_presets(self):
        """输入框下面选的清晰度：已经解析好的卡片跟着换"""
        row, = kit.parse('video')
        for preset, want in (('1080', 1080), ('720', 720), ('480', 480), ('360', 360), ('best', 1080)):
            WIN._set_preset(preset)
            self.assertEqual(row.combo.currentData().res, want, preset)
        for preset in ('audio', 'mp3'):
            WIN._set_preset(preset)
            self.assertEqual(row.combo.currentData().kind, 'audio', preset)
        WIN._set_preset('best')

    def test_failed_cards(self):
        with mock.patch.object(gui.MainWindow, '_update_core_and_retry', lambda self: None):            # 真的会去跑 pip
            for act in ('', explain.PROXY, explain.LOGIN, explain.AGAIN, explain.MAYBE):
                for dead, outdated in ((False, False), (True, False), (False, True)):
                    def make():
                        WIN._core_new = '2099.01.01' if outdated else ''
                        row, = kit.parse('video')
                        kit.fail(row, act, dead=dead, outdated=outdated)
                        return row.card
                    with self.subTest(act=act, dead=dead, outdated=outdated):
                        self.check(f'error-{act}', make)
        WIN._core_new = ''
        row, = kit.parse('video')
        kit.fail(row, explain.LOGIN)
        with mock.patch.object(login_ui, 'login', lambda *_: True):             # 登录好了：自动重新解析
            WIN._login_for_row(token_of(row))
        kit.parsed()
        self.assertEqual(row.state, 'ok')

    def test_parse_failure(self):
        """真的走一遍「解析失败」：卡片上说清楚，日志里有原文；再「重试失败的」"""
        with mock.patch.object(explain, 'SNIFF', '不转去网页里找'):
            with kit.expect('解析失败'):
                kit.parse('gone1', 'gone2')
            self.assertEqual([r.state for r in WIN.rows.values()], ['error', 'error'])
            kit.look(WIN, 'parse-failed')
            with kit.expect('解析失败'):
                WIN._retry_failed()
                kit.parsed()

    def test_sniff_cards(self):
        """没有解析器的网站：转去网页里找"""
        found = [kit.resource('a'), kit.resource('b', small=True), kit.resource('c', protected=True),
                 kit.resource('d', kind='file', size=5 << 20, heights=[720], duration=3700)]
        nothing = explain.Why('没有找到视频', '怎么办', explain.MAYBE, 'abc.com')
        with mock.patch.object(explain, 'nothing_found', lambda *_a, **_k: nothing), mock.patch.dict(kit.INFOS, {'a.m3u8': kit.VIDEO, 'd.m3u8': kit.VIDEO}):
            for what, sniffed in (('网页源码里就有', {'static': found}), ('后台打开网页才有', {'dynamic': found}), ('一个都没有', {})):
                def make():
                    kit.SNIFFED.update(sniffed)
                    card = WIN.sniff_start('https://abc.com/v/1')
                    kit.spin(lambda: card.state in ('stopped', 'failed'), why='找完')
                    return card
                with self.subTest(what):
                    self.check(what, make)
                    kit.parsed()
                    card = make()
                    for state in ('starting', 'running', 'stopped'):
                        card.set_state(state)
                        kit.look(WIN, f'sniff-{what}-{state}')
                    ui.tip_signals.changed.emit(True)
                    card.set_state('starting')
                    card.stop_btn.click()
                    self.assertEqual(card.state, 'stopped')

    def test_sniff_prompt(self):
        def fill(d):
            d.findChild(QLineEdit).setText('https://abc.com/v/1')
            next(b for b in kit.buttons(d) if b.text() == '查找视频').click()
        kit.step(WIN.sniff_prompt, (ui.Dialog, fill))
        card, = WIN.sniff_cards
        kit.spin(lambda: card.state in ('stopped', 'failed'), why='找完')

    def test_task_cards(self):
        """下载任务每种状态的样子，上面的按钮都点一遍，双击也试一下"""
        for what, task in kit.task_states():
            def make():
                t = task()
                WIN._go('tasks')
                kit.spin(least=4)
                view = WIN.task_views[t.id]
                view.refresh(force=True)
                return view
            with self.subTest(what):
                self.check(f'task-{what}', make)
        kit.reset()
        for _what, make in kit.task_states():
            make()
        for how in (WIN._pause_all, WIN._resume_all, WIN._cancel_all, WIN._clear_finished):
            kit.step(how, loose=True)
            kit.clean(how.__name__)

    def test_cancel_all(self):
        """「全部取消」：没下完的停下来、从列表移除。录着的和录到一半的直播、正在合并的、下好的不动；失败的另外点头才清"""
        states = dict(q1=(core.QUEUED, {}), run=(core.RUNNING, {}), q2=(core.QUEUED, {}), half=(core.PAUSED, {'progress': 0.5}),
                      rec=(core.RUNNING, {'live': True, 'recorded': 65.0}), cut=(core.PAUSED, {'live': True, 'recorded': 65.0}),
                      wait=(core.QUEUED, {'live': True}), merge=(core.MERGING, {'stage': '正在合并'}), done=(core.DONE, {}),
                      bad=(core.FAILED, {'error': '没有网络'}))

        def board(*only):
            kit.reset()
            return {k: kit.download(s, vid=k, **kw) for k, (s, kw) in states.items() if not only or k in only}

        def click(text, first=lambda: None):
            def act(d):
                said.append(' '.join(x.text() for x in d.findChildren(QLabel)))
                first()
                next(b for b in d.findChildren(QPushButton) if b.text() == text).click()
            return ui.Dialog, act
        left = lambda: {t.video.info['id'] for t in WIN.manager.tasks}      # noqa: E731
        said, keep = [], {'rec', 'cut', 'merge', 'done', 'bad'}

        board()
        kit.step(WIN._cancel_all, click('返回'))
        self.assertEqual((left(), WIN.manager.tasks[0].status), (set(states), core.QUEUED))
        for text in ('没下完的 5 个', '下载中 1 个', '等待中 3 个', '已暂停 1 个', '直播', '合并'):
            self.assertIn(text, said[-1])
        self.assertNotIn('图文', said[-1])

        t = board()
        WIN._batch_done, seen = 3, []
        with (mock.patch.object(WIN.manager, 'cancel', side_effect=WIN.manager.cancel) as cancel,
              mock.patch.object(WIN, 'notify', side_effect=lambda text, *_a, **_k: seen.append(text))):
            kit.step(WIN._cancel_all, click('取消没下完的'))
        # 正在下的最后取消：先停它的话，空出来的位置马上又开始下一个
        self.assertEqual([c.args[0].video.info['id'] for c in cancel.call_args_list][-1], 'run')
        self.assertEqual((left(), t['run']._stop, t['merge']._stop, t['rec']._stop), (keep | {'run'}, 'cancel', None, None))
        self.assertEqual(seen, ['已取消 5 个任务'])                          # 不说「全部下载完成」
        t['run'].status = core.CANCELED                                   # 下载线程真的停下来以后
        WIN._on_task_updated(t['run'])
        kit.spin()
        self.assertEqual(left(), keep)
        self.assertFalse(set(WIN.task_views) - {x.id for x in WIN.manager.tasks})

        t = board()
        kit.step(WIN._cancel_all, click('连失败的 1 个一起清掉'))
        self.assertEqual(left(), keep - {'bad'} | {'run'})

        # 问的时候正好下完了一个；点了以后来不及停、还是下完了的：都留着
        t = board('q1', 'run', 'q2')

        def finished(x):
            x.status = core.DONE
            WIN._on_task_updated(x)
        kit.step(WIN._cancel_all, click('全部取消', lambda: finished(t['q1'])))
        finished(t['run'])
        kit.spin()
        self.assertEqual(left(), {'q1', 'run'})
        self.assertNotIn(t['run'].id, WIN._dropping)

        board('bad', 'done')
        kit.step(WIN._cancel_all, click('清掉'))
        self.assertIn('失败的 1 个任务', said[-1])
        self.assertEqual(left(), {'done'})
        kit.step(WIN._cancel_all)                                         # 没有要取消的：不弹窗

    def test_cancel_all_elsewhere(self):
        """「全部取消」也管网盘的批次，和还在解析、说好解析完自动下载的"""
        def click(text):
            return ui.Dialog, lambda d: next(b for b in d.findChildren(QPushButton) if b.text() == text).click()
        kit.reset()
        with kit.expect('解析失败'):
            row, bad = kit.parse('video', 'gone')
        row.auto_download, row.state, bad.auto_download = True, 'parsing', True
        kit.step(WIN._cancel_all, click('全部取消'))
        self.assertEqual((row.auto_download, bad.auto_download), (False, False))
        for text, stay in (('取消没下完的', ['completed', 'failed']), ('连失败的 3 个一起清掉', ['completed'])):
            kit.reset()
            batches = {s: kit.pan_batch(s) for s in ('running', 'paused', 'completed', 'failed')}
            with mock.patch.object(WIN.pan, 'call', wraps=WIN.pan.call) as call:
                kit.step(WIN._cancel_all, click(text))
                kit.spin(lambda: len(WIN.pan_batches) == len(stay), why='批次移除')
            self.assertEqual([s for s, b in batches.items() if b.id in WIN.pan_batches], stay)
            self.assertEqual({c.args[1]['deleteFile'] for c in call.call_args_list if c.args[0] == 'removeMany'}, {False})      # 下好的文件不删
        # 失败了、过几秒引擎会自己重试的：也算没下完。留着的话，取消、暂停以后它又下起来了
        retry = lambda: kit.reset() or kit.pan_batch('failed', retryAt=int(time.time() * 1000) + 15000, error='服务器返回 503')       # noqa: E731
        retry()
        WIN._pause_all()
        kit.spin(lambda: {t['status'] for t in WIN.pan.tasks.values()} == {'paused'}, why='等着重试的也暂停')
        retry()
        kit.step(WIN._cancel_all, click('全部取消'))
        kit.spin(lambda: not WIN.pan_batches, why='批次移除')

    def test_comments_in_background(self):
        """转到后台的评论：再点一次「评论」回到原来的窗口，看得到进度、能停。抖音一次只抓一个：再开一个的时候，把正在抓的那个带到前面"""
        dialog, asked = comment_ui.CommentDialog, []

        def fetch(f, url):
            asked.append(url)
            f.cancel.wait(20)
            return kit.fake_comments(f)
        url = kit.INFOS['douyin']['webpage_url']
        before = {id(d) for d in WIN._comment_dialogs}
        mine = lambda: [d for d in WIN._comment_dialogs if id(d) not in before]       # noqa: E731

        def first(a):
            a._start()
            a.close()                                           # 抓取中关窗口 = 转到后台
            self.assertTrue(a.running and not a.isVisible())
            WIN.open_comments('https://m.douyin.com/share/video/812/?from=a', '甲')         # 同一个作品，链接的写法不一样
            self.assertEqual((mine(), a.isVisible()), ([a], True))
            a.close()

            def second(b):
                b._start()
                self.assertFalse(b.running)
                self.assertIn('另一个抖音作品', b.status.text())
                self.assertTrue(a.isVisible() and b.isVisible() and a.b_left.isEnabled())
                a.b_left.click()                                # 停止
                kit.spin(lambda: a.done_info is not None, why='停下来，存好已经抓到的')
                a.close()
                b._start()                                      # 那个停了，这个就能抓
                self.assertTrue(b.running)
                b.b_left.click()
                kit.spin(lambda: b.done_info is not None, why='第二个也停下来')
            kit.step(lambda: WIN.open_comments('https://www.douyin.com/video/813', '乙'), (dialog, second))
        with mock.patch.object(comment_ui.comments.Fetcher, 'fetch', fetch):
            kit.step(lambda: WIN.open_comments(url, '甲'), (dialog, first))
        self.assertEqual(asked, [url, 'https://www.douyin.com/video/813'])

    def test_cancel_all_while_adding(self):
        """网盘、Telegram 的文件正在添加（引擎在读文件夹，还没回话）时点「全部取消」：不能过一会儿又冒出来开始下"""
        def click(d):
            said.append(' '.join(x.text() for x in d.findChildren(QLabel)))
            next(b for b in d.findChildren(QPushButton) if b.text() == '全部取消').click()
        said = []
        for make, method, pick in ((kit.pan_card, 'addShareTasks', lambda c: None),
                                   (kit.tg_card, 'tgDownload', lambda c: c.checked.add(c.items[c.kind][0]['id']))):
            for late in (False, True):              # late：叫停的时候已经加进来了
                with self.subTest(method, late=late):
                    kit.reset()
                    card = make()
                    pick(card)
                    kit.ENGINE.hold = method
                    card.download()
                    kit.spin()
                    reply, = kit.ENGINE.held
                    with mock.patch.object(WIN, 'notify') as notify:
                        kit.step(WIN._cancel_all, (ui.Dialog, click))
                        self.assertIn('正在添加的 1 批网盘文件不再添加', said[-1])
                        self.assertEqual(kit.ENGINE.stopped, [reply['id']])
                        kit.ENGINE.hold = ''
                        kit.step(WIN._cancel_all)                       # 已经取消过了：没有要取消的，不弹窗
                        if not late:
                            reply = {'id': reply['id'], 'error': 'context canceled'}
                        WIN.pan._message.emit(reply)
                        kit.spin(lambda: not card.adding and not WIN.pan_batches, why='添加的批次移除')
                    self.assertEqual([c.args[0] for c in notify.call_args_list], ['已取消 1 个任务', '没有要取消的任务'])
                    self.assertEqual(kit.ENGINE.known.keys() - {t['id'] for t in reply.get('result', {}).get('added', [])}, kit.ENGINE.known.keys())
                    self.assertTrue(card.dl_btn.isEnabled())            # 还能再点下载
                    card.download()
                    kit.spin(lambda: WIN.pan_batches, why='再点一次照常添加')

    def test_cancel_all_keeps_finished_files(self):
        """清掉失败的：图文里下好的几张、已经下完只差转换的视频都是下好的文件，只移除记录；下到一半的才删。
        原来 16 张图下好 15 张算失败，一点「清掉」15 张全没了"""
        def click(text):
            def act(d):
                said.append(' '.join(x.text() for x in d.findChildren(QLabel)))
                next(b for b in d.findChildren(QPushButton) if b.text() == text).click()
            return ui.Dialog, act

        def make(vid, status, kind='video', temp=True, **k):
            t = kit.download(status, vid=vid, downloaded=5, **k)
            t.option.kind = kind
            path = t.files.temp(os.path.join(kit.SAVE, vid + '.mp4')) if temp else os.path.join(kit.SAVE, vid + '.jpg')
            with open(path, 'wb') as f:
                f.write(b'x' * 10)
            t.files.remember(path)
            self.addCleanup(shutil.rmtree, os.path.dirname(path), True) if temp else self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
            WIN._on_task_updated(t)
            return t, path
        said = []
        kit.reset()
        photos, whole, part = (make('photos', core.FAILED, 'gallery', False, error='1 个文件下载失败'),
                               make('whole', core.FAILED, error='转换失败', recovery={'step': 'gif', 'path': 'x'}), make('part', core.FAILED, error='断网'))
        # 图文没有「.vd-」文件夹，图也不是临时文件：卡片和右键菜单都不能这么说
        self.assertEqual([t.files.has_temp() for t, _ in (photos, whole, part)], [False, True, True])
        with mock.patch.object(WIN, 'notify') as notify:
            kit.step(WIN._cancel_all, click('清掉'))
        self.assertEqual([os.path.exists(p) for _, p in (photos, whole, part)], [True, True, False])
        self.assertEqual(WIN.manager.tasks, [])
        self.assertIn('其中 1 个已经下完', notify.call_args.args[0])
        kit.reset()
        t, path = make('half', core.PAUSED, 'gallery', False)
        kit.step(WIN._cancel_all, click('全部取消'))
        self.assertIn('图文下到一半的，这次存下的几张也会删掉', said[-1])
        self.assertFalse(os.path.exists(path))
        # 已经下完、点了「重试」又停下的：文件都在，也只移除记录。正在处理的那个做完就好，不动
        kit.reset()
        done = [make(vid, st, recovery={'step': 'gif', 'path': 'x'}) for vid, st in (('p1', core.PAUSED), ('p2', core.QUEUED), ('p3', core.RUNNING))]
        kit.step(WIN._cancel_all, click('全部取消'))
        self.assertEqual(([os.path.exists(p) for _, p in done], WIN.manager.tasks), ([True] * 3, [done[2][0]]))
        # 正在取消前面那个，空出来的位置正好轮到它接着处理：让它做完，别当成下到一半的删了
        kit.reset()
        (_, _), (last, path) = make('q1', core.QUEUED), make('q2', core.QUEUED, recovery={'step': 'gif', 'path': 'x'})
        with mock.patch.object(WIN, 'notify') as notify, mock.patch.object(WIN.manager, 'cancel', side_effect=lambda t: (
                WIN.manager._transition(last, core.RUNNING), core.DownloadManager.cancel(WIN.manager, t))):
            kit.step(WIN._cancel_all, click('全部取消'))
        self.assertEqual((os.path.exists(path), last._stop, WIN.manager.tasks), (True, None, [last]))
        self.assertIn('已取消 1 个任务', notify.call_args.args[0])

    def test_cleaning_while_unplugged(self):
        """盘没插、网络盘没连上的时候，下到一半的一个都删不掉：说一声，任务留着，插好了再删。
        原来说会删，其实没删，任务却没了，插回来以后那几个 GB 没有地方能清"""
        def make(vid, status, home, temp=True):
            with mock.patch.object(kit, 'SAVE', home):
                t = kit.download(status, vid=vid)
            if temp:
                path = t.files.temp(os.path.join(home, vid + '.mp4')) + '.part'
                with open(path, 'wb') as f:
                    f.write(b'x')
                t.files.remember(path)
            return t

        def click(text):
            return ui.Dialog, lambda d: next(b for b in d.findChildren(QPushButton) if b.text() == text).click()
        for late in (True, False):              # 软件开着的时候才拔的、打开软件时就没插
            with self.subTest(late=late), mock.patch.object(WIN, 'notify') as notify:
                kit.reset()
                disk, gone = (os.path.join(kit.BOX, f'{name}{late}') for name in ('移动硬盘', '删掉的文件夹'))
                os.mkdir(disk)
                os.mkdir(gone)
                kept = [make(st, st, disk) for st in (core.PAUSED, core.QUEUED, core.RUNNING, core.FAILED)]
                make('new', core.QUEUED, disk, False)           # 还没开始下，没有要删的
                make('lost', core.PAUSED, gone)                 # 盘在，只是文件夹被删了：里面的也一起没了，照常移除
                shutil.rmtree(gone)
                with unplugged(disk):
                    for t in kept * (not late):
                        data = json.loads(json.dumps(t.files.dump()))
                        t.files = task_files.TaskFiles(disk)
                        t.files.restore(data)
                    kit.step(lambda: WIN._discard_failed(kept[3]))          # 不用问了
                    self.assertIn('保存位置打不开', notify.call_args.args[0])
                    with mock.patch.object(task_files, 'away', wraps=task_files.away) as away:
                        kit.step(WIN._cancel_all, click('连失败的 1 个一起清掉'))
                    self.assertRegex(notify.call_args.args[0], '^已取消 2 个任务。还有 4 个先留着：保存位置打不开')
                    self.assertEqual(sorted(c.args[0] for c in away.call_args_list), sorted((disk, gone)))        # 一个位置只问一次
                    self.assertEqual(WIN.manager.tasks, kept)
                    self.assertEqual([(t.status, t._stop) for t in kept],
                                     [(core.PAUSED, None), (core.PAUSED, None), (core.RUNNING, 'pause'), (core.FAILED, None)])
                self.assertEqual(len(os.listdir(disk)), 4)
                WIN.manager._transition(kept[2], core.PAUSED, _stop=None)
                kit.step(lambda: WIN._discard_failed(kept[3]), click('清理并移除'))
                self.assertEqual((WIN.manager.tasks, len(os.listdir(disk))), (kept[:3], 3))
                kit.step(WIN._cancel_all, click('全部取消'))
                self.assertEqual((WIN.manager.tasks, os.listdir(disk)), ([], []))
                given = [make('z' + st, st, disk) for st in (core.PAUSED, core.QUEUED, core.FAILED)]      # 盘送人了，不会再回来：照提示点，清得掉
                with unplugged(disk):
                    kit.step(WIN._cancel_all, click('连失败的 1 个一起清掉'))
                    self.assertIn('盘不要了，就点任务右边的叉，再点一次移除', notify.call_args.args[0])
                    self.assertEqual(WIN.manager.tasks, given)
                    for t in given:
                        for _ in range(1 + (t.status == core.PAUSED)):
                            WIN.task_views[t.id].b2.click()
                            kit.spin()
                    self.assertEqual(WIN.manager.tasks, [])

    @unittest.skipUnless(os.name == 'nt', 'Windows 的盘符')
    def test_buttons_without_the_drive(self):
        """盘没插、网络盘没连上：「打开文件夹」「打开所在文件夹」说一声，不能点了没反应；抓评论当场说，别抓了半天才说存不下"""
        home = next(x for x in 'QRSTUVWXYZ' if not os.path.exists(f'{x}:\\')) + ':\\下载'
        with mock.patch.object(kit, 'SAVE', home):
            task = kit.download(core.FAILED)
        WIN._go('tasks')
        kit.spin()
        pan_card, tg_card = kit.pan_card(), kit.tg_card()
        pan_card.save_dir = tg_card.save_dir = home

        def comment(d):
            says('评论', d._open_root)
            d._start()
            kit.spin(lambda: not d.running, why='当场说')
            self.assertIn('保存位置打不开', d.status.text())
            fetch.assert_not_called()

        def says(name, click):
            with self.subTest(name):
                notify.reset_mock()
                click()
                notify.assert_called_once_with(core.PLACE_AWAY, 'error')
        with (mock.patch.object(gui, 'reveal_in_explorer', kit.REVEAL), mock.patch.object(WIN, 'notify') as notify,
              mock.patch.object(WIN.settings, 'download_dir', home), mock.patch.object(comment_ui.comments.Fetcher, 'fetch') as fetch):
            says('主界面', WIN._open_dir)
            says('任务', WIN.task_views[task.id].b3.click)
            says('网盘', lambda: WIN.open_dir(pan_card.save_dir))
            says('Telegram', tg_card._open_dir)
            says('网盘下好的', lambda: WIN.reveal(home, inside=True))
            kit.step(lambda: WIN.open_comments(kit.VIDEO['webpage_url'], '标题'), (comment_ui.CommentDialog, comment))
        # 盘在，只是文件、文件夹被删了：打开上面还在的那一层
        kit.OPENED.clear()
        kit.REVEAL(os.path.join(kit.SAVE, '删掉的', '片子.mp4'))
        kit.REVEAL(kit.SAVE, inside=True)
        self.assertEqual(kit.OPENED, [('startfile', kit.SAVE)] * 2)

    def test_direct_copy(self):
        from app.core import direct_media
        from app import results_page
        with mock.patch.dict(kit.INFOS, {'second': dict(kit.VIDEO, id='two')}):
            first, second = kit.parse('video', 'second')
        pending = []
        fake = mock.Mock()
        with (mock.patch.object(results_page, 'QGuiApplication', fake),
              mock.patch.object(results_page, 'threading') as threads,
              mock.patch.object(direct_media, 'verify', lambda info, opt: info['id'] + opt.format),
              mock.patch.object(WIN, 'notify')):
            threads.Thread.side_effect = lambda target, daemon: mock.Mock(start=lambda: pending.append(target))
            put = fake.clipboard.return_value.setText
            WIN._copy_direct(token_of(first))
            first.combo.setCurrentIndex(1)
            pending.pop()()
            kit.spin()
            put.assert_not_called()
            WIN._copy_direct(token_of(first))
            WIN._copy_direct(token_of(second))
            pending.pop()()
            pending.pop()()
            kit.spin()
            put.assert_called_once_with('two' + second.combo.currentData().format)
            with mock.patch.object(direct_media, 'verify', return_value=''):
                WIN._copy_direct(token_of(first))
                pending.pop()()
                kit.spin()
            self.assertEqual(put.call_count, 1)
            fake.clipboard.return_value.text.assert_not_called()

    def test_extract_audio_cancel_button(self):
        task = kit.download(core.MERGING, stage='提取音轨')
        WIN._go('tasks')
        kit.spin(least=4)
        view = WIN.task_views[task.id]
        view.refresh(force=True)
        self.assertTrue(view.b2.isEnabled())
        with mock.patch.object(WIN.manager, 'cancel') as cancel:
            view.b2.click()
            cancel.assert_called_once_with(task)

    def test_cancel_while_processing(self):
        """合并、转换到一半能点「取消」，点了说一声正在停。已经下完、只是在配字幕的不给点：会把下好的视频一起删掉"""
        WIN._go('tasks')
        for stage, recovery, live, enabled in (
                ('等待合并', {}, False, True), ('合并音视频', {}, False, True), ('转换音频', {}, False, True), ('写入封面', {}, False, True),
                ('转成 GIF', {'step': 'gif'}, False, True), ('弹幕版60帧 12%', {'step': 'burn'}, False, True),
                ('下载字幕/弹幕', {'step': 'extras'}, False, False), ('把字幕放进视频', {'step': 'embed'}, False, False),
                ('转换格式', {}, True, False)):
            with self.subTest(stage=stage):
                task = kit.download(core.MERGING, live=live, stage=stage, recovery=recovery)
                kit.spin(least=4)
                view = WIN.task_views[task.id]
                view.refresh(force=True)
                self.assertEqual(view.b2.isEnabled(), enabled)
                if enabled:
                    view.b2.click()
                    view.refresh()
                    self.assertEqual((task._stop, view.status.text(), view.b2.isEnabled()), ('cancel', '正在停下来…', False))

    def test_merge_shows_progress_and_time_left(self):
        """合并、转换时：知道干到哪了就写百分比和大约还要多久，进度条照着走；不知道时还是「…」和来回走的进度条"""
        task = kit.download(core.MERGING, stage='合并音视频')
        WIN._go('tasks')
        kit.spin(least=4)
        view = WIN.task_views[task.id]
        view.refresh(force=True)
        self.assertEqual(view.status.text(), '合并音视频…')
        task.post, task.post_eta = 0.43, 72
        view.refresh(force=True)
        self.assertEqual(view.status.text(), '合并音视频 43% · 还要约 1 分 12 秒')
        task.status, task.post = core.RUNNING, 0.9          # 不在合并了：留下的数字不拿来用
        view.refresh(force=True)
        self.assertNotIn('还要约', view.status.text())

    def test_extract_audio_clip(self):
        from app import results_page
        row, = kit.parse('video')
        WIN._set_preset('audio')
        opt = row.combo.currentData()
        self.assertEqual(opt.convert, 'm4a')
        with mock.patch.object(results_page, 'SectionDialog') as dialog:
            dialog.return_value.exec.return_value = False
            WIN._download_section(token_of(row))
            dialog.return_value.set_quality.assert_called_once_with(row.video.options.index(opt))

    def test_keep_audio_choice(self):
        row, = kit.parse('video')
        row.video.title = '很长的标题' * 50
        for target in ('m4a', 'mp3'):
            combo = row.combo
            index = next(i for i in range(combo.count()) if combo.itemData(i).convert == target)
            combo.setCurrentIndex(index)
            combo.activated.emit(index)
            WIN._render_result(row)
            kit.spin()
            self.assertEqual(row.combo.currentData().convert, target)
            self.assertTrue(WIN._download_row(token_of(row)))
        self.assertCountEqual([t.option.convert for t in WIN.manager.tasks], ['m4a', 'mp3'])

    def test_download_from_card(self):
        """从卡片上点「下载」：下载页有了任务，卡片下面有了进度条；再点不重复加；下好了再点先问一声"""
        row, gal = kit.parse('video', 'gallery')
        for r in (row, gal):
            self.assertTrue(WIN._download_row(token_of(r)))
        kit.spin()
        self.assertEqual((len(WIN.manager.tasks), len(WIN.task_lines)), (2, 2))
        kit.look(WIN, 'downloading')
        WIN._download_all()
        self.assertFalse(WIN._download_row(token_of(row)))
        self.assertEqual(len(WIN.manager.tasks), 2)
        done = []
        for t in list(WIN.manager.tasks):
            for status in (core.RUNNING, core.MERGING, core.DONE):
                t.status, t.filepath = status, kit.saved_file(f'{t.id}.mp4')
                WIN._on_task_updated(t)
                kit.spin()
                kit.click_all(lambda: WIN.task_lines[t.id], skip=('删除|移除|取消|停止',))
            done.append(t)
        kit.settle()
        self.assertTrue(row.badge.isVisible(), '卡片上要有「已下载」')
        for t in done:
            WIN._remove_task(t)
        for answer, n in (('取消', 0), ('打开已有文件', 0), ('重新下载', 1)):
            kit.step(lambda: WIN._download_row(token_of(row)),
                     (ui.Dialog, lambda d: next(b for b in kit.buttons(d) if b.text() == answer).click()))
            self.assertEqual(len(WIN.manager.tasks), n, answer)

    def test_download_when_place_cannot_be_opened(self):
        """保存位置打不开（NAS 没联网、盘没解锁）时点「下载」：照样进列表，卡片上说清楚是哪里的事。原来点了什么都不发生"""
        row, = kit.parse('video')
        with unplugged(kit.SAVE, 1231), kit.expect('下载失败'), mock.patch.object(core.DownloadManager, '_worker', kit.WORKER):
            self.assertTrue(WIN._download_row(token_of(row)))
            task, = WIN.manager.tasks
            kit.spin(lambda: task.status == core.FAILED and task._settled.is_set(), why='报失败')
        WIN._go('tasks')
        kit.spin(least=4)
        self.assertIn('失败：保存位置打不开', WIN.task_views[task.id].status.text())

    def test_gallery_again_after_removing(self):
        """图文有一张没下成，从列表移除以后再点「下载」：回到原来的文件夹，只补那一张。原来另开一个「(2)」整个重下"""
        asked = []

        def fetch(_ydl, urls, _headers, path, on_bytes, _stopped):
            asked.append(urls[0])
            if len(asked) == 17:
                raise OSError('测试：没下成')
            with open(path, 'wb') as f:
                f.write(b'x')
            on_bytes(1)
            return 1, path

        def download():
            self.assertTrue(WIN._download_row(token_of(row)))
            task, = WIN.manager.tasks
            kit.spin(lambda: task.status in (core.FAILED, core.DONE) and task._settled.is_set(), why='图文下完')
            return task
        row, = kit.parse('gallery')
        with mock.patch.object(core, 'fetch_file', fetch), mock.patch.object(core.DownloadManager, '_worker', kit.WORKER):
            with kit.expect('下载失败'):
                task = download()
            place = task._expected_name
            self.assertEqual((task.status, len(os.listdir(place))), (core.FAILED, 16))
            self.assertTrue(WIN._remove_task(task))
            task = download()
        self.assertEqual((task.status, task.filepath, len(os.listdir(place)), len(asked)), (core.DONE, place, 17, 18))

    def test_covers(self):
        """保存封面：封面还没下好时先记着，下好了再存"""
        row, = kit.parse('video')
        WIN._save_cover(token_of(row))
        kit.spin(lambda: not WIN._pending_cover_saves and WIN.thumbs.has_raw(row.cover_url), why='封面下好再存')
        WIN._save_cover(token_of(row))
        self.assertGreaterEqual(len([n for n in os.listdir(kit.SAVE) if '[封面]' in n]), 2)

    def test_magnet_routes(self):
        """切换解析来源时旧回复不能覆盖列表。云添加需要专门点击，保留已勾的文件和原始磁链。"""
        from app import pan_ui
        kit.reset()
        ih = 'ab' * 20
        exe = os.path.join(kit.SAVE, '磁链 工具.exe')
        with open(exe, 'wb') as f:
            f.write(b'fixture')
        link = {'provider': 'torrent', 'url': 'magnet:?xt=urn:btih:' + ih + '&dn=示例&tr=https://tracker.invalid/a', 'id': ih,
                'extra': {'kind': 'magnet'}, 'pwd': ''}
        ENGINE.hold = 'openShare'
        WIN._pan_submit_links([link])
        card, = WIN.pan_cards.values()
        kit.spin()
        original = card.req
        self.assertGreater(WIN.pan._timers[original].interval(), 180000)

        def click(text):
            buttons = [w for w in kit.buttons(card) if w.text() == text]
            self.assertEqual(len(buttons), 1, text)
            buttons[0].click()
            kit.spin()

        kit.look(WIN, 'magnet-bt')
        with mock.patch.object(pan_ui.QDesktopServices, 'openUrl', return_value=True) as launch, \
                mock.patch.object(pan_ui, 'QProcess', create=True) as proc, \
                mock.patch.object(pan_ui.QFileDialog, 'getOpenFileName') as choose:
            # 打开选择菜单不应立即发给系统默认处理程序。
            click('其他应用打开')
            launch.assert_not_called()
            proc.startDetached.assert_not_called()
            kit.MENU.pick = kit.MENU.items.index('用默认应用打开')
            click('其他应用打开')
            self.assertEqual(launch.call_args.args[0].toString(), link['url'])
            proc.startDetached.return_value = True, 1
            for path in ('', exe + '.cmd', exe):
                kit.MENU.pick = kit.MENU.items.index('选择磁链工具…')
                choose.return_value = path, ''
                click('其他应用打开')
            proc.startDetached.assert_called_once_with(exe, [link['url']], kit.SAVE)
            launch.assert_called_once()
        preview = ENGINE.do_openShare(link, '')
        preview.update(sessionId='cloud-test', title='示例种子', entries=preview['entries'][2:],
                       downloadNote='迅雷云盘会将整个种子保存在「PanDL磁力下载」。勾选只决定下载到本机的文件。')
        ENGINE.hold = ''
        with mock.patch.object(ENGINE, 'do_openShare', return_value=preview), \
                mock.patch.object(ENGINE, 'do_saveMagnet', create=True, return_value='PENDING') as submit:
            click('迅雷云盘解析')
            self.assertIn(original, ENGINE.stopped)
            WIN.pan._message.emit(ENGINE.held.pop())
            kit.spin(lambda: card.state == 'list', why='收到云盘的种子列表')
            self.assertEqual(card.session, 'cloud-test')
            self.assertEqual(card.key, ('torrent', ih))
            self.assertEqual(card.provider, 'xunlei')
            self.assertEqual(link['provider'], 'torrent')
            self.assertEqual(WIN._pan_submit_links([link]), 0)
            WIN._do_update_res_label()
            self.assertFalse(WIN.download_all_btn.isEnabled())
            submit.assert_not_called()
            # 回执丢失时保留清单。核对后点一次只重读，不得直接再提交一份。
            submit.return_value = ''
            click('存到迅雷云盘')
            self.assertFalse(card.dl_btn.isEnabled())
            self.assertIn('核对', card.magnet_note.text())
            click('重新解析')
            submit.assert_called_once_with(sessionId='cloud-test')
            submit.reset_mock()
            submit.return_value = 'PENDING'
            self.assertFalse(card.can_download)
            card.tree.set_all(False)
            card.tree.topLevelItem(1).setCheckState(0, Qt.Checked)
            picked = card.tree.picked()
            self.assertEqual(len(picked), 1)
            kit.look(WIN, 'magnet-preview')
            click('存到迅雷云盘')
            submit.assert_called_once_with(sessionId='cloud-test')
            self.assertEqual(card.tree.picked(), picked)
            self.assertTrue(card.dl_btn.isEnabled())
            self.assertEqual(card.dl_btn.text(), '下载到本机')
            kit.look(WIN, 'magnet-ready')
        click('本机 BT 解析')
        self.assertEqual(card.provider, 'torrent')
        card.remove()
        self.assertFalse(WIN.pan_cards)

    def test_magnet_invalid_preview_and_receipt(self):
        """残缺预览不能提交，错误回复和同一会话号上的过期回复不能触发本机下载。"""
        kit.reset()
        ih = 'fe' * 20
        link = {'provider': 'torrent', 'id': ih, 'url': 'magnet:?xt=urn:btih:' + ih, 'extra': {'kind': 'magnet'}}
        preview = ENGINE.do_openShare(link, '')
        preview.update(sessionId='preview-test', entries=preview['entries'][2:], downloadNote='云端保存整份种子')
        WIN._pan_submit_links([link])
        card, = WIN.pan_cards.values()
        kit.spin()
        with mock.patch.object(ENGINE, 'do_openShare', return_value=preview) as opener, \
                mock.patch.object(ENGINE, 'do_addShareTasks') as add:
            for field in ('sessionId', 'entries', 'downloadNote'):
                opener.return_value = dict(preview, **{field: [] if field == 'entries' else ' '})
                card.open() if card.cloud_magnet else card.route_btn.click()
                kit.spin()
                self.assertEqual(card.state, 'error')
                self.assertIn('完整', card.error)
                self.assertFalse(card.can_save_magnet or card.can_download)
            opener.return_value = preview
            callbacks = []
            for _ in range(2):
                card.open()
                kit.spin()
                self.assertTrue(card.can_save_magnet)
                with mock.patch.object(card.engine, 'call', side_effect=lambda op, data, cb: callbacks.append(cb)):
                    card.dl_btn.click()
                self.assertTrue(card.magnet_saving)
                if len(callbacks) > 1:
                    callbacks[0]('OK', '')
                    self.assertTrue(card.magnet_saving)
                callbacks[-1]('OK', pan.EngineMessage('', 'unknown'))
                self.assertTrue(card.magnet_retry)
                self.assertFalse(card.can_download or card.can_save_magnet)
            add.assert_not_called()
            card.remove()

    def test_magnet_save_and_download_selection(self):
        """默认只本机。用户主动选中优先云盘以后仅自动读清单，单卡按钮才同时保存并下载。"""
        kit.reset()
        ih = 'cd' * 20
        link = {'provider': 'torrent', 'id': ih, 'url': 'magnet:?xt=urn:btih:' + ih, 'extra': {'kind': 'magnet'}}
        preview = ENGINE.do_openShare(link, '')
        preview.update(sessionId='quick-test', title='示例种子', entries=preview['entries'][2:],
                       downloadNote='在迅雷云盘保存整个种子，本机仅下载选择的文件。')
        with mock.patch.object(ENGINE, 'do_openShare', return_value=preview), \
                mock.patch.object(ENGINE, 'do_saveMagnet', create=True, return_value='PENDING') as save, \
                mock.patch.object(ENGINE, 'do_addShareTasks', return_value={'added': [], 'errors': []}) as add:
            WIN._pan_submit_links([link])
            card, = WIN.pan_cards.values()
            kit.spin()
            self.assertFalse(card.cloud_magnet)
            card.route_btn.click()
            kit.spin()
            self.assertFalse(card.magnet_first.isChecked())
            card.magnet_first.click()
            card.remove()
            v2 = dict(link, url='magnet:?xt=urn:btmh:1220' + 'ab' * 32)
            WIN._pan_submit_links([v2])
            card, = WIN.pan_cards.values()
            kit.spin()
            self.assertFalse(card.cloud_magnet)
            card.remove()
            for changed in (True, False):
                WIN._pan_submit_links([link])
                card, = WIN.pan_cards.values()
                kit.spin()
                self.assertTrue(card.cloud_magnet and card.magnet_first.isChecked())
                self.assertEqual(card.dl_btn.text(), '存云盘并下载')
                self.assertFalse(card.can_download)
                card.download()  # 普通下载、批量快捷入口一律不能代替用户点有明确提示的按钮。
                save.assert_not_called()
                card.tree.set_all(False)
                self.assertFalse(card.dl_btn.isEnabled())
                card.tree.topLevelItem(0).setCheckState(0, Qt.Checked)
                chosen = card.tree.picked()
                self.assertEqual(len(chosen), 1)
                ENGINE.hold = 'saveMagnet'
                card.dl_btn.click()
                kit.spin()
                save.assert_called_once_with(sessionId='quick-test')
                self.assertFalse(card.magnet_btn.isEnabled() or card.dl_btn.isEnabled())
                add.assert_not_called()
                if changed:
                    card.tree.set_all(True)
                else:
                    card.magnet_first.click()
                ENGINE.hold = ''
                WIN.pan._message.emit(ENGINE.held.pop())
                kit.spin()
                if changed:
                    add.assert_not_called()
                else:
                    self.assertEqual(add.call_args.kwargs['entries'], chosen)
                    add.assert_called_once()
                save.reset_mock()
                card.remove()
            self.assertFalse(WIN.settings.extra.get('xunlei_magnet_first'))

    def test_pan_cards(self):
        with self.subTest('需要登录的分享与转存提醒'):
            kit.reset()
            card = kit.pan_card()
            for note in ('请先登录', ''):
                card.result['downloadNote'] = note
                WIN._do_update_res_label()
                self.assertEqual(WIN.download_all_btn.isEnabled(), not note)
            with mock.patch.object(WIN.notice, 'show_notice') as show, mock.patch.object(WIN, '_pan_kept_told', set()):
                ENGINE.event('cleanupWarning', {'provider': 'xunlei', 'retained': 1, 'pending': 2})
                kit.spin(lambda: show.called, why='收到转存清理提醒')
                message = show.call_args.args[0]
                for text in ('迅雷云盘有 2 份', '再试', '留在迅雷云盘', 'PanDL临时转存（可删除）', '不用管'):
                    self.assertIn(text, message)
                show.reset_mock()
                ENGINE.event('cleanupWarning', {'provider': 'xunlei', 'retained': 1, 'pending': 0})     # 同一批的下一个文件：不再说
                ENGINE.event('cleanupWarning', {'provider': 'baidu', 'retained': 1, 'pending': 0})
                kit.spin(lambda: show.called, why='别的网盘另外说一次')
                self.assertEqual([c.args[0].count('百度网盘') for c in show.call_args_list], [1])
                self.assertNotIn('默认', show.call_args.args[0])
                show.reset_mock()
                ENGINE.event('cleanupWarning', {'provider': 'pikpak', 'retained': 1, 'pending': 0})
                kit.spin(lambda: show.called, why='PikPak 没转存完就移除的在另一个文件夹')
                self.assertIn('默认', show.call_args.args[0])
            kit.reset()
        with self.subTest('要提取码'):
            card = kit.pan_card(locked=True)
            self.assertEqual(card.state, 'password')
            kit.look(WIN, 'pan-password')
            for pwd in ('错的', 'abcd'):
                card.open(pwd)
                kit.spin(lambda: card.state != 'opening', why='再开一次')
            self.assertEqual(card.state, 'list')
        for why in ('分享已经取消', '连不上，请检查代理设置'):
            def make():
                ENGINE.fails['openShare'] = why
                card = kit.pan_card()
                self.assertEqual(card.state, 'error')
                return card
            with self.subTest(why):
                self.check(f'pan-{why}', make)
        with self.subTest('文件列表'):
            kit.reset()
            card = kit.pan_card()
            ENGINE.fails['listDir'] = '没有网络'
            card.tree.topLevelItem(1).setExpanded(True)
            kit.spin(least=10)
            ENGINE.fails.clear()
            card.tree.topLevelItem(0).setExpanded(True)
            ENGINE.event('listProgress', {'sessionId': 's1', 'dirId': 'd1', 'loaded': 1, 'total': 3, 'entries': ENGINE.do_listDir('s1', 'd1')[:1]})
            kit.spin(least=10)
            card.search.setText('第1集')
            kit.spin(lambda: card.find_label.text().startswith('找到') and card._tree_req is None, why='搜完')
            self.assertEqual(card.find_label.text(), '找到 3 个')
            kit.look(WIN, 'pan-search')
            card.tree.set_all(False)
            card._select_matches()
            card.search.setText('')
            kit.spin(lambda: not card.find_label.text(), why='不搜了')
            self.assertEqual(len(card.tree.picked()), 3)
            card.tree.set_all(True)
            for note in ('', '要登录才能下'):
                card.result['downloadNote'] = note
                card.recheck()
                kit.spin(least=10)
            card.tree.set_all(True)
            kit.clean('搜索、勾选')
            kit.tap(card.dl_btn)
            ENGINE.event('addProgress', {'sessionId': 's1', 'folders': 2, 'files': 10})
            kit.spin(lambda: WIN.pan_batches, why='开始下载')
            kit.spin(least=10)
            kit.look(WIN, 'pan-added')
            self.check('pan-list', kit.pan_card)
        with self.subTest('添加失败'):
            kit.reset()
            card = kit.pan_card()
            for why in ('没有网络', '打开的分享过期了'):
                ENGINE.fails['addShareTasks'] = why
                kit.tap(card.dl_btn)
                kit.spin(lambda: not card.adding and card.state == 'list', why='添加完')
                kit.look(WIN, 'pan-add-failed')

    def test_pan_batches(self):
        """下载页里的网盘任务：每种状态，展开文件，进度事件，全部下完 / 有的失败时的提醒"""
        for status in ('queued', 'running', 'paused', 'failed', 'completed'):
            def make():
                b = kit.pan_batch(status, error='没有登录' if status == 'failed' else '', needLogin=status == 'failed', filePath=kit.saved_file())
                WIN._go('tasks')
                view = WIN.pan_views[b.id]
                view._toggle_files()
                ENGINE.event('progress', {'items': [{'id': i, 'downloaded': 20 << 20, 'size': 50 << 20, 'speed': 1 << 20, 'eta': 5}
                                                    for i in b.task_ids], 'totalSpeed': 3 << 20})
                view.refresh()
                WIN._pan_check_batches()
                return view
            with self.subTest(status):
                self.check(f'pan-batch-{status}', make)
        kit.reset()
        kit.pan_batch('failed', error='没有网络')
        for how in (WIN._pause_all, WIN._resume_all, WIN._cancel_all, WIN._clear_finished):
            kit.step(how, loose=True)

    def test_telegram_cards(self):
        card = kit.tg_card()
        self.assertEqual(card.state, 'list')
        kit.look(WIN, 'tg-list')
        for kind in ('audio', 'file', 'video'):
            card._switch(kind)
            kit.spin(least=10)
            kit.look(WIN, f'tg-{kind}')
        for text in ('说明 3', '没有这种', ''):
            card._filter(text)
            kit.look(WIN, 'tg-filter')
        rows = [card.list.topLevelItem(i) for i in range(3)]
        rows[0].setCheckState(0, Qt.Checked)
        card.list._double(rows[1], 0)
        self.assertEqual(len(card.picked()), 2)
        card.only(card.by_id and next(iter(card.by_id)))
        card._set_all(True)
        card._scan_all_clicked()
        card.stop_scan()
        ENGINE.event('tgScanProgress', {'sessionId': 'tg1', 'kind': 'video', 'loaded': 5, 'total': 40})
        kit.spin(lambda: not card.scan_req, why='扫描完')
        kit.clean('频道里的文件')
        kit.tap(card.dl_btn)
        kit.spin(lambda: WIN.pan_batches, why='开始下载')
        for t in ENGINE.known.values():
            t['status'] = 'completed'
        ENGINE.event('tasks', {'updated': list(ENGINE.known.values()), 'removed': []})
        kit.spin()
        kit.look(WIN, 'tg-done')
        self.check('tg', kit.tg_card)
        for why in ('请先登录 Telegram', '没有这个频道'):
            def make():
                ENGINE.fails['tgOpen'] = why
                return kit.tg_card()
            with self.subTest(why):
                self.check(f'tg-{why}', make)

    def test_telegram_protected_results(self):
        """机器人只给受保护的消息时仍有列表；混合结果只能勾选可下载项。"""
        def open_bot(url, token=''):
            return {'sessionId': 'tg1', 'title': '活动机器人', 'kind': 'bot', 'url': url, 'username': 'example_bot',
                    'counts': {'video': 13, 'photo': 9, 'audio': 3}}

        def scan(sessionId, kind, limit):
            blocked = {'id': '73', 'msgId': 73, 'kind': kind, 'title': '活动说明', 'caption': '活动说明\n首场',
                       'duration': 45, 'date': 1700000000, 'size': 123456, 'protected': True}
            if kind == 'video':
                rows = [dict(blocked, id=str(130-i), msgId=130-i, title=f'活动说明 {i+1}', width=1280, height=720) for i in range(13)]
            elif kind == 'photo':
                rows = [dict(blocked, id=str(90-i), msgId=90-i, duration=0, width=960, height=1280) for i in range(9)]
            else:
                rows = [dict(blocked, id='71', msgId=71, protected=False, title='音乐', name='音乐.mp3', caption=''),
                        dict(blocked, id='70', msgId=70),
                        dict(blocked, id='69', msgId=69, protected=False, title='采访', name='采访.mp3', caption='')]
            return {'items': rows, 'loaded': len(rows), 'total': len(rows), 'done': True}

        with mock.patch.object(ENGINE, 'do_tgOpen', open_bot), mock.patch.object(ENGINE, 'do_tgScan', scan):
            card = kit.tg_card()
            self.assertEqual(13, card.list.topLevelItemCount())
            self.assertIn('13 条消息受保护', card.protection_note.text())
            row = card.list.topLevelItem(0)
            self.assertIn('活动说明', row.text(0))
            self.assertFalse(row.flags() & Qt.ItemIsUserCheckable)
            self.assertIn('受保护', row.text(2))
            self.assertNotIn('保存为', row.toolTip(0))
            self.assertFalse(card.all_box.isEnabled())
            card.list._double(row, 0)
            card._set_all(True)
            card.only('130')
            self.assertFalse(card.picked())
            self.assertFalse(card.dl_btn.isEnabled())
            self.assertFalse(WIN.download_all_btn.isEnabled())
            kit.look(WIN, 'tg-protected')
            card._switch('photo')
            kit.spin(lambda: card.list.topLevelItemCount() == 9, why='受保护的图片逐条显示')
            self.assertIn('9 条消息受保护', card.protection_note.text())
            self.assertFalse(card.all_box.isEnabled())
            card._switch('audio')
            kit.spin(lambda: card.list.topLevelItemCount() == 3, why='受保护和普通文件混排')
            card._filter('首场')
            self.assertFalse(card.list.topLevelItem(1).isHidden())
            self.assertFalse(card.all_box.isEnabled())
            card._set_all(True)
            self.assertFalse(card.picked())
            card._filter('')
            card.list.topLevelItem(0).setCheckState(0, Qt.Checked)
            with mock.patch.object(tg_ui.QApplication, 'keyboardModifiers', return_value=Qt.ShiftModifier):
                card.list.topLevelItem(2).setCheckState(0, Qt.Checked)
            self.assertEqual({'71', '69'}, card.checked)
            card._set_all(False)
            card._set_all(True)
            self.assertEqual({'71', '69'}, card.checked)
            self.assertTrue(card.all_box.isChecked())
            card.only('70')
            self.assertEqual({'71', '69'}, card.checked)
            kit.spin(lambda: WIN.download_all_btn.isEnabled(), why='有已选的普通文件')
            kit.look(WIN, 'tg-mixed')
            kit.tap(WIN.download_all_btn)
            kit.spin(lambda: WIN.pan_batches, why='批量下载跳过受保护的附件')
            self.assertEqual([['71', '69']], [p['ids'] for m, p in ENGINE.calls if m == 'tgDownload'])
            self.assertFalse(any(m == 'tgThumbs' for m, _ in ENGINE.calls))

    def test_telegram_protection_changed_between_tabs(self):
        def scan(sessionId, kind, limit):
            rows = [{'id': str(i), 'kind': kind, 'title': '说明', 'protected': True} for i in (3, 2)] if kind == 'video' else []
            rows.append({'id': '1', 'kind': kind, 'title': '预告', 'name': '预告.mp4', 'protected': kind == 'file'})
            return {'items': rows, 'loaded': len(rows), 'total': len(rows), 'done': True}

        with mock.patch.object(ENGINE, 'do_tgScan', scan), mock.patch.object(tg_ui.TgList, 'CHUNK', 2):
            card = kit.tg_card()
            kit.spin(lambda: card.all_box.isEnabled(), why='下一批渲染的文件可勾选')
            card._set_all(True)
            self.assertEqual({'1'}, card.checked)
            card._switch('file')
            kit.spin(lambda: 'file' in card.scans, why='另一个分类里同一条消息受保护')
            self.assertFalse(card.checked)
            self.assertFalse(card.picked())
            self.assertNotIn('1', card._thumbs)
            card._switch('video')
            kit.spin(lambda: '1' in card.list.rows, why='切回原分类重新检查权限')
            self.assertFalse(card.list.rows['1'].flags() & Qt.ItemIsUserCheckable)
            self.assertFalse(card.all_box.isEnabled())
            self.assertFalse(WIN.download_all_btn.isEnabled())

    def test_telegram_select_all_skips_downloaded_and_locked(self):
        rows = [{'id': '3', 'kind': 'video', 'title': '预告', 'protected': True},
                {'id': '2', 'kind': 'video', 'title': '已经下载', 'name': 'old.mp4'},
                {'id': '1', 'kind': 'video', 'title': '尚未下载', 'name': 'new.mp4'}]
        with mock.patch.object(ENGINE, 'do_tgScan', return_value={'items': rows, 'loaded': 3, 'total': 3, 'done': True}), \
                mock.patch.object(tg_ui.TgCard, 'file_state', lambda _c, it: 'done' if it['id'] == '2' else ''):
            card = kit.tg_card()
            card.all_box.click()
            self.assertEqual({'1'}, card.checked)
            self.assertTrue(card.all_box.isChecked())
            card.all_box.click()
            self.assertFalse(card.checked)
            self.assertFalse(card.all_box.isChecked())

    def test_telegram_adding_during_reopen_or_removal(self):
        for action in ('reopen', 'expired', 'remove'):
            with self.subTest(action=action):
                kit.reset()
                card = kit.tg_card()
                card.only('video1')
                ENGINE.hold = 'tgDownload'
                card.download()
                kit.spin(lambda: ENGINE.held, why='等待下载回执')
                reply = ENGINE.held.pop()
                ENGINE.hold = ''
                if action == 'remove':
                    card.remove()
                elif action == 'expired':
                    ENGINE.hold = 'tgScan'
                    card._switch('file')
                    kit.spin(lambda: ENGINE.held, why='同时切到文件分类')
                    ENGINE.hold = ''
                    WIN.pan._message.emit({'id': ENGINE.held.pop()['id'], 'error': '已过期', 'code': 'session_expired'})
                else:
                    card.open()
                kit.spin()
                self.assertTrue(WIN.pan.waiting(reply['id']))
                self.assertEqual(1, sum(m == 'tgOpen' for m, _ in ENGINE.calls))
                task, = reply['result']['added']
                task.update(batchId='receipt-' + task['id'], batchSize=1)
                ENGINE.event('tasks', {'updated': [dict(task, downloaded=20 << 20)], 'removed': []})
                WIN.pan._message.emit(reply)
                kit.spin()
                batch, = WIN.pan_batches.values()
                self.assertEqual([task['id']], batch.task_ids)
                self.assertEqual(20 << 20, WIN.pan.tasks[task['id']]['downloaded'])
                self.assertFalse(batch._awaiting_reply)
                if action == 'remove':
                    self.assertFalse(WIN.tg_cards)
                    self.assertNotIn(batch.id, WIN.pan_lines)
                else:
                    self.assertFalse(card.adding)
                    self.assertEqual(2, sum(m == 'tgOpen' for m, _ in ENGINE.calls))
                    self.assertEqual(1, card.lines.count())
                    card.only('video2')
                    self.assertTrue(card.dl_btn.isEnabled())

    def test_telegram_no_longer_visible_between_tabs(self):
        card = kit.tg_card()
        card.only('video1')
        with mock.patch.object(ENGINE, 'do_tgScan', return_value={
                'items': [], 'removed': ['video1'], 'scanned': 1, 'total': 1, 'done': True}):
            card._switch('file')
            kit.spin(lambda: 'file' in card.scans, why='消息变为不可见')
        self.assertNotIn('video1', card.by_id)
        self.assertNotIn('video1', card._thumbs)
        card.only('video1')  # 行菜单触发前扫描回执撤掉了这条消息
        self.assertFalse(card.checked)
        self.assertFalse(card.ready_for_batch)
        card._switch('video')
        self.assertNotIn('video1', card.list.rows)
        self.assertEqual(7, card.list.topLevelItemCount())

    def test_telegram_hidden_post_rows_update_tab(self):
        url = 'https://t.me/some_channel/1'
        opened = ENGINE.do_tgOpen(url)
        opened['postItems'] = ENGINE.do_tgScan('tg1', 'video', 8)['items'][:2]
        with mock.patch.object(ENGINE, 'do_tgOpen', return_value=opened):
            kit.paste(url)
            kit.spin(lambda: WIN.tg_cards and next(iter(WIN.tg_cards.values())).state == 'list', why='打开相册消息')
        card, = WIN.tg_cards.values()
        self.assertEqual('post', card.kind)
        for kind, row in [('file', 'video1'), ('audio', 'video2')]:
            with mock.patch.object(ENGINE, 'do_tgScan', return_value={
                    'items': [], 'removed': [row], 'scanned': 1, 'total': 1, 'done': True}):
                card._switch(kind)
                card._switch('post')
                kit.spin(lambda: kind in card.scans, why='等待相册里已不可见的行被撤下')
            if kind == 'file':
                self.assertEqual({'video2'}, card.checked)
                self.assertTrue(card.tab_btns['post'].text().endswith(' 1'))
                self.assertEqual(1, card.list.topLevelItemCount())
        self.assertEqual('audio', card.kind)
        self.assertTrue(card.tab_btns['post'].isHidden())
        self.assertFalse(card.checked)
        self.assertFalse(card.ready_for_batch)

    def test_telegram_private_picker_and_download(self):
        def choose(d):
            kit.spin(lambda: d.tree.topLevelItemCount() == 5, why='默认只显示频道、群、机器人和收藏夹')
            self.assertFalse(d.direct)
            self.assertFalse(any(x.get('token') for x in d.dialogs))
            self.assertFalse(any(m == 'tgDialogs' and p.get('kind') for m, p in ENGINE.calls))
            d.tree.topLevelItem(1).setCheckState(0, Qt.Checked)
            d.search.setText('对话')
            ENGINE.hold = 'tgDialogs'
            d.private_tab.click()
            self.assertFalse(d.ok_btn.isEnabled())
            self.assertEqual('', d.search.text())
            kit.spin(lambda: ENGINE.held, why='切换私聊后才读取，请求暂不返回')
            ENGINE.hold = ''
            d.public_tab.click()
            kit.spin(lambda: d.tree.topLevelItemCount() == 5, why='已切回频道列表')
            WIN.pan._message.emit(ENGINE.held.pop())
            kit.spin()
            self.assertFalse(any(x.get('token') for x in d.dialogs))
            d.private_tab.click()
            kit.spin(lambda: d.tree.topLevelItemCount() == 2, why='单独读取私聊')
            self.assertTrue(all(x['kind'] == 'private' for x in d.dialogs))
            self.assertFalse(d._checked())
            d.tree.topLevelItem(0).setCheckState(0, Qt.Checked)
            kit.look(d, 'tg-private-picker')
            d.accept()

        with mock.patch.object(WIN, 'tg_record_parse') as record:
            kit.step(WIN.tg_pick_channel, (tg_ui.TgPickerDialog, choose))
            card, = WIN.tg_cards.values()
            kit.spin(lambda: card.items.get('photo'), why='自动扫描有内容的第一类')
            record.assert_not_called()
        self.assertIn(('tgOpen', {'url': '', 'token': 'choiceA'}), ENGINE.calls)
        self.assertEqual(card.share_url(), '')
        self.assertEqual(card.message_url(card.items['photo'][0]), '')
        self.assertEqual(os.path.basename(card.save_dir), '私聊')
        kit.look(WIN, 'tg-private-photos')
        ENGINE.hold = 'tgScan'
        card._switch('audio')
        kit.spin(lambda: ENGINE.held, why='上一分类正在加载')
        card._switch('gif')
        ENGINE.hold = ''
        WIN.pan._message.emit(ENGINE.held.pop())
        kit.spin(lambda: card.items.get('gif'), why='上一个请求完成后自动加载最后选中的动图')
        card._switch('photo')
        card.only(card.items['photo'][0]['id'])
        with (mock.patch.object(WIN, 'cloud_wanted', return_value=True),
              mock.patch.object(WIN, 'cloud_account', return_value='fake'),
              mock.patch.object(WIN, 'cloud_flag_batch') as flag):
            card.download()
            kit.spin(lambda: WIN.pan_batches, why='私聊附件加入下载')
            flag.assert_not_called()
        b, = WIN.pan_batches.values()
        self.assertEqual((b.title, b.url, b.share_id), ('Telegram [1].jpg', '', ''))
        ENGINE.status = {'loggedIn': True, 'user': {'id': 42}}
        WIN.tg_refresh_status()
        kit.spin(lambda: not WIN.tg_cards, why='换账号清除私聊卡片和标识')
        self.assertNotIn('token', card.link)

    def test_telegram_auth_lost_closes_private_cards(self):
        public = kit.tg_card()
        for background in (True, False):
            WIN._tg_submit_links([{'token': 'choiceA'}])
            card = next(c for c in WIN.tg_cards.values() if c.direct)
            kit.spin(lambda: card.items.get('photo'), why='私聊已打开')
            if background:
                ENGINE.event('tgAuthLost', {})
            else:
                public._on_open(None, pan.EngineMessage('会话失效', 'login_expired'))
            kit.spin(lambda: len(WIN.tg_cards) == 1, why='后台或公共频道报失效也清除私聊')
            self.assertIs(next(iter(WIN.tg_cards.values())), public)
            self.assertNotIn('token', card.link)
            self.assertFalse(WIN.tg_status.get('loggedIn'))

    def test_engine_codes_override_words(self):
        kit.reset()
        card = kit.tg_card()
        for message, code, state in [('请先登录', 'other', 'error'), ('别的提示', 'login_expired', 'login'),
                                     ('已取消', 'api_required', 'login'), ('请先登录', '', 'login')]:
            with self.subTest(message=message, code=code):
                card._on_open(None, pan.EngineMessage(message, code))
                self.assertEqual(card.state, state)
                self.assertEqual(card.error, message)

    def test_cloud_marks(self):
        """连了谷歌云盘时：开关、任务和记录上的上传进度；下载好的自动上传"""
        for state in ('queued', 'running', 'failed', 'done'):
            with self.subTest(state), kit.cloud_on(state) as cloud:
                kit.reset()
                old = kit.seed()
                WIN._go('tasks')
                t = kit.download(core.DONE, filepath=old.here['filepath'])
                WIN.cloud_upload_task(t, manual=True)
                WIN.cloud_upload_record(old.here)
                b = kit.pan_batch(filePath=old.here['filepath'])
                WIN.cloud_flag_batch(b.id)
                n = len(cloud.added)
                for x in ENGINE.known.values():
                    x['status'] = 'completed'
                ENGINE.event('tasks', {'updated': list(ENGINE.known.values()), 'removed': []})
                kit.spin(lambda: len(cloud.added) > n, why='下完自动上传')
                with kit.expect('谷歌云盘上传失败') if state == 'failed' else contextlib.nullcontext():
                    for group in (t.cloud_group, f'batch:{b.id}', f'rec:{old.here["id"]}'):
                        WIN._cloud_on_change({'group': group, 'title': '标题'})
                WIN.cloud_open_root()
                kit.look(WIN, f'cloud-{state}')
                WIN._go('history')
                WIN._show_downloads()
                kit.settle()
                kit.look(WIN, f'cloud-history-{state}')
                WIN._cloud_announced.clear()


@needs('PySide6')
class WindowTest(kit.Smoke):
    def test_garbage_is_collected_on_the_window_thread(self):
        """后台线程里不能做垃圾回收：它会把用完的弹窗、控件一起拆掉，这时主线程正在看窗口的话，整个软件就崩了"""
        class Ring:
            pass
        where, made = [], []
        for _ in range(3):
            ring = Ring()
            ring.me = ring                      # 自己引用自己：只有垃圾回收能收走
            weakref.finalize(ring, lambda: where.append(threading.current_thread() is threading.main_thread()))
        del ring
        busy = threading.Thread(target=lambda: made.extend([] for _ in range(50_000)))      # 解析、下载的线程里一下子造很多东西
        busy.start()
        busy.join()
        self.assertEqual(where, [])
        kit.spin(lambda: len(where) == 3, why='界面线程自己回收')
        self.assertTrue(all(where))

    def test_merge_count(self):
        tasks = [types.SimpleNamespace(status=s, speed=0, id=i, progress=0, downloaded=0, total=0, live=False, section=None)
                 for i, s in enumerate([core.RUNNING] * 3 + [core.MERGING])]
        with mock.patch.object(WIN.manager, 'tasks', tasks), mock.patch.object(WIN, 'tray') as tray, \
                mock.patch.object(WIN.nav_tasks, 'set_badge') as badge, mock.patch.object(WIN, 'isVisible', return_value=True):
            WIN._refresh_status()
            tip = tray.setToolTip.call_args.args[0]
            self.assertIn('下载中 3 个', tip)
            self.assertIn('处理中 1 个', tip)
            self.assertIn('处理中 1 个', WIN.parse_status.text())
            badge.assert_called_with('4')

    def test_look(self):
        """深浅色、纯黑、收起侧边栏、最小的窗口：每一页都画一遍"""
        kit.seed()
        kit.parse('video', 'gallery')
        kit.pan_card()
        kit.tg_card()
        for _what, make in kit.task_states():
            make()
        looks = {'深色': lambda: WIN.apply_theme('dark'), '纯黑': lambda: WIN.apply_oled(True), '不纯黑': lambda: WIN.apply_oled(False),
                 '浅色': lambda: WIN.apply_theme('light'), '收起侧边栏': lambda: WIN._set_collapsed(True),
                 '最小的窗口': lambda: WIN.resize(WIN.minimumSize()), '展开侧边栏': lambda: WIN._set_collapsed(False),
                 '宽侧边栏': lambda: WIN.set_side_width(400), '最大化': WIN.showMaximized, '还原': WIN.showNormal,
                 '跟随系统': lambda: WIN.apply_theme('system')}
        for what, how in looks.items():
            with self.subTest(what):
                how()
                kit.spin(least=45)              # 换深浅色有一段 160 毫秒的过渡
                for page in WIN.pages:
                    WIN._go(page)
                    kit.spin()
                    kit.look(WIN, f'{what}-{page}')
                kit.clean(what)
        WIN.resize(1280, 860)

    def test_home(self):
        """首页和输入框：粘贴、回车、剪贴板提示条、从文件导入、识别二维码、拖进来"""
        clip = QGuiApplication.clipboard()
        WIN._new_parse()
        kit.spin(least=10)
        kit.look(WIN, 'home')
        WIN._refresh_greeting()
        clip.setText('https://example.com/video')
        WIN._on_app_state(Qt.ApplicationActive)
        kit.spin(least=4)
        kit.look(WIN, 'clip-bar')
        WIN._parse_clip()
        WIN._hide_clip_bar()
        with mock.patch.object(gui, 'QGuiApplication') as app:          # 自己复制出去的（简介里常有链接）：不当成新链接来提示
            own = app.clipboard.return_value
            own.text.return_value, own.ownsClipboard.return_value = 'https://example.com/own', True
            WIN._on_app_state(Qt.ApplicationActive)
            self.assertFalse(WIN.clip_bar.isVisible())
            own.ownsClipboard.return_value = False
            WIN._on_app_state(Qt.ApplicationActive)
            self.assertTrue(WIN.clip_bar.isVisible())
        WIN._hide_clip_bar()
        WIN._new_parse()
        WIN._back_to_results()
        for how in (WIN._paste_and_parse, WIN._hotkey_parse):
            for text in ('看看 https://example.com/page', '没有链接', ''):
                clip.setText(text)
                kit.step(how, loose=True)
                kit.clean(f'{how.__name__} {text}')
        edit = WIN.composer.edit
        edit.setPlainText('https://example.com/live')
        QTest.keyClick(edit, Qt.Key_Return, Qt.ShiftModifier)           # 换行，不解析
        self.assertNotIn('https://example.com/live', [r.url for r in WIN.rows.values()])
        QTest.keyClick(edit, Qt.Key_Return)
        kit.parsed()
        self.assertIn('https://example.com/live', [r.url for r in WIN.rows.values()])

        from app import qr_import
        picture = QMimeData()
        picture.setImageData(QImage(kit.picture()))
        with mock.patch.object(qr_import, 'decode_qimage', lambda _img: ['https://example.com/gallery']):       # 截图、图片里的二维码
            edit.insertFromMimeData(picture)
            clip.setMimeData(picture)
            WIN._paste_and_parse()
        kit.parsed()
        self.assertIn('https://example.com/gallery', [r.url for r in WIN.rows.values()])
        links = kit.saved_file('链接.txt', 'https://example.com/live\nhttps://pan.quark.cn/s/abc\nhttps://t.me/some_channel\n'.encode())
        torrent = kit.saved_file('种子.torrent', b'd4:infod4:name1:aee')
        for what, files, how in (('导入链接', [links], WIN._import_links), ('二维码', [kit.picture(), links], WIN._qr_pick_files),
                                 ('种子', [torrent], WIN._open_torrent_files)):
            with self.subTest(what):
                kit.FILES[:] = files
                kit.step(how, loose=True)
                kit.spin(least=10)
                kit.clean(what)
        for path in (torrent, kit.picture(), links):
            with self.subTest('拖进来', path=os.path.basename(path)):
                mime = QMimeData()
                mime.setUrls([QUrl.fromLocalFile(path)])
                WIN.dragEnterEvent(QDragEnterEvent(QPoint(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
                WIN.dragMoveEvent(QDragMoveEvent(QPoint(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
                WIN.dropEvent(QDropEvent(QPointF(5, 5), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
        kit.parsed()

    def test_sidebar(self):
        """侧边栏：分区展开收起、点记录、拖宽、双击恢复"""
        old = kit.seed(more=25)
        for key in ('video', 'pan'):
            for s in WIN.history.sections(key):
                for _ in range(2):
                    WIN._toggle_section(s['id'])
                    kit.settle()
                    kit.look(WIN, 'sidebar')
        WIN._open_recent(old.here)
        WIN._open_recent(old.gone)
        self.assertTrue(any(o[0] == 'startfile' for o in kit.OPENED))
        for rec in old.parses.values():
            WIN._reparse_record(rec)
            kit.spin(least=10)
        grip = WIN.side_grip
        QTest.mousePress(grip, Qt.LeftButton, pos=QPoint(3, 300))
        QTest.mouseMove(grip, QPoint(60, 300))
        QTest.mouseRelease(grip, Qt.LeftButton, pos=QPoint(60, 300))
        self.assertGreater(WIN.sidebar.width(), WIN.SIDE_W)
        QTest.mouseDClick(grip, Qt.LeftButton)
        self.assertEqual(WIN.side_width(), WIN.SIDE_W)

    def test_title_bar(self):
        """右上角画出来的最小化、最大化按钮（关闭在 QuitTest 里点）"""
        bar = WIN.frameless.buttons
        for b in (bar.bmin, bar.bmax, bar.bclose):
            kit.hover(b)
            kit.look(b)
            kit.leave(b)
            if b is not bar.bclose:
                b.click()
                kit.spin(least=4)
                kit.look(WIN, 'caption')
                WIN.showNormal()

    def test_notices(self):
        """窗口底部、侧边栏的提示：新内核、新版本、B站登录状态"""
        for how in (lambda: WIN._on_core_update('2099.01.01', '2026.01.01'), lambda: WIN._on_core_ready('2099.01.01'),
                    WIN._on_core_latest, lambda: WIN.notify('一句话'), lambda: WIN.notify('出错了', 'error'),
                    lambda: WIN._on_bili_status({'name': '小明', 'vip': False, 'expired': False, 'offline': True}),
                    lambda: WIN._on_bili_status({'name': '', 'expired': True}), lambda: WIN._on_bili_status(None),
                    lambda: WIN._cookies_imported(['x.txt']),
                    WIN._check_all_done, WIN._refresh_status, WIN._minute_tick, WIN._on_system_resume, WIN._check_core_update):
            kit.step(how, loose=True)
            kit.look(WIN, 'notice')
            kit.clean('提示')
        with mock.patch.object(gui.MainWindow, '_restart', lambda self: kit.OPENED.append(('restart',))):
            WIN._on_core_ready('2099.01.01')
            kit.buttons(WIN.notice)[0].click()                  # 立即重启
        self.assertIn(('restart',), kit.OPENED)
        with kit.expect('更新解析内核失败'):
            WIN._on_core_retry('没有网络')
        WIN._core_new, WIN._core_pending, WIN._core_latest = '', False, False

    def test_notice_fits(self):
        """话再长、字再大，窗口缩到最窄，底部提示的按钮也都在窗口里面。放得下的还是一行"""
        long = '迅雷云盘有 2 份临时文件还没清理掉，稍后会自动再试。' + '下载时用到的临时文件留在迅雷云盘的「PanDL临时转存（可删除）」文件夹里。' * 5
        for scale in (1.0, 1.6):
            with self.subTest(scale), mock.patch.dict(theme.FONT, scale=scale):
                host = QWidget()
                host.resize(WIN.minimumWidth(), 640)
                host.show()
                bar = ui.NoticeBar(host)
                sizes = []
                for text, button in (('一句话', ''), (long, ''), (long, '立即重启'), ('一句话', '')):
                    bar.show_notice(text, button)
                    kit.spin(least=2)
                    self.assertGreaterEqual(bar.x(), 0)
                    self.assertLessEqual(bar.x() + bar.width(), host.width())
                    for w in [w for w in bar.findChildren(QWidget) if not w.isHidden()]:
                        self.assertTrue(bar.rect().contains(w.geometry()), (text, type(w).__name__))
                    need = bar.label.heightForWidth(bar.label.width()) if bar.label.wordWrap() else bar.label.sizeHint().height()
                    self.assertGreaterEqual(bar.label.height(), need, '字被切掉了')
                    sizes.append(bar.size())
                host.resize(2600, 640)                              # 拉宽以后又放得下了
                bar.show_notice(long)
                bar.place()
                kit.spin(least=2)
                self.assertEqual(bar.height(), sizes[0].height())
                self.assertEqual(sizes[0], sizes[3], '长的说完换成短的，要缩回来')
                self.assertGreater(sizes[1].height(), sizes[0].height())
                host.close()

    def test_bili_check(self):
        """启动后查 B站登录：有效、失效、没连上"""
        for info in ({'name': '小明', 'vip': True, 'vip_label': '大会员', 'refresh': 'ok'}, None, OSError('没有网络')):
            with (self.subTest(info), mock.patch.object(bilibili, 'is_logged_in', lambda: True),
                  mock.patch.object(bilibili, 'ensure_fresh', mock.Mock(side_effect=[info]))):
                WIN.bili_account = None
                WIN._check_bili()
                kit.spin(lambda: not WIN._bili_checking, why='查完')
                self.assertEqual(WIN.bili_account.get('name'), '小明' if isinstance(info, dict) else '' if info else None)
                kit.look(WIN, 'bili')
        WIN._bili_retry.stop()
        WIN._on_bili_status(None)

    def test_hide_and_show(self):
        """缩小再打开：期间变了的任务要补画"""
        t = kit.download(core.RUNNING)
        WIN._go('tasks')
        WIN.showMinimized()
        kit.spin()
        t.progress = 0.9
        WIN._on_task_updated(t)
        WIN._show_from_tray()
        kit.spin(least=4)
        self.assertFalse(WIN._stale_views)


@needs('PySide6')
class TaskbarTest(kit.Smoke):
    """任务栏图标上的进度。系统的接口换成假的，只记下叫了什么，不真的碰任务栏"""

    def setUp(self):
        super().setUp()
        self.calls, self.front = [], False
        self.icon = taskbar.CLEAR, None              # 图标上现在是什么：(状态, 百分比)
        bar = types.SimpleNamespace(SetProgressState=self._state, SetProgressValue=self._value)
        for obj, name, new in ((taskbar, 'connect', lambda: contextlib.nullcontext(bar)), (WIN, 'isActiveWindow', lambda: self.front)):
            p = mock.patch.object(obj, name, new)
            p.start()
            self.addCleanup(p.stop)
        WIN._refresh_status()
        self.quiet('没有任务')

    def _state(self, hwnd, state):
        self.calls.append((hwnd, 'state', state))
        self.icon = state, None

    def _value(self, hwnd, done, total):
        self.calls.append((hwnd, 'value', done, total))
        self.icon = self.icon[0], done * 100 // total

    def shows(self, state, percent=None):
        WIN._refresh_status()
        self.assertEqual(self.icon, (state, percent))

    def quiet(self, why):
        """再刷新一次，系统的接口一下都没叫"""
        n = len(self.calls)
        WIN._refresh_status()
        self.assertEqual(self.calls[n:], [], why)

    def pan_set(self, tasks, **k):
        """引擎说这几个任务变了"""
        for t in tasks:
            ENGINE.known[t].update(k)
        ENGINE.event('tasks', {'updated': [ENGINE.known[t] for t in tasks], 'removed': []})

    def test_total(self):
        """视频、网盘合起来算，只算正在下的；大小不知道的不算进去"""
        for status in (core.QUEUED, core.PAUSED, core.DONE, core.FAILED, core.MERGING):
            kit.download(status, vid=status, progress=0.9)
        a = kit.download(core.RUNNING, progress=0.4, downloaded=20 << 20)
        self.shows(taskbar.NORMAL, 40)
        ids = kit.pan_batch().task_ids                              # 三个，各下了 10 / 50 MB
        self.shows(taskbar.NORMAL, 25)
        kit.download(core.RUNNING, vid='live', live=True)
        self.pan_set(ids[:1], size=-1)
        self.shows(taskbar.NORMAL, 27)                              # (20 + 10 + 10) / 150
        a.status = core.DONE
        self.shows(taskbar.NORMAL, 20)
        self.pan_set(ids[1:2], downloaded=80 << 20)                 # 比说好的大：最多算下完了
        self.shows(taskbar.NORMAL, 60)

    def test_steady(self):
        """总大小边下边估的（HLS、图文）：跟着界面上的百分比走，不来回跳；整数没变就不叫系统"""
        t = kit.download(core.RUNNING, progress=0.5, downloaded=50, total=100)
        self.shows(taskbar.NORMAL, 50)
        t.downloaded, t.total = 51, 130
        self.quiet('估的总大小变了')
        t.progress = 0.504
        self.quiet('四舍五入还是 50%')
        t.progress = 0.51
        self.shows(taskbar.NORMAL, 51)
        t.total = 0
        self.quiet('只剩百分比、没有字节数')

    def test_unknown(self):
        """一共多大都不知道：来回流动的条"""
        for what, k in (('直播', {'live': True}), ('大小不知道', {'total': 0}), ('片段还没下到东西', {'section': (1.0, 2.0)})):
            with self.subTest(what):
                t = kit.download(core.RUNNING, **k)
                self.shows(taskbar.UNKNOWN)
                self.quiet(what)
                t.status = core.DONE
                self.shows(taskbar.CLEAR)
        t = kit.download(core.RUNNING, progress=0.9, downloaded=1)
        self.shows(taskbar.NORMAL, 90)
        t.status = core.MERGING                                     # 下完了在合并
        self.shows(taskbar.UNKNOWN)
        t.status = core.DONE
        self.pan_set(kit.pan_batch().task_ids, size=-1)
        self.shows(taskbar.UNKNOWN)

    def test_just_started(self):
        """0% 的时候系统什么都不画，看着像没在下"""
        t = kit.download(core.RUNNING)
        self.shows(taskbar.NORMAL, 1)
        t.progress = 0.01
        self.quiet('还是 1%')

    def test_paused(self):
        a, b = kit.download(core.RUNNING, progress=0.4), kit.download(core.PAUSED, vid='v2', progress=0.8)
        self.shows(taskbar.NORMAL, 40)
        a.status = core.PAUSED
        self.shows(taskbar.PAUSED, 60)
        a.status = core.CANCELED
        self.shows(taskbar.PAUSED, 80)
        b.progress = 0
        WIN._refresh_status()
        self.assertGreater(self.icon[1], 5)                         # 太短看不出是黄的
        b.status = core.DONE
        self.shows(taskbar.CLEAR)
        self.quiet('都下完了')

    def test_failed(self):
        """没有别的在下了才变红；窗口切到前台就算看过，又失败了再红"""
        a, b = kit.download(core.FAILED, error='没有网络'), kit.download(core.RUNNING, vid='v2', progress=0.4)
        c = kit.download(core.PAUSED, vid='v3', progress=0.5)
        self.shows(taskbar.NORMAL, 40)
        b.status = core.MERGING
        self.shows(taskbar.UNKNOWN)
        b.status = core.DONE
        self.shows(taskbar.ERROR, 100)
        self.quiet('还没人看')
        self.front = True
        self.shows(taskbar.PAUSED, 50)
        c.status = core.DONE
        self.shows(taskbar.CLEAR)
        self.front = False
        self.quiet('看过了')
        a.status = core.RUNNING                                     # 重试
        self.shows(taskbar.NORMAL, 1)
        a.status = core.FAILED
        self.shows(taskbar.ERROR, 100)
        a.status = core.CANCELED
        self.pan_set(kit.pan_batch().task_ids[:1], status='failed')
        self.shows(taskbar.NORMAL, 20)                              # 另外两个还在下
        self.pan_set(list(ENGINE.known)[1:], status='completed')
        self.shows(taskbar.ERROR, 100)

    def test_failed_in_front(self):
        """失败的时候窗口就在前台：看见了，不用变红"""
        self.front = True
        kit.download(core.FAILED, error='没有网络')
        self.quiet('就在前台')
        self.front = False
        self.quiet('切走以后')

    def test_between_tasks(self):
        """一个下完、下一个还没开始：保持原样，不闪"""
        a, b = kit.download(core.RUNNING, progress=1.0), kit.download(core.QUEUED, vid='v2')
        self.shows(taskbar.NORMAL, 100)
        a.status = core.DONE
        self.quiet('下一个在排队')
        b.status = core.RUNNING
        self.shows(taskbar.NORMAL, 1)

    def test_from_red(self):
        """暂停、出错直接换成「不知道多大」，有的系统不会动起来：先清掉"""
        t = kit.download(core.PAUSED, progress=0.5)
        self.shows(taskbar.PAUSED, 50)
        n, t.status = len(self.calls), core.MERGING
        self.shows(taskbar.UNKNOWN)
        self.assertEqual([c[1:] for c in self.calls[n:]], [('state', taskbar.CLEAR), ('state', taskbar.UNKNOWN)])

    def test_tray(self):
        """收进托盘时没有图标，不叫系统；放出来是个新图标，不管变没变都要重新画"""
        t = kit.download(core.RUNNING, progress=0.4)
        self.shows(taskbar.NORMAL, 40)
        for status, icon in ((core.RUNNING, (taskbar.NORMAL, 40)), (core.DONE, (taskbar.CLEAR, None))):
            WIN.hide()
            t.status = status
            self.quiet('在托盘里')
            n = len(self.calls)
            WIN._show_from_tray()
            kit.spin()
            self.assertTrue(self.calls[n:])
            self.assertEqual(self.icon, icon)

    def test_minimized(self):
        """最小化时图标还在，照样更新"""
        t = kit.download(core.RUNNING, progress=0.4)
        self.addCleanup(WIN.showNormal)
        WIN.showMinimized()
        self.shows(taskbar.NORMAL, 40)
        t.progress = 0.5
        self.shows(taskbar.NORMAL, 50)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows 的消息')
    def test_new_button(self):
        """资源管理器重启：系统发消息说图标重新建好了"""
        kit.download(core.PAUSED, progress=0.4)
        self.shows(taskbar.PAUSED, 40)
        self.icon = taskbar.CLEAR, None
        for name in ('别的消息', 'TaskbarButtonCreated'):
            msg = ctypes.wintypes.MSG(message=ctypes.windll.user32.RegisterWindowMessageW(name))
            WIN.nativeEvent(b'windows_generic_MSG', shiboken6.VoidPtr(ctypes.addressof(msg)))
            kit.spin()
            self.assertEqual(self.icon, (taskbar.CLEAR, None) if name == '别的消息' else (taskbar.PAUSED, 40))

    def test_new_handle(self):
        kit.download(core.RUNNING, progress=0.4)
        self.shows(taskbar.NORMAL, 40)
        n = len(self.calls)
        with mock.patch.object(WIN, 'winId', lambda: 77):
            WIN._refresh_status()
            self.assertEqual(self.calls[n:], [(77, 'state', taskbar.NORMAL), (77, 'value', 40, 100)])

    def test_unavailable(self):
        """精简系统、资源管理器没开：什么都不显示，别的照常"""
        t = kit.download(core.RUNNING, progress=0.4)
        for error in (OSError('没有这个接口'), ValueError('NULL COM pointer access')):
            with self.subTest(error), mock.patch.object(taskbar, 'connect', side_effect=error):
                t.progress += 0.1
                WIN.tasks_status.set_full_text('')
                WIN._refresh_status()
                self.assertIn('下载中 1', WIN.tasks_status.text())
        t.progress = 0.8                                            # 资源管理器又开了
        self.shows(taskbar.NORMAL, 80)


@needs('PySide6')
class TaskbarListTest(unittest.TestCase):
    """app/taskbar.py 和系统之间的那一层"""

    def test_offscreen(self):
        """没有屏幕时窗口句柄是 1、2 这样的小数字，不能拿去叫系统"""
        kit.start()
        with mock.patch.object(taskbar, '_create', side_effect=AssertionError('叫了系统'), create=True), self.assertRaises(OSError):
            with taskbar.connect():
                pass

    @unittest.skipUnless(sys.platform == 'win32', 'Windows 的接口')
    def test_calls(self):
        """在内存里搭一个假的 ITaskbarList3：叫的是哪一格、参数对不对，不管成不成都正好放掉一次"""
        kit.start()
        calls, bad = [], []
        this, hwnd, n = ctypes.c_void_p, ctypes.wintypes.HWND, ctypes.c_ulonglong

        def slot(name, result, *args):
            def fn(_this, *a):
                calls.append((name, *a))
                return -2147467259 if name in bad else 0            # E_FAIL
            return ctypes.WINFUNCTYPE(result, this, *args)(fn)
        slots = {2: slot('Release', ctypes.c_ulong), 3: slot('HrInit', ctypes.c_long), 9: slot('SetProgressValue', ctypes.c_long, hwnd, n, n),
                 10: slot('SetProgressState', ctypes.c_long, hwnd, ctypes.c_int)}
        table = (this * 21)(*[ctypes.cast(slots[i], this) if i in slots else None for i in range(21)])
        com = this(ctypes.addressof(table))

        def create(clsid, _outer, context, iid, out):
            self.assertEqual((clsid.hex(), context, iid.hex()),
                             ('44f3fd566dfdd011958a006097c9a090', 1, '91fb1aea289e864b90e99e9f8a5eefaf'))
            out._obj.value = ctypes.addressof(com)
        with mock.patch.object(QGuiApplication, 'platformName', lambda: 'windows'), mock.patch.object(taskbar, '_create', create):
            with taskbar.connect() as bar:
                bar.SetProgressState(77, taskbar.PAUSED)
                bar.SetProgressValue(77, 40, 100)
            self.assertEqual(calls, [('HrInit',), ('SetProgressState', 77, 8), ('SetProgressValue', 77, 40, 100), ('Release',)])
            for name in ('HrInit', 'SetProgressState'):
                with self.subTest(name):
                    calls.clear()
                    bad[:] = [name]
                    with self.assertRaises(OSError), taskbar.connect() as bar:
                        bar.SetProgressState(77, taskbar.PAUSED)
                    self.assertEqual([c[0] for c in calls].count('Release'), 1)


@needs('PySide6')
class QuitTest(kit.Smoke):
    def reopen(self):
        """像重新打开软件那样开一个新窗口（这一次电脑有托盘）"""
        global WIN
        with mock.patch.object(QSystemTrayIcon, 'isSystemTrayAvailable', lambda: True):
            WIN = kit.open_window()
        kit.spin(least=60)

    def test_quit_and_reopen(self):
        """退出：没下完的先问一声；设置、任务都存好，再打开还在。有托盘时点关闭只是缩到托盘"""
        kit.seed()
        kit.download(core.RUNNING, progress=0.4)
        kit.download(core.PAUSED, vid='v2', progress=0.5)
        kit.download(core.RUNNING, vid='v3', live=True, recorded=65.0)          # 直播不能接着录，不存
        kit.pan_batch('running')
        kit.step(WIN.close, ui.Dialog)                  # 按 Esc：不退
        self.assertTrue(WIN.isVisible())
        WIN.settings.nickname = '改过的名字'
        kit.run_loop(lambda: kit.step(WIN._quit, (ui.Dialog, kit.agree)))
        self.assertFalse(WIN.isVisible())

        self.reopen()
        self.assertEqual(WIN.settings.nickname, '改过的名字')
        self.assertEqual(sorted(t.video.title for t in WIN.manager.tasks), ['任务 v1', '任务 v2'])
        self.assertEqual({t.status for t in WIN.manager.tasks}, {core.PAUSED})
        self.assertEqual(len(WIN.pan_batches), 1)
        WIN._go('tasks')
        kit.look(WIN, 'reopened')

        WIN.settings.close_to_tray, WIN.settings.tray_hint_shown = True, False
        WIN.close()
        self.assertFalse(WIN.isVisible())
        self.assertTrue(WIN.settings.tray_hint_shown)
        QGuiApplication.clipboard().setText('https://example.com/page')
        for a in WIN.tray.contextMenu().actions():
            if not a.isSeparator():
                kit.must_work(a)
            if a.text() in ('显示主窗口', '解析剪贴板里的链接'):
                a.trigger()
                kit.spin()
                self.assertTrue(WIN.isVisible(), a.text())
                WIN.hide()
        WIN._show_from_tray()
        kit.parsed()
        self.assertEqual([r.url for r in WIN.rows.values()], ['https://example.com/page'])

    def test_quit_while_fetching_comments(self):
        """正在抓评论（多半转到后台了）时退出：先问一声，把已经抓到的存好再走。原来直接就退了，抓了半天的一条都不剩"""
        path = os.path.join(kit.SAVE, '评论.html')

        def fetch(f, _url):
            return f.cancel.wait(20) and kit.fake_comments(f)

        def start(d):
            if os.path.exists(path):
                os.remove(path)
            d._start()
            d.close()
        said = []
        with mock.patch.object(comment_ui.comments.Fetcher, 'fetch', fetch):
            kit.step(lambda: WIN.open_comments(kit.INFOS['douyin']['webpage_url'], '甲'), (comment_ui.CommentDialog, start))
            kit.step(WIN._quit, (ui.Dialog, lambda d: said.extend(x.text() for x in d.findChildren(QLabel))))         # 按 Esc：不退，接着抓
            self.assertTrue(WIN.isVisible() and WIN._talks() and not os.path.exists(path))
            self.assertRegex(' '.join(said), '评论还没抓完.*已经抓到的先存好')
            kit.run_loop(lambda: kit.step(WIN._quit, (ui.Dialog, kit.agree)))
        self.assertTrue(os.path.exists(path))
        self.reopen()

    def test_comment_window_in_front(self):
        """评论窗口总在主窗口前面。开着它退出，「确定退出吗」会整个被盖住，看着像点了没反应：问的时候先收起来，不退再放回去"""
        def leave(d):
            if busy:
                d._start()
            else:
                kit.download(core.RUNNING, live=True, recorded=65.0)        # 评论没在抓、窗口开着，问的是别的
            seen = []
            kit.step(WIN._quit, (ui.Dialog, lambda _d: seen.append(d.isVisible())))         # 按 Esc：不退
            self.assertEqual((seen, d.isVisible(), d.running), ([False], True, busy))
            d.cancel.set()
            kit.spin(lambda: not d.running, why='停下来')
        with mock.patch.object(comment_ui.comments.Fetcher, 'fetch', lambda f, _url: f.cancel.wait(20) and kit.fake_comments(f)):
            for busy in (True, False):
                with self.subTest(busy=busy):
                    kit.step(lambda: WIN.open_comments(kit.INFOS['douyin']['webpage_url'], '甲'), (comment_ui.CommentDialog, leave))

    def test_restart_for_new_core(self):
        """「更新内核后重试」：重启以后，刚才像是内核过期的那几个链接自动重新解析"""
        row, = kit.parse('video')
        kit.fail(row, outdated=True)
        WIN._core_pending = True
        with mock.patch.object(gui.MainWindow, '_spawn_self', lambda self: kit.OPENED.append(('restart',))):
            kit.run_loop(WIN._update_core_and_retry)
        self.assertIn(('restart',), kit.OPENED)
        self.reopen()
        kit.spin(lambda: WIN.rows, why='自动重新解析')
        kit.parsed()
        self.assertEqual([(r.url, r.state) for r in WIN.rows.values()], [('https://example.com/video', 'ok')])


START = '''
import runpy, socket, sys
def no(*a, **k): raise OSError('测试里不许连网')
socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = no
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from app import pan
pan.Engine.start = lambda self, _dir: None
real = QApplication.exec
def wait_and_quit(*_a):
    win, = [w for w in QApplication.topLevelWidgets() if type(w).__name__ == 'MainWindow' and w.isVisible()]
    QTimer.singleShot(1500, win._quit)
    print('主窗口出来了', flush=True)
    return real()
QApplication.exec = wait_and_quit
sys.argv = ['main.py']
runpy.run_path('main.py', run_name='__main__')
'''


@needs('PySide6')
class StartTest(unittest.TestCase):
    def _probe(self, body, before_main=''):
        # 在独立进程走真正的 run 和退出流程，超时也只影响测试进程。
        with tempfile.TemporaryDirectory(prefix='vd-test-') as box, mock.patch.object(subprocess.Popen, '__init__', kit.POPEN):
            data = os.path.join(box, 'VideoDownloader')
            os.mkdir(data)
            with open(os.path.join(data, 'config.json'), 'w', encoding='utf-8') as f:
                json.dump(kit.QUIET, f)
            env = {**os.environ, 'APPDATA': box, 'QT_QPA_PLATFORM': 'offscreen', 'PYTHONIOENCODING': 'utf-8'}
            code = START.replace('QTimer.singleShot(1500, win._quit)', body)
            code = code.replace("runpy.run_path(", before_main + "\nrunpy.run_path(")
            if 'request.commitDataRequest' in body:
                # 系统传给 Qt 的 QSessionManager 引用不能伪造或传 None。仅把注销信号换成可控的。
                code = code.replace("sys.argv = ['main.py']", '''
from app import gui
from PySide6.QtCore import QObject, Signal
class Session(QObject):
    commitDataRequest = Signal(object)
    def __getattr__(self, name):
        return getattr(self.application, name)
request = Session()
setup = gui.setup_app
def wrap(argv):
    request.application = setup(argv)
    return request
gui.setup_app = wrap
sys.argv = ['main.py']
''')
            r = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env, capture_output=True, timeout=35)
            end = time.monotonic()
            said = (r.stdout + r.stderr).decode('utf-8', 'replace')
            self.assertEqual(r.returncode, 0, said)
            with open(os.path.join(data, 'logs', 'app.log'), encoding='utf-8') as f:
                return said, f.read(), os.listdir(os.path.join(data, 'logs')), end

    def test_missing_null_device(self):
        """模拟无控制台、空设备不存在，启动到主窗口，第三方库仍能写文本和字节。"""
        said, *_ = self._probe('''
    for stream in (sys.stdout, sys.stderr):
        assert stream.write('测试') == 2
        assert stream.buffer.write(b'bytes') == 5
        stream.flush()
    print('窗口和输出正常', file=sys.__stdout__, flush=True)
    QTimer.singleShot(300, win._quit)
''', before_main='''
import os
def missing(event, args):
    if event == 'open' and args[0] == os.devnull:
        print('模拟空设备不存在', file=sys.__stdout__, flush=True)
        raise FileNotFoundError(2, 'No such file or directory', os.devnull)
sys.addaudithook(missing)
sys.stdout = sys.stderr = None
''')
        self.assertIn('模拟空设备不存在', said)
        self.assertIn('窗口和输出正常', said)

    def test_close_pools(self):
        said, *_ = self._probe('''
    from app.library_ui import LibraryCovers
    win.library_covers = LibraryCovers(win.thumbs, win)
    pools = [win.parser.pool, win.parser.slow, win.thumbs.pool, win.gallery_images.pool, win.library_covers.pool, win._io]
    def close():
        win.pan.stop = lambda: print('visible', win.isVisible(), flush=True)
        win._quit()
        print('closed', sum(p._shutdown for p in pools), flush=True)
    QTimer.singleShot(400, close)
''')
        self.assertIn('visible False', said)
        self.assertIn('closed 6', said)

    def test_commit_session(self):
        said, *_ = self._probe('''
    def commit():
        win.pan.stop = lambda: print('saved for session', flush=True)
        request.commitDataRequest.emit(None)
        print('session finished', flush=True)
        QTimer.singleShot(200, QApplication.quit)
    QTimer.singleShot(350, commit)
''')
        self.assertIn('saved for session', said)
        self.assertLess(said.index('saved for session'), said.index('session finished'))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows 进程退出')
    def test_bounded_exit(self):
        said, _, _, end = self._probe('''
    import time
    win.parser.pool.submit(time.sleep, 14)
    def end():
        print('quit-time', time.monotonic(), flush=True)
        win._quit()
    QTimer.singleShot(350, end)
''')
        self.assertLess(end - float(said.split('quit-time ')[1].splitlines()[0]), 10, said)

    def test_error_reports(self):
        said, log, files, _ = self._probe('''
    import threading, faulthandler
    def problem():
        raise RuntimeError('thread-report token=TestOnly123')
    def fail():
        t = threading.Thread(target=problem)
        t.start()
        t.join(2)
        try:
            raise ValueError('paint-report token=TestOnly123')
        except ValueError as e:
            sys.last_exc, sys.last_value, sys.last_traceback = e, e, e.__traceback__
            sys.excepthook(*sys.exc_info())
        print('handled', faulthandler.is_enabled(), all(getattr(sys, k, None) is None
              for k in ('last_exc', 'last_value', 'last_traceback')), flush=True)
        win._quit()
    QTimer.singleShot(350, fail)
''')
        self.assertIn('thread-report', log)
        self.assertIn('paint-report', log)
        self.assertNotIn('TestOnly123', log)
        self.assertIn('handled True True', said)
        self.assertIn('crash.log', files)

    def test_start_and_quit(self):
        """真的从 main.py 启动（上面的窗口是 guikit 自己搭的，不走 main.py 和 gui.run()，那几行改坏了看不出来）：
        不用屏幕、不连网、不开网盘引擎，数据放在另一个临时文件夹，窗口出来 1.5 秒后退出"""
        with tempfile.TemporaryDirectory(prefix='vd-test-') as box, mock.patch.object(subprocess.Popen, '__init__', kit.POPEN):
            data = os.path.join(box, 'VideoDownloader')
            os.mkdir(data)
            with open(os.path.join(data, 'config.json'), 'w', encoding='utf-8') as f:
                json.dump(kit.QUIET, f)
            env = {**os.environ, 'APPDATA': box, 'QT_QPA_PLATFORM': 'offscreen', 'PYTHONIOENCODING': 'utf-8'}
            r = subprocess.run([sys.executable, '-c', START], cwd=ROOT, env=env, capture_output=True, timeout=120)
            said = (r.stdout + r.stderr).decode('utf-8', 'replace')
            self.assertEqual((r.returncode, '主窗口出来了' in said), (0, True), said)
            with open(os.path.join(data, 'logs', 'app.log'), encoding='utf-8') as f:
                log = f.read()
            self.assertNotRegex(log, r' (WARNING|ERROR|CRITICAL) ', log)


# ------------------------------------------------------------ 名字、参数都对得上
BRIDGES = [os.path.join(BRIDGE, n) for n in sorted(os.listdir(BRIDGE)) if n.endswith('.py')]


def app_code():
    """app/ 里的代码：模块名 → 语法树"""
    return {name: parsed_file(path) for name, path in kit.app_files().items()}


def parsed_file(*path):
    with open(os.path.join(*path), encoding='utf-8') as f:
        return ast.parse(f.read())


def self_names(node, only=None):
    """一个类的代码里：(给 self.xxx 赋过值的名字, [(用到的 self.xxx, 第几行)], [(叫的 self.xxx, 那一句)])"""
    made, used, called = set(), [], []
    for fn in (node.body if only is None else [only]):
        if isinstance(fn, ast.AnnAssign):               # dataclass 的字段
            made.add(fn.target.id)
        if not isinstance(fn, ast.FunctionDef) or not fn.args.args or 'staticmethod' in [getattr(d, 'id', '') for d in fn.decorator_list]:
            continue
        me, todo = fn.args.args[0].arg, list(fn.body)
        while todo:
            n = todo.pop()
            if isinstance(n, ast.ClassDef):             # 里面又定义了一个类：它的 self 是另一个
                continue
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == me:
                if isinstance(n.ctx, ast.Store):
                    made.add(n.attr)
                else:
                    used.append((n.attr, n.lineno))
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and getattr(n.func.value, 'id', '') == me:
                called.append((n.func.attr, n))
            todo += ast.iter_child_nodes(n)
    return made, used, called


class Names:
    """一份代码里的名字、式子是 app/ 的什么：模块、函数、类，或者 (类,) = 这个类造出来的一个；看不出来是 None。here：这份代码自己的模块。
    同一个名字在别处又当成别的用（参数、循环变量），就不认它；模块例外，没有人这么写"""

    def __init__(self, tree, here, mods):
        self.known, self.gives = {}, {}
        sure, later = collections.defaultdict(list), []         # 名字 → 每一处给它的是什么；还有「名字 = 式子」
        methods = {id(f) for c in ast.walk(tree) if isinstance(c, ast.ClassDef) for f in c.body}
        stored = {id(n): n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        for n in ast.walk(tree):
            mod = from_app(n, here)
            if mod is not None:
                for a in n.names:
                    sure[a.asname or a.name].append(mods[a.name] if not mod and a.name in mods else getattr(mods.get(mod or '__init__'), a.name, None))
            elif isinstance(n, (ast.FunctionDef, ast.ClassDef)) and id(n) not in methods:
                sure[n.name].append(getattr(here, n.name, None) if n in tree.body else None)
                if isinstance(n.body[-1], ast.Return):
                    self.gives[n.name] = n.body[-1].value
            elif isinstance(n, ast.arg):
                sure[n.arg].append(None)
            elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                name = stored.pop(id(n.targets[0]))
                if not (isinstance(n.value, ast.Constant) and n.value.value is None):
                    later.append((name, n.value))
        for name in stored.values():
            sure[name].append(None)
        for _ in range(4):              # 一处写 _core = core，另一处写 core = _core，再一处 h = core.X()：多认几遍
            got = {k: list(v) for k, v in sure.items()}
            for name, value in later:
                got.setdefault(name, []).append(self(value))
            self.known = {k: w[0] for k, v in got.items() if (w := [x for x in v if x is not None]) and all(x == w[0] for x in w)
                          and (len(w) == len(v) or isinstance(w[0], types.ModuleType))}

    def __call__(self, x):
        if isinstance(x, ast.Name):
            return self.known.get(x.id)
        if isinstance(x, ast.Attribute):
            base = self(x.value)
            return getattr(base, x.attr, None) if isinstance(base, types.ModuleType) else None
        if isinstance(x, ast.Call):
            what = self(x.func)
            if isinstance(what, type):
                return (what,)
            what = self(self.gives.get(getattr(x.func, 'id', '')))          # def _gd(): from app import gdrive; return gdrive
            return what if isinstance(what, types.ModuleType) else None


def from_app(n, here):
    """from app.x import …、from .x import …：返回 x，整个 app 是空的；别的返回 None"""
    if isinstance(n, ast.ImportFrom):
        if n.level:
            parent = here.__package__.split('.')[1:] if here else []
            return '.'.join(parent[:len(parent) + 1 - n.level] + ([n.module] if n.module else []))
        if n.module and n.module.split('.')[0] == 'app':
            return n.module[4:]


def wrong_call(f, call, bound=0):
    """照 f 的参数表，这样叫行不行：不行就返回为什么。带 *args、**kw 的看不出来，C 写的函数没有参数表，都不管"""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return ''
    try:
        want = inspect.signature(f)
    except (TypeError, ValueError):
        return ''
    try:
        want.bind(*[None] * (bound + len(call.args)), **{k.arg: None for k in call.keywords})
    except TypeError as e:
        return str(e)


@needs('PySide6')
class NameTest(unittest.TestCase):
    """点不到的地方兜底：代码里用到的每个 self.xxx、模块.xxx 真的要有，叫的时候参数也要对（搬了家、改了名，漏改一处就在这里露馅）。
    手机版的两个桥、main.py 也查：它们用的是同一份 app/，电脑上点不到"""

    @classmethod
    def setUpClass(cls):
        cls.trees = app_code()
        cls.mods = kit.app_modules()
        cls.classes = {getattr(cls.mods[m], n.name): (m, *self_names(n)) for m, t in cls.trees.items() for n in t.body
                       if isinstance(n, ast.ClassDef)}
        cls.files = {f'app/{m}.py': (t, cls.mods[m]) for m, t in cls.trees.items()}
        cls.files.update({os.path.basename(p): (parsed_file(p), None) for p in (*BRIDGES, os.path.join(ROOT, 'main.py'))})
        cls.owners = {'win': [gui.MainWindow], 'bridge': [gui.Bridge, comment_ui._Bridge], 'settings': [config.Settings],
                      'manager': [core.DownloadManager], 'history': [history.History], 'pan': [pan.Engine], 'engine': [pan.Engine],
                      'settings_panel': [settings_dialog.SettingsPanel], 'composer': [ui.Composer]}

    def none(self, bad):
        self.assertFalse(bad, '\n' + '\n'.join(bad))

    def whole(self, cls):
        """主窗口是几个类拼起来的：拼在一起的都算"""
        return [k for k in self.classes if issubclass(k, cls)]

    def has(self, cls, name):
        """cls 的东西上有没有 name：类里有的、哪个方法里给 self.name 赋过值的"""
        return any(hasattr(k, name) for k in self.whole(cls)) or \
            any(name in self.classes[k][1] for w in self.whole(cls) for k in w.__mro__ if k in self.classes)

    def wrong_method(self, cls, name, call):
        """在 cls 的东西上叫 name：没有这个方法、参数不对，返回为什么；看不出来的返回空的"""
        why = ''
        for k in self.whole(cls):
            f = inspect.getattr_static(k, name, None)
            if any(name in self.classes[c][1] for c in k.__mro__ if c in self.classes):
                return ''                       # self.name = 一个函数：不知道是哪个
            bound = not isinstance(f, staticmethod)
            f = getattr(f, '__func__', f)
            if not inspect.isfunction(f) or not f.__module__.startswith('app'):
                return ''
            why = wrong_call(f, call, bound)
            if not why:
                return ''
        return why

    def shared(self, n):
        """win.xxx、self.settings.xxx 这种：是哪一样东西"""
        what, at = (n.value.attr, n.value.value) if isinstance(n.value, ast.Attribute) else (getattr(n.value, 'id', ''), None)
        mine = what == 'win' or getattr(at, 'id', '') in ('self', 'win') or getattr(at, 'attr', '') == 'win'
        return what if what in self.owners and mine else ''

    def test_window_fields(self):
        """主窗口和各混入类用到的实例字段，要在主窗口构造函数里先声明或赋值。"""
        assigned, declared = set(), set()
        for cls in gui.MainWindow.__mro__:
            if cls not in self.classes:
                continue
            tree = self.trees[self.classes[cls][0]]
            obj = next(x for x in tree.body if isinstance(x, ast.ClassDef) and x.name == cls.__name__)
            for fn in obj.body:
                if not isinstance(fn, ast.FunctionDef):
                    continue
                fields = self_names(obj, only=fn)[0]
                fields.update(x.args[1].value for x in ast.walk(fn) if isinstance(x, ast.Call)
                              and getattr(x.func, 'id', '') == 'setattr' and len(x.args) == 3
                              and getattr(x.args[0], 'id', '') == 'self' and isinstance(x.args[1], ast.Constant))
                (declared if cls is gui.MainWindow and fn.name == '__init__' else assigned).update(fields)
        assigned.update(n.attr for tree in self.trees.values() for n in ast.walk(tree)
                        if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) and getattr(n.value, 'id', '') == 'win')
        self.assertGreater(len(assigned | declared), 120)
        self.assertEqual(set(), assigned - declared)

    def test_window_pages(self):
        for method, module in [('_check_app_update', 'update_mixin'), ('_bili_login', 'bili_mixin'),
                               ('_refresh_history', 'history_page'), ('_build_sidebar', 'sidebar'),
                               ('_render_result', 'results_page')]:
            with self.subTest(method=method):
                self.assertEqual(getattr(gui.MainWindow, method).__module__, 'app.' + module)

    def test_result_branches(self):
        for name in ('_render_result', '_render_video', '_render_collection', '_render_status'):
            with self.subTest(name=name):
                self.assertTrue(callable(getattr(gui.MainWindow, name, None)))

    def test_widget_modules(self):
        for cls, module in [(gui.TaskView, 'task_views'), (gui.TaskHint, 'task_views'),
                            (gui.HistoryRow, 'history_rows'), (gui.ParseRow, 'history_rows'),
                            (gui.AccountButton, 'sidebar_widgets'), (gui.ResultCard, 'result_card'),
                            (gui.fmt_ago, 'fmt'), (gui.label, 'ui_kit')]:
            self.assertEqual(cls.__module__, 'app.' + module)

    def test_self(self):
        self.none([f'app/{m}.py:{line} {cls.__name__} 里没有 self.{name}' for cls, (m, _made, used, _called) in self.classes.items()
                   for name, line in used if not self.has(cls, name)])

    def test_shared_objects(self):
        """各处都在用的几样东西：win.xxx、self.settings.xxx、self.pan.xxx 这些"""
        used, made = [], set()
        for m, tree in self.trees.items():
            for n in ast.walk(tree):
                if isinstance(n, ast.Attribute) and self.shared(n):
                    made.add((self.shared(n), n.attr)) if isinstance(n.ctx, ast.Store) else used.append((m, n.lineno, self.shared(n), n.attr))
        self.assertGreater(len(used), 400)
        self.none([f'app/{m}.py:{line} {what} 上没有 {name}' for m, line, what, name in used
                   if (what, name) not in made and not any(self.has(cls, name) for cls in self.owners[what])])

    def test_modules(self):
        """from .模块 import 名字、模块.名字（给它赋值的也算：名字不对就白赋了），还有「x = 模块.类()」以后的 x.名字"""
        bad = []
        for at, (tree, here) in self.files.items():
            who = Names(tree, here, self.mods)
            for n in ast.walk(tree):
                mod = from_app(n, here)
                if mod is not None and mod != '_bundled':           # 安卓版构建时才有
                    bad += [f'{at}:{n.lineno} {mod or "app"} 里没有 {a.name}' for a in n.names
                            if not hasattr(self.mods[mod or '__init__'], a.name) and (mod or a.name not in self.mods)]
                base = who(n.value) if isinstance(n, ast.Attribute) else None
                if isinstance(base, types.ModuleType) and not hasattr(base, n.attr) or \
                        isinstance(base, tuple) and base[0] in self.classes and not self.has(base[0], n.attr):
                    bad.append(f'{at}:{n.lineno} {ast.unparse(n.value)} 里没有 {n.attr}')
        self.none(bad)

    def wrong_calls(self, at, tree, here):
        """一份代码里参数对不上的：(查了几处, [问题])"""
        who, n, bad = Names(tree, here, self.mods), 0, []
        for x in ast.walk(tree):
            if not isinstance(x, ast.Call):
                continue
            f, why = x.func, ''
            what, base = who(f), who(f.value) if isinstance(f, ast.Attribute) else None
            if what is not None:
                why = wrong_call(what, x)
            elif isinstance(base, tuple) and base[0] in self.classes:
                why = self.wrong_method(base[0], f.attr, x)
            elif isinstance(base, type) and isinstance(inspect.getattr_static(base, f.attr, None), (classmethod, staticmethod)):
                why = self.wrong_method(base, f.attr, x)
            elif isinstance(f, ast.Attribute) and self.shared(f):
                whys = [self.wrong_method(cls, f.attr, x) for cls in self.owners[self.shared(f)] if self.has(cls, f.attr)]
                why = whys[0] if whys and all(whys) else ''
            else:
                continue
            n += 1
            if why:
                bad.append(f'{at}:{x.lineno} {ast.unparse(x)[:90]}：{why}')
        return n, bad

    def test_calls(self):
        """叫 app/ 里的函数、方法，参数个数、名字都对得上。冒烟测试里外面的东西是假的，点不到的地方又没人叫，只有这里看得出来"""
        n, bad = 0, []
        for at, (tree, here) in self.files.items():
            count, wrong = self.wrong_calls(at, tree, here)
            n, bad = n + count, bad + wrong
        for cls, (m, _made, _used, called) in self.classes.items():
            n += len(called)
            bad += [f'app/{m}.py:{x.lineno} self.{name}：{why}' for name, x in called if (why := self.wrong_method(cls, name, x))]
        self.assertGreater(n, 5000)
        self.none(bad)

    def test_catches_wrong_calls(self):
        """真的查得出来：模块里的函数、直接 import 的、造出来的东西、类上的、主窗口上的"""
        for line in ('from app import core\n_core = core\ndef f():\n    core = _core\n    core.friendly_error()',
                     'from app.history import History\nh = None\ndef f():\n    global h\n    h = History("a")\n    h.record(1, 2, 3)',
                     'def g():\n    from app import gdrive\n    return gdrive\ng().Drive().account(1)',
                     'from app.config import Settings\nSettings.load(1)', 'from app import pan\npan.engine_path(x=1)', 'def f(win):\n    win._go()'):
            self.assertEqual(1, len(self.wrong_calls('x', ast.parse(line), None)[1]), line)


if __name__ == '__main__':
    kit.main()
