# PyInstaller 打包配置（macOS）：  .venv/bin/python -m PyInstaller build_macos.spec --noconfirm
# 和 build.spec（Windows）的差异：
#   - 网盘引擎没有 .exe 后缀，且不需要 zxing-cpp 的 delvewheel 运行库（那是 Windows 专属）
#   - 图标用 .icns（PyInstaller 会据此生成 .app 的 bundle 图标）
#   - 产物是 .app bundle，之后由 create-dmg 打成 DMG
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

hiddenimports = collect_submodules('yt_dlp_ejs') + ['curl_cffi']
datas = [('app/icon.ico', 'app'), ('app/fonts', 'app/fonts')] + collect_data_files('yt_dlp_ejs')

# 记下自带的 yt-dlp 版本（和 build.spec 一致）
import os  # noqa: E402
import yt_dlp.version as _ytv  # noqa: E402
os.makedirs('build', exist_ok=True)
with open('build/ytdlp_version.txt', 'w', encoding='utf-8') as _f:
    _f.write(_ytv.__version__)
datas.append(('build/ytdlp_version.txt', '.'))

# 记下自带的依赖库版本
import json  # noqa: E402
from importlib import metadata as _md  # noqa: E402
_deps = {}
for _name in ('curl-cffi', 'websockets', 'requests', 'urllib3', 'certifi', 'brotli', 'mutagen', 'pycryptodomex'):
    try:
        _deps[_name] = _md.version(_name)
    except _md.PackageNotFoundError:
        pass
with open('build/bundled_deps.json', 'w', encoding='utf-8') as _f:
    json.dump(_deps, _f)
datas.append(('build/bundled_deps.json', '.'))

excludes = ['tkinter', 'unittest', 'pydoc', 'PySide6.QtNetwork', 'PySide6.QtQml', 'PySide6.QtQuick',
            'PySide6.QtSql', 'PySide6.QtTest', 'PySide6.QtXml', 'PySide6.QtOpenGL', 'PySide6.QtPdf',
            'PySide6.QtDBus', 'PySide6.QtConcurrent', 'PySide6.QtPrintSupport']

# 网盘解析下载引擎（Go 编写，源码在 pan/；打包脚本会先编译它）放进 _internal，由 app/pan.py 启动
# macOS 上可执行文件没有 .exe 后缀
binaries = [('pan/bin/pan-engine', '.')]
hiddenimports.append('zxingcpp')

a = Analysis(['main.py'], pathex=['.'], hiddenimports=hiddenimports, datas=datas, binaries=binaries, excludes=excludes)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='LinkDownloader', console=False, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name='LinkDownloader')

# .app bundle：包装 COLLECT 出来的目录，binaries/datas 进 Contents/Frameworks，bootloader 从那里加载
app = BUNDLE(
    coll,
    name='LinkDownloader.app',
    icon='app/icon.icns' if os.path.isfile('app/icon.icns') else None,
    bundle_identifier='com.moyerzhang.link-downloader',
    info_plist={
        'CFBundleDisplayName': '链接解析下载器',
        'CFBundleName': 'LinkDownloader',
        'NSHighResolutionCapable': True,
        'LSMinimumSystemVersion': '11.0',
    },
)
