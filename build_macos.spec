# -*- mode: python ; coding: utf-8 -*-
"""macOS 打包配置：  .venv/bin/python -m PyInstaller build_macos.spec --noconfirm --clean

和 build.spec（Windows）的区别：
- 入口还是 main.py，但产出是 .app（BUNDLE），图标用 icon.icns；
- 网盘引擎文件叫 pan-engine（没有 .exe）；
- 把自带的 yt-dlp 版本、依赖版本写进 build/ 再打进去（在线更新内核时核对用）。
"""
import json
import os
from importlib import metadata as _md

import yt_dlp.version as _ytv
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

hiddenimports = collect_submodules('yt_dlp_ejs') + ['curl_cffi']
datas = [('app/icon.icns', 'app'), ('app/icon.ico', 'app'), ('app/fonts', 'app/fonts')]
datas += collect_data_files('yt_dlp_ejs')

# 记下自带的 yt-dlp 版本：在线更新过的内核只有比它新时才用（app/core_update.py）
os.makedirs('build', exist_ok=True)
with open('build/ytdlp_version.txt', 'w', encoding='utf-8') as _f:
    _f.write(_ytv.__version__)
datas.append(('build/ytdlp_version.txt', '.'))

# 记下自带的依赖库版本：在线更新内核前核对新内核的要求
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

# 网盘解析下载引擎（Go 编写，源码在 pan/；打包-mac.sh 会先编译成 pan/bin/pan-engine）
binaries = []
if os.path.exists('pan/bin/pan-engine'):
    binaries.append(('pan/bin/pan-engine', '.'))
else:
    print('警告：没有 pan/bin/pan-engine，网盘 / BT 功能不会被打包进去（先跑 打包-mac.sh 编译）')

a = Analysis(['main.py'], pathex=['.'], hiddenimports=hiddenimports, datas=datas, binaries=binaries,
             excludes=excludes)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='LinkDownloader', console=False, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name='链接解析下载器', upx=False)

app = BUNDLE(
    coll,
    name='链接解析下载器.app',
    icon='app/icon.icns',
    bundle_identifier='com.takion.link-downloader',
    version='2.7.1',
    info_plist={
        'CFBundleName': 'LinkDownloader',
        'CFBundleDisplayName': '链接解析下载器',
        'CFBundleShortVersionString': '2.7.1',
        'CFBundleVersion': '2.7.1',
        'LSMinimumSystemVersion': '12.0',
        'NSHighResolutionCapable': True,
        'NSRequiresAquaSystemAppearance': False,
        'LSApplicationCategoryType': 'public.app-category.utilities',
        'NSHumanReadableCopyright': 'GPL-3.0 · 基于 MoyerZhang-Claude/link-downloader',
    },
)
