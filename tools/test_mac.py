"""macOS 移植的自检：不打开界面，检查各平台差异点。

    .venv/bin/python tools/test_mac.py

全部通过退出码 0，有失败退出码 1。Windows 上也能跑（检查的是 Windows 的行为）。
"""
import os
import platform
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault('APPDATA', tempfile.mkdtemp(prefix='ld-mactest-'))

from app import config, hotkey, proc_job, secure_store, single_instance, sysenv  # noqa: E402

fails = []


def check(name, cond, detail=''):
    print(('PASS ' if cond else 'FAIL ') + name + (f'  ({detail})' if detail and not cond else ''))
    if not cond:
        fails.append(name)


def main():
    check('数据目录', os.path.isdir(config.DATA), config.DATA)
    if sysenv.IS_MAC and not os.environ.get('APPDATA'):
        check('数据目录在 ~/Library/Application Support', config.DATA.endswith(
            'Library/Application Support/VideoDownloader'), config.DATA)
    check('ffmpeg', bool(config.ffmpeg_tool('ffmpeg')), config.ffmpeg_tool('ffmpeg'))
    check('ffprobe', bool(config.ffmpeg_tool('ffprobe')), config.ffmpeg_tool('ffprobe'))

    # 登录信息加密：密文里看不到明文，能解回原文，改一个字节就解不开
    blob = secure_store.protect(b'secret-cookie=abc123')
    check('登录信息加密', blob[:4] == secure_store.MAGIC_KEYCHAIN if sysenv.IS_MAC else blob[:4] == secure_store.MAGIC,
          blob[:4])
    check('登录信息不落明文', b'abc123' not in blob)
    check('登录信息能解开', secure_store.unprotect(blob) == b'secret-cookie=abc123')
    bad = bytearray(blob)
    bad[-1] ^= 1
    try:
        secure_store.unprotect(bytes(bad))
        check('改过的密文解不开', False)
    except (OSError, ValueError):
        check('改过的密文解不开', True)

    # 全局快捷键：格式检查，再真的注册一次（不弹窗、不需要辅助功能权限）
    seq = config.default_hotkey()
    if sysenv.IS_MAC:
        check('macOS 快捷键格式', hotkey.mac_parse_ok('Cmd+Shift+L') and not hotkey.mac_parse_ok('L'))
    else:
        check('Windows 快捷键格式', hotkey.parse('Ctrl+Alt+D') is not None and hotkey.parse('D') is None)
    try:
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        hk = hotkey.GlobalHotkey(app)
        check(f'注册全局快捷键 {seq}', hk.register(seq))
        hk.unregister()
    except Exception as e:  # noqa: BLE001
        check('注册全局快捷键', False, f'{type(e).__name__}: {e}')

    # 单实例：同一份数据第二次启动拿不到锁，并通知第一个实例把窗口弹出来
    inst = single_instance.SingleInstance()
    check('单实例锁', inst.primary)
    import subprocess
    code = ('import os, sys; sys.path.insert(0, %r); from app.single_instance import SingleInstance as S; '
            'print(S().primary)' % ROOT)
    out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=os.environ, timeout=60)
    check('第二个实例退出', out.stdout.strip() == 'False', out.stdout + out.stderr[-300:])
    check('第二个实例唤醒了第一个', inst.activation_requested())
    inst.close()

    # 子进程跟着退出
    if sysenv.IS_MAC:
        import subprocess, time
        proc_job.install()
        p = subprocess.Popen(['sleep', '30'])
        time.sleep(0.2)
        proc_job.stop_all()
        check('退出时结束子进程', p.poll() is not None)

    print()
    print(f'{len(fails)} 个失败' if fails else '全部通过')
    return 1 if fails else 0


if __name__ == '__main__':
    if sys.platform not in ('darwin', 'win32'):
        print('这个自检只覆盖 macOS / Windows')
        sys.exit(0)
    os.chdir(ROOT)
    sys.exit(main())
