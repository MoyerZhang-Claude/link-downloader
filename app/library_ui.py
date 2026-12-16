"""「已下载的视频」：大封面网格（和列表可以切换）、「详细信息」窗口（电脑版）。"""
import glob
import hashlib
import html
import json
import os
import re
import subprocess
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QEasingCurve, QObject, QPoint, QPointF, QRectF, Qt, QUrl, QVariantAnimation, Signal
from PySide6.QtGui import (
    QColor, QDesktopServices, QGuiApplication, QImage, QKeySequence, QPainter, QPainterPath, QPen, QPixmap,
    QPolygonF, QTextLayout, QTextOption,
)
from PySide6.QtWidgets import QGridLayout, QLabel, QSizePolicy, QWidget

from . import details, icons, ui
from .config import DATA, ffmpeg_dir
from .theme import c
from .widgets import compose_thumb

_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
_IMAGES = ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif', '.bmp')


def probe(path):
    """从文件里读分辨率、编码、时长……（details.rows 的 media）。图文文件夹、读不出来的返回空的。"""
    ff = os.path.join(ffmpeg_dir() or '', 'ffprobe.exe')
    if not os.path.isfile(path or '') or not os.path.isfile(ff) or os.path.splitext(path)[1].lower() in _IMAGES[:4]:
        return {}
    try:
        got = json.loads(subprocess.run([ff, '-v', 'error', '-show_entries',
                                         'stream=codec_type,codec_name,width,height,avg_frame_rate,color_transfer:'
                                         'stream_disposition=attached_pic:stream_side_data=side_data_type:format=duration,bit_rate',
                                         '-of', 'json', path], capture_output=True, timeout=30, creationflags=_NO_WINDOW).stdout or b'{}')
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    num = lambda v: float(v) if str(v).replace('.', '', 1).isdigit() else 0        # noqa: E731
    fmt = got.get('format') or {}
    out = {'dur': num(fmt.get('duration')), 'rate': num(fmt.get('bit_rate')), 'ac': ''}
    for s in got.get('streams') or []:
        if s.get('codec_type') == 'audio' and not out['ac']:
            out['ac'] = s.get('codec_name') or ''
        elif s.get('codec_type') == 'video' and 'vc' not in out and not (s.get('disposition') or {}).get('attached_pic'):
            a, _, b = (s.get('avg_frame_rate') or '').partition('/')
            out.update(vc=s.get('codec_name') or '', w=s.get('width'), h=s.get('height'), fps=num(a) / num(b) if num(b) else 0)
            if any('DOVI' in (d.get('side_data_type') or '') for d in s.get('side_data_list') or []):
                out['hdr'] = 'DV'
            elif s.get('color_transfer') in ('smpte2084', 'arib-std-b67'):
                out['hdr'] = 'HDR10' if s['color_transfer'] == 'smpte2084' else 'HLG'
    return out


# ---------------------------------------------------------------- 封面
COVER_W, COVER_H = 560, 315
CACHE = os.path.join(DATA, 'cache', 'library')
MAX_FILES = 3000            # 一张 30～60 KB
_KEEP = 60                  # 内存里留几张（一屏十几张）：滚出去很远的丢掉，要时再从磁盘读


class LibraryCovers(QObject):
    """大封面：先用解析时下载过的封面原图，没有就从视频文件里取（嵌在里面的封面，再没有就截一帧），文件也不在了才去下载。
    做好的存在数据目录的 cache\\library，下次直接用。卡片画到屏幕上时才来要，没做好先返回 None，做好了发 ready。"""
    ready = Signal(str)
    _made = Signal(str, object)

    def __init__(self, thumbs, parent=None):
        super().__init__(parent)
        self.thumbs = thumbs                    # 解析卡片用的 ThumbLoader：封面原图的缓存、下载封面都用它的
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='library')
        self.pixmaps = OrderedDict()
        self.missing = set()
        self._pending = set()
        self._made.connect(self._on_made)
        self.pool.submit(self._trim)

    @staticmethod
    def key(rec):
        fp = rec.get('filepath') or ''
        if fp:
            return hashlib.sha1(f'{fp}|{rec.get("size")}'.encode('utf-8', 'replace')).hexdigest()
        return hashlib.sha1(f'parse|{rec.get("pkey") or rec.get("url") or rec.get("id")}'.encode('utf-8', 'replace')).hexdigest()

    def get(self, rec, meta):
        key = self.key(rec)
        pm = self.pixmaps.get(key)
        if pm is not None:
            self.pixmaps.move_to_end(key)
        elif key not in self._pending and key not in self.missing:
            self._pending.add(key)
            self.pool.submit(self._work, key, dict(rec), dict(meta or {}))
        return pm

    def _work(self, key, rec, meta):
        img = None
        try:
            path = os.path.join(CACHE, key + '.jpg')
            img = QImage(path) if os.path.isfile(path) else None
            if img is None or img.isNull():
                raw = self._find(rec, meta)
                img = compose_thumb(raw, COVER_W, COVER_H) if raw is not None and not raw.isNull() else None
                if img is not None:
                    os.makedirs(CACHE, exist_ok=True)
                    img.convertToFormat(QImage.Format_RGB32).save(path + '.tmp', 'JPG', 88)
                    os.replace(path + '.tmp', path)
        except Exception:  # noqa: BLE001 - 没有封面就显示图标
            pass
        self._made.emit(key, img)

    def _find(self, rec, meta):
        url, path = meta.get('thumb') or '', rec.get('filepath') or ''
        data = self.thumbs.raw_data(url) if url else None
        if data:
            return QImage.fromData(data)
        if os.path.isdir(path):                 # 图文：第一张图
            path = next((p for p in sorted(glob.glob(os.path.join(glob.escape(path), '*'))) if p.lower().endswith(_IMAGES)), '')
        if path.lower().endswith(_IMAGES):
            img = QImage(path)
            if not img.isNull():
                return img
        if os.path.isfile(path):
            img = self._from_video(path, meta)
            if img is not None:
                return img
        return QImage.fromData(self.thumbs._download(url, rec.get('url') or '')) if url else None

    @staticmethod
    def _from_video(path, meta):
        ff = os.path.join(ffmpeg_dir() or '', 'ffmpeg.exe')
        if not os.path.isfile(ff):
            return None
        at = min(10.0, (meta.get('dur') or 0) * 0.1)
        for args in (['-i', path, '-map', '0:v', '-map', '-0:V', '-frames:v', '1'],         # 嵌在里面的封面
                     ['-ss', f'{at:.1f}', '-i', path, '-map', '0:V:0', '-frames:v', '1', '-vf', 'scale=-2:720'],
                     ['-i', path, '-map', '0:V:0', '-frames:v', '1', '-vf', 'scale=-2:720']):
            try:
                out = subprocess.run([ff, '-nostdin', '-v', 'error', *args, '-f', 'image2pipe', '-c:v', 'mjpeg', '-q:v', '3',
                                      '-strict', 'unofficial', '-'], capture_output=True, timeout=30, creationflags=_NO_WINDOW).stdout
            except (OSError, subprocess.SubprocessError):
                return None
            img = QImage.fromData(out) if out else QImage()
            if not img.isNull():
                return img
        return None

    def _on_made(self, key, img):
        self._pending.discard(key)
        if img is None:
            self.missing.add(key)
        else:
            self.pixmaps[key] = QPixmap.fromImage(img)
            while len(self.pixmaps) > _KEEP:
                self.pixmaps.popitem(last=False)
        self.ready.emit(key)

    @staticmethod
    def _trim():
        try:
            files = sorted(((e.stat().st_mtime, e.path) for e in os.scandir(CACHE) if e.is_file()), reverse=True)
            for _, p in files[MAX_FILES:]:
                os.remove(p)
        except OSError:
            pass


# ---------------------------------------------------------------- 列表缩略图 & 大封面网格
class RowCover(QWidget):
    """列表模式下的紧凑封面缩略图（16:9 圆角），与大封面网格共用 LibraryCovers 缓存。"""

    def __init__(self, covers, rec, meta=None, exists=True, parent=None):
        super().__init__(parent)
        self.covers, self.rec, self.meta, self.exists = covers, rec, meta or {}, exists
        self.key = covers.key(rec)
        self.setFixedSize(84, 48)
        covers.ready.connect(self._on_ready)

    def _on_ready(self, key):
        if key == self.key:
            self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect())
        ri = r.adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(ri, 7, 7)
        p.save()
        p.setClipPath(path)
        pm = self.covers.get(self.rec, self.meta)
        if pm is not None:
            p.drawPixmap(r.toRect(), pm)
        else:
            p.fillRect(r, c('subtle'))
            icons.paint(p, 'film', QRectF(r.center().x() - 9, r.center().y() - 9, 18, 18), c('text4'))
        if not self.exists:
            p.fillRect(r, QColor(0, 0, 0, 90))
        p.restore()
        p.setPen(QPen(c('border'), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(ri, 7, 7)


class VideoCard(QWidget):
    """海报卡片（同时支持已下载视频与历史解析记录）：
    16:9 圆角大封面、右下角时长/数量角标、悬停时中心白色播放按钮 + 右上打开目录 + 左上更多菜单、
    下方两行加粗标题与一行元信息。"""
    TITLE_PX, META_PX = 14, 12
    COVER_RAD = 12

    def __init__(self, win, covers, rec, meta, bits, parent=None, is_parse=False):
        super().__init__(parent)
        self.win, self.covers, self.rec, self.meta = win, covers, rec, meta or {}
        self.is_parse = bool(is_parse)
        self.exists = bool(rec.get('exists', not self.is_parse))
        self.bits = ' · '.join(b for b in bits if b)
        self.key = covers.key(rec)
        self._hover = 0.0
        self._hot = ''                  # '' / 'play' / 'folder' / 'more'
        self._ha = QVariantAnimation(self)
        self._ha.setDuration(130)
        self._ha.setEasingCurve(QEasingCurve.OutCubic)
        self._ha.valueChanged.connect(self._on_hover_val)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_Hover)
        title = rec.get('title') or rec.get('url') or ''
        self.title = ' '.join(title.split())
        if self.is_parse:
            tip = f'{title}\n{rec.get("url") or ""}\n点击重新解析，右键更多操作'
        else:
            tip = f'{title}\n{rec.get("filepath") or ""}' + ('' if self.exists else '\n（文件已被移动或删除）')
        self.setToolTip(tip)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._open_menu_at)

    def _on_hover_val(self, v):
        self._hover = float(v)
        self.update()

    def _animate_hover(self, target):
        if self._ha.state() == QVariantAnimation.Running and self._ha.endValue() == target:
            return
        self._ha.stop()
        self._ha.setDuration(120 if target > 0.5 else 150)
        self._ha.setStartValue(self._hover)
        self._ha.setEndValue(float(target))
        self._ha.start()

    def _open_menu_at(self, pos):
        gp = self.mapToGlobal(pos)
        if self.is_parse:
            self.win._parse_menu(self.rec, gp)
        else:
            self.win._item_menu(self.rec, gp)

    def cover_rect(self):
        return QRectF(0, 0, self.width(), round(self.width() * 9 / 16))

    def _more_rect(self):
        r = self.cover_rect()
        return QRectF(r.left() + 10, r.top() + 10, 30, 30)

    def _folder_rect(self):
        r = self.cover_rect()
        return QRectF(r.right() - 40, r.top() + 10, 30, 30)

    def _play_rect(self):
        r = self.cover_rect()
        sz = 50.0
        return QRectF(r.center().x() - sz / 2, r.center().y() - sz / 2, sz, sz)

    def _has_local_file(self):
        fp = self.rec.get('filepath') or ''
        return bool(fp) and self.exists and os.path.exists(fp)

    @classmethod
    def height_for(cls, w):
        line = ui.px_metrics(cls.TITLE_PX, 600).lineSpacing()
        return round(w * 9 / 16) + 10 + 2 * line + 4 + ui.px_metrics(cls.META_PX).lineSpacing() + 2

    def enterEvent(self, e):
        self._animate_hover(1.0)
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hot = ''
        self._animate_hover(0.0)
        self.unsetCursor()
        super().leaveEvent(e)

    def _hit(self, pos):
        if not self.cover_rect().contains(pos):
            return ''
        if self._more_rect().contains(pos):
            return 'more'
        if self._folder_rect().contains(pos) and (self._has_local_file() or self.is_parse):
            return 'folder'
        if self.is_parse or self.exists:
            return 'play'
        return ''

    def mouseMoveEvent(self, e):
        hot = self._hit(e.position())
        if hot != self._hot:
            self._hot = hot
            self.update()
        self.setCursor(Qt.PointingHandCursor if hot else Qt.ArrowCursor)

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        hit = self._hit(e.position())
        if hit == 'more':
            mr = self._more_rect()
            self._open_menu_at(QPoint(int(mr.left()), int(mr.bottom() + 4)))
            return
        if hit == 'folder':
            if self._has_local_file():
                from .gui import reveal_in_explorer
                reveal_in_explorer(self.rec['filepath'])
            elif self.is_parse and self.rec.get('url'):
                QGuiApplication.clipboard().setText(self.rec['url'])
                self.win.notify('已复制原链接', 'ok')
            return
        if hit == 'play':
            if self.is_parse:
                self.win._reparse_record(self.rec)
            elif self.exists and os.path.exists(self.rec['filepath']):
                os.startfile(self.rec['filepath'])
            else:
                self.win.notify('文件已不在原来的位置（被移动或删除了），可以右键「重新解析」再下一次', 'error')

    def _placeholder_icon(self):
        if self.rec.get('kind') == 'pan':
            return 'folder'
        return 'film'

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        r = self.cover_rect()
        ri = r.adjusted(0.5, 0.5, -0.5, -0.5)
        rad = self.COVER_RAD
        path = QPainterPath()
        path.addRoundedRect(ri, rad, rad)
        p.save()
        p.setClipPath(path)
        pm = self.covers.get(self.rec, self.meta)
        if pm is not None:
            p.drawPixmap(r.toRect(), pm)
        else:
            p.fillRect(r, c('subtle'))
            if self.is_parse or self.exists:
                icons.paint(p, self._placeholder_icon(),
                            QRectF(r.center().x() - 15, r.center().y() - 15, 30, 30), c('text4'))
        ht = self._hover
        if not self.is_parse and not self.exists:
            p.fillRect(r, QColor(0, 0, 0, 125))
            p.setPen(QColor(255, 255, 255, 235))
            p.setFont(ui.px_font(13))
            p.drawText(r, int(Qt.AlignCenter), '文件已不在原位置')
        elif ht > 0.01:
            p.fillRect(r, QColor(0, 0, 0, round(86 * ht)))
            # 中心白色圆形主操作按钮（已下载视频画实心播放三角，纯解析记录画重新解析图标）
            pr = self._play_rect()
            scale = (0.88 + 0.12 * ht) * (1.06 if self._hot == 'play' else 1.0)
            p.save()
            p.translate(pr.center())
            p.scale(scale, scale)
            p.translate(-pr.center())
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, round(242 * ht)))
            p.drawEllipse(pr)
            if self.is_parse:
                icons.paint(p, 'refresh', pr.adjusted(14, 14, -14, -14), QColor(24, 24, 24, round(235 * ht)), 2.0)
            else:
                cx, cy = pr.center().x() + 1.5, pr.center().y()
                tri = QPolygonF([QPointF(cx - 6.5, cy - 8.5), QPointF(cx - 6.5, cy + 8.5), QPointF(cx + 8.5, cy)])
                p.setBrush(QColor(24, 24, 24, round(240 * ht)))
                p.drawPolygon(tri)
            p.restore()
        # 左上圆形菜单按钮（悬停显现）与右上文件夹/复制快捷按钮（悬停显现）
        if ht > 0.01:
            mr = self._more_rect()
            p.setBrush(QColor(18, 18, 18, round((175 if self._hot == 'more' else 115) * ht)))
            p.setPen(QPen(QColor(255, 255, 255, round(220 * ht)), 1.4))
            p.drawEllipse(mr.adjusted(0.7, 0.7, -0.7, -0.7))
            icons.paint(p, 'more', mr.adjusted(7, 7, -7, -7), QColor(255, 255, 255, round(235 * ht)), 1.7)
            if self._has_local_file() or self.is_parse:
                fr = self._folder_rect()
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(18, 18, 18, round((195 if self._hot == 'folder' else 150) * ht)))
                p.drawRoundedRect(fr, 8, 8)
                ic = 'folder' if self._has_local_file() else 'copy'
                icons.paint(p, ic, fr.adjusted(7, 7, -7, -7), QColor(255, 255, 255, round(240 * ht)), 1.7)
        # 右下角时长 / 数量角标
        n, dur = self.rec.get('count') or 0, self.meta.get('dur') or 0
        if self.rec.get('kind') == 'pan' and n:
            badge = f'{n} 个文件'
        else:
            badge = f'{n} 张' if n else details.length(dur) if dur else ''
        if badge:
            p.setFont(ui.px_font(12, 600))
            bw = p.fontMetrics().horizontalAdvance(badge) + 12
            box = QRectF(r.right() - bw - 8, r.bottom() - 28, bw, 20)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 195))
            p.drawRoundedRect(box, 6, 6)
            p.setPen(QColor(255, 255, 255))
            p.drawText(box, int(Qt.AlignCenter), badge)
        p.restore()
        p.setPen(QPen(c('border'), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), rad, rad)
        # 标题最多两行（加粗），放不下的在第二行末尾省略
        font = ui.px_font(self.TITLE_PX, 600)
        fm = ui.px_metrics(self.TITLE_PX, 600)
        p.setFont(font)
        p.setPen(c('text' if (self.is_parse or self.exists) else 'text3'))
        y, text, w = r.bottom() + 10, self.title, self.width()
        lay = QTextLayout(text, font)
        opt = QTextOption()
        opt.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        lay.setTextOption(opt)
        lay.beginLayout()
        line = lay.createLine()
        line.setLineWidth(w)
        cut = line.textStart() + line.textLength()
        lay.endLayout()
        p.drawText(QRectF(0, y, w, fm.lineSpacing()), int(Qt.AlignLeft | Qt.AlignVCenter), text[:cut].rstrip())
        rest = text[cut:].strip()
        y += fm.lineSpacing()
        if rest:
            p.drawText(QRectF(0, y, w, fm.lineSpacing()), int(Qt.AlignLeft | Qt.AlignVCenter), fm.elidedText(rest, Qt.ElideRight, w))
            y += fm.lineSpacing()
        ms = ui.px_metrics(self.META_PX)
        p.setFont(ui.px_font(self.META_PX))
        p.setPen(c('text3'))
        p.drawText(QRectF(0, y + 4, w, ms.lineSpacing()), int(Qt.AlignLeft | Qt.AlignVCenter),
                   ms.elidedText(self.bits, Qt.ElideRight, int(w)))


class VideoGrid(QWidget):
    """按宽度自动排成几列的海报网格。"""
    GAP_X, GAP_Y, MIN_W = 20, 24, 240

    def __init__(self, covers, cards):
        super().__init__()
        self.cards = cards
        self.covers = covers
        for card in cards:
            card.setParent(self)
            card.show()
        self._by_key = {}
        for card in cards:
            self._by_key.setdefault(card.key, []).append(card)
        covers.ready.connect(self._ready)
        pol = QSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        pol.setHeightForWidth(True)
        self.setSizePolicy(pol)

    def _ready(self, key):
        for card in self._by_key.get(key, ()):
            card.update()

    def _plan(self, width):
        cols = max(2, (width + self.GAP_X) // (self.MIN_W + self.GAP_X))
        w = (width - self.GAP_X * (cols - 1)) // cols
        return cols, w, VideoCard.height_for(w)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        cols, _w, h = self._plan(width)
        n = (len(self.cards) + cols - 1) // cols
        return 10 + n * h + max(0, n - 1) * self.GAP_Y

    def resizeEvent(self, e):
        cols, w, h = self._plan(self.width())
        for i, card in enumerate(self.cards):
            card.setGeometry((i % cols) * (w + self.GAP_X), 10 + (i // cols) * (h + self.GAP_Y), w, h)
        self.setFixedHeight(self.heightForWidth(self.width()))


# ---------------------------------------------------------------- 详细信息
class DetailsDialog(ui.Dialog):
    """一条下载记录的详细信息：下载时记下来的 + 从文件里读出来的。文字都能选中复制。"""

    def __init__(self, win, rec, meta):
        super().__init__(win.central, rec.get('title') or rec.get('url') or '', width=640)
        from .gui import clear_widget, reveal_in_explorer, scroll_area
        self.win, self.rec, self.meta = win, rec, meta
        self.title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box = clear_widget()
        self.grid = QGridLayout(box)
        self.grid.setContentsMargins(0, 2, 8, 4)
        self.grid.setHorizontalSpacing(16)
        self.grid.setVerticalSpacing(9)
        self.grid.setColumnStretch(1, 1)
        self.area = scroll_area(box)
        self.body.addSpacing(4)
        self.body.addWidget(self.area)
        self.copied = self.add_button('复制全部', kind='link', left=True)
        self.copied.clicked.disconnect()
        self.copied.clicked.connect(self._copy)
        path = rec.get('filepath') or ''
        if os.path.exists(path):
            b = self.add_button('打开所在文件夹')
            b.clicked.disconnect()
            b.clicked.connect(lambda: reveal_in_explorer(path))
        self.add_button('关闭', None, 'primary')
        self.fill({})
        win._bg(lambda: probe(path), self._probed, '读取视频信息')

    def _probed(self, media):
        if media and self.isVisible():
            self.fill(media)

    def fill(self, media):
        while self.grid.count():
            w = self.grid.takeAt(0).widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self.items = details.rows(self.rec, self.meta, media)
        for i, (name, value, kind) in enumerate(self.items):
            a = QLabel(name)
            a.setObjectName('meta')
            a.setContentsMargins(0, 2, 0, 0)        # 字比右边的小，往下一点才齐
            self.grid.addWidget(a, i, 0, Qt.AlignTop)
            b = _Value(value, kind == 'url')
            b.setObjectName('rowLabel' if kind != 'long' else 'dialogText')
            self.grid.addWidget(b, i, 1)
            a.show()                # 窗口已经开着时后加的控件默认是藏着的，下面算高度会当它不存在
            b.show()
        if not self.meta:
            tip = QLabel('这条是旧版本下载的：那时没有记发布时间、简介这些，只有文件本身的信息。')
            tip.setObjectName('meta')
            tip.setWordWrap(True)
            self.grid.addWidget(tip, len(self.items), 0, 1, 2)
            tip.show()
        width = min(self.pref[0], self.win.central.width() - 48) - 52 - 14         # 面板宽 - 左右边距 - 滚动条
        want = self.grid.totalHeightForWidth(width) if self.grid.hasHeightForWidth() else self.grid.sizeHint().height()
        self.area.setFixedHeight(min(want + 6, max(200, self.win.central.height() - 230)))
        if self.isVisible():
            self.panel.layout().activate()          # 高度刚改过：里面那层布局还记着旧的，先让它重算
            self._layout()

    def _copy(self):
        QGuiApplication.clipboard().setText(details.as_text(self.rec.get('title') or '', self.items))
        self.copied.setText('已复制')


class _Value(QLabel):
    """详细信息里的一项内容。没有空格的长链接、长路径 QLabel 不会换行，右边会被切掉：显示时在分隔符后面、很长的一串中间
    放上零宽空格，复制时再去掉（不去掉的话，粘贴出来的路径、网址看着一样却打不开）。"""

    def __init__(self, text, link=False):
        shown = re.sub(r'([\\/?&=%_]|(?:(?![\\/?&=%_])[!-~]){24})', '\\1\u200b', text)
        super().__init__(f'<a href="{html.escape(text)}" style="color:{c("accent").name()}">{html.escape(shown)}</a>' if link else shown)
        self.value, self.link = text, link
        self.setTextFormat(Qt.RichText if link else Qt.PlainText)
        self.setTextInteractionFlags(Qt.TextBrowserInteraction if link else Qt.TextSelectableByMouse)
        self.setWordWrap(True)
        self.setMinimumWidth(10)
        self.linkActivated.connect(lambda url: QDesktopServices.openUrl(QUrl(url)))

    def _copy(self, all_=False):
        QGuiApplication.clipboard().setText(self.value if all_ else self.selectedText().replace('\u200b', ''))

    def keyPressEvent(self, e):
        if e.matches(QKeySequence.Copy) and self.hasSelectedText():
            self._copy()
        else:
            super().keyPressEvent(e)

    def contextMenuEvent(self, e):
        m = ui.popup_menu(self)
        if self.hasSelectedText():
            m.addAction('复制选中的文字', self._copy)
        m.addAction('复制链接' if self.link else '复制', lambda: self._copy(True))
        m.exec(e.globalPos())


def show_details(win, rec):
    win._bg(lambda: win.history.details([rec['id']]).get(rec['id']) or {},
            lambda meta: DetailsDialog(win, rec, meta).exec(), '读取详细信息')
