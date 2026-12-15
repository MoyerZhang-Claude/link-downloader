"""高分屏自适应缩放与窗口尺寸适配。

Windows / macOS 由系统原生处理 DPI 缩放；Linux（尤其是 GNOME Wayland 仅设置 text-scaling-factor、
或高分屏未启用分数缩放时）Qt6 的像素尺寸界面会按 1:1 物理像素渲染而偏小。
本模块在创建 QApplication 之前探测合理的逻辑缩放倍率并设置 QT_SCALE_FACTOR，
并在主窗口初始化时按当前屏幕可用逻辑分辨率自适应窗口大小与边界。
"""
import os
import re
import shutil
import subprocess
import sys

from PySide6.QtCore import QByteArray, QRect, Qt
from PySide6.QtGui import QGuiApplication

_MANAGED_ENV = '_VD_QT_SCALE'
_EFFECTIVE_SCALE = 1.0
_AUTO_SCALE = 1.0
_SCALE_SOURCE = 'system'

UI_SCALES = [
    (0, '自动（跟随屏幕）'),
    (100, '100%'),
    (125, '125%'),
    (150, '150%'),
    (175, '175%'),
    (200, '200%'),
]


def _run(cmd, timeout=1.5):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        return ''


def _snap_scale(val):
    """把估算倍率归整到常见清晰档位（0.25 步进，范围 1.0 ~ 2.5）。"""
    val = min(2.5, max(1.0, val))
    return round(val * 4) / 4


def _mutter_state():
    """通过 GNOME Mutter DBus 读取当前主屏的合成器缩放倍率与推荐倍率：(monitor_scale, preferred_scale)。"""
    if not shutil.which('gdbus'):
        return None, None
    out = _run([
        'gdbus', 'call', '--session',
        '--dest', 'org.gnome.Mutter.DisplayConfig',
        '--object-path', '/org/gnome/Mutter/DisplayConfig',
        '--method', 'org.gnome.Mutter.DisplayConfig.GetCurrentState',
    ])
    if not out:
        return None, None
    # 逻辑显示器：(x, y, scale, transform, primary, [('DP-1', ...)], {...})
    logical = re.findall(
        r'\(\s*-?\d+,\s*-?\d+,\s*([0-9.]+),\s*(?:uint32\s+)?\d+,\s*(true|false),\s*\[\(\'([^\']+)\'',
        out,
    )
    mon_scale = None
    primary_conn = ''
    for sc, is_primary, conn in logical:
        try:
            f = float(sc)
        except ValueError:
            continue
        if is_primary == 'true':
            mon_scale, primary_conn = f, conn
            break
        if mon_scale is None:
            mon_scale, primary_conn = f, conn

    # 当前分辨率模式的推荐缩放：('3840x2160@60.000', 3840, 2160, 60.0, 1.5, [...], {'is-current': <true>, ...})
    pref_scale = None
    if primary_conn:
        idx = out.find(f"('{primary_conn}'")
        if idx >= 0:
            chunk = out[idx:]
            m = re.search(
                r"\('[^']+',\s*(\d+),\s*(\d+),\s*[0-9.]+,\s*([0-9.]+),\s*\[[^\]]*\],\s*\{[^}]*'is-current':\s*<true>",
                chunk,
            )
            if m:
                try:
                    pref_scale = float(m.group(3))
                except ValueError:
                    pass
    return mon_scale, pref_scale


def _gnome_text_scale():
    if not shutil.which('gsettings'):
        return None
    out = _run(['gsettings', 'get', 'org.gnome.desktop.interface', 'text-scaling-factor']).strip()
    try:
        val = float(out)
        return val if 0.5 <= val <= 3.0 else None
    except ValueError:
        return None


def _xft_dpi_scale():
    if not shutil.which('xrdb'):
        return None
    out = _run(['xrdb', '-query'])
    m = re.search(r'^\s*Xft\.dpi:\s*([0-9.]+)', out, re.M)
    if not m:
        return None
    try:
        dpi = float(m.group(1))
        return dpi / 96.0 if 60.0 <= dpi <= 384.0 else None
    except ValueError:
        return None


def _xrandr_dpi_scale():
    if not shutil.which('xrandr'):
        return None
    out = _run(['xrandr', '--query'])
    # 例：DP-1 connected primary 3840x2160+2560+0 ... 600mm x 340mm
    best = None
    for line in out.splitlines():
        if ' connected ' not in line:
            continue
        m = re.search(r'(\d+)x(\d+)\+\d+\+\d+.*?(\d+)mm\s*x\s*(\d+)mm', line)
        if not m:
            continue
        w, h, mm_w, mm_h = (int(m.group(i)) for i in range(1, 5))
        if mm_w <= 0 or mm_h <= 0:
            continue
        dpi = w / (mm_w / 25.4)
        sc = _snap_scale(dpi / 96.0) if dpi >= 135 else 1.0
        if ' primary ' in line:
            return sc
        if best is None:
            best = sc
    return best


def detect_auto_scale():
    """返回推荐的自动缩放倍率与来源说明：(scale, source)。非 Linux 默认返回 (1.0, 'system')。"""
    if not sys.platform.startswith('linux'):
        return 1.0, 'system'

    # 若合成器 / GTK 已经开启了全局整数或分数显示缩放，避免叠加导致双倍放大
    try:
        if float(os.environ.get('GDK_SCALE') or '1') > 1.05:
            return 1.0, 'gdk'
    except ValueError:
        pass

    mon_scale, pref_scale = _mutter_state()
    if mon_scale is not None and mon_scale > 1.05:
        return 1.0, 'compositor'

    # 1. GNOME 字体缩放（如 1.25 / 1.5）
    text_sc = _gnome_text_scale()
    if text_sc is not None and text_sc > 1.05:
        return round(min(2.5, text_sc), 2), 'gnome-text'

    # 2. X11 / KDE Xft.dpi
    xft_sc = _xft_dpi_scale()
    if xft_sc is not None and xft_sc > 1.05:
        return _snap_scale(xft_sc), 'xft-dpi'

    # 3. 主屏推荐缩放 / 物理 DPI 兜底
    if pref_scale is not None and pref_scale > 1.05:
        return _snap_scale(pref_scale), 'monitor-dpi'
    xr_sc = _xrandr_dpi_scale()
    if xr_sc is not None and xr_sc > 1.05:
        return xr_sc, 'xrandr-dpi'

    return 1.0, 'default'


def configure(ui_scale=0):
    """在创建 QApplication 之前调用：配置 Qt6 小数缩放和合适的 QT_SCALE_FACTOR。

    ui_scale: 0 = 自动检测；>0 = 手动百分比（如 100 / 125 / 150 / 175 / 200）。
    如果用户自己在外部终端设置了 QT_SCALE_FACTOR / QT_SCREEN_SCALE_FACTORS，优先尊重外部环境变量。
    """
    global _EFFECTIVE_SCALE, _AUTO_SCALE, _SCALE_SOURCE
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)

    # 外部环境变量优先（排除本程序重启前自己写入的 _MANAGED_ENV）
    cur_env = os.environ.get('QT_SCALE_FACTOR')
    managed = os.environ.get(_MANAGED_ENV)
    external_env = bool(os.environ.get('QT_SCREEN_SCALE_FACTORS')) or (bool(cur_env) and cur_env != managed)
    if external_env:
        try:
            _EFFECTIVE_SCALE = float(cur_env) if cur_env else 1.0
        except ValueError:
            _EFFECTIVE_SCALE = 1.0
        _AUTO_SCALE = _EFFECTIVE_SCALE
        _SCALE_SOURCE = 'env'
        return _EFFECTIVE_SCALE

    auto_val, src = detect_auto_scale()
    _AUTO_SCALE = auto_val

    if ui_scale and 75 <= int(ui_scale) <= 250:
        target = round(int(ui_scale) / 100.0, 2)
        _SCALE_SOURCE = 'manual'
    else:
        target = auto_val
        _SCALE_SOURCE = src

    _EFFECTIVE_SCALE = target
    if abs(target - 1.0) >= 0.02:
        val_str = f'{target:.2f}'.rstrip('0').rstrip('.')
        os.environ['QT_SCALE_FACTOR'] = val_str
        os.environ[_MANAGED_ENV] = val_str
    else:
        if cur_env and cur_env == managed:
            os.environ.pop('QT_SCALE_FACTOR', None)
        os.environ.pop(_MANAGED_ENV, None)
    return _EFFECTIVE_SCALE


def auto_scale_percent():
    return round(_AUTO_SCALE * 100)


def effective_scale_percent():
    return round(_EFFECTIVE_SCALE * 100)


def scale_source():
    return _SCALE_SOURCE


def _clamp_to_rect(win, avail: QRect):
    """保证窗口大小和位置在 avail 范围内，避免切屏或换缩放后窗口超出屏幕。"""
    max_w = max(640, avail.width())
    max_h = max(480, avail.height())
    w = min(max(win.width(), win.minimumWidth()), max_w)
    h = min(max(win.height(), win.minimumHeight()), max_h)
    if w != win.width() or h != win.height():
        win.resize(w, h)
    g = win.frameGeometry()
    # 至少保留标题栏和主要区域在屏幕可见范围内
    if not avail.intersects(g) or g.top() < avail.top() or g.left() < avail.left() or g.right() > avail.right() + 40 or g.bottom() > avail.bottom() + 40:
        x = max(avail.left(), min(avail.right() - w + 1, avail.center().x() - w // 2))
        y = max(avail.top(), min(avail.bottom() - h + 1, avail.center().y() - h // 2))
        win.move(x, y)


def fit_window(win, saved_geometry=''):
    """根据当前屏幕可用逻辑分辨率设置最小尺寸与初始/恢复几何位置。"""
    screen = QGuiApplication.primaryScreen()
    avail = screen.availableGeometry() if screen else QRect(0, 0, 1280, 860)

    # 动态最小尺寸：避免小屏或高缩放下窗口撑出屏幕
    min_w = min(980, max(640, avail.width() - 40))
    min_h = min(640, max(480, avail.height() - 40))
    win.setMinimumSize(min_w, min_h)

    if saved_geometry:
        win.restoreGeometry(QByteArray.fromBase64(saved_geometry.encode()))
        cur_screen = win.screen() or screen
        cur_avail = cur_screen.availableGeometry() if cur_screen else avail
        _clamp_to_rect(win, cur_avail)
        return

    # 首次启动：按逻辑屏幕比例计算舒适尺寸（1080p ~1305x842，2.5K@1.5x ~1160x832，4K@1.5x ~1520x1000）
    w = min(1520, max(min_w, int(avail.width() * 0.68)))
    h = min(1000, max(min_h, int(avail.height() * 0.78)))
    w = min(w, int(avail.width() * 0.92))
    h = min(h, int(avail.height() * 0.92))
    win.resize(w, h)
    win.move(avail.center() - win.rect().center())
