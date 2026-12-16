"""Claude 风格的界面组件（全部自绘，颜色取自 theme.P，切换深浅色后自动跟着变）。

- Spark：应用标志（星芒 + 下载箭头），解析时会「呼吸」
- IconButton / Chip / NavItem / SelectButton：图标按钮、胶囊按钮、侧边栏项目、带下拉箭头的文字按钮
- Composer：圆角大输入框（Enter 发送、Shift+Enter 换行）
- Card / ProgressLine / Toggle / Segmented / Avatar / PlatformTag / Overlay
- 窗口外观：Win11 标题栏配色、菜单圆角
"""
import ctypes
import math
import re
import sys
import time
import weakref

import shiboken6
from PySide6.QtCore import (
    Property, QAbstractAnimation, QEasingCurve, QEvent, QEventLoop, QObject, QPoint, QPointF, QPropertyAnimation,
    QRect, QRectF, QSize, Qt, QTimer, QVariantAnimation, Signal,
)
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPainterPathStroker, QPen, QPixmap, QTransform,
)
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QButtonGroup, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLayout, QMainWindow,
    QMenu, QPlainTextEdit, QProxyStyle, QPushButton, QScrollArea, QScrollBar, QSizePolicy, QStyle, QStyledItemDelegate,
    QStyleOptionButton, QStyleOptionComboBox, QStyleOptionMenuItem, QStyleOptionSlider, QStylePainter, QToolTip,
    QVBoxLayout, QWidget,
)

from . import icons, theme
from .theme import PLATFORM_COLORS, P, c
from .titlebar import TITLE_H, WIN_RADIUS


_font_cache = {}


def px_font(size, weight=None, family=None, area='main'):
    """按像素大小取界面字体（按「设置 → 字体」的字号缩放；area='side' 用侧边栏的比例）。
    结果有缓存：自绘控件每次重画都要用字体，滚动时一帧会画几十个条目。"""
    key = (size, weight, family, area)
    f = _font_cache.get(key)
    if f is None:
        f = QFont(family) if family else QFont(QApplication.font())
        f.setPixelSize(theme.fs(size, area))
        if weight:
            f.setWeight(QFont.Weight(weight))
        _font_cache[key] = f
    return f


_metrics_cache = {}


def px_metrics(size, weight=None, area='main'):
    key = (size, weight, area)
    fm = _metrics_cache.get(key)
    if fm is None:
        fm = _metrics_cache[key] = QFontMetrics(px_font(size, weight, area=area))
    return fm


def scaled(px, area='main'):
    """需要随字号变大的尺寸（只放大不缩小，默认 100% 字号下保持原值）。"""
    return round(px * max(1.0, theme.font_factor(area)))


def side_h(h):
    """侧边栏条目的高度：字号调大时跟着变高，免得字被切掉"""
    return scaled(h, 'side')


def sync_layout(lay, desired):
    """增量更新一个纵向列表，只增删改变化的条目（不是整个删掉重建，所以不闪、滚动位置不动）。
    desired：[(键, 签名, 创建函数() -> 控件, 更新函数(控件) 或 None)]，按显示顺序。
    键相同、签名也相同的控件原样保留；签名变了的调用更新函数（没有就重新创建）。"""
    items = getattr(lay, '_vd_items', None)
    if items is None:
        items = lay._vd_items = {}
    keys = {d[0] for d in desired}

    def drop(w):
        lay.removeWidget(w)
        w.hide()               # 立刻从界面上拿掉（deleteLater 要等事件循环，期间会和新内容叠在一起）
        w.setParent(None)
        w.deleteLater()

    for key in [k for k in items if k not in keys]:
        drop(items.pop(key)[0])
    for i, (key, sig, make, update) in enumerate(desired):
        cur = items.get(key)
        if cur is None:
            w = make()
            lay.insertWidget(i, w)
        else:
            w, old = cur
            if old != sig and (update is None or update(w) is False):
                drop(w)
                w = make()
                lay.insertWidget(i, w)
            elif lay.indexOf(w) != i:
                lay.removeWidget(w)
                lay.insertWidget(i, w)
        items[key] = (w, sig)


# ---------------------------------------------------------------- 「显示功能说明」开关（设置 → 常规）
_tips = {'on': True}
_tip_widgets = weakref.WeakSet()


class _TipSignals(QObject):
    changed = Signal(bool)


tip_signals = _TipSignals()


def tips_on():
    """解释功能的小字要不要显示（关掉后界面更干净；状态、错误、警告不受影响）。"""
    return _tips['on']


def mark_tip(w):
    """把一个控件登记为「功能说明」：开关关掉时隐藏，打开时显示。返回它自己。
    只登记纯说明的文字（解释功能、使用建议、空状态下引导新手的副标题）；状态、错误、警告不要登记。"""
    _tip_widgets.add(w)
    if not _tips['on']:
        w.hide()        # 只能隐藏：还没放进窗口的控件调用 show 会变成一个独立的小窗口闪一下
    return w


def set_tips(on):
    """切换「显示功能说明」，立即生效。"""
    _tips['on'] = bool(on)
    for w in list(_tip_widgets):
        if shiboken6.isValid(w) and w.parentWidget() is not None:
            w.setVisible(_tips['on'])
    tip_signals.changed.emit(_tips['on'])


# ---------------------------------------------------------------- 动画时钟（所有动画共用一个定时器）

class _Clock(QObject):
    def __init__(self):
        super().__init__()
        self.items = weakref.WeakSet()
        self.timer = QTimer(self)
        self.timer.setInterval(33)
        self.timer.timeout.connect(self._tick)

    def add(self, w):
        self.items.add(w)
        if not self.timer.isActive():
            self.timer.start()

    def remove(self, w):
        self.items.discard(w)
        if not self.items:
            self.timer.stop()

    def _tick(self):
        for w in list(self.items):
            if not shiboken6.isValid(w):
                self.items.discard(w)
            elif w.isVisible():
                w.update()
        if not self.items:
            self.timer.stop()


_clock = None


def clock():
    global _clock
    if _clock is None:
        _clock = _Clock()
    return _clock


# ---------------------------------------------------------------- 星芒标志

_LENGTHS = [0.300, 0.214, 0.270, 0.206, 0.188, None, 0.180, 0.274, 0.202, 0.288]


def _ray(length, w_base, w_tip):
    r = w_tip / 2
    tip_x = max(length - r, r)
    p = QPainterPath()
    p.moveTo(0, -w_base / 2)
    p.lineTo(tip_x, -r)
    p.arcTo(QRectF(tip_x - r, -r, 2 * r, 2 * r), 90, -180)
    p.lineTo(0, w_base / 2)
    p.closeSubpath()
    return p


def _rounded_tri(pts, radius):
    p = QPainterPath()
    n = len(pts)
    for i in range(n):
        prev, cur, nxt = pts[i - 1], pts[i], pts[(i + 1) % n]
        v1 = (prev[0] - cur[0], prev[1] - cur[1])
        l1 = math.hypot(*v1)
        v1 = (v1[0] / l1, v1[1] / l1)
        v2 = (nxt[0] - cur[0], nxt[1] - cur[1])
        l2 = math.hypot(*v2)
        v2 = (v2[0] / l2, v2[1] / l2)
        ang = math.acos(max(-1.0, min(1.0, v1[0] * v2[0] + v1[1] * v2[1])))
        d = radius / math.tan(ang / 2)
        a = (cur[0] + v1[0] * d, cur[1] + v1[1] * d)
        b = (cur[0] + v2[0] * d, cur[1] + v2[1] * d)
        p.moveTo(*a) if i == 0 else p.lineTo(*a)
        p.quadTo(cur[0], cur[1], *b)
    p.closeSubpath()
    return p


def spark_paths(T, t=None):
    """图标里的星芒 + 下载箭头（与 app 图标同一图形），T 为图块边长。t 不为 None 时按时间做呼吸动画。"""
    cx, cy = 0.5 * T, 0.415 * T
    out = []
    for i, L in enumerate(_LENGTHS):
        if not L:
            continue
        k = 1.0 if t is None else 1 + 0.17 * math.sin(t * 2 * math.pi / 1.3 - i * 0.85)
        out.append(QTransform().translate(cx, cy).rotate(-90 + 36 * i).map(_ray(L * T * k, 0.092 * T, 0.068 * T)))
    hub = QPainterPath()
    hub.addEllipse(QPointF(cx, cy), 0.094 * T, 0.094 * T)
    out.append(hub)
    dy = 0 if t is None else 0.03 * T * (0.5 - 0.5 * math.cos(t * 2 * math.pi / 1.3))
    stem = QPainterPath()
    sw = 0.080 * T
    stem.addRoundedRect(QRectF(cx - sw / 2, cy, sw, 0.242 * T + dy), sw / 2, sw / 2)
    out.append(stem)
    hy, hx = cy + 0.222 * T + dy, 0.112 * T
    out.append(_rounded_tri([(cx - hx, hy), (cx + hx, hy), (cx, cy + 0.342 * T + dy)], 0.026 * T))
    return out


class Spark(QWidget):
    """应用标志。set_busy(True) 时星芒按顺序伸缩、箭头上下轻点，像在「思考」。"""

    def __init__(self, size=28, parent=None, color_role='brand'):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.role = color_role
        self._busy = False
        self._t0 = time.monotonic()
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def set_busy(self, on):
        if on == self._busy:
            return
        self._busy = on
        if on:
            self._t0 = time.monotonic()
            clock().add(self)
        else:
            clock().remove(self)
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        S = min(self.width(), self.height())
        T = S / 0.80
        p.translate(self.width() / 2 - 0.5 * T, self.height() / 2 - 0.44 * T)
        p.setPen(Qt.NoPen)
        p.setBrush(c(self.role))
        t = (time.monotonic() - self._t0) if self._busy else None
        for path in spark_paths(T, t):
            p.drawPath(path)


# ---------------------------------------------------------------- 按钮

def _mix(a, b, t):
    """按比例 t（0~1）在预乘 Alpha 空间混合两种 QColor，避免透明色与不透明色过渡时中间发红/发暗闪烁。"""
    t = max(0.0, min(1.0, float(t)))
    aa, ba = a.alphaF(), b.alphaF()
    a_out = aa + (ba - aa) * t
    if a_out <= 1e-6:
        return QColor(0, 0, 0, 0)
    r = (a.redF() * aa + (b.redF() * ba - a.redF() * aa) * t) / a_out
    g = (a.greenF() * aa + (b.greenF() * ba - a.greenF() * aa) * t) / a_out
    bl = (a.blueF() * aa + (b.blueF() * ba - a.blueF() * aa) * t) / a_out
    return QColor.fromRgbF(max(0.0, min(1.0, r)), max(0.0, min(1.0, g)), max(0.0, min(1.0, bl)), a_out)


def _over(bg, fg):
    """把半透明前景色 fg 叠到背景色 bg 上，保持按钮实色填充不透出底部投影。"""
    fa, ba = fg.alphaF(), bg.alphaF()
    out_a = fa + ba * (1.0 - fa)
    if out_a <= 1e-6:
        return QColor(0, 0, 0, 0)
    r = (fg.redF() * fa + bg.redF() * ba * (1.0 - fa)) / out_a
    g = (fg.greenF() * fa + bg.greenF() * ba * (1.0 - fa)) / out_a
    b = (fg.blueF() * fa + bg.blueF() * ba * (1.0 - fa)) / out_a
    return QColor.fromRgbF(max(0.0, min(1.0, r)), max(0.0, min(1.0, g)), max(0.0, min(1.0, b)), out_a)


def _btn_hover_fill():
    """浅色用柔和暖灰（#efeeea），深色/纯黑用比卡片亮一档的暖灰。"""
    return c('menu') if (theme.is_dark() and not theme.is_oled()) else c('selected')


class _ButtonFX(QObject):
    """按钮通用交互动效：120ms 柔和悬停过渡 + 按下轻压缩放 + 松手触发克制阻尼晃动回弹。
    所有 QPushButton 与自绘按钮（IconButton / Chip / SelectButton / UpdateHint）共用。"""

    def __init__(self, btn, wiggle=True):
        super().__init__(btn)
        self.btn = btn
        self._wiggle_on = wiggle
        self.hover = 0.0
        self.press = 0.0
        self.wiggle = 0.0
        self._ha = self._make_anim(120, QEasingCurve.OutCubic, self._set_hover)
        self._pa = self._make_anim(80, QEasingCurve.OutCubic, self._set_press)
        self._wa = self._make_anim(240, QEasingCurve.Linear, self._set_wiggle)
        btn.setAttribute(Qt.WA_Hover)
        btn.installEventFilter(self)

    def _make_anim(self, ms, curve, slot):
        a = QVariantAnimation(self)
        a.setDuration(ms)
        a.setEasingCurve(curve)
        a.valueChanged.connect(slot)
        return a

    def _set_hover(self, v):
        self.hover = float(v)
        self.btn.update()

    def _set_press(self, v):
        self.press = float(v)
        self.btn.update()

    def _set_wiggle(self, v):
        self.wiggle = float(v)
        self.btn.update()

    def _go(self, anim, cur, target, ms):
        if anim.state() == QAbstractAnimation.Running and anim.endValue() == target:
            return
        if anim.state() != QAbstractAnimation.Running and abs(cur - target) < 1e-3:
            return
        anim.stop()
        anim.setDuration(ms)
        anim.setStartValue(cur)
        anim.setEndValue(target)
        anim.start()

    def trigger_wiggle(self):
        if not self._wiggle_on or not self.btn.isEnabled():
            return
        self._wa.stop()
        self.wiggle = 0.0
        self._wa.setStartValue(0.0)
        self._wa.setEndValue(1.0)
        self._wa.start()

    def apply_transform(self, p, rect):
        """按下微缩 + 触发时的横向微摆与极轻阻尼倾角，始终留在控件边界内不裁切。"""
        s = 1.0 - 0.03 * self.press
        dx = 0.0
        deg = 0.0
        if 0.0 < self.wiggle < 1.0:
            t = self.wiggle
            env = (1.0 - t) ** 1.5
            wave = math.sin(t * 2.5 * math.pi)
            s += 0.012 * math.sin(t * math.pi) * (1.0 - t)
            dx = wave * env * 2.2
            max_deg = min(2.2, math.degrees(math.atan2(1.3, max(12.0, rect.width() * 0.5))))
            deg = wave * env * max_deg
        if abs(s - 1.0) > 1e-4 or abs(dx) > 1e-3 or abs(deg) > 1e-3:
            cx, cy = rect.center().x(), rect.center().y()
            p.translate(cx + dx, cy)
            if abs(deg) > 1e-3:
                p.rotate(deg)
            if abs(s - 1.0) > 1e-4:
                p.scale(s, s)
            p.translate(-cx, -cy)

    def eventFilter(self, obj, ev):
        et = ev.type()
        if et == QEvent.Paint and isinstance(obj, QPushButton):
            p = QPainter(obj)
            opt = QStyleOptionButton()
            obj.initStyleOption(opt)
            FluentStyle._paint_push_button(opt, p, obj)
            p.end()
            return True
        if et in (QEvent.HoverEnter, QEvent.Enter):
            if obj.isEnabled():
                self._go(self._ha, self.hover, 1.0, 120)
        elif et in (QEvent.HoverLeave, QEvent.Leave):
            self._go(self._ha, self.hover, 0.0, 140)
            self._go(self._pa, self.press, 0.0, 120)
        elif et == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
            if obj.isEnabled():
                self._go(self._pa, self.press, 1.0, 75)
        elif et == QEvent.MouseButtonRelease and ev.button() == Qt.LeftButton:
            self._go(self._pa, self.press, 0.0, 130)
            if obj.isEnabled() and obj.rect().contains(ev.position().toPoint()):
                self.trigger_wiggle()
        elif et == QEvent.EnabledChange and not obj.isEnabled():
            self._ha.stop()
            self._pa.stop()
            self._wa.stop()
            self.hover = self.press = self.wiggle = 0.0
            obj.update()
        return False


def attach_button_fx(btn, wiggle=True):
    fx = getattr(btn, '_vd_fx', None)
    if fx is None:
        fx = btn._vd_fx = _ButtonFX(btn, wiggle=wiggle)
    return fx


class _HoverButton(QAbstractButton):
    def __init__(self, parent=None, wiggle=False):
        super().__init__(parent)
        self.setAttribute(Qt.WA_Hover)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self._fx = attach_button_fx(self, wiggle=wiggle)

    def _hov(self):
        return self.underMouse() and self.isEnabled()


class IconButton(_HoverButton):
    """方形图标按钮。variant: ghost（默认，悬停才有底色）/ outline / accent（陶土橙）/ primary（深色）"""

    def __init__(self, icon, tip='', size=32, icon_size=18, variant='ghost', radius=9, parent=None):
        super().__init__(parent, wiggle=True)
        self._icon, self.variant, self.icon_px, self.radius = icon, variant, icon_size, radius
        self.setFixedSize(size, size)
        self.color_role = None
        if tip:
            self.setToolTip(tip)

    def set_icon(self, name, tip=None):
        self._icon = name
        if tip is not None:
            self.setToolTip(tip)
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1.5, 1.0, -1.5, -1.5)
        self._fx.apply_transform(p, r)
        en, down, hov, v = self.isEnabled(), self.isDown(), self._hov(), self.variant
        ht, pt = (self._fx.hover if en else 0.0), (self._fx.press if en else 0.0)
        border = None
        if v == 'accent':
            bg = c('accent_off') if not en else _mix(_mix(c('accent'), c('accent_hover'), ht), c('accent_press'), pt)
            fg = c('on_accent')
        elif v == 'primary':
            bg = c('primary_off') if not en else _mix(c('primary'), c('primary_hover'), max(ht, pt))
            fg = c('on_primary')
        else:
            if self.isChecked():
                bg = c('selected')
            elif v == 'outline':
                bg = _mix(c('surface'), _btn_hover_fill(), ht) if en else QColor(0, 0, 0, 0)
                if pt > 0.01:
                    bg = _mix(bg, c('press'), pt * 0.6)
            else:
                base_bg = QColor(c('hover'))
                base_bg.setAlpha(0)
                bg = _mix(base_bg, c('hover'), ht)
                if pt > 0.01:
                    bg = _mix(bg, c('press'), pt)
            if v == 'outline':
                border = _mix(c('border'), c('border_strong'), ht * 0.55) if en else c('border')
            fg = c(self.color_role) if self.color_role else _mix(c('text3'), c('text'), 1.0 if self.isChecked() else ht)
            if not en:
                fg = c('text4')
        if v == 'outline' and en and pt < 0.9:
            sh = QColor(0, 0, 0, round((14 if not theme.is_dark() else 42) * (1.0 - pt)))
            p.setPen(Qt.NoPen)
            p.setBrush(sh)
            p.drawRoundedRect(r.translated(0, 1.0), self.radius, self.radius)
        if bg.alpha() > 0:
            p.setPen(Qt.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(r, self.radius, self.radius)
        if border is not None:
            p.setPen(QPen(border, 1))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(r, self.radius, self.radius)
        s = self.icon_px
        icons.paint(p, self._icon, QRectF(r.center().x() - s / 2, r.center().y() - s / 2, s, s), fg,
                    2.0 if v in ('accent', 'primary') else 1.75)


class Chip(_HoverButton):
    """胶囊按钮（可带图标）。checkable 时勾选后变成淡橙底、橙色字，像 Claude 输入框里打开的工具。"""

    def __init__(self, text, icon=None, checkable=False, tip='', height=32, font_px=13, parent=None):
        super().__init__(parent, wiggle=True)
        self._icon = icon
        self.setText(text)
        self.setCheckable(checkable)
        self.setFont(px_font(font_px))
        self.setFixedHeight(max(height, px_metrics(font_px).height() + (6 if height <= 26 else 10)))
        if tip:
            self.setToolTip(tip)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def sizeHint(self):
        fm = QFontMetrics(self.font())
        w = 24 + fm.horizontalAdvance(self.text()) + (22 if self._icon else 0)
        return QSize(w, self.height())

    def setText(self, text):
        super().setText(text)
        self.updateGeometry()
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1.5, 1.0, -1.5, -1.5)
        self._fx.apply_transform(p, r)
        rad = r.height() / 2
        en, on = self.isEnabled(), self.isChecked()
        ht, pt = (self._fx.hover if en else 0.0), (self._fx.press if en else 0.0)
        if on:
            p.setPen(QPen(c('accent', 0.35 + 0.12 * ht), 1))
            p.setBrush(c('tint_accent'))
            fg = icon_fg = c('accent')
        else:
            if en and pt < 0.9 and ht > 0.01:
                sh = QColor(0, 0, 0, round((12 if not theme.is_dark() else 36) * ht * (1.0 - pt)))
                p.setPen(Qt.NoPen)
                p.setBrush(sh)
                p.drawRoundedRect(r.translated(0, 1.0), rad, rad)
            base_bg = QColor(_btn_hover_fill())
            base_bg.setAlpha(0)
            bg = _mix(base_bg, _btn_hover_fill(), ht)
            if pt > 0.01:
                bg = _mix(bg, c('press'), pt * 0.6)
            p.setPen(QPen(_mix(c('border'), c('border_strong'), 0.45 + 0.35 * ht) if en else c('border'), 1))
            p.setBrush(bg if bg.alpha() > 0 else Qt.NoBrush)
            fg = _mix(c('text2'), c('text'), ht)
            icon_fg = _mix(c('text3'), c('text2'), ht)
        if not en:
            fg = icon_fg = c('text4')
        p.drawRoundedRect(r, rad, rad)
        x = r.left() + 11
        if self._icon:
            icons.paint(p, self._icon, QRectF(x, r.center().y() - 8, 16, 16), icon_fg)
            x += 22
        p.setPen(fg)
        p.setFont(self.font())
        p.drawText(QRectF(x, r.top(), r.right() - x - 9, r.height()), int(Qt.AlignVCenter | Qt.AlignLeft),
                   self.text())


class SelectButton(_HoverButton):
    """文字 + 下拉箭头（像 Claude 输入框下方的模型选择）。点击时调用 on_click 弹出菜单。"""

    def __init__(self, text='', icon=None, tip='', parent=None, font_px=13):
        super().__init__(parent, wiggle=True)
        self._icon = icon
        self.setFont(px_font(font_px))
        self.setFixedHeight(max(30, px_metrics(font_px).height() + 10))
        self.setText(text)
        if tip:
            self.setToolTip(tip)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def setText(self, text):
        super().setText(text)
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        fm = QFontMetrics(self.font())
        return QSize(18 + (22 if self._icon else 0) + min(fm.horizontalAdvance(self.text()), 260) + 22, self.height())

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1.5, 1.0, -1.5, -1.5)
        self._fx.apply_transform(p, r)
        en = self.isEnabled()
        ht, pt = (self._fx.hover if en else 0.0), (self._fx.press if en else 0.0)
        if ht > 0.01 or pt > 0.01:
            if pt < 0.9:
                sh = QColor(0, 0, 0, round((12 if not theme.is_dark() else 36) * ht * (1.0 - pt)))
                p.setPen(Qt.NoPen)
                p.setBrush(sh)
                p.drawRoundedRect(r.translated(0, 1.0), 10, 10)
            base_bg = QColor(_btn_hover_fill())
            base_bg.setAlpha(0)
            bg = _mix(base_bg, _btn_hover_fill(), max(ht, pt))
            border = QColor(c('border_strong'))
            border.setAlphaF(border.alphaF() * 0.65 * max(ht, pt))
            p.setPen(QPen(border, 1))
            p.setBrush(bg)
            p.drawRoundedRect(r, 10, 10)
        fg = _mix(c('text2'), c('text'), ht) if en else c('text4')
        x = r.left() + 8
        if self._icon:
            icons.paint(p, self._icon, QRectF(x, r.center().y() - 8, 16, 16), _mix(c('text3'), c('text2'), ht))
            x += 22
        p.setFont(self.font())
        p.setPen(fg)
        fm = QFontMetrics(self.font())
        avail = max(10, int(r.right() - x - 22))
        p.drawText(QRectF(x, r.top(), avail, r.height()), int(Qt.AlignVCenter | Qt.AlignLeft),
                   fm.elidedText(self.text(), Qt.ElideMiddle, avail))
        icons.paint(p, 'chevron_down', QRectF(r.right() - 20, r.center().y() - 7, 14, 14), _mix(c('text3'), c('text2'), ht))


class NavItem(_HoverButton):
    """侧边栏项目：图标 + 文字（+ 右侧小角标）。special=True 时图标是橙色圆底加号（新建）。"""

    def __init__(self, text, icon=None, special=False, height=36, font_px=14, parent=None):
        super().__init__(parent)
        self.setText(text)
        self._icon, self.special = icon, special
        self.badge = ''
        self.trailing = ''          # 右侧的灰色小字（如分区里的视频数）
        self.muted = False          # 文字用浅灰色（如「查看全部」）
        self.collapsed = False
        self._elided = False        # 文字太长被省略成「…」时，鼠标停留显示完整文字
        self.setCheckable(not special)
        self.setFixedHeight(side_h(height))
        self.setFont(px_font(font_px, area='side'))
        self._fm = px_metrics(font_px, area='side')
        self._shown = None          # (文字, 可用宽度) -> 省略后的文字：不用每次重画都重新量
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_badge(self, text):
        if text != self.badge:
            self.badge = text
            self.update()

    def set_trailing(self, text):
        if text != self.trailing:
            self.trailing = text
            self.update()

    def set_collapsed(self, on):
        self.collapsed = on
        self.setToolTip(self.text() if on else '')
        self.update()

    def event(self, e):
        if e.type() == QEvent.ToolTip and not self.toolTip():
            if self._elided:
                QToolTip.showText(e.globalPos(), self.text(), self)
            else:
                QToolTip.hideText()
            return True
        return super().event(e)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        hov, on = self._hov(), self.isChecked()
        if on or hov or self.isDown():
            p.setPen(Qt.NoPen)
            p.setBrush(c('selected') if on else c('press') if self.isDown() else c('hover'))
            p.drawRoundedRect(r, 8, 8)
        x = (self.width() - 20) / 2 if self.collapsed else 9
        iy = (self.height() - 20) / 2
        if self.special:
            p.setPen(Qt.NoPen)
            p.setBrush(c('accent_hover' if hov else 'accent'))
            p.drawEllipse(QRectF(x, iy, 20, 20))
            icons.paint(p, 'plus', QRectF(x + 4, iy + 4, 12, 12), c('on_accent'), 2.4)
        elif self._icon:
            icons.paint(p, self._icon, QRectF(x + 1, iy + 1, 18, 18), c('text' if on or hov else 'text2'))
        if self.badge:
            f = px_font(11, 600, area='side')
            bw = max(18, px_metrics(11, 600, 'side').horizontalAdvance(self.badge) + 10)
            if self.collapsed:
                br = QRectF(self.width() - bw / 2 - 12, 2, bw, 16)
            else:
                br = QRectF(self.width() - bw - 8, (self.height() - 18) / 2, bw, 18)
            p.setPen(Qt.NoPen)
            p.setBrush(c('brand'))
            p.drawRoundedRect(br, br.height() / 2, br.height() / 2)
            p.setPen(c('on_accent'))
            p.setFont(f)
            p.drawText(br, int(Qt.AlignCenter), self.badge)
        if self.collapsed:
            return
        tx = x + (30 if (self._icon or self.special) else 1)
        tail = 0
        if self.trailing and not self.badge:
            f2 = px_font(12, area='side')
            tail = px_metrics(12, area='side').horizontalAdvance(self.trailing) + 14
            p.setFont(f2)
            p.setPen(c('text4'))
            p.drawText(QRectF(self.width() - tail, 0, tail - 8, self.height()), int(Qt.AlignVCenter | Qt.AlignRight),
                       self.trailing)
        p.setFont(self.font())
        p.setPen(c('text3' if self.muted and not hov else 'text' if on or self.special else 'text2'))
        avail = int(self.width() - tx - (40 if self.badge else max(10, tail)))
        text = self.text()
        if self._shown is None or self._shown[0] != (text, avail):
            self._shown = ((text, avail), self._fm.elidedText(text, Qt.ElideRight, avail))
        shown = self._shown[1]
        self._elided = shown != text
        p.drawText(QRectF(tx, 0, avail, self.height()), int(Qt.AlignVCenter | Qt.AlignLeft), shown)


class SideHeader(_HoverButton):
    """侧边栏的小标题（「分区 ▾」「最近下载 ▾」），点一下折叠 / 展开（箭头平滑旋转）；可以带一个右侧的「+」按钮。"""
    toggled_open = Signal(bool)

    def __init__(self, text, open_=True, plus_tip='', parent=None):
        super().__init__(parent)
        self.setText(text)
        self.open = bool(open_)
        self._rot = 0.0 if self.open else -90.0
        self._ra = QVariantAnimation(self)
        self._ra.setDuration(160)
        self._ra.setEasingCurve(QEasingCurve.OutCubic)
        self._ra.valueChanged.connect(self._set_rot)
        self.setFixedHeight(side_h(30))
        self.setFont(px_font(12, area='side'))
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.clicked.connect(self._flip)
        self.plus = None
        if plus_tip:
            self.plus = IconButton('plus', plus_tip, size=26, icon_size=16, radius=7, parent=self)

    def _set_rot(self, v):
        self._rot = float(v)
        self.update()

    def _flip(self):
        self.open = not self.open
        self._ra.stop()
        self._ra.setStartValue(self._rot)
        self._ra.setEndValue(0.0 if self.open else -90.0)
        self._ra.start()
        self.toggled_open.emit(self.open)

    def resizeEvent(self, e):
        if self.plus:
            self.plus.move(self.width() - self.plus.width() - 4, (self.height() - self.plus.height()) // 2)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setFont(self.font())
        hov = self._hov()
        p.setPen(c('text2' if hov else 'text3'))
        w = px_metrics(12, area='side').horizontalAdvance(self.text())
        p.drawText(QRectF(10, 0, w + 4, self.height()), int(Qt.AlignVCenter | Qt.AlignLeft), self.text())
        cr = QRectF(10 + w + 4, (self.height() - 12) / 2, 12, 12)
        p.save()
        p.translate(cr.center())
        p.rotate(self._rot)
        p.translate(-cr.center())
        icons.paint(p, 'chevron_down', cr, c('text3'), 2.0)
        p.restore()


class CollapsibleBox(QWidget):
    """平滑展开 / 收缩的纵向裁切容器（可随时打断反转，子控件不被挤压）。"""

    def __init__(self, inner=None, open_=True, parent=None):
        super().__init__(parent)
        self._open = bool(open_)
        self._on_collapsed = None
        self.content = inner if inner is not None else QWidget(self)
        self.content.setParent(self)
        self.content.setObjectName('clear')
        self.content.installEventFilter(self)
        self._anim = QVariantAnimation(self)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._on_step)
        self._anim.finished.connect(self._on_done)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        if self._open:
            self.sync_height()
        else:
            self.setFixedHeight(0)
            self.hide()

    def _target_height(self):
        lay = self.content.layout()
        if lay is not None:
            lay.activate()
            return max(0, lay.sizeHint().height())
        return max(0, self.content.sizeHint().height())

    def sync_height(self):
        """内容增删或字号变化时同步容器高度（正在播放收缩/展开动画时同步更新终点）。"""
        th = self._target_height()
        self.content.setGeometry(0, 0, max(1, self.width()), th)
        if self._anim.state() == QAbstractAnimation.Running:
            if self._open:
                self._anim.setEndValue(float(th))
            return
        if self._open:
            self.setFixedHeight(th)
        else:
            self.setFixedHeight(0)

    def set_open(self, on, animate=True, on_collapsed=None):
        on = bool(on)
        self._open = on
        self._on_collapsed = on_collapsed if not on else None
        th = self._target_height()
        self.content.setGeometry(0, 0, max(1, self.width()), th)
        if not animate:
            self._anim.stop()
            if on:
                self.setFixedHeight(th)
                self.show()
            else:
                self.setFixedHeight(0)
                self.hide()
                if self._on_collapsed is not None:
                    cb, self._on_collapsed = self._on_collapsed, None
                    cb()
            return
        cur = float(self.height() if self.isVisible() else 0)
        end = float(th if on else 0)
        if on:
            self.setFixedHeight(round(cur))
            self.show()
        if abs(cur - end) < 1.0:
            self._anim.stop()
            self._on_step(end)
            self._on_done()
            return
        self._anim.stop()
        self._anim.setDuration(190 if on else 155)
        self._anim.setStartValue(cur)
        self._anim.setEndValue(end)
        self._anim.start()

    def _on_step(self, v):
        h = max(0, round(float(v)))
        self.setFixedHeight(h)
        self.update()

    def _on_done(self):
        if self._open:
            self.sync_height()
        else:
            self.setFixedHeight(0)
            self.hide()
            if self._on_collapsed is not None:
                cb, self._on_collapsed = self._on_collapsed, None
                cb()

    def eventFilter(self, obj, ev):
        if obj is self.content and ev.type() == QEvent.LayoutRequest:
            self.sync_height()
        return False

    def resizeEvent(self, e):
        super().resizeEvent(e)
        th = self._target_height()
        self.content.setGeometry(0, 0, max(1, self.width()), th)


class TreeBox(CollapsibleBox):
    """展开的分区：左边一条细竖线，里面是这个分区的视频（像 Claude 侧边栏里展开的项目），支持平滑展开 / 收缩。"""

    def __init__(self, open_=True, parent=None):
        inner = QWidget()
        inner.setObjectName('clear')
        tv = QVBoxLayout(inner)
        tv.setContentsMargins(30, 0, 0, 4)
        tv.setSpacing(0)
        self.items_layout = tv
        super().__init__(inner, open_=open_, parent=parent)

    def paintEvent(self, e):
        if self.height() <= 4:
            return
        p = QPainter(self)
        th = max(1, self._target_height())
        col = QColor(c('border_strong'))
        col.setAlphaF(col.alphaF() * min(1.0, self.height() / th))
        p.fillRect(QRectF(20, 2, 1, self.height() - 4), col)


# ---------------------------------------------------------------- 容器与小部件

class Card(QFrame):
    """圆角卡片：白底（深色模式为深灰）+ 细边框。"""

    def __init__(self, radius=14, fill='surface', border='border', parent=None):
        super().__init__(parent)
        self.radius, self.fill, self.border = radius, fill, border

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(c(self.border), 1) if self.border else Qt.NoPen)
        p.setBrush(c(self.fill) if self.fill else Qt.NoBrush)
        p.drawRoundedRect(r, self.radius, self.radius)


class HLine(QWidget):
    def __init__(self, parent=None, margin=0):
        super().__init__(parent)
        self.setFixedHeight(1)
        self.margin = margin

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.margin, 0, self.width() - 2 * self.margin, 1, c('border'))


class VLine(QWidget):
    def __init__(self, height=20, role='border_strong', parent=None):
        super().__init__(parent)
        self.setFixedSize(1, height)
        self.role = role

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(0, 0, 1, self.height(), c(self.role))


class ProgressLine(QWidget):
    """细进度条（6px，圆头）。role 决定颜色；indeterminate 时一段亮条来回流动（合并 / 生成弹幕版）。"""

    def __init__(self, parent=None, height=6):
        super().__init__(parent)
        self.setFixedHeight(height)
        self.value = 0.0
        self.role = 'brand'
        self.indeterminate = False
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_state(self, value, role, indeterminate=False):
        changed = (abs(value - self.value) > 1e-4 or role != self.role or indeterminate != self.indeterminate)
        self.value, self.role = max(0.0, min(1.0, value)), role
        if indeterminate != self.indeterminate:
            self.indeterminate = indeterminate
            (clock().add if indeterminate else clock().remove)(self)
        if changed:
            self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        rad = r.height() / 2
        p.setPen(Qt.NoPen)
        p.setBrush(c('track'))
        p.drawRoundedRect(r, rad, rad)
        col = c(self.role)
        fill_w = max(r.height(), r.width() * self.value) if self.value > 0 else 0.0
        if fill_w > 0:
            p.setBrush(col)
            p.drawRoundedRect(QRectF(0, 0, fill_w, r.height()), rad, rad)
        if self.indeterminate:
            t = (time.monotonic() % 1.6) / 1.6
            clip = QPainterPath()
            if fill_w > 0:
                clip.addRoundedRect(QRectF(0, 0, fill_w, r.height()), rad, rad)
                seg = max(r.height() * 2, fill_w * 0.32)
                x = -seg + (fill_w + seg) * t
                hl = c('on_accent', 0.40)
            else:
                clip.addRoundedRect(r, rad, rad)
                seg = r.width() * 0.28
                x = -seg + (r.width() + seg) * t
                hl = QColor(col)
                hl.setAlphaF(0.9)
            p.setClipPath(clip)
            p.setBrush(hl)
            p.drawRoundedRect(QRectF(x, 0, seg, r.height()), rad, rad)


class Toggle(_HoverButton):
    """开关（Claude 设置页那种）。"""

    def __init__(self, checked=False, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(checked)
        self.setFixedSize(38, 22)
        self._pos = 1.0 if checked else 0.0
        self._anim = QPropertyAnimation(self, b'knob', self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self.toggled.connect(self._animate)

    def _get(self):
        return self._pos

    def _set(self, v):
        self._pos = v
        self.update()

    knob = Property(float, _get, _set)

    def set_now(self, on):
        """直接换成这个状态：没有动画，也不当成用户点的"""
        self.blockSignals(True)
        self.setChecked(on)
        self.blockSignals(False)
        self._anim.stop()
        self._set(1.0 if on else 0.0)

    def _animate(self, on):
        self._anim.stop()
        self._anim.setStartValue(self._pos)
        self._anim.setEndValue(1.0 if on else 0.0)
        self._anim.start()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        off, on = c('primary_off'), c('accent')
        t = self._pos
        col = QColor.fromRgbF(off.redF() + (on.redF() - off.redF()) * t, off.greenF() + (on.greenF() - off.greenF()) * t,
                              off.blueF() + (on.blueF() - off.blueF()) * t)
        if not self.isEnabled():
            col.setAlphaF(0.45)
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        d = r.height() - 4
        x = r.left() + 2 + (r.width() - d - 4) * t
        p.setBrush(QColor(0, 0, 0, 30))
        p.drawEllipse(QRectF(x, r.top() + 2.6, d, d))
        p.setBrush(c('on_accent'))
        p.drawEllipse(QRectF(x, r.top() + 2, d, d))


class Segmented(QWidget):
    """一组互斥的小图标按钮（主题：系统 / 浅色 / 深色）。"""
    changed = Signal(str)

    def __init__(self, options, current, parent=None):
        super().__init__(parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(3, 3, 3, 3)
        h.setSpacing(2)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons = {}
        for key, icon, tip in options:
            b = IconButton(icon, tip, size=30, icon_size=17, radius=7)
            b.setCheckable(True)
            b.setChecked(key == current)
            b.clicked.connect(lambda _=False, k=key: self.changed.emit(k))
            self.group.addButton(b)
            self.buttons[key] = b
            h.addWidget(b)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(c('border_strong'), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 10, 10)


class Avatar(QWidget):
    """圆形头像：有用户头像图片就画图片，否则画首字母（或小人图标）。"""

    def __init__(self, size=30, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.text = ''
        self.role = 'avatar'
        self.image = None           # QImage / QPixmap（已经是圆形、圆外透明）
        self._scaled = None

    def set_text(self, text, role='avatar'):
        self.text, self.role = (text or '')[:1].upper(), role
        self.update()

    def set_image(self, image):
        if image is not None and image.isNull():
            image = None
        if image is not self.image:
            self.image, self._scaled = image, None
            self.update()

    def _image_pixmap(self):
        """按屏幕缩放预先缩小好的头像（小尺寸直接缩放 512 的大图会有锯齿）。"""
        dpr = self.devicePixelRatioF()
        side = max(1, round(self.width() * dpr))
        if self._scaled is None or self._scaled[0] != side:
            img = self.image.toImage() if hasattr(self.image, 'toImage') else self.image
            pix = QPixmap.fromImage(img.scaled(side, side, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
            pix.setDevicePixelRatio(dpr)
            self._scaled = (side, pix)
        return self._scaled[1]

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if self.image is not None:
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            path = QPainterPath()
            path.addEllipse(QRectF(self.rect()))
            p.setClipPath(path)
            p.drawPixmap(0, 0, self._image_pixmap())
            p.setClipping(False)
            p.setPen(QPen(c('border'), 1))      # 浅色图片贴着浅色背景时也看得出边界
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5))
            return
        p.setPen(Qt.NoPen)
        p.setBrush(c(self.role))
        p.drawEllipse(QRectF(self.rect()))
        if self.text:
            p.setPen(c('on_accent'))
            p.setFont(px_font(int(self.height() * 0.45), 600))
            p.drawText(self.rect(), int(Qt.AlignCenter), self.text)
        else:
            s = self.height() * 0.56
            icons.paint(p, 'user', QRectF((self.width() - s) / 2, (self.height() - s) / 2, s, s), c('on_accent'))


class PlatformTag(QWidget):
    """平台标签：彩色小圆点 + 平台名（细边框胶囊）。"""

    def __init__(self, name, parent=None):
        super().__init__(parent)
        self.name = name or '未知'
        self._font = px_font(12)        # 自己留一份：套上样式表以后 self.font() 会变成 13px，字就顶到右边框了
        fm = QFontMetrics(self._font)
        self.setFixedSize(fm.horizontalAdvance(self.name) + 26, max(22, fm.height() + 5))

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(c('border_strong'), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(PLATFORM_COLORS.get(self.name, P['text3'])))
        p.drawEllipse(QRectF(9, self.height() / 2 - 3, 6, 6))
        p.setPen(c('text2'))
        p.setFont(self._font)
        p.drawText(QRectF(19, 0, self.width() - 22, self.height()), int(Qt.AlignVCenter | Qt.AlignLeft), self.name)


# ---------------------------------------------------------------- 平滑滚动

class _OverlayBar(QWidget):
    """细滚动条（6px 圆头）：平时看不见，滚动或鼠标移到右边缘时淡入，停一会儿淡出（和 Claude 侧边栏一样）。
    浮在内容上面，不占宽度，所以出现 / 消失时内容不会左右跳。可以拖动，点空白处翻页。"""
    W = 10

    def __init__(self, area):
        super().__init__(area)
        self.area = area
        self.bar = area.verticalScrollBar()
        self._opacity = 0.0
        self._hover = False
        self._drag = None           # (按下时鼠标的 y, 按下时的滚动值)
        self.setAttribute(Qt.WA_Hover)
        self._anim = QPropertyAnimation(self, b'opacity', self)
        self._anim.setDuration(160)
        self._idle = QTimer(self)
        self._idle.setSingleShot(True)
        self._idle.setInterval(900)
        self._idle.timeout.connect(lambda: self._fade(0.0))
        self.bar.valueChanged.connect(self.flash)
        self.bar.rangeChanged.connect(self._range_changed)
        self._range_changed()

    def _get(self):
        return self._opacity

    def _set(self, v):
        self._opacity = v
        self.update()

    opacity = Property(float, _get, _set)

    def _fade(self, target):
        if self._hover or self._drag is not None:
            target = 1.0
        running = self._anim.state() == QAbstractAnimation.Running
        if (running and self._anim.endValue() == target) or (not running and abs(target - self._opacity) < 0.01):
            return          # 已经在往这个方向变了（滚动时每一帧都会来一次）：不要从头再来
        self._anim.stop()
        self._anim.setStartValue(self._opacity)
        self._anim.setEndValue(target)
        self._anim.start()

    def flash(self, *_):
        """滚动了：显示出来，停下约 1 秒后淡出。"""
        if self.isVisible():
            self._fade(1.0)
            self._idle.start()
            self.update()

    def _range_changed(self, *_):
        self.setVisible(self.bar.maximum() > self.bar.minimum())      # 内容不用滚动时整条隐藏，不挡鼠标
        self.update()

    def _handle(self):
        """滑块的位置：(y, 高度)"""
        lo, hi, page = self.bar.minimum(), self.bar.maximum(), self.bar.pageStep()
        track = self.height()
        if hi <= lo or track <= 0:
            return 0.0, 0.0
        length = max(32.0, track * page / (hi - lo + page))
        return (track - length) * (self.bar.value() - lo) / (hi - lo), length

    def paintEvent(self, e):
        if self._opacity <= 0.01:
            return
        y, length = self._handle()
        if length <= 0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setOpacity(self._opacity)
        active = self._hover or self._drag is not None
        w = 8.0 if active else 6.0
        p.setPen(Qt.NoPen)
        p.setBrush(c('scroll_hover' if active else 'scroll'))
        p.drawRoundedRect(QRectF(self.width() - w - 1, y, w, length), w / 2, w / 2)

    def enterEvent(self, e):
        self._hover = True
        self._fade(1.0)

    def leaveEvent(self, e):
        self._hover = False
        self._idle.start()
        self.update()

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        y, length = self._handle()
        pos = e.position().y()
        if y <= pos <= y + length:
            self._drag = (pos, self.bar.value())
        else:       # 点滑块上面 / 下面的空白：翻一页
            self.area.scroll_by(self.bar.pageStep() * (-0.9 if pos < y else 0.9))
        self.update()

    def mouseMoveEvent(self, e):
        if self._drag is None:
            return
        _y, length = self._handle()
        span = max(1.0, self.height() - length)
        lo, hi = self.bar.minimum(), self.bar.maximum()
        self.area.stop_scroll()
        self.bar.setValue(round(self._drag[1] + (e.position().y() - self._drag[0]) / span * (hi - lo)))

    def mouseReleaseEvent(self, e):
        self._drag = None
        self._idle.start()
        self.update()


# ---------------------------------------------------------------- Claude 款滚动条
# 照官方桌面 App 的代码和截图做的：它用的是 Chromium 在 Windows 11 上的原生滚动条，颜色是 Claude 样式表里的
# scrollbar-color: hsla(--border-300 / 35%)（浅色 #1e1e1d、深色 #e0e0e0 的 35%，令牌 side_scroll）。
# 整条 10px 宽：6px 圆头滑块，左右各空 2px；两头各一个圆头小三角箭头（10×10 的按钮）；一直显示，不淡出。
# 自绘的滚动区用 FluentBar，日志、列表、下拉框这些原生滚动条由 FluentStyle 画成同一个样子（都调 paint_scrollbar）。

SCROLL_LANE = 10            # 整条的宽度，也是两头箭头按钮的长度
SCROLL_THUMB = 6            # 滑块宽度
SCROLL_MIN_THUMB = 20
_AW, _AH, _AS = 2.2, 1.4, 1.6       # 箭头：底边半宽 / 半高 / 圆角描边宽（外轮廓宽 6、高 4.4，尖上是圆的）


def _snappers(w):
    """把控件 w 里的 x / y 对齐到屏幕像素的函数：150% 缩放时控件常落在半个像素上，
    不对齐的话滑块两边、箭头底边发虚（Claude 的是清清楚楚的）"""
    if w is None:
        return (lambda x: x), (lambda y: y)
    dpr = w.devicePixelRatioF() or 1.0
    o = w.mapTo(w.window(), QPointF(0, 0))
    fx, fy = (o.x() * dpr) % 1.0, (o.y() * dpr) % 1.0
    return (lambda x: (math.floor(x * dpr + fx + 0.5) - fx) / dpr,
            lambda y: (math.floor(y * dpr + fy + 0.5) - fy) / dpr)


def paint_scrollbar(p, w, rect, horizontal, thumb, color_of):
    """画一条 Claude 款滚动条：只画滑块和两头的箭头，底下透明。
    rect：整条在 w 里的位置；thumb：(沿滚动方向的起点, 长度)，相对 rect，长度为 0 不画滑块；
    color_of(part)：'first'（上 / 左箭头）、'last'（下 / 右箭头）、'thumb' 各用什么颜色"""
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    sx, sy = _snappers(w)
    ox, oy = rect.x(), rect.y()
    if horizontal:
        length, cross = rect.width(), rect.height()
        def sa(a): return sx(ox + a) - ox
        def sc(v): return sy(oy + v) - oy
        def pt(a, v): return QPointF(ox + a, oy + v)
    else:
        length, cross = rect.height(), rect.width()
        def sa(a): return sy(oy + a) - oy
        def sc(v): return sx(ox + v) - ox
        def pt(a, v): return QPointF(ox + v, oy + a)
    c0, c1 = sc(cross / 2 - SCROLL_THUMB / 2), sc(cross / 2 + SCROLL_THUMB / 2)
    cc = (c0 + c1) / 2
    t0, tl = thumb
    if tl > 0:
        p.setPen(Qt.NoPen)
        p.setBrush(color_of('thumb'))
        p.drawRoundedRect(QRectF(pt(t0, c0), pt(t0 + tl, c1)).normalized(), (c1 - c0) / 2, (c1 - c0) / 2)
    # 三角加一圈圆角描边，合成一个形状一次填充（分开画的话半透明色叠两层，箭头会比滑块深）
    stroker = QPainterPathStroker()
    stroker.setWidth(_AS)
    stroker.setJoinStyle(Qt.RoundJoin)
    stroker.setCapStyle(Qt.RoundCap)
    out = _AH + _AS / 2                     # 中心到外轮廓底边 / 尖的距离
    first_base = sa(SCROLL_LANE / 2 + out)  # 上箭头的底边、下箭头的底边对齐到像素
    last_base = sa(length - SCROLL_LANE / 2 - out)
    for part, ca, d in (('first', first_base - out, -1), ('last', last_base + out, 1)):
        path = QPainterPath(pt(ca - _AH * d, cc - _AW))
        path.lineTo(pt(ca - _AH * d, cc + _AW))
        path.lineTo(pt(ca + _AH * d, cc))
        path.closeSubpath()
        p.fillPath(path.united(stroker.createStroke(path)), color_of(part))
    p.restore()


POPUP_SHADOW_L, POPUP_SHADOW_T, POPUP_SHADOW_R, POPUP_SHADOW_B = 10, 6, 10, 12
POPUP_PAD = 6
POPUP_RAD = 14
POPUP_ITEM_RAD = 8


def draw_popup_card(p, rect, radius=POPUP_RAD):
    """画 Claude 风格的圆角弹出浮层（菜单 / 下拉列表共用）：14px 大圆角、柔和阴影、1px 暖灰细边框。"""
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    r = QRectF(rect).adjusted(POPUP_SHADOW_L, POPUP_SHADOW_T, -POPUP_SHADOW_R, -POPUP_SHADOW_B)
    sh = c('shadow')
    base = sh.alphaF()
    p.setPen(Qt.NoPen)
    steps = 8
    for i in range(1, steps + 1):
        col = QColor(sh)
        col.setAlphaF(base * (1 - i / (steps + 1)) ** 2 * 0.36)
        p.setBrush(col)
        p.drawRoundedRect(r.adjusted(-i * 0.85, -i * 0.3 + 2.0, i * 0.85, i * 1.05 + 2.0),
                          radius + i * 0.6, radius + i * 0.6)
    p.setBrush(c('menu'))
    p.setPen(QPen(c('border_strong'), 1))
    p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
    p.restore()


def _strip_mnemonic(text):
    return re.sub(r'&(?!&)', '', text).replace('&&', '&')


def _disable_popup_effects():
    """关闭 Qt 原生菜单 / 下拉框 / 气泡滚出与淡入特效：Windows 下它们会用不透明窗口抓取 WA_TranslucentBackground
    圆角浮层，导致展开瞬间外圈阴影与圆角留白变成纯黑块。"""
    for ef in (Qt.UI_AnimateCombo, Qt.UI_AnimateMenu, Qt.UI_FadeMenu, Qt.UI_AnimateTooltip, Qt.UI_FadeTooltip):
        if QApplication.isEffectEnabled(ef):
            QApplication.setEffectEnabled(ef, False)


def prep_menu(m):
    """给 QMenu 启用透明圆角窗口与阴影留白（支持所有弹出菜单、子菜单及系统右键菜单）。"""
    _disable_popup_effects()
    if m.property('_vd_menu_ready'):
        return m
    m.setProperty('_vd_menu_ready', True)
    m.setWindowFlags(m.windowFlags() | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
    m.setAttribute(Qt.WA_TranslucentBackground, True)
    m.setContentsMargins(POPUP_SHADOW_L + POPUP_PAD, POPUP_SHADOW_T + POPUP_PAD,
                         POPUP_SHADOW_R + POPUP_PAD, POPUP_SHADOW_B + POPUP_PAD)
    return m


class FluentStyle(QProxyStyle):
    """全局样式（包在 Fusion 外面）：原生滚动条和弹出菜单都画成 Claude 款。
    注意：样式表里不能再写 QScrollBar / QMenu 的规则——写了就由样式表自己画，这里接不到。"""

    def pixelMetric(self, m, opt=None, w=None):
        PM = QStyle.PixelMetric
        if m == PM.PM_ScrollBarExtent:
            return SCROLL_LANE
        if m == PM.PM_ScrollBarSliderMin:
            return SCROLL_MIN_THUMB
        if m in (PM.PM_MenuPanelWidth, PM.PM_MenuHMargin, PM.PM_MenuVMargin):
            return 0
        if m == PM.PM_SubMenuOverlap:
            return POPUP_SHADOW_L + POPUP_SHADOW_R - 4
        return super().pixelMetric(m, opt, w)

    def styleHint(self, h, opt=None, w=None, ret=None):
        if h == QStyle.StyleHint.SH_ScrollBar_Transient:
            return 0
        if h == QStyle.StyleHint.SH_ComboBox_Popup:
            return 0
        return super().styleHint(h, opt, w, ret)

    @staticmethod
    def _is_menu_header(opt):
        MT = QStyleOptionMenuItem.MenuItemType
        return (not (opt.state & QStyle.StateFlag.State_Enabled) and opt.icon.isNull()
                and opt.checkType == QStyleOptionMenuItem.CheckType.NotCheckable and opt.menuItemType == MT.Normal)

    def sizeFromContents(self, ct, opt, sz, w=None):
        if ct == QStyle.ContentsType.CT_PushButton and isinstance(opt, QStyleOptionButton):
            kind = w.objectName() if w is not None else ''
            compact = bool(w is not None and w.property('compact'))
            base_font = w.font() if w is not None else QApplication.font()
            f = px_font(12) if kind == 'small' else (px_font(13, 600) if kind in ('primary', 'accent', 'done') else base_font)
            fm = QFontMetrics(f)
            text = _strip_mnemonic(opt.text)
            tw = fm.horizontalAdvance(text) if text else 0
            iw = (opt.iconSize.width() if opt.iconSize.isValid() else 16) if not opt.icon.isNull() else 0
            gap = 6 if (iw and tw) else 0
            if kind == 'link':
                return QSize(tw + iw + gap + 12, max(26, fm.height() + 10))
            px = 10 if kind in ('small', 'ghost') else (13 if compact else 15)
            py = 10 if (kind == 'small' or compact) else 14
            min_h = 28 if kind == 'small' else (30 if compact else 34)
            return QSize(tw + iw + gap + px * 2 + 4, max(min_h, fm.height() + py) + 2)
        if ct == QStyle.ContentsType.CT_MenuItem and isinstance(opt, QStyleOptionMenuItem):
            MT = QStyleOptionMenuItem.MenuItemType
            if opt.menuItemType == MT.Separator:
                return QSize(max(sz.width(), 120), 11)
            if opt.menuItemType == MT.Scroller:
                return QSize(max(sz.width(), 120), 20)
            text = opt.text
            tab = text.find('\t')
            label = _strip_mnemonic(text[:tab] if tab >= 0 else text)
            shortcut = text[tab + 1:] if tab >= 0 else ''
            fm = QFontMetrics(opt.font)
            if self._is_menu_header(opt):
                lines = label.split('\n')
                if len(lines) > 1:
                    f1 = QFont(opt.font)
                    f1.setWeight(QFont.Medium)
                    fm1, fm2 = QFontMetrics(f1), QFontMetrics(px_font(12))
                    tw = max(fm1.horizontalAdvance(lines[0]), *(fm2.horizontalAdvance(x) for x in lines[1:]))
                    h = fm1.height() + sum(fm2.height() + 2 for _ in lines[1:]) + 16
                    return QSize(tw + 24, max(46, h))
                return QSize(fm.horizontalAdvance(label) + 24, max(28, fm.height() + 10))
            left = 10 + (16 + 9 if not opt.icon.isNull() else 0)
            right = 12
            if shortcut:
                right += fm.horizontalAdvance(shortcut) + 28
            elif opt.menuItemType == MT.SubMenu:
                right += 24
            elif opt.checkType != QStyleOptionMenuItem.CheckType.NotCheckable:
                right += 26
            return QSize(left + fm.horizontalAdvance(label) + right, max(32, fm.height() + 12))
        return super().sizeFromContents(ct, opt, sz, w)

    def drawPrimitive(self, pe, opt, p, w=None):
        PE = QStyle.PrimitiveElement
        if pe in (PE.PE_PanelMenu, PE.PE_FrameMenu) and isinstance(w, QMenu):
            if pe == PE.PE_PanelMenu:
                draw_popup_card(p, opt.rect)
            return
        super().drawPrimitive(pe, opt, p, w)

    def drawControl(self, ce, opt, p, w=None):
        CE = QStyle.ControlElement
        if ce == CE.CE_MenuEmptyArea:
            return
        if ce == CE.CE_MenuItem and isinstance(opt, QStyleOptionMenuItem):
            p.save()
            p.setRenderHint(QPainter.Antialiasing)
            MT = QStyleOptionMenuItem.MenuItemType
            r = QRectF(opt.rect)
            if opt.menuItemType == MT.Separator:
                y = round(r.center().y()) + 0.5
                p.setPen(QPen(c('border'), 1))
                p.drawLine(QPointF(r.left() + 10, y), QPointF(r.right() - 10, y))
                p.restore()
                return
            if opt.menuItemType == MT.Scroller:
                name = 'chevron_up' if (opt.state & QStyle.StateFlag.State_UpArrow) else 'chevron_down'
                icons.paint(p, name, QRectF(r.center().x() - 6, r.center().y() - 6, 12, 12), c('text3'), 1.8)
                p.restore()
                return
            enabled = bool(opt.state & QStyle.StateFlag.State_Enabled)
            selected = bool(opt.state & QStyle.StateFlag.State_Selected) and enabled
            is_header = self._is_menu_header(opt)
            if selected:
                p.setPen(Qt.NoPen)
                p.setBrush(c('menu_hover'))
                p.drawRoundedRect(r.adjusted(0, 1, 0, -1), POPUP_ITEM_RAD, POPUP_ITEM_RAD)
            text = opt.text
            tab = text.find('\t')
            label = text[:tab] if tab >= 0 else text
            shortcut = text[tab + 1:] if tab >= 0 else ''
            if is_header and '\n' in label:
                lines = _strip_mnemonic(label).split('\n')
                f1 = QFont(opt.font)
                f1.setWeight(QFont.Medium)
                f2 = px_font(12)
                fm1, fm2 = QFontMetrics(f1), QFontMetrics(f2)
                y0 = r.top() + 8
                p.setFont(f1)
                p.setPen(c('text3'))
                p.drawText(QRectF(r.left() + 10, y0, r.width() - 20, fm1.height()),
                           int(Qt.AlignLeft | Qt.AlignVCenter), fm1.elidedText(lines[0], Qt.ElideRight, int(r.width() - 20)))
                p.setFont(f2)
                p.setPen(c('text3'))
                y = y0 + fm1.height() + 2
                for line in lines[1:]:
                    p.drawText(QRectF(r.left() + 10, y, r.width() - 20, fm2.height()),
                               int(Qt.AlignLeft | Qt.AlignVCenter), fm2.elidedText(line, Qt.ElideRight, int(r.width() - 20)))
                    y += fm2.height() + 2
                p.restore()
                return
            x = r.left() + 10
            if not opt.icon.isNull():
                ic_sz = 16
                pm = opt.icon.pixmap(ic_sz, ic_sz)
                if not enabled:
                    p.save()
                    p.setOpacity(0.45)
                p.drawPixmap(QRectF(x, r.top() + (r.height() - ic_sz) / 2, ic_sz, ic_sz), pm, QRectF(pm.rect()))
                if not enabled:
                    p.restore()
                x += ic_sz + 9
            right_edge = r.right() - 10
            if opt.menuItemType == MT.SubMenu:
                icons.paint(p, 'chevron_right', QRectF(right_edge - 14, r.top() + (r.height() - 14) / 2, 14, 14),
                            c('text3'), 1.75)
                right_edge -= 20
            elif shortcut:
                p.setFont(opt.font)
                p.setPen(c('text3'))
                sw = QFontMetrics(opt.font).horizontalAdvance(shortcut)
                p.drawText(QRectF(right_edge - sw, r.top(), sw, r.height()),
                           int(Qt.AlignRight | Qt.AlignVCenter), shortcut)
                right_edge -= sw + 16
            elif opt.checkType != QStyleOptionMenuItem.CheckType.NotCheckable:
                if opt.checked:
                    icons.paint(p, 'check', QRectF(right_edge - 15, r.top() + (r.height() - 15) / 2, 15, 15),
                                c('accent'), 2.0)
                right_edge -= 22
            p.setFont(opt.font)
            p.setPen(c('text' if enabled else ('text3' if is_header else 'text4')))
            clean = _strip_mnemonic(label)
            avail = max(10, int(right_edge - x))
            p.drawText(QRectF(x, r.top(), avail, r.height()), int(Qt.AlignLeft | Qt.AlignVCenter),
                       QFontMetrics(opt.font).elidedText(clean, Qt.ElideRight, avail))
            p.restore()
            return
        super().drawControl(ce, opt, p, w)

    @staticmethod
    def _paint_push_button(opt, p, w):
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        kind = w.objectName() if w is not None else ''
        compact = bool(w is not None and w.property('compact'))
        en = bool(opt.state & QStyle.StateFlag.State_Enabled)
        hov_flag = bool(opt.state & QStyle.StateFlag.State_MouseOver) and en
        down_flag = bool(opt.state & QStyle.StateFlag.State_Sunken) and en
        fx = getattr(w, '_vd_fx', None) if w is not None else None
        ht = fx.hover if (fx is not None and en) else (1.0 if hov_flag else 0.0)
        pt = fx.press if (fx is not None and en) else (1.0 if down_flag else 0.0)
        r = QRectF(opt.rect).adjusted(1.5, 1.0, -1.5, -2.0)
        if fx is not None:
            fx.apply_transform(p, r)
        rad = 8.5 if (kind == 'small' or compact) else 10.0
        bold = kind in ('primary', 'accent', 'done')
        base_font = QFont(w.font()) if w is not None else QFont(QApplication.font())
        font = px_font(12) if kind == 'small' else (px_font(13, 600) if bold else base_font)
        if kind == 'link':
            if hov_flag:
                font.setUnderline(True)
            fg = _mix(c('text3'), c('text'), ht) if en else c('text4')
            bg = border = None
            shadow = False
        elif kind == 'primary':
            bg = c('primary_off') if not en else _mix(c('primary'), c('primary_hover'), max(ht, pt))
            fg = c('on_primary')
            border = None
            shadow = en
        elif kind == 'accent':
            bg = c('accent_off') if not en else _mix(_mix(c('accent'), c('accent_hover'), ht), c('accent_press'), pt)
            fg = c('on_accent')
            border = None
            shadow = en
        elif kind == 'done':
            bg = c('ok') if en else c('primary_off')
            fg = c('on_primary') if theme.is_dark() else c('on_accent')
            border = None
            shadow = en
        elif kind == 'ghost':
            base = QColor(c('hover'))
            base.setAlpha(0)
            bg = _mix(_mix(base, c('hover'), ht), c('press'), pt) if en else None
            fg = _mix(c('text2'), c('text'), ht) if en else c('text4')
            border = None
            shadow = False
        elif kind == 'danger':
            if en:
                hov_bg = _over(c('surface'), c('tint_err'))
                bg = _mix(c('surface'), hov_bg, ht)
                if pt > 0.01:
                    bg = _mix(bg, _over(hov_bg, c('tint_err')), pt)
                border = _mix(c('border'), c('err', 0.45), ht)
                fg = c('err')
            else:
                bg, border, fg = None, c('border'), c('text4')
            shadow = en
        else:
            # 默认卡片按钮（复刻图 1：10px 圆角、柔和暖灰悬停填充、克制细边框与微投影）
            if en:
                bg = _mix(c('surface'), _btn_hover_fill(), ht)
                if pt > 0.01:
                    bg = _mix(bg, _over(bg, c('press')), pt)
                border = _mix(c('border'), c('border_strong'), 0.35 + 0.35 * ht)
                fg = c('text')
            else:
                bg, border, fg = None, c('border'), c('text4')
            shadow = en
        if shadow and pt < 0.9:
            alpha = round((14 if not theme.is_dark() else 42) * (1.0 - pt))
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, alpha))
            p.drawRoundedRect(r.translated(0, 1.1), rad, rad)
        if bg is not None and bg.alpha() > 0:
            p.setPen(Qt.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(r, rad, rad)
        if border is not None:
            p.setPen(QPen(border, 1))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(r, rad, rad)
        text = _strip_mnemonic(opt.text)
        p.setFont(font)
        fm = QFontMetrics(font)
        tw = fm.horizontalAdvance(text) if text else 0
        has_icon = not opt.icon.isNull()
        ic_w = (opt.iconSize.width() if opt.iconSize.isValid() else 16) if has_icon else 0
        ic_h = (opt.iconSize.height() if opt.iconSize.isValid() else 16) if has_icon else 0
        gap = 6 if (has_icon and tw) else 0
        total = ic_w + gap + tw
        x = r.center().x() - total / 2
        if has_icon:
            pm = opt.icon.pixmap(ic_w, ic_h)
            if not en:
                p.save()
                p.setOpacity(0.42)
            p.drawPixmap(QRectF(x, r.center().y() - ic_h / 2, ic_w, ic_h), pm, QRectF(pm.rect()))
            if not en:
                p.restore()
            x += ic_w + gap
        if text:
            p.setPen(fg)
            p.drawText(QRectF(x, r.top(), tw + 2, r.height()), int(Qt.AlignVCenter | Qt.AlignLeft), text)
        p.restore()

    @staticmethod
    def _bar_rect(opt, sc):
        """滚动条各部分的位置：两头 10px 的箭头按钮，中间（各空 1px）是滑块走的槽"""
        r = opt.rect
        horiz = opt.orientation == Qt.Horizontal
        length = r.width() if horiz else r.height()

        def mk(a, n):
            n = max(0, n)
            return QRect(r.x() + a, r.y(), n, r.height()) if horiz else QRect(r.x(), r.y() + a, r.width(), n)
        S = QStyle.SubControl
        if sc == S.SC_ScrollBarSubLine:
            return mk(0, SCROLL_LANE)
        if sc == S.SC_ScrollBarAddLine:
            return mk(length - SCROLL_LANE, SCROLL_LANE)
        g0 = SCROLL_LANE + 1
        glen = max(0, length - 2 * g0)
        if sc == S.SC_ScrollBarGroove:
            return mk(g0, glen)
        span = opt.maximum - opt.minimum
        if span <= 0 or glen <= 0:
            tl, tp = glen, 0
        else:
            tl = min(glen, max(SCROLL_MIN_THUMB, glen * opt.pageStep // (span + opt.pageStep)))
            tp = QStyle.sliderPositionFromValue(opt.minimum, opt.maximum, opt.sliderPosition, glen - tl, opt.upsideDown)
        if sc == S.SC_ScrollBarSlider:
            return mk(g0 + tp, tl)
        if sc == S.SC_ScrollBarSubPage:
            return mk(g0, tp)
        if sc == S.SC_ScrollBarAddPage:
            return mk(g0 + tp + tl, glen - tp - tl)
        return QRect()

    def subControlRect(self, cc, opt, sc, w=None):
        if cc == QStyle.ComplexControl.CC_ScrollBar and isinstance(opt, QStyleOptionSlider):
            return self._bar_rect(opt, sc)
        return super().subControlRect(cc, opt, sc, w)

    def drawComplexControl(self, cc, opt, p, w=None):
        if cc != QStyle.ComplexControl.CC_ScrollBar or not isinstance(opt, QStyleOptionSlider):
            super().drawComplexControl(cc, opt, p, w)
            return
        if opt.maximum <= opt.minimum:
            return                          # 内容放得下：和 Chromium 一样什么都不画
        S = QStyle.SubControl
        horiz = opt.orientation == Qt.Horizontal
        r, slider = opt.rect, self._bar_rect(opt, S.SC_ScrollBarSlider)
        thumb = (slider.x() - r.x(), slider.width()) if horiz else (slider.y() - r.y(), slider.height())
        parts = {'first': S.SC_ScrollBarSubLine, 'last': S.SC_ScrollBarAddLine, 'thumb': S.SC_ScrollBarSlider}

        def color_of(part):
            if opt.activeSubControls & parts[part]:
                if opt.state & QStyle.StateFlag.State_Sunken:
                    return c('side_scroll_press')
                if opt.state & QStyle.StateFlag.State_MouseOver:
                    return c('side_scroll_hover')
            return c('side_scroll')
        paint_scrollbar(p, w, QRectF(r), horiz, thumb, color_of)


class FluentBar(QWidget):
    """自绘滚动区（SmoothScrollArea）用的 Claude 款滚动条，样子见上面 paint_scrollbar。

    - 占滚动区右边那 10px（LANE）：滑块不压在内容上；
    - 两头的小三角：点一下滚 40px，按住连续滚；拖滑块；点滑块上下的空白处翻一页（按住连续翻，翻到鼠标那里停）；
    - 一直显示（不会淡出）；内容放得下时整条不显示，但位置留着，内容不会左右跳。
    """
    LANE = SCROLL_LANE
    THUMB = SCROLL_THUMB
    LINE = 40           # 点一下箭头滚多少（Chromium 也是 40px）
    MIN_THUMB = SCROLL_MIN_THUMB

    def __init__(self, area):
        super().__init__(area)
        self.area = area
        self.bar = area.verticalScrollBar()
        self._hover = None          # 鼠标在哪一部分：'up' / 'down' / 'thumb' / 'track'
        self._press = None          # 按住的是哪一部分
        self._press_y = 0.0
        self._drag = None           # 拖滑块：(按下时鼠标的 y, 按下时的滚动值)
        self.setMouseTracking(True)
        self._repeat = QTimer(self)             # 按住箭头 / 空白处：先等 250ms，再每 50ms 滚一次
        self._repeat.timeout.connect(self._step)
        self.bar.valueChanged.connect(self.update)
        self.bar.rangeChanged.connect(self._range_changed)
        self._range_changed()

    def _range_changed(self, *_):
        self.setVisible(self.bar.maximum() > self.bar.minimum())
        self.update()

    def _track(self):
        """滑块能走的范围：(起点 y, 长度)，上下箭头按钮之间各空 1px"""
        top = self.LANE + 1
        return top, max(0.0, self.height() - 2 * top)

    def _thumb(self, value=None):
        """滑块的 (y, 长度)；value：按这个滚动值算（默认当前值）"""
        lo, hi, page = self.bar.minimum(), self.bar.maximum(), self.bar.pageStep()
        top, track = self._track()
        if hi <= lo or track <= 0:
            return top, 0.0
        length = min(track, max(float(self.MIN_THUMB), track * page / (hi - lo + page)))
        v = self.bar.value() if value is None else max(lo, min(hi, value))
        return top + (track - length) * (v - lo) / (hi - lo), length

    def _part(self, y):
        if y < self.LANE:
            return 'up'
        if y >= self.height() - self.LANE:
            return 'down'
        ty, tl = self._thumb()
        return 'thumb' if ty <= y <= ty + tl else 'track'

    def _color(self, part):
        if self._press == part or (part == 'thumb' and self._drag is not None):
            return c('side_scroll_press')
        return c('side_scroll_hover' if self._hover == part else 'side_scroll')

    def paintEvent(self, e):
        ty, tl = self._thumb()
        if tl <= 0:
            return
        p = QPainter(self)
        names = {'first': 'up', 'last': 'down', 'thumb': 'thumb'}
        paint_scrollbar(p, self, QRectF(self.rect()), False, (ty, tl), lambda part: self._color(names[part]))

    def mouseMoveEvent(self, e):
        y = e.position().y()
        if self._drag is not None:
            _ty, tl = self._thumb()
            _top, track = self._track()
            span = max(1.0, track - tl)
            lo, hi = self.bar.minimum(), self.bar.maximum()
            self.area.stop_scroll()
            self.bar.setValue(round(self._drag[1] + (y - self._drag[0]) / span * (hi - lo)))
            return
        if self._press == 'track':
            self._press_y = y
        part = self._part(y)
        if part != self._hover:
            self._hover = part
            self.update()

    def leaveEvent(self, e):
        self._hover = None
        self.update()

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        y = e.position().y()
        part = self._part(y)
        if part == 'thumb':
            self._drag = (y, self.bar.value())
        else:
            self._press, self._press_y = part, y
            self._step()
            self._repeat.start(250)
        self.update()

    def mouseReleaseEvent(self, e):
        self._drag = self._press = None
        self._repeat.stop()
        self.update()

    def _step(self):
        if self._repeat.isActive() and self._repeat.interval() != 50:
            self._repeat.setInterval(50)
        if self._press == 'up':
            self.area.scroll_by(-self.LINE)
        elif self._press == 'down':
            self.area.scroll_by(self.LINE)
        elif self._press == 'track':
            ty, tl = self._thumb(self.area.scroll_target())     # 按动画要滚到的位置算，连续翻页不会翻过头
            if ty <= self._press_y <= ty + tl:      # 滑块已经翻到鼠标这里：停
                self._repeat.stop()
                return
            page = self.bar.pageStep() * 0.875
            self.area.scroll_by(-page if self._press_y < ty else page)
        else:
            self._repeat.stop()


class SmoothScrollArea(QScrollArea):
    """滚轮带缓动动画的滚动区（原生 QScrollArea 每格直接跳几十像素，看起来一顿一顿的）。

    - 普通滚轮：一格约 100px，用一个复用的动画从当前位置滑到目标位置（OutCubic，约 240ms）；
      连续滚动时只是把目标往前推、从当前位置接着滑，不排队，速度是连续的；到头就停。
    - 触控板 / 高精度滚轮（一次给的是很小的量）：直接跟手滚动，不加动画。
    - 滚动条：bar='fluent'（默认）Claude 款常驻滚动条（FluentBar），在内容右边单独占 10px；
      bar='fluent_center' 左边也空出同样的 10px（像 Claude 对话区的 scrollbar-gutter: stable both-edges），
      里面居中的一列和滚动区外面居中的标题、输入框对得齐；bar='overlay' 浮在内容上、会淡出的细条（只给横向的筛选条用）。
    """
    STEP = 100

    def __init__(self, parent=None, bar='fluent'):
        super().__init__(parent)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(240)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._apply)
        self._target = 0.0
        self._moving = False        # 正在由动画设置滚动值（区别于别处直接改滚动位置）
        self._rest = 0.0            # 触控板滚动时不足 1 像素的零头
        vbar = self.verticalScrollBar()
        vbar.valueChanged.connect(self._value_changed)
        if bar in ('fluent', 'fluent_center'):
            self.overlay = FluentBar(self)
            # 滚动条的位置一直留着（内容放得下、滚动条不显示时也留着，内容不会左右跳）
            self.setViewportMargins(FluentBar.LANE if bar == 'fluent_center' else 0, 0, FluentBar.LANE, 0)
        elif bar:
            self.overlay = _OverlayBar(self)
        else:
            self.overlay = None

    def _apply(self, v):
        self._moving = True
        try:
            self.verticalScrollBar().setValue(round(v))
        finally:
            self._moving = False

    def _value_changed(self, _v):
        if not self._moving:        # 别处直接设了滚动位置（拖动、跳到某张卡片、回到顶部）：动画让路
            self._anim.stop()

    def stop_scroll(self):
        self._anim.stop()

    def scroll_target(self):
        """正在动画滚动时是要滚到的位置，否则是当前位置"""
        if self._anim.state() == QAbstractAnimation.Running:
            return self._target
        return float(self.verticalScrollBar().value())

    def scroll_by(self, dy):
        """动画滚动 dy 像素（正数向下）。"""
        vbar = self.verticalScrollBar()
        running = self._anim.state() == QAbstractAnimation.Running
        base = self._target if running else float(vbar.value())
        target = max(float(vbar.minimum()), min(float(vbar.maximum()), base + dy))
        self._target = target
        if abs(target - vbar.value()) < 0.5:
            self._anim.stop()
            return
        self._anim.stop()
        self._anim.setStartValue(float(vbar.value()))
        self._anim.setEndValue(target)
        self._anim.start()

    def wheelEvent(self, e):
        vbar = self.verticalScrollBar()
        dy, pd = e.angleDelta().y(), e.pixelDelta()
        if self.overlay is None or vbar.maximum() <= vbar.minimum():
            hbar = self.horizontalScrollBar()
            if hbar.maximum() > hbar.minimum() and dy:      # 只能横着滚的（历史记录页的筛选条）：滚轮横向滚
                hbar.setValue(hbar.value() - round(dy / 120 * 60))
                e.accept()
                return
            super().wheelEvent(e)
            return
        if e.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier) or (dy == 0 and pd.y() == 0):
            super().wheelEvent(e)
            return
        if not pd.isNull() or dy % 120:
            # 触控板 / 高精度滚轮：量很小、很密，直接跟手
            self._anim.stop()
            delta = (pd.y() if not pd.isNull() else dy / 120 * self.STEP) + self._rest
            whole = int(delta)
            self._rest = delta - whole
            vbar.setValue(vbar.value() - whole)
            e.accept()
            return
        lines = QApplication.wheelScrollLines() or 3
        step = max(40.0, min(self.STEP * lines / 3, vbar.pageStep() * 0.9))
        self.scroll_by(-dy / 120 * step)
        e.accept()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.overlay is None:
            return
        if isinstance(self.overlay, FluentBar):
            w = FluentBar.LANE
            self.overlay.setGeometry(self.width() - w, 0, w, self.height())
        else:
            w = _OverlayBar.W
            self.overlay.setGeometry(self.width() - w, 3, w, max(0, self.height() - 6))
        self.overlay.raise_()


class TagFlow(QLayout):
    """卡片上的一行小标签：放不下的自动换到下一行，不会把卡片撑宽（撑宽了右边的「下载」按钮就跑到窗口外面去了）。
    最后一个宽度策略是 Ignored 的（作者 · 时长 …）占这一行剩下的宽度，剩得太少时也换行。"""

    def __init__(self, spacing=6, tail=90):
        super().__init__()
        self._items, self._gap, self._tail = [], spacing, tail
        self._sizes, self._heights = None, {}       # 标签没变时不用每次都重新量（几百张卡片时拖动窗口大小才不卡）
        self.setContentsMargins(0, 0, 0, 0)

    def invalidate(self):       # 有标签变了（文字、显示、隐藏），Qt 会调用
        self._sizes, self._heights = None, {}
        super().invalidate()

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, i):
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i):
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def expandingDirections(self):
        return Qt.Horizontal

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, w):
        if w not in self._heights:
            self._heights[w] = self._place(QRect(0, 0, w, 0), False)
        return self._heights[w]

    def setGeometry(self, r):
        super().setGeometry(r)
        self._place(r, True)

    def _measure(self):
        """显示着的每一个：(布局项, 最窄, 宽, 高, 是不是占剩下宽度的那个)"""
        if self._sizes is None:
            self._sizes = []
            for it in self._items:
                if not it.isEmpty():        # 藏起来的不算
                    w, hint = it.widget(), it.sizeHint()
                    tail = w is not None and w.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored
                    self._sizes.append((it, it.minimumSize().width(), self._tail if tail else hint.width(), hint.height(), tail))
        return self._sizes

    def minimumSize(self):
        s = self._measure()
        return QSize(max((x[1] for x in s), default=0), max((x[3] for x in s), default=0))

    def sizeHint(self):
        s = self._measure()
        return QSize(sum(x[2] for x in s) + self._gap * max(0, len(s) - 1), max((x[3] for x in s), default=0))

    def _place(self, r, move):
        """按宽度 r 排好，返回总高度；move=False 只算不动"""
        room, lines, x = r.width(), [[]], 0
        for it, _least, width, high, tail in self._measure():
            width = min(width, room)
            if lines[-1] and x + width > room:
                lines.append([])
                x = 0
            if tail:
                width = room - x
            lines[-1].append((it, x, width, high))
            x += width + self._gap
        y = r.y()
        for line in lines:
            h = max((high for *_, high in line), default=0)
            if move:
                for it, x, width, high in line:
                    it.setGeometry(QRect(r.x() + x, y + (h - high) // 2, width, high))
            y += h + 4
        return max(0, y - 4 - r.y())


class IconTag(QWidget):
    """小标签：线条图标 + 文字（淡色底的圆角胶囊），比如「✓ 已下载 1080p」里的对勾。
    用图标而不是文字符号（✓ 🔒 这类字符在不同字体下大小、颜色不一致，深色模式下也不跟着主题变）。"""

    def __init__(self, icon, text='', role='ok', tint='tint_ok', parent=None):
        super().__init__(parent)
        self._icon, self._text, self.role, self.tint = icon, text, role, tint
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)      # 放不下时可以变窄，文字用省略号

    def setText(self, text):
        if text != self._text:
            self._text = text
            self.updateGeometry()
            self.update()

    def text(self):
        return self._text

    @staticmethod
    def _height():
        return max(22, px_metrics(12).height() + 5)

    def sizeHint(self):
        return QSize(px_metrics(12).horizontalAdvance(self._text) + 14 + 13 + 5, self._height())

    def minimumSizeHint(self):
        return QSize(min(90, self.sizeHint().width()), self._height())

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(c(self.tint))
        p.drawRoundedRect(QRectF(self.rect()), 6, 6)
        icons.paint(p, self._icon, QRectF(7, (self.height() - 13) / 2, 13, 13), c(self.role), 2.2)
        p.setPen(c(self.role))
        p.setFont(px_font(12))          # 不能用 self.font()：全局样式表把它改成了 13，比 sizeHint 量的宽，右边会贴边、切字
        room = self.width() - 25 - 7
        text = px_metrics(12).elidedText(self._text, Qt.ElideRight, room + 1)
        p.drawText(QRectF(7 + 13 + 5, 0, room + 7, self.height()), int(Qt.AlignVCenter | Qt.AlignLeft), text)


class _ComboDelegate(QStyledItemDelegate):
    """下拉列表每一项：8px 圆角悬停条 + 紧凑行高 + 当前选中项右侧陶土橙对勾。"""

    def __init__(self, combo):
        super().__init__(combo)
        self.combo = combo

    def sizeHint(self, opt, index):
        fm = QFontMetrics(opt.font)
        text = str(index.data(Qt.DisplayRole) or '')
        icon = index.data(Qt.DecorationRole)
        left = 10 + (16 + 9 if icon is not None and not icon.isNull() else 0)
        return QSize(left + fm.horizontalAdvance(text) + 34, max(32, fm.height() + 12))

    def paint(self, p, opt, index):
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(opt.rect)
        enabled = bool(opt.state & QStyle.StateFlag.State_Enabled)
        hovered = bool(opt.state & (QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver)) and enabled
        if hovered:
            p.setPen(Qt.NoPen)
            p.setBrush(c('menu_hover'))
            p.drawRoundedRect(r.adjusted(0, 1, 0, -1), POPUP_ITEM_RAD, POPUP_ITEM_RAD)
        x = r.left() + 10
        icon = index.data(Qt.DecorationRole)
        if icon is not None and not icon.isNull():
            sz = 16
            pm = icon.pixmap(sz, sz)
            p.drawPixmap(QRectF(x, r.top() + (r.height() - sz) / 2, sz, sz), pm, QRectF(pm.rect()))
            x += sz + 9
        right = r.right() - 10
        if index.row() == self.combo.currentIndex() and enabled:
            icons.paint(p, 'check', QRectF(right - 15, r.top() + (r.height() - 15) / 2, 15, 15), c('accent'), 2.0)
        right -= 22
        p.setFont(opt.font)
        p.setPen(c('text' if enabled else 'text4'))
        text = str(index.data(Qt.DisplayRole) or '')
        avail = max(10, int(right - x))
        p.drawText(QRectF(x, r.top(), avail, r.height()), int(Qt.AlignLeft | Qt.AlignVCenter),
                   QFontMetrics(opt.font).elidedText(text, Qt.ElideRight, avail))
        p.restore()


class _PopupCardFilter(QObject):
    """给 QComboBox 弹出容器画圆角浮层卡片与柔和阴影。"""

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Paint:
            p = QPainter(obj)
            draw_popup_card(p, obj.rect())
            p.end()
            return True
        return False


class Combo(QComboBox):
    """下拉框：弹出列表与菜单统一的 14px 圆角浮层 + 柔和阴影 + 右侧勾选。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        _disable_popup_effects()
        self.setItemDelegate(_ComboDelegate(self))
        self.setCursor(Qt.PointingHandCursor)
        self.setMaxVisibleItems(12)      # 选项多（如很多音轨）时最多显示 12 行，其余滚动
        v = self.view()
        v.setFrameShape(QFrame.NoFrame)
        v.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        v.setVerticalScrollMode(v.ScrollMode.ScrollPerPixel)
        v.setAutoFillBackground(False)
        v.viewport().setAutoFillBackground(False)
        for sb in (v.verticalScrollBar(), v.horizontalScrollBar()):
            # QScrollBar 默认带 WA_OpaquePaintEvent，在 WA_TranslucentBackground 弹出窗口里
            # 会阻止底下的圆角卡片先重绘，导致自绘透明轨道的滚动条区域露出纯黑块
            sb.setAttribute(Qt.WA_OpaquePaintEvent, False)
            sb.setAttribute(Qt.WA_NoSystemBackground, True)
            sb.setAutoFillBackground(False)
        box = v.window()
        if box is not None and box is not self:
            box.setWindowFlags(box.windowFlags() | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
            box.setAttribute(Qt.WA_TranslucentBackground, True)
            box.setAutoFillBackground(False)
            lay = box.layout()
            if lay is not None:
                lay.setContentsMargins(POPUP_SHADOW_L + POPUP_PAD, POPUP_SHADOW_T + POPUP_PAD,
                                       POPUP_SHADOW_R + POPUP_PAD, POPUP_SHADOW_B + POPUP_PAD)
            self._box_filter = _PopupCardFilter(box)
            box.installEventFilter(self._box_filter)

    def paintEvent(self, _e):
        # 和 Qt 自己画的一样，只是文字放不下时用省略号（Qt 是直接切掉，「1.3 Mbps」会变成「1.3 Mb」）
        p, opt, kind = QStylePainter(self), QStyleOptionComboBox(), QStyle.ComplexControl.CC_ComboBox
        self.initStyleOption(opt)
        p.drawComplexControl(kind, opt)
        room = self.style().subControlRect(kind, opt, QStyle.SubControl.SC_ComboBoxEditField, self).width()
        if not opt.currentIcon.isNull():
            room -= opt.iconSize.width() + 4
        fm = self.fontMetrics()
        # 按笔画算宽度：Qt 定宽时也不算末尾「）」右边的空白。清晰度放不下时先省掉码率，后面的大小更要紧
        if fm.boundingRect(opt.currentText).width() > room:
            opt.currentText = ' · '.join(x for x in opt.currentText.split(' · ') if not x.endswith('bps'))
        if fm.boundingRect(opt.currentText).width() > room:
            opt.currentText = fm.elidedText(opt.currentText, Qt.ElideRight, room)
        p.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, opt)

    def showPopup(self):
        # 展开的列表不比最长的一项窄（窗口窄时下拉框也窄，不然在列表里还是看不全）
        v = self.view()
        has_scroll = self.count() > self.maxVisibleItems()
        bar = SCROLL_LANE + 2 if has_scroll else 0
        content_w = max(0, v.sizeHintForColumn(0))
        card_w = min(560, max(self.width(), content_w + bar + 2 * POPUP_PAD))
        rows = max(1, min(self.count(), self.maxVisibleItems()))
        row_h = max(32, QFontMetrics(v.font()).height() + 12)
        bw = card_w + POPUP_SHADOW_L + POPUP_SHADOW_R
        bh = rows * row_h + POPUP_SHADOW_T + POPUP_SHADOW_B + 2 * POPUP_PAD
        v.setMinimumWidth(0)
        _disable_popup_effects()
        super().showPopup()
        box = v.window()
        if box is not None and box is not self:
            below = self.mapToGlobal(QPoint(0, self.height()))
            above = self.mapToGlobal(QPoint(0, 0))
            scr = self.screen().availableGeometry() if self.screen() else None
            card_h = bh - POPUP_SHADOW_T - POPUP_SHADOW_B
            nx = below.x() - POPUP_SHADOW_L
            if scr is not None and below.y() + 4 + card_h > scr.bottom() and above.y() - 4 - card_h >= scr.top():
                ny = above.y() - bh + POPUP_SHADOW_B - 4
            else:
                ny = below.y() + 4 - POPUP_SHADOW_T
            if scr is not None:
                nx = max(scr.left() - POPUP_SHADOW_L + 4, min(nx, scr.right() - bw + POPUP_SHADOW_R - 4))
                ny = max(scr.top() - POPUP_SHADOW_T + 4, min(ny, scr.bottom() - bh + POPUP_SHADOW_B - 4))
            box.setGeometry(nx, ny, bw, bh)
            box.update()
            if has_scroll and self.currentIndex() >= 0:
                v.scrollTo(self.model().index(self.currentIndex(), 0))


# ---------------------------------------------------------------- 输入框

class _Edit(QPlainTextEdit):
    submit = Signal()
    focus_changed = Signal()
    image_pasted = Signal(object)        # 粘贴的是图片（截图）：QImage，交给二维码识别

    def canInsertFromMimeData(self, source):
        return source.hasImage() or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):
        # 只有图片、没有文字时（QQ / 微信 / 系统截图）：不插进输入框，去识别里面的二维码
        if source.hasImage() and not source.text().strip():
            img = source.imageData()
            if img is not None:
                self.image_pasted.emit(img)
                return
        super().insertFromMimeData(source)

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter) and not (e.modifiers() & Qt.ShiftModifier):
            self.submit.emit()
            return
        super().keyPressEvent(e)

    def focusInEvent(self, e):
        super().focusInEvent(e)
        self.focus_changed.emit()

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        self.focus_changed.emit()


class Composer(QWidget):
    """Claude 式的大输入框：圆角、柔和投影，左下角「+」和选项胶囊，右下角陶土橙发送按钮。"""
    submitted = Signal()
    SHADOW = 10

    def __init__(self, placeholder='', parent=None):
        super().__init__(parent)
        self.min_lines = 2
        s = self.SHADOW
        v = QVBoxLayout(self)
        v.setContentsMargins(s + 16, s + 14, s + 12, s + 12)
        v.setSpacing(10)
        self.edit = _Edit()
        self.edit.setObjectName('composer')
        self.edit.setPlaceholderText(placeholder)
        self.edit.setFrameShape(QFrame.NoFrame)
        self.edit.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.edit.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.edit.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.edit.document().setDocumentMargin(2)
        self.edit.submit.connect(self._submit)
        self.edit.textChanged.connect(self._changed)
        self.edit.focus_changed.connect(self.update)
        v.addWidget(self.edit)
        self.bar = QHBoxLayout()
        self.bar.setSpacing(6)
        self.plus = IconButton('plus', '更多', size=32, icon_size=18, variant='outline', radius=9)
        self.bar.addWidget(self.plus)
        self.left = QHBoxLayout()
        self.left.setSpacing(6)
        self.bar.addLayout(self.left)
        self.bar.addStretch(1)
        self.right = QHBoxLayout()
        self.right.setSpacing(6)
        self.bar.addLayout(self.right)
        self.send = IconButton('arrow_up', '解析（Enter）', size=32, icon_size=18, variant='accent', radius=9)
        self.send.clicked.connect(self._submit)
        self.bar.addWidget(self.send)
        v.addLayout(self.bar)
        self._changed()

    def text(self):
        return self.edit.toPlainText()

    def clear(self):
        self.edit.clear()

    def set_min_lines(self, n):
        self.min_lines = n
        self._fit()

    def _submit(self):
        if self.text().strip():
            self.submitted.emit()

    def _changed(self):
        self.send.setEnabled(bool(self.text().strip()))
        self._fit()

    def _fit(self):
        fm = self.edit.fontMetrics()
        lines = max(1, int(self.edit.document().documentLayout().documentSize().height()))
        lines = min(max(lines, self.min_lines), 8)
        self.edit.setFixedHeight(int(lines * fm.lineSpacing() + 2 * self.edit.document().documentMargin() + 4))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        QTimer.singleShot(0, self._fit)

    def mousePressEvent(self, e):
        self.edit.setFocus()          # 点输入框里的空白处也能开始输入
        super().mousePressEvent(e)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        s = self.SHADOW
        r = QRectF(self.rect()).adjusted(s, s, -s, -s)
        rad = 20
        sh = c('shadow')
        base = sh.alphaF()
        p.setPen(Qt.NoPen)
        for i in range(1, s + 1):     # 柔和投影：一圈圈越来越淡，偏向下方
            col = QColor(sh)
            col.setAlphaF(base * (1 - i / (s + 1)) ** 2 * 0.32)
            p.setBrush(col)
            p.drawRoundedRect(r.adjusted(-i * 0.8, -i * 0.4 + 2, i * 0.8, i + 2), rad + i * 0.6, rad + i * 0.6)
        p.setBrush(c('surface'))
        focus = self.edit.hasFocus()
        p.setPen(QPen(c('border_strong') if focus else c('border'), 1))
        p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), rad, rad)


# ---------------------------------------------------------------- 轻提示

class Toast(QWidget):
    """窗口底部的深色胶囊提示，淡入淡出，不挡鼠标。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.hide()
        self._text, self._kind, self._opacity = '', 'info', 0.0
        self.bottom = 120
        self.setFont(px_font(13, 500))
        self._anim = QPropertyAnimation(self, b'opacity', self)
        self._anim.setDuration(160)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.finished.connect(self._anim_done)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(lambda: self._fade(0.0))

    def _get_opacity(self):
        return self._opacity

    def _set_opacity(self, v):
        self._opacity = v
        self.place()
        self.update()

    opacity = Property(float, _get_opacity, _set_opacity)

    def show_message(self, text, kind='info', ms=2600):
        if text.startswith('✓'):
            text = text[1:].strip()
        self._text, self._kind = text, kind
        fm = QFontMetrics(self.font())
        max_w = max(240, (self.parentWidget().width() if self.parentWidget() else 800) - 120)
        self._shown = fm.elidedText(text, Qt.ElideMiddle, max_w - 64)
        self.resize(fm.horizontalAdvance(self._shown) + 64, max(40, fm.height() + 18))
        self.place()
        self.raise_()
        self.show()
        self._fade(1.0)
        self._timer.start(ms + min(2400, len(text) * 40))

    def place(self):
        parent = self.parentWidget()
        if parent:
            dy = round((1.0 - self._opacity) * 8)
            self.move((parent.width() - self.width()) // 2, parent.height() - self.height() - self.bottom + dy)

    def _fade(self, target):
        self._anim.stop()
        self._anim.setStartValue(self._opacity)
        self._anim.setEndValue(target)
        self._anim.start()

    def _anim_done(self):
        if self._opacity <= 0.01:
            self.hide()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setOpacity(self._opacity)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(Qt.NoPen)
        p.setBrush(c('tooltip'))
        p.drawRoundedRect(r, 12, 12)
        icon, role = {'ok': ('check_circle', 'ok'), 'error': ('alert', 'err')}.get(self._kind, ('info', None))
        col = c('on_tooltip', 0.75)
        if role:     # 提示底色和主题相反：浅色主题是深底，用亮一点的绿/红；深色主题是浅底，用深一点的
            col = QColor(theme.LIGHT[role] if theme.is_dark() else ('#a7c785' if role == 'ok' else '#f08c78'))
        icons.paint(p, icon, QRectF(16, (self.height() - 18) / 2, 18, 18), col)
        p.setPen(c('on_tooltip'))
        p.setFont(self.font())
        p.drawText(QRectF(42, 0, self.width() - 56, self.height()), int(Qt.AlignVCenter | Qt.AlignLeft),
                   getattr(self, '_shown', self._text))


class NoticeBar(Card):
    """窗口底部的常驻提示条：一句话 + 一个操作按钮 + 关闭。不像 Toast 会自己消失（如「内核已更新，重启后生效」）。"""

    def __init__(self, parent):
        super().__init__(radius=14, fill='menu', border='border_strong', parent=parent)
        h = QHBoxLayout(self)
        h.setContentsMargins(14, 8, 8, 8)
        h.setSpacing(10)
        h.addWidget(Spark(18, self))
        self.label = QLabel()
        self.label.setObjectName('rowLabel')
        self.label.setStyleSheet(f'font-size: {theme.fs(13)}px;')
        h.addWidget(self.label)
        h.addSpacing(6)
        self.btn = QPushButton()
        self.btn.setObjectName('accent')
        self.btn.setCursor(Qt.PointingHandCursor)
        self.btn.clicked.connect(self._clicked)
        h.addWidget(self.btn)
        x = IconButton('x', '关闭', size=28, icon_size=15)
        x.clicked.connect(self.hide)
        h.addWidget(x)
        self.bottom = 96
        self._on_click = None
        self.hide()

    def show_notice(self, text, button='', on_click=None):
        self.label.setText(text)
        self.btn.setText(button)
        self.btn.setVisible(bool(button))
        self._on_click = on_click
        self.show()
        self.raise_()
        self.place()

    def _clicked(self):
        if self._on_click:
            self._on_click()

    def place(self):
        parent = self.parentWidget()
        if parent and self.isVisible():
            self.adjustSize()
            self.move((parent.width() - self.width()) // 2, parent.height() - self.height() - self.bottom)


class DropOverlay(QWidget):
    """拖入 .torrent 种子文件或二维码图片时覆盖在窗口上的柔光提示层，不拦截鼠标事件。"""

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self._kind = 'torrent'
        self._count = 1
        self._opacity = 0.0
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._anim = QPropertyAnimation(self, b'opacity', self)
        self._anim.setDuration(120)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        host.installEventFilter(self)
        self.hide()

    def _get_opacity(self):
        return self._opacity

    def _set_opacity(self, v):
        self._opacity = v
        self.update()

    opacity = Property(float, _get_opacity, _set_opacity)

    def eventFilter(self, obj, ev):
        if obj is self.host and ev.type() == QEvent.Resize and self.isVisible():
            self.setGeometry(self.host.rect())
        return False

    def show_kind(self, kind, count=1):
        self._kind, self._count = kind, max(1, count)
        self.setGeometry(self.host.rect())
        if not self.isVisible():
            self._anim.stop()
            self._opacity = 0.0
            self.show()
            self.raise_()
            self._anim.setStartValue(0.0)
            self._anim.setEndValue(1.0)
            self._anim.start()
        else:
            self.raise_()
            self.update()

    def dismiss(self):
        self._anim.stop()
        self._opacity = 0.0
        if self.isVisible():
            self.hide()

    def paintEvent(self, e):
        if self._opacity <= 0.01:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setOpacity(self._opacity)
        win = self.window()
        if (win is not None and win.testAttribute(Qt.WA_TranslucentBackground)
                and not win.isMaximized() and not win.isFullScreen()):
            sp = QPainterPath()
            sp.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), WIN_RADIUS, WIN_RADIUS)
            p.fillPath(sp, c('scrim'))
        else:
            p.fillRect(self.rect(), c('scrim'))
        cw = min(380, max(260, self.width() - 64))
        ch = max(172, px_metrics(16, 600).height() + px_metrics(12).height() + 118)
        cx = (self.width() - cw) / 2
        cy = max(TITLE_H + 16, (self.height() - ch) / 2)
        card = QRectF(cx, cy, cw, ch)
        p.setPen(Qt.NoPen)
        p.setBrush(c('panel'))
        p.drawRoundedRect(card, 20, 20)
        pen = QPen(c('brand', 0.78), 1.5, Qt.DashLine)
        pen.setDashPattern([5, 4])
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(card.adjusted(1, 1, -1, -1), 20, 20)
        ft = px_font(16, 600)
        fs_sub = px_font(12)
        th, sh = QFontMetrics(ft).height(), QFontMetrics(fs_sub).height()
        total_h = 52 + 16 + th + 6 + sh
        top = card.top() + (card.height() - total_h) / 2
        # 图标圆底 + 居中标题 / 说明
        badge = QRectF(card.center().x() - 26, top, 52, 52)
        p.setPen(Qt.NoPen)
        p.setBrush(c('tint_accent'))
        p.drawEllipse(badge)
        icon = 'magnet' if self._kind == 'torrent' else 'qr'
        icons.paint(p, icon, QRectF(badge.center().x() - 12, badge.center().y() - 12, 24, 24), c('accent'), 1.85)
        n = self._count
        if self._kind == 'torrent':
            title = f'松开以打开 {n} 个种子文件' if n > 1 else '松开以打开种子文件'
            sub = '自动解析 .torrent 文件列表'
        else:
            title = f'松开以识别 {n} 张图片里的二维码' if n > 1 else '松开以识别图片里的二维码'
            sub = '自动提取网盘分享或视频链接并开始解析'
        ty = badge.bottom() + 16
        p.setFont(ft)
        p.setPen(c('text'))
        p.drawText(QRectF(card.left() + 16, ty, card.width() - 32, th), int(Qt.AlignCenter), title)
        p.setFont(fs_sub)
        p.setPen(c('text3'))
        p.drawText(QRectF(card.left() + 16, ty + th + 6, card.width() - 32, sh), int(Qt.AlignCenter), sub)


# ---------------------------------------------------------------- 窗口内的模态面板（设置）

class Overlay(QWidget):
    """盖在窗口上的半透明遮罩 + 居中面板。点遮罩空白处或按 Esc 关闭。"""
    closed = Signal()

    def __init__(self, host, width=900, height=640):
        super().__init__(host)
        self.host = host
        self.pref = (width, height)
        self.panel = Card(radius=16, fill='panel', border='border_strong', parent=self)
        self._enter = 1.0
        self._target_y = 0
        self._enter_anim = QPropertyAnimation(self, b'enter_progress', self)
        self._enter_anim.setDuration(130)
        self._enter_anim.setEasingCurve(QEasingCurve.OutCubic)
        self.setFocusPolicy(Qt.StrongFocus)
        host.installEventFilter(self)
        self.hide()

    def _get_enter(self):
        return self._enter

    def _set_enter(self, v):
        self._enter = v
        if self.isVisible():
            self.panel.move(self.panel.x(), self._target_y + round((1.0 - v) * 8))
        self.update()

    enter_progress = Property(float, _get_enter, _set_enter)

    def eventFilter(self, obj, ev):
        if obj is self.host and ev.type() == QEvent.Resize and self.isVisible():
            self._layout()
        return False

    def _panel_rect(self):
        w = min(self.pref[0], self.width() - 48)
        want = self.pref[1]
        if not want:                    # 高度没指定：按内容来（对话框）
            lay = self.panel.layout()
            want = lay.totalHeightForWidth(w) if lay is not None and lay.hasHeightForWidth() else \
                self.panel.sizeHint().height()
        # 窗口矮的时候面板也不要伸进最上面的标题栏那一行：右上角的最小化 / 关闭按钮会压在面板角上
        top = TITLE_H + 8
        h = min(want, self.height() - top - 24)
        return QRect((self.width() - w) // 2, max(top, (self.height() - h) // 2), w, h)

    def _layout(self):
        self.setGeometry(self.host.rect())
        r = self._panel_rect()
        self._target_y = r.y()
        dy = round((1.0 - self._enter) * 8) if self._enter < 1.0 else 0
        self.panel.setGeometry(r.x(), r.y() + dy, r.width(), r.height())

    def open(self):
        self._enter_anim.stop()
        self._enter = 0.0
        self._layout()
        self.show()
        self.raise_()
        self.setFocus()
        self._enter_anim.setStartValue(0.0)
        self._enter_anim.setEndValue(1.0)
        self._enter_anim.start()

    def close_panel(self):
        self._enter_anim.stop()
        self._enter = 1.0
        if self.isVisible():
            self.hide()
            self.closed.emit()

    def paintEvent(self, e):
        p = QPainter(self)
        scrim = c('scrim')
        if self._enter < 1.0:
            scrim.setAlphaF(scrim.alphaF() * self._enter)
        win = self.window()
        if (win is not None and win.testAttribute(Qt.WA_TranslucentBackground)
                and not win.isMaximized() and not win.isFullScreen()):
            p.setRenderHint(QPainter.Antialiasing)
            sp = QPainterPath()
            sp.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), WIN_RADIUS, WIN_RADIUS)
            p.fillPath(sp, scrim)
        else:
            p.fillRect(self.rect(), scrim)

    scrim_closes = True         # 点面板外面的遮罩是否关闭（进行到一半不能误关的对话框设成 False）

    def mousePressEvent(self, e):
        if self.scrim_closes and not self.panel.geometry().contains(e.position().toPoint()):
            self.close_panel()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.close_panel()
        else:
            super().keyPressEvent(e)


class Dialog(Overlay):
    """窗口内的对话框：标题 + 一段说明 + 可以放任意控件的正文 + 底部一排按钮。
    代替系统的 QMessageBox（那个的样子和软件不统一），用法也差不多：

        dlg = Dialog(win.central, '退出 B站登录', '确定退出吗？')
        dlg.add_button('取消')
        dlg.add_button('退出', 'ok', 'danger')
        if dlg.exec() == 'ok': ...

    exec() 等到用户点了某个按钮才返回那个按钮的 key；按 Esc、点对话框外面 = 取消（返回 None）。
    主按钮（primary / accent / danger）在最右边，按 Enter 就是点它。
    """

    def __init__(self, host, title='', text='', width=460):
        super().__init__(host, width, 0)
        self.result = None
        self._default = None
        v = QVBoxLayout(self.panel)
        v.setContentsMargins(26, 22, 26, 18)
        v.setSpacing(0)
        self.head = QHBoxLayout()
        self.head.setSpacing(12)
        self.title = QLabel(title)
        self.title.setObjectName('dialogTitle')
        self.title.setWordWrap(True)
        self.head.addWidget(self.title, 1)
        v.addLayout(self.head)
        self.text = QLabel(text)
        self.text.setObjectName('dialogText')
        self.text.setWordWrap(True)
        self.text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        if not text:
            self.text.hide()
        v.addSpacing(10)
        v.addWidget(self.text)
        self.body = QVBoxLayout()
        self.body.setSpacing(8)
        v.addLayout(self.body)
        v.addSpacing(20)
        self.bar = QHBoxLayout()
        self.bar.setSpacing(8)
        self.left = QHBoxLayout()           # 左下角：不那么重要的文字按钮（如「跳过此版本」）
        self.left.setSpacing(4)
        self.bar.addLayout(self.left)
        self.bar.addStretch(1)
        v.addLayout(self.bar)

    def set_text(self, text):
        self.text.setText(text)
        self.text.setVisible(bool(text))
        if self.isVisible():
            self._layout()

    def add_button(self, text, key=None, kind='', left=False):
        """kind：'' 普通 / 'primary' 深色主按钮 / 'accent' 橙色主按钮 / 'danger' 红字 / 'link' 文字按钮。
        key：exec() 返回的值（不给就是 None，相当于取消）。"""
        b = QPushButton(text)
        if kind:
            b.setObjectName(kind)
        b.setCursor(Qt.PointingHandCursor)
        b.setFocusPolicy(Qt.NoFocus)
        b.clicked.connect(lambda: self.finish(key))
        (self.left if left else self.bar).addWidget(b)
        if kind in ('primary', 'accent') or (kind == 'danger' and self._default is None):
            self._default = b
        return b

    def finish(self, result=None):
        self.result = result
        self.close_panel()

    def exec(self):
        loop = QEventLoop()
        self.closed.connect(loop.quit)
        win = self.host.window()
        if not win.isVisible() or win.isMinimized():      # 窗口缩在托盘里时弹出的（如从托盘退出）：先把窗口拿出来
            win.showNormal()
            win.raise_()
            win.activateWindow()
        self.open()
        if self.isVisible():
            loop.exec()
        self.host.removeEventFilter(self)
        self.deleteLater()
        return self.result

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter) and self._default is not None and self._default.isEnabled():
            self._default.click()
        else:
            super().keyPressEvent(e)


def _host_of(w):
    """对话框盖在哪个控件上：主窗口的中间区域。"""
    win = w.window() if w is not None else None
    return getattr(win, 'central', None) or win


def ask(parent, title, text='', buttons=(('取消', None, ''), ('确定', 'ok', 'primary')), width=460):
    """问一个问题。buttons：[(文字, key, 样式)]，从左到右；返回点的那个按钮的 key（取消 / Esc 返回 None）。"""
    host = _host_of(parent)
    if host is None:            # 没有可以盖上去的窗口（理论上不会）：退回系统对话框
        from PySide6.QtWidgets import QMessageBox
        box = QMessageBox(QMessageBox.NoIcon, title, text)
        made = {box.addButton(label, QMessageBox.AcceptRole if key else QMessageBox.RejectRole): key
                for label, key, _kind in buttons}
        box.exec()
        return made.get(box.clickedButton())
    dlg = Dialog(host, title, text, width)
    for label, key, kind in buttons:
        dlg.add_button(label, key, kind)
    return dlg.exec()


def confirm(parent, title, text='', ok='确定', cancel='取消', danger=False):
    return ask(parent, title, text, ((cancel, None, ''), (ok, 'ok', 'danger' if danger else 'primary'))) == 'ok'


def alert(parent, title, text='', ok='知道了'):
    ask(parent, title, text, ((ok, 'ok', 'primary'),))


# ---------------------------------------------------------------- Windows 窗口外观

def _colorref(role):
    col = c(role)
    if col.alpha() < 255:              # 半透明颜色先叠到背景色上
        bg = c('bg')
        a = col.alphaF()
        col = QColor.fromRgbF(bg.redF() * (1 - a) + col.redF() * a, bg.greenF() * (1 - a) + col.greenF() * a,
                              bg.blueF() * (1 - a) + col.blueF() * a)
    return col.red() | (col.green() << 8) | (col.blue() << 16)


def _dwm(hwnd, attr, value):
    v = ctypes.c_int(value)
    ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), ctypes.sizeof(v))


def style_window(w, caption_role='bg'):
    """Win11：标题栏和窗口同色（深色模式下标题栏也变深），启用原生圆角与 1px 细边框。"""
    if sys.platform != 'win32':
        return
    try:
        hwnd = int(w.winId())
        _dwm(hwnd, 20, 1 if theme.is_dark() else 0)     # 深色标题栏按钮
        _dwm(hwnd, 33, 2)                               # DWMWCP_ROUND：标准圆角
        _dwm(hwnd, 35, _colorref(caption_role))        # 标题栏背景
        _dwm(hwnd, 36, _colorref('text'))               # 标题文字
        _dwm(hwnd, 34, _colorref('border_strong'))      # 1px 窗口边框
    except Exception:  # noqa: BLE001 - 旧系统不支持
        pass


def round_popup(w):
    if sys.platform != 'win32':
        return
    try:
        hwnd = int(w.winId())
        _dwm(hwnd, 33, 3)                               # 小圆角
        _dwm(hwnd, 34, _colorref('border_strong'))
    except Exception:  # noqa: BLE001
        pass


TIP_SHADOW_L, TIP_SHADOW_T, TIP_SHADOW_R, TIP_SHADOW_B = 8, 5, 8, 10
TIP_PAD_X, TIP_PAD_Y, TIP_RAD = 10, 6, 9


def prep_tooltip(w):
    """给 QTipLabel 启用透明抗锯齿圆角窗口与紧凑内边距（Win10 / Win11 一致）。"""
    _disable_popup_effects()
    if not w.property('_vd_tip_ready'):
        w.setProperty('_vd_tip_ready', True)
        w.setWindowFlags(w.windowFlags() | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        w.setAttribute(Qt.WA_TranslucentBackground, True)
        w.setAutoFillBackground(False)
        w.setMargin(0)
        w.setContentsMargins(TIP_SHADOW_L + TIP_PAD_X, TIP_SHADOW_T + TIP_PAD_Y,
                             TIP_SHADOW_R + TIP_PAD_X, TIP_SHADOW_B + TIP_PAD_Y)
    f = px_font(12)
    if w.font() != f:
        w.setFont(f)


def paint_tooltip(w):
    """自绘 Claude 风格提示气泡：9px 抗锯齿圆角、柔和阴影、1px 细描边与清晰文字。"""
    p = QPainter(w)
    p.setRenderHint(QPainter.Antialiasing)
    r = QRectF(w.rect()).adjusted(TIP_SHADOW_L, TIP_SHADOW_T, -TIP_SHADOW_R, -TIP_SHADOW_B)
    sh = c('shadow')
    base = sh.alphaF()
    p.setPen(Qt.NoPen)
    for i in range(1, 6):
        col = QColor(sh)
        col.setAlphaF(base * (1 - i / 6) ** 2 * 0.42)
        p.setBrush(col)
        p.drawRoundedRect(r.adjusted(-i * 0.75, -i * 0.25 + 1.5, i * 0.75, i * 0.95 + 1.5),
                          TIP_RAD + i * 0.5, TIP_RAD + i * 0.5)
    p.setBrush(c('tooltip'))
    edge = QColor(255, 255, 255, 28) if not theme.is_dark() else c('border_strong')
    p.setPen(QPen(edge, 1.0))
    p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), TIP_RAD, TIP_RAD)
    p.setPen(c('on_tooltip'))
    p.setFont(w.font())
    tr = r.adjusted(TIP_PAD_X, TIP_PAD_Y, -TIP_PAD_X, -TIP_PAD_Y)
    p.drawText(tr, int(Qt.AlignLeft | Qt.AlignVCenter | Qt.TextWordWrap), w.text())
    p.end()


class ChromeFilter(QObject):
    """全局：菜单与提示气泡自动套用抗锯齿圆角浮层、按钮动效、对话框标题栏配色。"""

    _MOUSE = (QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.MouseButtonDblClick)

    def __init__(self, parent=None):
        super().__init__(parent)
        _disable_popup_effects()

    def eventFilter(self, obj, ev):
        et = ev.type()
        # 弹出菜单、下拉列表只认鼠标左键：鼠标侧键、右键、中键按在某一项上不会打开它
        if et in self._MOUSE and ev.button() != Qt.LeftButton and isinstance(obj, QWidget):
            win = obj.window()
            if isinstance(win, QMenu) or win.inherits('QComboBoxPrivateContainer'):
                return True
        if et == QEvent.Paint and isinstance(obj, QWidget) and obj.inherits('QTipLabel'):
            paint_tooltip(obj)
            return True
        if et == QEvent.Polish:
            if isinstance(obj, QMenu):
                prep_menu(obj)
            elif isinstance(obj, QWidget) and obj.inherits('QTipLabel'):
                prep_tooltip(obj)
            elif isinstance(obj, QPushButton):
                attach_button_fx(obj, wiggle=(obj.objectName() != 'link'))
            elif isinstance(obj, QScrollBar):
                win = obj.window()
                if win is not None and win.testAttribute(Qt.WA_TranslucentBackground):
                    obj.setAttribute(Qt.WA_OpaquePaintEvent, False)
                    obj.setAttribute(Qt.WA_NoSystemBackground, True)
                    obj.setAutoFillBackground(False)
        if et == QEvent.Show and isinstance(obj, QWidget) and obj.isWindow():
            if obj.inherits('QTipLabel'):
                prep_tooltip(obj)
                obj.resize(obj.sizeHint())
            elif isinstance(obj, (QMainWindow, QDialog)) and not obj.testAttribute(Qt.WA_TranslucentBackground):
                style_window(obj, 'bg')
        return False


DIALOG_SHADOW_L, DIALOG_SHADOW_T, DIALOG_SHADOW_R, DIALOG_SHADOW_B = 14, 10, 14, 18
DIALOG_RAD = 16


class RoundedDialog(QDialog):
    """Claude 风格圆角副窗口（所有二级弹窗共用）：16px 圆角浮层、1px 细边框、柔和阴影、
    无系统标题栏（内置顶部标题 + 关闭按钮 + 拖拽移动，可选四周边缘缩放）。"""

    def __init__(self, parent=None, title='', min_width=0, fixed_width=0, size=None, resizable=False,
                 header_margins=(22, 16, 14, 0)):
        super().__init__(parent)
        self.setObjectName('roundedDialog')
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._resizable = bool(resizable)
        self._positioned = False
        self._drag_off = None
        self._resize_edges_active = Qt.Edges()
        self._resize_origin = None
        self._resize_geom = None
        if self._resizable:
            self.setMouseTracking(True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(DIALOG_SHADOW_L, DIALOG_SHADOW_T, DIALOG_SHADOW_R, DIALOG_SHADOW_B)
        outer.setSpacing(0)

        self.card = QWidget(self)
        self.card.setObjectName('clear')
        if self._resizable:
            self.card.setMouseTracking(True)
        if fixed_width:
            self.card.setFixedWidth(fixed_width)
        elif min_width:
            self.card.setMinimumWidth(min_width)
        outer.addWidget(self.card)

        card_lay = QVBoxLayout(self.card)
        card_lay.setContentsMargins(0, 0, 0, 0)
        card_lay.setSpacing(0)

        self.header = QWidget(self.card)
        self.header.setObjectName('clear')
        if self._resizable:
            self.header.setMouseTracking(True)
        hl = QHBoxLayout(self.header)
        hl.setContentsMargins(*header_margins)
        hl.setSpacing(8)
        self.title_label = QLabel(title or '')
        self.title_label.setObjectName('sectionTitle')
        self.title_label.setWordWrap(True)
        hl.addWidget(self.title_label, 1)
        self.header_extra = QHBoxLayout()
        self.header_extra.setContentsMargins(0, 0, 0, 0)
        self.header_extra.setSpacing(6)
        hl.addLayout(self.header_extra)
        self.close_btn = IconButton('x', '关闭（Esc）', size=30, icon_size=16, radius=8)
        self.close_btn.clicked.connect(self.close)
        hl.addWidget(self.close_btn, 0, Qt.AlignTop)
        card_lay.addWidget(self.header)

        self.body = QWidget(self.card)
        self.body.setObjectName('clear')
        if self._resizable:
            self.body.setMouseTracking(True)
        card_lay.addWidget(self.body, 1)

        if title:
            super().setWindowTitle(title)
        if size is not None:
            w, h = size
            self.resize(w + DIALOG_SHADOW_L + DIALOG_SHADOW_R, h + DIALOG_SHADOW_T + DIALOG_SHADOW_B)
        theme.signals.changed.connect(self.update)

    def setWindowTitle(self, title):
        super().setWindowTitle(title)
        if getattr(self, 'title_label', None) is not None:
            self.title_label.setText(title)

    def set_card_min_width(self, w):
        self.card.setMinimumWidth(w)

    def set_card_fixed_width(self, w):
        self.card.setFixedWidth(w)

    def set_card_size(self, w, h):
        self.resize(w + DIALOG_SHADOW_L + DIALOG_SHADOW_R, h + DIALOG_SHADOW_T + DIALOG_SHADOW_B)

    def _card_rect(self):
        return QRectF(self.rect()).adjusted(DIALOG_SHADOW_L, DIALOG_SHADOW_T, -DIALOG_SHADOW_R, -DIALOG_SHADOW_B)

    def _resize_edges(self, pos):
        if not self._resizable:
            return Qt.Edges()
        r = self._card_rect()
        m = 7.0
        if not r.adjusted(-m, -m, m, m).contains(pos):
            return Qt.Edges()
        edges = Qt.Edges()
        if abs(pos.x() - r.left()) <= m:
            edges |= Qt.LeftEdge
        elif abs(pos.x() - r.right()) <= m:
            edges |= Qt.RightEdge
        if abs(pos.y() - r.top()) <= m:
            edges |= Qt.TopEdge
        elif abs(pos.y() - r.bottom()) <= m:
            edges |= Qt.BottomEdge
        return edges

    @staticmethod
    def _edge_cursor(edges):
        if edges in (Qt.TopEdge | Qt.LeftEdge, Qt.BottomEdge | Qt.RightEdge):
            return Qt.SizeFDiagCursor
        if edges in (Qt.TopEdge | Qt.RightEdge, Qt.BottomEdge | Qt.LeftEdge):
            return Qt.SizeBDiagCursor
        if edges in (Qt.LeftEdge, Qt.RightEdge):
            return Qt.SizeHorCursor
        if edges in (Qt.TopEdge, Qt.BottomEdge):
            return Qt.SizeVerCursor
        return Qt.ArrowCursor

    def _in_drag_zone(self, pt):
        if not self.header.geometry().translated(self.card.pos()).contains(pt):
            return False
        w = self.childAt(pt)
        while w is not None and w is not self:
            if isinstance(w, (QAbstractButton, QComboBox)):
                return False
            w = w.parentWidget()
        return True

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            pos = e.position()
            edges = self._resize_edges(pos)
            if edges:
                self._resize_edges_active = edges
                self._resize_origin = e.globalPosition().toPoint()
                self._resize_geom = self.geometry()
                e.accept()
                return
            if self._in_drag_zone(pos.toPoint()):
                wh = self.windowHandle()
                if wh is not None and wh.startSystemMove():
                    e.accept()
                    return
                self._drag_off = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
                e.accept()
                return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._resize_edges_active and (e.buttons() & Qt.LeftButton):
            g = QRect(self._resize_geom)
            gp = e.globalPosition().toPoint()
            dx, dy = gp.x() - self._resize_origin.x(), gp.y() - self._resize_origin.y()
            min_w = max(320, self.minimumSizeHint().width())
            min_h = max(200, self.minimumSizeHint().height())
            if self._resize_edges_active & Qt.LeftEdge:
                g.setLeft(min(g.right() - min_w + 1, g.left() + dx))
            if self._resize_edges_active & Qt.RightEdge:
                g.setRight(max(g.left() + min_w - 1, g.right() + dx))
            if self._resize_edges_active & Qt.TopEdge:
                g.setTop(min(g.bottom() - min_h + 1, g.top() + dy))
            if self._resize_edges_active & Qt.BottomEdge:
                g.setBottom(max(g.top() + min_h - 1, g.bottom() + dy))
            self.setGeometry(g)
            e.accept()
            return
        if self._drag_off is not None and (e.buttons() & Qt.LeftButton):
            self.move(e.globalPosition().toPoint() - self._drag_off)
            e.accept()
            return
        if self._resizable and not e.buttons():
            edges = self._resize_edges(e.position())
            self.setCursor(self._edge_cursor(edges) if edges else Qt.ArrowCursor)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._drag_off = None
        self._resize_edges_active = Qt.Edges()
        self._resize_origin = self._resize_geom = None
        super().mouseReleaseEvent(e)

    def showEvent(self, e):
        super().showEvent(e)
        if not self._positioned:
            self._positioned = True
            host = self.parentWidget().window() if self.parentWidget() is not None else None
            scr = (host.screen() if host is not None and host.screen() else QApplication.primaryScreen())
            avail = scr.availableGeometry() if scr is not None else None
            if host is not None and host.isVisible():
                cx, cy = host.geometry().center().x(), host.geometry().center().y()
            elif avail is not None:
                cx, cy = avail.center().x(), avail.center().y()
            else:
                return
            nx, ny = cx - self.width() // 2, cy - self.height() // 2
            if avail is not None:
                nx = max(avail.left() - DIALOG_SHADOW_L + 8, min(nx, avail.right() - self.width() + DIALOG_SHADOW_R - 8))
                ny = max(avail.top() - DIALOG_SHADOW_T + 8, min(ny, avail.bottom() - self.height() + DIALOG_SHADOW_B - 8))
            self.move(nx, ny)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = self._card_rect()
        sh = c('shadow')
        base = sh.alphaF()
        p.setPen(Qt.NoPen)
        steps = 9
        for i in range(1, steps + 1):
            col = QColor(sh)
            col.setAlphaF(base * (1 - i / (steps + 1)) ** 2 * 0.40)
            p.setBrush(col)
            p.drawRoundedRect(r.adjusted(-i * 1.1, -i * 0.35 + 2.6, i * 1.1, i * 1.35 + 2.6),
                              DIALOG_RAD + i * 0.7, DIALOG_RAD + i * 0.7)
        p.setBrush(c('panel'))
        p.setPen(QPen(c('border_strong'), 1.0))
        p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), DIALOG_RAD, DIALOG_RAD)


class PopupMenu(QMenu):
    """Claude 风格圆角弹出菜单：显示时自动扣掉外圈阴影边距，让卡片边缘正好对齐锚点。
    注意：不要重写 QMenu.exec（PySide6 里 exec 同时有实例和静态重载，super().exec 会触发崩溃）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFont(px_font(13))
        prep_menu(self)

    def addMenu(self, *args):
        res = super().addMenu(*args)
        if isinstance(res, QMenu):
            res.setFont(self.font())
            prep_menu(res)
        return res

    def showEvent(self, e):
        super().showEvent(e)
        if not isinstance(self.parentWidget(), QMenu):
            nx, ny = self.x() - POPUP_SHADOW_L, self.y() - POPUP_SHADOW_T
            scr = self.screen().availableGeometry() if self.screen() else None
            if scr is not None:
                nx = max(scr.left() - POPUP_SHADOW_L + 4, min(nx, scr.right() - self.width() + POPUP_SHADOW_R - 4))
                ny = max(scr.top() - POPUP_SHADOW_T + 4, min(ny, scr.bottom() - self.height() + POPUP_SHADOW_B - 4))
            self.move(nx, ny)

    def exec_above(self, widget, gap=6):
        """在指定控件正上方弹出，菜单卡片左边缘与控件对齐、底边留出 gap 像素。"""
        card_h = self.sizeHint().height() - POPUP_SHADOW_T - POPUP_SHADOW_B
        return self.exec(widget.mapToGlobal(QPoint(0, -card_h - gap)))


def popup_menu(parent=None):
    return PopupMenu(parent)
