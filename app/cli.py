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
import os
import sys
import threading

from . import core
from .core import DownloadManager, DownloadTask, Parser

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_INTERRUPT = 130

TERMINAL = {core.DONE, core.EXISTS, core.FAILED, core.CANCELED}

# ---------------------------------------------------------------- helpers


class CLIError(Exception):
    def __init__(self, message, code=EXIT_FAIL):
        super().__init__(message)
        self.code = code


def _safe_text(text, limit=500):
    """Strip URLs (may carry signatures) and truncate an error message."""
    import re

    text = re.sub(r'https?://\S+', '[url]', str(text or '')).strip()
    return text if len(text) <= limit else text[: limit - 1] + '…'


def resolve_timeout(flag, env=None):
    env = os.environ if env is None else env
    if flag is not None:
        if flag <= 0:
            raise CLIError('--timeout must be a positive number of seconds', EXIT_USAGE)
        return float(flag)
    raw = env.get('LINKDL_PARSE_TIMEOUT')
    if raw:
        try:
            value = float(raw)
        except ValueError:
            raise CLIError(f'invalid LINKDL_PARSE_TIMEOUT: {raw!r}', EXIT_USAGE)
        if value <= 0:
            raise CLIError('LINKDL_PARSE_TIMEOUT must be a positive number', EXIT_USAGE)
        return value
    return 120.0


def resolve_output_dir(flag, env=None):
    env = os.environ if env is None else env
    path = flag or env.get('LINKDL_DOWNLOAD_DIR') or os.path.join(
        os.path.expanduser('~'), 'Downloads', 'link-downloader')
    return os.path.abspath(os.path.expanduser(path))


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


def _parse_one(parser, url, timeout, log):
    box, done = {}, threading.Event()

    def ok(_u, video):
        box.setdefault('r', _video_result(url, video))
        done.set()

    def err(_u, msg, _raw):
        box.setdefault('r', _error_result(url, msg))
        done.set()

    def expand(_u, col):
        box.setdefault('r', _collection_result(url, col))
        done.set()

    parser.submit(url, ok, err, expand, probe=False)
    if not done.wait(timeout):
        return _error_result(url, f'parse timed out after {timeout:.0f}s')
    return box['r']


def parse_text(text, timeout, log):
    urls = core.extract_urls(text)
    if not urls:
        raise CLIError('no URL found in input text', EXIT_USAGE)
    from .config import Settings

    settings = Settings.load()
    parser = _make_parser(settings, log)
    try:
        return [_parse_one(parser, u, timeout, log) for u in urls]
    finally:
        shutdown_parser(parser)


# ---------------------------------------------------------------- quality


def select_quality(options, quality, audio_only):
    """Resolve best / exact tag|label (case-insensitive) / audio-only. See spec."""
    if not options:
        raise CLIError('no downloadable quality options for this video')
    tags = ', '.join(o.tag for o in options)
    want = (quality or 'best').strip()
    if audio_only and want.lower() != 'best':
        opt = _match(options, want)
        if opt is None:
            raise CLIError(f'unknown quality: {quality!r} (valid: {tags})', EXIT_USAGE)
        if opt.kind != 'audio':
            raise CLIError('--audio-only conflicts with video quality '
                           f'{quality!r}; audio-only chooses the first audio option')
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
        raise CLIError(f'unknown quality: {quality!r} (valid: {tags})', EXIT_USAGE)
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
        print(json.dumps({'command': 'parse', 'results': results},
                         ensure_ascii=False, indent=2), file=out)
    else:
        _print_human(results, out)
    return EXIT_FAIL if any(r['kind'] == 'error' for r in results) else EXIT_OK


def cmd_download(args, out, err):
    timeout = resolve_timeout(args.timeout)
    output_dir = resolve_output_dir(args.output_dir)
    log = _stderr_log(err)
    payload = _download_json(args, output_dir, timeout, log)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=out)
    else:
        print(f"{payload['status']}: {payload['paths'][0] if payload['paths'] else '-'}", file=out)
    if payload['error']:
        print(f"error: {payload['error']}", file=err)
    return payload['exit_code']


def _stderr_log(err):
    def log(level, msg):
        print(msg, file=err)
    return log


def _download_json(args, output_dir, timeout, log):
    base = {'command': 'download', 'url': None, 'title': '', 'selected': None,
            'status': 'failed', 'paths': [], 'bytes': 0, 'error': '', 'exit_code': EXIT_FAIL}
    try:
        results = parse_text(args.text, timeout, log)
        if len(results) != 1:
            raise CLIError(f'download needs exactly one URL, found {len(results)}', EXIT_USAGE)
        result = results[0]
        base['url'] = result['url']
        base['title'] = result.get('title') or ''
        if result['kind'] != 'video':
            if result['kind'] == 'collection':
                raise CLIError('playlists/collections cannot be downloaded in this version; '
                               'lists can only be shown with parse', EXIT_USAGE)
            raise CLIError(f"parse failed: {result.get('error') or 'unknown error'}")
        # Obtain the live ParsedVideo object for the download manager.
        from .config import Settings

        settings = Settings.load()
        parser = _make_parser(settings, log)
        try:
            kind, value = _parse_live(parser, result['url'], timeout)
        finally:
            shutdown_parser(parser)
        if kind != 'video':
            raise CLIError('parse failed unexpectedly')
        option = select_quality(value.options, args.quality, args.audio_only)
        base['selected'] = _option_dict(value.options.index(option), option)
        task = DownloadTask(value, option, output_dir, save_cover=args.save_cover)
        on_terminal = threading.Event()

        def on_update(t):
            if t.status in TERMINAL:
                on_terminal.set()

        manager = DownloadManager(lambda: settings, on_update, log)
        manager.add(task)
        try:
            while not on_terminal.wait(0.5):
                pass
        except KeyboardInterrupt:
            manager.cancel(task)
            base['status'] = 'canceled'
            base['error'] = 'interrupted by user'
            base['exit_code'] = EXIT_INTERRUPT
            base['paths'] = _paths(task)
            base['bytes'] = task.downloaded
            return base
        base['status'] = task.status
        base['paths'] = _paths(task)
        base['bytes'] = task.downloaded
        base['error'] = _safe_text(task.error)
        base['exit_code'] = (EXIT_OK if task.status in (core.DONE, core.EXISTS)
                             else EXIT_INTERRUPT if task.status == core.CANCELED else EXIT_FAIL)
        return base
    except CLIError as e:
        base['error'] = _safe_text(str(e))
        base['exit_code'] = e.code
        # Invalid quality errors must list the valid tags.
        if 'unknown quality' in str(e):
            base['valid_quality'] = [o['tag'] for o in _last_options[0]]
        return base
    except KeyboardInterrupt:
        base['error'] = 'interrupted by user'
        base['exit_code'] = EXIT_INTERRUPT
        return base


_last_options = [[]]


def _parse_live(parser, url, timeout):
    box, done = {}, threading.Event()

    def ok(_u, video):
        box['r'] = ('video', video)
        done.set()

    def err(_u, msg, _raw):
        box['r'] = ('error', msg)
        done.set()

    def expand(_u, col):
        box['r'] = ('collection', col)
        done.set()

    parser.submit(url, ok, err, expand, probe=False)
    if not done.wait(timeout):
        return 'error', f'parse timed out after {timeout:.0f}s'
    _last_options[0] = ([{'tag': o.tag} for o in box['r'][1].options]
                        if box['r'][0] == 'video' else [])
    return box['r']


def _paths(task):
    paths = [task.filepath] if getattr(task, 'filepath', '') else []
    burned = getattr(task, 'burned_path', '') or ''
    if burned and burned not in paths:
        paths.append(burned)
    return paths


# ---------------------------------------------------------------- entry


def _build_parser():
    p = argparse.ArgumentParser(prog='app.cli', description='Headless link downloader')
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


def main(argv=None, stdout=None, stderr=None):
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    args = _build_parser().parse_args(argv)
    try:
        if args.command == 'parse':
            return cmd_parse(args, out, err)
        return cmd_download(args, out, err)
    except CLIError as e:
        if getattr(args, 'json', False):
            cmd = 'parse' if args.command == 'parse' else 'download'
            payload = {'command': cmd, 'results': [], 'error': _safe_text(str(e)),
                       'exit_code': e.code}
            if cmd == 'download':
                payload = {'command': 'download', 'url': None, 'title': '', 'selected': None,
                           'status': 'failed', 'paths': [], 'bytes': 0,
                           'error': _safe_text(str(e)), 'exit_code': e.code}
            print(json.dumps(payload, ensure_ascii=False, indent=2), file=out)
        else:
            print(f'error: {e}', file=err)
        return e.code
    except KeyboardInterrupt:
        if getattr(args, 'json', False):
            print(json.dumps({'command': args.command, 'error': 'interrupted by user',
                              'exit_code': EXIT_INTERRUPT}, ensure_ascii=False), file=out)
        else:
            print('interrupted', file=err)
        return EXIT_INTERRUPT


if __name__ == '__main__':
    sys.exit(main())
