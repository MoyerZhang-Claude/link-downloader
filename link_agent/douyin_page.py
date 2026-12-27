"""抖音电脑作品页。只读指定编号的页面和该页面自行发起的作品详情响应。"""
import base64
import binascii
import json
import re
from urllib.parse import parse_qs, urlsplit

from . import page_process
from .catalog import MAX_IMAGES
from .network import ACCESS_DENIED, NETWORK, REDIRECTS
from .runtime import Problem
from .site_reader import MAX_PAGE
from .site_session import PORTALS, VISITORS

SCRIPTS = frozenset(('lf-douyin-pc-web.douyinstatic.com', 'lf-cdn-tos.bytescm.com',
                     'sf1-cdn-tos.douyinstatic.com', 'lf-security.bytegoofy.com'))
PAGES = frozenset(('www.douyin.com', 'www.iesdouyin.com'))
EMPTY = '抖音电脑页未提供这条作品的可用数据，已停止。不能据此判断链接失效或登录过期。'
MISMATCH = '抖音返回的作品编号与链接不符，已停止。'
DENIED = '抖音网页需要登录、本人验证或额外权限，已停止。请在网站检查，不要把登录文件发给助手。'
WORK = re.compile(r'/(?:share/)?(video|note|slides)/([1-9][0-9]{0,22})/?')


def resolve(reader, url):
    """只有用户直接提供的官方短链首跳可以复用登录。网页进程仅取得公开的数字作品编号。"""
    from app.extractors import DESKTOP_UA, DouyinShareIE

    u = reader.network.valid(url)
    if u.scheme != 'https' or u.hostname not in PORTALS['抖音'] + VISITORS['抖音']:
        return
    if u.hostname == 'v.douyin.com':
        if not re.fullmatch(r'/[A-Za-z0-9_-]{5,32}/?', u.path):
            return
        original = u._replace(query='', fragment='').geturl()
        with reader.network.open(original, headers={'User-Agent': DESKTOP_UA}, site_session=reader.session,
                                 first_location=True) as (response, final):
            u = reader.network.valid(final)
            if response.status not in REDIRECTS or u.scheme != 'https' or u.hostname not in PAGES:
                raise Problem('site', EMPTY)
    match = WORK.fullmatch(u.path)
    if match:
        kind, work = match.groups()
        if u.hostname in VISITORS['抖音']:
            return work, f'https://www.iesdouyin.com/share/{kind}/{work}/'
        return work, f'https://www.douyin.com/{kind}/{work}'
    if u.hostname in PORTALS['抖音']:
        work = DouyinShareIE.work_id(u.geturl())
        if work and re.fullmatch(r'[1-9][0-9]{0,22}', work):
            return work, f'https://www.douyin.com/video/{work}'
    raise Problem('site', EMPTY)


def request_kind(request, resource, work):
    if request.get('method') != 'GET' or request.get('hasPostData') or request.get('postData'):
        return
    raw = request.get('url', '')
    if len(raw) > 8192 or re.search(r'[\x00-\x20\\]', raw):
        return
    try:
        u = urlsplit(raw)
    except ValueError:
        return
    if u.scheme != 'https' or u.netloc != u.hostname:
        return
    if resource == 'Document' and u.hostname in PAGES:
        match = WORK.fullmatch(u.path)
        if match and match[2] == work:
            return 'page'
    if resource == 'Script' and u.hostname in SCRIPTS:
        return 'script'
    if (resource in ('XHR', 'Fetch') and u.hostname == 'www.douyin.com'
            and u.path == '/aweme/v1/web/aweme/detail/' and parse_qs(u.query, keep_blank_values=True).get(
                'aweme_id') == [work]):
        return 'detail'


def public_sources(values):
    """只使用页面直接给出的地址，不拼接播放地址，也不更改清晰度参数。"""
    if isinstance(values, dict):
        values = values.get('url_list') or values.get('urlList') or []
    if isinstance(values, str):
        values = [values]
    found = []
    if isinstance(values, list):
        for value in values[:10]:
            if isinstance(value, dict):
                value = value.get('src')
            if isinstance(value, str):
                if value.startswith('//'):
                    value = 'https:' + value
                if value.startswith('https://') and len(value) <= 8192 and value not in found:
                    found.append(value)
    return found


def media(obj, work):
    from app.extractors import image_ext

    if not isinstance(obj, dict) or str(obj.get('aweme_id') or obj.get('awemeId')) != work:
        raise Problem('mismatch', MISMATCH)
    status = obj.get('status') or {}
    if isinstance(status, dict) and any(status.get(k) for k in ('is_delete', 'is_private', 'is_prohibited')):
        raise Problem('access', DENIED)
    info = dict(id=work, title=' '.join(str(obj.get('desc') or '').split()) or f'抖音_{work}', formats=[])
    pictures = obj.get('images')
    if pictures:
        if not isinstance(pictures, list) or len(pictures) > MAX_IMAGES:
            raise Problem('gallery', '抖音图集超出允许数量或格式不受支持。')
        gallery = []
        for image in pictures:
            urls = public_sources(image) if isinstance(image, dict) else []
            if not urls:
                raise Problem('gallery', '抖音图集部分图片缺少地址，已停止，避免选错序号。')
            preferred = [url for url in urls if image_ext(url) == 'jpg']
            gallery.append({'url': (preferred or urls)[-1]})
        info['vd_gallery'] = gallery
        music = obj.get('music')
        if isinstance(music, dict) and not music.get('is_silenced'):
            urls = public_sources(music.get('play_url') or music.get('playUrl'))
            if urls:
                info['formats'].append(dict(url=urls[0], url_candidates=urls[1:3], format_id='music',
                                            vcodec='none'))
        return info
    if obj.get('aweme_type', obj.get('awemeType')) == 68:
        raise Problem('gallery', '抖音图文未返回原图列表，已停止。')
    video = obj.get('video')
    if not isinstance(video, dict):
        raise Problem('site', EMPTY)
    if any(video.get(key) for key in ('is_drm_source', 'is_drm', 'is_encrypted', 'drm_type')):
        raise Problem('protected', '抖音视频受保护，已停止处理。')
    for name in ('origin_cover', 'originCover', 'cover', 'coverUrlList'):
        if covers := public_sources(video.get(name)):
            info['thumbnail'] = covers[0]
            break
    rates = video.get('bit_rate') or video.get('bitRateList') or []
    # dash 那一份没有声音，H.266 还没有播放器能放：别占了核实的名额
    entries = [r for r in rates if isinstance(r, dict) and r.get('format') != 'dash'
               and (r.get('is_bytevc1') or 0) in (0, 1)][:16] if isinstance(rates, list) else []
    seen = set()
    for entry in [video, *entries]:
        if entry.get('is_drm_source') or entry.get('is_encrypted'):
            continue
        for field in ('play_addr', 'playAddr', 'play_addr_h264', 'play_addr_265', 'playAddrH264', 'playAddr265'):
            source = entry.get(field)
            if isinstance(source, dict) and (source.get('is_drm_source') or source.get('is_encrypted')):
                continue
            # 网页给的播放入口每次转到新的地址，放前面；直接的地址过几个小时就不能用了
            urls = sorted(public_sources(source), key=lambda u: '/aweme/v1/play/' not in u)
            if not urls or urls[0] in seen:
                continue
            seen.add(urls[0])
            info['formats'].append(dict(url=urls[0], url_candidates=urls[1:3], format_id=str(len(seen))))
    if not info['formats']:
        raise Problem('site', EMPTY)
    return info


def from_detail(data, work):
    try:
        reply = json.loads(data)
    except (ValueError, RecursionError):
        raise Problem('site', EMPTY) from None
    if isinstance(reply, dict) and re.search(r'登录|验证码|安全验证|人机验证|访问受限|过于频繁',
                                            str(reply.get('status_msg', ''))[:500]):
        raise Problem('browser_check', DENIED)
    if not isinstance(reply, dict) or reply.get('status_code') != 0 or not reply.get('aweme_detail'):
        raise Problem('site', EMPTY)
    return media(reply['aweme_detail'], work)


def from_page(data, work):
    """网页初始数据有时分成几段。只解码 JSON，忽略未加载的占位和其他作品。"""
    decoder = json.JSONDecoder()
    parts = []
    end = 0
    for index, m in enumerate(re.finditer(r'self\.__pace_f\.push\(', data)):
        if index >= 64:
            break
        if m.start() < end:
            continue
        try:
            part, end = decoder.raw_decode(data, m.end())
        except (ValueError, RecursionError):
            continue
        if isinstance(part, list) and len(part) > 1 and isinstance(part[1], str):
            parts.append(part[1])
    text = ''.join(parts)
    for i, match in enumerate(re.finditer(r'"awemeId"\s*:\s*"' + re.escape(work) + '"', text)):
        if i >= 6:
            break
        pos = match.start()
        for _ in range(24):
            pos = text.rfind('{', max(0, match.start()-131072), pos)
            if pos < 0:
                break
            try:
                value, stop = decoder.raw_decode(text, pos)
            except (ValueError, RecursionError):
                continue
            if stop > match.start() and isinstance(value, dict) and value.get('awemeId') == work:
                if value.get('images') or isinstance(value.get('video'), dict):
                    return media(value, work)
                break


def read_response(channel, event, kind, work):
    status = event.get('responseStatusCode')
    if status in REDIRECTS:
        if kind != 'page':
            raise Problem('site', EMPTY)
        return
    if status in ACCESS_DENIED:
        raise Problem('browser_check', ACCESS_DENIED[status])
    if not status:
        raise Problem('network', NETWORK)
    if status != 200:
        raise Problem('site', EMPTY)
    for header in event.get('responseHeaders', []):
        name = header['name'].lower()
        if name == 'content-length' and (not re.fullmatch('[0-9]{1,12}', header['value'])
                                         or int(header['value']) > MAX_PAGE):
            raise Problem('too_large', EMPTY)
        if name == 'content-disposition' and 'attachment' in header['value'].lower():
            raise Problem('site', EMPTY)
    result = channel.call('Fetch.getResponseBody', requestId=event['requestId'])
    data = result['body']
    if result.get('base64Encoded'):
        try:
            data = base64.b64decode(data, validate=True).decode('utf-8', 'replace')
        except binascii.Error:
            raise Problem('site', EMPTY) from None
    if len(data) > MAX_PAGE:
        raise Problem('too_large', EMPTY)
    if re.search(r'<title>[^<]*(?:验证码|安全验证|人机验证|访问受限|请先登录|captcha)|验证码中间页|请完成人机验证',
                 data[:8192], re.I):
        raise Problem('browser_check', DENIED)
    return from_detail(data, work) if kind == 'detail' else from_page(data, work)


def navigate(channel, work, url):
    quota = {'page': 5, 'detail': 1, 'script': 165}
    awaiting = {}
    for i, event in enumerate(channel.requests(url)):
        if i >= 1600:
            raise Problem('too_many', EMPTY)
        rid = event['requestId']
        resource = event['resourceType']
        kind = request_kind(event['request'], resource, work)
        if rid in awaiting:
            if kind != awaiting.pop(rid):
                raise Problem('mismatch', MISMATCH)
            info = read_response(channel, event, kind, work)
            if info:
                return info
            channel.send('Fetch.continueResponse', requestId=rid)
        elif not kind or not quota[kind]:
            if resource == 'Document':
                try:
                    other = WORK.fullmatch(urlsplit(event['request']['url']).path)
                except ValueError:
                    other = None
                if other and other[2] != work:
                    raise Problem('mismatch', MISMATCH)
                raise Problem('browser_check', DENIED if not kind else EMPTY)
            channel.send('Fetch.failRequest', requestId=rid, errorReason='BlockedByClient')
        else:
            quota[kind] -= 1
            if kind != 'script':
                awaiting[rid] = kind
            channel.send('Fetch.continueRequest', requestId=rid, interceptResponse=kind != 'script')
    raise Problem('site', EMPTY)


def extract(runtime, reader, url):
    if runtime.sample_origin:
        return
    exe = page_process.installed()
    if not exe:
        return
    target = resolve(reader, url)
    if target:
        with page_process.open_page(runtime, exe, PAGES | SCRIPTS) as channel:
            return navigate(channel, *target)
