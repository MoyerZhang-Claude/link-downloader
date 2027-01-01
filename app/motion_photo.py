"""把一张 JPEG 和一段 MP4 合成「动态照片」：一个文件，相册里平时就是照片，长按会动。手机版保存实况图用。

做法（谷歌的 Motion Photo 1.0 规范）：视频原样接在 JPEG 后面，JPEG 的 XMP 里写明「后面有一段多长的视频」。
画面、声音都不重新编码，不认识这种格式的地方看到的是普通照片。

各家相册认的标记不一样，而且**不能全写上**：一加的相册看到小米的老标记就不当它是实况（真机试过），所以按手机品牌写（style）：
- 谷歌规范（别的品牌都用这个）：GCamera:MotionPhoto + Container 目录，文件名以 MP.jpg 结尾；
- 一加、OPPO、realme：再加 OpCamera 那几项、视频 moov 里的 lpex 盒子、EXIF 备注「Oplus_8388608」和 MPF 段；
- 小米、红米：再加老版规范的 GCamera:MicroVideo 和 EXIF 里的 0x8897 = 1；
- vivo、iQOO：再加 VCamera 三项、EXIF 备注和 MP4 末尾的 vivoMediaExtInfo 盒子（见 #103 的单文件样本）；
- 华为、荣耀：视频后面再接 60 字节的标记（版本、播放位置、LIVE_ + 长度）。
各厂商的写法没有公开文档，来自开源项目对真机文件的整理（见开发交接/踩坑/安卓-合并片段动图.md 的 AND-29）。在真机上确认过：一加（ColorOS 17）、小米（安卓 15，五种写法都认）。"""
import json
import os
import struct
import tempfile
from contextlib import contextmanager, suppress

SUFFIX = '.MP.jpg'          # 谷歌规范要求文件名以 MP.jpg 结尾
_LPEX_LIMIT = 32 << 20      # OPPO 的 lpex 需要复制视频并改写目录。大文件按通用规范写，保留 OPPO 照片标记。
_EXIF, _XMP, _MPF = b'Exif\0\0', b'http://ns.adobe.com/xap/1.0/\0', b'MPF\0'
_BRANDS = {'oneplus': 'oplus', 'oppo': 'oplus', 'realme': 'oplus', 'xiaomi': 'xiaomi', 'redmi': 'xiaomi', 'poco': 'xiaomi',
           'huawei': 'huawei', 'honor': 'huawei', 'vivo': 'vivo', 'iqoo': 'vivo'}


def style_for(brand):
    """手机品牌（系统的 Build.MANUFACTURER / BRAND）→ 用哪种写法"""
    return _BRANDS.get((brand or '').strip().lower(), 'google')


def _segments(jpg):
    """JPEG 开头的各段 → ([(标记, 内容)], 剩下的部分从哪开始)。剩下的 = 量化表、图像数据这些，原样留着。"""
    if jpg[:2] != b'\xff\xd8':
        raise ValueError('不是 JPEG 图片')
    out, i = [], 2
    while i + 4 <= len(jpg) and jpg[i] == 0xff:
        mark = jpg[i + 1]
        if mark == 0xff:                    # 填充字节
            i += 1
            continue
        if not (0xe0 <= mark <= 0xef or mark == 0xfe):      # 只管 APP0～APP15 和注释
            break
        size = struct.unpack('>H', jpg[i + 2:i + 4])[0]
        if size < 2 or i + 2 + size > len(jpg):
            break
        out.append((mark, jpg[i + 4:i + 2 + size]))
        i += 2 + size
    return out, i


def _segment(mark, body):
    if len(body) > 65533:
        raise ValueError('附加信息太长')
    return bytes((0xff, mark)) + struct.pack('>H', len(body) + 2) + body


def _orientation(exif):
    """原图 EXIF 里的旋转方向（没有就是 1 = 不转）。别的拍摄信息不带过来"""
    try:
        t = exif[6:]
        e = {b'II': '<', b'MM': '>'}[t[:2]]
        pos = struct.unpack(e + 'I', t[4:8])[0]
        for k in range(struct.unpack(e + 'H', t[pos:pos + 2])[0]):
            tag, _kind, _n, value = struct.unpack(e + 'HHIH', t[pos + 2 + 12 * k:pos + 12 + 12 * k])
            if tag == 0x0112:
                return value if 1 <= value <= 8 else 1
    except (KeyError, struct.error, IndexError):
        pass
    return 1


def _exif(orientation, style='google'):
    """旋转方向，加上厂商要的标记：小米 0x8897 = 1，一加 / OPPO 和 vivo 的备注。什么都不用写时返回空的"""
    note = b'ASCII\0\0\0Oplus_8388608' if style == 'oplus' else b''
    if style == 'vivo':
        # 只取 #103 样本中的多帧标记，不照搬拍摄时间、天气或机型。
        note = b'ASCII\0\0\0multi-frame: 1;\nispap:1;\nmodule: photo;'
    first = [(0x0112, 3, 1, orientation)] if orientation != 1 or style == 'vivo' else []
    sub_at = 8 + 2 + 12 * (len(first) + 1) + 4
    sub = [(0x8897, 1, 1, 1)] if style == 'xiaomi' else [(0x9286, 7, len(note), sub_at + 2 + 12 + 4)] if note else []
    if not first and not sub:
        return b''

    def ifd(entries):
        return struct.pack('<H', len(entries)) + b''.join(struct.pack('<HHII', *e) for e in entries) + b'\0' * 4
    return _EXIF + b'II*\0\x08\0\0\0' + (ifd(first + [(0x8769, 4, 1, sub_at)]) + ifd(sub) if sub else ifd(first)) + note


def _xmp(size, at_us, style='google'):
    cam = {'GCamera:MotionPhoto': 1, 'GCamera:MotionPhotoVersion': 1, 'GCamera:MotionPhotoPresentationTimestampUs': at_us}
    if style == 'oplus':
        cam.update({'OpCamera:MotionPhotoPrimaryPresentationTimestampUs': at_us, 'OpCamera:MotionPhotoOwner': 'oplus',
                    'OpCamera:OLivePhotoVersion': 2, 'OpCamera:MotionPhotoFeatureFlag': 1, 'OpCamera:VideoLength': size})
    elif style == 'xiaomi':
        cam.update({'GCamera:MicroVideo': 1, 'GCamera:MicroVideoVersion': 1, 'GCamera:MicroVideoOffset': size,
                    'GCamera:MicroVideoPresentationTimestampUs': at_us})
    elif style == 'vivo':
        cam.update({'xmlns:VCamera': 'http://ns.vivo.com/photos/1.0/camera/', 'VCamera:VMotionPhotoVersion': 1,
                    'VCamera:VMotionPhotoSource': 1, 'VCamera:VMediaKitVersion': '1.0.0.9'})
    op = 'xmlns:OpCamera="http://ns.oplus.com/photos/1.0/camera/" ' if style == 'oplus' else ''

    def item(mime, semantic, length):
        attrs = '' if length is None else f' Item:Length="{length}" Item:Padding="0"'
        return f'<rdf:li rdf:parseType="Resource"><Container:Item Item:Mime="{mime}" Item:Semantic="{semantic}"{attrs}/></rdf:li>'

    return _XMP + (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" xmlns:GCamera="http://ns.google.com/photos/1.0/camera/" ' + op +
        'xmlns:Container="http://ns.google.com/photos/1.0/container/" '
        'xmlns:Item="http://ns.google.com/photos/1.0/container/item/" '
        + ' '.join(f'{k}="{v}"' for k, v in cam.items()) +
        '><Container:Directory><rdf:Seq>' + item('image/jpeg', 'Primary', None if style == 'vivo' else 0)
        + item('video/mp4', 'MotionPhoto', size) +
        '</rdf:Seq></Container:Directory></rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>').encode()


def _vivo_footer(video, size):
    """#103 的单文件尾盒。只读顶层盒头，保留已有的 vivo 扩展，不改原视频。"""
    from .motion_video import _boxes as file_boxes

    start = 0
    for kind, payload, end in file_boxes(video, 0, size):
        if kind == b'uuid' and end - payload >= 16:
            video.seek(payload)
            if video.read(16) == b'vivoMediaExtInfo':
                return b''
        if end == size:
            video.seek(start)
            if video.read(4) == bytes(4):     # 长度 0 表示一直到文件末尾，追加的盒子会被当成它的内容
                return None
            break
        start = end
    else:
        return None                         # 盒头不完整，沿用通用写法

    # 单文件占位 ID、空 JSON 及固定尾标均来自问题附件 vivo-fixed.MP.jpg。
    record = b'motionphoto00010001000000000' + b'\xff' * 4 + bytes.fromhex('1b2a39485766758493a2b3')
    body = b'vivoMediaExtInfovivo{}' + struct.pack('>I', 2) + b'cameralbum!' + struct.pack('>I', len(record) + 4) + record
    return struct.pack('>I4s', len(body) + 8, b'uuid') + body


def _mpf(image_size):
    """「这个文件里有几张图」：一张，就是照片自己"""
    entries = struct.pack('>HHI4s', 0xb000, 7, 4, b'0100') + struct.pack('>HHII', 0xb001, 4, 1, 1) \
        + struct.pack('>HHII', 0xb002, 7, 16, 8 + 2 + 12 * 3 + 4)
    return _MPF + b'MM\0*\0\0\0\x08' + struct.pack('>H', 3) + entries + b'\0' * 4 + struct.pack('>IIII', 0x030000, image_size, 0, 0)


def _boxes(data, at, end):
    """MP4 的一层盒子：(名字, 盒子从哪开始, 内容从哪开始, 到哪结束)"""
    while at + 8 <= end:
        size, name = struct.unpack_from('>I4s', data, at)
        head = 8
        if size == 1 and at + 16 <= end:
            size, head = struct.unpack_from('>Q', data, at + 8)[0], 16
        elif size == 0:
            size = end - at
        if size < head or at + size > end:
            raise ValueError('MP4 的结构不对')
        yield name, at, at + head, at + size
        at += size


def _add_lpex(video, at_us):
    """一加 / OPPO（ColorOS 15 起）认的标记：在 MP4 的目录（moov）最后加一个 lpex 盒子，写着画面大小、照片是第几帧。"""
    moov = next((b for b in _boxes(video, 0, len(video)) if b[0] == b'moov'), None)
    if not moov or moov[2] - moov[1] != 8 or any(b[0] == b'moof' for b in _boxes(video, 0, len(video))):
        raise ValueError('没有目录，或者是分片的 MP4')
    out, end, tables, size, turn = bytearray(video), moov[3], [], (0, 0), 0

    def walk(a, b):
        nonlocal size, turn
        for name, _at, inner, stop in _boxes(video, a, b):
            if name in (b'trak', b'mdia', b'minf', b'stbl'):
                walk(inner, stop)
            elif name in (b'stco', b'co64'):
                tables.append((inner, '>I' if name == b'stco' else '>Q'))
            elif name == b'lpex':
                raise ValueError('已经有了')
            elif name == b'tkhd' and size == (0, 0):
                at = inner + (88 if video[inner] == 1 else 76)      # 宽、高（16.16 定点数）；前面 36 个字节是旋转矩阵
                w, h = struct.unpack_from('>II', video, at)
                size = (w >> 16, h >> 16)
                x, y = struct.unpack_from('>ii', video, at - 36)
                turn = {(0, 65536): 90, (-65536, 0): 180, (0, -65536): 270}.get((x, y), 0)
    walk(moov[2], end)
    info = {'coverFramePts': at_us, 'desc': 'OppoMotionVideoExt', 'frameInterpolationInfo': [at_us, at_us], 'matrixCount': 0,
            'photoCropFactor': 0.0, 'photoCropRect': [0, 0, 0, 0], 'photoEisCropFactor': [1.0, 1.0],
            'photoEisMatrix': [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0], 'subVideoScaleFactor': 1.0, 'version': 1,
            'videoOrientation': turn, 'videoSize': list(size)}
    body = b'LivePhotoExtension' + json.dumps(info, separators=(',', ':')).encode()
    box = struct.pack('>I4s', len(body) + 8, b'lpex') + body
    for at, kind in tables:                 # 目录后面的画面、声音往后挪了：表里记的位置跟着改
        step = struct.calcsize(kind)
        for k in range(struct.unpack_from('>I', video, at + 4)[0]):
            pos = struct.unpack_from(kind, video, at + 8 + step * k)[0]
            if pos >= end:
                struct.pack_into(kind, out, at + 8 + step * k, pos + len(box))
    struct.pack_into('>I', out, moov[1], end - moov[1] + len(box))
    out[end:end] = box
    return out


@contextmanager
def mp4_source(path, remux):
    """抖音实况原片可能是 MOV。只给动态照片换封装，单独保存的视频仍用原件。"""
    from .core.gallery import sniff_ext
    from .motion_video import has_video_track

    if path.lower().endswith('.mp4'):
        yield path
        return
    if not path.lower().endswith('.mov') or not remux:
        raise ValueError('视频格式不兼容')

    def check(file, ext):
        with open(file, 'rb') as f:
            if sniff_ext(f.read(16)) != ext or not has_video_track(f, os.fstat(f.fileno()).st_size):
                raise ValueError('实况视频不完整或格式不支持')

    check(path, 'mov')
    with tempfile.TemporaryDirectory(dir=os.path.dirname(path)) as folder:
        mp4 = os.path.join(folder, 'motion.mp4')
        if not remux(path, mp4):
            raise ValueError('实况视频无法换封装')
        check(mp4, 'mp4')
        yield mp4


def join(jpg_path, mp4_path, dest, at_us=0, style='google', stopped=None):
    """合成动态照片，写到 dest。at_us：照片是视频里的第几微秒（实况图的照片就是第一帧）。style：哪家相册认的写法（style_for）。
    图片不是 JPEG、视频不是 MP4 时抛 ValueError。"""
    with open(jpg_path, 'rb') as f:
        jpg = f.read()
    oplus = style == 'oplus'
    rewritten = None
    footer = b''
    with open(mp4_path, 'rb') as f:
        size = os.fstat(f.fileno()).st_size
        if f.read(8)[4:] != b'ftyp':
            raise ValueError('不是 MP4 视频')
        if oplus and size <= _LPEX_LIMIT:
            f.seek(0)
            try:
                rewritten = _add_lpex(f.read(size), at_us)
            except (ValueError, IndexError, RecursionError, struct.error):
                pass
        elif style == 'vivo':
            footer = _vivo_footer(f, size)
            if footer is None:
                style, footer = 'google', b''
    if rewritten is not None:
        size = len(rewritten)
    elif oplus:
        style = 'google'                    # 结构不寻常的视频：XMP 只按谷歌规范写，一加的相册也认
    if style == 'huawei':
        footer = b''.join(x.ljust(20).encode() for x in ('v3_f0', '0:0', f'LIVE_{size + 20}'))
    segs, rest = _segments(jpg)
    turn = next((_orientation(b) for m, b in segs if m == 0xe1 and b.startswith(_EXIF)), 1)
    keep = [(m, b) for m, b in segs if not (m == 0xe1 and b.startswith((_EXIF, _XMP[:-1])) or m == 0xe2 and b.startswith(_MPF))]
    head = [_segment(m, b) for m, b in keep if m == 0xe0]       # JFIF 要在最前面
    tail = [_segment(m, b) for m, b in keep if m != 0xe0]       # 颜色配置（ICC）这些留着
    meta = [_segment(0xe1, b) for b in (_exif(turn, 'oplus' if oplus else style), _xmp(size + len(footer), at_us, style)) if b]
    if oplus:
        total = 2 + sum(map(len, head + meta + tail)) + len(_segment(0xe2, _mpf(0))) + len(jpg) - rest
        meta.append(_segment(0xe2, _mpf(total)))
    # 图集中可能带很长的实况。顺序追加视频，不在内存里拼接照片和整段视频。
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(dest), suffix='.part', delete=False) as out:
            tmp = out.name
            out.write(b'\xff\xd8')
            out.writelines(head + meta + tail)
            out.write(memoryview(jpg)[rest:])
            if rewritten is not None:
                out.write(rewritten)
            else:
                with open(mp4_path, 'rb') as f:
                    remaining = size
                    while remaining:
                        if stopped and stopped():
                            raise InterruptedError('已取消')
                        chunk = f.read(min(remaining, 1 << 20))
                        if not chunk:
                            raise OSError('实况视频读取不完整')
                        out.write(chunk)
                        remaining -= len(chunk)
            out.write(footer)
        if stopped and stopped():
            raise InterruptedError('已取消')
        os.replace(tmp, dest)
        tmp = None
        return dest
    finally:
        if tmp:
            with suppress(OSError):
                os.remove(tmp)
