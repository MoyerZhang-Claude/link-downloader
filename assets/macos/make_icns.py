"""生成 macOS 的 App 图标（app/icon.icns）。

样式照 Apple 的 App 图标网格：象牙白圆角块（squircle，四周留白约 10%），中间是软件标志「星芒落点」，
下面一点淡淡的投影；系统会把图标放进 Dock / 启动台时自动摆正。Windows 的 app/icon.ico 不变。

    .venv/bin/python assets/macos/make_icns.py
"""
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from PySide6.QtCore import QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QGuiApplication, QImage, QLinearGradient, QPainter, QPainterPath  # noqa: E402

from app.ui import spark_paths  # noqa: E402

IVORY_TOP, IVORY_BOTTOM = QColor('#fbfaf6'), QColor('#efebdf')
BRAND = QColor('#d97757')
OUT = os.path.join(ROOT, 'app', 'icon.icns')


def squircle(x, y, size, n=5.0, steps=180):
    """超椭圆 |2x/s|ⁿ + |2y/s|ⁿ = 1（n≈5，Apple 图标圆角块的样子）。x,y 是左上角。"""
    p = QPainterPath()
    cx, cy, half = x + size / 2, y + size / 2, size / 2
    for i in range(steps + 1):
        a = 2 * math.pi * i / steps
        cos, sin = math.cos(a), math.sin(a)
        px = half * math.copysign(abs(cos) ** (2 / n), cos)
        py = half * math.copysign(abs(sin) ** (2 / n), sin)
        p.moveTo(cx + px, cy + py) if i == 0 else p.lineTo(cx + px, cy + py)
    p.closeSubpath()
    return p


def render(size):
    S = size
    ss = 4 if S <= 256 else 2                       # 超采样
    img = QImage(S * ss, S * ss, QImage.Format_ARGB32_Premultiplied)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    p.scale(ss, ss)
    pad, body = S * 0.095, S * 0.81                # Apple 网格：1024 里方块 824
    shadow = S >= 64
    if shadow:
        for i in range(8, 0, -1):
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, max(0, int(14 * (9 - i) / 8 * 0.6))))
            p.drawPath(squircle(pad - i * 0.4, pad + i * 0.9, body + i * 0.8))
    grad = QLinearGradient(0, pad, 0, pad + body)
    grad.setColorAt(0, IVORY_TOP)
    grad.setColorAt(1, IVORY_BOTTOM)
    p.setPen(Qt.NoPen)
    p.setBrush(grad)
    p.drawPath(squircle(pad, pad, body, n=4.6 if S >= 64 else 3.2))
    p.setBrush(Qt.NoBrush)
    p.setPen(QColor(0, 0, 0, 20))
    p.drawPath(squircle(pad + 0.5, pad + 0.5, body - 1.0, n=4.6 if S >= 64 else 3.2))
    # 标志：和界面里一样用 spark_paths（整体是 0.80 宽的方框，在这里放成方块宽的 62%）
    W = body * 0.62
    T = W / 0.80
    p.translate(pad + (body - W) / 2 - 0.01 * body, pad + (body - W) / 2 + 0.005 * body)
    p.setPen(Qt.NoPen)
    p.setBrush(BRAND)
    for path in spark_paths(T):
        p.drawPath(path)
    p.end()
    return img.scaled(S, S, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)


def main():
    QGuiApplication.instance() or QGuiApplication(sys.argv)
    folders = os.path.join(ROOT, 'assets', 'macos', 'iconset')
    os.makedirs(folders, exist_ok=True)
    from PIL import Image
    master = render(1024)
    tmp = os.path.join(folders, '_master.png')
    master.save(tmp)
    Image.open(tmp).save(OUT, format='ICNS')
    for s in (16, 32, 64, 128, 256, 512):
        render(s).save(os.path.join(folders, f'icon_{s}x{s}.png'))
    render(1024).save(os.path.join(folders, 'icon_512x512@2x.png'))
    print('wrote', OUT, os.path.getsize(OUT))


if __name__ == '__main__':
    main()
