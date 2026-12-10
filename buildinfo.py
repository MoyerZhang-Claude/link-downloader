"""打包时写进程序的两份清单（build.spec / build_macos.spec 共用）。

- build/ytdlp_version.txt：自带的 yt-dlp 版本（在线更新过的内核只有比它新时才用，见 app/core_update.py）
- build/bundled_deps.json：自带依赖库的版本（新内核要求的版本对不上时不安装）
"""
import os


def write(embed_root='.'):
    import yt_dlp.version as _ytv
    os.makedirs('build', exist_ok=True)
    with open('build/ytdlp_version.txt', 'w', encoding='utf-8') as f:
        f.write(_ytv.__version__)
    import json
    from importlib import metadata as _md
    deps = {}
    for name in ('curl-cffi', 'websockets', 'requests', 'urllib3', 'certifi', 'brotli', 'mutagen', 'pycryptodomex'):
        try:
            deps[name] = _md.version(name)
        except _md.PackageNotFoundError:
            if name == 'pycryptodomex':
                try:
                    deps[name] = _md.version('pycryptodome')
                except _md.PackageNotFoundError:
                    pass
    with open('build/bundled_deps.json', 'w', encoding='utf-8') as f:
        json.dump(deps, f)
    return 'build/ytdlp_version.txt', 'build/bundled_deps.json'
