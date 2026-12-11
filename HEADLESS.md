# Headless CLI

Run link-downloader without the GUI, from a terminal, on Windows or Linux.

## Install (uv)

```sh
uv venv .venv
uv pip install --python .venv/bin/python -r requirements-headless.txt
# Windows PowerShell:
# uv venv .venv
# uv pip install --python .venv\Scripts\python.exe -r requirements-headless.txt
```

## Commands

Parse links out of arbitrary share text (safe metadata only — never raw info,
signed media URLs, cookies, or request headers):

```sh
python -m app.cli parse "watch this https://example.com/video"
python -m app.cli parse "https://example.com/a https://example.com/b" --json
python -m app.cli parse "https://example.com/v" --json --timeout 60
```

Download exactly one video (text may contain the URL among other words):

```sh
python -m app.cli download "https://example.com/v" --output-dir ./Downloads
python -m app.cli download "https://example.com/v" --quality 1080p-h264 --json
python -m app.cli download "https://example.com/v" --audio-only
python -m app.cli download "https://example.com/v" --save-cover
```

## JSON shape

`parse --json` prints one object on stdout:

```json
{"command": "parse", "results": [
  {"url": "https://example.com/v", "kind": "video", "title": "...",
   "platform": "YouTube", "uploader": "...", "duration": 61.0,
   "quality_options": [{"index": 0, "tag": "1080p-h264", "label": "1080p",
     "kind": "video", "res": 1080, "size": 12345}]}
]}
```

A result's `kind` is `video`, `collection` (a playlist/collection listing with
`entries`), or `error` (core-produced message only). `download --json` always
prints the full shape — on success, on errors, and on interruption:

```json
{"command": "download", "url": "https://example.com/v", "title": "...",
 "selected": {"index": 0, "tag": "1080p-h264", "label": "1080p",
   "kind": "video", "res": 1080, "size": 12345},
 "status": "done", "paths": ["/path/to/file.mp4"], "bytes": 12345,
 "error": "", "exit_code": 0}
```

All of `command`, `url`, `title`, `selected`, `status`, `paths`, `bytes`,
`error`, and `exit_code` are present in every `download --json` document;
on error/interruption they carry the defaults (`url` may be `null`,
`title`/`error` may be empty, `selected` may be `null`, `status` is
`failed`/`canceled`, `paths`/`bytes` reflect any partial download).
An unknown-quality error additionally carries `valid_quality` (the list of
valid tags, also listed in the `error` text). `parse --json` errors before
any result (e.g. no URL found, interruption) print the consistent shape
`{"command": "parse", "results": [], "error": "...", "exit_code": N}`.
Parse and timeout failures preserve the real core message (URLs in messages
are redacted to `[url]` so no signed media URLs leak).

With `--json`, stdout contains only the final JSON document; all logs and
progress go to stderr. Human mode (no `--json`) prints concise lines.
Unexpected internal errors (e.g. a corrupt settings file) follow the same
contract: in `--json` mode the same parse/download error shape with
`exit_code` 1 on stdout, otherwise a one-line `error: ...` on stderr —
never a traceback. JSON is emitted with `ensure_ascii=True`, so stdout is
pure ASCII and encodable on non-UTF8 Windows consoles.

## Quality selection

- `best` (default): the first video option; falls back to the first option.
- An exact, case-insensitive tag or label: `--quality 1080p-h264`.
- `--audio-only`: first audio option; an explicit video quality together with
  `--audio-only` is rejected as a usage error (exit 2).
- An unknown quality fails before any download starts and lists the valid tags
  (in the `error` text and as `valid_quality` in `download --json`).

## Playlists

Playlists/collections can be listed with `parse` but downloading them is not
supported in v1; `download` rejects them.

## Output directory and timeout (persistent output)

`--output-dir` defaults to the `LINKDL_DOWNLOAD_DIR` environment variable,
then to `~/Downloads/link-downloader`. Downloaded files and resumable `.part`
partials are kept there. `--timeout` (parse timeout, seconds) defaults to the
`LINKDL_PARSE_TIMEOUT` environment variable, then 120.

Exit codes: 0 ok, 1 failure, 2 usage error, 130 interrupted (Ctrl-C).

## Timeout and Ctrl-C: what is bounded, and what is not

`--timeout` bounds how long the CLI waits for parse results: all URLs in
one `parse` invocation share a single monotonic deadline computed at
submission time, so the total wait is at most `--timeout` seconds rather
than per-URL. Likewise, Ctrl-C during a download cancels the task and the
CLI then waits for the worker's actual terminal state before reporting
status/paths/bytes (130 is reported only if the real terminal status is
`canceled`).

These bounds apply to *result delivery*: the CLI will not wait longer than
the deadline to produce its JSON/human result. They do **not** guarantee
prompt process exit. The underlying yt-dlp parser runs on a core
`ThreadPoolExecutor`; Python joins executor threads at interpreter exit,
so a hung parser thread (e.g. a stuck network extraction) can delay
process termination beyond the timeout or Ctrl-C even though the result
has already been delivered or abandoned. Parser shutdown is
non-blocking (`wait=False, cancel_futures=True`) and the CLI does not (and
in this CLI-only change, must not) modify the core's threading model to
force-kill such a thread. In short: timeout/Ctrl-C bound how long you
wait for an answer, not how long a hung upstream thread can keep the
process alive at exit.

## Out of scope

The headless CLI covers video links only. Cloud-drive (网盘) links, Telegram
chats, and torrent/magnet links are handled by the GUI app, not here.
