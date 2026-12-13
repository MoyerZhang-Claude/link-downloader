import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if getattr(sys, 'frozen', False):
    # 打包版：如果在设置里更新过解析内核，优先使用 core_update 文件夹里的新版本
    # （CLI 与 GUI 两条路径都适用，必须在 --cli 分发之前安装好。）
    from app import core_update
    core_update.install_override()


def _cli_dispatch(argv):
    """``LinkDownloader.exe --cli ...`` -> (prog, args_after_--cli) or None.

    Only an exact ``--cli`` as the first argument selects CLI mode, so
    every existing GUI / ``--selftest`` invocation is untouched.
    ``prog`` keeps the exe name for argparse help/errors, e.g.
    ``LinkDownloader.exe --cli``.
    """
    if len(argv) > 1 and argv[1] == '--cli':
        # basename that also splits Windows '\' separators (tests run
        # on POSIX, the exe runs on Windows).
        prog = argv[0].replace('\\', '/').rsplit('/', 1)[-1] if argv and argv[0] else 'LinkDownloader.exe'
        return (f'{prog} --cli', list(argv[2:]))
    return None


def _prepare_cli_stdio():
    """Return (stdout, stderr) for CLI mode, preparing them first if needed.

    Frozen Win32 (windowed exe): build usable streams around the
    inherited OS handles / attached parent console -- see
    ``app.cli_stdio``.  Source runs: keep the interpreter's streams;
    ``app.cli.main`` reconfigures them to UTF-8 when supported.
    Assigned to ``sys.stdout``/``sys.stderr`` so argparse help/errors
    also land on the prepared streams.  Never called on the GUI path.
    """
    if getattr(sys, 'frozen', False) and sys.platform == 'win32':
        from app.cli_stdio import prepare_windows_stdio

        out, err = prepare_windows_stdio()
        sys.stdout, sys.stderr = out, err
        return out, err
    return sys.stdout, sys.stderr


def run_cli(prog, cli_args):
    """CLI entry: stdio first, then app.cli.main -- nothing else.

    Deliberately no SingleInstance, no Qt/GUI import, and no devnull
    fallback here: streams are prepared (frozen Win32) or inherited
    (source) before dispatch, so output cannot go to the wrong place.
    """
    out, err = _prepare_cli_stdio()
    try:
        from app.cli import main as cli_main

        return cli_main(cli_args, stdout=out, stderr=err, prog=prog)
    finally:
        # Also runs for argparse's SystemExit (--help, usage errors):
        # flush the prepared streams while we can still see failures,
        # instead of relying on interpreter-shutdown flushing.
        if getattr(sys, 'frozen', False) and sys.platform == 'win32':
            from app.cli_stdio import flush_streams

            flush_streams(out, err)


# Frozen CLI dispatch FIRST: windowed-exe --cli must never pass through
# the GUI devnull-stdio block below (an initialization traceback there
# would be silently swallowed into devnull).  The GUI / --selftest
# paths fall through to the devnull block and the __main__ block below.
if __name__ == '__main__':
    _dispatch = _cli_dispatch(sys.argv)
    if _dispatch is not None:
        sys.exit(run_cli(*_dispatch))


# pythonw / 打包后的窗口程序没有控制台，给标准输出一个去处，避免第三方库写入时报错
# （仅 GUI 路径：--cli 已在上面分发走，不经过这里。）
if sys.stdout is None or sys.stderr is None:
    _devnull = open(os.devnull, 'w', encoding='utf-8')
    sys.stdout = sys.stdout or _devnull
    sys.stderr = sys.stderr or _devnull


def selftest(out_path, urls):
    """--selftest 输出文件 链接...：不启动界面，解析链接并把清晰度列表写入文件（排查打包问题用）。"""
    import threading
    from app import core
    from app.config import Settings, ffmpeg_dir
    settings = Settings.load()
    from app import core_update
    core.preload()
    lines = [f'ffmpeg: {ffmpeg_dir()}', f'yt-dlp: {core_update.current_version()}']
    lock = threading.Lock()
    done = threading.Semaphore(0)

    def ok(url, v):
        with lock:
            lines.append(f'OK [{v.platform}] {v.title[:60]} | ' + ' ; '.join(o.label for o in v.options))
        done.release()

    def err(url, msg, raw):
        with lock:
            lines.append(f'FAIL {url} | {msg} | {raw[:300]}')
        done.release()

    parser = core.Parser(lambda: settings, lambda level, msg: None)
    for u in urls:
        parser.submit(u, ok, err, lambda url, subs: (lines.append(f'EXPAND {url} -> {len(subs)}'), done.release()))
    for _ in urls:
        done.acquire(timeout=300)
    # 解析 YouTube 时如果电脑上没有 JS 运行时，会先把 Deno 下载到数据目录：放在解析之后再看
    lines.insert(1, f'js runtimes: {core._js_runtimes()}')
    # 内置浏览器（网站登录、Cookie 刷新、资源嗅探都靠它）：无界面启动一次，通过调试端口读一遍 Cookie；再试一下登录信息的加解密
    try:
        from app import browser, proc_job, secure_store
        proc_job.install()
        if browser.available():
            lines.insert(2, f'browser: {browser.find_browser()[1]} ok, {len(browser.read_cookies())} cookies')
        else:
            lines.insert(2, 'browser: 没有找到 Edge / Chrome')
        browser.shutdown()
        blob = secure_store.protect(b'selftest')
        good = secure_store.unprotect(blob) == b'selftest' and b'selftest' not in blob
        lines.insert(3, f'secure store: {"ok" if good else "FAIL"}')
    except Exception as e:  # noqa: BLE001
        lines.insert(2, f'browser: FAIL {type(e).__name__}: {e}')
    with open(out_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


if __name__ == '__main__':
    # --cli was already dispatched (and exited) above; only the GUI /
    # --selftest paths reach here.
    if len(sys.argv) > 2 and sys.argv[1] == '--selftest':
        selftest(sys.argv[2], sys.argv[3:])
    else:
        from app.single_instance import SingleInstance
        instance = SingleInstance()
        try:
            if instance.primary:
                from app.gui import run
                run(instance)
        finally:
            instance.close()
