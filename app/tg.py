"""Telegram 部分不依赖界面的小工具：认链接、文件夹名、系统代理、显示格式（tg_ui.py 用；离线测试不用装 Qt 也能测）。

解析、登录、下载都在后台引擎里（pan/internal/provider/telegram），这里只负责把链接分给它、把结果显示出来。
"""
import re
import urllib.request

PROVIDER = 'telegram'
NAME = 'Telegram'
KINDS = ('video', 'audio', 'voice', 'round', 'file')
KIND_NAMES = {'post': '这条消息', 'video': '视频', 'audio': '音频', 'voice': '语音', 'round': '视频消息', 'file': '文件'}
KIND_ICONS = {'video': 'film', 'audio': 'music', 'voice': 'mic', 'round': 'film', 'file': 'file_text'}
PEER_KINDS = {'channel': '频道', 'group': '群组', 'chat': '群组'}
SCAN_BATCH = 100

# t.me 链接（和 pan/internal/provider/telegram/link.go 一致）：这些链接交给 Telegram 部分，不交给视频解析
_HOST = r'(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/'
_RESERVED = ('addstickers|addemoji|addtheme|addlist|share|proxy|socks|login|iv|setlanguage|bg|confirmphone|invoice|m|'
             'boost|giftcode|contact|nft|auth|web|k|a|z|dl|apps|blog|faq|privacy|tos|api|addstickerset|stickers|emoji')
_TG_URL_RE = re.compile(rf'^{_HOST}(?!(?:{_RESERVED})(?:[/?#]|$))[A-Za-z0-9_+]', re.I)
_TG_TEXT_RE = re.compile(rf'{_HOST}[A-Za-z0-9_+]|tg://(?:resolve|privatepost|join)\?', re.I)

MY_TELEGRAM = 'https://my.telegram.org/apps'


def is_tg_url(url):
    return bool(_TG_URL_RE.match((url or '').strip()))


def has_tg_link(text):
    return bool(_TG_TEXT_RE.search(text or ''))


def link_key(link):
    """同一个频道里同一条消息（或整个频道）只开一张卡片。"""
    if link.get('username'):
        base = 'u:' + link['username'].lower()
    elif link.get('channel'):
        base = f'c:{link["channel"]}'
    else:
        base = 'i:' + (link.get('invite') or link.get('url', ''))
    return f'{base}/{link.get("post") or 0}'


def system_proxy():
    """系统里设置的代理（Clash、v2rayN 等的「系统代理」模式就是这个；macOS 读「系统设置 → 网络 → 代理」）。"""
    from . import sysenv
    px = sysenv.proxy_for_engine() if sysenv.IS_MAC else ''
    if px:
        return px
    try:
        px = urllib.request.getproxies()
    except Exception:  # noqa: BLE001
        return ''
    for key in ('https', 'http'):
        u = px.get(key) or ''
        if u:
            return re.sub(r'^https://', 'http://', u)       # Windows 的系统代理都是 HTTP 代理
    u = px.get('socks') or ''
    return re.sub(r'^socks4?a?://', 'socks5://', u) if u else ''


_RESERVED_NAMES = {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}


def safe_dir_name(name):
    """频道名 → 文件夹名（去掉 Windows / 安卓不允许的字符，最长 60 个字）。"""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', ' ', name or '')
    name = re.sub(r'\s+', ' ', name).strip().rstrip('. ')[:60].rstrip('. ')
    if name.upper() in _RESERVED_NAMES:
        name = '_' + name
    return name or 'Telegram 频道'


def fmt_dur(sec):
    sec = int(sec or 0)
    if sec <= 0:
        return ''
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m}:{s:02d}'


def fmt_count(n):
    n = int(n or 0)
    if n >= 10000:
        v = n / 10000
        return f'{v:.1f}'.rstrip('0').rstrip('.') + ' 万'
    return str(n)


def item_meta(it):
    """一行里「标题」以外的信息：分辨率、「视频文件」。"""
    bits = []
    if it.get('height') and it.get('kind') in ('video', 'round', 'file'):
        h = min(it['height'], it.get('width') or it['height'])
        bits.append(f'{h}p' if h >= 144 else f'{it.get("width")}×{it["height"]}')
    if it.get('kind') == 'file' and (it.get('mime') or '').startswith('video/'):
        bits.append('视频文件')
    return ' · '.join(bits)
