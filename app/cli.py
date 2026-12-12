"""Headless CLI: parse share text and download videos without the GUI.

Usage:
    python -m app.cli parse TEXT [--json] [--timeout SECONDS]
    python -m app.cli download TEXT --output-dir PATH [--quality TAG|LABEL|best]
        [--audio-only] [--save-cover] [--json] [--timeout SECONDS]

Output rules: --json writes only the final JSON document to stdout; all
progress/logs go to stderr. Result payloads contain safe metadata only -
never raw extractor info, signed media URLs, cookies or request headers.
"""
import argparse
import json
import math
import os
import sys
import threading
import time

from . import core
from .core import DownloadManager, DownloadTask, Parser

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_INTERRUPT = 130

TERMINAL = {core.DONE, core.EXISTS, core.FAILED, core.CANCELED}

# ---------------------------------------------------------------- helpers


class CLIError(Exception):
    def __init__(self, message, code=EXIT_FAIL, valid_quality=None):
        super().__init__(message)
        self.code = code
        # Structured (not substring-derived) list of valid quality tags,
        # populated for unknown-quality errors so callers can emit it
        # in JSON output without re-parsing the message text.
        self.valid_quality = list(valid_quality) if valid_quality is not None else None


def _safe_text(text, limit=500):
    """Strip URLs (may carry signatures) and truncate an error message."""
    import re

    text = re.sub(r'https?://\S+', '[url]', str(text or '')).strip()
    return text if len(text) <= limit else text[: limit - 1] + '…'


def resolve_timeout(flag, env=None):
    env = os.environ if env is None else env
    if flag is not None:
        try:
            value = float(flag)
        except (TypeError, ValueError):
            raise CLIError('--timeout must be a positive number of seconds', EXIT_USAGE)
        if not math.isfinite(value) or value <= 0:
            raise CLIError('--timeout must be a positive number of seconds', EXIT_USAGE)
        return value
    raw = env.get('LINKDL_PARSE_TIMEOUT')
    if raw:
        try:
            value = float(raw)
        except ValueError:
            raise CLIError(f'invalid LINKDL_PARSE_TIMEOUT: {raw!r}', EXIT_USAGE)
        if not math.isfinite(value) or value <= 0:
            raise CLIError('LINKDL_PARSE_TIMEOUT must be a positive number', EXIT_USAGE)
        return value
    return 120.0


def resolve_output_dir(flag, env=None, settings=None):
    """Download-dir precedence: --output-dir > LINKDL_DOWNLOAD_DIR >
    GUI Settings.download_dir > platform default (~/Downloads/link-downloader).

    ``settings`` is the already-loaded Settings object (loaded once per
    download); a settings object without a usable ``download_dir``
    falls through to the platform default.
    """
    env = os.environ if env is None else env
    if flag:
        return os.path.abspath(os.path.expanduser(flag))
    env_dir = env.get('LINKDL_DOWNLOAD_DIR') if env else None
    if env_dir:
        return os.path.abspath(os.path.expanduser(env_dir))
    settings_dir = getattr(settings, 'download_dir', None) if settings is not None else None
    if settings_dir:
        return os.path.abspath(os.path.expanduser(settings_dir))
    return os.path.abspath(os.path.join(
        os.path.expanduser('~'), 'Downloads', 'link-downloader'))


# ---------------------------------------------------------------- parsing


def _option_dict(index, opt):
    return {'index': index, 'tag': opt.tag, 'label': opt.label,
            'kind': opt.kind, 'res': opt.res, 'size': opt.size}


def _video_result(url, video):
    return {'url': url, 'kind': 'video', 'title': video.title,
            'platform': video.platform, 'uploader': video.uploader,
            'duration': video.duration,
            'quality_options': [_option_dict(i, o) for i, o in enumerate(video.options)]}


def _collection_result(url, col):
    entries = []
    for e in col.get('entries') or []:
        entries.append({'url': e.get('url') or '', 'title': e.get('title') or '',
                        'duration': e.get('duration'), 'id': e.get('id') or ''})
    return {'url': url, 'kind': 'collection', 'title': col.get('title') or '',
            'platform': col.get('platform') or '', 'collection_kind': col.get('kind') or '',
            'current': col.get('current', -1), 'entries': entries}


def _error_result(url, message):
    return {'url': url, 'kind': 'error', 'error': _safe_text(message)}


def _make_parser(settings, log):
    return Parser(lambda: settings, log, workers=2)


def shutdown_parser(parser):
    pool = getattr(parser, 'pool', None)
    if pool is None or not hasattr(pool, 'shutdown'):
        return
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        pool.shutdown(wait=False)


def _submit_parse(parser, url):
    """Submit one URL to the parser without waiting for its result.

    Returns (box, done): box is filled by the callbacks with
    'kind' ('video'/'collection'/'error') and 'value' (the live
    ParsedVideo / collection dict / original error message), and
    done is set when a callback fires. The original error message
    is retained verbatim in box['value'] (sanitisation happens
    only when serialising for output).
    """
    box, done = {}, threading.Event()

    def ok(_u, video):
        box.setdefault('kind', 'video')
        box.setdefault('value', video)
        done.set()

    def err(_u, msg, _raw):
        box.setdefault('kind', 'error')
        box.setdefault('value', msg)
        done.set()

    def expand(_u, col):
        box.setdefault('kind', 'collection')
        box.setdefault('value', col)
        done.set()

    parser.submit(url, ok, err, expand, probe=False)
    return box, done


def _outcome_result(url, box, done, timeout, clock=time.monotonic, deadline=None):
    """Wait for one submitted parse and build its safe serialized result.

    ``deadline`` (monotonic) optionally bounds this wait together with
    sibling waits from the same batch: the effective wait is the time
    remaining until the shared deadline, clamped at zero. Without it,
    a fresh deadline of ``timeout`` seconds from now is used.
    """
    if deadline is None:
        deadline = clock() + timeout
    remaining = max(0.0, deadline - clock())
    if not done.wait(remaining):
        message = f'parse timed out after {timeout:g}s'
        return {'kind': 'error', 'value': message,
                'result': _error_result(url, message)}
    kind, value = box['kind'], box['value']
    if kind == 'video':
        result = _video_result(url, value)
    elif kind == 'collection':
        result = _collection_result(url, value)
    else:
        result = _error_result(url, value)
    return {'kind': kind, 'value': value, 'result': result}


def _parse_all(parser, urls, timeout, clock=time.monotonic):
    """Submit ALL URLs first, then wait for each result in order.

    Submitting everything up front is what makes multi-URL parsing
    concurrent: the parser's worker pool can work on every URL while
    we wait, instead of serialising submit+wait per URL.

    One monotonic deadline is computed at submission time and shared
    by every wait, so the total wait is bounded by ``timeout`` rather
    than by ``len(urls) * timeout``.
    """
    deadline = clock() + timeout
    pending = []
    for url in urls:  # submit everything before waiting on anything
        box, done = _submit_parse(parser, url)
        pending.append((url, box, done))
    return [_outcome_result(url, box, done, timeout, clock=clock, deadline=deadline)
            for url, box, done in pending]


def _parse_single(parser, url, timeout):
    """One extraction for a single URL: live value + serialized result."""
    box, done = _submit_parse(parser, url)
    return _outcome_result(url, box, done, timeout)


def parse_text(text, timeout, log):
    urls = core.extract_urls(text)
    if not urls:
        raise CLIError('no URL found in input text', EXIT_USAGE)
    from .config import Settings

    settings = Settings.load()
    parser = _make_parser(settings, log)
    try:
        outcomes = _parse_all(parser, urls, timeout)
    finally:
        shutdown_parser(parser)
    return [outcome['result'] for outcome in outcomes]


# ---------------------------------------------------------------- quality


def select_quality(options, quality, audio_only):
    """Resolve best / exact tag|label (case-insensitive) / audio-only. See spec."""
    if not options:
        raise CLIError('no downloadable quality options for this video')
    tags = ', '.join(o.tag for o in options)
    valid_tags = [o.tag for o in options]
    want = (quality or 'best').strip()
    if audio_only and want.lower() != 'best':
        opt = _match(options, want)
        if opt is None:
            raise CLIError(f'unknown quality: {quality!r} (valid: {tags})', EXIT_USAGE,
                           valid_quality=valid_tags)
        if opt.kind != 'audio':
            raise CLIError('--audio-only conflicts with video quality '
                           f'{quality!r}; audio-only chooses the first audio option',
                           EXIT_USAGE)
        return opt
    if audio_only:
        for opt in options:
            if opt.kind == 'audio':
                return opt
        raise CLIError(f'no audio option available (valid: {tags})')
    if want.lower() == 'best':
        for opt in options:
            if opt.kind == 'video':
                return opt
        return options[0]
    opt = _match(options, want)
    if opt is None:
        raise CLIError(f'unknown quality: {quality!r} (valid: {tags})', EXIT_USAGE,
                       valid_quality=valid_tags)
    return opt


def _match(options, want):
    low = want.lower()
    for opt in options:
        if opt.tag.lower() == low or opt.label.lower() == low:
            return opt
    return None


# ---------------------------------------------------------------- download


# ---------------------------------------------------------------- commands


def _print_human(results, out):
    for r in results:
        if r['kind'] == 'video':
            print(f"{r['platform']} | {r['title']} | {r['uploader']} | "
                  f"{r['duration'] or 0:.0f}s", file=out)
            for o in r['quality_options']:
                print(f"  {o['index']}: {o['label']} [{o['kind']}]", file=out)
        elif r['kind'] == 'collection':
            print(f"{r['title']} (collection, {len(r['entries'])} entries)", file=out)
            for e in r['entries']:
                print(f"  {e['title']}", file=out)
        else:
            print(f"error: {r.get('error')}", file=out)


def cmd_parse(args, out, err):
    timeout = resolve_timeout(args.timeout)
    log = _stderr_log(err)
    results = parse_text(args.text, timeout, log)
    if args.json:
        # ensure_ascii=True (the default) keeps stdout pure ASCII so it
        # encodes on non-UTF8 Windows consoles (e.g. cp1252 / GBK).
        print(json.dumps({'command': 'parse', 'results': results},
                         ensure_ascii=True, indent=2), file=out)
    else:
        _print_human(results, out)
    return EXIT_FAIL if any(r['kind'] == 'error' for r in results) else EXIT_OK


def cmd_download(args, out, err):
    timeout = resolve_timeout(args.timeout)
    log = _stderr_log(err)
    # Output dir is resolved inside _download_json, after the single
    # per-download Settings.load(), so the GUI Settings.download_dir
    # fallback participates in the precedence chain.
    payload = _download_json(args, timeout, log)
    if args.json:
        print(json.dumps(payload, ensure_ascii=True, indent=2), file=out)
    else:
        print(f"{payload['status']}: {payload['paths'][0] if payload['paths'] else '-'}", file=out)
    if payload['error']:
        print(f"error: {payload['error']}", file=err)
    return payload['exit_code']


def _stderr_log(err):
    def log(level, msg):
        # Core logs may carry signed URLs; never write them raw to stderr.
        print(_safe_text(msg), file=err)
    return log


def _download_payload(error='', exit_code=EXIT_FAIL, status='failed'):
    """The full download JSON shape; every field is always present."""
    return {'command': 'download', 'url': None, 'title': '', 'selected': None,
            'status': status, 'paths': [], 'bytes': 0,
            'error': error, 'exit_code': exit_code}


def _parse_payload(results, error='', exit_code=EXIT_OK):
    return {'command': 'parse', 'results': results,
            'error': error, 'exit_code': exit_code}


def _exit_code_for_status(status):
    if status in (core.DONE, core.EXISTS):
        return EXIT_OK
    if status == core.CANCELED:
        return EXIT_INTERRUPT
    return EXIT_FAIL


def _snapshot_download(base, task, interrupted=False):
    """Snapshot paths/bytes/status/error/exit from the task's real state.

    Must only be called after a terminal state has been reached, so the
    snapshot reflects the final outcome. 130 is used only when the real
    terminal status is CANCELED (actual cancel/interrupt); a completion
    that wins the race against Ctrl-C keeps its success exit code.
    """
    base['status'] = task.status
    base['paths'] = _paths(task)
    base['bytes'] = task.downloaded
    if interrupted and task.status == core.CANCELED:
        base['error'] = _safe_text(task.error) or 'interrupted by user'
    else:
        base['error'] = _safe_text(task.error)
    base['exit_code'] = _exit_code_for_status(task.status)
    return base


def _wait_for_terminal(task, manager, on_terminal, wait_slice=0.5):
    """Wait for the download's terminal state; return True if interrupted.

    On KeyboardInterrupt, cancel the task and then WAIT for the worker's
    actual terminal callback before returning, so callers snapshot the
    real final status/paths/bytes. A completion racing the interrupt
    (worker reaches DONE before honoring cancel) is observed as DONE.
    Further Ctrl-C presses during the drain re-issue cancel and keep
    waiting rather than abandoning the wait.
    """
    try:
        while not on_terminal.wait(wait_slice):
            pass
        return False
    except KeyboardInterrupt:
        manager.cancel(task)
        while True:
            try:
                if on_terminal.wait(wait_slice):
                    break
            except KeyboardInterrupt:
                manager.cancel(task)
        return True


def _download_json(args, timeout, log, settings=None):
    base = _download_payload()
    try:
        urls = core.extract_urls(args.text)
        if not urls:
            raise CLIError('no URL found in input text', EXIT_USAGE)
        if len(urls) != 1:
            raise CLIError(f'download needs exactly one URL, found {len(urls)}', EXIT_USAGE)
        url = urls[0]
        base['url'] = url
        # ONE extraction: the live ParsedVideo (for DownloadManager) and
        # its safe serialized result come from the same parse outcome.
        # Settings is loaded once per download (here) and reused for
        # the parser, the download manager, and the output-dir fallback.
        if settings is None:
            from .config import Settings

            settings = Settings.load()
        output_dir = resolve_output_dir(args.output_dir, settings=settings)
        parser = _make_parser(settings, log)
        try:
            outcome = _parse_single(parser, url, timeout)
        finally:
            shutdown_parser(parser)
        serialized = outcome['result']
        base['title'] = serialized.get('title') or ''
        if outcome['kind'] == 'collection':
            raise CLIError('playlists/collections cannot be downloaded in this version; '
                           'lists can only be shown with parse', EXIT_USAGE)
        if outcome['kind'] != 'video':
            # Preserve the real parse/timeout message from core.
            raise CLIError(str(outcome['value'] or 'unknown error'))
        value = outcome['value']
        base['title'] = value.title or base['title']
        option = select_quality(value.options, args.quality, args.audio_only)
        base['selected'] = _option_dict(value.options.index(option), option)
        task = DownloadTask(value, option, output_dir, save_cover=args.save_cover)
        on_terminal = threading.Event()

        def on_update(t):
            if t.status in TERMINAL:
                on_terminal.set()

        manager = DownloadManager(lambda: settings, on_update, log)
        manager.add(task)
        interrupted = _wait_for_terminal(task, manager, on_terminal)
        return _snapshot_download(base, task, interrupted=interrupted)
    except CLIError as e:
        base['error'] = _safe_text(str(e))
        base['exit_code'] = e.code
        # Unknown-quality errors carry the valid tags structurally.
        if getattr(e, 'valid_quality', None) is not None:
            base['valid_quality'] = list(e.valid_quality or [])
        return base
    except KeyboardInterrupt:
        base['status'] = 'canceled'
        base['error'] = 'interrupted by user'
        base['exit_code'] = EXIT_INTERRUPT
        return base


def _paths(task):
    paths = [task.filepath] if getattr(task, 'filepath', '') else []
    burned = getattr(task, 'burned_path', '') or ''
    if burned and burned not in paths:
        paths.append(burned)
    return paths


# ---------------------------------------------------------------- entry


def _build_parser(prog=None):
    p = argparse.ArgumentParser(prog=prog or 'app.cli', description='Headless link downloader')
    sub = p.add_subparsers(dest='command', required=True)
    pp = sub.add_parser('parse', help='parse URLs in TEXT (safe metadata only)')
    pp.add_argument('text')
    pp.add_argument('--json', action='store_true')
    pp.add_argument('--timeout', type=float, default=None)
    dp = sub.add_parser('download', help='download one video from TEXT')
    dp.add_argument('text')
    dp.add_argument('--output-dir', default=None)
    dp.add_argument('--quality', default=None)
    dp.add_argument('--audio-only', action='store_true')
    dp.add_argument('--save-cover', action='store_true')
    dp.add_argument('--json', action='store_true')
    dp.add_argument('--timeout', type=float, default=None)
    return p


def main(argv=None, stdout=None, stderr=None, prog=None):
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    # Streams exist by now (frozen Win32: prepared by main.py's CLI
    # dispatch; source runs: the interpreter's streams). Configure BOTH
    # as UTF-8/backslashreplace before any output or argparse error
    # handling, so CJK/emoji human output cannot fail on cp950/cp1252
    # consoles. Unsupported/None streams are skipped inside.
    try:
        from .cli_stdio import configure_stdio_utf8

        configure_stdio_utf8(out, err)
    except Exception:  # never let stream setup break the CLI contract
        pass
    args = _build_parser(prog=prog).parse_args(argv)
    try:
        if args.command == 'parse':
            return cmd_parse(args, out, err)
        return cmd_download(args, out, err)
    except CLIError as e:
        if getattr(args, 'json', False):
            if args.command == 'parse':
                payload = _parse_payload([], error=_safe_text(str(e)), exit_code=e.code)
            else:
                payload = _download_payload(error=_safe_text(str(e)), exit_code=e.code)
                if getattr(e, 'valid_quality', None) is not None:
                    payload['valid_quality'] = list(e.valid_quality or [])
            print(json.dumps(payload, ensure_ascii=True, indent=2), file=out)
        else:
            print(f'error: {e}', file=err)
        return e.code
    except KeyboardInterrupt:
        if getattr(args, 'json', False):
            if args.command == 'parse':
                payload = _parse_payload([], error='interrupted by user',
                                         exit_code=EXIT_INTERRUPT)
            else:
                payload = _download_payload(error='interrupted by user',
                                            exit_code=EXIT_INTERRUPT, status='canceled')
            print(json.dumps(payload, ensure_ascii=True, indent=2), file=out)
        else:
            print('interrupted', file=err)
        return EXIT_INTERRUPT
    except Exception as e:  # noqa: BLE001 - contract: never leak a traceback
        # Unexpected failures (e.g. corrupt Settings) must keep the
        # documented output contract: pure JSON + exit 1 in --json mode,
        # a one-line human error on stderr otherwise. No traceback.
        message = _safe_text(str(e)) or type(e).__name__
        if getattr(args, 'json', False):
            if args.command == 'parse':
                payload = _parse_payload([], error=message, exit_code=EXIT_FAIL)
            else:
                payload = _download_payload(error=message, exit_code=EXIT_FAIL)
            print(json.dumps(payload, ensure_ascii=True, indent=2), file=out)
        else:
            print(f'error: {message}', file=err)
        return EXIT_FAIL


if __name__ == '__main__':
    sys.exit(main())
