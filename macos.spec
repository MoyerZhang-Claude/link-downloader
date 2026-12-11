# Build on macOS with: .venv-macos/bin/pyinstaller --noconfirm macos.spec
import json
import os
import shutil
from importlib import metadata
from PyInstaller.utils.hooks import collect_data_files, collect_submodules
import yt_dlp.version

os.makedirs('build', exist_ok=True)
with open('build/ytdlp_version.txt', 'w', encoding='utf-8') as f:
    f.write(yt_dlp.version.__version__)
deps = {}
for name in ('curl-cffi', 'websockets', 'requests', 'urllib3', 'certifi', 'brotli', 'mutagen', 'pycryptodomex'):
    try:
        deps[name] = metadata.version(name)
    except metadata.PackageNotFoundError:
        pass
with open('build/bundled_deps.json', 'w', encoding='utf-8') as f:
    json.dump(deps, f)
ffmpeg = shutil.which('ffmpeg')
ffprobe = shutil.which('ffprobe')
if not ffmpeg or not ffprobe:
    raise RuntimeError('ffmpeg and ffprobe are required on PATH')
datas = [('app/icon.ico', 'app'), ('app/fonts', 'app/fonts'),
         ('build/ytdlp_version.txt', '.'), ('build/bundled_deps.json', '.')] + collect_data_files('yt_dlp_ejs')
binaries = [('pan/bin/pan-engine', '.'), (ffmpeg, 'ffmpeg'), (ffprobe, 'ffmpeg')]
a = Analysis(['main.py'], pathex=['.'], datas=datas, binaries=binaries,
             hiddenimports=collect_submodules('yt_dlp_ejs') + ['curl_cffi', 'Cryptodome.Cipher.AES'],
             excludes=['tkinter', 'unittest', 'PySide6.QtQml', 'PySide6.QtQuick'])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='LinkDownloader', console=False, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name='LinkDownloader', upx=False)
app = BUNDLE(coll, name='LinkDownloader.app', bundle_identifier='com.linkdownloader.desktop',
             info_plist={'NSHighResolutionCapable': True, 'CFBundleDisplayName': '链接解析下载器'})
