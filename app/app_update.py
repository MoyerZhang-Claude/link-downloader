"""检查软件本身有没有新版本（电脑版和安卓版共用）。

看 GitHub 上最新的发布（Release）。电脑版和安卓版不一定同时更新（比如 v2.1.1 只有安卓版变了），
所以不看发布的标签，而是看附件文件名里的版本号：
  LinkDownloader-2.1.1-android.apk / LinkDownloader-2.1.0-windows-setup.exe / LinkDownloader-2.1.0-windows.zip

发布说明的格式约定（使用文档/开发说明.md「发布流程」里也写了）：

    ## 更新内容
    ### 新功能
    - 一条一行，可以用 **粗体** 和 `行内代码`
    - [电脑版] 只适用于电脑版的条目加这个前缀
    - [安卓版] 只适用于安卓版的
    ### 改进
    - …
    ### 修复
    - …

更新窗口按「新功能 / 改进 / 修复」分组显示，各端只显示自己的和通用的条目。格式不符时退回显示普通列表。
"""
import http.client
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from urllib.parse import quote

from . import APP_VERSION, fsutil
from . import version_key as _norm

REPO = 'MoyerZhang-Claude/link-downloader'
RELEASES_PAGE = f'https://github.com/{REPO}/releases/latest'
# 下载镜像：发布正式版时 GitHub 会自动把安装包同步过去（.github/workflows/r2-release.yml），文件名一样。
# 只有完整的文件地址能打开；刚发布的几分钟里可能还没有新版本
MIRROR = 'https://dl.moyerzhang.com/'
# CNB 镜像仓：每小时从 GitHub 同步正式版安装包并提交 release.json，Release 沿用上游原版 tag
CNB_REPO = 'SDCOM_Mirror/link-downloader-mirror'
_CNB_MANIFEST = f'https://cnb.cool/{CNB_REPO}/-/git/raw/main/release.json'
_API = f'https://api.github.com/repos/{REPO}/releases/latest'

_ASSET = {
    'windows': re.compile(r'^LinkDownloader-(\d+(?:\.\d+)*)-windows(?:-setup\.exe|\.zip)$'),
    'android': re.compile(r'^LinkDownloader-(\d+(?:\.\d+)*)-android\.apk$'),
}
_PLATFORM_TAGS = {'windows': ('电脑版', 'Windows', 'PC', '桌面版'), 'android': ('安卓版', 'Android', '手机版')}
GROUPS = ('新功能', '改进', '修复')


def parse_notes(body, platform):
    """发布说明 → [{'title': '新功能', 'items': ['…', …]}, …]，只留这个平台的和通用的条目。
    没有按约定分组时返回一组没有标题的普通列表；什么都没有返回 []。"""
    lines = [line.rstrip() for line in (body or '').replace('\r\n', '\n').split('\n')]
    # 只看「## 更新内容」这一节（没有这一节就看全文）
    start = next((i for i, line in enumerate(lines) if re.match(r'##\s*更新内容', line.strip())), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(lines)) if re.match(r'##\s+\S', lines[i].strip())
                    and not lines[i].strip().startswith('###')), len(lines))
        lines = lines[start + 1:end]
    mine = _PLATFORM_TAGS.get(platform, ())
    others = [t for p, tags in _PLATFORM_TAGS.items() if p != platform for t in tags]
    groups, plain = [], []
    cur = None
    skipping = False
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        m = re.match(r'###\s*(.+?)\s*#*$', line)
        if m:
            cur = {'title': m.group(1).strip(), 'items': []}
            groups.append(cur)
            skipping = False
            continue
        if re.match(r'#{1,2}\s', line):
            continue
        m = re.match(r'(?:[-*+•]|\d+[.、])\s+(.*)$', line)
        bullet = bool(m)
        text = (m.group(1) if m else line).strip()
        tag = re.match(r'[\[【(（]\s*([^\]】)）]{1,12})\s*[\]】)）]\s*[:：]?\s*(.*)$', text)
        if not bullet and skipping:
            continue                                # 被跳过的那一条的续行
        skipping = bool(tag and tag.group(1).strip() in others)
        if skipping:
            continue                                # 只适用于另一端的
        if tag and tag.group(1).strip() in mine:
            text = tag.group(2).strip()
        if not text:
            continue
        target = cur['items'] if cur is not None else plain
        if bullet or not target:
            target.append(text)
        else:
            target[-1] += ' ' + text                # 上一条的续行
    groups = [g for g in groups if g['items']]
    if groups:
        order = {t: i for i, t in enumerate(GROUPS)}
        groups.sort(key=lambda g: order.get(g['title'], len(order)))
        if plain:
            groups.insert(0, {'title': '', 'items': plain})
        return groups
    return [{'title': '', 'items': plain}] if plain else []


def parse_release(data, platform, current=APP_VERSION):
    """从 GitHub API 返回的发布信息里找这个平台比 current 新的版本。没有新版返回 None。
    返回 {'version', 'page', 'download', 'notes', 'sections', 'published', 'size', 'digest', 'name', 'mirror', 'mirror_zip'}：
    sections 是分好组的更新内容（见 parse_notes），published 发布时间（ISO 格式），
    size 安装包字节数，digest 安装包的 sha256（GitHub 给的，没有就是空），name 安装包文件名，
    mirror 镜像上同一个安装包的地址，mirror_zip 镜像上免安装版的地址（这次发布没有免安装版就是空）。"""
    if data.get('draft') or data.get('prerelease'):
        return None
    rx = _ASSET[platform]
    best, asset = None, None
    digests = {}
    for a in data.get('assets') or []:
        digests[a.get('name') or ''] = a.get('digest') or ''
        m = rx.match(a.get('name') or '')
        if not m:
            continue
        v = m.group(1)
        # 同一版本有安装包和压缩包时，优先给安装包
        if best is None or _norm(v) > _norm(best) or (v == best and a['name'].endswith('-setup.exe')):
            best, asset = v, a
    if not best or _norm(best) <= _norm(current):
        return None
    def sha256(value):
        if isinstance(value, str) and re.fullmatch(r'sha256:[0-9A-Fa-f]{64}', value):
            return value[7:].lower()
        return ''
    digest = asset.get('digest') or ''
    body = data.get('body') or ''
    zip_name = f'LinkDownloader-{best}-windows.zip'
    zip_digest = digests.get(zip_name, '') if platform == 'windows' else ''
    return {'version': best, 'page': data.get('html_url') or RELEASES_PAGE,
            'download': asset.get('browser_download_url') or '', 'notes': body[:4000],
            'sections': parse_notes(body, platform), 'published': data.get('published_at') or '',
            'size': int(asset.get('size') or 0), 'digest': sha256(digest),
            'name': asset['name'], 'mirror': MIRROR + asset['name'],
            'zip_digest': sha256(zip_digest),
            'mirror_zip': MIRROR + zip_name if platform == 'windows' and zip_name in digests else ''}


def _opener(proxy=''):
    """设置里填了 http(s) 代理就用它；没填（或者是 urllib 不支持的 socks 代理）跟随系统代理。"""
    if proxy and proxy.lower().startswith(('http://', 'https://')):
        return urllib.request.build_opener(urllib.request.ProxyHandler({'http': proxy, 'https': proxy}))
    return urllib.request.build_opener()


def check(platform, current=APP_VERSION, timeout=10, proxy=''):
    """联网检查。有新版返回 dict（见 parse_release），没有返回 None；网络错误会抛异常，调用方自己决定要不要提示。

    先读 CNB 镜像仓 main 分支的 release.json（大陆可直连，清单里带 GitHub 给出的 SHA-256）；
    清单拿不到或格式坏了就回退 GitHub API。主下载地址仍是 GitHub 上游原版，
    mirror/mirror_zip 指向 CNB 上游同名 tag 下核对过的同一份文件（大陆点「用镜像下载」即可）。"""
    opener = _opener(proxy)
    try:
        req = urllib.request.Request(_CNB_MANIFEST, headers={'User-Agent': 'LinkDownloader-update-check'})
        # CNB 偶发 TLS 握手超时，清单很小，重试一次比直接退回大陆打不开的 GitHub 强
        for attempt in range(2):
            try:
                with opener.open(req, timeout=min(timeout, 8)) as r:
                    data = json.load(r)
                break
            except OSError:
                if attempt:
                    raise
        rel = parse_release(data, platform, current)
        if rel is not None:
            tag = data.get('tag_name') or ''
            if not re.fullmatch(r'v\d+\.\d+\.\d+(?:[.+-][A-Za-z0-9.-]+)?', tag):
                raise ValueError('invalid manifest tag')
            base = f'https://cnb.cool/{CNB_REPO}/-/releases/download/{quote(tag, safe="")}/'
            rel['mirror'] = base + quote(rel['name'], safe='')
            zip_name = f'LinkDownloader-{rel["version"]}-windows.zip'
            rel['mirror_zip'] = (
                base + quote(zip_name, safe='')
                if platform == 'windows' and any(a.get('name') == zip_name for a in data.get('assets') or [])
                else ''
            )
            return rel
        return None
    except (OSError, ValueError, KeyError, TypeError):
        pass                                # CNB 暂时不可达或清单损坏：退回 GitHub
    req = urllib.request.Request(_API, headers={'User-Agent': 'LinkDownloader-update-check',
                                                'Accept': 'application/vnd.github+json'})
    with opener.open(req, timeout=timeout) as r:
        data = json.load(r)
    return parse_release(data, platform, current)


class BadPackage(RuntimeError):
    """下载的安装包和 GitHub 给的校验值对不上"""


def download_installer(rel, folder, progress=None, cancelled=None, timeout=60, proxy=''):
    """电脑版应用内更新：把安装包下载到 folder，核对 GitHub 给出的 sha256，返回文件路径。
    没有校验值、或者校验不通过，一律抛异常并删掉文件——来路说不清的安装包绝不运行。
    之前已经下载好、校验也对得上的（下载完选了「稍后安装」）直接用，不重新下载。取消时抛 InterruptedError。"""
    if not rel.get('download') or not rel.get('name', '').endswith('-setup.exe'):
        raise RuntimeError('这个版本没有可以直接安装的安装包，请到下载页下载')
    if not rel.get('digest'):
        raise RuntimeError('GitHub 没有给出这个安装包的校验值，为安全起见不自动安装，请到下载页下载')
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, re.sub(r'[^\w.\-]', '_', rel['name']))
    try:
        if os.path.exists(path) and fsutil.sha256(path) == rel['digest']:
            if progress:
                progress(1.0)
            return path
    except OSError:
        pass
    # 每次下载各写各的文件：取消以后线程可能还卡在连接那一步，这时换个地方重新下，两次不能互相清空、互相删掉
    part = f'{path}.{time.time_ns()}.part'
    req = urllib.request.Request(rel['download'], headers={'User-Agent': 'LinkDownloader-update'})

    def check_cancel():
        if cancelled and cancelled():
            raise InterruptedError('已取消')
    try:
        with _opener(proxy).open(req, timeout=timeout) as r:
            check_cancel()
            with open(part, 'wb') as f:
                total = int(r.headers.get('Content-Length') or 0) or rel.get('size') or 0
                done = shown = 0
                while chunk := r.read1(256 * 1024):     # read1：来了多少先给多少，网速很慢时取消也能马上停
                    check_cancel()
                    f.write(chunk)
                    done += len(chunk)
                    if progress and total and (done - shown >= total / 1000 or done >= total):
                        shown = done
                        progress(min(1.0, done / total))
        if fsutil.sha256(part) != rel['digest']:              # 从磁盘上读回来核对：要运行的就是这个文件
            raise RuntimeError('下载的安装包校验不通过（可能没下完整，或者被改动过），已经删除、没有运行。可以重试，或到下载页下载')
        os.replace(part, path)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
    return path


RETRY_WAITS = (3, 6, 12, 20)       # 网络断了：隔这么多秒接着下；连着这几次都没有进展，才算失败
RETRY_GOT = 256 * 1024             # 两次之间又下到这么多，就算有进展


def _offline(e):
    """是不是没连上、断了（等一下再试有用）。地址不对、存储空间不够这些，等多久都一样"""
    from . import fastdl
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500
    return isinstance(e, (urllib.error.URLError, ConnectionError, TimeoutError, ssl.SSLError, http.client.HTTPException, fastdl.Broken))


def download_package(rel, folder, progress=None, cancelled=None, note=None, mirror=True, proxy='', timeout=20, connections=4):
    """安卓版应用内更新：把安装包下载到 folder，核对 GitHub 给出的 sha256，返回文件路径。没有校验值的不下。

    GitHub 和镜像先测一下速，从快的那个下；下着下着慢了、断了就换另一个，从断的地方接着下。上次没下完的（点了取消、
    断网、软件被系统关掉）也接着下；已经下好、校验也对得上的直接用。校验不通过抛 BadPackage，文件删掉，重试时从头下。
    progress(已下, 总共, 每秒)；note(话)：现在在做什么；mirror=False：只从 GitHub 下。取消时抛 InterruptedError。"""
    from . import fastdl
    name = rel.get('name') or ''
    if not rel.get('download') or not name.endswith('.apk'):
        raise RuntimeError('这个版本没有可以直接下载的安装包，请到 GitHub 上看看')
    if not rel.get('digest'):
        raise RuntimeError('GitHub 没有给出这个安装包的校验值，没法核对有没有下坏，请用浏览器下载')
    say = note or (lambda text: None)
    report = progress or (lambda done, total, speed: None)
    stop = cancelled or (lambda: False)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, re.sub(r'[^\w.\-]', '_', name))
    part, state = path + '.part', path + '.part.vdstate'
    try:
        if os.path.exists(path) and fsutil.sha256(path) == rel['digest']:
            report(os.path.getsize(path), os.path.getsize(path), 0)
            return path
    except OSError:
        pass
    done, total = fastdl.saved_progress(part, state)
    if done:
        report(done, total, 0)          # 接着下：还没连上之前，进度也从原来的地方开始显示
    opener = _opener(proxy)

    def urlopen(url, headers):
        return opener.open(urllib.request.Request(url, headers=headers), timeout=timeout)
    headers = {'User-Agent': 'LinkDownloader-update', 'Accept-Encoding': 'identity'}
    urls = [rel['download']] + ([rel['mirror']] if mirror and rel.get('mirror') else [])
    waits = list(RETRY_WAITS)
    while True:
        had = fastdl.saved_progress(part, state)[0]
        try:
            if len(urls) > 1:
                say('正在挑快的下载地址')
                urls = fastdl.rank_urls(urls, headers, urlopen, is_cancelled=stop)
                if stop():
                    raise InterruptedError('已取消')
            say('正在连接')
            fastdl.FastDownloader(list(urls), headers, part, urlopen, on_progress=report, is_cancelled=stop,
                                  connections=connections, total_hint=rel.get('size') or 0, state_path=state, spread=1,
                                  expected_digest=rel['digest'],
                                  on_stall=lambda: say('网络没有反应，正在重新连接')).run()
            break
        except fastdl.Cancelled:
            raise InterruptedError('已取消') from None
        except Exception as e:  # noqa: BLE001
            moved = fastdl.saved_progress(part, state)[0] - had >= RETRY_GOT
            if moved:
                waits = list(RETRY_WAITS)       # 有进展：次数重新算（一路上断断续续的也能下完）
            # 下到了东西以后才说 403、404：多半是 GitHub 跳转过去的临时地址过期了，重新要一个就能接着下
            if not waits or not (_offline(e) or moved and isinstance(e, urllib.error.HTTPError)):
                raise
            why = '服务器没有给数据' if isinstance(e, fastdl.Starved) else '网络断了'
        say(f'{why}，等一下接着下')
        until = time.monotonic() + waits.pop(0)
        while time.monotonic() < until:
            if stop():
                raise InterruptedError('已取消')
            time.sleep(0.1)
    say('正在核对')
    if fsutil.sha256(part) != rel['digest']:          # 从磁盘上读回来核对：要安装的就是这个文件
        for p in (part, state):
            try:
                os.remove(p)
            except OSError:
                pass
        raise BadPackage('下载的安装包核对不通过（没下完整，或者中途被改动过），已经删掉。请重试，会从头下载')
    os.replace(part, path)
    return path
