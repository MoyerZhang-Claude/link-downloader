"""桌面端文件名编辑器。保存前的预览不改设置，也不影响已排队的下载。"""
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractItemView, QGridLayout, QHBoxLayout, QListWidget, QListWidgetItem, QVBoxLayout

from . import theme, ui
from .config import FILENAME_FIELDS, FILENAME_TEMPLATES, filename_parts
from .task_files import compose_name
from .ui_kit import clear_widget, label, scroll_area


def filename_example(template):
    return compose_name(template, dict(title='今天过得好舒服', author='小林', id='A123', episode='第03集',
                                       saved=time.strftime('%Y%m%d'), published='20250816', quality='1080p')) + '.mp4'


class FilenameDialog(ui.Dialog):
    def __init__(self, host, template):
        super().__init__(host, '文件名格式', width=584)
        self._draft = ''   # 对比几个预设后再切回自定义，保留这次编辑的组合和顺序
        self.preset = ui.Combo()
        self.preset.setAccessibleName('文件名预设')
        for key, (name, _) in FILENAME_TEMPLATES.items():
            self.preset.addItem(name, key)
        self.preset.addItem('自定义组合', 'custom')
        self.head.addWidget(self.preset)
        content = clear_widget()
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 4, 4, 0)
        body.setSpacing(12)
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        grid.addWidget(label('命名项', 'headTitle'), 0, 0, 1, 2)
        self.switches = {}
        for row, (key, name) in enumerate(FILENAME_FIELDS.items(), 1):
            toggle = self.switches[key] = ui.Toggle()
            toggle.setAccessibleName(name)
            toggle.setFocusPolicy(Qt.StrongFocus)
            toggle.toggled.connect(lambda on, k=key: self._toggle(k, on))
            grid.addWidget(label(name, 'rowLabel'), row, 0)
            grid.addWidget(toggle, row, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnMinimumWidth(2, 8)
        grid.setColumnStretch(3, 2)
        header = QHBoxLayout()
        header.setSpacing(8)
        self.count = label('', 'meta')
        header.addWidget(label('顺序', 'headTitle'))
        header.addWidget(self.count)
        header.addStretch()
        self.up = ui.IconButton('arrow_up', '上移', size=28, icon_size=16)
        self.down = ui.IconButton('arrow_down', '下移', size=28, icon_size=16)
        for arrow, step in ((self.up, -1), (self.down, 1)):
            arrow.setAccessibleName(arrow.toolTip())
            arrow.setFocusPolicy(Qt.StrongFocus)
            arrow.clicked.connect(lambda _=False, n=step: self._move(n))
            header.addWidget(arrow)
        grid.addLayout(header, 0, 3)
        self.order = QListWidget()
        self.order.setAccessibleName('文件名顺序')
        self.order.setDragDropMode(QAbstractItemView.InternalMove)
        self.order.setDefaultDropAction(Qt.MoveAction)
        self.order.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.order.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.order.currentRowChanged.connect(self._arrows)
        self.order.model().rowsMoved.connect(self._custom)
        grid.addWidget(self.order, 1, 3, len(FILENAME_FIELDS), 1)
        body.addLayout(grid)
        body.addWidget(label('至少保留一项。拖动列表中的项目，或选中后用箭头调整顺序。', 'meta', wrap=True))
        card = ui.Card(radius=10, fill='subtle', border=None)
        preview = QVBoxLayout(card)
        preview.setContentsMargins(14, 10, 14, 12)
        preview.setSpacing(4)
        preview.addWidget(label('命名示例', 'meta'))
        self.example = label('', 'rowLabel', wrap=True)
        self.example.setTextInteractionFlags(Qt.TextSelectableByMouse)
        preview.addWidget(self.example)
        body.addWidget(card)
        body.addWidget(label('自定义组合用下划线连接。缺少的信息会跳过，全部缺失时用标题。只影响新加入的下载。', 'meta', wrap=True))
        self.body.addWidget(scroll_area(content))
        self.add_button('取消')
        self.add_button('保存', 'save', 'primary')
        self.preset.currentIndexChanged.connect(self._select)
        self._load(template)
        self.order.ensurePolished()
        self.order.setMinimumHeight(self.order.sizeHintForRow(0) * len(FILENAME_FIELDS) + 16)
        self.pref = (584, max(474, content.layout().totalHeightForWidth(510) + 92 + theme.fs(56)))

    def _load(self, template):
        self.order.clear()
        for key in filename_parts(template):
            self._append(key)
        self.order.setCurrentRow(0)
        self._show(template)

    def _append(self, key):
        item = QListWidgetItem(FILENAME_FIELDS[key])
        item.setData(Qt.UserRole, key)
        item.setFlags(item.flags() & ~Qt.ItemIsDropEnabled)
        self.order.addItem(item)
        self.order.setCurrentItem(item)

    def _select(self):
        preset = self.preset.currentData()
        if preset != 'custom':
            self._load(preset)
        elif self._draft:
            self._load(self._draft)
        else:
            self._custom()

    def _arrows(self):
        row = self.order.currentRow()
        self.up.setEnabled(row > 0)
        self.down.setEnabled(0 <= row < self.order.count() - 1)

    def _move(self, step):
        row = self.order.currentRow()
        if row >= 0 and 0 <= row + step < self.order.count():
            item = self.order.takeItem(row)
            self.order.insertItem(row + step, item)
            self.order.setCurrentItem(item)
            self._custom()

    def _toggle(self, key, on):
        if on:
            self._append(key)
        elif self.order.count() == 1:
            self.switches[key].set_now(True)
            return
        else:
            row = self._keys().index(key)
            self.order.takeItem(row)
            self.order.setCurrentRow(min(row, self.order.count() - 1))
        self._custom()

    def _keys(self):
        return [self.order.item(i).data(Qt.UserRole) for i in range(self.order.count())]

    def _custom(self):
        self._show('custom:' + ','.join(self._keys()))

    def _show(self, template):
        keys = filename_parts(template)
        self.template = template
        if template.startswith('custom:'):
            self._draft = template
        self.preset.blockSignals(True)
        self.preset.setCurrentIndex(self.preset.findData(template if template in FILENAME_TEMPLATES else 'custom'))
        self.preset.blockSignals(False)
        for key, toggle in self.switches.items():
            if toggle.isChecked() != (key in keys):
                toggle.set_now(key in keys)
            toggle.setEnabled(key not in keys or len(keys) > 1)
            toggle.setToolTip('至少保留一项' if not toggle.isEnabled() else '')
        self.count.setText(f'已开启 {len(keys)} 项')
        self.example.setText(filename_example(template))
        self._arrows()
