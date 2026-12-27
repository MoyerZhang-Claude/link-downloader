"""解析和下载历史、分区菜单、筛选与已下载标记。"""
import datetime
import logging
import os
import shiboken6
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLineEdit, QVBoxLayout
from . import comments, core, icons, ui
from .folder_dialog import FolderDialog, TextDialog
from .history import PAN, VIDEO
from .theme import c
from .ui import Chip, HLine
from .fmt import fmt_ago
from .ui_kit import COLUMN, button, label, clear_widget, centered, scroll_area
from .history_rows import HistoryRow, ParseRow

log = logging.getLogger('app')


class HistoryPage:
    def _item_menu(self, h, pos, after=None):
        """一条下载记录的菜单（侧边栏、历史记录、搜索里通用）：打开、重命名、移至分区……"""
        m = ui.popup_menu(self)
        ic = lambda name: icons.icon(name, c('text2'))   # noqa: E731
        exists = bool(h['filepath']) and os.path.exists(h['filepath'])
        a = m.addAction(ic('play_circle'), '打开', lambda: self._open_recent(h))
        a.setEnabled(exists)
        a = m.addAction(ic('folder'), '打开所在文件夹', lambda: self.reveal(h['filepath']))
        a.setEnabled(exists)
        if h.get('id') and (h.get('kind') or VIDEO) == VIDEO:
            m.addAction(ic('info'), '详细信息…', lambda: self._show_details(h))
        m.addSeparator()
        m.addAction(ic('edit'), '重命名…', lambda: self._rename_record(h))
        sub = m.addMenu(ic('folder_move'), '移至分区')
        kind = h.get('kind') or VIDEO
        for s in (self.history.sections(kind) if self.history else []):
            here = h.get('section_id') == s['id']
            a = sub.addAction(ic(s['icon']), s['name'] + ('（当前）' if here else ''),
                              lambda sid=s['id']: self._move_record(h, sid))
            a.setEnabled(not here)
        sub.addSeparator()
        sub.addAction(ic('folder_plus'), '新建分区…', lambda: self._new_section(move=h, kind=kind))
        if h.get('section_id'):
            sub.addAction(ic('x'), '移出分区', lambda: self._move_record(h, None))
        m.addSeparator()
        m.addAction(ic('refresh'), '重新解析', lambda: self._reparse_url(h['url']))
        m.addAction(ic('copy'), '复制原链接', lambda: QGuiApplication.clipboard().setText(h['url']))
        if comments.supported(h['url']):
            m.addAction(ic('chat'), '抓取评论…', lambda: self.open_comments(h['url'], h.get('title') or ''))
        self.cloud_record_menu(m, h)
        m.addSeparator()
        m.addAction(ic('trash'), '从历史中删除', lambda: self._delete_history(h['id']))
        m.exec(pos)
        if after:
            after()

    def _show_details(self, h):
        from . import library_ui
        library_ui.show_details(self, h)

    def _parse_menu(self, rec, pos, after=None):
        """一条解析记录的菜单（历史记录、网盘分区、搜索里通用）：重新解析、重命名、移至分区……"""
        m = ui.popup_menu(self)
        ic = lambda name: icons.icon(name, c('text2'))   # noqa: E731
        m.addAction(ic('refresh'), '重新解析', lambda: self._reparse_record(rec))
        m.addAction(ic('copy'), '复制链接', lambda: QGuiApplication.clipboard().setText(rec['url']))
        if rec['kind'] != PAN and comments.supported(rec['url']):
            m.addAction(ic('chat'), '抓取评论…', lambda: self.open_comments(rec['url'], rec.get('title') or ''))
        m.addSeparator()
        m.addAction(ic('edit'), '重命名…', lambda: self._rename_parse(rec))
        if rec['kind'] == PAN:
            sub = m.addMenu(ic('folder_move'), '移至分区')
            for s in (self.history.sections(PAN) if self.history else []):
                here = rec.get('section_id') == s['id']
                a = sub.addAction(ic(s['icon']), s['name'] + ('（当前）' if here else ''),
                                  lambda sid=s['id']: self._move_parse(rec, sid))
                a.setEnabled(not here)
            sub.addSeparator()
            sub.addAction(ic('folder_plus'), '新建分区…', lambda: self._new_section(kind=PAN, move_parse=rec))
            if rec.get('section_id'):
                sub.addAction(ic('x'), '移出分区', lambda: self._move_parse(rec, None))
        m.addSeparator()
        m.addAction(ic('trash'), '删除这条记录', lambda: self._delete_parse(rec))
        m.exec(pos)
        if after:
            after()

    def _reparse_record(self, rec):
        if self.search_panel is not None and self.search_panel.isVisible():
            self.search_panel.close_panel()
        self._reparse_url(rec['url'])

    def _rename_parse(self, rec):
        what = '网盘分享' if rec['kind'] == PAN else '视频'
        dlg = TextDialog(self, '重命名', rec['title'] or '', placeholder=rec.get('orig_title') or '',
                         hint=f'只改软件里显示的名字。留空 = 恢复成{what}原来的标题。')
        if dlg.exec():
            self.history.rename_parse(rec['id'], dlg.value)
            self._after_history_change()
            self.notify('已重命名' if dlg.value else '已恢复原标题', 'ok')

    def _move_parse(self, rec, sid):
        self.history.move_parses([rec['id']], sid)
        self._after_history_change()
        name = self.sections.get(sid, {}).get('name') if sid else None
        self.notify(f'已移至「{name}」' if name else '已移出分区', 'ok')

    def _delete_parse(self, rec):
        self.history.delete_parse(rec['id'])
        self._after_history_change()

    def _record_parse(self, kind, pkey, title, platform, uploader, url, info='', count=0, size=0):
        """解析成功后记一条解析记录（历史记录页；网盘分享还会放进网盘分区）。"""
        if not self.history or not pkey:
            return
        try:
            self.history.add_parse(kind, pkey, title, platform, uploader, url, info, count, size)
        except Exception as e:  # noqa: BLE001
            log.warning('写入解析记录失败: %s', e)
            return
        self._parse_timer.start()

    def _rename_record(self, h):
        dlg = TextDialog(self, '重命名', h['title'] or '', placeholder=h.get('orig_title') or '',
                         hint='只改软件里显示的名字，不会改动电脑上的视频文件。留空 = 恢复成视频原标题。')
        if dlg.exec():
            self.history.rename(h['id'], dlg.value)
            self._after_history_change()
            self.notify('已重命名' if dlg.value else '已恢复原标题', 'ok')

    def _move_record(self, h, sid):
        self.history.move([h['id']], sid)
        self._after_history_change()
        name = self.sections.get(sid, {}).get('name') if sid else None
        self.notify(f'已移至「{name}」' if name else '已移出分区', 'ok')

    def _new_section(self, move=None, kind=VIDEO, move_parse=None):
        what = '视频' if kind == VIDEO else '网盘'
        hidden = [s for s in self.sections.values() if s['kind'] == kind and s.get('hidden')]
        dlg = FolderDialog(self, f'新建{what}分区', hidden=hidden, on_restore=self._unhide_section)
        if not dlg.exec():
            return
        sid = self.history.create_section(dlg.name, dlg.icon, kind)
        self.sections[sid] = {'id': sid, 'name': dlg.name, 'icon': dlg.icon, 'platform': None, 'builtin': 0,
                              'count': 0, 'kind': kind}      # 侧边栏是后台刷新的：先记上，马上就能用
        if move:
            self.history.move([move['id']], sid)
        if move_parse:
            self.history.move_parses([move_parse['id']], sid)
            move = move_parse
        self.expanded_sections.add(sid)
        head = self.sec_headers[kind]
        if not head.open:
            head.open = True
            self.settings.extra['sections_open' if kind == VIDEO else 'pan_sections_open'] = True
        self._after_history_change()
        self.notify(f'已新建{what}分区「{dlg.name}」' + ('，已移进去' if move else '，右键记录可以「移至分区」'), 'ok')

    def _section_menu(self, s, pos):
        m = ui.popup_menu(self)
        ic = lambda name: icons.icon(name, c('text2'))   # noqa: E731
        m.addAction(ic('list'), f'查看全部（{s["count"]}）', lambda: self._show_section(s['id']))
        m.addSeparator()
        if s['builtin']:
            m.addAction(ic('edit'), '重命名分区…', lambda: self._edit_section(s))
            m.addAction(ic('eye_off'), '从侧边栏移除', lambda: self._hide_section(s))
            hint = m.addAction(f'{s["name"]} 的视频下载后会自动放进来' if s['kind'] == VIDEO
                               else f'解析过的{s["name"]}分享会自动放进来')
            hint.setEnabled(False)
        else:
            m.addAction(ic('edit'), '编辑分区…', lambda: self._edit_section(s))
            m.addAction(ic('trash'), '删除分区', lambda: self._delete_section(s))
        m.exec(pos)

    def _hide_section(self, s):
        """内置分区不能删（同平台的下载会自动放进去），但可以不在侧边栏显示"""
        self.history.set_section_hidden(s['id'], True)
        self._after_history_change()
        title = '视频分区' if s['kind'] == VIDEO else '网盘分区'
        self.notify(f'已从侧边栏移除「{s["name"]}」，里面的记录还在。想找回：点「{title}」右边的 +，再点「已移除」')

    def _side_header_menu(self, kind, pos):
        """「视频分区 / 网盘分区」标题的右键菜单：新建分区、找回移除的分区"""
        m = ui.popup_menu(self)
        ic = lambda name: icons.icon(name, c('text2'))   # noqa: E731
        title = '视频分区' if kind == VIDEO else '网盘分区'
        m.addAction(ic('folder_plus'), f'新建{title}…', lambda: self._new_section(kind=kind))
        hidden = [s for s in self.sections.values() if s['kind'] == kind and s.get('hidden')]
        if hidden:
            m.addSeparator()
            head = m.addAction('移除过的分区（点一下放回侧边栏）')
            head.setEnabled(False)
            for s in hidden:
                m.addAction(ic(s['icon']), s['name'], lambda s=s: self._unhide_section(s))
        m.exec(pos)

    def _unhide_section(self, s):
        self.history.set_section_hidden(s['id'], False)
        self._after_history_change()
        self.notify(f'「{s["name"]}」已放回侧边栏')

    def _edit_section(self, s):
        dlg = FolderDialog(self, '编辑分区', s['name'], s['icon'], icon_editable=not s['builtin'])
        if dlg.exec():
            self.history.update_section(s['id'], dlg.name, None if s['builtin'] else dlg.icon)
            self._after_history_change()

    def _delete_section(self, s):
        if not ui.confirm(self, f'删除分区「{s["name"]}」？', '里面的记录和文件不会被删除，会回到所属平台的分区。',
                          ok='删除分区', danger=True):
            return
        self.history.delete_section(s['id'])
        if self.hist_section == s['id']:
            self.hist_section = None
        self._after_history_change()
        self.notify(f'已删除分区「{s["name"]}」')

    def _show_section(self, sid):
        """「查看全部」：打开历史记录页，只看这个分区（sid 为 None = 全部解析记录）。
        视频分区里是下载好的视频，网盘分区里是网盘分享的解析记录。"""
        kind = self.sections.get(sid, {}).get('kind') if sid else None
        self.hist_section = sid
        self.hist_mode = 'downloads' if kind == VIDEO else 'parses'
        self.hist_kind = kind if kind == PAN else None
        self._go('history')

    def _show_downloads(self):
        """「查看全部下载好的视频」"""
        self.hist_mode, self.hist_section, self.hist_kind = 'downloads', None, None
        self._go('history')

    # 历史页 ----------------------------------------------------------
    def _build_history_page(self):
        page = clear_widget('page')
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.hist_count = label('', 'meta')
        self.hist_clear_btn = button('清空历史', self._clear_history, 'danger', icon='trash', icon_role='err')
        self.hist_view = ui.Segmented([('list', 'list', '列表'), ('grid', 'grid', '大封面')],
                                      'grid' if self.settings.library_view == 'grid' else 'list')
        self.hist_view.changed.connect(self._set_library_view)
        self.hist_view.hide()               # 只有「已下载的视频」能切换（解析记录没有封面）
        self.hist_pick = button('多选', lambda: self._pick_history(not self.hist_picking))
        self.hist_all = button('全选', self._pick_all)
        self.hist_send = button('全部解析', self._send_history, 'primary')
        self.hist_delete = button('全部删除', self._delete_picked, 'danger', icon='trash', icon_role='err')
        self.hist_pick.hide()
        head = self._page_header('历史记录', [self.hist_view, self.hist_pick, self.hist_clear_btn], self.hist_count)
        hv = head.layout()
        self.hist_search = QLineEdit()
        self.hist_search.setObjectName('search')
        self.hist_search.setPlaceholderText('搜索标题、作者或平台')
        self.hist_search.setClearButtonEnabled(True)
        self._search_action = self.hist_search.addAction(icons.icon('search', c('text3'), 18),
                                                         QLineEdit.LeadingPosition)
        self.hist_search.textChanged.connect(self._search_changed)
        self._hist_timer = QTimer(self)
        self._hist_timer.setSingleShot(True)
        self._hist_timer.setInterval(200)
        self._hist_timer.timeout.connect(lambda: self._refresh_history(reset=True))
        hv.addSpacing(8)
        hv.addWidget(self.hist_search)
        # 按分区筛选
        chips = clear_widget()
        self.hist_filters = QHBoxLayout(chips)
        self.hist_filters.setContentsMargins(0, 4, 0, 4)
        self.hist_filters.setSpacing(6)
        fsa = scroll_area(chips, bar='overlay')      # 只横着滚：右边不用留竖滚动条的位置
        fsa.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        fsa.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        fsa.setFixedHeight(48)
        hv.addSpacing(4)
        hv.addWidget(fsa)
        self.hist_actions = clear_widget()
        actions = QHBoxLayout(self.hist_actions)
        actions.setContentsMargins(0, 0, 0, 2)
        actions.setSpacing(8)
        actions.addWidget(self.hist_all)
        actions.addStretch(1)
        actions.addWidget(self.hist_delete)
        actions.addWidget(self.hist_send)
        self.hist_actions.hide()
        hv.addWidget(self.hist_actions)
        v.addWidget(centered(head, COLUMN, (32, 0, 32, 0)))
        col = clear_widget()
        self.hist_list = QVBoxLayout(col)
        self.hist_list.setContentsMargins(0, 0, 0, 24)
        self.hist_list.setSpacing(0)
        self.hist_list.addStretch(1)
        lane = ui.SCROLL_LANE           # 和上面的标题、搜索框左右对齐
        self.hist_scroll = scroll_area(centered(col, COLUMN, (32 - lane, 0, 32 - lane, 0)), bar='fluent_center')
        v.addWidget(self.hist_scroll, 1)
        return page

    # ------------------------------------------------------------ 下载历史
    def _history_of(self, video):
        if not self.history or not video:
            return []
        try:
            return self.history.lookup(video.info)
        except Exception as fallback:  # noqa: BLE001
            logging.getLogger(__name__).info('读取下载历史失败：%s', type(fallback).__name__)
            return []

    def _update_badge(self, row):
        """「已下载」标记：下载记录和文件还在不在放到后台线程去查（下载目录在慢盘上时不卡界面），查完再显示。"""
        if row.video is None or not self.history:
            return
        video, token = row.video, row.token
        request = row._badge_request = object()

        def ready(recs):
            # 补页后会再查一次；慢盘上，补页前的结果可能反而最后到。
            if self.rows.get(token) is row and row.video is video and row._badge_request is request:
                self._show_badge(token, recs)
        self._bg(lambda: self._history_of(video), ready, '查询下载记录')

    def _show_badge(self, token, recs):
        row = self.rows.get(token)
        if row is None:
            return
        row.hist = recs
        if row.auto_download and row.video.platform == 'Pixiv' and row.state == 'ok' and row.combo is not None:
            self._autodownload_ready(row)
        badge = row.badge
        if badge is None or not shiboken6.isValid(badge):
            return
        recs = [h for h in recs if h['exists'] or h.get('partial')]
        if not recs:
            badge.hide()
            return
        qualities = list(dict.fromkeys((h.get('partial') or h['quality']).replace('] [', ' · ') for h in recs))
        badge.setText('已下载 ' + '、'.join(qualities[:2]) + (f' 等 {len(qualities)} 个' if len(qualities) > 2 else ''))
        badge.setToolTip('\n'.join(
            f'{datetime.datetime.fromtimestamp(h["ts"]).strftime("%Y-%m-%d %H:%M")}  {h["filepath"]}' for h in recs))
        badge.show()

    def _history_scope(self):
        return self.hist_mode, self.hist_kind, self.hist_section, self.hist_search.text().strip()

    def _search_changed(self):
        self._hist_gen += 1
        self._pick_history(False)
        self._hist_timer.start()

    def _pick_history(self, active):
        ready = self.hist_scope == self._history_scope() and bool(self.hist_rows)
        self.hist_picking = active and ready
        self.hist_pick.setVisible(ready)
        self.hist_pick.setEnabled(not self.hist_submitting)
        self.hist_clear_btn.setEnabled(not self.hist_submitting)
        self.hist_pick.setText('取消多选' if self.hist_picking else '多选')
        self.hist_clear_btn.setVisible(ready and not self.hist_picking and self.hist_section is None
                                       and not self.hist_search.text().strip())
        if not self.hist_picking:
            self.hist_selected.clear()
        for row in self.hist_rows:
            row.pick.setVisible(self.hist_picking)
            row.pick.setChecked(row.rec['id'] in self.hist_selected)
            if self.hist_picking:
                (row.ops if hasattr(row, 'ops') else row.more).hide()
        self.hist_actions.setVisible(self.hist_picking)
        self._pick_count()

    def _pick_row(self, row_id, checked):
        if self.hist_picking and row_id in self.hist_targets:
            if checked:
                self.hist_selected.add(row_id)
            else:
                self.hist_selected.discard(row_id)
            self._pick_count()

    def _pick_all(self):
        if not self.hist_picking or self.hist_scope != self._history_scope():
            return
        self.hist_selected = set() if len(self.hist_selected) == len(self.hist_targets) else set(self.hist_targets)
        for row in self.hist_rows:
            row.pick.setChecked(row.rec['id'] in self.hist_selected)
        self._pick_count()

    def _pick_count(self):
        n, total = len(self.hist_selected), len(self.hist_targets)
        self.hist_all.setText('取消全选' if n and n == total else f'全选（{total}）')
        self.hist_send.setText(f'重新解析（{n}）' if n else '全部解析')
        self.hist_delete.setText(f'删除（{n}）' if n else '全部删除')
        self.hist_actions.setEnabled(self.hist_picking and not self.hist_submitting and bool(total))

    def _delete_picked(self):
        self._confirm_history_delete(picking=True)

    def _confirm_history_delete(self, picking):
        """顶部清空和多选共用同一份删除范围，确认时新到的记录不在其中。"""
        scope = self.hist_scope
        if (not self.history or self.page != 'history' or self.hist_submitting or self.hist_picking != picking
                or scope != self._history_scope()):
            return
        mode, kind, section, search = scope
        if not picking and (section is not None or search):
            return
        selected = picking and bool(self.hist_selected)
        ids = list(self.hist_selected if selected else self.hist_targets)
        if not ids:
            return
        group = '已下载的视频' if mode == 'downloads' else {VIDEO: '视频', PAN: '网盘'}.get(kind, '全部')
        name = self.sections.get(section, {}).get('name') or group
        which = '下载记录' if mode == 'downloads' else '解析记录'
        where = f'「{name}」' + (f'中搜索「{search}」的结果' if search else '')
        title = '删除' if selected else '删除全部'
        if not ui.confirm(self, f'{title} {len(ids)} 条{which}？',
                          f'只删除{where}中的这些记录，已下载的文件会保留。删除后无法恢复记录。',
                          ok='删除', danger=True):
            return
        if self.page != 'history' or scope != self._history_scope() or self.hist_picking != picking:
            return
        self.hist_submitting = True
        self._pick_history(False)
        h = self.history

        def remove():
            try:
                return len(h.delete_selected(*scope, ids))
            except Exception:
                log.exception('批量删除历史记录失败')
                return None

        def done(removed):
            self.hist_submitting = False
            self._after_history_change()
            if removed is None:
                self.notify('删除失败，请稍后重试', 'error')
            else:
                self.notify(f'已删除 {removed} 条{which}，已下载的文件会保留')

        self._bg(remove, done, '删除历史记录')

    def _send_history(self):
        if self.hist_submitting or not self.hist_picking or self.hist_scope != self._history_scope():
            return
        picked = [url.strip() for i, url in self.hist_targets.items() if not self.hist_selected or i in self.hist_selected]
        urls = list(dict.fromkeys(u for u in picked if u))
        if not urls:
            self.notify('这些记录没有可以重新解析的链接', 'warning')
            return
        self.hist_submitting = True
        self._pick_history(False)

        def finished(res):
            self.hist_submitting = False
            self.hist_pick.setEnabled(True)
            self.hist_clear_btn.setEnabled(True)
            added, total = res or (0, 0)
            if total and not added:
                self._back_to_results()
            self.notify(f'选中 {len(picked)} 条，开始解析 {added} 条，重复或已有 {len(picked) - len(urls) + total - added} 条，'
                        f'未识别 {max(0, len(urls) - total)} 条', 'info' if total else 'error')

        self._submit_text('\n'.join(urls), finished, preserve=True)

    def _refresh_history(self, reset=False):
        """历史记录页：解析记录（全部 / 视频 / 网盘 / 某个网盘分区），或者下载好的视频（全部 / 某个视频分区）。
        数据库和「文件还在不在」在后台线程里查，查完再画出来。"""
        if self.page == 'history':
            self._nav_push()             # 在历史记录页里换了分区 / 类别：也能后退回去
        if self.hist_scope != self._history_scope():
            self._pick_history(False)
        if reset:
            self._hist_limit = 150
        if not self.history:
            self.hist_count.setText('历史记录不可用')
            return
        self._hist_gen += 1
        gen = self._hist_gen
        search = self.hist_search.text().strip()
        section, mode, kind_sel, limit = self.hist_section, self.hist_mode, self.hist_kind, self._hist_limit
        h = self.history
        grid = mode == 'downloads' and self.settings.library_view == 'grid'

        def work():
            secs = {s['id']: s for s in h.sections()}
            sec_id = section if section in secs else None
            sec = secs.get(sec_id)
            if mode == 'downloads':
                recs = h.recent(search, limit=limit + 1, section=sec_id, kind=VIDEO)
                total = h.count(sec_id, VIDEO)
                for r in recs[:limit]:
                    r['exists'] = bool(r['filepath']) and os.path.exists(r['filepath'])
                metas = h.details([r['id'] for r in recs[:limit]]) if grid else {}
            else:
                kind = None if sec else kind_sel
                recs = h.parses(search, limit=limit + 1, kind=kind, section=sec_id)
                total = h.parse_count(kind, sec_id)
            counts = {None: h.parse_count(), VIDEO: h.parse_count(kind=VIDEO), PAN: h.parse_count(kind=PAN),
                      'downloads': h.count(kind=VIDEO)}
            # 页面只建前几百个控件。其余记录只读编号和链接，用于跨页全选。
            targets = (dict(h.targets(mode, kind_sel, sec_id, search)) if len(recs) > limit else
                       {r['id']: r['url'] or '' for r in recs})
            return {'secs': secs, 'recs': recs, 'total': total, 'targets': targets, 'counts': counts, 'search': search, 'limit': limit,
                    'metas': metas if grid else None}

        def done(m):
            if gen == self._hist_gen:          # 又换了筛选 / 搜索词：这次的结果已经过时
                self._apply_history(m)
        self._bg(work, done, '读取历史记录')

    def _apply_history(self, m):
        self.hist_targets = m['targets']
        had_selection = bool(self.hist_selected)
        self.hist_selected.intersection_update(self.hist_targets)
        self.hist_rows = []
        lay = self.hist_list
        while lay.count() > 1:
            w = lay.takeAt(0).widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self.sections = m['secs']
        if self.hist_section not in self.sections:
            self.hist_section = None
        self._build_hist_filters(m['counts'])
        search, limit = m['search'], m['limit']
        sec = self.sections.get(self.hist_section) if self.hist_section else None
        downloads = self.hist_mode == 'downloads'
        recs, total = m['recs'], m['total']
        if downloads:
            head = f'「{sec["name"]}」分区 {total} 个下载好的视频' if sec else f'下载好的视频 {total} 个'
        else:
            kind = None if sec else self.hist_kind
            what = {VIDEO: '视频', PAN: '网盘分享'}.get(kind, '')
            head = (f'「{sec["name"]}」分区 {total} 个网盘分享，点一下重新解析' if sec else
                    f'共 {total} 条{what}解析记录，点一下重新解析')
        more = len(recs) > limit
        recs = recs[:limit]
        self.hist_count.setText(head + (f'；找到 {len(recs)}{"+" if more else ""} 条' if search else ''))
        self.hist_clear_btn.setText('清空下载记录' if downloads else '清空历史')
        self.hist_view.setVisible(downloads)
        i = 0
        if m['metas'] is not None and recs:
            grid = self._video_grid(recs, m['metas'])
            self.hist_rows.extend(grid.cards)
            lay.insertWidget(0, grid)
            i, recs_left = 1, []
        else:
            recs_left = recs
        for h in recs_left:
            if i:
                lay.insertWidget(i, HLine(margin=12))
                i += 1
            row = HistoryRow(self, h) if downloads else ParseRow(self, h)
            self.hist_rows.append(row)
            lay.insertWidget(i, row)
            i += 1
        for row in self.hist_rows:
            row.pick.clicked.connect(lambda checked, rid=row.rec['id']: self._pick_row(rid, checked))
        scope = self._history_scope()
        # 刷新时若最后一条勾选记录已被移走，退出多选，避免「删除」悄悄变成「全部删除」。
        keep = self.hist_picking and self.hist_scope == scope and (not had_selection or bool(self.hist_selected))
        self.hist_scope = scope
        self._pick_history(keep)
        if more:
            b = button('显示更多', self._more_history, 'ghost')
            lay.insertWidget(i, b, 0, Qt.AlignHCenter)
            i += 1
        if not recs:
            if search:
                t, sub = '没有找到记录', '换个关键词试试'
            elif downloads:
                t, sub = '还没有下载好的视频', '视频下载完成后会记录在这里，方便再次打开'
            else:
                t, sub = '还没有解析记录', '解析过的视频和网盘分享会记录在这里，点一下就能重新解析'
            lay.insertWidget(0, self._empty_state(t, sub))

    def _set_library_view(self, view):
        if view != self.settings.library_view:
            self.settings.library_view = view
            self.setting_changed('library_view')
            self._refresh_history()

    def _video_grid(self, recs, metas):
        """「已下载的视频」的大封面样式"""
        from . import library_ui
        if self.library_covers is None:
            self.library_covers = library_ui.LibraryCovers(self.thumbs, self)
        cards = []
        for h in recs:
            bits = [h['platform'], (h['quality'] or '').replace('] [', ' · '), core.fmt_size(h['size']) if h['size'] else '', fmt_ago(h['ts'])]
            if self.cloud_uploaded(h['filepath']):
                bits.append('已传到云盘')
            cards.append(library_ui.VideoCard(self, self.library_covers, h, metas.get(h['id']), bits))
        return library_ui.VideoGrid(self.library_covers, cards)

    def _build_hist_filters(self, counts):
        """历史记录页顶部的筛选：全部 / 视频 / 网盘 是解析记录，「已下载的视频」是下载好的视频；
        选了网盘或已下载的视频后，再列出对应的分区。counts：各类记录的条数（后台查好的）。"""
        self._clear_layout(self.hist_filters)
        sec = self.sections.get(self.hist_section)
        downloads = self.hist_mode == 'downloads'
        kind = None if downloads else (sec['kind'] if sec else self.hist_kind)
        chips = [(f'全部 {counts[None]}', 'list', not downloads and kind is None, lambda: self._filter_kind(None)),
                 (f'视频 {counts[VIDEO]}', 'film', not downloads and kind == VIDEO, lambda: self._filter_kind(VIDEO)),
                 (f'网盘 {counts[PAN]}', 'folder', not downloads and kind == PAN and sec is None,
                  lambda: self._filter_kind(PAN)),
                 (f'已下载的视频 {counts["downloads"]}', 'download', downloads and sec is None,
                  self._show_downloads_here)]
        group = VIDEO if downloads else (PAN if kind == PAN else None)
        if group:
            chips.append(None)           # 分隔
            chips += [(f'{s["name"]} {s["count"]}', s['icon'], s['id'] == self.hist_section,
                       lambda sid=s['id']: self._filter_history(sid))
                      for s in self.sections.values() if s['kind'] == group]
        for item in chips:
            if item is None:
                bar = QFrame()
                bar.setFixedSize(1, 20)
                col = c('border_strong')
                bar.setStyleSheet(f'background: rgba({col.red()}, {col.green()}, {col.blue()}, {col.alpha()});')
                self.hist_filters.addSpacing(4)
                self.hist_filters.addWidget(bar, 0, Qt.AlignVCenter)
                self.hist_filters.addSpacing(4)
                continue
            text, icon, on, slot = item
            chip = Chip(text, icon, checkable=True, height=32)
            chip.setChecked(on)
            chip.clicked.connect(lambda _=False, f=slot: f())
            self.hist_filters.addWidget(chip)
        self.hist_filters.addStretch(1)

    def _filter_kind(self, kind):
        self.hist_mode, self.hist_kind, self.hist_section = 'parses', kind, None
        self._refresh_history(reset=True)

    def _show_downloads_here(self):
        self.hist_mode, self.hist_kind, self.hist_section = 'downloads', None, None
        self._refresh_history(reset=True)

    def _filter_history(self, sid):
        kind = self.sections.get(sid, {}).get('kind') if sid else None
        self.hist_section = sid
        self.hist_mode = 'downloads' if kind == VIDEO else 'parses'
        if kind == PAN:
            self.hist_kind = PAN
        self._refresh_history(reset=True)

    def _more_history(self):
        self._hist_limit += 300
        self._refresh_history()

    def _reparse_url(self, url):
        """重新解析一条记录的链接；已经在解析列表里的，直接跳到那张卡片。"""
        if not url:
            return

        def submitted(res):
            if res and res[0]:
                self.notify('已加入解析列表')
            elif res and res[1]:
                if self.fresh:
                    self._back_to_results()
                else:
                    self._go('parse')
                card = self._pan_last_hit or next((r.card for r in self.rows.values() if r.url == url), None)
                if card is not None and shiboken6.isValid(card):
                    QTimer.singleShot(50, lambda: shiboken6.isValid(card) and self.res_scroll.ensureWidgetVisible(card, 0, 40))
                self.notify('已经在解析列表里了')

        self._submit_text(url, submitted)

    def _delete_history(self, row_id):
        self.history.delete(row_id)
        self._after_history_change()

    def _clear_history(self):
        self._confirm_history_delete(picking=False)

    def _after_history_change(self):
        if self.page == 'history':
            self._refresh_history()
        self._refresh_sidebar()
        for r in self.rows.values():
            self._update_badge(r)
