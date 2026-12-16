"""Windows：去掉系统标题栏，界面一直铺到窗口顶部（像 Claude 桌面 App），右上角自己画最小化 / 最大化 / 关闭。

做法：保留系统窗口边框（拖边缘改大小、贴边分屏、窗口阴影和动画都还在），只在 WM_NCCALCSIZE 里把顶部的标题栏去掉；
WM_NCHITTEST 里告诉系统：顶部 TITLE_H 高度内的空白处是「标题栏」（可以拖动窗口、双击最大化），最上面几个像素可以拖动改高度。
"""
import ctypes
import ctypes.wintypes as wt
import sys

from PySide6.QtCore import QEvent, QObject, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QAbstractButton, QAbstractSpinBox, QApplication, QComboBox, QHBoxLayout, QLineEdit, QWidget

from . import theme
from .theme import c

TITLE_H = 36            # 顶部可以拖动窗口的高度（逻辑像素）：和 Claude 桌面 App 主窗口的标题栏一样高
BTN_W = 46
CAPTION_W = BTN_W * 3   # 右上角三个窗口按钮占的宽度：放在标题栏这一行的页面按钮要让开这一段
WIN_RADIUS = 10         # Windows 10 主窗口抗锯齿圆角半径（逻辑像素）；Windows 11 由 DWM 原生绘制

WM_NCCALCSIZE, WM_NCHITTEST = 0x0083, 0x0084
WM_POWERBROADCAST, PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC = 0x0218, 0x0007, 0x0012
HTCLIENT, HTCAPTION = 1, 2
HTLEFT, HTRIGHT, HTTOP, HTTOPLEFT, HTTOPRIGHT, HTBOTTOM, HTBOTTOMLEFT, HTBOTTOMRIGHT = 10, 11, 12, 13, 14, 15, 16, 17
_BORDER_HITS = {HTLEFT, HTRIGHT, HTBOTTOM, HTBOTTOMLEFT, HTBOTTOMRIGHT}     # 左、右、下、左下、右下（系统边框自己处理）


def _is_win10():
    return sys.platform == 'win32' and sys.getwindowsversion().build < 22000


class _NCCALCSIZE_PARAMS(ctypes.Structure):
    _fields_ = [('rgrc', wt.RECT * 3), ('lppos', ctypes.c_void_p)]


def _user32():
    u = ctypes.windll.user32
    u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    u.DefWindowProcW.restype = ctypes.c_ssize_t
    u.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wt.UINT]
    u.GetDpiForWindow.argtypes = [wt.HWND]
    u.IsZoomed.argtypes = [wt.HWND]
    u.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    u.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
    return u


def _top_right_round_path(r, rad):
    """只把右上角裁成圆角的路径（用于关闭按钮悬停红底贴合窗口圆角）。"""
    p = QPainterPath()
    d = rad * 2
    p.moveTo(r.left(), r.top())
    p.lineTo(r.right() - rad, r.top())
    p.arcTo(QRectF(r.right() - d, r.top(), d, d), 90, -90)
    p.lineTo(r.right(), r.bottom())
    p.lineTo(r.left(), r.bottom())
    p.closeSubpath()
    return p


class _WindowBorder(QWidget):
    """主窗口最顶层的 1px 抗锯齿圆角描边：鼠标穿透，最大化时自动隐藏，随主题与失活状态变色。"""

    def __init__(self, win, radius=WIN_RADIUS):
        super().__init__(win)
        self.win = win
        self.radius = radius
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        theme.signals.changed.connect(self.update)

    def sync(self):
        if self.win.isMaximized() or self.win.isFullScreen():
            self.hide()
            return
        self.setGeometry(self.win.rect())
        self.show()
        self.raise_()
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        col = c('border_strong') if self.win.isActiveWindow() else c('border')
        p.setPen(QPen(col, 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, self.radius, self.radius)


class CaptionButton(QAbstractButton):
    """最小化 / 最大化（还原）/ 关闭：Windows 11 的样式，关闭按钮悬停变红。"""

    def __init__(self, kind, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.maximized = False
        self.setFixedSize(BTN_W, TITLE_H)
        self.setFocusPolicy(Qt.NoFocus)
        self.setAttribute(Qt.WA_Hover)
        self.setToolTip({'min': '最小化', 'max': '最大化', 'close': '关闭'}[kind])

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        hov, down = self.underMouse(), self.isDown()
        if hov or down:
            if self.kind == 'close':
                fill = QColor('#c42b1c') if not down else QColor('#b22a1b')
                win = self.window()
                if (win is not None and win.testAttribute(Qt.WA_TranslucentBackground)
                        and not win.isMaximized() and not win.isFullScreen()):
                    p.fillPath(_top_right_round_path(QRectF(self.rect()).adjusted(0, 0.5, -0.5, 0), WIN_RADIUS), fill)
                else:
                    p.fillRect(self.rect(), fill)
            else:
                p.fillRect(self.rect(), c('press') if down else c('hover'))
        color = QColor('#ffffff') if self.kind == 'close' and (hov or down) else c('text2')
        if not self.window().isActiveWindow() and not hov:
            color = c('text4')
        pen = QPen(color, 1.0)
        pen.setCosmetic(True)
        p.setPen(pen)
        cx, cy = self.width() / 2, self.height() / 2
        s = 5.0
        if self.kind == 'min':
            p.drawLine(QPointF(cx - s, cy), QPointF(cx + s, cy))
        elif self.kind == 'max':
            if self.maximized:          # 还原：两个叠着的方框
                p.drawRoundedRect(QRectF(cx - s, cy - s + 2, 2 * s - 2, 2 * s - 2), 1.2, 1.2)
                p.drawLine(QPointF(cx - s + 2, cy - s), QPointF(cx + s - 1, cy - s))
                p.drawLine(QPointF(cx + s, cy - s + 1), QPointF(cx + s, cy + s - 2))
            else:
                p.drawRoundedRect(QRectF(cx - s, cy - s, 2 * s, 2 * s), 1.5, 1.5)
        else:
            p.drawLine(QPointF(cx - s, cy - s), QPointF(cx + s, cy + s))
            p.drawLine(QPointF(cx + s, cy - s), QPointF(cx - s, cy + s))

    def enterEvent(self, e):
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self.update()
        super().leaveEvent(e)


class CaptionButtons(QWidget):
    def __init__(self, win):
        super().__init__(win)
        self.win = win
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        self.bmin, self.bmax, self.bclose = CaptionButton('min'), CaptionButton('max'), CaptionButton('close')
        self.bmin.clicked.connect(win.showMinimized)
        self.bmax.clicked.connect(lambda: win.showNormal() if win.isMaximized() else win.showMaximized())
        self.bclose.clicked.connect(win.close)
        for b in (self.bmin, self.bmax, self.bclose):
            h.addWidget(b)
        self.setFixedSize(BTN_W * 3, TITLE_H)

    def sync(self):
        self.bmax.maximized = self.win.isMaximized()
        self.bmax.setToolTip('还原' if self.bmax.maximized else '最大化')
        self.move(self.win.width() - self.width(), 0)
        self.raise_()
        for b in (self.bmin, self.bmax, self.bclose):
            b.update()


def _interactive(w, win):
    """鼠标下面是不是可以点的控件（按钮、输入框、下拉框…）：是的话不当成标题栏"""
    while w is not None and w is not win:
        if isinstance(w, (QAbstractButton, QLineEdit, QComboBox, QAbstractSpinBox)):
            return True
        if w.property('titlebarInteractive'):
            return True
        w = w.parentWidget()
    return False


class Frameless(QObject):
    """装在主窗口上：MainWindow.nativeEvent 把消息交给 native_event()。
    - Windows 11：沿用原生边框 + WM_NCCALCSIZE 去标题栏，由 DWM 提供原生抗锯齿圆角阴影与 1px 描边。
    - Windows 10：使用 WA_TranslucentBackground + 真抗锯齿圆角底面 + 1px 描边 + 纯 Qt 无闪烁 8 边缩放，
      彻底消除 GDI SetWindowRgn 的锯齿毛边与拖动缩放时的顶部闪烁。"""

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.enabled = sys.platform == 'win32'
        self.buttons = None
        self.border = None
        self._aa_round = _is_win10()
        self._resizing = Qt.Edges()
        self._resize_origin = None
        self._resize_geom = None
        self._drag_off = None
        self._cursor_edge = Qt.Edges()
        self.on_resume = None       # 电脑从睡眠 / 休眠中醒来时调用（WM_POWERBROADCAST，顺便在这里接）
        if not self.enabled:
            return
        self.u = _user32()
        if self._aa_round:
            win.setObjectName('mainWin')
            win.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.WindowMinimizeButtonHint
                               | Qt.WindowMaximizeButtonHint)
            win.setAttribute(Qt.WA_TranslucentBackground, True)
            win.setAttribute(Qt.WA_Hover, True)
            win.setMouseTracking(True)
            self.border = _WindowBorder(win, WIN_RADIUS)
            theme.signals.changed.connect(win.update)
            app = QApplication.instance()
            if app is not None:
                app.installEventFilter(self)
        self.buttons = CaptionButtons(win)
        win.installEventFilter(self)

    def apply(self):
        """窗口第一次显示后调用：Win11 让系统重算边框（去掉标题栏），Win10 同步圆角描边与按钮。"""
        if not self.enabled:
            return
        if not self._aa_round:
            hwnd = int(self.win.winId())
            # SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
            self.u.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0020 | 0x0002 | 0x0001 | 0x0004 | 0x0010)
        self.buttons.sync()
        if self.border is not None:
            self.border.sync()

    def _edges_at(self, pt):
        if self.win.isMaximized() or self.win.isFullScreen():
            return Qt.Edges()
        w, h, m = self.win.width(), self.win.height(), 6
        if not (0 <= pt.x() <= w and 0 <= pt.y() <= h):
            return Qt.Edges()
        edges = Qt.Edges()
        if pt.x() < m:
            edges |= Qt.LeftEdge
        elif pt.x() >= w - m:
            edges |= Qt.RightEdge
        if pt.y() < m:
            edges |= Qt.TopEdge
        elif pt.y() >= h - m:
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

    def _apply_resize(self, gpos):
        g = QRect(self._resize_geom)
        dx = gpos.x() - self._resize_origin.x()
        dy = gpos.y() - self._resize_origin.y()
        min_w = max(320, self.win.minimumWidth())
        min_h = max(240, self.win.minimumHeight())
        if self._resizing & Qt.LeftEdge:
            nl = min(g.right() - min_w + 1, g.left() + dx)
            g.setLeft(nl)
        if self._resizing & Qt.RightEdge:
            g.setRight(max(g.left() + min_w - 1, g.right() + dx))
        if self._resizing & Qt.TopEdge:
            nt = min(g.bottom() - min_h + 1, g.top() + dy)
            g.setTop(nt)
        if self._resizing & Qt.BottomEdge:
            g.setBottom(max(g.top() + min_h - 1, g.bottom() + dy))
        if g != self.win.geometry():
            self.win.setGeometry(g)

    def _paint_aa_bg(self):
        p = QPainter(self.win)
        p.setRenderHint(QPainter.Antialiasing)
        maximized = self.win.isMaximized() or self.win.isFullScreen()
        r = QRectF(self.win.rect()) if maximized else QRectF(self.win.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        if maximized:
            path.addRect(r)
        else:
            path.addRoundedRect(r, WIN_RADIUS, WIN_RADIUS)
        p.setClipPath(path)
        p.fillRect(self.win.rect(), c('bg'))
        sb = getattr(self.win, 'sidebar', None)
        if sb is not None and sb.isVisible() and sb.width() > 0:
            sw = sb.width()
            p.fillRect(QRectF(0, 0, sw, self.win.height()), c('sidebar'))
            p.fillRect(QRectF(sw - 1, 0, 1, self.win.height()), c('border'))
        p.end()

    def _in_title_drag(self, pt):
        if not (0 <= pt.y() < TITLE_H and 0 <= pt.x() < self.win.width()):
            return False
        child = self.win.childAt(pt)
        return not _interactive(child, self.win)

    def eventFilter(self, obj, ev):
        et = ev.type()
        if obj is self.win:
            if et == QEvent.Paint and self._aa_round:
                self._paint_aa_bg()
                return True
            if et == QEvent.HoverMove and self._aa_round and not self._resizing and self._drag_off is None:
                edges = self._edges_at(ev.position().toPoint())
                if edges != self._cursor_edge:
                    if self._cursor_edge:
                        QApplication.restoreOverrideCursor()
                    if edges:
                        QApplication.setOverrideCursor(self._edge_cursor(edges))
                    self._cursor_edge = edges
            if et in (QEvent.Resize, QEvent.WindowStateChange, QEvent.Show,
                      QEvent.ActivationChange, QEvent.ChildAdded):
                if self.buttons is not None:
                    self.buttons.sync()
                if self.border is not None:
                    self.border.sync()
                if self._aa_round and et == QEvent.WindowStateChange:
                    self.win.update()
            return False
        if not self._aa_round or not isinstance(obj, QWidget) or obj.window() is not self.win:
            return False
        if obj is getattr(self.win, 'sidebar', None) and et in (QEvent.Resize, QEvent.Show, QEvent.Hide):
            self.win.update()
            return False
        if self._resizing:
            if et == QEvent.MouseMove:
                self._apply_resize(ev.globalPosition().toPoint())
                return True
            if et == QEvent.MouseButtonRelease:
                self._resizing = Qt.Edges()
                self._resize_origin = self._resize_geom = None
                QApplication.restoreOverrideCursor()
                return True
        if self._drag_off is not None:
            if et == QEvent.MouseMove and (ev.buttons() & Qt.LeftButton):
                self.win.move(ev.globalPosition().toPoint() - self._drag_off)
                return True
            if et == QEvent.MouseButtonRelease:
                self._drag_off = None
                return True
        if et == QEvent.MouseMove and not ev.buttons():
            pt = self.win.mapFromGlobal(ev.globalPosition().toPoint())
            edges = self._edges_at(pt)
            if edges != self._cursor_edge:
                if self._cursor_edge:
                    QApplication.restoreOverrideCursor()
                if edges:
                    QApplication.setOverrideCursor(self._edge_cursor(edges))
                self._cursor_edge = edges
        elif et == QEvent.Leave and obj is self.win and self._cursor_edge and not self._resizing:
            QApplication.restoreOverrideCursor()
            self._cursor_edge = Qt.Edges()
        elif et == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
            pt = self.win.mapFromGlobal(ev.globalPosition().toPoint())
            edges = self._edges_at(pt)
            if edges:
                self._resizing = edges
                self._resize_origin = ev.globalPosition().toPoint()
                self._resize_geom = self.win.geometry()
                if self._cursor_edge:
                    QApplication.restoreOverrideCursor()
                    self._cursor_edge = Qt.Edges()
                QApplication.setOverrideCursor(self._edge_cursor(edges))
                return True
            if self._in_title_drag(pt):
                wh = self.win.windowHandle()
                if wh is not None and wh.startSystemMove():
                    return True
                self._drag_off = ev.globalPosition().toPoint() - self.win.frameGeometry().topLeft()
                return True
        elif et == QEvent.MouseButtonDblClick and ev.button() == Qt.LeftButton:
            pt = self.win.mapFromGlobal(ev.globalPosition().toPoint())
            if self._in_title_drag(pt):
                if self.win.isMaximized():
                    self.win.showNormal()
                else:
                    self.win.showMaximized()
                return True
        return False

    def _frame_px(self, hwnd):
        dpi = self.u.GetDpiForWindow(hwnd) or 96
        return self.u.GetSystemMetricsForDpi(33, dpi) + self.u.GetSystemMetricsForDpi(92, dpi)   # SM_CYFRAME + SM_CXPADDEDBORDER

    def native_event(self, event_type, message):
        if not self.enabled or event_type != b'windows_generic_MSG':
            return None
        msg = wt.MSG.from_address(int(message))
        if msg.message == WM_POWERBROADCAST:
            if msg.wParam in (PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC) and self.on_resume is not None:
                self.on_resume()
            return None
        if self._aa_round:
            return None
        if msg.message == WM_NCCALCSIZE and msg.wParam:
            params = _NCCALCSIZE_PARAMS.from_address(msg.lParam)
            top = params.rgrc[0].top
            self.u.DefWindowProcW(msg.hWnd, msg.message, msg.wParam, msg.lParam)     # 左右下的边框照常
            params.rgrc[0].top = top + (self._frame_px(msg.hWnd) if self.u.IsZoomed(msg.hWnd) else 0)   # 顶部不要标题栏
            return 0
        if msg.message == WM_NCHITTEST:
            res = self.u.DefWindowProcW(msg.hWnd, msg.message, msg.wParam, msg.lParam)
            if res in _BORDER_HITS:
                return res
            x = ctypes.c_short(msg.lParam & 0xFFFF).value
            y = ctypes.c_short((msg.lParam >> 16) & 0xFFFF).value
            origin = wt.POINT(0, 0)
            self.u.ClientToScreen(msg.hWnd, ctypes.byref(origin))
            px, py = x - origin.x, y - origin.y                        # 窗口内的物理像素
            dpr = self.win.devicePixelRatioF() or 1.0
            lx, ly = px / dpr, py / dpr
            maximized = bool(self.u.IsZoomed(msg.hWnd))
            if not maximized and 0 <= py < max(4, round(5 * dpr)):      # Win11 最上面一条：拖动改高度
                if lx < 16:
                    return HTTOPLEFT
                if lx > self.win.width() - 16:
                    return HTTOPRIGHT
                return HTTOP
            if 0 <= ly < TITLE_H:
                child = self.win.childAt(int(lx), int(ly))
                if not _interactive(child, self.win):
                    return HTCAPTION
            return HTCLIENT
        return None
