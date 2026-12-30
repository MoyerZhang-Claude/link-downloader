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
import sqlite3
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
        episode_dialog, explain, folder_dialog, gallery_ui, gdrive, gui, help_guide, help_ui, history, human_check, library_ui, login_check, login_ui,
        pacing, pan, pan_ui, parse_cache, result_store, runtime_update, search_panel, section_dialog, settings_dialog, site_login, task_files, taskbar, tg_ui, theme, ui, update_ui,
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


@opens('filename_dialog.FilenameDialog')
def open_filename():
    from app.filename_dialog import FilenameDialog, filename_example
    WIN._open_settings('download')
    panel, initial = WIN.settings_panel, WIN.settings.filename_template
    button = next(b for b in kit.buttons(panel) if b.text() == '组合与排序…')

    def edit(d):
        kit.each_item(d.preset)
        d.preset.setCurrentIndex(d.preset.findData('title'))
        assert not d.switches['title'].isEnabled()
        d.switches['title'].setChecked(False)
        assert d.switches['title'].isChecked() and d.order.count() == 1
        assert d.example.text() == '今天过得好舒服.mp4'
        d.switches['episode'].click()
        d.up.click()
        assert d.template == 'custom:episode,title'
        assert d.example.text() == '第03集_今天过得好舒服.mp4'
        d.switches['episode'].click()
        for key in ('author', 'id', 'saved', 'published', 'quality'):
            d.switches[key].click()
        assert d.order.count() == 6 and '已开启 6 项' in d.count.text()
        d.up.click()
        assert d.template == 'custom:title,author,id,saved,quality,published'
        d.down.click()
        assert d.template == 'custom:title,author,id,saved,published,quality'
        # 拖动和键盘按钮都能改顺序。走 Qt 拖放用的模型接口，offscreen 无需操作系统的拖放服务。
        root = d.order.rootIndex()
        assert d.order.model().moveRow(root, 1, root, 0)
        d.preset.setCurrentIndex(d.preset.findData('title_quality'))
        assert d.example.text() == '今天过得好舒服 [1080p].mp4'
        d.preset.setCurrentIndex(d.preset.findData('custom'))
        assert d.example.text() == filename_example('custom:author,title,id,saved,published,quality')
        for key in ('id', 'saved', 'published', 'quality'):
            d.switches[key].click()
        assert d.example.text() == '小林_今天过得好舒服.mp4'

    def save(d):
        edit(d)
        kit.agree(d)

    def restore(d):
        d.preset.setCurrentIndex(d.preset.findData(initial))
        kit.agree(d)

    try:
        kit.step(button.click, (FilenameDialog, edit))
        assert WIN.settings.filename_template == initial
        kit.step(button.click, (FilenameDialog, save))
        assert WIN.settings.filename_template == 'custom:author,title'
        assert panel.name_example.text() == '小林_今天过得好舒服.mp4'
        kit.step(button.click, (FilenameDialog, restore))
        assert WIN.settings.filename_template == initial
        assert panel.name_example.text() == filename_example(initial)
    finally:
        panel.close_panel()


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
            d._on_progress({**progress, 'stage': stage, 'wait': 5 if stage == 'sub' else 0, 'left': '大约还要 3 分钟'})
            assert ('大约还要 3 分钟' in d.status.text()) == (stage == 'sub'), d.status.text()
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
            asked = []                          # 要人机验证才停下的：自己做完就接着抓。别的原因停下的没有这个按钮
            with mock.patch.object(login_ui, 'verify', lambda _w, url, page, host: host is d and asked.append(page) or page == 'https://a/1'):
                for page in ('https://a/2', 'https://a/1'):
                    d._on_failed('抖音要求人机验证', page)
                    assert d.verify_btn.isVisibleTo(d)
                    kit.look(d, 'comment-verify')
                    d.verify_btn.click()
                assert asked == ['https://a/2', 'https://a/1'] and d.running and not d.verify_btn.isVisibleTo(d)
                kit.spin(lambda: d.done_info is not None, why='接着抓完')
                d._on_done(comment_ui.comments.Result({}, [], None, verify='https://a/2'))
                assert d.verify_btn.isVisibleTo(d)
                d._on_failed('没有网络')
                assert not d.verify_btn.isVisibleTo(d)
            saved = WIN.settings.extra
            assert saved['comments_dy']['sub_mode'] == 'all' and saved['comments_dy']['max_main'] == 200 != saved['comments']['max_main'], '抖音的选择单独记，不盖掉 B站的'
            took = []
            d.sub_n.setValue(1)
            for i in range(3):                  # 要楼中楼的要一层一层点开：预计的时间也要跟着长
                d.subm.setCurrentIndex(i)
                took.append(int(''.join(filter(str.isdigit, d.est.text())) or 1))
            assert took[0] > took[1] > took[2], took
            d.count = 9_000_000         # 要很久的按小时说，不写「大约 5000 分钟」
            d.main.setCurrentIndex(d.main.findData(0))
            assert '小时' in d.est.text() and '分钟' not in d.est.text(), d.est.text()
            d.count = 243000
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
    posts = {'session': 's', 'next': 0, 'total': 90, 'note': '抖音主页要求人机验证，已停止读取', 'verify': 'https://www.douyin.com/user/a'}

    def verify(d):                      # 主页读到一半要人机验证
        for done in (False, True):
            assert d.verify.isVisibleTo(d)
            kit.look(d, 'episodes-verify')
            with mock.patch.object(login_ui, 'verify', lambda _w, _u, page, host: (page, host) == (posts['verify'], d) and done):
                d.verify.click()
        assert not d.verify.isVisibleTo(d) and '验证做好了' in d.posts.text(), d.posts.text()
    col = lambda: kit.collection_info(sources=True, kind='抖音主页', source='douyin:a', posts=dict(posts))      # noqa: E731
    done = col()
    kit.step(lambda: WIN._choose_episodes(done), (episode_dialog.EpisodeDialog, verify))

    def again(d):                       # 关掉再从卡片上打开：不能又叫人点已经没有了的按钮
        assert '验证做好了' in d.posts.text() and '要求人机验证' not in d.posts.text() and not d.verify.isVisibleTo(d), d.posts.text()
    kit.step(lambda: WIN._choose_episodes(done), (episode_dialog.EpisodeDialog, again))
    d, seen = episode_dialog.EpisodeDialog(col(), (), WIN, verify=WIN.verify_for_url), []           # 验证到一半，把选集窗口关了：验证也跟着收
    d.show()
    kit.step(d.verify.click, (login_ui.VerifyDialog, lambda v: (seen.append(v), d.reject(), kit.spin(lambda: v._ended))))
    assert seen and d.col['posts']['verify'], '没做完，不能当成做完了'
    d.deleteLater()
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


@opens('login_ui.VerifyDialog')
def open_verify():
    """网站要人机验证：打开它的网页让人自己点。做完了网页自己转走，窗口收起来；没做完就点「完成」、就关掉的，要说清楚"""
    gate, page, opened, saved, alive = '验证码中间页', 'https://www.iesdouyin.com/share/video/812/', [], [], []

    def cookie(name, domain='.douyin.com', value='new'):
        return {'name': name, 'value': value, 'domain': domain, 'path': '/', 'expires': time.time() + 9999}
    mine = [cookie('ttwid')]

    def play(*seen, then=lambda d: None):
        """seen：窗口里依次看到什么标题，空的是用户把它关了，None 是浏览器还在、只是一时没有标题。then：接着做什么"""
        def go(d):
            kit.spin(lambda: d.done_btn.isEnabled(), why='浏览器打开了')
            for title in seen:
                kit.TITLES[:], alive[:] = [title] if title else [], [] if title == '' else [1]
                d._poll()
                kit.spin(lambda: not d._busy, why='看完窗口')
            then(d)
            kit.look(d, 'verify')
        return go

    def ask(url, *seen, then=lambda d: None, cookies=mine):
        kit.TITLES.clear()
        human_check._done.clear()
        got = []
        with mock.patch.object(browser, 'open_plain', lambda *a, **k: opened.append((a, k))), mock.patch.object(browser, 'read_cookies', lambda *_: cookies), \
                mock.patch.object(browser, 'plain_titles', lambda *_: (list(kit.TITLES), list(alive))), \
                mock.patch.object(site_login, 'save', lambda site, got, *_a: site_login.of_site(site, got) and (saved.append(site.key) or 1) or 0):
            kit.step(lambda: got.append(login_ui.verify(WIN, url)), (login_ui.VerifyDialog, play(*seen, then=then)))
        return got[0], human_check.verified('douyin.com')

    def early(d):
        d.done_btn.click()
        assert '还是验证那一页' in d.status.text() and kit.shown(d), '没做完就点了「完成」'

    def sure(d):                        # 网页的标题一直没变，其实做完了：再点一次就照用户说的
        early(d)
        d.done_btn.click()

    def away(d):                        # 主窗口缩到托盘里了：做完照样收起来、接着往下走，不能一直停在「正在收起窗口」
        WIN.hide()
        d.done_btn.click()
        kit.spin(lambda: d._ended, why='看不见的时候也收得起来')
        WIN.show()

    def still(d):                       # 只是一时读不到标题（网页正在转走）：不能当成用户关了窗口、当成做完了
        assert kit.shown(d) and not d._saving
        d.cancel_btn.click()
    gone = lambda d: kit.spin(lambda: not kit.shown(d), why='窗口关了')         # noqa: E731
    human_check.met(page)
    link = 'https://v.douyin.com/a/'
    assert ask(link, gate, gate, '标题 - 抖音', '标题 - 抖音') == (True, True), '做完了没有接着走'
    assert opened == [((page, 'Edge'), {'app': True, 'proxy': ''})], opened
    assert [c.value for c in human_check.cookies('douyin.com') if c.domain == '.iesdouyin.com'] == ['new']
    with mock.patch.object(core, 'verified', return_value=1) as got:
        ask(link, gate, '标题', '标题')
    assert got.call_args.args[::3] == ('douyin.com', page), '要记得是在哪个网页上做的'
    assert ask(link, '标题', then=away) == (True, True)
    assert ask(link, '正在加载', None, None, then=still) == (False, False) == ask(link, gate, *[None] * 5, then=gone)
    assert ask(link, '标题', then=lambda d: d.done_btn.click(), cookies=[]) == (False, False) and '没有读到' in WIN.toast._text, '网页没打开，不能当成做完了'
    assert ask(link, gate, '', then=lambda d: kit.spin(lambda: not kit.shown(d))) == (False, False), '没做完就关了，不能当成做完了'
    assert '验证还没有做完' in WIN.toast._text and ask(link, gate, then=lambda d: early(d) or d.cancel_btn.click()) == (False, False)
    assert ask(link, gate, then=sure) == (True, True)
    assert ask(link, '标题 - 抖音', then=lambda d: d.done_btn.click()) == (True, True), '没有弹出验证的，点「完成」就行'
    assert ask(link, '人机验证太难了 - 抖音', '') == (True, True), '作品的标题里也可能有这几个字'
    assert ask(link, gate, '标题', gate, '标题', then=lambda d: d.cancel_btn.click()) == (False, False), '闪一下的不算做完'
    assert not saved, '只放在内存里，不当成登录存下来'
    human_check._jar.clear()
    login = [*mine, {'name': 'sessionid', 'value': 'secret', 'domain': '.douyin.com', 'path': '/', 'expires': time.time() + 9999}]
    assert ask(link, '标题', '', cookies=login)[0] and saved == ['douyin.com'], '在那个窗口里登录了的，照登录存下来'
    assert 'sessionid' not in {c.name for c in human_check.cookies()}
    saved.clear()                       # 没有专门解析器的网站：打开的就是那个链接，做完了和登录一样存下来
    other, passed = 'https://abc.com/v/1', ('Just a moment...', 'abc', 'abc')
    assert ask(other, *passed, cookies=[cookie('cf_clearance', '.abc.com')]) == (True, False)
    assert (opened[-1][0][0], saved) == (other, ['abc.com'])
    assert not ask(other, 'abc.com', then=lambda d: d.done_btn.click())[0] and ask(other, *passed)[0], '没打开的不算；看着做完了、只是没给 Cookie 的算'
    assert ask('https://vimeo.com/1', *passed, cookies=[cookie('cf_clearance', '.vimeo.com')])[0] and saved == ['abc.com'], '要登录的网站：没登录的不能盖掉存着的登录'
    for proxy, ours, words in (('socks5h://127.0.0.1:1', 'socks5://127.0.0.1:1', False), ('http://me:secret@127.0.0.1:1', '', True)):
        with mock.patch.object(WIN.settings, 'proxy', proxy):       # 抖音、快手是软件自己去要的：走软件里填的代理。别的网站由后台的浏览器去找，它不走，验证的时候也不走
            for url, want, said in ((link, ours, words), (other, '', False)):
                def look(d):
                    assert ('账号密码' in d.text.text()) == said, d.text.text()
                    d.cancel_btn.click()
                ask(url, then=look)
                assert opened[-1][1]['proxy'] == want, (proxy, url)
    site, events, began, hold = site_login.get('douyin.com'), [], [], threading.Event()

    def slow(*_a, **_k):
        began.append(1)
        hold.wait(10)
        events.append('开')

    def start():
        d = login_ui.VerifyDialog(WIN.central, site, WIN.settings, page)
        d.open()
        return d
    with mock.patch.object(browser, 'open_plain', slow), mock.patch.object(browser, 'close_plain', lambda *_a: events.append('关')):
        d = start()                     # 浏览器还没打开就点了取消：等它打开了再关，不能留一个没人管的窗口
        kit.spin(lambda: began, why='正在打开浏览器')
        d.cancel_btn.click()
        time.sleep(.05)
        hold.set()
        kit.settle()
        assert events == ['开', '关'], events
        with login_ui._turn:            # 前面那个还没收拾完，还没轮到打开：就不打开了
            d = start()
            d.cancel_btn.click()
        kit.settle()
        assert events == ['开', '关'], events
        a, b = start(), start()         # 取消了马上又点一次：前一次收尾的时候，不能把后一次刚打开的关掉
        kit.settle()
        a.cancel_btn.click()
        kit.settle()
        assert events == ['开', '关', '开', '开'], events
        b.cancel_btn.click()
        kit.settle()
        assert events == ['开', '关', '开', '开', '关'], events
    with mock.patch.object(browser, 'open_plain', side_effect=browser.BrowserError('没有启动成功')):
        def failed(d):
            kit.spin(lambda: '没有启动成功' in d.status.text(), why='说出浏览器没有打开')
        kit.step(lambda: login_ui.verify(WIN, link), (login_ui.VerifyDialog, failed))
    with mock.patch.object(browser, 'available', lambda: False):
        kit.step(lambda: login_ui.verify(WIN, link), ui.Dialog)
    assert not login_ui.verify(WIN, 'magnet:?xt=1')
    for x in (human_check._page, human_check._done, human_check._jar):
        x.clear()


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
        """五个页面各开一遍，再用「后退 / 前进」（快捷键、鼠标侧键）走回来"""
        kit.seed()
        self.assertEqual(list(WIN.pages), ['parse', 'tasks', 'favorites', 'history', 'log'])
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
            send.call_args.args[1](types.SimpleNamespace(added=0, total=2, waiting=set(), cached=0))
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
            send.call_args.args[1](types.SimpleNamespace(added=0, total=0))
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

        said = []

        def save_share(d):
            said.append(' '.join(x.text() for x in d.findChildren(QLabel)))
            h.add_parse('pan', 'new', '新解析', '测试', '', 'new')
            kit.agree(d)

        kit.step(WIN._clear_history, (ui.Dialog, save_share))
        kit.settle()
        self.assertIn('缓存', said[0])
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

    def test_parse_gap_slider(self):
        """「批量解析间隔」：最左边是自动，往右 1～20 秒，每一秒都停得住。点、拖、方向键都行；翻页时滚轮碰到它不会改"""
        self.addCleanup(WIN.settings.save)
        self.addCleanup(setattr, WIN.settings, 'parse_gap', WIN.settings.parse_gap)
        WIN.settings.parse_gap = 0
        WIN._open_settings('download')
        panel = WIN.settings_panel
        self.addCleanup(panel.close_panel)
        slider = panel.gap_slider

        def now(n):
            self.assertEqual((n, n, f'{n} 秒' if n else '自动'), (slider.value, WIN.settings.parse_gap, panel.gap_said.text()))
        now(0)
        for n in (*range(21), 3):
            QTest.mouseClick(slider, Qt.LeftButton, pos=QPoint(round(slider._x(n)), 14))
            now(n)
        for how, n in ((lambda: kit.drag(slider, 500), 20), (lambda: kit.drag(slider, -500), 0), (lambda: kit.drag(slider, 0), 10),
                       (lambda: kit.wheel(slider), 10), (lambda: QTest.keyClick(slider, Qt.Key_Right), 11), (lambda: QTest.keyClick(slider, Qt.Key_Left), 10),
                       (lambda: QTest.keyClick(slider, Qt.Key_End), 20), (lambda: QTest.keyClick(slider, Qt.Key_Up), 20),
                       (lambda: QTest.keyClick(slider, Qt.Key_Home), 0), (lambda: QTest.keyClick(slider, Qt.Key_Down), 0)):
            how()
            now(n)
        QTest.keyClick(slider, Qt.Key_7)            # 别的键不管
        now(0)
        slider.setFocus()
        kit.look(panel)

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

    def test_motion_video_files(self):
        """多选实况与普通照片。保留原件、冲突文件，出错只清理自己的半成品。"""
        WIN._plus_menu()
        index = kit.MENU.items.index('提取实况视频…')
        from app import motion_video

        folder = pathlib.Path(kit.SAVE, '实况导出')
        folder.mkdir()
        originals = {name: name.encode() for name in ('春天.MP.jpg', '春天.heic', '傍晚.livp', '普通.jpeg', '损坏.avif')}
        originals['春天.mp4'] = b'existing'
        for name, data in originals.items():
            (folder / name).write_bytes(data)
        calls = []

        def extract(source, output):
            name = os.path.basename(source)
            calls.append((name, threading.current_thread() is not threading.main_thread(), output.tell()))
            output.write(b'video ' + originals[name])
            if name == '普通.jpeg':
                raise ValueError('照片里没有实况视频')
            if name == '损坏.avif':
                raise OSError('无法读取照片')
            return 'mov' if name.endswith('.livp') else 'mp4'

        def export():
            kit.MENU.pick = index
            WIN._plus_menu()

        def result(d):
            self.assertIn('3 个', d.title.text())
            self.assertIn('2 个', d.title.text())
            report = d.findChild(kit.QPlainTextEdit).toPlainText()
            for text in (str(folder), '普通.jpeg', '照片里没有实况视频', '损坏.avif', '无法读取照片', '春天 (2).mp4', '傍晚.mov'):
                self.assertIn(text, report)
            next(b for b in kit.buttons(d) if b.text() == '打开保存目录').click()

        paths = [str(folder / name) for name in originals if name != '春天.mp4']
        with (mock.patch.object(kit.QFileDialog, 'getOpenFileNames', return_value=(paths, '')) as choose,
              mock.patch.object(kit.QFileDialog, 'getExistingDirectory', side_effect=['', str(folder)]),
              mock.patch.object(motion_video, 'extract', extract), mock.patch.object(WIN, 'open_dir') as opened):
            kit.step(export)           # 取消选目录，不要创建任何文件
            self.assertFalse(calls)
            kit.step(export, (ui.Dialog, result))
            opened.assert_called_once_with(str(folder))
            for ext in ('jpg', 'jpeg', 'heic', 'heif', 'avif', 'livp'):
                self.assertIn('*.' + ext, choose.call_args.args[3].lower())
        self.assertEqual(calls, [(os.path.basename(p), True, 0) for p in paths])
        expected = {**originals, '春天 (2).mp4': b'video ' + originals['春天.MP.jpg'],
                    '春天 (3).mp4': b'video ' + originals['春天.heic'], '傍晚.mov': b'video ' + originals['傍晚.livp']}
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, expected)

    def test_motion_static_photo(self):
        from app import motion_export

        folder = pathlib.Path(kit.SAVE, '静态照片')
        folder.mkdir()
        photo = folder / '普通照片.jpg'
        img = QImage(28, 24, QImage.Format_RGB32)
        img.fill(Qt.white)
        self.assertTrue(img.save(str(photo)))
        data = photo.read_bytes()

        def rejected(d):
            self.assertIn('未提取', d.title.text())
            self.assertIn('实况', d.findChild(kit.QPlainTextEdit).toPlainText())
            self.assertFalse(any(b.text() == '打开保存目录' for b in kit.buttons(d)))

        with (mock.patch.object(kit.QFileDialog, 'getOpenFileNames', return_value=([str(photo)], '')),
              mock.patch.object(kit.QFileDialog, 'getExistingDirectory', return_value=str(folder))):
            kit.step(lambda: motion_export.pick(WIN), (ui.Dialog, rejected))
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, {photo.name: data})

    def test_result_menus(self):
        def error(raw=''):
            row, = kit.parse('video')
            kit.fail(row, dead=bool(raw))
            row.error_raw = raw or row.error_raw
            return row
        for what, make in (('视频', lambda: kit.parse('video')[0]), ('图文', lambda: kit.parse('gallery')[0]),
                           ('直播', lambda: kit.parse('live')[0]), ('没解析成功', error), ('列表', kit.list_row),
                           ('会员网站的', lambda: error('ERROR: Unsupported URL')), ('抖音付费的', lambda: error('ERROR: [douyin:share] 1: ' + explain.PAID))):
            with self.subTest(what):
                def show():
                    kit.reset()
                    row = make()
                    if row.cover_url:
                        kit.spin(lambda: WIN.thumbs.has_raw(row.cover_url), why='封面下好')
                    WIN._result_menu(token_of(row), QPoint())
                names = kit.menu(show)
                if what in ('没解析成功', '会员网站的', '抖音付费的'):            # 会员网站的也有没加密的，照样能找；抖音付费的找得到，放不出来
                    self.assertEqual('从网页里找视频' in names, what != '抖音付费的')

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
        task.status = core.PAUSED                       # 每次都要核对目录、整本重写：先说清楚
        for view in (WIN.task_lines[task.id], WIN.task_views[task.id]):
            view.refresh()
            self.assertEqual('已暂停，继续时从头下', view.status.text())
        tag = 'TXT · 2 章（共 3 章）'
        # manager._download_novel 下完以后换的就是这三样
        info = core.novel_saved(book.info, [2])
        book.info, book.options = info, core.build_options(info)
        task.option = book.options[0]
        task.filepath, task.status = os.path.join(kit.SAVE, '山中游记.txt'), core.DONE
        pathlib.Path(task.filepath).write_text('正文', encoding='utf-8')
        with mock.patch.object(WIN, '_history_of', return_value=[dict(quality=tag, exists=True, ts=time.time(), filepath=task.filepath)]):
            WIN._on_task_updated(task)
            kit.spin(lambda: row.combo.currentText() == '能看的 2 章 TXT', why='卡片跟着改')
            kit.spin()
            WIN._kept_io.submit(int).result()
            self.assertEqual(core.build_options(WIN._kept.one(row.sid)[1]['info'])[0].tag, tag)     # 存着的也跟着改，重开以后和记录对得上
            kit.spin(lambda: bool(row.hist), why='查到刚下的这一份')
            for view in (WIN.task_lines[task.id], WIN.task_views[task.id]):
                view.refresh()
                self.assertEqual(tag, view.tag._full)
            WIN._remove_task(task)
            WIN._download_all()
            kit.settle()
        self.assertFalse(WIN.manager.tasks)

    def test_pixiv_novel_stays_epub_while_read_again(self):
        """自己选了 EPUB 的小说正在重新解析，这时候换「清晰度」预设：读完了还是 EPUB。小说存成什么和它没有关系"""
        self.addCleanup(WIN._set_preset, WIN.settings.preset)
        book = self._pixiv_book(3)
        token = WIN._new_row(book.url)
        WIN._on_parsed(token, book)
        kit.parsed()
        row = WIN.rows[token]
        row.combo.setCurrentIndex(1)
        row.combo.activated.emit(1)
        for n, key in enumerate(('best', '720', 'mp3', 'best'), 4):
            with self.subTest(key), self.held_back() as calls:
                WIN._look_again(token)
                WIN._set_preset(key)
                calls[0].ok(self._pixiv_book(n))
                kit.parsed()
                self.assertEqual(row.combo.currentData().tag, f'EPUB · {n} 章')

    def test_pixiv_novel_can_be_saved_as_epub(self):
        """卡片上能选 TXT 还是带插图的 EPUB，设置里能定默认用哪个；两种可以都下，章数变了以后选着的不变"""
        book = self._pixiv_book(3)
        token = WIN._new_row(book.url)
        WIN._on_parsed(token, book)
        kit.parsed()
        row = WIN.rows[token]
        self.assertEqual(['整本 TXT', '整本 EPUB（带插图）'], [row.combo.itemText(i) for i in range(row.combo.count())])
        self.assertTrue(WIN._download_row(token))
        for on, tag in ((True, 'EPUB · 3 章'), (False, 'TXT · 3 章'), (True, 'EPUB · 3 章')):
            WIN.settings.novel_epub = on
            WIN.setting_changed('novel_epub')
            self.assertEqual(tag, row.combo.currentData().tag)
        self.addCleanup(setattr, WIN.settings, 'novel_epub', False)
        self.assertTrue(WIN._download_row(token))
        self.assertFalse(WIN._download_row(token, quiet=True), '同一种的已经在下了')
        first, second = WIN.manager.tasks
        self.assertEqual(['txt', 'epub'], [first.option.format, second.option.format])
        with mock.patch.object(WIN, '_render_result') as render:
            WIN._on_task_updated(first)             # 章数没有变的，卡片不用重画
            render.assert_not_called()
        info = core.novel_saved(book.info, [2])
        book.info, book.options = info, core.build_options(info)
        first.option = book.options[0]
        WIN._on_task_updated(first)
        self.assertEqual('EPUB · 2 章（共 3 章）', row.combo.currentData().tag)
        WIN.settings.novel_epub = False
        WIN.setting_changed('novel_epub')
        self.assertEqual('TXT · 2 章（共 3 章）', row.combo.currentData().tag)
        row.combo.setCurrentIndex(1)            # 自己在卡片上换成 EPUB：和视频的清晰度预设没有关系，再粘贴一次同一个链接也不变
        row.combo.activated.emit(1)
        with mock.patch.object(WIN.settings, 'preset', WIN.settings.preset):
            for preset in ('1080', 'audio', 'mp3', 'best'):
                WIN._set_preset(preset)
                self.assertEqual((2, 'EPUB · 2 章（共 3 章）'), (row.combo.count(), row.combo.currentData().tag), preset)
        WIN._update_preset_btn()
        with mock.patch.object(WIN.parser, 'submit'):
            WIN._submit_urls([book.url])
        WIN._on_parsed(token, self._pixiv_book(4))
        kit.parsed()
        self.assertEqual('EPUB · 4 章', row.combo.currentData().tag)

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
        found, said = threading.Event(), []
        with (mock.patch.object(WIN, '_history_of', side_effect=lambda _v: [record] * found.wait(10)), mock.patch.object(WIN, '_batch_done', 1),
              mock.patch.object(WIN, 'notify', side_effect=lambda text, *_a, **_k: said.append(text))):
            token = WIN._new_row(book.url)
            row = WIN.rows[token]
            row.auto_download = True
            WIN._on_parsed(token, book)
            kit.spin(lambda: not row.pending_render and not WIN._res_label_timer.isActive(), why='画出来')
            self.assertEqual([], said, '还在查这一本下没下过，不能算都下完了')
            found.set()
            kit.spin(lambda: not row.auto_download, why='已有整本时跳过本次下载')
        self.assertFalse(WIN.manager.tasks)
        self.assertEqual(['全部下载完成，共 1 个'], said)
        self.assertEqual([record], row.hist)
        with mock.patch.object(WIN, '_history_of', return_value=[dict(record, exists=False)]):
            WIN._download_all()
            kit.spin(lambda: bool(WIN.manager.tasks), why='移走文件后再点全部下载')
        self.assertEqual(1, len(WIN.manager.tasks))

    def test_pixiv_waits_while_another_is_downloading(self):
        """小说的 TXT 下过、文件被移走了，点「全部下载」正在核对，这时候同一张卡片的 EPUB 来了进度：照样等核对完，把 TXT 补上。原来照旧的记录当成下过了，不补"""
        book = self._pixiv_book(6)
        token = WIN._new_row(book.url)
        WIN._on_parsed(token, book)
        kit.parsed()
        row = WIN.rows[token]
        record = dict(quality=row.combo.currentData().tag, exists=True, ts=time.time(), filepath='book.txt')
        row.hist = [record]
        epub = core.DownloadTask(row.video, next(o for o in row.video.options if o.format == 'epub'), WIN.settings.download_dir)
        WIN.task_row[epub.id] = token
        WIN.manager.add(epub)
        found = threading.Event()
        with mock.patch.object(WIN, '_history_of', side_effect=lambda _v: [dict(record, exists=False)] * found.wait(10)):
            WIN._download_all()
            WIN._on_task_updated(epub)
            self.assertTrue(row.auto_download)
            found.set()
            kit.spin(lambda: not row.auto_download, why='核对完')
        self.assertEqual([t.option.format for t in WIN.manager.tasks], ['epub', 'txt'])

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
            WIN._on_parse_status(token_of(row), '正在重试')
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

    def test_quality_preference_on_single_card(self):
        """未指定、最高、指定上限三种情况，逐个核对真实下拉框选中的版本。"""
        row, = kit.parse('douyin')
        row.video.options = [
            core.QualityOption('原画 1080p', '1080p', 'raw', 'video', 1080, 377200000, original=True),
            core.QualityOption('1080p', '1080p', 'ordinary', 'video', 1080, 44700000)]
        WIN._render_result(row)
        for preset in (None, 'best', 1080, 2160):
            with mock.patch.object(WIN, '_preset_value', return_value=preset):
                for save, want in ((True, 'ordinary'), (False, 'raw')):
                    with self.subTest(preset=preset, save=save), mock.patch.object(WIN.settings, 'save_data', save):
                        WIN._apply_preset(row)
                        self.assertEqual(row.combo.currentData().format, want)

    def test_quality_preference_and_batch(self):
        """先预览再确认，只有这批视频变化。取消、单选、改默认和窗口打开时又进了新结果。"""
        self.addCleanup(WIN._set_preset, WIN.settings.preset)
        WIN._set_preset('1080')
        a, b, sound, gallery = kit.parse('douyin', 'page', 'video', 'gallery')

        def quality(fid, res, size, original=False):
            return core.QualityOption(fid, fid, fid, 'video', res, size, original=original)

        a.video.options = [quality('raw', 1080, 243000000, True), quality('ordinary', 1080, 40000000)]
        b.video.options = [quality('4k', 2160, 600000000), quality('hd', 1080, 220000000, True), quality('low', 720, 0)]
        for r in (a, b):
            WIN._render_result(r)
        ai = next(i for i in range(sound.combo.count()) if sound.combo.itemData(i).kind == 'audio')
        sound.combo.setCurrentIndex(ai)
        sound.combo.activated.emit(ai)
        WIN._do_update_res_label()
        self.assertTrue(WIN.batch_quality_btn.isVisible())
        initial = sound.picked, gallery.combo.currentData().selection, len(WIN.manager.tasks)

        def verify(first, second):
            self.assertEqual([first, second], [r.combo.currentData().format for r in (a, b)])
            self.assertEqual(initial, (sound.picked, gallery.combo.currentData().selection, len(WIN.manager.tasks)))
            self.assertEqual('audio', sound.combo.currentData().kind)
            self.assertEqual('1080', WIN.settings.preset)

        def choose(d, accept=False):
            cap, preference = d.findChildren(QComboBox)
            self.assertEqual(1080, cap.currentData())
            self.assertFalse(preference.currentData())

            def check_layout():
                kit.spin()
                for lab in d.findChildren(QLabel):
                    if lab.isVisible() and lab.wordWrap():
                        need = lab.heightForWidth(lab.width())
                        self.assertGreaterEqual(lab.height(), need, ('批量画质说明被截断', lab.text(), lab.width()))

            preference.setCurrentIndex(1)
            check_layout()

            def text():
                return ' '.join(x.text() for x in d.findChildren(QLabel))
            self.assertIn('只有原画也不降档', text())
            self.assertIn('1080p', text())
            self.assertIn('原画 1 个', text())
            self.assertIn('普通 1 个', text())
            self.assertNotIn('720p', text())
            self.assertNotIn('2160p', text())
            cap.setCurrentIndex(cap.findData(360))
            check_layout()
            self.assertIn('2 个超过上限', text())
            self.assertIn('1 个大小未知', text())
            cap.setCurrentIndex(cap.findData(1080))
            check_layout()
            verify('raw', 'hd')
            if accept:
                kit.agree(d)

        with mock.patch.object(WIN.settings, 'save_data', False):
            WIN._repicked.clear()
            verify('raw', 'hd')
            kit.step(WIN.batch_quality_btn.click, (ui.Dialog, choose))
            verify('raw', 'hd')
            kit.step(WIN.batch_quality_btn.click, (ui.Dialog, lambda d: choose(d, True)))
            verify('ordinary', 'hd')
            self.assertFalse(WIN.settings.save_data)
            self.assertEqual(('ordinary', 'hd'), (a.picked, b.picked))
            WIN._render_result(a)
            verify('ordinary', 'hd')
            a.combo.setCurrentIndex(0)
            a.combo.activated.emit(0)
            verify('raw', 'hd')
            WIN.settings.save_data = True
            WIN.setting_changed('save_data')
            verify('ordinary', 'hd')
            self.assertIsNone(WIN._mine({'picked': 'raw'}, a.video))
            self.assertEqual(sound.picked, WIN._mine({'picked': sound.picked}, sound.video))
            WIN.settings.save_data = False
            WIN.setting_changed('save_data')
            verify('raw', 'hd')

            def stale(d):
                choose(d)
                WIN._render_result(b)
                kit.agree(d)
            kit.step(WIN.batch_quality_btn.click, (ui.Dialog, stale))
            verify('raw', 'hd')

    def test_copy_failed_and_detail_link(self):
        """复制的是完整网址。失败标题短按无动作，详情短按打开，长按松手不能再打开。"""
        hints = QGuiApplication.styleHints()
        self.addCleanup(hints.setMousePressAndHoldInterval, hints.mousePressAndHoldInterval())
        hints.setMousePressAndHoldInterval(80)
        clip = QGuiApplication.clipboard()
        url = 'https://example.invalid/note?' + 'a' * 240 + '&lang=中文#photo'
        row, = kit.parse('video')
        row.title, row.url = '保留列表标题', url
        kit.fail(row)
        kit.spin()
        title = row.card.body.findChild(QLabel, 'cardTitleDim')
        clip.setText('不动')
        QTest.mouseClick(title, Qt.LeftButton)
        self.assertEqual(clip.text(), '不动')
        next(b for b in kit.buttons(row.card) if b.text() == '复制链接').click()
        self.assertEqual(clip.text(), url)
        clip.setText('不动')
        QTest.mousePress(title, Qt.LeftButton)
        QTest.qWait(130)
        QTest.mouseRelease(title, Qt.LeftButton)
        self.assertEqual(clip.text(), url)
        self.assertFalse(kit.OPENED)
        value = library_ui._Value(url, True)
        self.addCleanup(value.close)
        value.resize(440, 140)
        value.show()
        kit.spin()
        pos = QPoint(7, value.height() // 2)
        QTest.mouseClick(value, Qt.LeftButton, pos=pos)
        self.assertEqual(len(kit.OPENED), 1)
        clip.setText('不动')
        QTest.mousePress(value, Qt.LeftButton, pos=pos)
        QTest.qWait(660)                 # 复制后不马上松手，松手时也不能再打开
        QTest.mouseRelease(value, Qt.LeftButton, pos=pos)
        self.assertEqual((clip.text(), len(kit.OPENED)), (url, 1))
        clip.setText('不动')
        QTest.mousePress(value, Qt.LeftButton, pos=pos)
        QTest.mouseMove(value, pos + QPoint(90, 0))
        QTest.qWait(130)
        QTest.mouseRelease(value, Qt.LeftButton, pos=pos + QPoint(90, 0))
        self.assertEqual((clip.text(), len(kit.OPENED)), ('不动', 1))
        QTest.mouseClick(value, Qt.LeftButton, pos=pos)
        self.assertEqual(len(kit.OPENED), 2)

    def test_touch_hold_detail_link(self):
        hints = QGuiApplication.styleHints()
        self.addCleanup(hints.setMousePressAndHoldInterval, hints.mousePressAndHoldInterval())
        hints.setMousePressAndHoldInterval(80)
        clip = QGuiApplication.clipboard()
        clip.setText('原有文字')
        url = 'https://example.invalid/note?k=123&x=456'
        label = library_ui._Value(url, True)
        self.addCleanup(label.close)
        label.resize(360, 50)
        label.show()
        kit.spin()
        device = QTest.createTouchDevice()
        pos = QPoint(8, 25)
        QTest.touchEvent(label, device).press(1, pos, label).commit()
        QTest.qWait(130)
        QTest.touchEvent(label, device).release(1, pos, label).commit()
        kit.spin()
        self.assertEqual((clip.text(), kit.OPENED), (url, []))
        clip.setText('原有文字')
        QTest.touchEvent(label, device).press(1, pos, label).commit()
        QTest.touchEvent(label, device).move(1, QPoint(68, 25), label).commit()
        QTest.qWait(130)
        QTest.touchEvent(label, device).release(1, QPoint(68, 25), label).commit()
        kit.spin()
        self.assertEqual((clip.text(), kit.OPENED), ('原有文字', []))
        QTest.touchEvent(label, device).press(1, pos, label).commit()
        QTest.touchEvent(label, device).release(1, pos, label).commit()
        kit.spin()
        self.assertEqual((clip.text(), len(kit.OPENED)), ('原有文字', 1))
        label.close()
        row, = kit.parse('video')
        kit.fail(row)
        kit.spin()
        title = row.card.body.findChild(QLabel, 'cardTitleDim')
        pos = title.rect().center()
        QTest.touchEvent(title, device).press(1, pos, title).commit()
        QTest.qWait(130)
        QTest.touchEvent(title, device).release(1, pos, title).commit()
        kit.spin()
        self.assertEqual(clip.text(), row.url)

    def test_failed_cards(self):
        with mock.patch.object(gui.MainWindow, '_update_core_and_retry', lambda self: None):            # 真的会去跑 pip
            for act in ('', explain.PROXY, explain.LOGIN, explain.AGAIN, explain.MAYBE, explain.VERIFY):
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

    def test_verified(self):
        """自己做完了人机验证：停在这个网站的验证上的卡片都接着来，别的不动。没做的一张都不动"""
        human_check.met('https://www.iesdouyin.com/share/video/1/')
        asked = []
        for done in (False, True):
            kit.reset()
            *rows, unseen = kit.parse('video', 'page', 'douyin', 'unseen')
            for row, site, act in zip(rows, ('douyin.com', 'kuaishou.com', 'douyin.com'), (explain.VERIFY, explain.VERIFY, explain.LOGIN)):
                kit.fail(row, act, site=site)
            runs = [r.run for r in (*rows, unseen)]
            with mock.patch.object(login_ui, 'verify', lambda _w, url, page, _h: asked.append((url, page)) or done):
                next(b for b in kit.buttons(unseen.card) if b.text() == '去验证').click()
            kit.parsed()
            self.assertEqual([r.run - n for r, n in zip((*rows, unseen), runs)], [1, 0, 0, 1] if done else [0] * 4)
            self.assertEqual([r.state for r in rows], ['ok' if done else 'error', 'error', 'error'])
        self.assertEqual(asked, [('https://www.douyin.com/video/813', 'https://www.iesdouyin.com/share/video/813/')] * 2)      # 拦住这一张的那个网页
        human_check._page.clear()

    def test_second_look_needs_a_person(self):
        """第一次是没来得及查，「再查一次」才碰到人机验证：原来的结果留着，旁边换成「去验证」；别处做完了，也跟着再查"""
        page, slow = 'https://www.iesdouyin.com/share/video/813/', kit.fresh_info('unseen')
        slow['formats'][1].update(vd_unconfirmed='timeout', vd_gate='')
        shown = lambda: [b.text() for b in kit.buttons(row.card) if b.text() in ('去验证', '再查一次')]       # noqa: E731

        def ask():
            WIN._look_again(row.token)
            kit.parsed()
        why = explain.Why('抖音要求人机验证', '怎么办', explain.VERIFY, 'douyin.com', page)
        for bad in (True, False):
            kit.reset()
            with mock.patch.dict(kit.INFOS, unseen=slow):
                row, = kit.parse('unseen')
                before = row.video
                self.assertEqual((shown(), WIN._at_gate(row, 'douyin.com')), (['再查一次'], False))
                if bad:                 # 分享页就要验证
                    del kit.INFOS['unseen']
                    with mock.patch.object(explain, 'explain', lambda *_a, **_k: why), kit.expect('解析失败'):
                        ask()
                else:                   # 只给了低一点的，更高的要验证
                    kit.INFOS['unseen'] = {**slow, 'formats': [{**kit._format(720), 'vd_unconfirmed': 'verify', 'vd_gate': page}]}
                    ask()
            self.assertEqual((row.state, row.video is before, row.combo.currentData().res), ('ok', True, 1080))
            self.assertEqual((shown(), WIN._at_gate(row, 'douyin.com'), core.gate(row.video.info)), (['去验证', '再查一次'], True, page))
            WIN._sync_kept()                # 存着的那一份也要跟着改：重开以后还有「去验证」
            WIN._kept_io.submit(int).result()
            self.assertEqual(core.gate(WIN._kept.one(row.sid)[1]['info']), page)
            with mock.patch.dict(kit.INFOS, unseen={**slow, 'formats': [{**kit._format(720), 'vd_unconfirmed': 'timeout', 'vd_gate': ''}]}):
                ask()                       # 做完了验证再查，这次只是一时没拿到：不再叫人去验证，存着的那一份也是
            self.assertEqual((row.video is before, shown(), WIN._at_gate(row, 'douyin.com')), (True, ['再查一次'], False))
            WIN._sync_kept()
            WIN._kept_io.submit(int).result()
            self.assertEqual(core.unseen(WIN._kept.one(row.sid)[1]['info']), 'timeout')

    def test_collection_needs_a_person(self):
        """抖音的视频点「选集」才去读整个合集，这时候要人机验证：给「去验证」，做完接着读。读的时候卡片移除了、又重新解析了，迟到的不再弹出来"""
        lazy = 'https://www.iesdouyin.com/share/mix/detail/7/'
        col, said, held, asked = kit.collection_info(entries=None, lazy=lazy, no=2, episodes=8, current=-1), ['抖音要求人机验证（这个网络解析得太频繁了）'], [], []

        def load(col, _flat):
            for e in held:
                e.wait(10)
            if said:
                raise RuntimeError(said[0])
            col.update(entries=kit.collection_info()['entries'])
            return col
        with mock.patch.dict(kit.INFOS, douyin={**kit.INFOS['douyin'], 'collection': col}), mock.patch.object(collection, 'load_lazy', load):
            row, = kit.parse('douyin')
            WIN._open_collection(row.token)
            kit.settle()
            self.assertTrue(WIN.notice.isVisible())
            self.assertIn('抖音要求人机验证', WIN.notice.label.text())
            self.assertEqual((WIN.notice.btn.text(), row.state), ('去验证', 'ok'))
            for done in (False, True):
                with mock.patch.object(login_ui, 'verify', lambda _w, url, page, _h: asked.append((url, page)) or done):
                    said[done:] = []
                    kit.step(WIN.notice.btn.click, *[episode_dialog.EpisodeDialog] * done)
                    kit.settle()
                self.assertFalse(WIN.notice.isVisible())
                WIN.notice.show()
            self.assertEqual(([u for u, _ in asked], len(row.video.collection['entries'])), ([lazy] * 2, 8))
            for again in (False, True):
                kit.reset()
                row, = kit.parse('douyin')
                held[:] = [threading.Event()]
                with mock.patch.object(WIN, '_choose_episodes') as choose, mock.patch.object(WIN, 'notify') as notify:
                    WIN._open_collection(row.token)
                    notify.reset_mock()
                    go, held[:] = held[0], []
                    if again:
                        WIN._look_again(row.token)
                        kit.parsed()
                    else:
                        WIN._remove_result(row.token)
                    go.set()
                    kit.settle()
                self.assertEqual((choose.call_count, notify.call_count), (0, 0), again)

    def test_verified_download(self):
        """下到一半要人机验证才失败的：任务上有「去验证」，做完了一起接着下。别的原因失败的、别的网站的不动"""
        kit.reset()
        said, tasks = '抖音要求人机验证（这个网络解析得太频繁了）：过一个小时左右，或者换一个网络再试', []
        for i, (error, url) in enumerate(((said, 'https://www.douyin.com/video/1'), (said, 'https://v.douyin.com/a/'), ('没有网络', 'https://www.douyin.com/video/2'),
                                          (said.replace('抖音', '快手'), 'https://v.kuaishou.com/a'))):
            t = kit.download(core.FAILED, f'v{i}', error=error)
            t.video.url = url
            tasks.append(t)
        WIN._go('tasks')
        kit.spin(least=4)
        views = [WIN.task_views[t.id] for t in tasks]
        for v in views:
            v.refresh(force=True)
        kit.look(WIN, 'tasks-verify')
        self.assertEqual([v.verify.isVisibleTo(v) for v in views], [True, True, False, True])
        self.assertEqual(['点「去验证」' in v.status.text() for v in views], [True, True, False, True])
        resumed = []
        with mock.patch.object(WIN.manager, 'resume', resumed.append):
            for done in (False, True):
                with mock.patch.object(login_ui, 'verify', lambda _w, url, *_a: url == 'https://v.douyin.com/a/' and done):
                    views[1].verify.click()
        self.assertEqual(resumed, tasks[:2])

    def test_second_look_keeps_smooth(self):
        """「再查一次」给的一样高，可是原来有的 60 帧、HDR 那两行没了：留着原来的，说一声。多了 60 帧的照新的"""
        def info(*rows):
            formats = [{**kit._format(1080), 'format_id': f'{fps}{dr}', 'fps': fps, 'dynamic_range': dr, 'vd_unconfirmed': 'timeout', 'vd_gate': ''} for fps, dr in rows]
            return {**kit.fresh_info('unseen'), 'formats': formats}
        plain, rich = [(30, 'SDR')], [(30, 'SDR'), (60, 'SDR'), (30, 'HDR10')]
        for first, then, kept in ((rich, plain, True), (plain, rich, False), (plain, [(60, 'SDR')], False)):
            kit.reset()
            with mock.patch.dict(kit.INFOS, unseen=info(*first)), mock.patch.object(WIN, 'notify') as notify:
                row, = kit.parse('unseen')
                before = row.video
                kit.INFOS['unseen'] = info(*then)
                WIN._look_again(row.token)
                kit.parsed()
            self.assertEqual((row.video is before, any('原来的结果留着' in str(c) for c in notify.call_args_list)), (kept, kept), (first, then))
            self.assertEqual(row.combo.currentData().tag, '1080p60')

    def test_hdr_off_while_looking_again(self):
        """正在「再查一次」，关掉了「显示 HDR / 杜比视界版本」：原来的那一份也重新列。不能因为少了 HDR 那一行，就把这次的丢掉；没查成、用回原来的，也不再列着它"""
        def info(*kinds):
            return {**kit.fresh_info('unseen'), 'formats': [{**kit._format(1080), 'format_id': dr, 'dynamic_range': dr, 'vd_unconfirmed': 'timeout', 'vd_gate': ''} for dr in kinds]}
        for good in (True, False):
            kit.reset()
            with mock.patch.dict(kit.INFOS, unseen=info('SDR', 'HDR10')):
                row, = kit.parse('unseen')
            before, new = row.video, info('SDR', 'HDR10')
            tags = lambda video: [o.tag for o in video.options if o.kind == 'video']            # noqa: E731
            self.assertEqual(tags(before), ['1080pHDR', '1080p'])
            with self.held_back() as calls, mock.patch.object(WIN.settings, 'show_hdr', False):
                WIN._look_again(row.token)
                WIN.setting_changed('show_hdr')
                if good:
                    calls[0].ok(dataclasses.replace(before, info=new, options=core.build_options(new, hdr=False)))
                else:
                    with kit.expect('解析失败'):
                        calls[0].bad(explain.Why('连不上抖音'))
                self.assertEqual((row.state, row.video is before, tags(row.video)), ('ok', not good, ['1080p']))
            WIN.setting_changed('show_hdr')
        kit.reset()                 # 只有 HDR 的：没有别的可以列，照旧写着 HDR。原来多出一行「默认」，点了下的还是 HDR
        with mock.patch.dict(kit.INFOS, unseen=info('HDR10')):
            row, = kit.parse('unseen')
        with self.held_back() as calls, mock.patch.object(WIN.settings, 'show_hdr', False), kit.expect('解析失败'):
            WIN._look_again(row.token)
            WIN.setting_changed('show_hdr')
            calls[0].bad(explain.Why('连不上抖音'))
            self.assertEqual((row.state, tags(row.video)), ('ok', ['1080pHDR']))
        WIN.setting_changed('show_hdr')

    def test_hdr_off_keeps_the_picture(self):
        """只有 HDR、声音单独放的，关掉「显示 HDR / 杜比视界版本」：原来只剩下声音那几行，点「全部下载」下到的是一个 m4a，什么也没说"""
        sound = {'format_id': 'a', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'ext': 'm4a', 'abr': 128, 'url': 'https://a/a', 'protocol': 'https'}
        with mock.patch.dict(kit.INFOS, page={**kit.fresh_info('page'), 'formats': [{**kit._format(1080), 'acodec': 'none', 'dynamic_range': 'HDR10'}, sound]}):
            row, = kit.parse('page')
        self.assertEqual(row.combo.currentData().tag, '1080pHDR')
        for on in (False, True):
            with mock.patch.object(WIN.settings, 'show_hdr', on):
                WIN.setting_changed('show_hdr')
                self.assertEqual(row.combo.currentData().tag, '1080pHDR')

    def test_found_while_downloading(self):
        """写着「原画未确认」的，点了下载，地址过期、重新解析，这次查到了更高的，或者查全了、抖音就给到这档：卡片跟着变。
        原来不变：做完「去验证」也不再查，「再查一次」没成时原来好好的结果就没了，再查一次给得少的反而换上了"""
        asks = lambda: [b.text() for b in row.card.body.findChildren(QPushButton) if b.text() in ('去验证', '再查一次')]        # noqa: E731
        sharp = lambda formats, **kw: [dict(f, quality=f['height'], **kw) for f in formats]          # noqa: E731
        less = {**kit.fresh_info('unseen'), 'formats': sharp(kit.fresh_info('unseen')['formats'])}
        more = {**less, 'formats': sharp([*kit.fresh_info('douyin')['formats'][2:], kit._format(2160)], url='https://a/new')}
        sure = {**less, 'formats': [{**f, 'vd_unconfirmed': f.get('vd_unconfirmed') and True, 'vd_all_there_is': bool(f.get('vd_unconfirmed')), 'vd_gate': ''} for f in less['formats']]}
        for new, picked, look in ((less, False, ''), (more, False, ''), (more, True, ''), (more, False, 'bad'), (more, False, 'less'), (sure, False, ''), (sure, True, '')):
            kit.reset()
            with mock.patch.dict(kit.INFOS, unseen=json.loads(json.dumps(less))):
                row, = kit.parse('unseen')
            if picked:
                row.combo.activated.emit(row.combo.currentIndex())
            self.assertTrue(WIN._download_row(row.token))
            task, = WIN.manager.tasks
            body, found, told = row.card.body, new is more, new is sure
            with self.subTest(found=found, told=told, picked=picked, look=look), self.held_back() as calls:
                if look:                    # 正在「再查一次」的时候
                    WIN._look_again(row.token)
                with mock.patch.object(core, 'extract', return_value=json.loads(json.dumps(new))):
                    WIN.manager._reparse(task, task.video.info, core._Logger())
                WIN._on_task_updated(task)
                if look == 'bad':
                    with kit.expect('解析失败'):
                        calls[0].bad(explain.Why('连不上抖音'))
                elif look:
                    calls[0].ok(core.Parser._make(row.url, json.loads(json.dumps(less)), WIN.settings))
                kit.spin(lambda: row.state == 'ok', why='用回原来的')
                self.assertEqual(([o.res for o in row.video.options if o.kind == 'video'], asks(), len(WIN._unseen_cards())),
                                 ([2160, 1080, 720], [], 0) if found else ([1080, 720], *(([], 0) if told else (['去验证', '再查一次'], 1))))
                self.assertEqual([x in row.combo.itemText(0) for x in ('抖音只给到这档', '原画未确认')], [told, not (told or found)])
                self.assertEqual(row.combo.currentData().res, 2160 if found and not picked else 1080)      # 自己选过的不变
                self.assertEqual(row.card.body is body, not (found or told))          # 没有变化的不重画
                kit.spin()
                WIN._kept_io.submit(int).result()
                self.assertEqual(len(WIN._kept.one(row.sid)[1]['info']['formats']), 3 if found else 2)      # 存着的也跟着变

    def test_reason_changed_while_downloading(self):
        """下载时重新解析，清晰度一样，只有「为什么没查到更高的」变了：那句话、「去验证」跟着变。原来不变，这时点「再查一次」又没连上，好好的结果变成了「解析失败」"""
        info, asks = kit.fresh_info('unseen'), lambda: [b.text() for b in row.card.body.findChildren(QPushButton) if b.text() in ('去验证', '再查一次')]        # noqa: E731

        def said(why, page='', **kw):
            return {**info, 'formats': [{**f, 'quality': f['height'], **({'vd_unconfirmed': why, 'vd_gate': page, **kw} if f['height'] == 1080 else {})} for f in info['formats']]}
        gate = ('verify', 'https://www.douyin.com/video/814')
        for was, now, buttons in ((gate, ('timeout',), ['再查一次']), (('timeout',), gate, ['去验证', '再查一次']), (gate, None, [])):
            kit.reset()
            with mock.patch.dict(kit.INFOS, unseen=said(*was)):
                row, = kit.parse('unseen')
            self.assertTrue(WIN._download_row(row.token))
            task, = WIN.manager.tasks
            old = next(b for b in row.card.body.findChildren(QPushButton) if b.text() == '再查一次')
            with self.subTest(was=was, now=now), self.held_back() as calls:
                with mock.patch.object(core, 'extract', return_value=said(*now) if now else said(True, vd_all_there_is=True)):
                    WIN.manager._reparse(task, task.video.info, core._Logger())
                old.click()                     # 卡片还没来得及跟着变，就点了「再查一次」，又没连上：原来的结果还在
                with kit.expect('解析失败'):
                    calls[0].bad(explain.Why('连不上抖音'))
                self.assertEqual((row.state, [o.res for o in row.video.options if o.kind == 'video'], asks()), ('ok', [1080, 720], buttons))
                body = row.card.body
                WIN._on_task_updated(task)
                self.assertIs(row.card.body, body)          # 画着的已经是现在的，不用再画一遍
                with mock.patch.object(core, 'extract', return_value=said(*was)):           # 这回没点别的，只是下载时又变了
                    WIN.manager._reparse(task, task.video.info, core._Logger())
                WIN._on_task_updated(task)
                self.assertEqual(asks(), buttons if now is None else ['去验证', '再查一次'] if was == gate else ['再查一次'])

    def test_picked_sound_while_downloading(self):
        """自己选好了「提取 M4A」「转为 MP3」，下载时重新解析多出来一份更小的视频，改成从它里面取声音：选着的还是那一种。原来变回了第一行，下成了视频"""
        info = {**kit.fresh_info('unseen'), 'formats': [{**kit._format(h), 'quality': h} for h in (720, 1080)]}
        more = {**info, 'formats': [{**kit._format(360), 'quality': 360}, *info['formats']]}
        with mock.patch.dict(kit.INFOS, unseen=info):
            for sound in ('m4a', 'mp3'):
                kit.reset()
                row, = kit.parse('unseen')
                self.assertTrue(WIN._download_row(row.token))
                task, = WIN.manager.tasks
                at = next(i for i in range(row.combo.count()) if row.combo.itemData(i) is not None and row.combo.itemData(i).convert == sound)
                row.combo.setCurrentIndex(at)
                row.combo.activated.emit(at)
                was = row.combo.currentData().selection
                with self.subTest(sound), mock.patch.object(core, 'extract', return_value=json.loads(json.dumps(more))):
                    WIN.manager._reparse(task, task.video.info, core._Logger())
                    WIN._on_task_updated(task)
                    now = row.combo.currentData()
                    self.assertEqual((now.convert, now.selection == was, row.picked), (sound, False, now.selection))         # 真的换了一份来取，记着的也跟着换

    def test_all_changed_over_a_picked_sound(self):
        """自己选好了「提取 M4A」，再把全部改成「全部转为 MP3」：下的就是 MP3，反过来、改回最高画质也一样。原来菜单里要不要列视频一变，卡片还照自己选的那一行，说好全部转为 MP3 的下成了 M4A"""
        self.addCleanup(WIN._set_preset, WIN.settings.preset)
        for sound, key, want in (('m4a', 'mp3', 'mp3'), ('mp3', 'audio', 'm4a'), ('mp3', 'best', '')):
            WIN._set_preset('best')
            kit.reset()
            row, = kit.parse('unseen')
            at = next(i for i in range(row.combo.count()) if row.combo.itemData(i) is not None and row.combo.itemData(i).convert == sound)
            row.combo.setCurrentIndex(at)
            row.combo.activated.emit(at)
            WIN._set_preset(key)
            with self.subTest(sound, key=key):
                self.assertEqual(any(getattr(row.combo.itemData(i), 'kind', '') == 'video' for i in range(row.combo.count())), key == 'best')            # 只要声音的，菜单里不列视频
                self.assertTrue(WIN._download_row(row.token))
                self.assertEqual([(t.option.convert, t.option.kind) for t in WIN.manager.tasks], [(want, 'audio' if want else 'video')])

    def test_episode_auto_download_uses_same_resolution_preference(self):
        raw = {**kit._format(1080), 'format_id': 'original', 'format_note': '原画', 'filesize': 395571115}
        regular = {**kit._format(1080), 'format_id': 'normal', 'filesize': 46871347}
        for preset in ('best', '1080'):
            for save, versions, want in ((True, [raw], 'original'), (True, [raw, regular], 'normal'),
                                         (False, [raw, regular], 'original'), (False, [regular], 'normal')):
                with self.subTest(preset=preset, save=save, want=want), mock.patch.multiple(WIN.settings, preset=preset, save_data=save):
                    kit.reset()
                    info = {**kit.INFOS['douyin'], 'formats': [*versions, kit._format(720)]}
                    with mock.patch.dict(kit.INFOS, douyin=info):
                        WIN._submit_urls(['https://example.com/douyin'], from_collection=True, auto_download=True)
                        kit.parsed()
                    self.assertEqual([want], [t.option.format for t in WIN.manager.tasks])

    def test_quality_not_seen(self):
        """抖音的原片更清楚、这次没查到：说清楚，能再查；要自动下载的先不下，查到了接着下；再查没成就留着原来的"""
        url, full = 'https://example.com/unseen', {**kit.VIDEO, 'id': 'u', 'formats': [kit._format(720), kit._format(2160)]}
        hint = lambda row: next(x.text() for x in row.card.body.findChildren(QLabel) if x.text().startswith('作者传的是 4K'))        # noqa: E731
        with mock.patch.dict(kit.INFOS):
            self.check('unseen', lambda: kit.parse('unseen')[0].card)
            kit.reset()
            self.assertIn('点「去验证」', hint(*kit.parse('unseen')))
            for preset, wait in (('pick', True), ('best', True), ('1080', False), ('720', False), ('mp3', False)):
                with self.subTest(preset), mock.patch.object(WIN.settings, 'preset', preset):
                    kit.reset()
                    WIN._submit_urls([url], auto_download=True)
                    kit.parsed()
                    self.assertEqual(len(WIN.manager.tasks), 0 if wait else 1)
                    self.assertEqual('先不自动下载' in hint(*WIN.rows.values()), wait)
            kit.reset()
            WIN._submit_urls([url], auto_download=True)         # 一：换了网络再查，查到了接着下
            kit.parsed()
            row, = WIN.rows.values()
            kit.look(WIN, 'quality-held')
            kit.INFOS['unseen'] = full
            WIN._look_again(row.token)
            kit.parsed()
            self.assertEqual([t.option.res for t in WIN.manager.tasks], [2160])
            kit.INFOS['unseen'] = kit.fresh_info('unseen')
            kit.reset()
            WIN._submit_urls([url], auto_download=True)         # 二：不等了，就下现在这个。以后查到了也不再自动下
            kit.parsed()
            row, = WIN.rows.values()
            WIN._download_all()
            self.assertEqual([t.option.res for t in WIN.manager.tasks], [1080])
            self.assertNotIn('先不自动下载', hint(row))
            kit.INFOS['unseen'] = full
            WIN._look_again(row.token)
            kit.parsed()
            self.assertEqual((len(WIN.manager.tasks), row.combo.currentData().res), (1, 2160))
            kit.INFOS['unseen'] = kit.fresh_info('unseen')
            kit.reset()
            WIN._submit_urls([url], auto_download=True)         # 三：改成要 1080p，已经有了：接着下
            kit.parsed()
            row, = WIN.rows.values()
            self.assertFalse(WIN.manager.tasks)
            with mock.patch.object(WIN.settings, 'preset', WIN.settings.preset):
                WIN._set_preset('1080')
                self.assertEqual([t.option.res for t in WIN.manager.tasks], [1080])
                self.assertNotIn('先不自动下载', hint(row))
            WIN._update_preset_btn()
            kit.INFOS['unseen'] = kit.fresh_info('unseen')
            kit.reset()
            with kit.expect('解析失败'):
                row, other, _bad = kit.parse('unseen', 'video', 'gone1')
            self.assertEqual(WIN.retry_btn.text(), '重试 2 个')
            before = row.video
            del kit.INFOS['unseen']                             # 三：再查没成，原来的还能用
            with kit.expect('解析失败'):
                WIN._look_again(row.token)
                kit.parsed()
            self.assertEqual((row.state, row.video is before, row.combo.currentData().res), ('ok', True, 1080))
            kit.INFOS.update(unseen=kit.fresh_info('unseen'), unseen2={**kit.fresh_info('unseen'), 'id': 'u2'})
            kit.reset()
            kit.parse('unseen', 'unseen2', 'video')
            self.assertEqual((WIN.retry_btn.text(), WIN.retry_btn.isVisibleTo(WIN)), ('再查画质 2 个', True))
            kit.look(WIN, 'quality-not-seen')
            kit.INFOS.update(unseen=full, unseen2={**full, 'id': 'u2'})
            with mock.patch.object(WIN.parser, 'submit', wraps=WIN.parser.submit) as submit:
                WIN._retry_failed()
                kit.parsed()
            self.assertEqual((submit.call_count, WIN.retry_btn.isVisibleTo(WIN)), (2, False))

    @contextlib.contextmanager
    def held_back(self):
        """解析先不出结果：交给解析器的回调一个一个记下来，由用例决定什么时候回话"""
        calls = []

        def submit(url, on_result, on_error, on_expand=None, **kw):
            begun = []

            def begin():
                begun.append(1)
                return kw['on_begin']()

            def back(how):              # 真的解析器说了轮到它，才会有结果
                return lambda *args: (begun or begin(), how(url, *args))
            bad = back(on_error)
            calls.append(types.SimpleNamespace(url=url, ok=back(on_result), expand=back(on_expand), wanted=kw['wanted'], say=lambda text: kw['on_status'](url, text),
                                               begin=begin, bad=lambda why=explain.Why('没有网络'): bad(why, 'x')))
        with mock.patch.object(WIN.parser, 'submit', submit):
            yield calls

    def test_parsed_again_meanwhile(self):
        """还在排队、还没解析完时又点「重新解析」，或者登录好了自动重新解析：前面那一次作废，不多出卡片，也不拿它的结果；原来能用的不丢"""
        row, = kit.parse('video')
        video = row.video
        kit.reset()
        with self.held_back() as calls:
            WIN._submit_urls(['https://example.com/video'])
            row, = WIN.rows.values()
            WIN._look_again(row.token)
            WIN._start_many([row.token])
            first, second, third = calls
            self.assertEqual([c.wanted() for c in calls], [False, False, True])
            first.say('排队中，前面还有 9 个')
            first.ok(video)
            second.bad()
            kit.spin()
            self.assertEqual((row.state, row.status_text, len(WIN.rows)), ('parsing', '', 1))
            third.ok(video)
            kit.spin(lambda: row.state == 'ok', why='最后一次的结果')
            second.bad()
            first.ok(video)
            kit.spin()
            self.assertEqual((row.state, len(WIN.rows)), ('ok', 1))
            third.ok(video)                                     # 一条推文里有好几个视频：同一次给的，照样各一张卡片
            kit.spin(lambda: len(WIN.rows) == 2, why='第二个视频')
        kit.reset()
        row, = kit.parse('unseen')
        before = row.video
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._look_again(row.token)
            WIN._look_again(row.token)
            calls[1].bad()
            kit.spin(lambda: row.state != 'parsing', why='没查成')
        self.assertEqual((row.state, row.video is before), ('ok', True))

    def test_read_a_list_again(self):
        """主页、收藏夹：点「重新解析」、又粘贴一次同一个链接，都从头再读，读好了直接弹选集。没读成的说明原因，原来读到的还能接着用"""
        def press(text):
            return lambda: next(b for b in kit.buttons(row.card) if b.text() == text).click()

        def failed(call):
            with kit.expect('解析失败'):
                call.bad()
                kit.spin(lambda: row.state == 'error', why='没读成')
        row = kit.list_row()
        video, row.video = row.video, None
        WIN._keep_again(row)
        old, new = row.collection, kit.collection_info(sources=True, title='新的名字')
        with self.held_back() as calls:
            WIN._submit_urls([row.url])                         # 又粘贴一次
            self.assertEqual((row.state, len(WIN.rows), len(calls)), ('parsing', 1, 1))
            failed(calls[0])
            kit.look(row.card, 'list-failed')
            kit.step(press('用原来的列表'), episode_dialog.EpisodeDialog)
            self.assertEqual((row.state, row.collection), ('list', old))
            press('重新解析')()
            kit.step(lambda: (calls[1].begin(), calls[1].expand(new)), episode_dialog.EpisodeDialog)
            self.assertEqual((row.state, row.collection), ('list', new))
            press('重新解析')()
            kit.toggle_parse()                                 # 还排着队就点了「暂停解析」：原来的还在，不变成「还没解析」
            kit.spin()
            self.assertEqual((row.state, row.held, calls[2].wanted()), ('list', False, False))
            press('重新解析')()
            failed(calls[3])
            WIN._kept_io.submit(int).result()
            (old, body), = map(WIN._kept.one, WIN._kept.ids()[0])
            self.assertEqual((old['state'], body['col']['title']), ('list', '新的名字'))       # 存着的还是读到的那一份
            press('重试')()
            empty = kit.collection_info(sources=True, entries=[], posts={'total': 9, 'next': 1, 'note': 'B站 说访问太频繁'})
            with kit.expect('解析失败'):
                calls[4].expand(empty)                          # 主页还有别的来源，所以算读成了，可是投稿一个也没给
                kit.spin(lambda: row.state == 'error', why='没读成')
            self.assertEqual((row.collection, row.why.head, row.why.body), (new, '这次没有读到作品', 'B站 说访问太频繁'))
            kit.step(press('用原来的列表'), episode_dialog.EpisodeDialog)
            with mock.patch.object(WIN._kept, 'put', wraps=WIN._kept.put) as put:
                kit.step(press('选择视频…'), episode_dialog.EpisodeDialog)              # 看一眼就关掉：几千行的不用每次重新存
                WIN._kept_io.submit(int).result()
                self.assertFalse(put.called)
                kit.step(press('选择视频…'), (episode_dialog.EpisodeDialog, lambda d: d.col['entries'].append(d.col['entries'][0])))
                WIN._kept_io.submit(int).result()
                self.assertEqual(put.call_count, 1)
            press('重新解析')()
            calls[5].ok(video)                      # 这次给的是一个视频
            kit.spin(lambda: row.state == 'ok', why='视频')
            self.assertIsNone(row.collection)
            kit.reset()
            WIN._submit_urls([row.url])
            kit.step(lambda: calls[6].expand(empty), episode_dialog.EpisodeDialog)      # 第一次读就这样：照样能打开，换到别的来源
            row, = WIN.rows.values()
            self.assertEqual(row.state, 'list')

    def test_paste_a_failed_link_again(self):
        """没解析成的又粘贴一次（换了网络、登录好了）：还是原来那张卡片，和点「重试」一样马上真的去试，不多出一张来"""
        url, other = 'https://example.com/a', 'https://example.com/b'
        with self.held_back() as calls, mock.patch.object(core, 'try_now') as now, kit.expect('解析失败'):
            WIN._submit_urls([other, url])
            row = next(r for r in WIN.rows.values() if r.url == url)
            calls[1].bad()
            kit.spin(lambda: row.state == 'error', why='没解析成')
            now.reset_mock()
            self.assertEqual(WIN._submit_urls([url, other, 'https://example.com/c']), 2)        # 还在解析的 b 不动
            self.assertEqual([r.url[-1] for r in sorted(WIN.rows.values(), key=lambda r: WIN.res_list.indexOf(r.card))], ['c', 'b', 'a'])
            now.assert_called_once_with([url])
            self.assertEqual((row.state, [c.url[-1] for c in calls], calls[1].wanted(), calls[2].wanted()), ('parsing', ['b', 'a', 'a', 'c'], False, True))

    def test_retry_button_until_the_last_one(self):
        """顶上的重试：只剩一个没解析成、没查全画质的也在，点了又没成也在。原来剩一个就没了，几十张卡片里要一张张翻着找。
        只有一张卡片时不出来，卡片上自己就有"""
        button = lambda: WIN.retry_btn.isVisibleTo(WIN) and WIN.retry_btn.text()       # noqa: E731
        with kit.expect('解析失败'):
            kit.parse('video', 'gone1')
        self.assertEqual(button(), '重试失败的 1 个')
        with kit.expect('解析失败'):
            WIN._retry_failed()
            kit.parsed()
        self.assertEqual(button(), '重试失败的 1 个')
        kit.reset()
        with mock.patch.dict(kit.INFOS):
            kit.parse('unseen', 'video')
            for again in range(2):
                self.assertEqual(button(), '再查画质 1 个')
                WIN._retry_failed()
                kit.parsed()
            kit.INFOS['unseen'] = {**kit.VIDEO, 'id': 'u', 'formats': [kit._format(720), kit._format(2160)]}
            WIN._retry_failed()
            kit.parsed()
            self.assertFalse(button())
        kit.reset()
        kit.parse('unseen')
        self.assertFalse(button())

    def test_pause_parsing(self):
        """暂停解析：排着队的先停着，正在解析的做完；停着的时候新加的、单独点的照常解析。点继续，停着的再一起排队"""
        button = lambda: WIN.hold_btn.isVisibleTo(WIN) and WIN.hold_btn.text()         # noqa: E731
        row, = kit.parse('video')
        video = row.video
        kit.reset()
        with self.held_back() as calls:
            WIN._submit_urls([f'https://example.com/{i}/video' for i in range(4)], auto_download=True)
            rows = list(WIN.rows.values())
            calls[0].begin()
            kit.spin()
            self.assertEqual(button(), '暂停解析')
            kit.look(WIN, 'parse-queued')
            WIN.hold_btn.click()
            kit.spin()
            self.assertEqual(([c.wanted() for c in calls], [r.held for r in rows]), ([True, False, False, False], [False, True, True, True]))
            self.assertIs(calls[1].begin(), False)                      # 正好轮到它：已经停住了，不再去解析
            self.assertEqual((button(), WIN.res_label._full), ('继续解析 3 个', '0 / 4 个视频 · 正在解析 1 个 · 3 个先停着'))
            kit.look(WIN, 'parse-paused')
            calls[0].ok(video)
            kit.spin(lambda: rows[0].state == 'ok', why='正在解析的做完')
            self.assertEqual(len(WIN.manager.tasks), 1)
            WIN._submit_urls(['https://example.com/9/video'])           # 新加的
            WIN._look_again(rows[1].token)                              # 停着的里面单独点一个
            self.assertEqual(([c.wanted() for c in calls[4:]], [r.held for r in rows]), ([True, True], [False, False, True, True]))
            for c in calls[4:]:
                c.begin()
            kit.spin()
            self.assertEqual(button(), '继续解析 2 个')
            WIN.hold_btn.click()
            kit.spin()
            self.assertEqual(([c.url for c in calls[6:]], any(r.held for r in rows)), ([rows[2].url, rows[3].url], False))
            for c in calls[6:]:
                c.begin()
            kit.spin()
            self.assertFalse(button())                                  # 都轮到了，没有排着的
            for c in calls[4:]:
                c.ok(video)
            kit.spin(lambda: all(r.state == 'ok' for r in WIN.rows.values()), why='都解析完')
            self.assertTrue(all(not r.auto_download for r in rows))     # 说好解析完自动下载的，停过一次照样下
        kit.reset()
        row, _other = kit.parse('unseen', 'video')
        before = row.video
        with self.held_back() as calls:                                 # 「再查一次」排着队的：原来的结果还在，停下来就变回去。点继续，接着查
            WIN._look_again(row.token)
            kit.toggle_parse()
            kit.spin()
            self.assertEqual((calls[0].wanted(), row.state, row.video is before, row.held, button()), (False, 'ok', True, False, '继续解析 1 个'))
            WIN.hold_btn.click()
            self.assertEqual(([c.url for c in calls], row.state), ([row.url] * 2, 'parsing'))
            calls[1].begin()
            kit.spin()
            self.assertFalse(button())
        kit.reset()
        row = kit.list_row()
        with self.held_back() as calls:                                 # 主页、收藏夹从头再读的也一样
            WIN._look_again(row.token)
            kit.toggle_parse()
            kit.spin()
            self.assertEqual((row.state, button()), ('list', '继续解析 1 个'))
            WIN.hold_btn.click()
            self.assertEqual((len(calls), row.state), (2, 'parsing'))
        kit.reset()
        with self.held_back() as calls:                                 # 停着的时候登录了 B站：别的重新解析，停着的还停着
            WIN._submit_urls([f'https://www.bilibili.com/video/BV{i}' for i in range(2)])
            calls[0].begin()
            kit.toggle_parse()
            self.assertEqual(([r.held for r in WIN.rows.values()], WIN._reparse_bilibili(), len(calls)), ([False, True], 1, 3))
        kit.reset()
        one, two = kit.parse('video', 'live')
        before = one.video
        with self.held_back() as calls, kit.expect('解析失败'):          # 登录了 B站，解析好的也重新解析：停下来、没解析成，原来的都还在。停下来的点继续，接着去查
            self.assertEqual(WIN._reparse_bilibili(), 2)
            calls[1].begin()
            kit.toggle_parse()
            calls[1].bad()
            kit.spin(lambda: two.state != 'parsing', why='没解析成')
            self.assertEqual((one.state, one.video is before, one.held, two.state), ('ok', True, False, 'ok'))
            kit.spin(lambda: button() == '继续解析 1 个', why='还差一个没查')
            self.assertEqual(WIN.res_label._full, '2 / 2 个视频 · 1 个先停着')
            WIN.hold_btn.click()
            self.assertEqual(([c.url for c in calls[2:]], one.state), ([one.url], 'parsing'))
            calls[2].bad()
            kit.spin(lambda: one.state != 'parsing', why='没查成')
            self.assertEqual((one.state, one.video is before, button()), ('ok', True, False))
        kit.reset()
        with self.held_back() as calls:                                 # 正要点「暂停解析」，最后一个刚好轮到了，字还没来得及换：不能变成全部继续
            WIN._submit_urls([f'https://example.com/{i}/video' for i in range(3)])
            kit.toggle_parse()
            WIN._submit_urls(['https://example.com/9/video'])
            kit.spin(lambda: button() == '暂停解析', why='新加的排着')
            calls[3].begin()
            WIN.hold_btn.click()
            self.assertEqual((len(calls), [r.held for r in WIN.rows.values()].count(True)), (4, 3))
            kit.spin(lambda: button() == '继续解析 3 个', why='字换过来')
        kit.reset()
        with mock.patch.object(WIN.settings, 'parse_gap', 30), mock.patch.dict(pacing._lines, clear=True):      # 真的排一次队
            WIN._submit_urls([f'https://example.com/{i}/video' for i in range(3)])
            kit.spin(lambda: [r.state for r in WIN.rows.values()].count('ok') == 1 and button() == '暂停解析', why='第一个解析完，别的排着')
            WIN.hold_btn.click()
            kit.spin(lambda: not WIN.parser._lines, why='队伍散了')
        self.assertEqual([r.held for r in WIN.rows.values()], [False, True, True])
        WIN.hold_btn.click()
        kit.parsed()
        self.assertEqual([r.state for r in WIN.rows.values()], ['ok'] * 3)

    PAGE = 'https://www.iesdouyin.com/share/video/1/'
    GATE = explain.Why('抖音要求人机验证', '怎么办', explain.VERIFY, 'douyin.com', PAGE)
    BUSY = explain.Why('抖音这次没有给出作品数据，过一会儿再试')

    def test_gate_stops_the_rest(self):
        """一次解析很多个，抖音要人机验证了：后面排着的都先停着，只有一张报失败，不是几十张一起报。别的网站的不停。
        验证做完，因为这个停住的自己接着来；用户自己点「暂停解析」停住的不动"""
        button = lambda: WIN.hold_btn.isVisibleTo(WIN) and WIN.hold_btn.text()         # noqa: E731
        notice = lambda: WIN.notice.isVisibleTo(WIN) and (WIN.notice.label.text(), WIN.notice.btn.text())         # noqa: E731
        ours = [f'https://www.douyin.com/video/{n}' for n in range(6)]
        with self.held_back() as calls, kit.expect('解析失败'), mock.patch.object(WIN, 'isActiveWindow', lambda: False), mock.patch.object(WIN, '_tray_message') as tray:
            WIN._submit_urls([*ours[:2], 'https://example.com/9/video', *ours[2:]], auto_download=True)
            one, two, other, *rest = WIN.rows.values()
            for c in calls[:2]:
                c.begin()                                       # 两个已经在解析了
            calls[0].bad(self.GATE)
            kit.spin(lambda: one.state == 'error', why='第一个没成')
            self.assertEqual(([r.held for r in (two, other, *rest)], [c.wanted() for c in calls[1:]]), ([False, False, *[True] * 4], [True, True, *[False] * 4]))
            self.assertEqual((notice(), button()), (('抖音要求人机验证，剩下的 4 个先停着', '去验证'), '暂停解析'))
            self.assertEqual(tray.call_args.args[1], '抖音要求人机验证，剩下的 4 个先停着')
            self.assertIn('人机验证', next(x.text() for x in rest[0].card.body.findChildren(QLabel) if '先停着' in x.text()))
            kit.look(WIN, 'gate-stopped')
            calls[1].bad(self.GATE)                             # 已经在解析的那个，随后也因为同一件事没成
            calls[2].begin()
            kit.spin(lambda: two.held, why='也算先停着')
            self.assertEqual(([r.state for r in WIN.rows.values()].count('error'), button(), notice()[0], tray.call_count),
                             (1, '继续解析 5 个', '抖音要求人机验证，剩下的 5 个先停着', 1))
            WIN._submit_urls(['https://www.douyin.com/video/77'])       # 用户后来自己加的：照常去试，没成就照实报
            new = [*WIN.rows.values()][-1]
            calls[-1].begin()
            calls[-1].bad(self.GATE)
            kit.spin(lambda: new.state == 'error', why='新加的没成')
            WIN._submit_urls(['https://www.douyin.com/video/88', 'https://www.douyin.com/video/89'])
            kit.toggle_parse()                                 # 这两个是用户自己停住的
            mine, asked = [r for r in WIN.rows.values() if r.held and not r.gate], []
            self.assertEqual([r.url[-2:] for r in mine], ['88', '89'])
            n = len(calls)
            with mock.patch.object(login_ui, 'verify', lambda _w, url, page, _h: asked.append(page) or len(asked) > 1):
                WIN.notice.btn.click()                          # 没做完：都还停着
                self.assertEqual((len(calls), [r.held for r in (two, *rest)]), (n, [True] * 5))
                WIN.notice.btn.click()
            kit.spin()
            self.assertEqual((asked, sorted(c.url for c in calls[n:])), ([self.PAGE] * 2, sorted([*ours, 'https://www.douyin.com/video/77'])))
            self.assertEqual(([r.held for r in mine], notice(), all(r.auto_download for r in (one, two, *rest))), ([True, True], False, True))

    def test_go_on_after_the_gate(self):
        """没去验证，换了网络就点「继续解析」：没成的那一张也一起接着来，不用再单独点它。还是要验证的话，去试一个就又停住"""
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(5)])
            rows = list(WIN.rows.values())
            for _ in range(2):
                n = len(calls) - 5
                calls[n].begin()
                calls[n].bad(self.GATE)
                kit.spin(lambda: rows[0].state == 'error', why='第一个没成')
                self.assertEqual([r.held for r in rows], [False, True, True, True, True])
                WIN.hold_btn.click()
                self.assertEqual((len(calls), [c.url for c in calls[-5:]] == [r.url for r in rows], [r.held for r in rows]), (n + 10, True, [False] * 5))
            kit.spin(lambda: not WIN.notice.isVisibleTo(WIN), why='收起来')

    def test_retry_takes_the_stopped_along(self):
        """换好网络，照卡片写的点那一张红的「重试」、最上面的「重试失败的」：因为它停住的也一起接着来，不能只救一张。用户自己暂停的、别的网站停住的不动"""
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(4)] + ['https://v.kuaishou.com/a', 'https://v.kuaishou.com/b', 'https://example.com/z'])
            *ours, red, stopped, mine = WIN.rows.values()
            for i, row in ((4, red), (0, ours[0])):
                calls[i].begin()
                calls[i].bad(dataclasses.replace(self.GATE, head='快手要求人机验证', site='kuaishou.com') if row is red else self.GATE)
                kit.spin(lambda: row.state == 'error', why='没成')        # noqa: B023
            WIN._hold([mine])
            for click, rows in ((lambda: next(b for b in kit.buttons(ours[0].card) if b.text() == '重试').click(), ours),
                                (WIN._retry_failed, [ours[0], red, *ours[1:], stopped])):
                n = len(calls)
                click()
                self.assertEqual(([c.url for c in calls[n:]], mine.held), ([r.url for r in rows], True))
                calls[n].begin()
                calls[n].bad(self.GATE)
                kit.spin(lambda: ours[0].state == 'error' and ours[3].held, why='又停住')

    def test_stopped_a_little_late(self):
        """第一个没成的话传回来时，后面的都已经开始了：停住的是随后没成的那几个，提示照样有。关掉了提示条，个数再变也不弹回来"""
        with self.held_back() as calls, kit.expect('解析失败'), mock.patch.object(WIN, 'isActiveWindow', lambda: False), mock.patch.object(WIN, '_tray_message') as tray:
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(4)])
            for c in calls:
                c.begin()
            calls[0].bad(self.GATE)
            kit.spin()
            self.assertEqual((WIN.notice.isVisibleTo(WIN), tray.call_count), (False, 0))
            for n in (1, 2):
                calls[n].bad(self.GATE)
                kit.spin(lambda: [r.held for r in WIN.rows.values()].count(True) == n, why='随后没成的')
                self.assertEqual((WIN.notice.label.text(), WIN.notice.btn.text(), tray.call_count), (f'抖音要求人机验证，剩下的 {n} 个先停着', '去验证', 1))
            WIN.notice.hide()
            calls[3].bad(self.GATE)
            kit.spin(lambda: list(WIN.rows.values())[3].held, why='最后一个')
            self.assertEqual((WIN.notice.isVisibleTo(WIN), tray.call_count), (False, 1))

    def test_late_one_keeps_to_its_own(self):
        """停住以前就问出去的，这时候才说要验证：只算原来那一批的。后来新粘贴的照常去试，不跟着停，提示条上的个数对得上"""
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(4)])
            old = list(WIN.rows.values())
            for c in calls[:2]:
                c.begin()
            calls[0].bad(self.GATE)
            kit.spin(lambda: old[3].held, why='停住')
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in (8, 9)])
            calls[1].bad(self.GATE)
            kit.spin(lambda: old[1].held, why='随后没成的')
            self.assertEqual(([r.held for r in WIN.rows.values() if r not in old], WIN.notice.label.text()), ([False, False], '抖音要求人机验证，剩下的 3 个先停着'))

    def test_gate_again_after_going_on(self):
        """第一张说要验证时，别的信息都在手里，没有停。用户做完了，先前就排着的那些又说要验证：是新的一次，后来加的也停，「去验证」打开的是这一次的网页"""
        from app import extractors as ex
        page = 'https://aweme.snssdk.com/aweme/v1/play/?video_id=1'
        video = kit.parse('video')[0].video
        kit.reset()
        with (self.held_back() as calls, kit.expect('解析失败'), mock.patch.object(ex, '_known_douyin_item', {str(n): dict(video={}) for n in range(1, 7)}.get),
              mock.patch.object(login_ui, 'verify', return_value=True) as verify):
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(4)])
            first, *rest = WIN.rows.values()
            calls[0].bad(self.GATE)
            kit.spin(lambda: first.state == 'error', why='第一张')
            self.assertEqual([r.held for r in rest], [False] * 3)
            WIN.verify_for_url(first.url, self.PAGE)
            calls[4].ok(video)
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(4, 7)])
            calls[1].begin()
            with mock.patch.object(ex._douyin_pace, 'entry', time.monotonic() + 90):
                calls[1].bad(dataclasses.replace(self.GATE, page=page))
                kit.spin(lambda: rest[1].held, why='又停住')
            self.assertEqual(([(r.state, r.held) for r in WIN.rows.values()][1:], WIN.notice.label.text()),
                             ([('error', False)] + [('parsing', True)] * 5, '抖音要求人机验证，剩下的 5 个先停着'))
            WIN.notice.btn.click()
            self.assertEqual(verify.call_args.args[2], page)

    def test_retry_one_while_others_wait(self):
        """还有好些排着队，用户点了一张红卡的「重试」：排着的是在那以后才去问的，说太频繁照样算数，不会每个都问两遍"""
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(5)])
            rows = list(WIN.rows.values())
            calls[0].begin()
            calls[0].bad()
            kit.spin(lambda: rows[0].state == 'error', why='断网')
            WIN._look_again(rows[0].token)
            for c in calls[1:3]:
                c.begin()
                c.bad(self.BUSY)
            kit.spin(lambda: rows[3].held, why='停住')
            self.assertEqual(([r.held for r in rows], len(calls)), ([True, False, False, True, True], 6))

    def test_known_ones_go_on(self):
        """分享页要人机验证时，合集、主页的列表已经给了信息的不用问它：不跟着停。播放入口也要验证了，就都停"""
        from app import extractors as ex
        known = {str(n): dict(video={}) for n in (2, 4)}
        with self.held_back() as calls, kit.expect('解析失败'), mock.patch.object(ex, '_known_douyin_item', known.get):
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(5)])
            rows = list(WIN.rows.values())
            calls[0].begin()
            calls[0].bad(self.GATE)
            kit.spin(lambda: rows[1].held, why='不知道的停住')
            self.assertEqual(([r.held for r in rows], [c.wanted() for c in calls[1:]]), ([False, True, False, True, False], [False, True, False, True]))
            kit.toggle_parse()                                 # 用户自己点暂停的，都停
            self.assertEqual([r.held for r in rows], [False, True, True, True, True])
            kit.toggle_parse()
            with mock.patch.object(ex._douyin_pace, 'entry', time.monotonic() + 90):
                calls[5].begin()
                calls[5].bad(self.GATE)
                kit.spin(lambda: rows[1].held, why='又停住')
                self.assertEqual([r.held for r in rows], [False, True, True, True, True])

    def test_gate_after_no_data(self):
        """先是连着两个「没有给出作品数据」停住的，还在解析的那个随后说要人机验证：照实报，卡片上有「去验证」"""
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(5)])
            rows = list(WIN.rows.values())
            for c in calls[:3]:
                c.begin()
            for c in calls[:2]:
                c.bad(explain.Why('抖音这次没有给出作品数据，过一会儿再试'))
            kit.spin(lambda: rows[3].held, why='停住')
            calls[2].bad(self.GATE)
            kit.spin(lambda: rows[2].state == 'error', why='照实报')
            self.assertEqual((rows[2].why.act, [r.held for r in rows]), (explain.VERIFY, [False] * 3 + [True] * 2))
            self.assertEqual((WIN.notice.label.text(), WIN.notice.btn.text()), ('抖音要求人机验证，剩下的 2 个先停着', '去验证'))
            with mock.patch.object(login_ui, 'verify', lambda *_a: True):
                WIN.notice.btn.click()                          # 先停住的那两个也是在等它：做完了一起接着来
            self.assertEqual([c.url for c in calls[5:]], [r.url for r in rows[2:]])

    def test_known_ones_stop_too(self):
        """信息已经在手里的不跟着分享页停。可是它们自己也没成了（播放入口也要验证、也嫌太频繁），别的在手里的就一起停，不再一个一个去试"""
        from app import extractors as ex
        busy = explain.Why('无法获取视频地址')
        for why, entry in ((self.GATE, 90), (busy, -1)):
            kit.reset()
            with (self.subTest(why.head), self.held_back() as calls, kit.expect('解析失败'), mock.patch.object(ex, '_known_douyin_item', lambda n: dict(video={}) if n > '0' else None),
                  mock.patch.object(ex._douyin_pace, 'entry', 0.0)):
                WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(6)])
                rows = list(WIN.rows.values())
                calls[0].begin()
                calls[0].bad(why)
                kit.spin(lambda: rows[0].state == 'error', why='分享页')
                self.assertFalse(any(r.held for r in rows))
                ex._douyin_pace.entry = time.monotonic() + entry
                calls[1].begin()
                calls[1].bad(why)
                kit.spin(lambda: rows[1].held or rows[1].state == 'error', why='播放入口')
                self.assertEqual(([r.held for r in rows], [c.wanted() for c in calls[2:]]), ([False, why is self.GATE, *[True] * 4], [False] * 4))
                self.assertIn('剩下的 5 个' if why is self.GATE else '剩下的 4 个', WIN.notice.label.text())

    def test_asked_before_going_on(self):
        """三个一起在解析，一个说要验证，用户马上就做完了，或者换好网络点了「继续解析」、又粘贴了一遍。另外两个是在那以前问出去的，这时候才回来说要验证、说太频繁：
        不算数，自己再问一次，刚接着来的不能又停住。还是要验证，就照实报"""
        for late in (self.GATE, self.BUSY):
            for how in (lambda: WIN.verify_for_url(rows[0].url, self.PAGE), WIN.hold_btn.click, lambda: WIN._look_again(rows[0].token),        # noqa: B023
                        lambda: WIN._submit_urls([r.url for r in rows])):       # noqa: B023
                kit.reset()
                with self.subTest(late.head), self.held_back() as calls, kit.expect('解析失败'), mock.patch.object(login_ui, 'verify', lambda *_a: True):
                    WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(5)])
                    rows = list(WIN.rows.values())
                    for c in calls[:3]:
                        c.begin()
                    calls[0].bad(self.GATE)
                    kit.spin(lambda: rows[0].state == 'error' and WIN.hold_btn.text() == '继续解析 2 个', why='要验证')      # noqa: B023
                    how()
                    for c in calls[1:3]:
                        c.bad(late)
                    kit.spin()
                    self.assertEqual(([c.url[-1] for c in calls[5:]], [c.wanted() for c in calls[5:]], [(r.state, r.held) for r in rows]),
                                     ([*'03412'], [True] * 5, [('parsing', False)] * 5))
                    calls[8].begin()
                    calls[8].bad(self.GATE)
                    kit.spin(lambda: rows[1].state == 'error', why='又被拦')       # noqa: B023
                    self.assertEqual([r.held for r in rows], [True, False, True, True, True])

    def test_old_reply_while_stopped_again(self):
        """用户说接着来以后，网站又停住了。更早问出去的那个这时候才回话说要验证、太频繁：和别的一起先停着，不再去撞一次"""
        for why, done in ((self.GATE, 1), (self.BUSY, 2)):
            kit.reset()
            with self.subTest(why.head), self.held_back() as calls, kit.expect('解析失败'):
                WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(done + 4)])
                rows = list(WIN.rows.values())
                old = calls[done]
                old.begin()
                for c in calls[:done]:
                    c.bad(why)
                kit.spin(lambda: rows[-1].held, why='停住')           # noqa: B023
                WIN._look_again(*[r.token for r in rows if r is not rows[done]])
                self.assertFalse(rows[-1].held)
                for c in calls[-(done + 3):][:done]:
                    c.bad(why)
                kit.spin(lambda: rows[-1].held, why='又停住')          # noqa: B023
                n = len(calls)
                old.bad(why)
                kit.spin(lambda: rows[done].held, why='更早问出去的那个')        # noqa: B023
                self.assertEqual(len(calls), n)
                self.assertIn('剩下的 4 个先停着', WIN.notice.label.text())

    def test_mine_and_theirs_apart(self):
        """用户自己暂停的，和网站说太频繁才停住的分开算：提示条上只数后一种，点它的「继续解析」也只接着来后一种。
        上一批说过一次太频繁，清空了重新来的从头数"""
        busy, url = explain.Why('抖音这次没有给出作品数据，过一会儿再试'), 'https://www.douyin.com/video/{}'.format
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._submit_urls(map(url, range(5)))
            calls[0].begin()
            calls[0].bad(busy)
            kit.spin(lambda: [r.state for r in WIN.rows.values()].count('error') == 1, why='说了一次')
            WIN._clear_results()
            WIN._submit_urls(map(url, range(5, 8)))
            calls[5].begin()
            calls[5].bad(busy)
            kit.spin(lambda: [r.state for r in WIN.rows.values()].count('error') == 1, why='新的一批也说了一次')
            self.assertFalse(any(r.held for r in WIN.rows.values()))
            kit.toggle_parse()
            mine = [r for r in WIN.rows.values() if r.held]
            WIN._submit_urls(map(url, range(10, 15)))
            for c in calls[8:10]:
                c.begin()
                c.bad(busy)
            kit.spin(lambda: WIN.notice.isVisibleTo(WIN), why='停住')
            self.assertEqual((len(mine), [r.held for r in WIN.rows.values()].count(True)), (2, 5))
            self.assertIn('剩下的 3 个', WIN.notice.label.text())
            WIN.notice.btn.click()
            self.assertEqual(([c.url for c in calls[13:]], [r.held for r in mine]), ([url(n) for n in (12, 13, 14)], [True, True]))

    def test_two_sites_stopped(self):
        """抖音停着，快手又要验证：底下说后来停住的那个，它好了再说前面的。快手后面没有排着的，不动抖音那一句。清空了就收起来"""
        kuaishou = dataclasses.replace(self.GATE, head='快手要求人机验证', site='kuaishou.com')
        notice = lambda: WIN.notice.isVisibleTo(WIN) and WIN.notice.label.text()         # noqa: E731
        with self.held_back() as calls, kit.expect('解析失败'):
            def shut(n, why):
                row = next(r for r in WIN.rows.values() if r.url == calls[n].url)
                calls[n].begin()
                calls[n].bad(why)
                kit.spin(lambda: row.state == 'error', why='没成')
                return notice()
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(3)])
            self.assertEqual(shut(0, self.GATE), '抖音要求人机验证，剩下的 2 个先停着')
            WIN._submit_urls(['https://v.kuaishou.com/a'])
            self.assertEqual(shut(3, kuaishou), '抖音要求人机验证，剩下的 2 个先停着')
            WIN._submit_urls(['https://v.kuaishou.com/b', 'https://v.kuaishou.com/c'])
            self.assertEqual(shut(4, kuaishou), '快手要求人机验证，剩下的 1 个先停着')
            WIN._remove_result(next(t for t, r in WIN.rows.items() if r.url.endswith('/c')))
            kit.spin(lambda: notice() == '抖音要求人机验证，剩下的 2 个先停着', why='说前面的')
            WIN._clear_results()
            kit.spin(lambda: not notice(), why='收起来')
        with self.held_back() as calls, kit.expect('解析失败'):         # 两个网站在同一下停住，只来得及说后面那个。前面那个停着的都移除了，也是过去了：还在路上的没成，照实报
            WIN._submit_urls([f'https://v.kuaishou.com/{n}' for n in 'abc'] + [f'https://www.douyin.com/video/{n}' for n in range(2)])
            rows = list(WIN.rows.values())
            for n in (0, 1, 3):
                calls[n].begin()
            calls[0].bad(kuaishou)
            calls[3].bad(self.GATE)
            kit.spin(lambda: notice() == '抖音要求人机验证，剩下的 1 个先停着', why='说后面那个')
            self.assertTrue(rows[2].held)
            WIN._remove_result(rows[2].token)
            kit.spin(least=50)
            calls[1].bad(kuaishou)
            kit.spin(least=50)
            self.assertEqual((rows[1].state, rows[1].held), ('error', False))

    def test_fast_failures_stop_in_time(self):
        """网站马上就回「太频繁」，界面正好在忙：等界面把后面的停住，再让出位置，忙多久等多久。不是等界面闲下来，几十个已经都问过一遍了"""
        asked = []

        def extract(_opts, url, *_a):
            asked.append(url)
            raise RuntimeError('ERROR: [generic] x: HTTP Error 429: Too Many Requests')
        with mock.patch.object(core, 'extract', extract), kit.expect('解析失败'):
            WIN._submit_urls([f'https://example.com/{n}' for n in range(60)])
            time.sleep(2.3)
            kit.spin(lambda: any(r.held for r in WIN.rows.values()) and not any(r.state == 'parsing' and not r.held for r in WIN.rows.values()), why='停住')
        self.assertLessEqual(len(asked), 5)                     # 一起解析的有四个；第一个说的时候还不停，它让出的位置又去问了一个
        self.assertEqual([r.held for r in WIN.rows.values()].count(True), 60 - len(asked))
        kit.reset()                                             # B站 主页算读成了，可是投稿被拦着，一个也没给：也一样
        rows = kit.parse(*[f'{n}/video' for n in range(12)])
        for n, row in enumerate(rows):
            row.state, row.video, row.collection, row.url = 'list', None, kit.collection_info(sources=True), f'https://space.bilibili.com/{n}'
        asked.clear()

        def lists(url, _settings, on_expand, *_a):
            asked.append(url)
            on_expand(url, kit.collection_info(sources=True, entries=[], posts=dict(next=2, note='B站暂时限制了访问（请求太频繁），过一会儿再试')))
            return True
        with mock.patch.object(WIN.parser, '_bili_list', lists), kit.expect('解析失败'):
            WIN._look_again(*[r.token for r in rows])
            time.sleep(.3)
            kit.spin(lambda: not any(r.state == 'parsing' for r in rows), why='停住')
        self.assertLessEqual(len(asked), 5)

    def test_second_look_downloads_the_new_one(self):
        """十几张一起「再查画质」，还没轮到重画就查到了更高的：自动下的是新查到的那一档，不是下拉框里原来的"""
        with mock.patch.dict(kit.INFOS, sharp={**kit.fresh_info('unseen'), 'formats': [kit._format(720), kit._format(2160)]}):
            old, new = (r.video for r in kit.parse('unseen', 'sharp'))
        kit.reset()
        with self.held_back() as calls:
            WIN._submit_urls([f'https://example.com/{n}' for n in range(12)], auto_download=True)
            for c in calls:
                c.ok(old)
            kit.spin(lambda: not WIN._render_queue and all(r.state == 'ok' for r in WIN.rows.values()), why='都只查到 1080p')
            self.assertFalse(WIN.manager.tasks)
            WIN._look_again(*WIN.rows)
            calls[-1].ok(new)
            kit.spin(lambda: WIN.manager.tasks, why='接着下')
            self.assertEqual([t.option.res for t in WIN.manager.tasks], [2160])

    def test_too_often_stops_the_rest(self):
        """网站说太频繁、抖音不给数据：连着两个才停，中间成了一个就从头数。只是断网、链接不对的不停"""
        busy = explain.Why('Pixiv 请求过于频繁，请稍后再试')           # 提示里不再说一遍「稍后再试」
        video = kit.parse('video')[0].video
        kit.reset()
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._submit_urls([f'https://www.bilibili.com/video/BV{n}' for n in range(9)])
            rows = list(WIN.rows.values())

            def end(n, why=None):
                calls[n].begin()
                calls[n].bad(why) if why else calls[n].ok(video)
                kit.spin(lambda: rows[n].state != 'parsing', why=f'第 {n} 个')
                return sum(r.held for r in rows)
            self.assertEqual([end(0, busy), end(1), end(2, busy), end(3, explain.Why('没有网络')), end(4, explain.Why('没有网络'))], [0] * 5)
            self.assertEqual((end(5, busy), WIN.notice.label.text(), WIN.notice.btn.text()),
                             (3, 'Pixiv 请求过于频繁：剩下的 3 个先停着，过几分钟再点「继续解析」', '继续解析'))
            WIN._submit_urls(['https://example.com/9/video'])
            kit.toggle_parse()                                 # 别的网站的，用户自己停住的
            WIN.notice.btn.click()                              # 从头数
            self.assertEqual(([c.url for c in calls[10:]], [r.held for r in WIN.rows.values()].count(True)), ([r.url for r in rows[6:]], 1))
            calls = calls[:9] + calls[10:]
            calls[9].begin()
            calls[9].bad(busy)
            kit.spin(lambda: rows[6].state == 'error', why='又一个')
            self.assertEqual([r.held for r in rows[6:]], [False] * 3)

    def test_many_go_on_at_once(self):
        """几十张一起接着来：先排着队，一批一批地画，界面不卡一下"""
        from app.ui_kit import clear_widget
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(40)])
            calls[0].begin()
            calls[0].bad(self.GATE)
            kit.spin(lambda: [r.held for r in WIN.rows.values()].count(True) == 39, why='都停住')
            with mock.patch.object(login_ui, 'verify', lambda *_a: True),                     mock.patch('app.results_page.clear_widget', wraps=clear_widget) as draw:
                WIN.verify_for_url('https://www.douyin.com/video/0', self.PAGE)
                self.assertEqual((len(calls), draw.call_count), (80, 0))
            kit.spin(lambda: not any(r.pending_render for r in WIN.rows.values()), why='画完')

    def test_gate_on_a_second_look(self):
        """一起「再查画质」时碰到人机验证：还没轮到的变回原来的结果，只说一次。验证做完了接着查"""
        rows, said = kit.parse('1/unseen', '2/unseen', '3/unseen'), []
        before = [r.video for r in rows]
        for i, r in enumerate(rows):
            r.url = f'https://www.douyin.com/video/{i}'
        with self.held_back() as calls, mock.patch.object(WIN, 'notify', side_effect=lambda text, *_a, **_k: said.append(text)), kit.expect('解析失败'):
            WIN._look_again(*[r.token for r in rows])
            for c in calls[:2]:
                c.begin()
            for c in calls[:2]:
                c.bad(self.GATE)
            kit.spin(lambda: all(r.state == 'ok' for r in rows), why='都变回原来的')
            self.assertEqual(([r.video for r in rows] == before, any(r.held for r in rows), [x for x in said if '没查成' in x]), (True, False, ['这次没查成：抖音要求人机验证']))
            kit.spin()
            self.assertEqual(([r.gate for r in rows], WIN.notice.label.text()), (['', *['douyin.com'] * 2], '抖音要求人机验证，剩下的 2 个先停着'))
            with mock.patch.object(login_ui, 'verify', lambda *_a: True):
                WIN.verify_for_url(rows[0].url, self.PAGE)
            self.assertEqual([c.url for c in calls[3:]], [r.url for r in rows])

    def test_good_ones_survive_the_gate(self):
        """重开以后把同一批又粘贴了一遍，上次解析好的垫在下面，没轮到就停住了：上次查全了的不用再去问，也不算在等验证。
        不然点一下「重试」又把它们问了一遍，再被拦，上次好好的结果就没了"""
        rows = kit.parse('1/video', '2/video', '3/unseen')
        before = [r.video for r in rows]
        for i, r in enumerate(rows):
            r.url = f'https://www.douyin.com/video/{i}'
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._submit_urls(['https://www.douyin.com/video/9'])
            WIN._look_again(*[r.token for r in rows])            # 和摆出上次的时候一样：原来的都垫着
            new, = (r for r in WIN.rows.values() if r not in rows)
            for again in range(2):
                calls[-4 if not again else -2].bad(self.GATE)
                kit.spin(lambda: new.state == 'error' and all(r.state == 'ok' for r in rows), why='都变回原来的')
                self.assertEqual(([r.video for r in rows] == before, WIN.notice.label.text(), [r.gate for r in rows]),
                                 (True, '抖音要求人机验证，剩下的 1 个先停着', ['', '', 'douyin.com']))
                WIN._look_again(new.token)
                self.assertEqual([c.url[-1] for c in calls[-2:]], ['9', '2'])

    def test_found_out_while_stopped(self):
        """「再查一次」时别的卡片要人机验证，它跟着先停着，留着原来的结果；这时下载重新解析，查全了：不算停着的了，提示条收起来，点「重试失败的」只再问没成的那张。
        原来又带上它，再没成的话，好好的结果就没了。查全了的自己点「重新解析」没成也一样，原来的留着"""
        row, = kit.parse('2/unseen')
        row.url = 'https://www.douyin.com/video/2'
        self.assertTrue(WIN._download_row(row.token))
        task, = WIN.manager.tasks
        info = {**kit.fresh_info('unseen'), 'formats': [dict(f, quality=f['height'], url='https://a/new') for f in (*kit.fresh_info('douyin')['formats'][2:], kit._format(2160))]}
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._submit_urls(['https://www.douyin.com/video/9'])
            WIN._look_again(row.token)
            new, = (r for r in WIN.rows.values() if r is not row)
            calls[0].bad(self.GATE)
            kit.spin(lambda: WIN.notice.isVisibleTo(WIN) and row.state == 'ok', why='停住')
            self.assertEqual((row.gate, WIN.notice.label.text()), ('douyin.com', '抖音要求人机验证，剩下的 1 个先停着'))
            more = {**kit.fresh_info('unseen'), 'formats': [*kit.fresh_info('unseen')['formats'], dict(kit._format(1440), quality=1440, vd_unconfirmed='verify')]}
            for got, gate in ((more, 'douyin.com'), (info, '')):            # 多了一档、还是没查全的，照旧停着
                with mock.patch.object(core, 'extract', return_value=got):
                    WIN.manager._reparse(task, task.video.info, core._Logger())
                WIN._render_later([row])            # 卡片很多的时候，还在排队等着画
                WIN._on_task_updated(task)
                self.assertEqual((row.gate, max(o.res for o in row.video.options)), (gate, 2160 if got is info else 1440))
                kit.spin(lambda: not row.pending_render, why='画好')
            kit.spin(lambda: not WIN.notice.isVisibleTo(WIN), why='提示条收起来')
            video = row.video
            WIN._retry_failed()
            self.assertEqual((row.gate, [c.url[-1] for c in calls[2:]]), ('', ['9']))
            WIN._look_again(row.token)
            calls[-1].bad()
            kit.spin(lambda: row.state != 'parsing', why='没成')
            self.assertEqual((row.state, row.video is video, [o.res for o in row.video.options if o.kind == 'video'][0]), ('ok', True, 2160))
            calls[2].bad(self.GATE)
            kit.spin(lambda: new.state == 'error', why='没成')

    def test_found_out_then_repainted(self):
        """和上一条一样，下载那边已经查全了，界面还没收到消息，用户先换了「清晰度」预设、切换了「显示 HDR」，卡片重画了一遍：照样不算停着的，存着的也是新的。
        原来提示条一直写着「剩下的 1 个先停着」，重开以后还是低的"""
        self.addCleanup(WIN._set_preset, WIN.settings.preset)
        info = {**kit.fresh_info('unseen'), 'formats': [dict(f, quality=f['height'], url='https://a/new') for f in (*kit.fresh_info('douyin')['formats'][2:], kit._format(2160))]}

        def hdr():
            WIN.settings.show_hdr = not WIN.settings.show_hdr
            WIN.setting_changed('show_hdr')
        for name, change, back in (('换预设', lambda: WIN._set_preset('audio'), lambda: WIN._set_preset('best')), ('切换 HDR', hdr, hdr),
                                   ('改字幕语言', lambda: WIN.setting_changed('sub_langs'), lambda: None)):
            WIN._set_preset('best')
            kit.reset()
            row, = kit.parse('2/unseen')
            row.url = 'https://www.douyin.com/video/2'
            self.assertTrue(WIN._download_row(row.token))
            task, = WIN.manager.tasks
            with self.subTest(name), self.held_back() as calls, kit.expect('解析失败'):
                WIN._submit_urls(['https://www.douyin.com/video/9'])
                WIN._look_again(row.token)
                calls[0].bad(self.GATE)
                kit.spin(lambda: WIN.notice.isVisibleTo(WIN) and row.gate, why='停住')
                with mock.patch.object(core, 'extract', return_value=info):
                    WIN.manager._reparse(task, task.video.info, core._Logger())
                change()
                kit.spin(lambda: not WIN.notice.isVisibleTo(WIN), why='提示条收起来')
                self.assertEqual(row.gate, '')
                WIN._kept_io.submit(int).result()
                self.assertEqual(max(f['height'] for f in WIN._kept.one(row.sid)[1]['info']['formats']), 2160)
                back()
                WIN._on_task_updated(task)
        # 解析完要自动下载的，等着查到更高的；先剪了一段，剪的时候查到了，卡片也先重画过了：整条的照样接着下。原来一直不下
        WIN._set_preset('best')
        kit.reset()
        WIN._submit_urls(['https://example.com/unseen'], auto_download=True)
        kit.parsed()
        row, = WIN.rows.values()
        piece = core.DownloadTask(row.video, row.combo.currentData(), WIN.settings.download_dir)
        piece.section = (0, 3)
        WIN.task_row[piece.id] = row.token
        self.assertFalse(WIN.manager.tasks)
        WIN.manager.add(piece)
        WIN._on_task_updated(piece)
        self.assertEqual((WIN.manager.tasks, row.auto_download), ([piece], True))
        with mock.patch.object(core, 'extract', return_value=dict(info, id=row.video.info['id'])):
            WIN.manager._reparse(piece, piece.video.info, core._Logger())
        WIN._render_result(row)
        WIN._on_task_updated(piece)
        self.assertEqual(([t.option.res for t in WIN.manager.tasks if t is not piece], row.auto_download), ([2160], False))

    def test_good_one_is_not_looked_for_in_the_page(self):
        """解析好了的，自己点「重新解析」，网站这次不让读（403）、说不支持：原来的结果留着，不转去网页里找视频。原来先把卡片删了，又没找到，什么都没有了"""
        row, = kit.parse('video')
        video, cards = row.video, len(WIN.sniff_cards)
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._look_again(row.token)
            calls[0].bad(explain.Why('服务器拒绝访问 (403)', '怎么办', explain.SNIFF, 'example.com'))
            kit.spin(lambda: row.state != 'parsing', why='没成')
        self.assertEqual((WIN.rows.get(row.token) is row, row.state, row.video is video, len(WIN.sniff_cards)), (True, 'ok', True, cards))

    def test_gate_on_a_good_one(self):
        """查全了的，自己点「重新解析」，抖音要人机验证：原来的结果留着，提示条上给「去验证」，做完了接着解析它。卡片上没有别的地方可以点"""
        row, = kit.parse('video')
        row.url, video = 'https://www.douyin.com/video/7', row.video
        with self.held_back() as calls, kit.expect('解析失败'), mock.patch.object(login_ui, 'verify', side_effect=[False, True]) as asked:
            WIN._look_again(row.token)
            calls[0].bad(self.GATE)
            kit.spin(lambda: WIN.notice.isVisibleTo(WIN), why='提示条')
            self.assertEqual((row.state, row.video is video, WIN.notice.label.text(), WIN.notice.btn.text()), ('ok', True, '这次没查成：抖音要求人机验证', '去验证'))
            kit.spin()
            WIN.notice.btn.click()              # 没做完就关了
            self.assertEqual(len(calls), 1)
            WIN._look_again(row.token)
            calls[1].bad(self.GATE)
            kit.spin(lambda: WIN.notice.isVisibleTo(WIN), why='提示条')
            WIN.notice.btn.click()
            self.assertEqual(([c.url for c in calls[2:]], [c.args[1:3] for c in asked.call_args_list], WIN.notice.isVisibleTo(WIN)), ([row.url], [(row.url, self.PAGE)] * 2, False))

    def test_note_about_a_good_one(self):
        """上一条那个「去验证」：没点它，自己又解析成了、把卡片移除了，就收起来，不然点了还会再解析一次；两张一起重新解析的也有；提示条上正说着别的网站停住了几个，不盖掉它：盖掉就再也不回来，停着的没有地方点了"""
        def rows():
            kit.reset()
            out = kit.parse('1/video', '2/video')
            for i, r in enumerate(out):
                r.url = f'https://www.douyin.com/video/{i}'
            return out
        up = lambda: WIN.notice.isVisibleTo(WIN) and WIN.notice.label.text()           # noqa: E731
        said, kuaishou = '这次没查成：抖音要求人机验证', dataclasses.replace(self.GATE, head='快手要求人机验证', site='kuaishou.com')
        with kit.expect('解析失败'):
            for name, then in (('又解析了', lambda row: WIN._look_again(row.token)), ('移除了', lambda row: WIN._remove_result(row.token)), ('都清空了', lambda row: WIN._clear_results())):
                row, _other = rows()
                with self.subTest(name), self.held_back() as calls:
                    WIN._look_again(row.token)
                    calls[0].bad(self.GATE)
                    kit.spin(lambda: up() == said, why='提示条')
                    then(row)
                    kit.spin()
                    self.assertFalse(up())
            both = rows()
            with self.held_back() as calls:
                WIN._look_again(*[r.token for r in both])
                calls[0].begin()
                calls[0].bad(self.GATE)
                kit.spin(lambda: up(), why='两张一起的')
                self.assertEqual((up(), WIN.notice.btn.text(), [r.state for r in both]), (said, '去验证', ['ok'] * 2))
            row, _other = rows()
            with self.held_back() as calls, mock.patch.object(login_ui, 'verify', return_value=True):
                WIN._submit_urls(['https://v.kuaishou.com/a', 'https://v.kuaishou.com/b'])
                calls[0].begin()
                calls[0].bad(kuaishou)
                kit.spin(lambda: up() == '快手要求人机验证，剩下的 1 个先停着', why='快手停住')
                WIN._look_again(row.token)
                calls[-1].bad(self.GATE)
                kit.spin(lambda: row.state == 'ok', why='抖音那张没查成')
                self.assertEqual((up(), WIN.toast._text), ('快手要求人机验证，剩下的 1 个先停着', said))
                # 快手的做完验证、都接着来了，提示条收起来：再说抖音那一张，不然没有地方点「去验证」
                WIN.notice.btn.click()
                kit.spin(lambda: up() == said, why='说抖音那一张')
                # 正说着它，快手又停住了：盖住它，好了再说一次。用户自己关掉的，不再弹
                WIN._submit_urls(['https://v.kuaishou.com/c', 'https://v.kuaishou.com/d'])
                calls[-2].begin()
                calls[-2].bad(kuaishou)
                kit.spin(lambda: '快手' in (up() or ''), why='快手又停住')
                WIN.notice.btn.click()
                kit.spin(lambda: up() == said, why='再说一次')
                WIN.notice.hide()
                WIN._update_res_label()
                kit.spin()
                self.assertFalse(up())
            # 快手那条是用户自己关掉的，抖音这张还没说过：也说出来。同一个网站停住了的，停住的那条上就有「去验证」，做完了不再单独说这一张
            for site, name in (('v.kuaishou.com', '快手'), ('www.douyin.com/video', '抖音')):
                row, _other = rows()
                with self.subTest(site), self.held_back() as calls:
                    WIN._submit_urls([f'https://{site}/{n}' for n in (77, 78)])
                    calls[0].begin()
                    calls[0].bad(kuaishou if name == '快手' else self.GATE)
                    kit.spin(lambda name=name: name in (up() or ''), why='停住')
                    WIN._look_again(row.token)
                    calls[-1].bad(self.GATE)
                    kit.spin(lambda: row.state == 'ok', why='抖音那张没查成')
                    WIN.notice.hide()
                    WIN._update_res_label()
                    kit.spin()
                    self.assertEqual(up(), said if name == '快手' else False)

    def test_looked_at_go_on_too(self):
        """「再查画质」的和新粘贴的一起停住：点「继续解析」都接着来。不然新的都好了，提示条还写着「剩下的几个先停着」，又没有地方点"""
        rows = kit.parse('1/unseen', '2/unseen', '3/unseen')
        for i, r in enumerate(rows):
            r.url = f'https://www.douyin.com/video/{i}'
        with self.held_back() as calls, kit.expect('解析失败'):
            WIN._look_again(*[r.token for r in rows])
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in (8, 9)])
            calls[0].begin()
            calls[0].bad(self.GATE)
            kit.spin(lambda: WIN.notice.label.text() == '抖音要求人机验证，剩下的 4 个先停着', why='停住')
            kit.toggle_parse()
            self.assertEqual(sorted(c.url[-1] for c in calls[5:]), [*'1289'])
            for c in calls[5:]:
                c.bad()
            kit.spin(lambda: not WIN.notice.isVisibleTo(WIN), why='提示条收起来')
            WIN._look_again(*[r.token for r in rows])           # 新粘贴的是用户自己停的，也一样
            calls[9].bad(self.GATE)
            kit.spin(lambda: WIN.notice.label.text() == '抖音要求人机验证，剩下的 2 个先停着', why='又停住')
            WIN._submit_urls(['https://www.douyin.com/video/7'])
            kit.toggle_parse()
            kit.toggle_parse()
            self.assertEqual(sorted(c.url[-1] for c in calls[13:]), [*'127'])

    def test_second_wave_is_told(self):
        """分享页先拦住了一小批，用户看到了、把提示条关了，让信息在手里的接着解析。后来播放入口也要验证，剩下的大半一起停住：要再说一次"""
        from app import extractors as ex
        with (self.held_back() as calls, kit.expect('解析失败'), mock.patch.object(ex, '_known_douyin_item', lambda n: dict(video={}) if n > '2' else None),
              mock.patch.object(ex._douyin_pace, 'entry', 0.0)):
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(6)])
            rows = list(WIN.rows.values())
            calls[0].begin()
            calls[0].bad(self.GATE)
            kit.spin(lambda: WIN.notice.isVisibleTo(WIN) and WIN.notice.label.text() == '抖音要求人机验证，剩下的 2 个先停着', why='分享页')
            WIN.notice.hide()
            ex._douyin_pace.entry = time.monotonic() + 90
            calls[3].begin()
            calls[3].bad(self.GATE)
            kit.spin(lambda: rows[5].held, why='播放入口')
            kit.spin(lambda: WIN.notice.isVisibleTo(WIN) and WIN.notice.label.text() == '抖音要求人机验证，剩下的 5 个先停着', why='再说一次')

    def test_stopped_note_goes_away(self):
        """底下那句「剩下的 N 个先停着」：停着的都移除了、清空了、登录好了自己接着来，就收起来"""
        shown = lambda: WIN.notice.isVisibleTo(WIN)         # noqa: E731
        for how in ('移除', '清空', '登录'):
            kit.reset()
            with self.subTest(how), self.held_back() as calls, kit.expect('解析失败'):
                WIN._submit_urls(['https://www.iesdouyin.com/share/video/9/', *(f'https://www.douyin.com/video/{n}' for n in range(3))])
                first, *rest = WIN.rows.values()
                calls[0].begin()
                calls[0].bad(self.GATE)
                kit.spin(lambda: first.state == 'error', why='第一个没成')
                self.assertEqual((shown(), [r.held for r in rest]), (True, [True] * 3))
                for r in rest[:2] if how == '移除' else ():
                    WIN._remove_result(r.token)
                kit.spin()
                self.assertTrue(shown())
                if how == '移除':
                    WIN._remove_result(rest[2].token)
                elif how == '清空':
                    WIN._clear_results()
                else:
                    WIN._after_site_login(types.SimpleNamespace(key='bilibili.com'))
                    self.assertEqual(len(calls), 4)
                    WIN._after_site_login(types.SimpleNamespace(key='douyin.com'))
                    self.assertEqual(len(calls), 8)
                kit.spin(lambda: not shown(), why='收起来')

    def test_too_often_on_a_second_look(self):
        """一起「再查画质」时网站说太频繁：没轮到的变回原来的结果。没有「继续解析」可点，不能叫人去点它"""
        rows, said, busy = kit.parse(*[f'{n}/unseen' for n in range(4)]), [], explain.Why('解析得太频繁，被网站拦下了（412）')
        for i, r in enumerate(rows):
            r.url = f'https://www.bilibili.com/video/BV{i}'
        with self.held_back() as calls, mock.patch.object(WIN, 'notify', side_effect=lambda text, *_a, **_k: said.append(text)), kit.expect('解析失败'):
            WIN._look_again(*[r.token for r in rows])
            for c in calls[:2]:
                c.begin()
                c.bad(busy)
            kit.spin(lambda: all(r.state == 'ok' for r in rows), why='都变回原来的')
            self.assertEqual((said, WIN.notice.isVisibleTo(WIN)), ([f'这次没查成：{busy.head}', f'这次没查成：{busy.head}，剩下的 2 个先不查了'], False))
            for i, r in enumerate(rows):                        # 正在查的那个随后说要人机验证：没轮到的也是在等它，做完了一起接着查
                r.url = f'https://www.douyin.com/video/{i}'
                r.video.info['formats'][-1]['vd_unconfirmed'] = 'timeout'
            WIN._look_again(*[r.token for r in rows])
            for c in calls[4:7]:
                c.begin()
            for c, why in zip(calls[4:7], (self.BUSY, self.BUSY, self.GATE)):
                c.bad(why)
            kit.spin(lambda: all(r.state == 'ok' for r in rows), why='又都变回原来的')
            self.assertEqual((WIN.notice.label.text(), [r.held for r in rows], all(r.video for r in rows)), ('抖音要求人机验证，剩下的 1 个先停着', [False] * 4, True))
            with mock.patch.object(login_ui, 'verify', lambda *_a: True):
                WIN.notice.btn.click()
            self.assertEqual([c.url for c in calls[8:]], [r.url for r in rows[2:]])

    def test_every_video_in_one_link(self):
        """一条推文里有好几个视频，加进来时说了解析完自动下载：每一个都下，不是只下第一个"""
        video = kit.parse('video')[0].video
        both = [dataclasses.replace(video, info={**video.info, 'id': f'{video.info["id"]}-{n}'}) for n in range(2)]
        for auto in (True, False):
            kit.reset()
            with self.subTest(auto=auto), self.held_back() as calls:
                WIN._submit_urls(['https://example.com/two'], auto_download=auto, from_collection=True)
                for v in both:
                    calls[0].ok(v)
                kit.spin(lambda: len(WIN.rows) == 2 and len(WIN.manager.tasks) == 2 * auto, why='都解析出来')
                self.assertEqual([(r.state, r.from_collection, bool(r.auto_download)) for r in WIN.rows.values()], [('ok', True, False)] * 2)

    def test_looked_again_and_got_less(self):
        """「再查一次」还是没查到，抖音这次给的又比原来少：留着原来的"""
        url, less = 'https://example.com/unseen', {**kit.fresh_info('unseen'), 'formats': [{**kit._format(720), 'vd_unconfirmed': 'timeout'}]}
        said = []
        with mock.patch.dict(kit.INFOS), mock.patch.object(WIN, 'notify', side_effect=lambda text, *_a, **_k: said.append(text)):
            row, = kit.parse('unseen')
            before = row.video
            kit.INFOS['unseen'] = less
            WIN._look_again(row.token)
            kit.parsed()
            self.assertEqual((row.video is before, row.combo.currentData().res), (True, 1080))
            self.assertIn('还是没查到', said[-1])
            kit.INFOS['unseen'] = {**less, 'formats': [kit._format(720)]}        # 查成了，就这么多：照新的
            WIN._look_again(row.token)
            kit.parsed()
            self.assertEqual(row.combo.currentData().res, 720)
            kit.INFOS['unseen'] = {**less, 'formats': [{**kit._format(1080), 'dynamic_range': 'HDR10', 'vd_unconfirmed': 'timeout'}]}
            kit.reset()
            row, = kit.parse('unseen')                          # 只有 HDR 的，查的时候关掉了「显示 HDR」：这次给了普通的，低一些也用这次的
            kit.INFOS['unseen'] = less
            with mock.patch.object(WIN.settings, 'show_hdr', False):
                WIN.setting_changed('show_hdr')
                self.assertTrue(row.video.options)
                WIN._look_again(row.token)
                kit.parsed()
                self.assertEqual([o.tag for o in row.video.options if o.kind == 'video'], ['720p'])
            WIN.setting_changed('show_hdr')
            kit.reset()
            kit.INFOS['unseen'] = less                          # 头一次就这么少：有多少列多少
            row, = kit.parse('unseen')
            self.assertEqual((row.url, row.combo.currentData().res), (url, 720))

    def test_looked_again_and_learned_how_sharp(self):
        """原来不知道作者传的有多清楚，重新解析知道了是 4K，可是这次只给了 720p、还要人机验证：1080p 的留着，同时写上「作者传的是 4K」、给「去验证」。已经和作者传的一样清楚的不写"""
        plain = {**kit.fresh_info('unseen'), 'formats': [dict(kit._format(720), quality=720), dict(kit._format(1080), quality=1080, format_id='original', format_note='原画')]}
        del plain['vd_source_side']
        for side, want in ((2160, 'verify'), (1080, '')):
            kit.reset()
            with self.subTest(side), mock.patch.dict(kit.INFOS, unseen=plain):
                row, = kit.parse('unseen')
                before = row.video
                self.assertEqual(core.unseen(before.info), '')
                kit.INFOS['unseen'] = {**plain, 'vd_source_side': side, 'formats': [dict(kit._format(720), quality=720, vd_unconfirmed='verify', vd_gate=self.PAGE)]}
                WIN._look_again(row.token)
                kit.parsed()
                self.assertEqual((row.video is before, row.combo.currentData().res, core.unseen(row.video.info), core.gate(row.video.info)), (True, 1080, want, self.PAGE if want else ''))
                self.assertEqual(any('作者传的是 4K' in x.text() for x in row.card.body.findChildren(QLabel)), bool(want))
                self.assertEqual((row.combo.currentText().split(' · ')[0:2][:1 + bool(want)], row.combo.currentData().tag), (['1080p', '原画未确认'] if want else ['原画 1080p'], '原画1080p'))         # 作者传的是 4K，1080p 的就不是原画了；存下来的叫法照旧

    def test_all_done_only_once(self):
        """排着队一个一个解析、一个一个下：都完了才说「全部下载完成」，不是每下好一个就说一次、响一声、打开一次文件夹"""
        said = []
        urls = [f'https://example.com/{i}/{k}' for i, k in enumerate(('video', 'gone', 'unseen'))]
        video, unseen = (kit.parse(x)[0].video for x in ('video', 'unseen'))
        kit.reset()
        with (self.held_back() as calls, kit.expect('解析失败'), mock.patch.object(WIN, '_open_dir') as opened, mock.patch.object(WIN.settings, 'open_dir_when_done', True),
              mock.patch.object(WIN, 'notify', side_effect=lambda text, *_a, **_k: said.append(text))):
            def finish():
                task = WIN.manager.tasks[-1]
                task.status = core.RUNNING
                WIN._on_task_updated(task)
                task.status = core.DONE
                WIN._on_task_updated(task)
                kit.spin()

            def done():
                return [x for x in said if x.startswith('全部下载完成')], opened.call_count
            WIN._submit_urls(urls, auto_download=True)
            calls[0].ok(video)
            kit.spin(lambda: WIN.manager.tasks, why='开始下第一个')
            finish()
            self.assertEqual(done(), ([], 0))                   # 还有两个在排队
            calls[2].ok(unseen)                                 # 没查到更清楚的：先不下
            kit.spin(lambda: [r.state for r in WIN.rows.values()].count('ok') == 2, why='第三个')
            self.assertEqual(done(), ([], 0))
            calls[1].bad()
            kit.spin(lambda: done()[1], why='最后一个没解析成功，也算完了')
            self.assertEqual(done(), (['全部下载完成，共 1 个，还有 1 个没查到更高的清晰度，先没下'], 1))
            kit.reset()
            said.clear()
            WIN._submit_urls(urls[:1], auto_download=True)      # 没有别的了：照旧说一次
            calls[-1].ok(video)
            kit.spin(lambda: WIN.manager.tasks, why='开始下')
            finish()
            self.assertEqual(done(), (['全部下载完成，共 1 个'], 2))
            for skip in (False, True):                          # 下一个解析好、正要开始下的那一下不算完。它下载过了，不用再下的话才算
                kit.reset()
                said.clear()
                shown = opened.call_count
                WIN._submit_urls(urls[::2], auto_download=True)
                calls[-2].ok(video)
                kit.spin(lambda: WIN.manager.tasks, why='开始下第一个')
                finish()
                with mock.patch.object(WIN, '_download_row', return_value=False) if skip else contextlib.nullcontext():
                    calls[-1].ok(video)
                    kit.spin(lambda: [r.state for r in WIN.rows.values()] == ['ok'] * 2, why='第二个')
                    kit.spin()
                if not skip:
                    self.assertEqual(done(), ([], shown))
                    finish()
                self.assertEqual(done(), ([f'全部下载完成，共 {2 - skip} 个'], shown + 1))
            for first in (True, False):                         # 网站要人机验证，后面的停住了：下好的照样说完了，还停着几个也说。先下完还是先停住都一样
                kit.reset()
                said.clear()
                shown = opened.call_count
                WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(4)], auto_download=True)
                calls[-4].ok(video)
                kit.spin(lambda: WIN.manager.tasks, why='开始下第一个')
                if first:
                    finish()
                    self.assertEqual(done(), ([], shown))
                calls[-3].begin()
                calls[-3].bad(self.GATE)
                kit.spin(lambda: [r.held for r in WIN.rows.values()] == [False, False, True, True], why='后面的停住')
                if not first:
                    finish()
                self.assertEqual(done(), (['全部下载完成，共 1 个，还有 2 个先停着，没解析'], shown + 1))

    def test_many_from_one_site(self):
        """一次加进来很多个：同一个网站的排队，卡片上写着前面还有几个；单个的不排"""
        with mock.patch.object(WIN.settings, 'parse_gap', 30), mock.patch.object(WIN.parser, 'submit') as submit:
            WIN._submit_urls(['https://example.com/video'])
            WIN._submit_urls([f'https://a.example.com/{i}' for i in range(3)] + ['https://other.net/1'])
            self.assertEqual([c.kwargs['line'] for c in submit.call_args_list], [('', 0)] + [('example.com', 3)] * 3 + [('', 0)])
        kit.reset()
        with mock.patch.object(WIN.settings, 'parse_gap', 30):
            WIN._submit_urls([f'https://example.com/{i}/video' for i in range(3)])
            kit.spin(lambda: any('秒后' in r.status_text for r in WIN.rows.values()), why='排上队')
            texts = [r.status_text for r in WIN.rows.values()]
            self.assertRegex(texts[1], '^[0-9]+ 秒后开始解析$')
            self.assertEqual(texts[2], '排队中，前面还有 1 个')
            WIN._clear_results()                                # 清空：排着的也不解析了
            kit.spin(lambda: not WIN.parser._lines, why='队伍散了')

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
            asked = []                          # 打开是人机验证的：自己做完，重新查找
            nothing = explain.Why('这个网站要先做人机验证', '怎么办', explain.VERIFY, 'abc.com')
            kit.SNIFFED.clear()
            card = WIN.sniff_start('https://abc.com/v/1')
            kit.spin(lambda: card.state in ('stopped', 'failed'), why='找完')
            self.assertEqual((card.login_btn.isVisibleTo(card), card.login_btn.text()), (True, '去验证'))
            cards = len(WIN.sniff_cards)
            with mock.patch.object(login_ui, 'verify', lambda _w, url, *_a: asked.append(url) or len(asked) > 1):
                card.login_btn.click()
                self.assertIn(card, WIN.sniff_cards)
                card.login_btn.click()
            self.assertEqual((asked, card in WIN.sniff_cards, len(WIN.sniff_cards)), (['https://abc.com/v/1'] * 2, False, cards))
            kit.spin(lambda: all(x.state in ('stopped', 'failed') for x in WIN.sniff_cards), why='又找完')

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
        kit.reset()                                             # 一条推文里有好几个视频，第一个已经在下了：后面才解析出来的也不再自己下
        both = [dataclasses.replace(row.video, info={**row.video.info, 'id': str(n)}) for n in range(2)]
        with self.held_back() as calls:
            WIN._submit_urls(['https://example.com/two'], auto_download=True)
            calls[0].ok(both[0])
            kit.spin(lambda: WIN.manager.tasks, why='开始下第一个')
            kit.step(WIN._cancel_all, click('全部取消'))
            calls[0].ok(both[1])
            kit.spin(lambda: len(WIN.rows) == 2, why='第二个')
            kit.spin()
        self.assertEqual([t for t in WIN.manager.tasks if t.video is both[1]], [])
        kit.reset()                                             # 没查到更高的清晰度、先没下的：也管，卡片上那句话跟着变
        said = []
        with mock.patch.object(WIN.settings, 'preset', 'best'):
            WIN._submit_urls(['https://example.com/unseen'], auto_download=True)
            kit.parsed()
            row, = WIN.rows.values()
            hint = lambda: ' '.join(x.text() for x in row.card.body.findChildren(QLabel))        # noqa: E731
            self.assertIn('先不自动下载', hint())

            def act(d):
                said.append(' '.join(x.text() for x in d.findChildren(QLabel)))
                next(b for b in d.findChildren(QPushButton) if b.text() == '全部取消').click()
            kit.step(WIN._cancel_all, (ui.Dialog, act))
            kit.spin()
            self.assertEqual((row.auto_download, '先不自动下载' in hint()), (False, False))
        self.assertIn('没查到更高清晰度的 1 个', said[0])
        self.assertNotIn('还在解析的', said[0])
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

    def test_comments_that_need_a_person(self):
        """转到后台的评论停在人机验证上：再点一次「评论」，回到原来的窗口，还能点「去验证」。上次抓了一半停在验证上的，软件重开了也给"""
        dialog, url = comment_ui.CommentDialog, kit.INFOS['douyin']['webpage_url']
        said = '抖音要求人机验证，已经停下。点「去验证」自己做一下再抓，或者过一个小时左右再试'

        def first(a):
            a.running = True
            a.close()
            with mock.patch.object(WIN, 'notify') as notify:
                a._on_failed(said, url)
            self.assertIn('人机验证', notify.call_args.args[0])
            WIN.open_comments(url, '甲')
            self.assertTrue(a.isVisible() and a.verify_btn.isVisibleTo(a) and said in a.status.text())
            a._on_failed('没有网络')                # 别的原因停下的，和原来一样，重新开一个
            a.close()
            kit.step(lambda: WIN.open_comments(url, '甲'), (dialog, lambda b: self.assertIsNot(b, a)))
        kit.step(lambda: WIN.open_comments(url, '甲'), (dialog, first))
        for stopped, want in ((said, url), ('抖音没有继续给', ''), ('', '')):
            prev = {'files': {'csv': 'x'}, 'out_dir': '', 'n_main': 9, 'stopped': stopped, 'time': 1}
            WIN._comment_dialogs.clear()
            with mock.patch.object(comment_ui.comments, 'last_export', lambda _url: prev):
                kit.step(lambda: WIN.open_comments(url, '甲'), (dialog, lambda b: self.assertEqual((b.verify, b.verify_btn.isVisibleTo(b)), (want, bool(want)))))

    def test_paused_lets_the_computer_sleep(self):
        with self.held_back(), mock.patch.object(gui.proc_job, 'stay_awake') as awake:
            WIN._submit_urls(['https://example.com/video'])
            for want in (1, 0):
                WIN._awake_at = -99
                awake.reset_mock()
                WIN._refresh_status()
                self.assertEqual(awake.call_count, want)
                kit.toggle_parse()

    def test_computer_stays_awake(self):
        """抓评论、排着队一个一个解析，都没有下载速度，常常要很久：电脑不能自己睡着。都做完了就不再拦着"""
        told = []

        def look():
            WIN._awake_at = -99
            told.clear()
            WIN._refresh_status()
            return len(told)
        row, = kit.parse('douyin')
        with mock.patch.object(gui.proc_job, 'stay_awake', lambda: told.append(1)):
            self.assertEqual(look(), 0)
            with mock.patch.object(row, 'state', 'parsing'):
                self.assertEqual(look(), 1)
            with mock.patch.object(WIN, '_comment_dialogs', [types.SimpleNamespace(running=False), types.SimpleNamespace(running=True)]):
                self.assertEqual(look(), 1)
            self.assertEqual(look(), 0)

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

    def test_new_download_visible_when_returning(self):
        """下载页上次翻到底，添加视频或网盘任务后回来，首行直接可见。单纯刷新进度不抢走当前位置。"""
        old = [kit.download(core.PAUSED) for _ in range(12)]
        WIN.nav_tasks.click()
        kit.spin()
        area = WIN.pages['tasks'].findChild(ui.SmoothScrollArea)
        bar = area.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        for kind, make, views in [('视频', lambda: kit.download(core.PAUSED), WIN.task_views),
                                  ('网盘', kit.pan_batch, WIN.pan_views)]:
            with self.subTest(kind):
                bar.setValue(bar.maximum())
                first = WIN.task_list.itemAt(0).widget()
                WIN._on_task_updated(old[0])
                WIN._go('parse')
                WIN.nav_tasks.click()
                kit.spin()
                self.assertGreater(bar.value(), 0)
                WIN._go('parse')
                added = make()
                WIN.nav_tasks.click()
                kit.spin()
                self.assertIs(WIN.task_list.itemAt(0).widget(), views[added.id])
                self.assertIs(WIN.task_list.itemAt(1).widget(), first)
                self.assertEqual(bar.value(), 0)

    def test_compact_downloads_newest_first(self):
        row, = kit.parse('video')
        for option in row.video.options[:2]:
            task = core.DownloadTask(row.video, option, kit.SAVE)
            task.status = core.PAUSED
            WIN.task_row[task.id] = row.token
            WIN.manager.restore(task)
        kit.spin()
        self.assertEqual(row.card.tasks.count(), 2)
        card = kit.pan_card()
        for n in range(2):
            batch = WIN.pan_new_batch(card, card.provider, card.link, '', '网盘附件', kit.SAVE, [ENGINE.task(f'{n}.jpg')])
        kit.spin()
        self.assertEqual(card.lines.count(), 2)
        self.assertIs(card.lines.itemAt(0).widget(), WIN.pan_lines[batch.id])
        self.assertIs(row.card.tasks.itemAt(0).widget(), WIN.task_lines[task.id])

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

    @staticmethod
    def _mixed_gallery():
        images = [dict(p, live={'url': f'https://a/{n}.mp4'} if n != 2 else None)
                  for n, p in enumerate(kit.PICTURES[:3], 1)]
        with mock.patch.dict(kit.INFOS, mixed=dict(kit.INFOS['gallery'], vd_gallery=images)):
            row, = kit.parse('mixed')
        return row

    def test_gallery_save_outputs(self):
        """用三项多选覆盖所有组合。只显示当前组合的原图和压缩图，视频不压缩。"""
        row = self._mixed_gallery()
        labels = ['图片', '实况视频', '动态照片']
        combinations = ((3, 'gallery+live'), (1, 'gallery'), (5, 'gallery+image+motion'),
                        (4, 'gallery+motion'), (6, 'gallery+video+motion'), (2, 'gallery+video'),
                        (7, 'gallery+live+motion'))
        seen = set()
        for mask, base in combinations:
            kit.spin()

            def tick(i):
                return self._ks_btn(row.card.body, labels[i])

            for selected in (True, False):
                for i in range(3):    # 先勾再取消，至少留一种
                    if bool(mask & (1 << i)) == selected and tick(i).isChecked() != selected:
                        tick(i).click()
            self.assertEqual([tick(i).isChecked() for i in range(3)], [bool(mask & (1 << i)) for i in range(3)])
            if mask in (1, 2, 4):
                tick(mask.bit_length() - 1).click()
                self.assertTrue(tick(mask.bit_length() - 1).isChecked())
            expected = [base] + ([base + '+compressed'] if mask != 2 else [])
            menu = row.combo
            formats = [menu.itemData(i).format for i in range(menu.count()) if menu.itemData(i).kind == 'gallery']
            self.assertEqual(formats, expected)
            if mask in (2, 7):
                kit.look(row.card.body, 'gallery-live-outputs-' + str(mask))
            for fmt in expected:
                menu = row.combo
                idx = next(i for i in range(menu.count()) if menu.itemData(i).format == fmt)
                menu.setCurrentIndex(idx)
                menu.activated.emit(idx)
                WIN._render_result(row)
                self.assertEqual(row.combo.currentData().format, fmt)
                self.assertTrue(WIN._download_row(row.token))
                seen.add(fmt)
        self.assertEqual(len(seen), 13)
        self.assertEqual(seen, {task.option.format for task in WIN.manager.tasks})

    def test_gallery_save_picker(self):
        """静图不能只存视频。取消不动卡片，确认带上精确页码、压缩和保存组合。"""
        row = self._mixed_gallery()
        menu = row.combo
        i = next(i for i in range(menu.count()) if menu.itemData(i).format == 'gallery+live+compressed')
        menu.setCurrentIndex(i)
        menu.activated.emit(i)

        def only_video(d):
            self._ks_btn(d, '图片').click()
            d._none()
            d._flip(2)
            self.assertFalse(d.ok.isEnabled())
            d._flip(3)
            self.assertTrue(d.ok.isEnabled())
            self.assertIn('1 段', d.ok.text())

        def with_motion(d):
            only_video(d)
            self._ks_btn(d, '动态照片').click()
            small = self._ks_btn(d, '压缩图')
            self.assertTrue(small.isChecked())
            small.click()
            self.assertEqual(d.choices.option().format, 'gallery+video+motion')
            small.click()
            kit.look(d, 'gallery-picker-motion')
            d.ok.click()

        show = lambda: gallery_ui.open_picker(WIN, row.token)  # noqa: E731
        kit.step(show, (gallery_ui.GalleryPicker, only_video))
        self.assertIsNone(row.pick)
        self.assertEqual(row.picked, 'gallery+live+compressed')
        kit.step(show, (gallery_ui.GalleryPicker, with_motion))
        expected = ('gallery+video+motion+compressed', (2, 3))
        self.assertEqual((row.picked, row.pick), expected)
        task, = WIN.manager.tasks
        self.assertEqual((task.option.format, task.pick), expected)
        row.pick = (2,)
        WIN._render_result(row)
        kit.spin()
        self._ks_btn(row.card.body, '动态照片').click()
        self.assertEqual(row.combo.currentData().format, 'gallery+video')
        self.assertFalse(row.dl_btn.isEnabled())
        self.assertFalse(WIN._download_row(row.token, quiet=True))
        self._ks_btn(row.card.body, '图片').click()
        self.assertTrue(row.dl_btn.isEnabled())
        self.assertEqual(row.combo.currentData().format, 'gallery+live+compressed')

    def test_gallery_compression_pick(self):
        """默认取原图和实况。选择压缩后改选页、重画和加入下载，保留两项选择。"""
        images = [dict(p, live={'url': 'https://a/live.mp4'}) for p in kit.PICTURES[:3]]
        with mock.patch.dict(kit.INFOS, photos=dict(kit.INFOS['gallery'], vd_gallery=images)):
            row, = kit.parse('photos')
        self.assertEqual(row.combo.currentData().format, 'gallery+live')
        for fmt in ('gallery+live+compressed', 'gallery', 'gallery+compressed'):
            if fmt == 'gallery':
                kit.spin()
                self._ks_btn(row.card.body, '实况视频').click()
            index = next(i for i in range(row.combo.count()) if row.combo.itemData(i).format == fmt)
            row.combo.setCurrentIndex(index)
            row.combo.activated.emit(index)
            row.pick = (1, 3)
            WIN._render_result(row)
            self.assertEqual(row.combo.currentData().format, fmt)
            self.assertIn('所选 2 张图片', row.combo.currentText())
            self.assertEqual('2 段实况视频' in row.combo.currentText(), '+live' in fmt)
            self.assertTrue(WIN._download_row(row.token))
            task = next(t for t in WIN.manager.tasks if t.option.format == fmt)
            self.assertEqual(task.pick, (1, 3))
            self.assertFalse(WIN._download_row(row.token))

    def test_gallery_photo_movie_presets(self):
        """配乐照片默认合成视频，改分辨率保留手挑的压缩图，仅音频预设仍然选音轨。"""
        self.addCleanup(WIN._set_preset, WIN.settings.preset)
        photo = dict(kit.INFOS['gallery'], extractor_key='KuaishouShare', vd_photo_movie=True,
                     vd_gallery=kit.PICTURES[:1], formats=[
                         dict(kit.PICTURES[0], format_id='gallery'),
                         dict(format_id='music', url='https://a/clip.m4a', ext='m4a', vcodec='none', acodec='mp4a.40.2')])
        with mock.patch.dict(kit.INFOS, photo=photo):
            row, = kit.parse('photo')
        self.assertEqual(row.combo.currentData().convert, 'photo_movie')
        self.assertIn('MP4', row.combo.currentText())
        self.assertFalse(WIN._can_set_quality(row))
        self.assertTrue(WIN._download_row(row.token))
        self.assertEqual(WIN.manager.tasks[0].option.convert, 'photo_movie')
        compact = next(i for i in range(row.combo.count()) if row.combo.itemData(i).format == 'gallery+compressed')
        row.combo.setCurrentIndex(compact)
        row.combo.activated.emit(compact)
        WIN._set_preset('720')
        self.assertEqual(row.combo.currentData().format, 'gallery+compressed')
        self.assertTrue(WIN._download_row(row.token))
        WIN._set_preset('audio')
        self.assertEqual(row.combo.currentData().kind, 'audio')
        WIN._set_preset('mp3')
        self.assertEqual(row.combo.currentData().convert, 'mp3')
        WIN._set_preset('best')
        self.assertEqual(row.combo.currentData().convert, 'photo_movie')

    def test_kuaishou_gallery_actions(self):
        """缺实况时能补视频，打开作品只用官方作品编号。"""
        static = dict(kit.PICTURES[0], live=None)
        motion = dict(kit.PICTURES[1], live={'url': 'https://a/live.mp4'})
        base = dict(kit.INFOS['gallery'], extractor_key='KuaishouShare', vd_gallery=[static, static],
                    webpage_url='https://www.kuaishou.com/short-video/3aB456')
        with mock.patch.dict(kit.INFOS, photos=base):
            row, = kit.parse('photos')
        show, fill, extract = '打开快手作品', '补全实况', '提取本机实况'

        def buttons(**changes):
            if changes:
                row.video.info.update(changes)
                WIN._render_result(row)
                kit.spin()
            return {b.text(): b for b in kit.buttons(row.card.body) if b.text() in (show, fill, extract)}

        actions = buttons()
        self.assertEqual(set(actions), {show, fill})
        kit.look(row.card, 'kuaishou-actions')
        self.assertFalse(kit.OPENED)
        actions[show].click()
        self.assertEqual(kit.OPENED, [('openUrl', str(QUrl('https://m.gifshow.com/fw/photo/3aB456')))])
        buttons(title='实况动图')
        self.assertIn('网页未提供实况视频', core.short_summary(row.video.info, row.video.options, ''))
        self.assertFalse(any('网页未提供实况视频' in lab.text() for lab in row.card.body.findChildren(QLabel, 'meta')))
        self.assertEqual(sum('无法还原动态内容' in lab.text() for lab in row.card.body.findChildren(QLabel, 'st_warn')), 1)
        actions = buttons(vd_gallery=[motion, static], webpage_url='https://kuaishou.com/short-video/12345')
        self.assertEqual(set(actions), {show, fill})
        actions[show].click()
        self.assertEqual(kit.OPENED[-1], ('openUrl', str(QUrl('https://m.gifshow.com/fw/photo/12345'))))
        for bad in ('', 'https://www.kuaishou.com.evil.invalid/short-video/123', 'http://kuaishou.com/short-video/123',
                    'https://user@www.kuaishou.com/short-video/123', 'https://v.kuaishou.com/123',
                    'https://www.kuaishou.com/short-video/123%2F456', 'https://www.kuaishou.com/short-video/123/xyz'):
            self.assertEqual(set(buttons(webpage_url=bad)), {fill}, bad)
        self.assertFalse(buttons(webpage_url=base['webpage_url'], vd_gallery=[motion, motion]))
        self.assertEqual(set(buttons(vd_gallery=[static], vd_photo_movie=True, vd_still_soundtrack=True)), {show, fill})
        self.assertEqual(set(buttons(vd_still_soundtrack=False)), {fill})
        self.assertFalse(buttons(vd_photo_movie=False, extractor_key='TwitterPhoto'))

    @staticmethod
    def _ks_info(single=False):
        pictures = [dict(url=f'https://p.a.yximgs.com/ufile/atlas/x_{i}.jpg', ext='jpg', thumb=kit.PICTURES[i]['thumb'])
                    for i in range(1 if single else 3)]
        formats = [dict(pictures[0], format_id='gallery')]
        if single:
            formats.append(dict(format_id='music', url='https://a/s.m4a', ext='m4a', vcodec='none', acodec='aac'))
        return dict(extractor_key='KuaishouShare', title='实况样例', id='3xexample', vd_ks_photo_id='01234',
                    webpage_url='https://www.kuaishou.com/short-video/3xexample', vd_gallery=pictures,
                    formats=formats, vd_still_soundtrack=single, vd_photo_movie=single)

    def _ks_card(self, single=False):
        url = 'https://v.kuaishou.com/X1?from=test#private'
        info = self._ks_info(single)
        WIN._show_results()
        token = WIN._new_row(url)
        WIN._on_parsed(token, core.ParsedVideo(url, info, info['title'], '快手', 0, '', core.build_options(info)))
        kit.parsed()
        kit.settle()
        return WIN.rows[token]

    @staticmethod
    def _ks_btn(root, name='补全实况'):
        return next(b for b in kit.buttons(root) if b.text() == name)

    def test_kuaishou_supplement_local(self):
        """只补当前卡片，已选页、清晰度、收藏、历史和旧任务互不干扰。"""
        from PySide6.QtWidgets import QPlainTextEdit
        from app import ks_request
        from app.favorites_ui import FavoriteButton

        other, = kit.parse('video')
        body = other.card.body
        row = self._ks_card()
        row.card.body.findChild(FavoriteButton).click()
        kit.settle()
        self.assertTrue(WIN.favorites.contains(row.url))
        row.pick = (1, 3)
        WIN._render_result(row)
        menu = row.combo
        idx = next(i for i in range(menu.count()) if menu.itemData(i).format == 'gallery+compressed')
        menu.setCurrentIndex(idx)
        menu.activated.emit(idx)
        self.assertTrue(WIN._download_row(row.token))
        kit.settle()
        old = row.video
        before = (list(WIN.rows), WIN.history.parse_count(), WIN.history.count(), row.sid)
        payload = {'photoId': '3xexample', 'live_photo': [{'image': 'https://p.a.kwimgs.com/ufile/atlas/x_2.webp',
                                                         'video': 'https://v1-plat-fdl.wsukwai.com/ksc2/clip.mp4'}]}

        def local(dialog):
            editor = dialog.findChild(QPlainTextEdit)
            editor.setPlainText('https://tool.example/lookup')
            self._ks_btn(dialog).click()
            self.assertTrue(kit.shown(dialog))
            editor.setPlainText(json.dumps(dict(payload, photoId='wrong')))
            self._ks_btn(dialog).click()
            kit.spin(lambda: editor.isEnabled(), why='错误作品不得覆盖现有结果')
            self.assertIn('wrong', editor.toPlainText())
            self.assertIs(row.video, old)
            editor.setPlainText(json.dumps(payload))
            self._ks_btn(dialog).click()
            kit.spin(lambda: not kit.shown(dialog), why='应用本地清单')

        with mock.patch.object(ks_request, 'query') as request:
            kit.step(self._ks_btn(row.card.body).click, (ui.Dialog, local))
            kit.settle()
            request.assert_not_called()
        self.assertEqual((list(WIN.rows), WIN.history.parse_count(), WIN.history.count(), row.sid), before)
        self.assertIs(other.card.body, body)
        self.assertIs(WIN.manager.tasks[0].video, old)
        self.assertFalse(any(p.get('live') for p in old.info['vd_gallery']))
        self.assertEqual([i['live'] for i in core.gallery_items(row.video.info)], [False, False, True])
        self.assertEqual((row.pick, row.combo.currentData().format), ((1, 3), 'gallery+compressed'))
        self.assertIn('所选 2 张图片', row.combo.currentText())
        self.assertEqual(row.card.body.findChild(FavoriteButton).accessibleName(), '取消收藏')
        self.assertTrue(self._ks_btn(row.card.body).isVisible())
        self._ks_btn(row.card.body, '实况视频').click()
        self.assertEqual(row.combo.currentData().format, 'gallery+live+compressed')

    def test_kuaishou_supplement_confirm(self):
        """每次发送都确认目标和去参数后的短链。单图有了真视频就不再合成。"""
        from PySide6.QtWidgets import QPlainTextEdit
        from app import ks_request
        self._ks_preferences()
        row = self._ks_card(True)
        self.assertEqual(row.combo.currentData().convert, 'photo_movie')
        row.combo.activated.emit(row.combo.currentIndex())
        target = 'https://tool.example/lookup'
        short = 'https://v.kuaishou.com/X1'
        result = json.dumps({'extra': {'aweme_id': '01234'},
                             'live_photo': [{'video': 'https://v1-plat-fdl.wsukwai.com/ksc2/demo.mp4'}]})

        def check_send(confirm):
            fields = confirm.findChildren(QPlainTextEdit)
            self.assertTrue(all(f.isReadOnly() for f in fields))
            self.assertEqual([f.toPlainText() for f in fields], [target, short])
            QTest.keyClick(confirm, Qt.Key_Return)
            self.assertTrue(kit.shown(confirm))
            request.assert_not_called()
            self._ks_btn(confirm, '仅发送这一次').click()

        def fill(dialog):
            self._ks_btn(dialog, '自选接口').click()
            kit.spin()
            address = dialog.findChild(QLineEdit)
            self.assertTrue(kit.shown(address))
            self.assertFalse(self._ks_btn(dialog, '记住接口').isChecked())
            self.assertFalse(self._ks_btn(dialog, '自动补全实况').isChecked())
            address.setText(target+'?token=secret')
            self._ks_btn(dialog, '下一步').click()
            self.assertTrue(kit.shown(dialog))
            address.setText(target)
            kit.look(dialog, 'ks-endpoint')
            kit.step(self._ks_btn(dialog, '下一步').click, ui.Dialog)
            request.assert_not_called()
            kit.step(self._ks_btn(dialog, '下一步').click, (ui.Dialog, check_send))
            kit.spin(lambda: not kit.shown(dialog), why='应用自选接口返回的清单')

        with mock.patch.object(ks_request, 'query', return_value=result) as request:
            kit.step(self._ks_btn(row.card.body).click, (ui.Dialog, fill))
            request.assert_called_once_with(target, short)
        self.assertFalse(row.video.info.get('vd_photo_movie'))
        self.assertNotIn('tool.example', json.dumps(row.video.info))
        self.assertEqual(row.combo.currentData().format, 'gallery+live')
        self.assertFalse(any(b.text() == '补全实况' for b in kit.buttons(row.card.body)))

    def _ks_preferences(self):
        from app import ks_service, secure_store
        self.assertEqual(pathlib.Path(config.DATA).resolve(), pathlib.Path(kit.DATA).resolve())
        self.enterContext(mock.patch.object(secure_store, '_backend', (lambda b: b[::-1], lambda b: b[::-1])))
        self.addCleanup(ks_service.save, '', False)
        ks_service.save('', False)
        self.assertEqual(ks_service.load(), ('', False))

    def test_kuaishou_supplement_default(self):
        """初始内置地址可见。可以停用、清除，恢复必须确认。管理过程不访问接口。"""
        from app import ks_request, ks_service, secure_store
        self.assertEqual(pathlib.Path(config.DATA).resolve(), pathlib.Path(kit.DATA).resolve())
        self.enterContext(mock.patch.object(secure_store, '_backend', (lambda b: b[::-1], lambda b: b[::-1])))
        self.addCleanup(ks_service.save, '', False)
        builtin = ks_service.default_endpoint()
        self.assertEqual(ks_service.load(), (builtin, True))
        WIN._open_settings('network')
        panel = WIN.settings_panel
        self.addCleanup(lambda: kit.shown(panel) and panel.close_panel())
        kit.spin()
        manage = self._ks_btn(panel, '管理接口…')

        def disable(d):
            self.assertEqual(d.findChild(QLineEdit).text(), builtin)
            text = ' '.join(l.text() for l in d.findChildren(QLabel))
            for word in ('第三方', 'BugPk', '普通', 'IP', '更新'):
                self.assertIn(word, text)
            self._ks_btn(d, '自动补全实况').click()
            self._ks_btn(d, '保存').click()

        def restore(d):
            self._ks_btn(d, '恢复默认').click()
            self.assertEqual(d.findChild(QLineEdit).text(), builtin)
            self.assertTrue(self._ks_btn(d, '自动补全实况').isChecked())
            self.assertEqual(ks_service.load(), ('', False))
            kit.step(self._ks_btn(d, '保存').click, (ui.Dialog, lambda c: self._ks_btn(c, '保存并开启').click()))

        with mock.patch.object(ks_request, 'query') as request:
            kit.step(manage.click, (ui.Dialog, disable))
            self.assertEqual(ks_service.load(), (builtin, False))
            kit.step(manage.click, (ui.Dialog, lambda d: self._ks_btn(d, '清除接口').click()))
            self.assertEqual(ks_service.load(), ('', False))
            kit.step(manage.click, (ui.Dialog, restore))
            self.assertEqual(ks_service.load(), (builtin, True))
            request.assert_not_called()

    def test_kuaishou_supplement_settings(self):
        """主动记住只供手动复用；自动要再同意，换地址撤销旧授权，设置可关、可清除。"""
        from app import ks_request, ks_service
        self._ks_preferences()
        address = 'https://tool.example/lookup'
        other = 'https://next.example/path'
        row = self._ks_card(True)
        result = json.dumps({'photoId': '3xexample', 'live_photo': [{'video': 'https://v1-plat-fdl.wsukwai.com/ksc2/a.mp4'}]})

        def choose(dialog):
            self._ks_btn(dialog, '自选接口').click()
            kit.spin()
            dialog.findChild(QLineEdit).setText(address)
            self._ks_btn(dialog, '记住接口').click()
            self.assertFalse(self._ks_btn(dialog, '自动补全实况').isChecked())
            kit.step(self._ks_btn(dialog, '下一步').click,
                     (ui.Dialog, lambda d: self._ks_btn(d, '发送并记住').click()))
            kit.spin(lambda: not kit.shown(dialog), why='记住接口')

        def authorize(dialog):
            self.assertIn('普通', dialog.text.text())
            self.assertIn('IP', dialog.text.text())
            self.assertIn('重试', dialog.text.text())
            self._ks_btn(dialog, '保存并开启').click()

        def allow(dialog):
            self.assertEqual(dialog.findChild(QLineEdit).text(), address)
            self._ks_btn(dialog, '自动补全实况').click()
            kit.step(self._ks_btn(dialog, '保存').click, ui.Dialog)
            self.assertEqual(ks_service.load(), (address, False))
            kit.step(self._ks_btn(dialog, '保存').click, (ui.Dialog, authorize))

        def change(dialog):
            toggle = self._ks_btn(dialog, '自动补全实况')
            self.assertTrue(toggle.isChecked())
            dialog.findChild(QLineEdit).setText(other)
            self.assertFalse(toggle.isChecked())
            self._ks_btn(dialog, '保存').click()

        with mock.patch.object(ks_request, 'query', return_value=result) as request:
            kit.step(self._ks_btn(row.card.body).click, (ui.Dialog, choose))
            self.assertEqual(ks_service.load(), (address, False))
            WIN._open_settings('network')
            panel = WIN.settings_panel
            self.addCleanup(lambda: kit.shown(panel) and panel.close_panel())
            kit.spin()
            manage = self._ks_btn(panel, '管理接口…')
            kit.step(manage.click, (ui.Dialog, allow))
            self.assertEqual(ks_service.load(), (address, True))
            kit.step(manage.click, (ui.Dialog, change))
            self.assertEqual(ks_service.load(), (other, False))
            kit.step(manage.click, (ui.Dialog, lambda d: self._ks_btn(d, '清除接口').click()))
            self.assertEqual(ks_service.load(), ('', False))
            self.assertEqual(request.call_count, 1)

    def test_kuaishou_supplement_grant_and_revoke(self):
        """首次勾选自动补全需确认。手动失败能重试。下一条自动处理，等待时撤销不应用旧结果。"""
        from app import ks_request, ks_service, ks_live_ui
        self._ks_preferences()
        address = 'https://tool.example/lookup'
        result = json.dumps({'photoId': '3xexample', 'live_photo': [{'video': 'https://v1-plat-fdl.wsukwai.com/ksc2/a.mp4'}]})
        row = self._ks_card(True)

        def agree(dialog):
            self.assertIn('普通', dialog.text.text())
            self.assertIn('IP', dialog.text.text())
            self._ks_btn(dialog, '发送并开启自动补全').click()

        def accept(dialog):
            self._ks_btn(dialog, '自选接口').click()
            kit.spin()
            self._ks_btn(dialog, '自动补全实况').click()
            dialog.findChild(QLineEdit).setText(address)
            self.assertTrue(self._ks_btn(dialog, '自动补全实况').isChecked())
            self.assertTrue(self._ks_btn(dialog, '记住接口').isChecked())
            launch = self._ks_btn(dialog, '下一步')
            kit.step(launch.click, ui.Dialog)
            self.assertEqual(ks_service.load(), ('', False))
            query.assert_not_called()
            kit.step(launch.click, (ui.Dialog, agree))
            kit.spin(launch.isEnabled, why='失败后允许手动重试')
            self.assertEqual(query.call_count, 1)
            self.assertEqual(ks_service.load(), (address, True))
            self.assertEqual(dialog.findChild(QLineEdit).text(), address)
            kit.step(launch.click, (ui.Dialog, agree))
            kit.spin(lambda: not kit.shown(dialog), why='手动重试成功')

        with mock.patch.object(ks_request, 'query', side_effect=[ValueError('暂时不可用'), result]) as query:
            kit.step(self._ks_btn(row.card.body).click, (ui.Dialog, accept))
            self.assertEqual(query.call_count, 2)
        WIN._clear_results()
        url = 'https://v.kuaishou.com/ksfront'
        with mock.patch.dict(kit.INFOS, ksfront=self._ks_info(True)), mock.patch.object(ks_request, 'query', return_value=result) as query:
            WIN._clip_text = url
            WIN._parse_clip()
            kit.parsed()
            row, = WIN.rows.values()
            self.assertEqual(row.combo.currentData().format, 'gallery+live')
            query.assert_called_once()
            self.assertEqual(query.call_args.args, (address, url))
            WIN._clear_results()
            started, release = threading.Event(), threading.Event()

            def wait(*_args, **_kwargs):
                started.set()
                release.wait(6)
                return result

            query.side_effect = wait
            kit.paste(url)
            try:
                kit.spin(started.is_set, why='缓存命中等待自动补全')
                ks_live_ui._store(WIN, address, False)
            finally:
                release.set()
            kit.parsed()
            row, = WIN.rows.values()
            self.assertEqual(row.combo.currentData().convert, 'photo_movie')
            self.assertEqual(ks_service.load(), (address, False))
            self.assertEqual(query.call_count, 2)

    def test_kuaishou_supplement_once(self):
        """临时换用新接口，不继承旧授权，也不更改已保存的接口或其自动补全设置。"""
        from app import ks_request, ks_service
        self._ks_preferences()
        old, new = 'https://saved.example/lookup', 'https://once.example/lookup'
        ks_service.save(old, True)
        row = self._ks_card(True)
        result = json.dumps({'photoId': '3xexample', 'live_photo': [{'video': 'https://v1-plat-fdl.wsukwai.com/ksc2/b.mp4'}]})

        def choose(dialog):
            self._ks_btn(dialog, '自选接口').click()
            kit.spin()
            address = dialog.findChild(QLineEdit)
            remember = self._ks_btn(dialog, '记住接口')
            auto = self._ks_btn(dialog, '自动补全实况')
            self.assertEqual((address.text(), remember.isChecked(), auto.isChecked()), (old, True, True))
            address.setText(new)
            self.assertFalse(remember.isChecked())
            self.assertFalse(auto.isChecked())
            kit.step(self._ks_btn(dialog, '下一步').click,
                     (ui.Dialog, lambda d: self._ks_btn(d, '仅发送这一次').click()))
            kit.spin(lambda: not kit.shown(dialog), why='仅此一次调用')

        with mock.patch.object(ks_request, 'query', return_value=result) as query:
            kit.step(self._ks_btn(row.card.body).click, (ui.Dialog, choose))
            query.assert_called_once_with(new, 'https://v.kuaishou.com/X1')
        self.assertEqual(ks_service.load(), (old, True))

    def test_kuaishou_supplement_auto(self):
        """只有主动在首页解析才调用，缓存命中也只问一次，等待时不能误下配乐视频。"""
        from app import ks_service
        endpoint = 'https://tool.example/lookup'
        url = 'https://v.kuaishou.com/ksinput'
        start, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def automatic(info, original_url, selected, stopped=None):
            start.set()
            release.wait(6)
            self.assertEqual((original_url, selected), (url, endpoint))
            self.assertFalse(stopped())
            image = dict(info['vd_gallery'][0], live={'url': 'https://a/motion.mp4'})
            return dict(info, vd_gallery=[image], vd_photo_movie=False, vd_still_soundtrack=False), 1, ''

        with mock.patch.dict(kit.INFOS, ksinput=self._ks_info(True)), \
                mock.patch.object(ks_service, 'load', return_value=(endpoint, True)) as prefs, \
                mock.patch.object(ks_service, 'automatic', side_effect=automatic) as ask:
            kit.paste('https://example.com/video')
            kit.parsed()
            prefs.assert_not_called()
            WIN._clear_results()
            kit.paste(url, url)
            kit.spin(start.is_set, why='提交后自动补全')
            row, = WIN.rows.values()
            kit.spin()
            self.assertIn('正在补全快手实况', row.status_label.text())
            self.assertNotEqual(row.status_label.objectName(), 'meta')
            self.assertTrue(any('第三方' in l.text() for l in row.card.body.findChildren(QLabel)))
            self.assertIn('补全', WIN.res_label.text())
            kit.look(row.card, 'kuaishou-wait')
            self.assertFalse(WIN._download_row(row.token))
            self.assertFalse(WIN.manager.tasks)
            release.set()
            kit.parsed()
            self.assertEqual(row.combo.currentData().format, 'gallery+live')
            self.assertEqual(ask.call_count, 1)
            WIN._clear_results()
            kit.paste(url)
            kit.parsed()
            row, = WIN.rows.values()
            self.assertTrue(row.cached)
            self.assertEqual(row.combo.currentData().format, 'gallery+live')
            self.assertEqual(ask.call_count, 2)
            WIN._clear_results()
            WIN._submit_text(url, preserve=True)
            kit.parsed()
            row, = WIN.rows.values()
            self.assertEqual(row.combo.currentData().convert, 'photo_movie')
            self.assertEqual(ask.call_count, 2)
            WIN._clear_results()
            prefs.return_value = (endpoint, False)
            kit.paste(url)
            prefs.return_value = (endpoint, True)
            kit.parsed()
            self.assertEqual(ask.call_count, 2)

    def test_kuaishou_supplement_auto_failure(self):
        """自动失败不动静图，可手工重试，不因重画或重新解析旧结果而重复发送。"""
        from app import ks_service
        url = 'https://v.kuaishou.com/ksalbum'
        with mock.patch.dict(kit.INFOS, ksalbum=self._ks_info()), \
                mock.patch.object(ks_service, 'load', return_value=('https://tool.example/lookup', True)), \
                mock.patch.object(ks_service, 'automatic', side_effect=lambda info, *_a, **_k: (info, 0, '接口暂时不可用')) as ask:
            kit.paste(url)
            kit.parsed()
            row, = WIN.rows.values()
            self.assertEqual(row.combo.currentData().format, 'gallery')
            WIN._render_result(row)
            kit.spin()
            self.assertTrue(self._ks_btn(row.card.body).isEnabled())
            self.assertTrue(any('接口暂时不可用' in label.text() for label in row.card.body.findChildren(QLabel)))
            WIN._look_again(row.token)
            kit.parsed()
            ask.assert_called_once()

    def test_kuaishou_supplement_stale(self):
        """结果返回前重新解析，旧请求不能覆盖新卡片。"""
        from PySide6.QtWidgets import QPlainTextEdit
        from app import ks_live
        row = self._ks_card()
        original = row.video
        ready, finish = threading.Event(), threading.Event()

        def late(*_args):
            ready.set()
            finish.wait(8)
            return dict(original.info, wrong=True), 1

        def fill(dialog):
            dialog.findChild(QPlainTextEdit).setPlainText('{}')
            self._ks_btn(dialog).click()
            kit.spin(ready.is_set, why='等待后台补全')
            row.run += 1
            finish.set()
            kit.spin(lambda: not kit.shown(dialog), why='忽略旧卡片回调')

        with mock.patch.object(ks_live, 'supplement', side_effect=late):
            try:
                kit.step(self._ks_btn(row.card.body).click, (ui.Dialog, fill))
            finally:
                finish.set()
        self.assertIs(row.video, original)

    def test_kuaishou_supplement_more(self):
        """已下全部静图和部分实况，再次补全后「全部下载」只取新增片段。"""
        from PySide6.QtWidgets import QPlainTextEdit
        row = self._ks_card()
        requests = []
        items = row.video.info['vd_gallery']
        clips = [f'https://v1-plat-fdl.wsukwai.com/ksc2/{i}.mp4' for i in range(3)]

        def fill(indices):
            pages = [{'image': items[i]['url'], 'video': clips[i]} for i in indices]

            def paste(dialog):
                dialog.findChild(QPlainTextEdit).setPlainText(json.dumps(dict(photoId='3xexample', live_photo=pages)))
                self._ks_btn(dialog).click()
                kit.spin(lambda: not kit.shown(dialog), why='应用新增实况片段')

            kit.step(self._ks_btn(row.card.body).click, (ui.Dialog, paste))
            self.assertEqual(row.combo.currentData().format, 'gallery+live')

        def fetch(_ydl, urls, _headers, path, on_bytes, _stopped):
            requests.append(urls[0])
            pathlib.Path(path).write_bytes(b'fixture')
            on_bytes(7)
            return 7, path

        def batch(expected):
            requests.clear()
            before = len(WIN.manager.tasks)
            WIN._download_all()
            kit.spin(lambda: not row.auto_download and all(t._settled.is_set() for t in WIN.manager.tasks), why='下载新增实况')
            kit.settle()
            self.assertCountEqual(requests, expected)
            self.assertEqual(len(WIN.manager.tasks), before + bool(expected))

        with mock.patch.object(core, 'fetch_file', fetch), mock.patch.object(core.DownloadManager, '_worker', kit.WORKER):
            fill([1])
            batch([*(i['url'] for i in items), clips[1]])
            batch([])
            fill([2, 0])
            self.assertTrue(WIN._history_of(row.video)[0]['missing_live'])
            batch([clips[0], clips[2]])
            batch([])
            self.assertFalse(WIN._history_of(row.video)[0]['missing_live'])

    def test_kuaishou_gallery_video(self):
        """图集里还有整段作品视频。选页不限制视频，重画后仍能按原格式加入下载。"""
        items = [dict(kit.PICTURES[0], live=None), dict(kit.PICTURES[1], live={'url': 'https://a/live.mp4'})]
        whole = dict(url='https://a/whole.mp4', format_id='h264-hd', ext='mp4', vcodec='avc1', acodec='mp4a.40.2',
                     width=1080, height=1920)
        info = dict(kit.INFOS['gallery'], extractor_key='KuaishouShare', vd_gallery=items,
                    webpage_url='https://www.kuaishou.com/short-video/3aB456',
                    formats=[dict(items[0], format_id='gallery'), whole])
        with mock.patch.dict(kit.INFOS, mixed=info):
            row, = kit.parse('mixed')
        self.assertEqual(row.combo.currentData().format, 'gallery+live')
        row.pick = (1,)
        WIN._render_result(row)
        menu = row.combo
        formats = [menu.itemData(i) for i in range(menu.count())]
        self.assertTrue(any(o.kind == 'gallery' and 'live' in o.format for o in formats))
        selected = next(i for i, o in enumerate(formats) if o.kind == 'video' and o.format == whole['format_id'])
        self.assertIn('作品视频', menu.itemText(selected))
        self.assertNotIn('所选', menu.itemText(selected))
        menu.setCurrentIndex(selected)
        menu.activated.emit(selected)
        WIN._render_result(row)
        self.assertEqual(row.combo.currentData().format, whole['format_id'])
        self.assertTrue(WIN._download_row(row.token))
        task, = WIN.manager.tasks
        self.assertEqual(task.option.format, whole['format_id'])
        self.assertIsNone(task.pick)

    def test_bulk_gallery_completes_missing_files(self):
        """只下过部分图片、只要过静图、后来移走了实况，都应只补缺少的文件。"""
        images = [dict(kit.PICTURES[0], live={'url': 'https://a/live.mp4'}), kit.PICTURES[1]]
        images = [dict(img, compressed={'url': f'https://a/{i}-small.jpg'}) for i, img in enumerate(images)]
        info = dict(kit.INFOS['gallery'], id='ks', title='实况补下', extractor_key='KuaishouShare', vd_gallery=images)
        with mock.patch.dict(kit.INFOS, photos=info):
            row, = kit.parse('photos')
        requests = []

        def pick(fmt):
            kit.spin()
            if ('+live' in fmt) != ('+live' in row.combo.currentData().format):
                self._ks_btn(row.card.body, '实况视频').click()
            menu = row.combo
            index = next(i for i in range(menu.count()) if menu.itemData(i).format == fmt)
            menu.setCurrentIndex(index)
            menu.activated.emit(index)

        def fetch(_ydl, urls, _headers, path, on_bytes, _stopped):
            requests.append(urls[0])
            pathlib.Path(path).write_bytes(b'picture')
            on_bytes(7)
            return 7, path

        def batch(expected):
            requests.clear()
            count = len(WIN.manager.tasks)
            WIN._download_all()
            kit.spin(lambda: not row.auto_download and all(t._settled.is_set() for t in WIN.manager.tasks), why='图集复核后下载')
            kit.settle()
            self.assertCountEqual(requests, expected)
            self.assertEqual(len(WIN.manager.tasks), count + bool(expected))

        with mock.patch.object(core, 'fetch_file', fetch), mock.patch.object(core.DownloadManager, '_worker', kit.WORKER):
            pick('gallery')
            row.pick = (2,)
            batch([images[1]['url']])
            row.pick = None
            batch([images[0]['url']])
            batch([])
            pick('gallery+live')
            batch([images[0]['live']['url']])
            batch([])
            record, = WIN._history_of(row.video)
            meta = WIN.history.details([record['id']])[record['id']]
            self.assertEqual([f['kind'] for f in meta['outputs']], ['live'])  # 上传只用这次补下的
            movie = next(pathlib.Path(kit.SAVE).glob('实况补下*/实况补下_01.mp4'))
            movie.unlink()
            batch([images[0]['live']['url']])
            batch([])
            movie.write_bytes(b'unrelated')
            self.assertTrue(WIN._history_of(row.video)[0]['missing_live'])
            pick('gallery+compressed')
            batch([img['compressed']['url'] for img in images])
            pick('gallery+live+compressed')
            batch([images[0]['live']['url']])
            batch([])
            self.assertEqual(movie.read_bytes(), b'unrelated')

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

    def test_waiting_in_line(self):
        """说好解析完自动下载的还排着队：退出前也问一声，下次打开要点一下才接着来"""
        said = []
        with mock.patch.object(WIN.parser, 'submit'):
            WIN._submit_urls(['https://example.com/1/video', 'https://example.com/2/video'], auto_download=True)
            kit.step(WIN._quit, (ui.Dialog, lambda d: said.extend(x.text() for x in d.findChildren(QLabel))))         # 按 Esc：不退
            self.assertTrue(WIN.isVisible())
            self.assertRegex(' '.join(said), '还有 2 个任务没下完.*还没解析完的 2 个会留着')
            one, two = WIN.rows.values()
            one.extra, two.private_pick = {'title': '网页里找到的', 'headers': {}, 'cookies': []}, True      # 这两种不存：不能说下次打开还在
            said.clear()
            kit.step(WIN._quit, (ui.Dialog, lambda d: said.extend(x.text() for x in d.findChildren(QLabel))))
            self.assertRegex(' '.join(said), '还有 2 个任务没下完.*还没解析完的 2 个不会留着')
            self.assertNotIn('回到上次的解析结果', ' '.join(said))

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
        """「更新内核后重试」：重启以后，刚才像是内核过期的那几个链接自动重新解析，别的结果也还在"""
        kit.parse('gallery')
        self.restart()
        _other, row, col = kit.parse('page', 'video', 'douyin')
        kit.fail(row, outdated=True)
        col.state, col.video, col.collection = 'list', None, kit.collection_info(sources=True)      # 主页重新读没读成：存着的还是原来读到的那一份
        WIN._keep_again(col)
        kit.spin()
        kit.fail(col, outdated=True)
        WIN._core_pending = True
        with mock.patch.object(gui.MainWindow, '_spawn_self', lambda self: kit.OPENED.append(('restart',))):
            kit.run_loop(WIN._update_core_and_retry)
        self.assertIn(('restart',), kit.OPENED)
        self.reopen()
        kit.spin(lambda: WIN.rows, why='自动重新解析')
        kit.parsed()
        self.assertEqual([(r.url, r.state) for r in WIN.rows.values()], [(f'https://example.com/{x}', 'ok') for x in ('page', 'video', 'douyin')])
        self.assertEqual(WIN._kept_n, 1)                        # 一直没点「还有上次的」的那一个，照样折着

    def restart(self):
        WIN._force_quit = True                                  # 还有没下完的也不问
        kit.run_loop(WIN._quit)
        self.reopen()

    def test_favorite_queued_at_exit(self):
        """慢盘上星标和分类都还在排队时退出，重开后仍应按顺序保存。"""
        row, = kit.parse('video')
        hold, stop = threading.Event(), WIN._io.shutdown

        def release(*args, **kw):
            stop(*args, **kw)
            hold.set()

        with mock.patch.object(WIN._io, 'shutdown', release):
            WIN._io.submit(hold.wait, 10)
            WIN._kept_io.submit(hold.wait, 10)
            next(w for w in row.card.body.findChildren(ui.IconButton) if w.accessibleName() == '收藏').click()
            WIN.pages['favorites'].request('create', name='旅行', urls=[row.url])
            self.restart()
        self.assertTrue(WIN.favorites.contains(row.url))
        WIN.nav_favorites.click()
        kit.settle()
        page = WIN.pages['favorites']
        item, = page.visible_items()
        self.assertEqual((item['url'], page.folders()[item['folder']], item['cached']), (row.url, '旅行', True))

    def test_kept_first_paint(self):
        """第一次绘制就放好问候语和返回按钮。选页、压缩和保存组合仍可恢复。"""
        from PySide6.QtCore import QEvent, QObject
        row = CardTest._mixed_gallery()
        CardTest._ks_btn(row.card.body, '图片').click()
        CardTest._ks_btn(row.card.body, '动态照片').click()
        row.combo.setCurrentIndex(1)
        row.combo.activated.emit(1)
        row.pick = (1, 2)
        WIN._update_res_label()
        kit.settle()
        selection = 'gallery+video+motion+compressed'
        self.assertEqual(row.picked, selection)
        kit.run_loop(WIN._quit)
        positions = []

        def coords(w):
            return tuple((b.isVisibleTo(w), b.mapTo(w, QPoint()), b.size(), b.text()) for b in (w.greeting, w.back_chip))

        class Watch(QObject):
            def eventFilter(self, w, event):
                if w is kit.WIN and event.type() == QEvent.Paint:
                    positions.append(coords(w))
                return False

        watch = Watch()
        kit.APP.installEventFilter(watch)
        try:
            self.reopen()
        finally:
            kit.APP.removeEventFilter(watch)
        self.assertTrue(positions)
        self.assertTrue(all(b[0] for b in positions[0]))
        self.assertIn('回到上次的 1 个解析结果', WIN.back_chip.text())
        self.assertEqual(positions[0], coords(WIN))
        WIN.back_chip.click()
        kit.spin(lambda: WIN.rows and not WIN._render_queue, why='恢复原来的保存组合')
        row, = WIN.rows.values()
        self.assertEqual((row.pick, row.combo.currentData().format), ((1, 2), selection))
        self.assertIn('其中 1 张存成动态照片', row.combo.currentText())

    def test_results_are_kept(self):
        """关掉软件再打开：在首页点一下，解析结果一张张和原来一样，选过的清晰度也在；没解析完的先停着，点继续才接着来。不自己联网、不自己下载"""
        def shown():
            return [(r.url, r.state, r.held, kit.words(r.card), r.combo.currentIndex() if r.combo else None) for r in
                    sorted(WIN.rows.values(), key=lambda r: WIN.res_list.indexOf(r.card))]
        chip = lambda: WIN.back_chip.isVisibleTo(WIN) and WIN.back_chip.text()         # noqa: E731
        more = {'song': kit.SONG, 'series': {**kit.VIDEO, 'id': 's', 'collection': kit.collection_info()},
                'lazy': {**kit.VIDEO, 'id': 'z', 'collection': kit.collection_info(entries=None, current=-1)}}
        with mock.patch.dict(kit.INFOS, more):
            keys = list(kit.INFOS)
            with kit.expect('解析失败'):
                rows = dict(zip(keys, kit.parse(*keys, 'gone1')))
            for key, n in (('video', 2), ('gallery', 1)):
                rows[key].combo.setCurrentIndex(n)
                rows[key].combo.activated.emit(n)
            rows['gallery'].pick = (1, 3)
            WIN._render_result(rows['gallery'])
            col = rows['page']
            col.state, col.video, col.collection = 'list', None, kit.collection_info(sources=True)
            WIN._render_result(col)
            WIN._keep_again(col)
            with mock.patch.object(WIN.parser, 'submit'):
                WIN._submit_urls(['https://example.com/1/video'], auto_download=True)
                kit.toggle_parse()
            kit.spin()
            before = shown()
            kit.run_loop(lambda: kit.step(WIN._quit, (ui.Dialog, kit.agree)))
            with mock.patch.object(core, 'extract', side_effect=AssertionError('自己去联网了')):
                self.reopen()
                self.assertEqual((WIN.rows, WIN.parse_stack.currentIndex(), chip()), ({}, 0, f'回到上次的 {len(before)} 个解析结果'))
                kit.look(WIN, 'kept-home')
                WIN.back_chip.click()
                kit.spin(lambda: WIN.rows and not WIN._render_queue, why='摆出来')
                self.assertEqual(WIN.parse_stack.currentIndex(), 1)
                for old, new in zip(before, shown(), strict=True):
                    with self.subTest(old[0]):
                        self.assertEqual(new, old)
                self.assertEqual(WIN.manager.tasks, [])
                kit.look(WIN, 'kept-open')
            WIN.hold_btn.click()
            kit.parsed()
            self.assertEqual([t.video.url for t in WIN.manager.tasks], ['https://example.com/1/video'])      # 说好解析完自动下载的
            row = next(r for r in WIN.rows.values() if r.url.endswith('/video'))
            WIN._remove_result(row.token)
        self.restart()
        self.assertEqual(chip(), f'回到上次的 {len(before) - 1} 个解析结果')

    def test_last_results_wait_below(self):
        """重开以后没点「回到上次的」，先解析了别的：上次的不丢，在结果的最下面点一下接上。再下一次还没点，才不要了"""
        more = lambda: WIN.kept_btn.isVisibleTo(WIN) and WIN.kept_btn.text()          # noqa: E731
        chip = lambda: WIN.back_chip.isVisibleTo(WIN) and WIN.back_chip.text()         # noqa: E731
        shown = lambda: [r.url.rsplit('/', 1)[-1] for r in sorted(WIN.rows.values(), key=lambda r: WIN.res_list.indexOf(r.card))]     # noqa: E731

        def back(button):
            button.click()
            kit.spin(lambda: not WIN._kept_n and not WIN._render_queue, why='摆出来')
            kit.spin()
        kit.parse('page', 'gallery')
        self.assertFalse(more())
        self.restart()
        WIN._forget_parsed()
        with kit.expect('解析失败'):
            kit.parse('gone1', 'video')
        self.assertEqual((shown(), more(), chip()), (['gone1', 'video'], '还有上次的 2 个解析结果', False))
        kit.look(WIN, 'kept-below')
        self.restart()
        self.assertEqual(chip(), '回到上次的 4 个解析结果')
        with kit.expect('解析失败'):
            kit.parse('gallery', 'gone1')
        self.assertEqual(more(), '还有上次的 1 个解析结果')       # gone1 已有，底下只会接上 video
        WIN._clear_results()
        kit.spin()
        self.assertEqual((WIN.parse_stack.currentIndex(), chip()), (0, '回到上次的 2 个解析结果'))           # 清空的是看得见的
        kit.parse('douyin')
        self.assertEqual(more(), '还有上次的 2 个解析结果')
        back(WIN.kept_btn)
        self.assertEqual((shown(), more()), (['douyin', 'gone1', 'video'], False))
        WIN._new_parse()
        self.assertEqual(chip(), '回到刚才的 3 个解析结果')
        WIN._back_to_results()
        self.restart()
        WIN._forget_parsed()
        with mock.patch.dict(kit.INFOS):        # 这次又解析过的不重复摆，除非这次没成、上次成了
            kit.INFOS['gone1'] = kit.INFOS.pop('video')
            with kit.expect('解析失败'):
                kit.parse('gone1', 'video')
        back(WIN.kept_btn)
        self.assertEqual([(r.url.rsplit('/', 1)[-1], r.state) for r in sorted(WIN.rows.values(), key=lambda r: WIN.res_list.indexOf(r.card))],
                         [('gone1', 'ok'), ('douyin', 'ok'), ('video', 'ok')])
        WIN._clear_results()                                    # 都清空了：下次打开什么都没有
        self.restart()
        self.assertEqual((WIN._kept_n, chip()), (0, False))

    def test_gate_is_kept(self):
        """因为人机验证停住的，关掉软件再打开：还写着等什么，做完了自己接着来，不用再一个一个点"""
        with CardTest.held_back(self) as calls, kit.expect('解析失败'):
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(3)])
            calls[0].begin()
            calls[0].bad(CardTest.GATE)
            kit.spin(lambda: [r.held for r in WIN.rows.values()] == [False, True, True], why='后面的停住')
        self.restart()
        WIN._open_kept()
        kit.spin(lambda: len(WIN.rows) == 3, why='摆出来')
        rows = list(WIN.rows.values())
        self.assertEqual([(r.state, r.held, r.gate) for r in rows], [('error', False, ''), *[('parsing', True, 'douyin.com')] * 2])
        said = lambda: WIN.notice.isVisibleTo(WIN) and (WIN.notice.label.text(), WIN.notice.btn.text())          # noqa: E731
        with CardTest.held_back(self) as calls, mock.patch.object(login_ui, 'verify', lambda *_a: True):
            kit.spin(lambda: said() == ('抖音要求人机验证，剩下的 2 个先停着', '去验证'), why='那条提示也还在')
            WIN.verify_for_url(rows[0].url, CardTest.PAGE)
            self.assertEqual([c.url for c in calls], [r.url for r in rows])
        kit.reset()
        rows = kit.parse('1/unseen', '2/unseen', '3/unseen')            # 停住的全是解析好、在「再查画质」的：别处没有「去验证」可点
        for i, r in enumerate(rows):
            r.url = f'https://www.douyin.com/video/{i}'
        with CardTest.held_back(self) as calls, kit.expect('解析失败'):
            WIN._look_again(*[r.token for r in rows])
            calls[0].begin()
            calls[0].bad(CardTest.GATE)
            kit.spin(lambda: all(r.state == 'ok' for r in rows), why='都变回原来的')
        self.restart()
        WIN._open_kept()
        kit.spin(lambda: len(WIN.rows) == 3, why='摆出来')
        with CardTest.held_back(self) as calls, mock.patch.object(login_ui, 'verify', return_value=True) as verify:
            kit.spin(lambda: said() == ('抖音要求人机验证，剩下的 2 个先停着', '去验证'), why='有地方点')
            WIN.notice.btn.click()
            self.assertEqual(verify.call_args.args[2], CardTest.PAGE)       # 打开的是刚才拦人的那一页，不是没轮到的那几个的
            self.assertEqual(len(calls), 3)
        kit.reset()
        rows = kit.parse('1/unseen', '2/unseen', '3/unseen')            # 头一个拦人的已经移除了：同时在查、也被拦的那个，自己也停着，记着是哪一页
        for i, r in enumerate(rows):
            r.url = f'https://www.douyin.com/video/{i}'
        for f in rows[1].video.info['formats']:
            if f.get('vd_unconfirmed'):
                f['vd_unconfirmed'], rows[1].kept = 'timeout', None
        with CardTest.held_back(self) as calls, kit.expect('解析失败'):
            WIN._look_again(rows[0].token, rows[2].token, rows[1].token)
            for c in calls[:2]:
                c.begin()
            for c in calls[:2]:
                c.bad(CardTest.GATE)
            kit.spin(lambda: all(r.state == 'ok' for r in rows), why='都变回原来的')
            WIN._remove_result(rows[0].token)
        self.restart()
        WIN._open_kept()
        kit.spin(lambda: len(WIN.rows) == 2, why='摆出来')
        with CardTest.held_back(self), mock.patch.object(login_ui, 'verify', return_value=True) as verify:
            kit.spin(lambda: said() == ('抖音要求人机验证，剩下的 2 个先停着', '去验证'), why='有地方点')
            WIN.notice.btn.click()
            self.assertEqual(verify.call_args.args[2], CardTest.PAGE)
        kit.reset()
        with CardTest.held_back(self) as calls, kit.expect('解析失败'):         # 说太频繁停住的也记着：和用户自己暂停的不一样
            WIN._submit_urls([f'https://www.douyin.com/video/{n}' for n in range(3)])
            for c in calls[:2]:
                c.begin()
                c.bad(explain.Why('无法获取视频地址'))
            kit.spin(lambda: [r.held for r in WIN.rows.values()] == [False, False, True], why='最后一个停住')
        self.restart()
        WIN._open_kept()
        kit.spin(lambda: len(WIN.rows) == 3, why='摆出来')
        self.assertEqual([(r.held, r.busy) for r in WIN.rows.values()], [(False, '')] * 2 + [(True, 'douyin.com')])

    def test_old_stop_is_only_theirs(self):
        """上次有等着验证的。重开以后先粘贴了新的，再把上次的摆出来：新的这一批说太频繁，是它们自己的事，不算到上次头上"""
        url = 'https://www.douyin.com/video/{}'.format
        with CardTest.held_back(self) as calls, kit.expect('解析失败'):
            WIN._submit_urls(map(url, range(3)))
            calls[0].bad(CardTest.GATE)
            kit.spin(lambda: [r.held for r in WIN.rows.values()] == [False, True, True], why='后面的停住')
        self.restart()
        with CardTest.held_back(self) as calls, kit.expect('解析失败'):
            WIN._submit_urls(map(url, range(5, 9)))
            new = list(WIN.rows.values())
            for c in calls[:2]:
                c.begin()
            WIN._open_kept()
            kit.spin(lambda: len(WIN.rows) == 7, why='摆出来')
            for c in calls[:2]:
                c.bad(CardTest.BUSY)
            kit.spin(lambda: new[3].held, why='新的停住')
            self.assertEqual([(r.state, r.gate, r.busy) for r in new], [('error', '', '')] * 2 + [('parsing', '', 'douyin.com')] * 2)
            self.assertIn('剩下的 2 个先停着，过几分钟再点', WIN.notice.label.text())
            old = [r for r in WIN.rows.values() if r not in new]
            self.assertEqual([r.gate for r in old], ['', 'douyin.com', 'douyin.com'])
            WIN._go_on('douyin.com')
            kit.spin(lambda: '去验证' == WIN.notice.btn.text() and WIN.notice.isVisible(), why='新的接着来了，前面等着验证的再说一次')
            self.assertEqual(([r.held for r in new], [r.held for r in old]), ([False] * 4, [False, True, True]))
            self.assertIn('抖音要求人机验证，剩下的 2 个先停着', WIN.notice.label.text())

    def test_new_stop_stays_in_front(self):
        """重开以后先粘贴的新的说太频繁、停住了，再把上次等着验证的摆出来：提示条还是说新的，「继续解析」还在；接着来了，再说上次的"""
        url = 'https://www.douyin.com/video/{}'.format
        with CardTest.held_back(self) as calls, kit.expect('解析失败'):
            WIN._submit_urls(map(url, range(3)))
            calls[0].bad(CardTest.GATE)
            kit.spin(lambda: [r.held for r in WIN.rows.values()] == [False, True, True], why='后面的停住')
        self.restart()
        with CardTest.held_back(self) as calls, kit.expect('解析失败'):
            WIN._submit_urls(map(url, range(5, 9)))
            new = list(WIN.rows.values())
            for c in calls[:2]:
                c.begin()
                c.bad(CardTest.BUSY)
            kit.spin(lambda: new[3].held and WIN.notice.btn.text() == '继续解析', why='新的停住')
            WIN._open_kept()
            kit.spin(lambda: len(WIN.rows) == 7, why='摆出来')
            kit.spin(least=100)
            self.assertEqual((WIN.notice.isVisible(), WIN.notice.btn.text()), (True, '继续解析'))
            WIN.notice.btn.click()
            kit.spin(lambda: WIN.notice.btn.text() == '去验证' and WIN.notice.isVisible(), why='新的接着来了，再说上次的')
            self.assertEqual([r.held for r in new], [False] * 4)
            self.assertIn('抖音要求人机验证，剩下的 2 个先停着', WIN.notice.label.text())

    def test_old_stop_stays(self):
        """上次有等着验证的，摆出来以后，新的说太频繁、后面没有可停的：「去验证」还在。
        用户重试过、更早问出去的那个这时候才回话：它不是上次那一批的，再问一次，不跟着等验证"""
        url = 'https://www.douyin.com/video/{}'.format
        video = kit.parse('video')[0].video
        kit.reset()
        with CardTest.held_back(self) as calls, kit.expect('解析失败'):
            WIN._submit_urls(map(url, range(3)))
            calls[0].bad(CardTest.GATE)
            kit.spin(lambda: [r.held for r in WIN.rows.values()] == [False, True, True], why='后面的停住')
        self.restart()
        with CardTest.held_back(self) as calls, kit.expect('解析失败'):
            WIN._submit_urls(map(url, (5, 6, 7)))
            one, two, late = new = list(WIN.rows.values())
            for c in calls[:3]:
                c.begin()
            WIN._look_again(one.token, two.token)
            WIN._open_kept()
            kit.spin(lambda: len(WIN.rows) == 6, why='摆出来')
            calls[2].bad(CardTest.BUSY)
            kit.spin(lambda: len(calls) == 6, why='更早问出去的那个再问一次')
            self.assertEqual((late.held, late.gate), (False, ''))
            calls[5].ok(video)
            for c in calls[3:5]:
                c.bad(CardTest.BUSY)
            kit.spin(lambda: [r.state for r in new] == ['error', 'error', 'ok'], why='新的都有结果了')
            kit.spin(least=100)
            self.assertEqual((WIN.notice.isVisible(), WIN.notice.btn.text()), (True, '去验证'))
            self.assertIn('抖音要求人机验证，剩下的 2 个先停着', WIN.notice.label.text())

    def test_kept_results_are_careful(self):
        """存着的那一份：Pixiv 私密收藏的不存，换了账号 Pixiv 的不留；接在后面的不丢掉上次的；文件坏了照样打开"""
        rows = kit.parse('video', 'douyin', 'live')
        rows[0].private_pick = True
        rows[1].url = 'https://www.pixiv.net/artworks/1'
        WIN._update_res_label()
        self.restart()
        self.assertEqual(WIN._kept_n, 2)
        WIN.drop_pixiv_results()
        kit.spin(lambda: WIN._kept_n == 1, why='去掉 Pixiv 的')
        WIN._open_kept()
        kit.spin(lambda: WIN.rows, why='摆出来')
        self.assertEqual([r.url for r in WIN.rows.values()], ['https://example.com/live'])
        row, = WIN.rows.values()
        row.url = 'https://www.pixiv.net/artworks/2'
        self.restart()
        WIN._open_kept()
        WIN.drop_pixiv_results()                                # 正在摆出来时换了账号：摆好了再去一遍
        self.assertFalse(WIN.rows)
        kit.spin(lambda: not WIN._kept_opening and not WIN._kept_n, why='摆出来')
        kit.spin()
        self.assertFalse(WIN.rows)
        self.restart()
        self.assertEqual(WIN._kept_n, 0)                        # 硬盘上的也去掉了，不会下次又出来
        kit.parse('video')
        kit.run_loop(WIN._quit)
        path = os.path.join(kit.DATA, 'results.db')
        with open(path, 'r+b') as f:
            f.write(b'x' * 4096)
        with kit.expect('存着的解析结果坏了'):
            self.reopen()
        self.assertEqual((WIN._kept_n, WIN.fresh), (0, False))
        kit.parse('video')
        self.restart()
        self.assertEqual(WIN._kept_n, 1)

    @staticmethod
    def names():
        return [r.url.rsplit('/', 1)[-1] for r in sorted(WIN.rows.values(), key=lambda r: WIN.res_list.indexOf(r.card))]

    @staticmethod
    def kept():
        """都写完以后，存着的是什么：{链接的最后一段: (head, body)}"""
        kit.spin()
        WIN._kept_io.submit(int).result()
        return {(one := WIN._kept.one(sid))[0]['url'].rsplit('/', 1)[-1]: one for ids in WIN._kept.ids() for sid in ids}

    @staticmethod
    def open_all():
        WIN._open_kept()
        kit.spin(lambda: not WIN._kept_opening and not WIN._render_queue, why='摆出来')

    def test_private_ones_are_not_kept(self):
        """自己的账号才看得到的，一刻也不写进硬盘：正等着写的时候切到了私密收藏，B站 的稍后再看、私密收藏夹。B站 的留着链接，重开以后照那时候的登录重新读。
        网址里带着账号密码的、从网页里找到的，整张不留"""
        row = kit.list_row()
        row.video, col = None, row.collection
        hold = threading.Event()
        WIN._kept_io.submit(hold.wait, 10)                      # 前面还有很多等着写
        WIN._keep_again(row)
        kit.spin()
        col.update(private=True, entries=[{'title': '私密的', 'url': 'https://example.com/x'}])      # 选集窗口里切过去，改的是同一份
        hold.set()
        WIN._kept_io.submit(int).result()
        self.assertEqual(len(WIN._kept.one(row.sid)[1]['col']['entries']), 8)
        WIN._keep_again(row)
        self.assertEqual(self.kept(), {})
        col.update(private=False, source='watchlater', sources=[{'key': 'watchlater', 'label': '稍后再看'}])
        WIN._keep_again(row)
        head, body = self.kept()['video']
        self.assertEqual((head['state'], body), ('wait', {}))
        kit.reset()
        with mock.patch.object(WIN.parser, 'submit'):
            WIN._submit_urls(['https://user:secret@example.com/a', 'https://example.com/b', 'https://example.com/c@d'])
            next(r for r in WIN.rows.values() if r.url.endswith('b')).extra = {'title': '网页里找到的', 'headers': {}, 'cookies': []}
            self.assertEqual(list(self.kept()), ['c@d'])

    def test_cancelled_while_looking_again(self):
        """等着查更高画质再下的，正在重新查就点了「全部取消」，接着关掉软件：下次打开，查到了也不自己下载。原来的结果还在"""
        WIN._submit_urls(['https://example.com/unseen'], auto_download=True)
        kit.parsed()
        row, = WIN.rows.values()
        self.assertIs(self.kept()['unseen'][0]['auto'], True)
        with mock.patch.object(WIN.parser, 'submit'):
            WIN._look_again(row.token)
            kit.spin()
            kit.step(WIN._cancel_all, (ui.Dialog, kit.agree))
            head, body = self.kept()['unseen']
        self.assertEqual((head['auto'], head['state'], bool(body['info'])), (False, 'ok', True))

    def test_same_link_in_both(self):
        """上次、上上次都解析过同一个：摆出来只有一张。一条推文里的几个视频共用一个链接，照样都在"""
        row, = kit.parse('video')
        video = row.video
        self.restart()
        WIN._forget_parsed()                    # 这次真的去问
        with CardTest.held_back(self) as calls:
            WIN._submit_urls(['https://example.com/video'])
            for _ in range(2):
                calls[0].ok(video)
            kit.spin(lambda: len(WIN.rows) == 2, why='两个视频')
        self.restart()
        self.assertEqual(WIN._kept_n, 2)
        self.assertEqual(WIN.back_chip.text(), '回到上次的 2 个解析结果')
        with mock.patch.object(WIN, 'notify') as said:
            self.open_all()
            self.assertIn('已从缓存恢复 2 条', [call.args[0] for call in said.call_args_list])
        self.assertEqual((self.names(), WIN._kept_n), (['video', 'video'], 0))

    def test_days_later(self):
        """隔了两天再打开：只剩标题和链接，点继续才重新解析。一条推文里有三个视频的只留一张，首页写的个数跟着变，解析好还是那三张"""
        each = [{**kit.VIDEO, 'id': str(n), 'title': f'第 {n} 个', 'extractor_key': 'Twitter', 'webpage_url': 'https://x.com/a/status/9'} for n in range(3)]
        with mock.patch.dict(kit.INFOS, tweet={'_type': 'playlist', 'id': 'p', 'title': '推文', 'entries': each}):
            kit.parse('tweet', 'page')
            self.assertEqual(len(WIN.rows), 4)
            WIN._force_quit = True
            kit.run_loop(WIN._quit)
            os.utime(os.path.join(kit.DATA, 'results.db'), (time.time() - 2 * 86400,) * 2)
            with mock.patch.object(gui, 'History', lambda *a, _real=gui.History: (time.sleep(.3), _real(*a))[1]):        # 窗口还没搭好，后台就清完了：个数也要跟着减
                self.reopen()
            kit.spin(lambda: WIN._kept_n == 2, why='同一条推文只留一张')
            kit.spin()
            self.assertEqual(WIN.back_chip.text(), '回到上次的 2 个解析结果')
            self.open_all()
            rows = sorted(WIN.rows.values(), key=lambda r: WIN.res_list.indexOf(r.card))
            self.assertEqual([(r.url.rsplit('/', 1)[-1], r.held, r.video) for r in rows], [('tweet', True, None), ('page', True, None)])
            self.assertIn(('文字', '第 N 个'), kit.words(rows[0].card))
            WIN._forget_parsed()
            WIN.hold_btn.click()
            kit.parsed()
            self.assertEqual(sorted(r.video.title for r in WIN.rows.values()), sorted(['第 0 个', '第 1 个', '第 2 个', kit.INFOS['page']['title']]))

    def test_parsing_the_same_link_meanwhile(self):
        """重开以后又粘贴了同一个链接，还在解析就接回上次的：这次没解析成，用的还是上次的；成了就用新的。排着队时停下来也一样"""
        old, = kit.parse('video')
        video = old.video
        for how in ('bad', 'pause', 'ok'):
            self.restart()
            WIN._forget_parsed()
            with self.subTest(how), CardTest.held_back(self) as calls:
                WIN._submit_urls(['https://example.com/video'])
                self.open_all()
                row, = WIN.rows.values()
                self.assertEqual((row.state, WIN._kept_n), ('parsing', 0))
                if how == 'pause':
                    kit.toggle_parse()
                elif how == 'ok':
                    calls[0].ok(video)
                else:
                    with kit.expect('解析失败'):
                        calls[0].bad()
                        kit.spin(lambda: row.state != 'parsing', why='没解析成')
                kit.spin()
                self.assertEqual((row.state, row.video.title, row.held, row.video is video), ('ok', video.title, False, how == 'ok'))
                self.assertEqual(self.kept()['video'][0]['state'], 'ok')

    def test_presets_changed_before_opening(self):
        """重开以后先换了「清晰度」，再把上次的摆出来：照新换的选，和已经摆着的一样，上次自己挑的不再盖过它。小说存成哪一种看设置里那个开关。
        这次又从选集里勾了「自动下载」、还在解析的，也照这次的来"""
        def last_time(*names, n=1):
            kit.reset()
            for row in kit.parse(*names):
                row.combo.setCurrentIndex(n)
                row.combo.activated.emit(n)
            self.restart()

        def now():
            return {r.url.rsplit('/', 1)[-1]: (r.combo.currentData().tag, r.picked) for r in WIN.rows.values()}
        preset = WIN.settings.preset
        with mock.patch.dict(kit.INFOS, book=CardTest._pixiv_book(3).info):
            last_time('video', 'book')
            self.open_all()
            self.assertEqual(now(), {'video': ('720p', '720'), 'book': ('EPUB · 3 章', 'epub')})
            last_time('video', 'book')
            WIN._set_preset('audio')
            self.open_all()
            self.assertEqual(now(), {'video': ('音频', None), 'book': ('EPUB · 3 章', 'epub')})
            WIN._set_preset(preset)
            self.restart()
            self.open_all()
            self.assertEqual(now(), {'video': ('1080p', None), 'book': ('EPUB · 3 章', 'epub')})             # 上次挑的不会又回来
            last_time('video', 'book')
            for on in (True, False):
                WIN.settings.novel_epub = on
                WIN.setting_changed('novel_epub')
            self.open_all()
            self.assertEqual(now(), {'video': ('720p', '720'), 'book': ('TXT · 3 章', None)})
        video = next(r for r in WIN.rows.values() if r.url.endswith('video')).video
        # 图片怎么存、X 的动图存成什么，和清晰度没有关系：摆着的、还没摆出来的都照自己挑的。换成「仅音频」才跟着换
        song = {'format_id': 'music', 'url': 'https://a/m.m4a', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a', 'filesize': 9000}
        with mock.patch.dict(kit.INFOS, odd={**kit.INFOS['video'], 'formats': [{**kit._format(h), 'format_id': f'gallery-{h}'} for h in (1080, 720)]}):
            kit.reset()
            row, = kit.parse('odd')             # 普通的视频，格式编号正好这样开头：照新换的选
            row.combo.activated.emit(0)
            self.assertEqual(now(), {'odd': ('1080p', 'gallery-1080')})
            WIN._set_preset('720')
            self.assertEqual(now(), {'odd': ('720p', None)})
            WIN._set_preset(preset)
        with mock.patch.dict(kit.INFOS, gif={**kit.INFOS['page'], 'vd_gif': True, 'formats': [{**kit._format(480), 'acodec': 'none'}]},
                             photos={**kit.INFOS['gallery'], 'formats': [song], 'vd_gallery': [{**p, 'live': {'url': 'https://a/live.mp4', 'ext': 'mp4'}} for p in kit.PICTURES[:3]]}):
            kit.reset()
            gif, photos = kit.parse('gif', 'photos')
            gif.combo.setCurrentIndex(2)
            gif.combo.activated.emit(2)
            CardTest._ks_btn(photos.card.body, '实况视频').click()
            mine = now()
            self.assertEqual({k: tag for k, (tag, _) in mine.items()}, {'gif': '动图', 'photos': '图文'})
            self.assertEqual(mine['photos'][1], 'gallery')
            WIN._set_preset('720')
            self.assertEqual(now(), mine)
            self.restart()
            WIN._set_preset('480')
            self.open_all()
            self.assertEqual(now(), mine)
            WIN._set_preset('audio')
            photos = next(r for r in WIN.rows.values() if r.url.endswith('photos'))
            self.assertEqual((photos.combo.currentData().tag, [r.picked for r in WIN.rows.values()]), ('音频', [None, None]))
            WIN._set_preset(preset)
            self.assertEqual({k: tag for k, (tag, _) in now().items()}, {'gif': 'GIF', 'photos': '图文'})
        last_time('video', n=3)
        WIN._forget_parsed()
        with CardTest.held_back(self) as calls:
            WIN._submit_urls(['https://example.com/video'], auto_download=True)
            self.open_all()
            calls[0].ok(video)
            kit.spin(lambda: WIN.manager.tasks, why='自动下载')
        self.assertEqual([t.option.tag for t in WIN.manager.tasks], ['1080p'])

    def test_paused_look_is_kept(self):
        """登录 B站 以后重新解析到一半，点了「暂停解析」又关掉软件：重开以后结果都在，「继续解析」也还在"""
        rows = kit.parse('video', 'live')
        with CardTest.held_back(self):
            self.assertEqual(WIN._reparse_bilibili(), 2)
            kit.toggle_parse()
            kit.spin()
        self.assertEqual([r.state for r in rows], ['ok', 'ok'])
        self.restart()
        self.open_all()
        with CardTest.held_back(self) as calls:
            self.assertEqual((WIN.hold_btn.isVisibleTo(WIN), WIN.hold_btn.text()), (True, '继续解析 2 个'))
            WIN.hold_btn.click()
            self.assertEqual([c.url.rsplit('/', 1)[-1] for c in calls], ['video', 'live'])
        kit.reset()
        row = kit.list_row()
        row.collection.update(source='watchlater', sources=[{'key': 'watchlater', 'label': '稍后再看'}])         # 只留链接，重开以后本来就要重新读。只算一个
        with CardTest.held_back(self):
            WIN._look_again(row.token)
            kit.toggle_parse()
            kit.spin()
            self.assertEqual((row.state, WIN.hold_btn.text()), ('list', '继续解析 1 个'))
        self.restart()
        self.open_all()
        row, = WIN.rows.values()
        self.assertEqual((row.held, WIN.hold_btn.text(), WIN.res_label._full), (True, '继续解析 1 个', '0 / 1 个视频 · 1 个先停着'))
        # 接着读，这次没读成，没点重试就关掉了：摆出来的还是原来读到的，可是不再说有 1 个先停着
        kit.reset()
        row = kit.list_row()
        with CardTest.held_back(self) as calls:
            WIN._look_again(row.token)
            kit.toggle_parse()
            kit.spin()
            WIN._sync_kept(last=True)
            self.assertTrue(row.kept[0]['again'])
            kit.toggle_parse()
            with kit.expect('解析失败'):
                calls[-1].bad()
            self.assertEqual(row.state, 'error')
        self.restart()
        self.open_all()
        self.assertEqual(([(r.state, r.again) for r in WIN.rows.values()], WIN.hold_btn.isVisibleTo(WIN)), ([('list', False)], False))

    def test_history_already_here(self):
        """历史记录里选了一个，它已经在列表里了：只回到解析结果。上次留下来、还没摆出来的不跟着出来，不然「全部下载」会多下"""
        kit.parse('page', 'douyin')
        self.restart()
        kit.parse('video')
        WIN._go('history')
        kit.settle()
        WIN._filter_kind(None)
        kit.settle()
        WIN.hist_pick.click()
        row, = [r for r in WIN.hist_rows if r.rec['url'] == kit.INFOS['video']['webpage_url']]
        with mock.patch.dict(row.rec, url='https://example.com/video'):
            WIN.hist_targets = dict.fromkeys(WIN.hist_targets, 'https://example.com/video')
            row.pick.click()
            WIN.hist_send.click()
            kit.spin(lambda: not WIN.hist_submitting, why='对过一遍')
            kit.spin(least=100)
        self.assertEqual((WIN.page, WIN._kept_n, self.names()), ('parse', 2, ['video']))

    def test_busy_opening(self):
        """上次的还在读：这时清空，不再往外摆，留着下次点；这时粘贴了新的、接着退出，新的和上次的都还在"""
        kit.parse('video', 'page')
        self.restart()
        real, hold = WIN._kept.one, threading.Event()
        with mock.patch.object(WIN._kept, 'one', lambda sid: hold.wait(10) and real(sid)), mock.patch.object(WIN.parser, 'submit'):
            WIN._open_kept()
            WIN._clear_results()
            hold.set()
            WIN._kept_io.submit(int).result()
            kit.spin()
            self.assertEqual((WIN.rows, WIN._kept_n), ({}, 2))
            hold.clear()
            WIN._open_kept()
            WIN._submit_urls(['https://example.com/new'])
            kit.spin()
            threading.Timer(.3, hold.set).start()
            self.restart()
        self.assertEqual(WIN._kept_n, 3)
        self.open_all()
        self.assertEqual(self.names(), ['new', 'video', 'page'])

    def test_one_broken_card(self):
        """有一张读不出来、少了东西：别的照样摆出来，以后解析的也照样存"""
        kit.parse('video', 'page', 'live', 'douyin')
        kit.run_loop(WIN._quit)
        db = sqlite3.connect(os.path.join(kit.DATA, 'results.db'))
        with db:
            ids = [cid for cid, in db.execute('SELECT id FROM cards ORDER BY place')]
            for cid, head in zip(ids[1:], ('{', '{"url": "https://example.com/less", "state": "ok"}')):
                db.execute('UPDATE cards SET head=? WHERE id=?', (head, cid))
        db.close()
        self.reopen()
        self.assertEqual(WIN._kept_n, 3)        # 头部损坏的那张不会打开，首页也不多算
        self.open_all()
        self.assertEqual(self.names(), ['video', 'less', 'douyin'])
        kit.parse('gallery')
        self.assertEqual(list(self.kept()), ['gallery', 'video', 'less', 'douyin'])

    def test_disk_was_busy(self):
        """盘满了、文件正被别的程序占着：没写进去的，好了以后补上，移除了的不会又回来；打开时读不出来，不等于没有，不能当成不要的删掉"""
        busy = lambda: mock.patch.object(result_store.ResultStore, '_open', side_effect=sqlite3.OperationalError('database is locked'))     # noqa: E731
        first, _second = kit.parse('video', 'page')
        self.assertEqual(list(self.kept()), ['video', 'page'])
        with busy(), kit.expect('解析结果没存上'):
            WIN._remove_result(first.token)
            kit.parse('live')
            WIN._kept_io.submit(int).result()
        self.restart()
        self.open_all()
        self.assertEqual(self.names(), ['live', 'page'])
        kit.run_loop(WIN._quit)
        with busy(), kit.expect('解析结果没存上'):
            self.reopen()
        self.assertEqual(WIN._kept_n, 0)
        kit.parse('gallery')
        self.restart()
        self.assertEqual(WIN._kept_n, 3)

    def test_hdr_turned_off(self):
        """只有 HDR 的视频，重开以后「显示 HDR」关着：和刚解析时一样要先说清楚，不能悄悄变成只下声音"""
        hdr = {**kit.VIDEO, 'id': 'h', 'formats': [{**kit._format(1080), 'acodec': 'none', 'dynamic_range': 'HDR10'},
                                                   {**kit._format(1080), 'format_id': 'a', 'vcodec': 'none', 'height': None, 'width': None}]}
        with mock.patch.dict(kit.INFOS, hdr=hdr):
            row, = kit.parse('hdr')
            self.assertEqual(row.state, 'ok')
            WIN.settings.show_hdr = False
            self.restart()
            self.open_all()
            row, = WIN.rows.values()
            self.assertEqual((row.state, row.held), ('parsing', True))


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
class ParsedAgainTest(kit.Smoke):
    """同一个链接再解析，直接用上次的结果，不去问网站（X-204）"""
    def setUp(self):
        super().setUp()
        self.asked, real = [], core.extract

        def extract(opts, url, *a, **k):
            self.asked.append(url.rsplit('/', 1)[-1])
            return real(opts, url, *a, **k)
        self.enterContext(mock.patch.object(core, 'extract', extract))

    def again(self, *keys, how=None):
        """列表清空，再解析一次（how：换个办法加进来）。返回这次真的去问了网站的"""
        for pool in (*[WIN.parser.pool] * 4, WIN._kept_io):         # 解析好了交给界面，随后才留一份：等它留好
            pool.submit(time.sleep, .01).result()
        WIN._clear_results()
        self.asked.clear()
        if how:
            how()
            kit.parsed()
        else:
            kit.parse(*keys)
        return sorted(self.asked)

    @staticmethod
    def rows():
        return sorted(WIN.rows.values(), key=lambda r: WIN.res_list.indexOf(r.card))

    @staticmethod
    def chip(row):
        return next((b for b in row.card.body.findChildren(ui.Chip) if b.text() == '缓存 · 重新解析'), None)

    def test_starred_links(self):
        row, = kit.parse('video')
        star = next(w for w in row.card.body.findChildren(ui.IconButton) if w.accessibleName() == '收藏')
        star.click()
        kit.settle()
        self.assertEqual(star.accessibleName(), '取消收藏')
        WIN.history.clear_parses()
        WIN.nav_favorites.click()
        kit.settle()
        page = WIN.pages['favorites']
        self.assertEqual(page.visible_items()[0]['url'], row.url)
        page.request('create', name='旅行', urls=[row.url])
        kit.settle()
        page.category.setCurrentIndex(1)
        self.assertFalse(page.visible_items())
        page.category.setCurrentIndex(2)
        page.search.setText('旅行')
        self.assertEqual(len(page.visible_items()), 1)
        page.search.setText('不存在的')
        self.assertFalse(page.visible_items())
        page.search.clear()
        self.assertTrue(page.visible_items()[0]['cached'])
        page.set_picking(True)
        page.select_all()
        self.assertEqual(page.picked, {row.url})
        page.set_picking(False)
        kit.look(WIN, 'favorite-folder')
        with mock.patch.object(ui, 'confirm', return_value=False):
            page.clear_cache()
        self.assertTrue(WIN._parsed.has(row.url))
        with mock.patch.object(ui, 'confirm', return_value=True):
            page.clear_cache()
        kit.settle()
        self.assertFalse(WIN._parsed.has(row.url))
        page.request('delete', folder=page.category.currentData())
        kit.settle()
        self.assertEqual(page.visible_items()[0]['folder'], 0)
        WIN._go('parse')
        star.click()
        kit.settle()
        self.assertEqual(star.accessibleName(), '收藏')
        self.assertFalse(WIN.favorites.contains(row.url))
        star.click()
        star.click()
        kit.settle()
        self.assertFalse(WIN.favorites.contains(row.url))

    def test_starred_existing_card(self):
        """有效期内跳到已有卡片。清理或过期后，从收藏标题打开同一张卡片必须重新解析。"""
        row, = kit.parse('video')
        next(w for w in row.card.body.findChildren(ui.IconButton) if w.accessibleName() == '收藏').click()
        page = WIN.pages['favorites']

        def open_item():
            page.rows.itemAt(0).widget().findChild(widgets.TitleLink).clicked.emit()
            kit.parsed()
            self.assertEqual(WIN.page, 'parse')
            self.assertEqual(self.rows(), [row])

        WIN.nav_favorites.click()
        kit.settle()
        open_item()
        self.assertEqual(self.asked, ['video'])
        WIN.nav_favorites.click()
        page.request('clear')
        kit.settle()
        open_item()
        self.assertEqual(self.asked, ['video', 'video'])
        WIN.nav_favorites.click()
        kit.settle()
        self.assertTrue(page.visible_items()[0]['cached'])
        with mock.patch.object(parse_cache, 'time', mock.Mock(time=lambda: time.time() + 31 * 86400)):
            open_item()
        self.assertEqual(self.asked, ['video'] * 3)

    def test_clear_history_and_report_actual_hits(self):
        """清除历史后再粘贴，按实际命中的链接数提示。查过索引但读不出也要算作重新解析。"""
        kit.parse('video')
        WIN.history.clear_parses()

        def paste(*names):
            text = '\n'.join('https://example.com/' + key for key in names)
            with mock.patch.object(WIN, 'notify') as say:
                asked = self.again(how=lambda: WIN._submit_text(text, WIN._notify_submitted))
            return asked, [call.args[0] for call in say.call_args_list if '缓存' in call.args[0] or '开始解析' in call.args[0]]

        self.assertEqual(paste('video'), ([], ['已从缓存恢复 1 条']))
        self.assertEqual(paste('video', 'gallery'), (['gallery'], ['缓存恢复 1 条，正在解析 1 条']))
        with mock.patch.object(WIN._parsed, 'get', return_value=None):
            self.assertEqual(paste('video'), (['video'], ['开始解析 1 个链接']))

    def test_same_link_again(self):
        """清空以后又贴同一个链接：和刚才一模一样，只多一个「缓存 · 重新解析」，不联网。点它真的重新读；没读成的，原来的还在"""
        row, = kit.parse('video')
        said = kit.words(row.card)
        self.assertEqual((self.asked, row.cached, self.chip(row)), (['video'], 0, None))
        self.assertEqual(self.again('video'), [])
        row, = self.rows()
        self.assertAlmostEqual(row.cached, time.time(), delta=60)
        self.assertEqual([(k, t.replace('缓存 · 重新解析 ¦ ', '')) for k, t in kit.words(row.card)], said)
        self.assertRegex(self.chip(row).toolTip(), '刚刚解析过这个链接.*没有再去问网站')
        kit.look(WIN, 'parsed-again')
        with mock.patch.dict(kit.INFOS), kit.expect('解析失败'):
            del kit.INFOS['video']
            self.chip(row).click()
            kit.parsed()
        self.assertEqual((row.state, self.asked, bool(self.chip(row))), ('ok', ['video'], True))
        self.assertEqual(self.again('video'), ['video'])            # 网站说没有了：留着的也不能再用
        self.assertEqual(self.again('video'), [])
        row, = self.rows()
        self.chip(row).click()
        kit.parsed()
        self.assertEqual((row.state, row.cached, self.chip(row), self.asked), ('ok', 0, None, ['video']))
        self.assertEqual(self.again('video'), [])

    def test_whose_login(self):
        """登录、会员、设置变了，看得到的就不一样了：重新去问。别的网站的不用"""
        urls = {'video': 'bilibili.com', 'douyin': 'douyin.com', 'page': 'abc.com'}
        logins = {}
        self.enterContext(mock.patch.object(core, 'login_marks', lambda _s: dict(logins)))
        self.addCleanup(setattr, core, 'page_fetch', core.page_fetch)
        for name in ('douyin_live', 'bili_vip'):
            self.addCleanup(setattr, WIN.settings, name, getattr(WIN.settings, name))
        WIN.settings.bili_vip = True
        kit.parse(*urls)
        vip = {'name': '小明', 'vip': True, 'vip_label': '大会员'}

        def live(on):
            WIN.settings.douyin_live = on
            WIN.setting_changed('douyin_live')
        for how, want in ((lambda: None, []), (lambda: logins.update({'bilibili.com': 5}), ['video']), (lambda: logins.update({'x.com': 1}), []), (logins.clear, ['video']),
                          (lambda: WIN._on_bili_status({**vip, 'vip': False}), ['video']), (lambda: WIN._on_bili_status({**vip, 'vip': False}), []),
                          (lambda: WIN._on_bili_status({'name': '', 'vip': False, 'offline': True}), []), (lambda: WIN._on_bili_status(vip), ['video']),
                          (lambda: live(False), []), (lambda: live(True), ['douyin']), (lambda: WIN.manager.reparsed(kit.INFOS['page']['webpage_url']), ['page']),
                          (WIN._forget_parsed, sorted(urls))):
            how()
            with self.subTest(want=want):
                self.assertEqual(self.again(*urls), want)

    def test_unreadable(self):
        """存着的坏了、正好到时间清掉了：照常去解析，看不出来有过这回事"""
        kit.parse('video')
        for how in (lambda: WIN._parsed._run(lambda db: db.execute("UPDATE works SET body=X'00'")), lambda: WIN._parsed._run(lambda db: db.execute('DELETE FROM works'))):
            WIN._kept_io.submit(how).result()
            self.assertEqual(self.again('video'), ['video'])
            row, = self.rows()
            self.assertEqual((row.state, self.chip(row)), ('ok', None))

    def test_not_in_line(self):
        """一次加进来很多个：留着结果的马上就有，不算在排队的里面，也不让别的跟着排"""
        self.addCleanup(setattr, WIN.settings, 'parse_gap', WIN.settings.parse_gap)
        WIN.settings.parse_gap = 20
        for key in ('video', 'gallery'):
            self.again(key)
        with CardTest.held_back(self), mock.patch.object(WIN.parser, 'submit', wraps=WIN.parser.submit) as submit:
            url = 'https://example.com/{}'.format
            WIN._clear_results()
            WIN._submit_urls(map(url, ('video', 'page', 'gallery')))
            kit.spin(lambda: [r.state for r in self.rows()] == ['ok', 'parsing', 'ok'], why='留着的先出来')
            self.assertEqual([(c.args[0], c.kwargs['line']) for c in submit.call_args_list], [(url('page'), ('', 0))])
            submit.reset_mock()
            WIN._clear_results()
            WIN._submit_urls(map(url, ('video', 'page', 'douyin')))
            self.assertEqual([c.kwargs['line'] for c in submit.call_args_list], [('example.com', 2)] * 2)
            WIN._hold_queued()
            kit.spin(lambda: self.rows()[0].state == 'ok', why='点了「暂停解析」，留着的照样出来')

    def test_download_right_away(self):
        """解析完自动下载的，视频地址得还没过期：过期了就重新去问。只是看看的照样能用"""
        kit.parse('video')
        now = time.time()
        with mock.patch.object(parse_cache, 'time', mock.Mock(time=lambda: now)):
            add = lambda: WIN._submit_urls(['https://example.com/video'], auto_download=True)         # noqa: E731
            self.assertEqual(self.again(how=add), [])
            self.assertEqual(len(WIN.manager.tasks), 1)
            WIN._remove_task(WIN.manager.tasks[0])
            now += 3 * 3600
            self.assertEqual(self.again('video'), [])
            self.assertEqual(self.again(how=add), ['video'])

    def test_several_videos(self):
        """一条推文里好几个视频：留着的摆出来还是那几张；点其中一张的「重新解析」，只有它是新的，不多出卡片"""
        each = [{**kit.VIDEO, 'id': str(n), 'title': f'第 {n} 个', 'extractor_key': 'Twitter', 'webpage_url': 'https://x.com/a/status/9'} for n in range(3)]
        with mock.patch.dict(kit.INFOS, tweet={'_type': 'playlist', 'id': 'p', 'title': '推文', 'entries': each}):
            self.assertEqual(self.again('tweet'), ['tweet'])
            names = [r.video.title for r in self.rows()]
            self.assertEqual(sorted(names), ['第 0 个', '第 1 个', '第 2 个'])
            self.assertEqual(self.again('tweet'), [])
            self.assertEqual([(r.video.title, bool(self.chip(r))) for r in self.rows()], [(name, True) for name in names])
            self.chip(self.rows()[1]).click()
            kit.parsed()
            self.assertEqual(([r.video.title for r in self.rows()], [bool(self.chip(r)) for r in self.rows()], self.asked), (names, [True, False, True], ['tweet']))
            self.assertEqual(self.again('tweet'), [])
            self.assertEqual(len(WIN.rows), 3)

    def test_wrong_episode(self):
        """留着的和选集里勾的不是同一集：不拿来用，也不报错，去网站读"""
        kit.parse('douyin')
        playlet = {'https://example.com/douyin': {'id': 'd', 'title': '第01集 新的标题'}}
        add = lambda: WIN._submit_urls(list(playlet), from_collection=True, playlets=playlet)          # noqa: E731
        self.assertEqual(self.again(how=add), [])
        self.assertEqual(self.rows()[0].video.title, '第01集 新的标题')
        row, = WIN._parsed._rows.values()
        body = WIN._kept_io.submit(WIN._parsed.get, 'https://example.com/douyin').result()
        WIN._kept_io.submit(WIN._parsed.put, 'https://example.com/douyin', [({**body.videos[0][0], 'id': 'x'}, '')]).result()
        self.assertEqual(self.again(how=add), ['douyin'])
        self.assertEqual((self.rows()[0].state, self.rows()[0].video.title), ('ok', '第01集 新的标题'))

    def test_from_history(self):
        """历史里点一下用缓存；菜单「重新解析」真的去读。删掉记录，仍能用有效缓存。"""
        kit.seed()
        WIN.history.clear_parses()
        url = kit.VIDEO['webpage_url']
        WIN._submit_urls([url])
        kit.parsed()
        rec, = WIN.history.parses()
        self.assertEqual(rec['url'], url)
        for how, want in ((lambda: WIN._reparse_record(rec), 0), (lambda: WIN._reparse_record(rec, renew=True), 1), (lambda: WIN._reparse_url(url), 0),
                          (lambda: WIN._reparse_url(url, renew=True), 1)):
            self.assertEqual(len(self.again(how=how)), want)
        for how, want in ((lambda: WIN._reparse_url(url), 0), (lambda: WIN._reparse_url(url, renew=True), 1)):         # 卡片就在列表里
            self.asked.clear()
            row, = self.rows()
            how()
            kit.parsed()
            self.assertEqual((len(self.asked), self.rows()), (want, [row]))

        def line():
            WIN._go('history')
            kit.settle()
            return next(r for r in WIN.hist_rows if isinstance(r, gui.ParseRow))

        def menu():
            kit.MENU.pick = 0
            WIN._parse_menu(rec, QPoint())
            self.assertEqual(kit.MENU.done, '重新解析')
        for how, want in ((lambda: QTest.mouseClick(line(), Qt.LeftButton), 0), (lambda: line().ops.findChildren(gui.IconButton)[0].click(), 1), (menu, 1)):
            self.assertEqual(len(self.again(how=how)), want)
        WIN.history.delete_parse(rec['id'])
        self.assertEqual(WIN.history.parse_count(), 0)
        self.assertEqual(self.again(how=lambda: WIN._submit_urls([url])), [])
        self.assertEqual(WIN.history.parse_count(), 1)

    def test_shares_are_only_shown(self):
        """网盘、Telegram 已在列表里，点收藏标题只跳过去看，保留勾选。明确点「重新解析」才重新打开。"""
        for card, url in ((kit.pan_card, 'https://pan.quark.cn/s/abc'), (kit.tg_card, 'https://t.me/some_channel')):
            one = card()
            with self.subTest(url), mock.patch.object(one, 'open', wraps=one.open) as reopen:
                with mock.patch.object(WIN, 'notify') as say:
                    WIN.pages['favorites'].open_link(url)
                    kit.spin(lambda: say.called, why='跳转到已有分享')
                    self.assertEqual(say.call_args[0][0], '已经在解析列表里了')
                    reopen.assert_not_called()
                for state in ('list', 'error'):
                    reopen.reset_mock()
                    one.state = state
                    with mock.patch.object(WIN, 'notify') as say:
                        WIN._reparse_url(url, renew=True)
                        kit.spin(lambda: say.called, why='提示')
                        self.assertEqual(say.call_args[0][0], '正在重新解析')
                        reopen.assert_called_once_with()
                    kit.spin(lambda: one.state != 'opening', why='打开好')
                    self.assertEqual(one.state, 'list')
        b = kit.pan_batch('completed', filePath=kit.saved_file())           # 下载页右键「重新解析这个分享」也是这样，原来点了没反应
        WIN._go('tasks')
        with mock.patch.object(WIN, 'notify') as say:
            WIN.pan_batch_menu(b, QPoint())
            kit.MENU.pick = kit.MENU.items.index('重新解析这个分享')
            WIN.pan_batch_menu(b, QPoint())
            kit.spin(lambda: say.called, why='提示')
        self.assertEqual((say.call_args[0][0], WIN.page), ('正在重新解析', 'parse'))

    def test_settings(self):
        """设置里的「解析结果留多久」：清空以后重新去读，摆着的卡片不动；选「不留」以后就不留。滚轮停在上面翻页，不会把它改了"""
        self.addCleanup(WIN.settings.save)
        self.addCleanup(setattr, WIN.settings, 'keep_parsed', WIN.settings.keep_parsed)
        kit.parse('video')
        WIN._open_settings('download')
        panel = WIN.settings_panel
        combo = next(c for c in panel.findChildren(ui.Combo) if c.findText('5 分钟') >= 0)
        self.assertEqual(combo.currentText(), '1 天（默认）')
        kit.wheel(combo)
        self.assertEqual((combo.currentText(), WIN.settings.keep_parsed), ('1 天（默认）', 1440))
        kit.look(panel, 'keep-parsed')
        next(b for b in panel.findChildren(QPushButton) if b.text() == '清空').click()
        self.assertEqual((len(WIN.rows), WIN._parsed.count()), (1, 0))
        panel.close_panel()
        self.assertEqual((self.again('video'), self.again('video')), (['video'], []))
        WIN._open_settings('download')
        combo = next(c for c in WIN.settings_panel.findChildren(ui.Combo) if c.findText('5 分钟') >= 0)
        combo.setCurrentIndex(combo.findData(0))
        WIN.settings_panel.close_panel()
        self.assertEqual((self.again('video'), self.again('video')), (['video'], ['video']))

    def test_more_episodes_since(self):
        """用的是一个多小时以前的结果：打开选集以前重新查一次合集，也许又多了几集。没查成的照旧打开原来那些"""
        col = kit.collection_info()
        more = {**col, 'entries': [*col['entries'], {'title': '新的一集', 'url': 'https://example.com/ep9', 'duration': 9}]}
        with mock.patch.dict(kit.INFOS, series={**kit.VIDEO, 'id': 's', 'collection': col}):
            self.again('series')
            self.assertEqual(self.again('series'), [])
            row, = self.rows()
            token, seen = row.token, []
            for found, want in ((None, 8), (False, 8), (more, 9), (more, 9)):
                row.video.collection['read'] -= 7200
                with mock.patch.object(collection, 'probe', return_value=found) as probe:
                    kit.step(lambda: WIN._open_collection(token), (gui.EpisodeDialog, lambda d: seen.append(len(d.col['entries']))))
                    self.assertEqual((seen[-1], probe.call_count), (want, 1))
            kit.step(lambda: WIN._open_collection(token), (gui.EpisodeDialog, lambda d: seen.append(len(d.col['entries']))))         # 刚查过的不用再查
            self.assertEqual(seen[-1], 9)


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
            if r.returncode:            # 崩了的，停在哪里写在它自己的 crash.log 里
                with open(os.path.join(data, 'logs', 'crash.log'), encoding='utf-8', errors='replace') as f:
                    said += f.read()[-6000:]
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
