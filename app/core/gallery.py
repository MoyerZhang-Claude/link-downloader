"""图文资源与文件下载。"""
import os
import re
import time
from .. import core, fastdl


def gallery_items(info):
    """图文的每张图（选图片的网格用）：[{'i': 第几张（从 1 起）, 'thumb': 小图地址, 'url': 原图, 'headers': 请求头,
    'live': 有没有实况视频, 'width', 'height'}]"""
    out = []
    for i, img in enumerate((info or {}).get('vd_gallery') or [], 1):
        out.append({'i': i, 'thumb': img.get('thumb') or img['url'], 'url': img['url'],
                    'headers': img.get('http_headers') or info.get('http_headers') or {},
                    'live': bool((img.get('live') or {}).get('url')),
                    'width': img.get('width') or 0, 'height': img.get('height') or 0})
    return out


def picked_label(label, info, pick):
    """图文只选了几张时，清晰度框里跟着写「所选 2 张图片」（原来是「全部 17 张图片」），实况视频也只数选中的。
    手机版是 MainViewModel.kt 的 pickedLabel，改这里要一起改。"""
    if not pick:
        return label
    lives = sum(1 for it in gallery_items(info) if it['live'] and it['i'] in pick)
    label = re.sub(r'^全部 \d+ 张图片', f'所选 {len(pick)} 张图片', label)
    return re.sub(r' \+ \d+ 段实况视频', f' + {lives} 段实况视频' if lives else '（都没有实况视频）', label)


def gallery_files(info, with_live=True, pick=None, codec_pref='compat'):
    """图文要下载的文件：[(第几张, [地址, 备用地址…], 请求头, 扩展名, 是不是实况视频)]。
    pick：只要这几张（第几张，从 1 起）；None = 全部。codec_pref：实况有 H.264 版本时，看重兼容就用它，否则用原片"""
    out = []
    pick = set(pick) if pick else None
    for i, img in enumerate((info or {}).get('vd_gallery') or [], 1):
        if pick is not None and i not in pick:
            continue
        headers = img.get('http_headers') or info.get('http_headers') or {}
        out.append((i, [img['url'], *(img.get('alt_urls') or [])], headers, img.get('ext') or 'jpg', False))
        live = img.get('live') or {}
        if with_live and live.get('url'):
            urls = [live['url'], *(live.get('alt_urls') or [])]
            if live.get('h264'):
                urls.insert(0 if codec_pref in ('compat', 'h264') else 1, live['h264'])
            out.append((i, urls, live.get('http_headers') or headers, live.get('ext') or 'mp4', True))
    return out


def gallery_paths(ydl, info, title, outtmpl, jobs):
    """图文的保存位置。返回 (每个文件的路径, 任务的「文件」)：
    帖子里只有一张图（没有实况）→ 和视频一样按文件名模板存成一个文件；
    多张 → 按文件名模板建一个文件夹，里面是「标题_01.jpg」「标题_01.mp4」（实况视频和它那张图同名）。
    只选了其中几张时也放进文件夹、保留原来的序号（标题_07.jpg），以后再补下别的几张不会冲突"""
    from yt_dlp.utils import sanitize_filename
    base = ydl.prepare_filename({**info, 'ext': 'jpg'}, outtmpl=outtmpl)
    base = base[:-4] if base.lower().endswith('.jpg') else os.path.splitext(base)[0]
    count = len((info or {}).get('vd_gallery') or []) or len(jobs)
    if info.get('extractor_key') == 'Pixiv':
        # 单张、选页、整本都用同一作品目录。相同标题的作品按编号区分。
        work = str(info.get('id') or '')
        if not re.fullmatch('[1-9][0-9]{0,19}', work):
            raise ValueError('Pixiv 作品编号无效，请重新解析')
        name = sanitize_filename(title or info.get('title') or 'Pixiv')[:90].strip(' .') or 'Pixiv'
        folder = os.path.join(os.path.dirname(base), f'{name} [Pixiv {work}]')
        width = max(3, len(str(count)))
        return [os.path.join(folder, f'{i:0{width}d}.{ext}') for i, _u, _h, ext, _live in jobs], folder
    if len(jobs) == 1 and count == 1:
        path = f'{base}.{jobs[0][3]}'
        return [path], path
    width = max(2, len(str(count)))
    short = sanitize_filename(title or info.get('id') or 'image')[:40].strip(' .') or 'image'
    return [os.path.join(base, f'{short}_{i:0{width}d}.{ext}') for i, _u, _h, ext, _live in jobs], base


IMAGE_EXTS = ('jpg', 'png', 'webp', 'gif', 'heic', 'avif', 'jpeg')
VIDEO_EXTS = ('mp4', 'mov', 'webm')


def sniff_ext(head):
    """按文件开头的几个字节认出真正的格式（网站给的扩展名常常不对：小红书原图可能是 HEIC / PNG）。认不出返回 ''"""
    if head[:3] == b'\xff\xd8\xff':
        return 'jpg'
    if head[:8] == b'\x89PNG\r\n\x1a\n':
        return 'png'
    if head[:4] == b'GIF8':
        return 'gif'
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return 'webp'
    if head[4:8] == b'ftyp':
        brand = head[8:12]
        if brand in (b'heic', b'heix', b'hevc', b'heim', b'heis', b'mif1', b'msf1'):
            return 'heic'
        if brand in (b'avif', b'avis'):
            return 'avif'
        if brand == b'qt  ':
            return 'mov'
        return 'mp4'
    if head[:4] == b'\x1a\x45\xdf\xa3':
        return 'webm'
    return ''


def existing_variant(path, video=False):
    """同名但扩展名可能被纠正过的已下载文件（续传时判断这张图下过没有）"""
    stem = os.path.splitext(path)[0]
    for ext in (os.path.splitext(path)[1].lstrip('.'), *(VIDEO_EXTS if video else IMAGE_EXTS)):
        p = f'{stem}.{ext}'
        if ext and core._file_size(p) > 0:
            return p
    return ''


def _put(tmp, dest, should_stop):
    """改成正式的文件名。Windows 上常被杀毒软件，或者同一篇图文的另一个任务短暂占着：等一会儿再试，和下视频时一样"""
    for wait in (*(core._FILE_RETRY_WAIT if os.name == 'nt' else ()), None):
        try:
            return os.replace(tmp, dest)
        except PermissionError:
            if wait is None:
                raise
        until = time.monotonic() + wait
        while time.monotonic() < until:
            if should_stop and should_stop():
                raise core._Stopped()
            time.sleep(0.05)


def fetch_file(ydl, urls, headers, dest, on_bytes=None, should_stop=None, chunk=256 * 1024):
    """下载一个小文件（图片 / 实况视频）：先写 dest.part，下完改名。地址依次试，网站返回网页（不是图片 / 视频）也算失败。
    扩展名和文件真实格式不符时按真实格式改名。on_bytes(增加的字节数)：失败时会把这个地址已经报过的字节数减回去。
    返回 (文件大小, 最终路径)。"""
    from yt_dlp.networking import Request
    tmp = dest + '.part'
    if getattr(ydl, 'vd_gallery_files', False) is True:
        import uuid
        tmp += '.' + uuid.uuid4().hex
    clean = {k: v for k, v in (headers or {}).items() if k.lower() not in ('cookie', 'range')}
    last = None
    pixiv_image = getattr(ydl, 'vd_pixiv_images', False) is True
    if pixiv_image:
        from .. import pixiv
    for url in urls:
        n = 0
        try:
            resp = ydl.urlopen(Request(url, headers=clean))
            try:
                if pixiv_image:
                    size = pixiv.check_image_response(url, resp)
                ctype = (resp.headers.get('Content-Type') or '').lower()
                if 'text/html' in ctype or 'application/json' in ctype:
                    raise OSError(f'网站返回的不是文件（{ctype}）')
                with open(tmp, 'wb') as f:
                    while True:
                        if should_stop and should_stop():
                            raise core._Stopped()
                        block = resp.read(chunk)
                        if not block:
                            break
                        f.write(block)
                        n += len(block)
                        if on_bytes:
                            on_bytes(len(block))
                if pixiv_image and size is not None and n != size:
                    raise pixiv.PixivError('Pixiv 图片未完整下载，请重试')
            finally:
                resp.close()
            if not n:
                raise OSError('下载到的文件是空的')
            with open(tmp, 'rb') as f:
                real = sniff_ext(f.read(16))
            if pixiv_image and real not in IMAGE_EXTS:
                raise pixiv.PixivError('Pixiv 未返回可识别的原图，请重新解析')
            if pixiv_image and should_stop and should_stop():
                raise core._Stopped()
            cur = os.path.splitext(dest)[1].lstrip('.').lower().replace('jpeg', 'jpg')
            if real and real != cur:
                dest = f'{os.path.splitext(dest)[0]}.{real}'
            _put(tmp, dest, should_stop)
            return n, dest
        except (core._Stopped, fastdl.Cancelled):
            if getattr(ydl, "vd_gallery_files", False) is True:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            raise core._Stopped() from None
        except Exception as e:  # noqa: BLE001 - 换下一个地址
            last = e
            if n and on_bytes:
                on_bytes(-n)
            if isinstance(e, PermissionError):      # 存不进去，换个地址也没用
                break
    try:
        os.remove(tmp)
    except OSError:
        pass
    raise last or OSError('没有下载地址')
