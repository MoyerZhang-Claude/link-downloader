# macOS 打包配置：  scripts/build_macos.sh（会先编译网盘引擎、生成图标）
# 输出：dist/LinkDownloader.app（onedir 布局：程序在 Contents/MacOS，资源在 Contents/Resources）
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

hiddenimports = collect_submodules('yt_dlp_ejs') + ['curl_cffi', 'truststore', 'objc', 'AppKit', 'Foundation', 'Quartz']
# 界面英文字体 VDSans / VDSerif（OFL 授权）、macOS 图标、界面图标用 QtSvg 渲染
datas = [('app/icon.icns', 'app'), ('app/fonts', 'app/fonts'), ('ffmpeg/ffmpeg', 'ffmpeg'), ('ffmpeg/ffprobe', 'ffmpeg')] + collect_data_files('yt_dlp_ejs')
# 记下自带的 yt-dlp 版本和依赖库版本（和 Windows 的 build.spec 共用 buildinfo.py）
from buildinfo import write as _write_buildinfo  # noqa: E402
_ver, _deps = _write_buildinfo()
datas.append((_ver, '.'))
datas.append((_deps, '.'))

excludes = ['tkinter', 'unittest', 'pydoc', 'PySide6.QtNetwork', 'PySide6.QtQml', 'PySide6.QtQuick',
            'PySide6.QtSql', 'PySide6.QtTest', 'PySide6.QtXml', 'PySide6.QtOpenGL', 'PySide6.QtPdf',
            'PySide6.QtDBus', 'PySide6.QtConcurrent', 'PySide6.QtPrintSupport']

a = Analysis(['main.py'], pathex=['.'], hiddenimports=hiddenimports, datas=datas, binaries=[], excludes=excludes)

# 网盘引擎（Go）：可执行文件，放进 Contents/Resources（ffmpeg 在 datas 里，见上）
a.binaries += [('pan-engine', 'pan/bin/pan-engine', 'BINARY')]
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='LinkDownloader', console=False, icon=None,
          target_arch='arm64')
coll = COLLECT(exe, a.binaries, a.datas, name='LinkDownloader', upx=False)

app = BUNDLE(coll, name='LinkDownloader.app', icon='app/icon.icns', bundle_identifier='com.tristan747.linkdownloader',
             version='2.7.0', info_plist={
                 'CFBundleName': '链接解析下载器',
                 'CFBundleDisplayName': '链接解析下载器',
                 'CFBundleShortVersionString': '2.7.0',
                 'CFBundleVersion': '2.7.0',
                 'CFBundlePackageType': 'APPL',
                 'LSMinimumSystemVersion': '12.0',
                 'LSApplicationCategoryType': 'public.app-category.utilities',
                 'NSHighResolutionCapable': True,
                 'CFBundleDevelopmentRegion': 'zh_CN',
                 'NSHumanReadableCopyright': 'GPL-3.0 · 原项目 MoyerZhang-Claude',
                 # 访问「文稿」「下载」「桌面」时显示软件名（没有沙盒，不需要额外授权）
                 'NSAppleEventsUsageDescription': '在登录网站时关闭软件自己打开的浏览器窗口。',
             })
