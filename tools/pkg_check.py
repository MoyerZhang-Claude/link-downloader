"""发布前拆开三个安装包查一遍：里面的代码是不是现在这份、有没有不该带出去的东西。

用法：.venv\\Scripts\\python.exe -X utf8 tools\\pkg_check.py [版本号，默认是 app/__init__.py 里的] [--dist 本次打包目录] [--dir 安装位置]
退出码：有问题 1，没问题 0

- 安卓包：解开里面的 Python（Chaquopy 的 .imy 也是 zip），和项目里的源码编译出来的比；该带的一个不能少，也不能多；
- 电脑免安装版：和 dist\\链接解析下载器 一个字节一个字节比；两个 exe（软件、AI 助手）里打包的入口和 Python 模块、字体也和源码比；
- 网盘引擎（Go）：编译时会把当时的提交号写进去，从那以后 pan/ 改过就算不过，所以要先提交、再打包；
- Kotlin、安装版（setup.exe）拆不开看：只看打好包以后有没有又改过源码。安装版装到电脑上以后，用 --dir 安装位置 和 dist 里的比；
- 全部内容里找：密钥、用户名、邮箱、手机编号和型号、私人分享链接、测试用的假地址（规则见 no_leak.py）、测试代码。"""
import glob
import io
import marshal
import os
import re
import subprocess
import sys
import types
import zipfile

from pathlib import Path
import no_leak
import notices
from make_portable_zip import EXE_NAME, MCP_NAME, output_root, version
from no_leak import ROOT

VER = next((a for a in sys.argv[1:] if re.fullmatch(r'\d+\.\d+\.\d+(?:-preview\.[1-9]\d*)?', a)), version())
DIST = output_root(sys.argv[1:])
FOLDER = os.path.join(DIST, '链接解析下载器')
APK, ZIP, SETUP = (os.path.join(DIST, 'installer', f'LinkDownloader-{VER}-{x}') for x in ('android.apk', 'windows.zip', 'windows-setup.exe'))
PHONE = os.path.join(ROOT, 'android', 'app', 'src', 'main', 'python')
PHONE_ONLY = {'app.motion_photo'}       # 只有手机版用到的，电脑版不打包
INSTALLED = {EXE_NAME: 'installed-entry.exe', MCP_NAME: 'installed-mcp.exe'}      # 安装版换用的入口，装好后还叫前面的名字
# 别人的东西里本来就有的：yt-dlp 各网站公开的网页 key、OpenSSL 和 cryptography 里的「BEGIN PRIVATE KEY」字样
OTHERS = re.compile(r'yt_dlp[./]extractor|ffmpeg/av|Qt6Network|Cryptodome|/libcrypto|/libssl|!cryptography\.hazmat\.primitives\.serialization\.ssh$')
ENGINE = re.compile(r'/(?:pan-engine\.exe|libpanengine\.so)$')            # 嵌着软件自己的 Telegram api_hash，本来就要带上
try:
    rules, links = no_leak.rules(), {k.encode() for k in no_leak.private_links()}
except no_leak.NoList as e:
    sys.exit(f'没法查：{e}')
for name in ('op.serial', 'mi.serial'):         # 测真机时记下来的手机编号，在的话也查
    p = os.path.join(no_leak.NOTES, '测试脚本', '真机', name)
    if os.path.exists(p):
        links.add(no_leak.read(p).strip().encode())
pats = {k: re.compile(v.encode()) for k, v in {**rules, '测试代码': r'PhoneOfflineTest|fake_captcha|class FragFixTest'}.items()}
found, notes = [], []


def look(where, data):
    others = OTHERS.search(where)
    for what, p in pats.items():
        if p.search(data) and not (others and what in ('密钥', '密码、密钥的值', '登录信息') or what == '密码、密钥的值' and ENGINE.search(where)):
            found.append(f'{where}  {what}')
    for k in links:
        if len(k) >= 8 and k in data and not others:
            found.append(f'{where}  私人的东西 …{k[-3:].decode("utf-8", "replace")}')


def git(*a):
    return subprocess.run(['git', '-C', ROOT, '-c', 'core.quotepath=false', *a], capture_output=True, check=True).stdout.decode('utf-8')


def changed(since, *where):
    """从那个提交以后改过的文件：提交了的、没提交的、新加的都算"""
    where = ('--', *where, ':!*_test.go', ':!*.md')
    return sorted({*git('diff', '--name-only', '-z', since, *where).split('\0'),
                   *git('ls-files', '-z', '--others', '--exclude-standard', *where).split('\0')} - {''})


def check_engine(tag, data):
    m = re.search(rb'vcs\.revision=([0-9a-f]{40})', data)
    if not m:
        found.append(f'{tag}  网盘引擎里没有编译时的提交号，看不出是不是现在这份')
        return
    at = m[1].decode()
    try:
        new = changed(at, 'pan')
    except subprocess.CalledProcessError:
        found.append(f'{tag}  网盘引擎是在提交 {at[:7]} 上编译的，这里没有这个提交')
        return
    if new:
        found.append(f'{tag}  网盘引擎是在提交 {at[:7]} 上编译的，那以后改过：{"、".join(new[:5])}（一共 {len(new)} 个）。先提交，再重新打包')
    else:
        print(f'{tag}：网盘引擎是在提交 {at[:7]} 上编译的，那以后 pan/ 没改过')
    for f in glob.glob(os.path.join(ROOT, 'pan', 'internal', 'provider', 'telegram', 'builtin', 'api.txt')):
        if open(f, 'rb').read().strip() not in data:
            found.append(f'{tag}  网盘引擎里没带上内置的 Telegram api_id')


def newer(tag, package, *where):
    """拆不开看的：打好包以后又改过的源码。只是切换分支、时间变了的不算：和打包前最后一次提交的内容一样"""
    made, out = os.path.getmtime(package), []
    for f in git('ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', *where).split('\0'):
        if f and os.path.exists(os.path.join(ROOT, f)) and os.path.getmtime(os.path.join(ROOT, f)) > made:
            last = git('log', '-1', f'--before={int(made)}', '--format=%H', '--', f).strip()
            if not last or git('diff', '--name-only', last, '--', f).strip():
                out.append(f)
    if out:
        found.append(f'{tag}  打好以后又改过：{"、".join(out[:5])}（一共 {len(out)} 个），要重新打包')


def flat(code):
    """把编译好的代码摊平成能比较的样子（去掉文件名、行号；集合常量的顺序每次都不一样，排好再比）"""
    def one(c):
        if isinstance(c, types.CodeType):
            return flat(c)
        return repr(sorted(c, key=repr)) if isinstance(c, frozenset) else repr(c)
    return code.co_name, code.co_code, tuple(one(c) for c in code.co_consts), code.co_names


def texts(code, out):
    out.append(code.co_filename)
    for c in code.co_consts:
        if isinstance(c, types.CodeType):
            texts(c, out)
        else:
            out.append(repr(c) if not isinstance(c, str) else c)
    return out


def walk_zip(where, data, seen):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for n in z.namelist():
            if n.endswith('/'):
                continue
            b = z.read(n)
            path = f'{where}!{n}'
            if n.endswith(('.imy', '.zip', '.jar')) and b[:2] == b'PK':
                walk_zip(path, b, seen)
                continue
            look(path, b)
            seen[path] = b


def same_source(tag, got, name, src):
    """got：包里那个模块的代码（还没解开的字节也行）；src：项目里的源码"""
    if isinstance(got, bytes):
        try:
            got = marshal.loads(got)
        except (EOFError, TypeError, ValueError):
            got = None
    if not isinstance(got, types.CodeType):
        found.append(f'{tag}  读不出来：{name}')
        return False
    ok = flat(compile(src, got.co_filename, 'exec', dont_inherit=True, optimize=0)) == flat(got)
    if not ok:
        found.append(f'{tag}  和源码不一样：{name}')
    return ok


def phone_files():
    """手机版该带的 Python 和字体 → 内容。build.gradle.kts 的同步名单、两个桥、编译时生成的内核版本号"""
    with open(os.path.join(ROOT, 'android', 'app', 'build.gradle.kts'), encoding='utf-8') as f:
        gradle = re.sub(r'(?m)//.*$', '', f.read())
    names = re.findall(r'"([^"]+)"', re.search(r'"\.\./app"\)\)\s*\{\s*include\((.*?)\)\s*\}', gradle, re.S)[1])
    out = {os.path.relpath(p, ROOT).replace('\\', '/'): open(p, 'rb').read()
           for n in names for p in glob.glob(os.path.join(ROOT, 'app', n), recursive=True) if os.path.isfile(p)}
    out.update({os.path.basename(p): open(p, 'rb').read() for p in glob.glob(os.path.join(PHONE, '*.py'))})
    core, ejs = (re.search(rf'val {k} = "([^"]+)"', gradle)[1] for k in ('ytDlpVersion', 'ytDlpEjsVersion'))
    out['app/_bundled.py'] = f"YTDLP = '{core}'\nYTDLP_EJS = '{ejs}'\n".encode()
    return out


def check_apk(path):
    seen = {}
    walk_zip(os.path.basename(path), open(path, 'rb').read(), seen)
    want, same = phone_files(), 0
    got = {re.sub(r'\.pyc$', '.py', k.split('app.imy!', 1)[1]): (k, b) for k, b in seen.items() if 'app.imy!' in k}
    for rel in sorted(set(want) | set(got)):
        if rel not in got:
            found.append(f'安卓包  少了 {rel}')
        elif rel not in want:
            found.append(f'安卓包  多了 {rel}：同步名单里没有')
        elif got[rel][0].endswith('.pyc'):
            try:
                same += same_source('安卓包', got[rel][1][16:], rel, want[rel])
            except (ValueError, EOFError, TypeError) as e:
                found.append(f'安卓包  {rel} 读不出来，没法和源码比：{e}')
        elif got[rel][1].replace(b'\r\n', b'\n') == want[rel].replace(b'\r\n', b'\n'):
            same += 1
        else:
            found.append(f'安卓包  和源码不一样：{rel}')
    print(f'安卓包：{len(seen)} 个文件；自己的 Python 和字体该有 {len(want)} 个，{same} 个和源码一致')
    check_engine('安卓包', next((b for k, b in seen.items() if ENGINE.search(k)), b''))
    newer('安卓包', path, 'android/app/src/main', 'android/app/build.gradle.kts')


def check_exe(folder):
    exe, used = os.path.join(folder, EXE_NAME), set()
    source = {os.path.relpath(p, ROOT)[:-3].replace('\\', '.').removesuffix('.__init__'): p
              for where in ('app', 'link_agent') for p in glob.glob(os.path.join(ROOT, where, '**', '*.py'), recursive=True)}
    for file, entry, tag in ((EXE_NAME, 'main', '电脑版'), (MCP_NAME, 'agent_main', 'AI 助手')):
        used |= check_program(os.path.join(folder, file), entry, tag, source)
    for name in sorted(set(source) - used - PHONE_ONLY):
        found.append(f'电脑版  两个程序里都没有 {name}')
    data = tree(os.path.join(folder, '_internal', 'app'))           # 图标、字体
    for rel, p in data.items():
        src = os.path.join(ROOT, 'app', rel)
        if not os.path.exists(src) or open(src, 'rb').read().replace(b'\r\n', b'\n') != open(p, 'rb').read().replace(b'\r\n', b'\n'):
            found.append(f'电脑版  和源码不一样：app/{rel}')
    if not data:
        found.append('电脑版  没有图标、字体')
    with open(os.path.join(folder, '_internal', 'pan-engine.exe'), 'rb') as f:
        check_engine('电脑版', f.read())
    newer('电脑版', exe, 'build.spec')


def check_program(exe, entry, tag, source):
    """exe 里打包的自己的代码和源码一样不一样。返回里面有哪些自己的模块"""
    from PyInstaller.archive.readers import CArchiveReader
    arch = CArchiveReader(exe)
    for name, info in arch.toc.items():
        if info[-1] in ('s', 'm', 'M'):
            data = arch.extract(name)
            look(f'{tag} exe!{name}', data if isinstance(data, bytes) else repr(data).encode())
    want = {entry: os.path.join(ROOT, entry + '.py'), **source}
    got = {entry: arch.extract(entry)} if entry in arch.toc else {}
    pyz = arch.open_embedded_archive(next(k for k in arch.toc if k.endswith('.pyz')))
    n = same = 0
    for name in pyz.toc:
        code = pyz.extract(name)
        if isinstance(code, types.CodeType):
            n += 1
            look(f'{tag} exe!{name}', '\0'.join(texts(code, [])).encode('utf-8', 'replace'))
            if name.split('.')[0] in ('app', 'link_agent'):
                got[name] = code
    # 软件本身该有全部 app 模块。link_agent 分在两个程序里，合起来齐不齐由 check_exe 看
    for name in sorted({entry, *(k for k in source if entry == 'main' and k.split('.')[0] == 'app' and k not in PHONE_ONLY)} - set(got)):
        found.append(f'{tag}  少了 {name}')
    for name in sorted(got):
        if name not in want or name in PHONE_ONLY:
            found.append(f'{tag}  多了 {name}：源码里没有，或者只有手机版用')
        else:
            with open(want[name], 'rb') as f:
                same += same_source(tag, got[name], name, f.read())
    print(f'{tag} exe：{n} 个 Python 模块；自己的有 {len(got)} 个，{same} 个和源码一致')
    return set(got)


def check_setup(path):
    from PyInstaller.archive.readers import CArchiveReader
    for name, file in INSTALLED.items():
        entry = os.path.join(DIST, file)
        if not os.path.exists(entry):
            found.append(f'没有本次安装版入口文件 {file}')
            continue
        original, installed = CArchiveReader(os.path.join(FOLDER, name)), CArchiveReader(entry)
        if (f'pyi-contents-directory _internal-{VER}' not in installed.options or
                set(original.toc) != set(installed.toc) or
                any(original.extract(k) != installed.extract(k) for k in original.toc)):
            found.append(f'安装版入口 {file}  运行库版本不对或与免安装版代码不一致')
    with open(path, 'rb') as f:
        look('setup.exe', f.read())
    if os.path.getmtime(path) < os.path.getmtime(os.path.join(FOLDER, 'LinkDownloader.exe')):
        found.append('安装版  比 dist 文件夹旧，要重新打包')
    newer('安装版', path, 'installer.iss')
    notes.append('安装版（setup.exe）拆不开，里面的没有比：装到电脑上以后，用 --dir 安装位置 查')


def tree(folder):
    out = {}
    for d, _s, fs in os.walk(folder):
        for f in fs:
            p = os.path.join(d, f)
            out[os.path.relpath(p, folder).replace('\\', '/')] = p
    return out


def check_zip(path):
    want, n = tree(FOLDER), 0
    with zipfile.ZipFile(path) as z:
        names = [x for x in z.namelist() if not x.endswith('/')]
        top = names[0].split('/')[0] + '/'
        for x in names:
            rel = x[len(top):] if x.startswith(top) else x
            b = z.read(x)
            look(f'zip!{rel}', b)
            if rel not in want or open(want[rel], 'rb').read() != b:
                found.append(f'免安装版  和 dist 文件夹不一样：{rel}')
            n += 1
        miss = set(want) - {x[len(top):] for x in names}
        if miss:
            found.append(f'免安装版  少了：{sorted(miss)[:5]}')
    print(f'免安装版：{n} 个文件，和 dist 文件夹比过')


def check_dir(folder):
    """装好的那份和 dist 里的一样不一样"""
    want, got = tree(FOLDER), tree(folder)
    if os.path.exists(os.path.join(DIST, 'installed-entry.exe')) and not os.path.samefile(folder, FOLDER):
        prefix = f'_internal-{VER}/'
        want = {prefix + k.removeprefix('_internal/'): v for k, v in want.items() if k not in INSTALLED}
        want.update({name: os.path.join(DIST, file) for name, file in INSTALLED.items()})
    diff = [k for k in want if k not in got or open(want[k], 'rb').read() != open(got[k], 'rb').read()]
    print(f'{folder}：应有 {len(want)} 个文件，{len(want) - len(diff)} 个一样；多出来的 {sorted(set(got) - set(want))[:8]}')
    if diff:
        found.append(f'{folder} 不一样：{diff[:5]}')


if '--dir' in sys.argv:
    check_dir(sys.argv[sys.argv.index('--dir') + 1])
else:
    miss = [p for p in (APK, ZIP, SETUP, os.path.join(FOLDER, 'LinkDownloader.exe')) if not os.path.exists(p)]
    if miss:
        sys.exit('没法查，还没打包：' + '、'.join(miss))
    for archive in (APK, ZIP, SETUP):
        try:
            if archive == SETUP:
                notices.check_installer(Path(archive))
            else:
                notices.check_archive(Path(archive))
        except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as exc:
            found.append(f'{Path(archive).name} 随包许可核对失败，{exc}')
    check_apk(APK)
    check_zip(ZIP)
    check_exe(FOLDER)
    check_setup(SETUP)
for x in notes:
    print('·', x)
print('有问题：' if found else '没有问题')
for x in found[:60]:
    print('  ', x)
sys.exit(bool(found))
