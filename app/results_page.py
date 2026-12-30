"""解析输入、排队、选集、结果卡片、封面、清晰度与下载操作。"""
import datetime
from dataclasses import dataclass, field, replace
import os
import re
import threading
import time
import shiboken6
from PySide6.QtCore import QPoint, Qt, QTimer, QUrl
from PySide6.QtGui import QActionGroup, QDesktopServices, QGuiApplication, QPainter
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QLabel, QSizePolicy, QStackedWidget, QVBoxLayout
from .favorites_ui import favorite_heading
from . import collection, comments, details, logsafe, explain, bilibili, core, greetings, human_check, icons, pacing, pan, ui
from .core import direct_media
from .episode_dialog import EpisodeDialog
from .quality_dialog import choose_quality
from .history import VIDEO, video_key
from .section_dialog import SectionDialog
from .theme import c
from .titlebar import CAPTION_W, TITLE_H
from .tg_ui import is_tg_url
from .ui import Card, Chip, Combo, Composer, IconButton, PlatformTag, SelectButton, Spark
from .widgets import CoverDialog, CoverView, ElidedLabel, LinkPress, TitleLink, save_cover_bytes
from .fmt import fmt_duration, fmt_ago
from .ui_kit import COLUMN, set_btn_icon, button, label, restyle, clear_widget, centered, scroll_area
from .result_card import will_burn, danmaku_tag, danmaku_chip_tip, ResultRow, ResultCard


# 输入框下方的清晰度预设：(键, 名称, 取值, 说明)
PRESETS = [('pick', '逐个选择', None, '每个视频默认最高画质，可在卡片里单独改'),
           ('best', '全部最高画质', 'best', ''), ('2160', '全部 2160p', 2160, '4K，没有时取更低一档'),
           ('1440', '全部 1440p', 1440, '2K，没有时取更低一档'), ('1080', '全部 1080p', 1080, '没有时取更低一档'),
           ('720', '全部 720p', 720, ''), ('480', '全部 480p', 480, ''), ('360', '全部 360p', 360, ''),
           ('audio', '全部仅音频', 'audio', '只列出音频：无损、杜比全景声、Opus、AAC…，默认选音质最好的'),
           ('mp3', '全部转为 MP3', 'mp3', '只列出音频，默认选转为 MP3')]
AUDIO_PRESETS = ('audio', 'mp3')
PRESET_BY_KEY = {k: (name, val, tip) for k, name, val, tip in PRESETS}


@dataclass
class Submission:
    """一批输入。收下链接就能清输入框，读完缓存再报数，多个视频也只算一条链接。"""
    added: int = 0
    total: int = 0
    waiting: set = field(default_factory=set)
    cached: int = 0
    report: object = None
    ks_approval: tuple | None = None
    ks_seen: set = field(default_factory=set)

    def finish(self, token, hit):
        if token not in self.waiting:
            return
        self.waiting.remove(token)
        self.cached += int(hit)
        if not self.waiting and self.report:
            report, self.report = self.report, None
            report()


class _Greeting(QLabel):
    """先按一行居中排版。长称呼遇到窄窗口时，允许换行并保留完整问候。"""

    def __init__(self):
        super().__init__()
        self.setObjectName('greeting')
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(Qt.AlignCenter)
        self.setWordWrap(True)
        self.setMinimumWidth(1)

    def sizeHint(self):
        return self.fontMetrics().size(Qt.TextSingleLine, self.text())

    def paintEvent(self, event):
        if self.fontMetrics().horizontalAdvance(self.text()) <= self.width():
            return super().paintEvent(event)
        # 没有空格的长英文昵称也能断行。空间不足时只缩小这次绘制的字号。
        flags = int(Qt.AlignCenter | Qt.TextWordWrap | Qt.TextWrapAnywhere)
        with QPainter(self) as p:
            p.setPen(self.palette().color(self.foregroundRole()))
            font = self.font()
            while font.pixelSize() > 12 and p.boundingRect(self.rect(), flags, self.text()).height() > self.height():
                font.setPixelSize(font.pixelSize() - 1)
                p.setFont(font)
            p.drawText(self.rect(), flags, self.text())


class ResultsPage:
    def _new_parse(self):
        """像 Claude 的「新建」：回到首页（问候语 + 居中输入框）。
        之前的解析结果先留着（首页有「回到刚才的解析结果」），在首页解析新链接时才清掉；下载不受影响。"""
        if (self.rows or self.pan_cards or self.tg_cards or self.sniff_card is not None) and not self.fresh:
            self.fresh = True
            self._update_parse_mode()
        self._go('parse')
        self.composer.edit.setFocus()

    def _back_to_results(self):
        if not self.fresh and self._kept_n:     # 上次关掉软件前留下来的，还没摆出来
            self._open_kept()
        else:
            self._show_results()

    def _show_results(self):
        self.fresh = False
        self._update_parse_mode()
        self._go('parse')

    ago = staticmethod(fmt_ago)

    # 解析页 ----------------------------------------------------------
    def _build_parse_page(self):
        page = clear_widget('page')
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        # 顶栏（有结果时显示）：就是窗口的标题栏那一行，和右上角的最小化 / 最大化 / 关闭按钮并排，
        # 右边让开窗口按钮再空 20px，两组按钮不会挨在一起点错（以前「全部下载」压在最小化按钮下面）。
        # 空白处照样可以拖动窗口、双击最大化（titlebar.py 只把按钮之类的控件当成可以点的）
        head = clear_widget()
        head.setFixedHeight(TITLE_H)
        hh = QHBoxLayout(head)
        hh.setContentsMargins(24, 0, CAPTION_W + 20, 0)
        hh.setSpacing(8)
        hh.addWidget(label('解析结果', 'headTitle'))
        hh.addSpacing(2)
        self.res_label = ElidedLabel('', 'meta')      # 窗口窄时「12 / 30 个视频 · 正在解析 3 个」显示省略号，不把窗口撑宽
        hh.addWidget(self.res_label, 1)
        self.parse_status = label('', 'meta')
        hh.addWidget(self.parse_status)
        hh.addSpacing(4)
        self.retry_btn = button('', self._retry_failed, tip='没解析成功的、没查全清晰度的，全部重新解析一遍（比如忘了开代理、断网、被网站限制）', icon='refresh')
        self.retry_btn.setProperty('compact', True)
        self.retry_btn.setFixedHeight(30)
        self.hold_btn = button('', self._toggle_parse, tip='暂停：排着队的先不解析，正在解析的做完。可以趁这时候换网络、改间隔，换好了再继续', icon='pause')
        self.hold_btn.setProperty('compact', True)
        self.hold_btn.setFixedHeight(30)
        for b in (self.hold_btn, self.retry_btn):
            b.hide()                    # 用得上才出现（见 _do_update_res_label）
            hh.addWidget(b)
        clear_btn = IconButton('trash', '清空解析结果', size=30, icon_size=17)
        clear_btn.clicked.connect(self._clear_results)
        hh.addWidget(clear_btn)
        self.batch_quality_btn = button('批量画质', self._batch_quality, tip='预览各档数量，只调整当前视频，不改默认设置')
        self.batch_quality_btn.setProperty('compact', True)
        self.batch_quality_btn.setFixedHeight(30)
        self.batch_quality_btn.hide()
        hh.addWidget(self.batch_quality_btn)
        all_btn = button('全部下载', self._download_all, 'primary', '按每张卡片的选择全部下载（视频按选好的清晰度，网盘按勾选的文件）', 'download')
        all_btn.setProperty('compact', True)      # 标题栏只有 36px 高：用矮一点的按钮
        all_btn.setFixedHeight(30)
        self.download_all_btn = all_btn
        hh.addWidget(all_btn)
        self.parse_head = head
        v.addWidget(head)

        self.parse_stack = QStackedWidget()
        v.addWidget(self.parse_stack, 1)

        # 空状态：星芒 + 衬线问候语 + 居中的输入框
        empty = clear_widget('page')
        ev = QVBoxLayout(empty)
        ev.setContentsMargins(24, 0, 24, 0)
        ev.setSpacing(0)
        ev.addStretch(10)
        hero = clear_widget()
        hv = QVBoxLayout(hero)
        hv.setContentsMargins(0, 0, 0, 0)
        hv.setSpacing(0)
        greet = QHBoxLayout()
        greet.setSpacing(16)
        greet.addStretch(1)
        self.hero_spark = Spark(42)
        greet.addWidget(self.hero_spark)
        self.greeting = _Greeting()
        self._new_greeting()
        greet.addWidget(self.greeting)
        greet.addStretch(1)
        hv.addLayout(greet)
        hv.addSpacing(24)
        self.hero_slot = QVBoxLayout()
        self.hero_slot.setSpacing(0)
        hv.addLayout(self.hero_slot)
        hv.addSpacing(10)
        chips = QHBoxLayout()
        chips.setSpacing(8)
        chips.addStretch(1)
        self.back_chip = Chip('回到刚才的解析结果', 'list', height=34)
        self.back_chip.clicked.connect(self._back_to_results)
        self.back_chip.hide()
        chips.addWidget(self.back_chip)
        for text, icon, slot, tip in (
                ('粘贴并解析', 'clipboard', self._paste_and_parse, '解析剪贴板里的链接'),
                ('打开下载文件夹', 'folder', self._open_dir, ''),
                ('B站扫码登录', 'tv', self._bili_clicked, '登录后解锁 1080P 高码率 / 4K 等大会员画质'),
                ('历史记录', 'clock', lambda: self._go('history'), '')):
            chip = Chip(text, icon, tip=tip, height=34)
            chip.clicked.connect(slot)
            chips.addWidget(chip)
            if icon == 'tv':
                self.bili_chip = chip
        chips.addStretch(1)
        hv.addLayout(chips)
        ev.addWidget(centered(hero, 720, (0, 0, 0, 0)))
        ev.addStretch(13)
        self.parse_stack.addWidget(empty)

        # 有结果时：卡片列表（最新的在最上面）+ 底部输入框
        res = clear_widget('page')
        rv = QVBoxLayout(res)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(0)
        col = clear_widget()
        self.res_list = QVBoxLayout(col)
        self.res_list.setContentsMargins(0, 6, 0, 18)
        self.res_list.setSpacing(12)
        self.res_list.addStretch(1)
        # 滚动区两边各留出滚动条的 10px（fluent_center），里面的边距相应减 10：卡片和下面的输入框左右对齐
        lane = ui.SCROLL_LANE
        whole = clear_widget()
        wv = QVBoxLayout(whole)
        wv.setContentsMargins(0, 0, 0, 0)
        wv.setSpacing(0)
        wv.addWidget(col)
        self.kept_btn = Chip('', 'list', tip='上次关掉软件前解析好的，点一下接在下面', height=34)
        self.kept_btn.clicked.connect(lambda: self._open_kept())
        self.kept_bar = clear_widget()
        kb = QVBoxLayout(self.kept_bar)
        kb.setContentsMargins(0, 0, 0, 18)
        kb.addWidget(self.kept_btn, 0, Qt.AlignHCenter)
        self.kept_bar.hide()
        wv.addWidget(self.kept_bar)
        wv.addStretch(1)
        self.res_scroll = scroll_area(centered(whole, COLUMN, (24 - lane, 0, 24 - lane, 0)), bar='fluent_center')
        rv.addWidget(self.res_scroll, 1)
        dock = clear_widget()
        self.dock_slot = QVBoxLayout(dock)
        self.dock_slot.setContentsMargins(0, 0, 0, 10)
        rv.addWidget(centered(dock, COLUMN + 20, (14, 0, 14, 0)))
        self.parse_stack.addWidget(res)

        # 输入框（只有一个，在两种状态之间移动）
        box = clear_widget()
        bv = QVBoxLayout(box)
        bv.setContentsMargins(0, 0, 0, 0)
        bv.setSpacing(4)
        self.clip_bar = self._build_clip_bar()
        bv.addWidget(self.clip_bar)
        self.composer = Composer('粘贴视频、网盘、磁力或 Telegram 链接…')
        self.composer.submitted.connect(self._parse_input)
        self.composer.plus.setToolTip('粘贴、从文件导入链接、识别二维码…')
        self.composer.plus.clicked.connect(self._plus_menu)
        self.composer.edit.image_pasted.connect(lambda img: self._qr_from_images([img], '截图'))      # Ctrl+V 粘贴截图
        self.chip_cover = Chip('封面', 'image', checkable=True, tip='下载视频时，把封面另存为与视频同名的 JPG')
        self.chip_dm = Chip('弹幕', 'danmaku', checkable=True, tip=danmaku_chip_tip(self.settings))
        self.chip_sub = Chip('字幕', 'subtitles', checkable=True,
                             tip='同时下载字幕（B站 CC 字幕、YouTube 字幕等，SRT 格式；语言可在设置里选）')
        for chip, key in ((self.chip_cover, 'save_cover'), (self.chip_dm, 'save_danmaku'), (self.chip_sub, 'save_subs')):
            chip.setChecked(getattr(self.settings, key))
            chip.toggled.connect(lambda on, k=key: self._toggle_setting(k, on))
            self.composer.left.addWidget(chip)
        self.chip_hdr = Chip('HDR', 'sun', checkable=True,
                             tip='打开：清晰度列表里多出 HDR / 杜比视界版本（任何电脑都能下载，在 HDR 屏幕上看效果最好）；关闭：只列普通版本')
        self.chip_hdr.setChecked(self.settings.show_hdr)
        self.chip_hdr.toggled.connect(lambda on: (self._toggle_setting('show_hdr', on), self.setting_changed('show_hdr')))
        self.composer.left.addWidget(self.chip_hdr)
        cloud_chip = self._cloud_chip(Chip)
        if cloud_chip is not None:
            self.composer.left.addWidget(cloud_chip)
            self._cloud_sync_chip()
        bv.addWidget(self.composer)
        under = QHBoxLayout()
        under.setContentsMargins(Composer.INSET + 2, 0, Composer.INSET + 2, 0)
        self.folder_btn = SelectButton('', 'folder')
        self.folder_btn.clicked.connect(self._folder_menu)
        self.preset_btn = SelectButton('')
        self.preset_btn.clicked.connect(self._preset_menu)
        under.addWidget(self.folder_btn)
        under.addStretch(1)
        under.addWidget(self.preset_btn)
        bv.addLayout(under)
        self.composer_box = box
        self.hero_slot.addWidget(box)
        self._update_folder_btn()
        self._update_preset_btn()
        return page

    def _build_clip_bar(self):
        bar = Card(radius=12)
        h = QHBoxLayout(bar)
        h.setContentsMargins(12, 6, 6, 6)
        h.setSpacing(8)
        self.clip_icon = QLabel()
        h.addWidget(self.clip_icon)
        self.clip_label = ElidedLabel('', 'metaStrong')
        h.addWidget(self.clip_label, 1)
        h.addWidget(button('解析', self._parse_clip, 'primary'))
        x = IconButton('x', '忽略', size=30, icon_size=16)
        x.clicked.connect(self._hide_clip_bar)
        h.addWidget(x)
        bar.setContentsMargins(Composer.INSET, 0, Composer.INSET, 0)
        wrap = clear_widget()
        wl = QHBoxLayout(wrap)
        wl.setContentsMargins(Composer.INSET, 0, Composer.INSET, 2)
        wl.addWidget(bar)
        wrap.hide()
        return wrap

    def _update_parse_mode(self):
        n, kept = len(self.rows) + len(self.pan_cards) + len(self.tg_cards) + (1 if self.sniff_card is not None else 0), self._kept_n
        if not n:
            self.fresh = False
        has = bool(n) and not self.fresh       # 有结果、且没点「解析新链接」时显示结果列表
        if hasattr(self, 'back_chip'):
            self.back_chip.setText(f'回到刚才的 {n} 个解析结果' if n else f'回到上次的 {kept} 个解析结果')
            self.back_chip.setToolTip('之前的解析结果还留着；在这里解析新链接时才会清掉' if n else
                                      '上次关掉软件前的解析结果。先解析别的也不会丢，到时候在结果的最下面')
            self.back_chip.setVisible(self.fresh or bool(kept and not n))
            self.kept_btn.setText(f'还有上次的 {kept} 个解析结果')
            self.kept_bar.setVisible(bool(kept))
        want = 1 if has else 0
        slot = self.dock_slot if has else self.hero_slot
        if self.composer_box.parentWidget() is not None and slot.indexOf(self.composer_box) < 0:
            other = self.hero_slot if has else self.dock_slot
            other.removeWidget(self.composer_box)
            slot.addWidget(self.composer_box)
        self.composer.set_min_lines(1 if has else 2)
        self.parse_head.setVisible(has)
        if self.parse_stack.currentIndex() != want:
            self.parse_stack.setCurrentIndex(want)
            if not has:
                self._new_greeting()
        self._place_toast()

    def _new_greeting(self):
        from .gui import greeting
        self._greet_slot = greetings.slot()
        self.greeting.setText(greeting(self.settings.nickname))

    def _refresh_greeting(self):
        """软件一直开着时，时段变了（比如下午 → 晚上、过了零点）就换一句问候语。"""
        if self.parse_stack.currentIndex() == 0 and getattr(self, '_greet_slot', None) != greetings.slot():
            self._new_greeting()

    def _update_folder_btn(self):
        d = self.settings.download_dir
        self.folder_btn.setText(os.path.basename(d.rstrip('\\/')) or d)
        self.folder_btn.setToolTip(f'保存到：{d}')

    def _update_preset_btn(self):
        name, _, tip = PRESET_BY_KEY.get(self.settings.preset, PRESET_BY_KEY['pick'])
        self.preset_btn.setText(f'清晰度：{name}')
        self.preset_btn.setToolTip('一键给所有解析结果选清晰度' + (f'\n{tip}' if tip else ''))

    def _preset_value(self):
        return PRESET_BY_KEY.get(self.settings.preset, PRESET_BY_KEY['pick'])[1]

    def _preset_menu(self):
        m = ui.popup_menu(self)
        group = QActionGroup(m)
        for key, name, _, tip in PRESETS:
            a = m.addAction(name + (f'　{tip}' if tip else ''))
            a.setCheckable(True)
            a.setChecked(key == self.settings.preset)
            a.triggered.connect(lambda _=False, k=key: self._set_preset(k))
            group.addAction(a)
        m.exec(self.preset_btn.mapToGlobal(QPoint(0, self.preset_btn.height() + 4)))

    def _set_preset(self, key):
        held = [r for r in self.rows.values() if r.state == 'ok' and self._held(r)]
        audio_changed = (key in AUDIO_PRESETS) != (self.settings.preset in AUDIO_PRESETS)
        self.settings.preset = key
        self._save_settings()
        self._update_preset_btn()
        self._apply_preset_all(audio_changed)
        for row in held:
            if not self._held(row):         # 等着查更高的，改成要的清晰度现在就有：接着下
                self._render_result(row)
                if not self._wait_for_history(row.video):
                    self._autodownload_ready(row)

    def _folder_menu(self):
        ui.folder_menu(self, self.folder_btn, self.settings.download_dir, self._open_dir, self._choose_dir, self._set_dir)

    def _plus_menu(self):
        from . import motion_export
        m = ui.popup_menu(self)
        m.addAction(icons.icon('clipboard', c('text2')), '粘贴剪贴板里的链接并解析', self._paste_and_parse)
        m.addAction(icons.icon('file_text', c('text2')), '从文本文件导入链接…', self._import_links)
        m.addAction(icons.icon('magnet', c('text2')), '打开种子文件（.torrent）…', self._open_torrent_files)
        m.addAction(icons.icon('qr', c('text2')), '识别图片里的二维码…', self._qr_pick_files)
        m.addAction(icons.icon('film', c('text2')), '提取实况视频…', lambda: motion_export.pick(self))
        m.addAction(icons.icon('globe', c('text2')), '从网页里找视频…', lambda: self.sniff_prompt())
        m.addAction(icons.icon('brand_telegram', c('text2')), '我的 Telegram 对话…', self.tg_pick_channel)
        m.addSeparator()
        m.addAction(icons.icon('sliders', c('text2')), '下载选项…', lambda: self._open_settings('download'))
        m.addAction(icons.icon('user', c('text2')), '网盘账号…', lambda: self._open_settings('network'))
        m.exec(self.composer.plus.mapToGlobal(QPoint(0, self.composer.plus.height() + 4)))

    # ------------------------------------------------------------ 解析
    def _submit_text(self, text, done=None, *, preserve=False, renew=False, homepage=False):
        """网盘和 Telegram 分别识别，收齐后一次提交。没这两种链接时直接处理。renew 见 _submit_urls。"""
        text = core.unwrap_links(text)
        # 必须在异步识别开始前确定授权。历史、收藏、自动接收等共用此入口，但不会带上授权。
        approval = None
        if homepage:
            from .ks_live_ui import permission
            approval = permission(self, text)
        parts = {}

        def got(kind, links, error=''):
            parts[kind] = links, error
            if len(parts) < 2:
                return
            shares, err = parts['pan']
            result = self._submit_detected(text, shares, parts['tg'][0], err, preserve=preserve, renew=renew, approval=approval)
            if done:
                done(result)

        if pan.has_pan_link(text):
            self.pan.detect(text, lambda links, error: got('pan', links, error))
        else:
            got('pan', [])
        self.tg_detect(text, lambda links: got('tg', links))

    def _submit_detected(self, text, shares, tg_links, error, *, preserve=False, renew=False, approval=None):
        """返回这批输入的统计，没有链接返回 None。"""
        self._pan_last_hit = None
        urls = [u for u in core.extract_urls(pan.without_magnets(text)) if not pan.is_pan_url(u) and not is_tg_url(u)]
        if not urls and not shares and not tg_links:
            if error:
                self.notify(f'没法解析这个链接：{error}', 'error')
                return Submission()
            return None
        if self.fresh:
            # 点过「解析新链接」：这是新的一批，清掉之前的解析结果（正在进行的下载不受影响）
            if not preserve:
                self._clear_results()
            self.fresh = False
            self._update_parse_mode()
        res = Submission(total=len(urls) + len(shares) + len(tg_links), ks_approval=approval)
        added = self._submit_urls(urls, renew=renew, notice=res) if urls else 0
        n_pan = self._pan_submit_links(shares, renew=renew) if shares else 0
        n_pan += self._tg_submit_links(tg_links, renew=renew) if tg_links else 0
        if n_pan and not added:
            self._go('parse')
            QTimer.singleShot(0, lambda: self.res_scroll.verticalScrollBar().setValue(0))
        res.added = added + n_pan
        return res

    def _notify_submitted(self, res, picked=0, unique=0):
        if not res or not res.total:
            if picked:
                self.notify(f'选中 {picked} 条，未能识别或解析，请检查链接和解析组件', 'error')
            return
        self._latest_submission = res

        def tell():
            if self._latest_submission is not res:       # 读缓存时又提交了新的一批，或已经报过错
                return
            skipped = picked - unique + res.total - res.added
            parts = []
            if res.cached:
                parts.append(f'缓存恢复 {res.cached} 条，正在解析 {res.added - res.cached} 条' if res.cached < res.added
                             else f'已从缓存恢复 {res.cached} 条')
            elif res.added:
                parts.append(f'开始解析 {res.added} 个链接')
            if skipped and (res.added or picked):
                parts.append(f'重复或已有 {skipped} 条' if picked else f'已有 {skipped} 条')
            if unique > res.total:
                parts.append(f'未识别 {unique - res.total} 条')
            self.notify('，'.join(parts) or '这些链接已经在列表里了')

        if res.waiting:
            res.report = tell
        else:
            tell()

    def _paste_and_parse(self):
        clip = QGuiApplication.clipboard()
        text = clip.text()
        if text.strip():
            self._go('parse')
            self.composer.edit.setPlainText(text)
            self._parse_input()
        elif clip.mimeData() is not None and clip.mimeData().hasImage():      # 剪贴板里是截图：识别二维码
            self._qr_from_images([clip.image()], '截图')
        else:
            self.notify('剪贴板里没有文字', 'error')

    # 二维码（网盘分享海报、微信 / QQ 截图）---------------------------------
    def _qr_pick_files(self):
        from .qr_import import IMAGE_EXTS
        paths, _ = QFileDialog.getOpenFileNames(self, '识别图片里的二维码', '',
                                                '图片 (' + ' '.join('*' + e for e in IMAGE_EXTS) + ');;所有文件 (*)')
        if paths:
            self._qr_from_files(paths)

    def _qr_from_files(self, paths):
        from PySide6.QtGui import QImage
        imgs = []
        for p in paths:
            img = QImage(p)
            if img.isNull():
                self.notify(f'打不开这张图片：{os.path.basename(p)}', 'error')
            else:
                imgs.append(img)
        if imgs:
            self._qr_from_images(imgs, '图片')

    def _qr_from_images(self, imgs, what='图片'):
        """识别几张图里的二维码，链接照常解析（网盘分享、视频都行）"""
        from . import qr_import
        texts = []
        try:
            for img in imgs:
                texts += [t for t in qr_import.decode_qimage(img) if t not in texts]
        except Exception as e:  # noqa: BLE001
            self.notify(f'识别二维码失败：{e}', 'error')
            return
        text, msg, kind = qr_import.explain(texts)
        self._append_log('info', f'识别{what}里的二维码：{len(texts)} 个')
        if not text:
            self.notify(msg, kind)
            return
        self._go('parse')

        def submitted(res):
            if res is None:
                self.notify('二维码里的链接这里解析不了：' + text.splitlines()[0][:60], 'warning')
                return
            self.notify(msg, kind)

        self._submit_text(text, submitted)

    def _import_links(self):
        path, _ = QFileDialog.getOpenFileName(self, '从文本文件导入链接', '', '文本文件 (*.txt *.csv *.md);;所有文件 (*)')
        if not path:
            return
        try:
            with open(path, encoding='utf-8', errors='replace') as f:
                text = f.read()
        except OSError as e:
            self.notify(f'读取失败：{e}', 'error')
            return

        def submitted(res):
            if res is None:
                self.notify('文件里没有找到链接', 'error')
                return
            self._notify_submitted(res)

        self._submit_text(text, submitted)

    def _open_torrent_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, '打开种子文件', '', '种子文件 (*.torrent);;所有文件 (*)')
        if paths:
            self._submit_torrent_files(paths)

    def _submit_torrent_files(self, paths):
        """本地的 .torrent 文件交给网盘引擎（引擎认「一整行是种子文件路径」）"""

        def submitted(res):
            if res is None or not res.total:
                self.notify('没能打开种子文件' + ('' if self.pan.alive else f'：{self.pan.error or "解析组件还没启动好"}'),
                            'error')
                return
            self._notify_submitted(res)

        self._submit_text('\n'.join(os.path.normpath(p) for p in paths), submitted)

    def _parse_input(self):
        text = self.composer.text()

        def submitted(res):
            if res is None:
                self.notify(core.no_link_reason(text) or '没有识别到链接', 'error')
                return
            if res.total and self.composer.text() == text:
                self.composer.clear()
            self._notify_submitted(res)

        self._submit_text(text, submitted, homepage=True)

    def _submit_urls(self, urls, force=False, auto_download=False, from_collection=False, playlets=None, private_urls=None, renew=False,
                     notice=None):
        """renew：用户点的是「重新解析」，不用以前留着的结果，已经在列表里的也再读一次"""
        private_urls = private_urls or {}
        if self.fresh and urls:
            # 点过「解析新链接」：这是新的一批，清掉之前的解析结果（正在进行的下载不受影响）
            self._clear_results()
            self.fresh = False
        existing = {(r.url, r.private_pick): r for r in sorted(self.rows.values(), key=lambda r: r.state != 'error')}
        tokens, again = [], []
        for url in urls:
            private = url in private_urls
            row = existing.get((url, private))
            if not force and row is not None:
                # 没解析成的、先停着的、主页和列表（从头再读，看看有没有新的）、连载小说：又粘贴一次就是要重新解析，还用原来那张卡片
                if not (row.held or row.state in ('error', 'list') or row.state == 'ok' and row.video and row.video.platform == 'Pixiv' and
                        (from_collection or core.is_novel(row.video.info))):
                    if renew:
                        self._look_again(*[t for t, r in self.rows.items() if r.url == url and r.state == 'ok' and r.private_pick == private])
                    continue
                # 从主页再次勾选按整部重读，不能沿用单独选过的几页或上次的连载目录。
                token = row.token
                again.append(token)
                row.pick = row.video = None
                row.hist = []
            else:
                # 新解析的放在最上面；一次加入多个时保持原来的先后顺序
                token = self._new_row(url, at=len(tokens) - len(again))
                row = self.rows[token]
                existing[url, private] = row
            row.auto_download, row.from_collection = auto_download, from_collection
            row.private_pick = private
            row.private_account = private_urls.get(url, '')
            row.playlet = playlets.get(url) if playlets else None
            tokens.append(token)
        self._fresh(*{pacing.site(self.rows[t].url) for t in again})        # 和点「重试」一样
        core.try_now([self.rows[t].url for t in again])
        self._start_many(tokens, [t for t in tokens if t not in again and not renew and not self.rows[t].private_pick], notice)
        if tokens:
            self._go('parse')
            card = self.rows[tokens[0]].card if len(again) == len(tokens) else None
            QTimer.singleShot(0, lambda: self.res_scroll.ensureWidgetVisible(card, 0, 40) if card and shiboken6.isValid(card)
                              else self.res_scroll.verticalScrollBar().setValue(0))
        return len(tokens)

    def _new_row(self, url, after_token=None, at=None):
        token = self._next_token
        self._next_token += 1
        row = ResultRow(token, url)
        row.card = ResultCard()
        row.card.setContextMenuPolicy(Qt.CustomContextMenu)
        row.card.customContextMenuRequested.connect(
            lambda pos, t=token: self._result_menu(t, self.rows[t].card.mapToGlobal(pos)) if t in self.rows else None)
        self.rows[token] = row
        n = self.res_list.count() - 1          # 最后一项是弹簧
        idx = n if at is None else min(at, n)
        if after_token is not None and after_token in self.rows:
            i = self.res_list.indexOf(self.rows[after_token].card)
            if i >= 0:
                idx = i + 1
        self.res_list.insertWidget(idx, row.card)
        row.card.setMinimumHeight(128)          # 内容还没画出来：先按大致的高度占好位置
        self._render_queue.append(token)
        if not self._render_timer.isActive():
            self._render_timer.start(0)
        self._update_res_label()
        return token

    def _render_later(self, rows):
        """很多张一起变了：排着队分批画，界面不卡"""
        for row in rows:
            row.combo = None                    # 画好以前，下拉框里还是原来的清晰度，不能拿来下载
            if not row.pending_render:
                row.pending_render = True
                self._render_queue.append(row.token)
        if self._render_queue and not self._render_timer.isActive():
            self._render_timer.start(0)

    def _render_batch(self):
        """一次加入很多链接（从合集里选几百个视频）时，卡片内容分批画：每轮最多 20 张，界面不会卡住一大下。"""
        n = 0
        while self._render_queue and n < 20:
            row = self.rows.get(self._render_queue.pop(0))
            if row is None or not row.pending_render:
                continue
            row.pending_render = False
            if shiboken6.isValid(row.card):
                row.card.setMinimumHeight(0)
                self._render_result(row)
                if row.state == 'ok' and row.auto_download and not self._wait_for_history(row.video):
                    self._autodownload_ready(row)
            n += 1
        if self._render_queue:
            self._render_timer.start(0)
        elif n:
            self._update_res_label()

    def _start_many(self, tokens, reuse=(), notice=None):
        """一起解析这些卡片。同一个网站的多了，排成一队慢慢来（见 pacing.py）。
        reuse：这几个以前解析过、结果还留着的话，直接拿来用，不去问网站，也不排队（X-204）"""
        going = {pacing.site(r.url) for t, r in self.rows.items() if t not in tokens and r.state == 'parsing' and not r.held}
        for site in {pacing.site(self.rows[t].url) for t in tokens} - going:
            self._busy_run.pop(site, None)      # 前一批都完了：那时候说过一次太频繁，不算到这一批头上

        def plan(some):
            return dict(zip(some, pacing.plan([self.rows[t].url for t in some], self.settings.parse_gap)))
        lines, kept = plan(tokens), {}
        for token in reuse:                     # 马上就要下载的、要排队慢慢问的，视频地址得没过期：不然下载时各自去重新解析，中间没有间隔
            row = self.rows[token]
            fresh = bool(row.auto_download or lines[token][0])
            if self._parsed.has(row.url, not row.from_collection, fresh):
                kept[token] = fresh
        lines.update(plan([t for t in tokens if t not in kept]))        # 正好读不出来的，照一起加进来这么多个去排
        if notice:
            notice.waiting.update(kept)
        for token in tokens:
            self._start_parse(token, lines[token], kept.get(token), notice)

    def _look_again(self, *tokens):
        """用户自己点了再试一次：前面碰到人机验证歇着的，不接着歇；重试的是要验证的那一张，因为它停住的也一起接着来。
        解析好了的，这次没成、停下来，就留着原来的"""
        gates = {pacing.site(r.url) for r in map(self.rows.get, tokens) if r.state == 'error' and r.why.act == explain.VERIFY} - {''}
        tokens = list(dict.fromkeys([*tokens, *(t for t, r in self.rows.items() if r.gate in gates)]))
        self._fresh(*{pacing.site(self.rows[t].url) for t in tokens})
        core.try_now([self.rows[t].url for t in tokens])
        if len(tokens) > 9:                     # 停住的几十张一起接着来
            self._render_later([self.rows[t] for t in tokens])
        for token in tokens:
            row = self.rows[token]
            if row.state != 'parsing':          # 上一次「再查一次」还没回来又点的：要留的还是那一个
                row.before = row.video if row.state == 'ok' else None
        self._start_many(tokens)

    def _start_parse(self, token, line=None, fresh=None, notice=None):
        """fresh：不是 None 的，用以前留着的结果，True 是视频地址也得没过期"""
        row = self.rows[token]
        row.recall = fresh is not None
        row.ks_note = row.ks_progress = ''
        row.state, row.error, row.status_text, row.outdated, row.why, row.held, row.again, row.gate, row.busy = 'parsing', '', '', False, None, False, False, '', ''
        self._asked += 1
        row.asked = self._asked
        row.run += 1
        run = row.run
        self._render_result(row)
        self._update_res_label()

        def wanted():               # 卡片还在，也没有又重新解析
            return self.rows.get(token) is row and row.run == run

        def back(how):              # 回到界面线程时再看一次还算不算数
            return lambda _url, *args: self.bridge.ui_call.emit(lambda: wanted() and how(token, *args))

        def parsed(t, video):
            def ready(result, note=''):
                if wanted():
                    row.ks_note = note
                    self._on_parsed(t, result)
                if notice and fresh is not None:
                    notice.finish(t, wanted() and row.state == 'ok' and bool(row.cached))

            if notice and notice.ks_approval and video.info.get('extractor_key') == 'KuaishouShare':
                from . import ks_live_ui
                if ks_live_ui.schedule(self, row, video, notice, wanted, ready):
                    return
            ready(video)

        if row.recall:
            def missing():
                if not wanted():
                    return
                self._start_parse(token, line, notice=notice)
                if notice:
                    notice.finish(token, False)
            self.parser.recall(row.url, back(parsed), lambda: self.bridge.ui_call.emit(missing),
                               probe=not row.from_collection, wanted=wanted, fresh=fresh)
            return

        def settle():               # 网站拦着：等界面把后面排着的停住了，再让出位置。不然界面忙着的那一下，后面的全都去问了一遍
            done = threading.Event()
            self.bridge.ui_call.emit(done.set)
            for _ in range(150):    # 界面再忙也不会有半分钟
                if done.wait(.2) or self._kept_done:
                    break

        def failed(url, why, raw):
            back(self._on_parse_failed)(url, why, raw)
            if explain.stops(why):
                settle()

        def expanded(url, col):
            back(self._on_expanded)(url, col)
            if not col.get('entries'):      # 主页的投稿被拦着，一个也没给，也算没成（_on_expanded）
                settle()

        def begin():
            with self._parse_gate:
                if not wanted():        # 正好点了暂停：已经停住了，不去解析
                    return False
                row.begun, row.sent = run, time.monotonic()
            self.bridge.ui_call.emit(self._update_res_label)
        self.parser.submit(row.url, back(parsed), failed, expanded, probe=not row.from_collection,
                           on_status=back(self._on_parse_status), extra=row.extra, wanted=wanted, line=line, on_begin=begin, private=row.private_pick,
                           only=video_key(row.before.info) if row.before else '')

    def _on_parse_status(self, token, text):
        row = self.rows.get(token)
        if row is None or row.state != 'parsing':
            return
        row.status_text = text
        if row.status_label is not None and shiboken6.isValid(row.status_label):
            row.status_label.setText(text or '正在解析…')

    def _on_parsed(self, token, video):
        row = self.rows.get(token)
        if row is None:
            return
        if row.private_pick and (not row.private_account or row.private_account != video.info.get('vd_pixiv_uid')):
            self._remove_result(token)
            self.notify('Pixiv 账号已变化，请重新打开自己的收藏')
            return
        auto = row.auto_download
        if row.state == 'ok':
            # 同一链接解析出多个视频（如带多个视频的推文）：追加新行。说了解析完自动下载的，每一个都下
            first, token = row, self._new_row(row.url, after_token=token)
            row, auto = self.rows[token], first.auto_first
            row.auto_download, row.from_collection = auto, first.from_collection
        row.auto_first = auto
        if row.playlet:
            if not collection.apply_selection(video.info, row.playlet):
                if video.cached:            # 以前留着的不是这一集：不要了，去网站读
                    self._drop_parsed([row.url])
                    self._start_many([token])
                    return
                msg = '作品编号和所选短剧不符，请重新打开短剧选集'
                self._on_parse_failed(token, explain.Why(msg), msg)
                return
            if 'title' in row.playlet:
                video.title = video.info['title']
        asked = not video.cached
        if row.before and core.unseen(video.info) and core.got_less(row.before.options, video.options, self.settings.show_hdr):
            core.mark_unseen(row.before.info, core.unseen(video.info), core.gate(video.info), video.info.get('vd_source_side'))
            row.kept = None             # 存着的那一份也要改
            video = row.before              # 「再查一次」还是没查到，给的又比原来少
            core.relist(video, self.settings)
            self.notify('这次还是没查到更高的清晰度，原来的结果留着')
        else:
            row.cached = video.cached
        row.state, row.video, row.before, row.collection = 'ok', video, None, None
        row.ks_progress = ''
        if asked:
            self._busy_run.pop(pacing.site(row.url), None)
            self._bili_recheck_soon()       # 能解析说明网络通了：左下角还显示「连不上 B站」的话马上重查
        self._render_result(row)
        self._update_res_label()
        if not row.private_pick:
            self._record_parse(VIDEO, video_key(video.info), video.title, video.platform, video.uploader,
                               video.info.get('webpage_url') or row.url,
                               core.short_summary(video.info, video.options, fmt_duration(video.duration)), soon=bool(video.cached))
        if row.cover_url and not row.private_pick:
            self.thumbs.request(row.cover_url, video.info.get('webpage_url') or row.url)
        if row.auto_download and not row.pending_render and not self._wait_for_history(video) and not self._held(row):
            row.auto_download = False           # 还没画的，画好了再下（_autodownload_ready）
            self._download_row(token, quiet=True)

    def _held(self, row):
        """解析完本来要自动下载，可是用户要的清晰度这次没查到：先不下，等「再查一次」查到了再接着下。用户点了「全部下载」的不拦"""
        return row.auto_download is True and core.wants_more(row.video.info, row.video.options, self._preset_value())

    def _autodownload_ready(self, row):
        """批量加入时，解析可能早于卡片绘制。等选项就绪后只消费一次自动下载。"""
        if row.auto_download and row.combo is not None and row.state == 'ok' and not self._held(row):
            row.auto_download = False
            if not self._download_row(row.token, quiet=True):
                self._check_all_done()          # 下载过的不用再下。它是最后一个的话，前面的早就下完了

    def _on_parse_failed(self, token, why, raw):
        row = self.rows.get(token)
        if row is None:
            return
        if row.extra is None and why.act == explain.SNIFF and not row.collection and not row.before and row.url.startswith(('http://', 'https://')):
            # 没有专门解析器的网站（或者它不让软件直接读，403）：不报错，直接转去网页里找视频（读网页源码，必要时后台打开网页播放一下）
            at = self.res_list.indexOf(row.card) if row.card is not None and shiboken6.isValid(row.card) else 0
            self._append_log('info', f'{row.url} {why.head}，改为从网页里找视频')
            self._remove_result(token)
            self.sniff_start(row.url, at=max(0, at))
            return
        site = pacing.site(row.url)
        if explain.stops(why) and row.sent <= self._passed.get(site, -1):       # 用户做完验证、说要接着来以前就问出去的，这时候才回话说要验证、太频繁：不算，再问一次
            if stop := self._stop_of(row, site):
                self._hold([row], site, stop.gate)          # 这个网站又停住了：和别的一起先停着，不去撞
            else:
                self._start_many([token])
            return
        why = replace(why, head=logsafe.redact(why.head), body=logsafe.redact(why.body))
        raw = logsafe.redact(raw)
        rest = self._stop_rest(row, why)
        if rest is None:            # 这一张自己也算先停着
            if row.before:
                core.mark_unseen(row.before.info, 'verify', why.page)
            self._hold([row], site, True)
            return
        before, row.before = row.before, None
        if before:                  # 「再查一次」没查成：原来的结果还能用
            if why.act == explain.VERIFY:
                core.mark_unseen(before.info, 'verify', why.page)
            row.state, row.video, row.kept = 'ok', before, None         # 存着的也重写：为什么没查到改了，这期间下载时也许又查到了更高的
            text = f'这次没查成：{why.head}'
            if why.act == explain.VERIFY and not core.unseen(before.info):
                self._ask_verify(row, text, why.page)
            else:
                self.notify(text + (f'，剩下的 {rest} 个先不查了' if rest and why.act != explain.VERIFY else ''), 'error')
        else:
            row.state, row.why, row.error, row.error_raw = 'error', why, why.text, raw
            row.outdated = explain.outdated(why, raw)
        self._render_result(row)
        self._update_res_label()
        self._append_log('error', 'Pixiv 私密收藏解析失败' if self._is_private(row) else f'解析失败 {row.url}\n    {raw}')
        if row.outdated and not self._core_new and not self._core_checked_on_failure:
            # 报错像是解析内核过期了：马上查一次有没有新内核（每次启动最多一次）
            self._core_checked_on_failure = True
            self._check_core_update()

    def _on_expanded(self, token, col):
        """粘贴的是 B站 主页 / 收藏夹 / 播放列表等：卡片留着当「列表卡片」（点「选择视频」随时再打开选集），
        记一条解析记录（历史记录里点一下就能重新打开），然后先弹出选集让用户勾选要哪些视频。"""
        row = self.rows.get(token)
        if row is None:
            return
        if row.state != 'parsing':          # 同一个链接已经解析出了视频（少见）：只弹选集
            self._choose_episodes(col)
            return
        if (row.collection or {}).get('entries') and not col.get('entries') and (posts := col.get('posts') or {}).get('next'):
            note = posts.get('note') or ''  # B站 主页还有别的来源可以看，所以算读成了，可是投稿被拦着一个也没给：别拿空的盖掉原来读到的
            self._on_parse_failed(token, explain.Why('这次没有读到作品', note), note)
            return
        self._busy_run.pop(pacing.site(row.url), None)
        row.state, row.collection = 'list', col
        if col.get('private') and col.get('public_url') and col.get('platform') == 'Pixiv':
            row.url = col['public_url']
        self._render_result(row)
        self._update_res_label()
        if not col.get('private'):
            info = ' · '.join(x for x in (collection.kind_label(col), collection.summary(col)) if x)
            self._record_parse(VIDEO, col.get('pkey') or f'list:{row.url}', col.get('title') or row.url,
                               col.get('platform') or '', col.get('uploader') or '', row.url, info,
                               len(col.get('entries') or []))
        self._open_list(token)

    def _open_list(self, token):
        """列表卡片的「选择视频」：打开选集窗口；关掉后卡片上的说明跟着更新（选集里可能换了来源）"""
        row = self.rows.get(token)
        if row is None or row.collection is None:
            return
        if row.collection.get('reload'):
            row.collection = None
            self._start_parse(token)
            return
        if row.state == 'error':            # 重新解析没成：接着用原来读到的
            row.state = 'list'
            self._render_result(row)
            self._update_res_label()
        col = row.collection

        def look():
            sources = [(s.get('count'), len(s.get('post_entries') or ())) for s in col.get('sources') or ()]
            return col.get('source'), len(col.get('entries') or ()), dict(col.get('posts') or {}), sources
        before = look()
        self._choose_episodes(col)
        row = self.rows.get(token)
        if row is not None and row.state == 'list' and row.card is not None and shiboken6.isValid(row.card):
            self._render_result(row)
            if row.collection is not col or look() != before or row.kept is None:
                self._keep_again(row)       # 又读了几页、换了来源

    def _choose_episodes(self, col):
        pixiv = col.get('platform') == 'Pixiv'
        if col.get('sources'):
            if pixiv:
                from . import pixiv_lists as lists
            else:
                from . import bili_lists as lists
            proxy = self.settings if pixiv else self.settings.proxy

            def loader(c, key):
                return lists.switch(c, key, proxy)

            def post_loader(source, cursor, seen):
                return collection.post_page(source, cursor, seen, proxy=proxy)
        else:
            loader = post_loader = None
        existing = {r.url for r in self.rows.values() if not pixiv or r.state == 'parsing'}
        extra = {'pixiv_settings': self.settings} if pixiv else {'verify': self.verify_for_url}
        dlg = EpisodeDialog(col, existing, self, loader=loader, post_loader=post_loader, **extra)
        if not dlg.exec() or not dlg.selected:
            return
        n = self._submit_urls([e['url'] for e in dlg.selected], auto_download=dlg.auto_download, from_collection=True,
                              private_urls={e['url']: e.get('private_account', '') for e in dlg.selected if e.get('private')},
                              playlets={e['url']: e.get('playlet') or e.get('numbering') for e in dlg.selected
                                        if e.get('playlet') or e.get('numbering')})
        tip = '，解析完自动下载' if dlg.auto_download else ''
        what = '作品' if pixiv or col['kind'] in ('抖音主页', 'UP 主') else '视频'
        part = collection.paid_part(col['entries'])
        self.notify(f'已加入 {n} 个{what}{tip}' + (f'。{part}是付费内容，跳过了' if part else '') if n else f'选中的{what}都已经在列表里了', 'ok' if n else 'info')

    def _open_collection(self, token):
        row = self.rows.get(token)
        if not (row and row.video and row.video.collection):
            return
        col, info = row.video.collection, row.video.info
        old = collection.outdated(col)
        if col.get('entries') is not None and not old:
            self._choose_episodes(col)
            return
        if col.get('loading'):
            return
        col['loading'] = True
        self.notify(f'正在获取「{col.get("title") or "频道"}」的视频列表…')

        def work():
            try:
                (collection.renew if old else collection.load_lazy)(col, *([info] if old else []), lambda u: core.Parser._flat(u, self.settings, quick=old))
                self.bridge.collection_loaded.emit(token, col, '')
            except Exception as e:  # noqa: BLE001
                self.bridge.collection_loaded.emit(token, col, core.friendly_error(e)[0])
        threading.Thread(target=work, daemon=True).start()

    def _on_collection_loaded(self, token, col, error):
        col['loading'] = False
        row = self.rows.get(token)
        if row is None or row.video is None or row.video.collection is not col:     # 读的时候卡片移除了、又重新解析了：不再弹出来
            return
        if error:
            if human_check.asked(error, col.get('lazy')):       # 视频是解析好的，卡片上没有「去验证」：在这里给
                def go():
                    self.notice.hide()
                    self.verify_for_url(col['lazy'], then=lambda: self._open_collection(token))
                self.notice.show_notice(f'选集没有读出来：{re.split("[（，：]", error)[0]}', '去验证', go)
            else:
                self.notify(f'获取视频列表失败：{error}', 'error')
            return
        if row.state == 'ok':
            self._render_result(row)
            self._keep_again(row)
        self._choose_episodes(col)

    def _follow(self, task):
        """下载时才知道的，卡片跟着变：小说能看的章数和解析时不一样了；抖音的地址过期、重新解析，这次查到了更高的清晰度。
        后一种不变的话，卡片还写着没查到，「去验证」「再查一次」却当成已经查全了"""
        row = self.rows.get(self.task_row.get(task.id))
        if row and row.state == 'ok' and row.video is task.video:
            if row.listed != self._listed(row.video):
                self._no_longer_waits(row)
                self._render_result(row)
                self._keep_again(row)
            if not self._wait_for_history(row.video):       # 图集、小说要等查完下过没有（见 history_page）
                self._autodownload_ready(row)   # 等着查到更高的再下的。消息还没到，卡片就因为别的重画过了，也是现在下

    @staticmethod
    def _no_longer_waits(row):
        """查全了的，不用再等验证、等继续：不然别的卡片重试时又带上它，没成的话好好的结果就没了"""
        if not core.unseen(row.video.info):
            row.gate = row.busy = ''

    @staticmethod
    def _listed(video):
        """卡片上写着的、下载时会跟着变的：各档清晰度，还有没查到更高的那句话（为什么没查到）"""
        return video.options, core.preview_note(video.info)

    def _render_result(self, row):
        if row.pending_render:          # 还在排队：轮到它时按那时候的状态画
            return
        token = row.token
        body = clear_widget()
        h = QHBoxLayout(body)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(16)
        cover = CoverView(176, 99, radius=10)
        cover.clicked.connect(lambda: self._preview_cover(token))
        row.cover, row.combo, row.badge, row.dl_btn, row.spark, row.dm_tag = cover, None, None, None, None, None
        row.status_label = None
        h.addWidget(cover, 0, Qt.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(7)
        h.addLayout(col, 1)

        if row.state == 'ok':
            self._render_video(row, token, cover, col)
        elif row.state == 'list':
            self._render_collection(row, token, cover, col)
        else:
            self._render_status(row, token, cover, col)

        row.card.set_body(body)
        self._update_badge(row)
        # 卡片里的下载进度
        for tid, t in self.task_row.items():
            if t == token and tid not in self.task_lines:
                task = next((x for x in self.manager.tasks if x.id == tid), None)
                if task:
                    self._add_task_line(task, row)

    def _render_video(self, row, token, cover, col):
        v, was, row.listed = row.video, row.listed, self._listed(row.video)
        if was not in (None, row.listed):       # 下载时才知道的，消息还没到（见 _follow）：存着的那一份也要重写
            row.kept = None
        self._no_longer_waits(row)
        cover.set_placeholder(v.platform)
        pm = self.thumbs.get(row.cover_url)
        if pm:
            cover.set_pixmap(pm)
        elif row.cover_url and not row.private_pick:  # 缩略图缓存有上限，被挤掉的重新要一次
            self.thumbs.request(row.cover_url, v.info.get('webpage_url') or row.url)
        title = TitleLink(v.title, 'cardTitle')
        title.set_full_text(v.title, f'{v.title}\n{row.url}\n点一下看全文，标题、简介都能复制')
        title.clicked.connect(lambda: self._show_parsed(token))
        favorite_heading(self, col, title, row.url if self._stays(row) else '', v.title, v.platform, v.uploader)
        line = ui.TagFlow()         # 窗口窄、标签多时换行
        line.addWidget(PlatformTag(v.platform))
        if row.cached:
            again = Chip('缓存 · 重新解析', 'refresh', height=24, font_px=12, tip=f'{fmt_ago(row.cached)}解析过这个链接，直接用了那时候的结果，没有再去问网站。\n'
                                                                             '想看有没有变化（更高的清晰度、新的评论数），点这里重新解析')
            again.clicked.connect(lambda: self._look_again(token))
            line.addWidget(again)
        badge = ui.IconTag('check', '', 'ok', 'tint_ok')       # 对勾是画出来的图标，不是文字符号
        badge.hide()           # 放进卡片后再由 _update_badge 决定是否显示
        row.badge = badge
        line.addWidget(badge)
        if core.has_danmaku(v.info):
            text, tip = danmaku_tag(self.settings)
            row.dm_tag = label(text, 'tagAccent')
            row.dm_tag.setToolTip(tip)
            line.addWidget(row.dm_tag)
        cm_url = v.info.get('webpage_url') or row.url
        if (v.platform.startswith('B站') or v.platform in ('YouTube', '抖音')) and comments.supported(cm_url):
            n = v.info.get('comment_count') or 0
            cm = Chip((f'评论 {n / 10000:.1f}万'.replace('.0万', '万') if n >= 10000 else f'评论 {n}') if n else '评论', 'chat', height=24, font_px=12,
                      tip=f'抓取这个{"作品" if v.platform == "抖音" else "视频"}的评论区（可以选条数、楼中楼、图片），导出成网页 / Excel / CSV')
            cm.clicked.connect(lambda: self.open_comments(cm_url, v.title, v.info.get('comment_count') or 0))
            line.addWidget(cm)
        human, autos = core.pick_subtitles(v.info, self.settings.sub_langs)
        if human or autos:
            names = [core.sub_name(x) for x in human] + [core.sub_name(x, True) for x in autos]
            all_langs = [x for x in (v.info.get('subtitles') or {}) if x not in ('danmaku', 'live_chat')]
            t = label(core.subs_label(names), 'tagInfo')
            t.setToolTip('会另存一份和歌曲同名的 .lrc 歌词，放在一起' if names == [core.LYRICS] else
                         f'将下载：{"、".join(names)}\n该视频共有 {len(all_langs)} 种人工字幕')
            line.addWidget(t)
        if v.platform == '网页' and row.extra is None:
            sb = Chip('找网页里的其它视频', 'globe', height=24, font_px=12,
                      tip='这个网站没有专门的解析器，这里是从网页里直接找到的视频，可能不全。\n'
                          '点这里读网页源码、必要时在后台打开网页播放一下，把里面的视频地址都找出来（不会弹出窗口）')
            sb.clicked.connect(lambda: self.sniff_start(row.url))
            line.addWidget(sb)
        colinfo = v.collection
        if colinfo and colinfo.get('entries') is None and colinfo.get('kind') != '频道视频':
            # 还没读的合集（抖音）：先显示第几集，点了再去读整个合集
            pos = collection.position(colinfo)
            n = colinfo.get('episodes')
            cb = Chip(f'{colinfo["kind"]} {pos} · 选集'.replace('  ', ' '), 'list', height=24, font_px=12,
                      tip=f'{colinfo["kind"]}「{colinfo.get("title") or ""}」' + (f'共 {n} 个视频，' if n else '') +
                          '点击列出全部视频，选择要下载哪几个')
            cb.clicked.connect(lambda: self._open_collection(token))
            line.addWidget(cb)
        elif colinfo and colinfo.get('entries') is None:
            cb = Chip('频道视频 · 选集', 'list', height=24, font_px=12,
                      tip=f'列出频道「{colinfo.get("title") or ""}」的全部视频（最多 1000 个），勾选要下载的\n'
                          '（YouTube 的分享按钮会去掉列表信息；想下载某个播放列表，请复制浏览器地址栏里带 list= 的链接）')
            cb.clicked.connect(lambda: self._open_collection(token))
            line.addWidget(cb)
        elif colinfo:
            pos = collection.position(colinfo)
            cb = Chip(f'{colinfo["kind"]} {pos} · 选集', 'list', height=24, font_px=12,
                      tip=f'{colinfo["kind"]}「{colinfo.get("title") or ""}」共 {len(colinfo["entries"])} 个视频，'
                          '点击选择要下载哪几个')
            cb.clicked.connect(lambda: self._open_collection(token))
            line.addWidget(cb)
        gallery, novel, live = core.is_gallery(v.info), core.is_novel(v.info), bool(v.info.get('is_live'))
        if gallery:
            t = label('插画·漫画' if v.platform == 'Pixiv' else '图文', 'tagInfo')
            if v.platform == 'Pixiv':
                t.setToolTip('每个作品单独建文件夹，选页下载也保留原页码')
            elif v.info.get('vd_photo_movie'):
                t.setToolTip('将照片和原配乐合成 MP4，也可以单独保存原图、压缩图或配乐')
            else:
                t.setToolTip('可以选择原图或压缩图。多张图片存进一个文件夹，实况视频和对应图片同名')
            line.addWidget(t)
        elif novel:
            from .pixiv_novel import series_url
            if series_url(v.info):
                cb = Chip('解析整本', 'list', height=24, font_px=12,
                          tip='读取本章所属系列，下载时按章节顺序合成一本')
                cb.clicked.connect(lambda: self._open_pixiv_series(token))
                line.addWidget(cb)
        _, note = row.listed
        ks_gallery = gallery and v.info.get('extractor_key') == 'KuaishouShare'
        ks_hint = ks_gallery and note.startswith('快手分享页')
        summary = core.short_summary(v.info, v.options, fmt_duration(v.duration))
        if ks_hint:   # 卡片另有完整提示；历史记录仍保留摘要里的说明
            summary = summary.removesuffix(' · 网页未提供实况视频')
        meta_txt = ' · '.join(x for x in (v.uploader, summary) if x)
        line.addWidget(ElidedLabel(meta_txt, 'meta'))
        col.addLayout(line)
        if gallery and len(v.info.get('vd_gallery') or []) > 1:      # 一排小缩略图：点一下选择要哪几张
            from .gallery_ui import GalleryStrip, open_picker
            col.addSpacing(6)
            strip = GalleryStrip(core.gallery_items(v.info), self.gallery_images, row.pick)
            strip.clicked.connect(lambda _=False: open_picker(self, token))
            col.addWidget(strip)
        if note:
            held = self._held(row)
            hint = label(explain.offer(note) + ('。先不自动下载，查到了再下；就要现在这个清晰度的，点「下载」' if held else ''), 'st_warn', wrap=True)
            if core.unseen(v.info):
                more = QHBoxLayout()
                more.setSpacing(8)
                more.addWidget(hint, 1)
                if core.unseen(v.info) == 'verify':
                    more.addWidget(button('去验证', lambda: self.verify_for_url(v.info.get('webpage_url') or row.url, core.gate(v.info)), 'link', explain.VERIFY_TIP, 'user'), 0, Qt.AlignTop)
                more.addWidget(button('再查一次', lambda: self._look_again(token), 'link', '再看一次抖音给不给更高的清晰度', 'refresh'), 0, Qt.AlignTop)
                col.addLayout(more)
            else:
                col.addWidget(hint)
        if ks_gallery and (ks_hint or v.info.get('vd_photo_movie')):
            from . import ks_live_ui
            if row.ks_note:
                col.addWidget(label(row.ks_note, 'st_warn', wrap=True))
            actions = ui.TagFlow()
            if ks_hint and (photo := self._kuaishou_button(v.info.get('webpage_url'))):
                actions.addWidget(photo)
            fill = Chip('补全实况', 'film', height=24, font_px=12, tip='使用同一作品的解析结果，补上缺少的实况视频')
            fill.clicked.connect(lambda: row.video is v and ks_live_ui.show(self, row))
            actions.addWidget(fill)
            col.addLayout(actions)
        col.addStretch(1)

        act = QHBoxLayout()
        act.setSpacing(4)
        combo = Combo()
        shown = v.options
        if self.settings.preset in AUDIO_PRESETS and not novel:     # 「全部仅音频」：列表里只放音频
            shown = [o for o in v.options if o.kind == 'audio' or o.selection == row.picked]
            if not shown and any(o.kind == 'video' for o in v.options):
                combo.addItem('没有可用的音轨，请切换清晰度预设')
            elif not shown:
                shown = v.options
        choices = None
        if gallery and any(o.kind == 'gallery' for o in shown) and any(o.format == 'gallery+video' for o in v.options):
            from .gallery_ui import SaveChoices, has_video
            choices = SaveChoices(v.options, row.picked)
            col.addWidget(choices)
            # 「仅音频」下明确勾选了图片，也要能继续换保存方式、原图或压缩图。
            if shown is not v.options:
                shown = [o for o in v.options if o.kind == 'gallery' or o in shown]

        def fill_options():
            for opt in shown:
                if opt.kind != 'gallery':
                    combo.addItem(opt.label, opt)
                elif not choices:
                    combo.addItem(core.picked_label(opt.label, v.info, row.pick), opt)
                elif choices.matches(opt):
                    combo.addItem(choices.caption(opt, v.info, row.pick), opt)
            if v.locked:
                need = '需要大会员账号' if bilibili.is_logged_in() else '左下角头像菜单里扫码登录 B站'
                combo.addItem(icons.icon('lock', c('text3'), 16), f'{v.locked}（{need}）')
                combo.model().item(combo.count() - 1).setEnabled(False)
                combo.setToolTip(f'未解锁的清晰度：{v.locked}')

        fill_options()
        combo.setMinimumWidth(200)
        combo.setMaximumWidth(380)
        combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        row.combo = combo
        self._apply_preset(row)
        if row.picked:          # 改了编码偏好 / HDR / 字幕语言后卡片重画：手动选好的清晰度还在列表里就选回去
            left = {combo.itemData(i).selection: i for i in reversed(range(combo.count())) if combo.itemData(i) is not None}
            if row.picked not in left and isinstance(row.picked, tuple):        # 提取声音的，这次换了一份更小的视频来取：要的还是那一种
                same = [x for x in left if isinstance(x, tuple) and x[1:] == row.picked[1:]]
                row.picked = same[0] if len(same) == 1 else None
            if row.picked in left:
                combo.setCurrentIndex(left[row.picked])
            else:
                row.picked = None

        def picked(i):
            row.picked = combo.itemData(i).selection if combo.itemData(i) is not None else None
            self._update_res_label()        # 选的是哪一个也存着
        combo.activated.connect(picked)
        act.addWidget(combo, 1)
        act.addStretch()            # 下拉框先占，到最宽了剩下的才空着
        for icon, tip, slot in (('scissors', '只下载其中一段（输入起止时间）', lambda: self._download_section(token)),
                                ('image', '保存封面到下载目录', lambda: self._save_cover(token)),
                                ('more', '更多', None)):
            if (gallery or novel) and icon != 'more':
                continue
            if live and icon == 'scissors':
                continue
            b = IconButton(icon, tip, size=34, icon_size=18)
            if slot:
                b.clicked.connect(slot)
            else:
                b.clicked.connect(lambda _=False, bb=b: self._result_menu(token, bb.mapToGlobal(
                    QPoint(0, bb.height() + 4))))
            if icon == 'image' and not row.cover_url:
                b.setEnabled(False)
                b.setToolTip('这个视频没有封面')
            act.addWidget(b)
        act.addSpacing(4)
        dl = button('录制' if live else '下载', lambda: self._download_row(token), 'primary',
                    icon='record' if live else 'download')
        row.dl_btn = dl
        act.addWidget(dl)
        col.addLayout(act)
        if choices:
            def sync_choice():
                opt = combo.currentData()
                active = opt is not None and opt.kind == 'gallery'
                choices.setVisible(active)
                if active and not choices.video_only():
                    choices.compressed = opt.format.endswith('+compressed')
                unavailable = active and choices.video_only() and not has_video(v.info, row.pick)
                dl.setEnabled(not unavailable)
                dl.setToolTip('请改选带实况的图片，或勾选其他保存方式' if unavailable else '')

            def change_output():
                selected = choices.option().selection
                combo.blockSignals(True)
                try:
                    combo.clear()
                    fill_options()
                    combo.setCurrentIndex(next(i for i in range(combo.count()) if combo.itemData(i).selection == selected))
                finally:
                    combo.blockSignals(False)
                sync_choice()
                picked(combo.currentIndex())

            choices.changed.connect(change_output)
            combo.currentIndexChanged.connect(sync_choice)
            sync_choice()

    def _open_pixiv_series(self, token):
        from .pixiv_novel import series_url
        row = self.rows.get(token)
        if not row or row.state != 'ok' or not row.video:
            return
        url = series_url(row.video.info)
        if url and not self._submit_urls([url], private_urls={url: row.private_account} if row.private_pick else None):
            self.notify('这本小说已经在解析结果里了')

    def _render_collection(self, row, token, cover, col):
        lst = row.collection or {}
        platform = lst.get('platform') or ''
        cover.set_placeholder(platform)
        name = lst.get('title') or row.url
        title = ElidedLabel(name, 'cardTitle')
        title.set_full_text(name, f'{name}\n{row.url}')
        from .result_store import public
        url = row.url if self._stays(row) and public(lst) is not None else ''
        favorite_heading(self, col, title, url, name, platform, lst.get('uploader'))
        line = QHBoxLayout()
        line.setSpacing(6)
        if platform:
            line.addWidget(PlatformTag(platform))
        line.addWidget(label(collection.kind_label(lst), 'tagInfo'))
        line.addWidget(ElidedLabel(' · '.join(x for x in (lst.get('uploader') if lst.get('uploader') != name else '',
                                                          collection.summary(lst)) if x), 'meta'), 1)
        col.addLayout(line)
        col.addStretch(1)
        act = QHBoxLayout()
        act.setSpacing(6)
        act.addStretch(1)
        act.addWidget(button('移除', lambda: self._remove_result(token), 'ghost'))
        act.addWidget(button('重新解析', lambda: self._look_again(token), '', '从头再读一遍，看看有没有新的。没读成的话，原来读到的还在', 'refresh'))
        act.addWidget(button('选择作品…' if lst.get('kind') in ('UP 主', 'Pixiv 主页') else '选择视频…', lambda: self._open_list(token), 'primary',
                             '打开列表，勾选要下载的作品（可以换列表、全选）', 'list'))
        col.addLayout(act)

    def _kuaishou_button(self, page):
        # 电脑作品页不一定能显示图集。只从解析器给出的规范地址取作品编号，不把分享参数带到展示页。
        match = isinstance(page, str) and re.fullmatch(r'https://(?:www\.)?kuaishou\.com/short-video/([A-Za-z0-9]+)/?', page)
        if not match:
            return None

        def open_photo():
            if not QDesktopServices.openUrl(QUrl(f'https://m.gifshow.com/fw/photo/{match[1]}')):
                self.notify('无法打开快手作品，请检查默认浏览器', 'error')

        view = Chip('打开快手作品', 'external', height=24, font_px=12, tip='在浏览器打开快手图集展示页')
        view.clicked.connect(open_photo)
        return view

    def _render_status(self, row, token, cover, col):
        title = ElidedLabel(row.title or row.url, 'cardTitleDim')
        title.set_full_text(row.title or row.url, f'{row.title}\n{row.url}'.strip())
        if row.state == 'error':
            def copy_link():
                QGuiApplication.clipboard().setText(row.url)
                self.notify('已复制链接')

            LinkPress(title, copy_link)
            title.setToolTip(ui.plain_tip(f'{row.title}\n{row.url}\n长按复制完整链接'.strip()))
            line = QHBoxLayout()
            line.addWidget(title, 1)
            line.addWidget(button('复制链接', copy_link, 'accent', '复制完整链接', 'copy'))
            col.addLayout(line)
        else:
            col.addWidget(title)
        status = QHBoxLayout()
        status.setSpacing(8)
        if row.held:
            cover.set_placeholder('还没解析')
            status.addWidget(label('先停着，等做完人机验证' if row.gate else '先停着，还没解析', 'meta'))
            status.addStretch(1)
            col.addLayout(status)
            col.addStretch(1)
            act = QHBoxLayout()
            act.setSpacing(6)
            act.addStretch(1)
            act.addWidget(button('移除', lambda: self._remove_result(token), 'ghost'))
            act.addWidget(button('解析', lambda: self._look_again(token), '', '只解析这一个，别的还停着', 'play'))
        elif row.state == 'parsing':
            cover.set_placeholder('')
            spark = Spark(36, cover)
            spark.move((cover.width() - 36) // 2, (cover.height() - 36) // 2)
            spark.set_busy(True)
            row.spark = spark
            row.status_label = label(row.status_text or '正在解析…', 'sectionTitle' if row.ks_progress else 'meta')
            status.addWidget(row.status_label)
            if row.ks_progress:
                status.addWidget(label(row.ks_progress, 'tagAccent'))
            status.addStretch(1)
            col.addLayout(status)
            if row.ks_progress:
                col.addWidget(label('第三方会收到作品链接和 IP 地址，不含登录信息。', 'meta', wrap=True))
            col.addStretch(1)
            act = QHBoxLayout()
            if row.ks_progress:
                act.addWidget(button('管理自动补全', lambda: self._open_settings('network'), 'link'))
            act.addStretch(1)
            act.addWidget(button('移除', lambda: self._remove_result(token), 'ghost'))
        else:
            cover.set_placeholder('解析失败')
            # 出了什么事（红字）+ 怎么办：全部显示，放不下就换行。以前只有一行、长了就截断，「怎么办」正好看不到
            why, head = row.why, row.why.head
            if row.outdated and head == core.OUTDATED_TEXT and self._core_latest and not self._core_new:
                head = core.OUTDATED_LATEST_TEXT
            icon = QLabel()
            icon.setPixmap(icons.pixmap('alert', c('err'), 16))
            icon.setFixedHeight(19)
            status.addWidget(icon, 0, Qt.AlignTop)
            err = label(head, 'whyHead', wrap=True)
            status.addWidget(err, 1)
            col.addLayout(status)
            for lab in (err, label(why.body, 'whyBody', wrap=True) if why.body else None):
                if lab is not None:
                    lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
                    lab.setToolTip(ui.plain_tip(logsafe.redact(row.error_raw)))
                    if lab is not err:
                        col.addWidget(lab)
            col.addStretch(1)
            act = ui.TagFlow(right_from=1 if why.help else 0)
            if why.help:
                act.addWidget(button('看详细步骤', lambda: self._show_help(why.help), 'link', icon='help'))
            act.addWidget(button('移除', lambda: self._remove_result(token), 'ghost'))
            if not why.dead:
                act.addWidget(button('重试', lambda: self._look_again(token), icon='refresh'))
            if row.collection:
                act.addWidget(button('用原来的列表', lambda: self._open_list(token), '', '这次没读成，原来读到的还在，照样能勾选', 'list'))
            if why.act == explain.PROXY:
                act.addWidget(button('代理设置', lambda: self._open_settings('network'), '',
                                     '确认代理软件开着；也可以在这里填代理地址', 'globe'))
            elif (row.extra is None and row.url.startswith(('http://', 'https://')) and not why.dead
                  and why.act not in (explain.LOGIN, explain.AGAIN, explain.VERIFY)):
                act.addWidget(button('从网页里找视频', lambda: self.sniff_start(row.url), '',
                                     '读这个网页的源码、必要时在后台打开网页播放一下，把里面的视频地址找出来（不会弹出窗口）',
                                     'globe'))
            if why.act in (explain.LOGIN, explain.AGAIN, explain.MAYBE):
                bili, yuanbao = why.site == 'bilibili.com', why.site == 'tencent.com'      # 视频号：登录的不是微信，是元宝
                act.addWidget(button('扫码登录 B站' if bili else '登录元宝' if yuanbao else
                                     {explain.LOGIN: '去登录', explain.AGAIN: '重新登录'}.get(why.act, '登录这个网站'),
                                     lambda: self._login_for_row(token), '' if why.act == explain.MAYBE else 'primary',
                                     'B站用扫码登录（左下角头像菜单里也有）' if bili else
                                     '打开浏览器窗口登录腾讯元宝，登录好以后自动解析视频号' if yuanbao else
                                     '打开浏览器窗口登录这个网站，登录好以后自动重新解析', 'user'))
            if why.act == explain.VERIFY:
                act.addWidget(button('去验证', lambda: self.verify_for_url(row.url, why.page), 'primary', explain.VERIFY_TIP, 'user'))
            if row.outdated and self._core_new:
                act.addWidget(button('更新内核后重试', self._update_core_and_retry, 'primary',
                                     f'解析内核有新版本 {self._core_new}：更新后自动重启软件，并重新解析这个链接', 'refresh'))
        col.addLayout(act)

    def _show_help(self, title):
        from .help_ui import show_entry
        show_entry(self, title)

    def _login_for_row(self, token):
        """失败卡片上的「去登录」：登录好以后重新解析。"""
        row = self.rows.get(token)
        if row is not None:
            self.login_for_url(row.url)

    def login_for_url(self, url, then=None):
        """在内置浏览器里登录这个链接所在的网站。登录好了：之前因为没登录失败的卡片自动重新解析，再做 then"""
        from . import login_check, login_ui, site_login
        if login_check.key_of(url) == 'bilibili.com':
            self._bili_login(True)          # B站有自己的扫码登录（成功后会自动重新解析 B站的卡片）
            return
        site = site_login.guess(url)
        if site is None:
            self._open_settings('network')
            return
        if login_ui.login(self, site):
            self._after_site_login(site)
            if then:
                then()
        elif self.settings_panel is not None:
            self.settings_panel.refresh_sites()

    def verify_for_url(self, url, page='', then=None, host=None):
        """网站要人机验证（page：是哪个网页要的）：把那个网页打开给用户自己做。做完了：停在验证上的卡片、下载都接着来，再做 then"""
        from . import login_ui
        if not login_ui.verify(self, url, page, host):
            return
        key, site = human_check.key_of(url), pacing.site(url)
        self._fresh(site)
        self._look_again(*[token for token, row in self.rows.items() if site and row.gate == site or key and self._at_gate(row, key)])
        if key:
            for t in list(self.manager.tasks):
                if t.status == core.FAILED and human_check.asked(t.error, t.video.url) == key:
                    self.manager.resume(t)
        if self.settings_panel is not None:
            self.settings_panel.refresh_sites()
        if then:
            then()

    @staticmethod
    def _at_gate(row, key):
        """这张卡片没解析成、没查到更高的清晰度，是因为 key 这个网站要人机验证"""
        if row.state == 'ok':
            return key == 'douyin.com' and row.video and core.unseen(row.video.info) == 'verify'
        return row.state == 'error' and row.why.act == explain.VERIFY and row.why.site == key

    def _after_site_login(self, site):
        """登录了一个网站：之前失败的、因为它停住的，这个网站的卡片自动重新解析。"""
        from . import login_check
        self._forget_parsed(site.key)
        again = [token for token, row in self.rows.items()
                 if row.gate == site.key or row.state == 'error' and not row.why.dead and site.key in (row.why.site, login_check.key_of(row.url))]
        self._look_again(*again)
        if self.settings_panel is not None:
            self.settings_panel.refresh_sites()

    def drop_pixiv_results(self, keep_login=False):
        """登录变化时关闭旧选集、丢弃在途结果。刚登录时保留等着重新解析的登录提示卡片。"""
        from . import login_check
        self._forget_parsed('pixiv.net')
        self.manager.pause_pixiv()
        for dlg in self.findChildren(EpisodeDialog):
            if dlg.col.get('platform') == 'Pixiv' and dlg.isVisible():
                dlg.reject()
        for token, row in list(self.rows.items()):
            if login_check.key_of(row.url) != 'pixiv.net':
                continue
            if keep_login and not row.private_pick and row.state == 'error' and row.why and row.why.act in (explain.LOGIN, explain.AGAIN):
                continue
            self._remove_result(token)
        self._drop_kept_pixiv(keep_login, lambda: self.drop_pixiv_results(keep_login))

    def _remove_result(self, token):
        row = self.rows.pop(token, None)
        if row and row.card:
            self.res_list.removeWidget(row.card)
            for sp in row.card.findChildren(Spark):
                sp.set_busy(False)
            row.card.deleteLater()
        for tid in [tid for tid, t in self.task_row.items() if t == token]:
            self.task_lines.pop(tid, None)
            self.task_row.pop(tid, None)
        self._update_res_label()

    def _clear_results(self):
        self._stop_opening()
        for token in list(self.rows):
            self._remove_result(token)
        self._render_queue.clear()
        self._pan_clear_cards()
        self._tg_clear_cards()
        self.sniff_remove(update=False)
        # 不再显示的封面缩略图马上释放（下载页里的任务还在用的留着）
        self.thumbs.release(tv.cover_url for tv in self.task_views.values() if shiboken6.isValid(tv))
        self._update_res_label()

    def _failed_cards(self):
        """没解析成功的：(视频卡片的编号, 网盘和 Telegram 卡片)"""
        cards = [card for d in (self.pan_cards, self.tg_cards) for card in d.values()
                 if shiboken6.isValid(card) and card.state == 'error']
        return [t for t, r in self.rows.items() if r.state == 'error' and not r.why.dead], cards       # 链接不对的，重试也没用

    def _unseen_cards(self):
        """抖音的原片更清楚、这次没查到的"""
        return [t for t, r in self.rows.items() if r.state == 'ok' and r.video and core.unseen(r.video.info)]

    def _retry_failed(self):
        tokens, cards = self._failed_cards()
        self._look_again(*tokens, *self._unseen_cards())
        for card in cards:
            card.open()

    def _update_res_label(self):
        """更新「x / y 个视频」和首页 / 结果页的切换。一批解析结果一个个回来时合并成一次。"""
        if not self._res_label_timer.isActive():
            self._res_label_timer.start(0)

    def _do_update_res_label(self):
        lists = sum(1 for r in self.rows.values() if r.state == 'list')     # 列表卡片（B站 主页 / 收藏夹…）不算视频
        total = len(self.rows) - lists
        ok = sum(1 for r in self.rows.values() if r.state == 'ok')
        held = sum(1 for r in self.rows.values() if r.held)
        busy = sum(1 for r in self.rows.values() if r.state == 'parsing') - held
        supplement = sum(1 for r in self.rows.values() if r.state == 'parsing' and r.ks_progress)
        busy += sum(1 for card in self.pan_cards.values() if shiboken6.isValid(card) and card.state == 'opening')
        busy += sum(1 for card in self.tg_cards.values() if shiboken6.isValid(card) and card.state == 'opening')
        torrents = sum(1 for provider, _ in self.pan_cards if provider == 'torrent')
        shares = len(self.pan_cards) - torrents
        galleries = supplement + sum(1 for r in self.rows.values() if r.state == 'ok' and r.video and core.is_gallery(r.video.info))
        novels = sum(1 for r in self.rows.values() if r.state == 'ok' and r.video and core.is_novel(r.video.info))
        unit = '部小说' if novels == total else '篇图文' if galleries == total else '个作品' if galleries or novels else '个视频'
        bits = [f'{ok} / {total} {unit}' if total else '', f'{lists} 个列表' if lists else '',
                f'{shares} 个网盘分享' if shares else '', f'{torrents} 个种子' if torrents else '',
                f'{len(self.tg_cards)} 个 Telegram 对话' if self.tg_cards else '']
        if self.sniff_card is not None:
            bits.append('网页嗅探')
        txt = ' · '.join(b for b in bits if b)
        if supplement:
            txt += f' · 正在补全实况 {supplement} 篇'
            busy -= supplement
        if busy > 0:
            txt += f' · 正在解析 {busy} 个'
        held = sum(1 for r in self.rows.values() if r.held or r.again)
        if held:
            txt += f' · {held} 个先停着'
        self.res_label.set_full_text(txt)
        failed, unseen = sum(map(len, self._failed_cards())), len(self._unseen_cards())
        self.retry_btn.setText(f'重试 {failed + unseen} 个' if failed and unseen else f'再查画质 {unseen} 个' if unseen else f'重试失败的 {failed} 个')
        # 剩最后一个也要在：一屏放不下几十张卡片，没有它就得一张张翻着找。只有一张卡片时，卡片上自己就有
        self.retry_btn.setVisible(failed + unseen > 0 and len(self.rows) + len(self.pan_cards) + len(self.tg_cards) > 1)
        queued = any(map(self._queued, self.rows.values()))
        self.hold_btn.setText('暂停解析' if queued else f'继续解析 {held} 个')
        set_btn_icon(self.hold_btn, 'pause' if queued else 'play', 'text2')
        self.hold_btn.setVisible(queued or held > 0)
        self.batch_quality_btn.setVisible(len(self.rows) > 1 and any(self._can_set_quality(r) for r in self.rows.values()))
        self.batch_quality_btn.setEnabled(not self._render_queue)
        self.download_all_btn.setEnabled(bool(ok) or any(
            shiboken6.isValid(card) and card.can_download for card in self.pan_cards.values()) or any(
            shiboken6.isValid(card) and card.ready_for_batch for card in self.tg_cards.values()))
        self._sync_kept()
        self._update_parse_mode()
        self._tell_stopped()
        self._check_all_done()              # 最后一个没解析成功、先不下的、停住了的：前面的早就下完了

    # ------------------------------------------------------------ 封面
    def _on_thumb_loaded(self, url):
        pm = self.thumbs.get(url)
        for row in self.rows.values():
            if row.state == 'ok' and row.cover_url == url and row.cover is not None and shiboken6.isValid(row.cover):
                if pm:
                    row.cover.set_pixmap(pm)
                else:
                    row.cover.set_placeholder(row.video.platform)
        for tv in self.task_views.values():
            if shiboken6.isValid(tv) and tv.cover is not None and tv.cover_url == url and pm:
                tv.cover.set_pixmap(pm)
        for title, out_dir in self._pending_cover_saves.pop(url, []):
            self._write_cover(url, title, out_dir)

    def _preview_cover(self, token):
        row = self.rows.get(token)
        if not row or not row.video:
            return
        data = self.thumbs.raw_data(row.cover_url)
        if not data:
            return
        dlg = CoverDialog(data, row.video.title, self.settings.download_dir, self)
        if dlg.exec() and dlg.saved_path:
            self._cover_saved(dlg.saved_path)

    def _save_cover(self, token):
        row = self.rows.get(token)
        if not row or not row.cover_url:
            return
        url = row.cover_url
        if self.thumbs.has_raw(url):
            self._write_cover(url, row.video.title, self.settings.download_dir)
        elif url in self.thumbs.failed:
            self.notify('封面加载失败，无法保存', 'error')
        else:
            self._pending_cover_saves.setdefault(url, []).append((row.video.title, self.settings.download_dir))
            self.thumbs.request(url, row.video.info.get('webpage_url') or row.url)
            self.notify('正在获取封面…')

    def _write_cover(self, url, title, out_dir):
        data = self.thumbs.raw_data(url)
        if not data:
            self.notify('封面加载失败，无法保存', 'error')
            return
        try:
            self._cover_saved(save_cover_bytes(data, out_dir, title))
        except OSError as e:
            self.notify(f'保存封面失败：{e}', 'error')

    def _cover_saved(self, path):
        self.notify(f'封面已保存：{os.path.basename(path)}', 'ok')
        self._append_log('info', f'封面已保存 {path}')

    # ------------------------------------------------------------ 清晰度预设
    def _apply_preset(self, row):
        preset = self._preset_value()
        combo = row.combo
        if combo is None or combo.count() == 0:
            return
        opts = [combo.itemData(i) for i in range(combo.count())]
        opts = [o for o in opts if o is not None]
        idx = 0
        if opts and opts[0].convert == 'gif':         # X 的动图：默认就是存成 GIF，和清晰度预设无关
            pass
        elif opts and opts[0].kind == 'text':
            idx = next((i for i, o in enumerate(opts) if (o.format == 'epub') == self.settings.novel_epub), 0)
        elif preset == 'mp3':
            idx = next((i for i, o in enumerate(opts) if o.convert == 'mp3'), 0)
        elif preset == 'audio':
            # 音质最好的：无损 > 合并视频用的那条主音轨（音质最好的普通音轨）> 第一条音频
            idx = next((i for i, o in enumerate(opts) if o.kind == 'audio' and o.convert == 'flac'), None)
            if idx is None:
                idx = next((i for i, o in enumerate(opts) if o.kind == 'audio' and o.tag == '音频'), None)
            if idx is None:
                idx = next((i for i, o in enumerate(opts) if o.kind == 'audio'), 0)
        else:
            idx = core.pick_by_preference(opts, preset if isinstance(preset, int) else 0, self.settings.save_data)
        combo.setCurrentIndex(idx)

    @staticmethod
    def _video_choice(video, picked):
        return bool(picked and video and video.options and video.options[0].kind == 'video' and any(
            o.selection == picked and o.kind == 'video' and o.convert != 'photo_movie' and not o.preview for o in video.options))

    @staticmethod
    def _can_set_quality(row):
        if row.state != 'ok' or not row.video.options or row.video.options[0].kind != 'video' or row.combo is None:
            return False
        opt = row.combo.currentData()
        return opt is not None and opt.kind == 'video' and opt.convert != 'photo_movie' and not opt.preview

    def _batch_quality(self):
        def ready():
            return [(r.token, r.combo, r.combo.currentIndex()) for r in self.rows.values() if self._can_set_quality(r)]

        cards = ready()
        if not cards:
            return
        options = [[o for i in range(combo.count()) if (o := combo.itemData(i)) is not None] for _, combo, _ in cards]
        caps = [value for _, _, value, _ in PRESETS if isinstance(value, int)]
        choices = choose_quality(self.central, options, caps, self._preset_value(), self.settings.save_data)
        if choices is None:
            return
        if self._render_queue or ready() != cards:
            self.notify('视频列表有变化，请重新选择批量画质')
            return
        for (token, combo, _), i in zip(cards, choices):
            combo.setCurrentIndex(i)
            self.rows[token].picked = combo.currentData().selection
        self._update_res_label()
        self.notify(f'已为 {len(cards)} 个视频选择画质')

    def _ruled_by(self, picked, video):
        """自己挑的这一种归哪个设置管：'text' 小说存成哪一种，'video' 清晰度。图片怎么存、X 的动图存成什么，清晰度管不着（换成「仅音频」的除外），是空的"""
        if picked in ('txt', 'epub'):
            return 'text'
        info = video.info if video else {}
        picture = info.get('vd_gif') or info.get('vd_gallery') and str(picked).startswith('gallery')
        return '' if picture and self.settings.preset not in AUDIO_PRESETS else 'video'

    def _apply_preset_all(self, redraw=False):
        """换了「清晰度」预设：所有卡片都按新的预设选（之前手动选的不再保留）。小说、图片、X 的动图存成什么和它没有关系（见 _ruled_by）。redraw：下拉框里要不要列视频变了，整张重画"""
        self._repicked.add('video')
        for row in self.rows.values():
            mine = row.picked and self._ruled_by(row.picked, row.video or row.before) != 'video'        # 正在重新解析的也是
            if not mine:
                row.picked = None
            if row.state == 'ok' and not core.is_novel(row.video.info) and (redraw or not mine):
                (self._render_result if redraw else self._apply_preset)(row)
        self._update_res_label()

    # ------------------------------------------------------------ 下载
    def _download_row(self, token, quiet=False):
        row = self.rows.get(token)
        if not row or row.state != 'ok':
            return False
        if row.combo is None:
            if quiet and row.pending_render:
                row.auto_download = '全部下载'        # 用户点的，不用等查到更高的（见 _held）
            return False
        option = row.combo.currentData()
        if option is None:
            return False
        # 同一个视频：用「网站 + id」认（不同网站的 id 可能一样）；只下载其中一段的任务不算（整段还是可以下）
        key = video_key(row.video.info)
        pick = row.pick if option.kind == 'gallery' else None      # 图文：只下勾选的几张
        if option.kind == 'gallery' and option.format == 'gallery+video':
            from .gallery_ui import has_video
            if not has_video(row.video.info, pick):
                if not quiet:
                    self.notify('所选图片没有实况视频，请改选带实况的图片')
                return False
        for t in self.manager.tasks:
            if video_key(t.video.info) == key and t.option.selection == option.selection and not t.section and \
                    t.pick == pick and t.status in (core.QUEUED, core.RUNNING, core.MERGING, core.PAUSED):
                if row.video.platform == 'Pixiv' and t.status == core.PAUSED and (
                        row.video.info.get('vd_pixiv_uid') != t.video.info.get('vd_pixiv_uid') or
                        option.tag != t.option.tag):
                    continue
                if not quiet:
                    self.notify('这场直播已经在录了' if t.live else '这个作品已经在下载列表里了'
                                if option.kind in ('gallery', 'text') else '这个视频的该清晰度已经在下载列表里了')
                return False
        overwrite = False
        # 「全部下载」时用后台查好的记录（几百张卡片逐个查数据库、看文件在不在会卡住界面）；单独点「下载」时现查
        hist = row.hist if quiet else self._history_of(row.video)
        # 图文只选了几张：已经有的那几张会自动跳过（不覆盖），不用问
        # 直播每次录的都不一样：以前录过也照样录
        live = bool(row.video.info.get('is_live'))
        done_before = [h for h in hist if h['quality'] == option.tag and h['exists']] if not pick and not live else []
        if option.kind == 'gallery' and 'live' in option.format.split('+'):
            done_before = [h for h in done_before if not h.get('missing_live')]
        if done_before and quiet:
            return False
        if done_before:
            again = self._ask_again(row, option, option.tag, done_before)
            if again is None:
                return False
            overwrite = again
        task = core.DownloadTask(row.video, option, self.settings.download_dir, save_cover=self.settings.save_cover)
        task.cloud = self.cloud_wanted()
        task.cloud_account = self.cloud_account() if task.cloud else ''
        task.overwrite = overwrite
        task.save_subs = self.settings.save_subs
        task.save_danmaku = self.settings.save_danmaku
        task.pick = pick
        self.task_row[task.id] = token
        if row.auto_download:           # 等着查更高画质的，用户说就下现在这个：查到了也不再自动下
            row.auto_download = False
            self._render_result(row)
            self._update_res_label()
        self.manager.add(task)
        if not quiet:
            self._flash_download_button(token)
            if live:
                self.notify('开始录直播了。想停的时候点「结束录制」（方块按钮），录到的会存成 MP4', 'ok')
        return True

    def _ask_again(self, row, option, tag, recs):
        """要下的这个清晰度 / 这一段下载过了（recs：还在的那几个文件），问要不要再下。
        返回 True = 重新下载（普通视频另存），False = 不用问、直接下，None = 不下了"""
        if not will_burn(self.settings, row.video.info, option):
            # 以前下的是弹幕版，现在关掉了弹幕、要原视频：不算下载过，直接下
            recs = [h for h in recs if not os.path.splitext(h['filepath'])[0].endswith(core.BURNED_MARK)]
        if not recs:
            return False
        when = datetime.datetime.fromtimestamp(recs[0]['ts']).strftime('%m-%d %H:%M')
        choice = ui.ask(self, f'「{tag.replace("] [", " · ")}」已经下载过了',
                        f'{when} 下载的：{os.path.basename(recs[0]["filepath"])}',
                        (('取消', None, ''), ('重新下载', 'again', ''), ('打开已有文件', 'open', 'primary')), width=520)
        if choice == 'open':
            os.startfile(recs[0]['filepath'])
        return True if choice == 'again' else None

    def _download_section(self, token):
        row = self.rows.get(token)
        if not row or row.state != 'ok':
            return
        dlg = SectionDialog(row.video, self)
        if row.combo is not None and row.combo.currentData() is not None:
            # 仅音频预设过滤了卡片选项，片段窗口仍包含完整列表。
            selected = row.combo.currentData().selection
            index = next((i for i, o in enumerate(row.video.options) if o.selection == selected), None)
            if index is None:
                return
            dlg.set_quality(index)
        if not dlg.exec():
            return
        task = core.DownloadTask(row.video, dlg.option, self.settings.download_dir, save_cover=self.settings.save_cover)
        task.cloud = self.cloud_wanted()
        task.cloud_account = self.cloud_account() if task.cloud else ''
        task.section, task.precise = dlg.section, dlg.precise
        task.save_subs = False
        task.save_danmaku = self.settings.save_danmaku
        key = video_key(row.video.info)
        if any(t.tag == task.tag and t.option.format == task.option.format and video_key(t.video.info) == key and
               t.status in (core.QUEUED, core.RUNNING, core.MERGING, core.PAUSED) for t in self.manager.tasks):
            self.notify('这一段已经在下载列表里了')
            return
        again = self._ask_again(row, task.option, task.tag,
                                [h for h in self._history_of(row.video) if h['quality'] == task.tag and h['exists']])
        if again is None:
            return
        task.overwrite = again
        self.task_row[task.id] = token
        self.manager.add(task)
        self.notify('已加入片段下载', 'ok')

    def _flash_download_button(self, token):
        """点击「下载」后按钮立即变成绿色「已加入」，1.2 秒后恢复。"""
        row = self.rows.get(token)
        btn = row.dl_btn if row else None
        if btn is None or not shiboken6.isValid(btn):
            return
        live = row.video is not None and bool(row.video.info.get('is_live'))
        btn.setText('已加入')
        set_btn_icon(btn, 'check', 'on_primary')
        restyle(btn, 'done')

        def revert():
            if shiboken6.isValid(btn):
                btn.setText('录制' if live else '下载')
                set_btn_icon(btn, 'record' if live else 'download', 'on_primary')
                restyle(btn, 'primary')
        QTimer.singleShot(1200, revert)

    def _download_all(self):
        n = skipped = waiting = 0
        for token, row in list(self.rows.items()):
            if row.state == 'ok' and row.pending_render:
                row.auto_download = True
                waiting += 1
                continue
            if (row.state == 'ok' and self._wait_for_history(row.video) and not row.pick
                    and (row.auto_download or core.is_gallery(row.video.info) or any(h['exists'] for h in row.hist))):
                # 卡片打开后，用户可能移走过某一页。等后台逐页复核再决定是否补下。
                row.auto_download = True
                self._update_badge(row)
                waiting += 1
                continue
            if self._download_row(token, quiet=True):
                n += 1
            elif row.state == 'ok' and row.combo is not None and row.combo.currentData() is not None and any(
                    h['quality'] == row.combo.currentData().tag and h['exists'] for h in row.hist):
                skipped += 1
        # 网盘分享：还没下载过、不需要先登录的，按卡片里勾选的文件下载
        for card in list(self.pan_cards.values()):
            if (shiboken6.isValid(card) and card.can_download and card.tree is not None
                    and card.lines.count() == 0 and card.tree.picked()):
                card.download()
                n += 1
        # Telegram 频道：按卡片里勾选的文件下载（已经点过下载的不重复）
        for card in list(self.tg_cards.values()):
            if shiboken6.isValid(card) and card.ready_for_batch:
                card.download()
                n += 1
        if n or waiting:
            bits = [f'已添加 {n} 个下载任务'] if n else []
            if skipped:
                bits.append(f'跳过 {skipped} 个已下载过的')
            if waiting:
                bits.append(f'正在核对 {waiting} 个作品，未下载的会自动加入')
            msg = '，'.join(bits)
        else:
            msg = f'这 {skipped} 个视频都已经下载过了（单独点「下载」可以重新下载）' if skipped else '没有可下载的结果'
        self.notify(msg, 'ok' if n else 'info')

    # ------------------------------------------------------------ 右键菜单
    def open_comments(self, url, title='', count=0):
        """「抓取评论」窗口（不挡主界面）。同一个作品已经开着的、转到后台还在抓的，把原来那个拿到前面"""
        from .comment_ui import CommentDialog
        jobs = self._comment_dialogs
        jobs[:] = [d for d in jobs if shiboken6.isValid(d) and (d.isVisible() or d.running or d.verify)]     # 停在人机验证上的，要能接着点「去验证」
        for d in jobs:
            if comments.video_key(d.url) == comments.video_key(url):
                d.bring()
                return
        dlg = CommentDialog(self, url, title, count)
        dlg.setAttribute(Qt.WA_DeleteOnClose, False)
        jobs.append(dlg)
        dlg.show()

    def _copy_direct(self, token):
        row = self.rows.get(token)
        if not row or row.state != 'ok' or row.combo is None:
            return
        video, option = row.video, row.combo.currentData()
        self._direct_request += 1
        serial = self._direct_request
        self.notify('正在核对公开直链…')

        def done(url):
            if self._direct_request != serial or self.rows.get(token) is not row or row.video is not video:
                return
            if row.state != 'ok' or row.combo is None or row.combo.currentData() is not option:
                return
            if not url:
                self.notify('无法确认这个地址能直接下载，未复制')
                return
            QGuiApplication.clipboard().setText(url)
            self.notify('已复制当前清晰度的下载直链')

        def work():
            url = direct_media.verify(video.info, option)
            if shiboken6.isValid(self.bridge):
                self.bridge.ui_call.emit(lambda: done(url))
        threading.Thread(target=work, daemon=True).start()

    def _show_parsed(self, token):
        """解析卡片的「详细信息」：标题、简介看全文，能单独复制"""
        row = self.rows.get(token)
        if row and row.video:
            from . import library_ui
            library_ui.show_parsed(self, row.video, row.url)

    def _result_menu(self, token, pos):
        row = self.rows.get(token)
        if not row:
            return
        m = ui.popup_menu(self)
        ic = lambda name: icons.icon(name, c('text2'))   # noqa: E731
        copies = ()
        novel = False
        if row.state == 'ok':
            gallery, live = core.is_gallery(row.video.info), bool(row.video.info.get('is_live'))
            novel = core.is_novel(row.video.info)
            copies = details.texts(row.video.title, row.video.info.get('description'), opus=row.video.platform == 'B站' and gallery)
            m.addAction(ic('record' if live else 'download'), '录制' if live else '下载', lambda: self._download_row(token))
            if novel:
                from .pixiv_novel import series_url
                if series_url(row.video.info):
                    m.addAction(ic('list'), '解析整本', lambda: self._open_pixiv_series(token))
            elif not gallery and not live:
                m.addAction(ic('scissors'), '下载片段…', lambda: self._download_section(token))
                if row.combo is not None and direct_media.candidate(row.video.info, row.combo.currentData()):
                    m.addAction(ic('copy'), '复制下载直链', lambda: self._copy_direct(token))
            if row.cover_url and not gallery and not novel:
                m.addAction(ic('image'), '保存封面', lambda: self._save_cover(token))
                if self.thumbs.has_raw(row.cover_url):
                    m.addAction(ic('search'), '预览封面', lambda: self._preview_cover(token))
            cm_url = row.video.info.get('webpage_url') or row.url
            if comments.supported(cm_url):
                v = row.video
                m.addAction(ic('chat'), '抓取评论…', lambda: self.open_comments(cm_url, v.title, v.info.get('comment_count') or 0))
            m.addAction(ic('info'), '详细信息…', lambda: self._show_parsed(token))
            m.addSeparator()
        if row.state == 'list':
            pick = '选择作品…' if (row.collection or {}).get('kind') in ('UP 主', 'Pixiv 主页') else '选择视频…'
            m.addAction(ic('list'), pick, lambda: self._open_list(token))
            m.addSeparator()
        m.addAction(ic('refresh'), '重新解析', lambda: self._look_again(token))
        m.addAction(ic('copy'), '复制链接', lambda: QGuiApplication.clipboard().setText(row.url))
        for name, text in copies:
            m.addAction(ic('copy'), f'复制{name}', lambda name=name, text=text: (QGuiApplication.clipboard().setText(text), self.notify(f'已复制{name}')))
        m.addAction(ic('external'), '在浏览器中打开', lambda: QDesktopServices.openUrl(QUrl(row.url)))
        if (row.extra is None and row.state != 'list' and not novel and not (row.video and row.video.platform == 'Pixiv')
                and not (row.state == 'error' and explain.PAID in row.error_raw)):          # 找得到，是加了密的，下完放不出来
            m.addAction(ic('globe'), '从网页里找视频', lambda: self.sniff_start(row.url))
        if row.state == 'error':
            m.addAction(ic('copy'), '复制错误信息', lambda: QGuiApplication.clipboard().setText(logsafe.redact(row.error_raw or row.error)))
        m.addSeparator()
        m.addAction(ic('x'), '移除', lambda: self._remove_result(token))
        m.exec(pos)
