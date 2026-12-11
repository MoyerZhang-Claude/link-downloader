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
`entries`), or `error` (core-produced message only). `download --json` prints
`{"command": "download", "status", "paths", "bytes", "selected", "error", ...}`.

With `--json`, stdout contains only the final JSON document; all logs and
progress go to stderr. Human mode (no `--json`) prints concise lines.

## Quality selection

- `best` (default): the first video option; falls back to the first option.
- An exact, case-insensitive tag or label: `--quality 1080p-h264`.
- `--audio-only`: first audio option; an explicit video quality together with
  `--audio-only` is rejected.
- An unknown quality fails before any download starts and lists the valid tags.

## Playlists

Playlists/collections can be listed with `parse` but downloading them is not
supported in v1; `download` rejects them.

## Output directory and timeout (persistent output)

`--output-dir` defaults to the `LINKDL_DOWNLOAD_DIR` environment variable,
then to `~/Downloads/link-downloader`. Downloaded files and resumable `.part`
partials are kept there. `--timeout` (parse timeout, seconds) defaults to the
`LINKDL_PARSE_TIMEOUT` environment variable, then 120.

Exit codes: 0 ok, 1 failure, 2 usage error, 130 interrupted (Ctrl-C).

## Out of scope

The headless CLI covers video links only. Cloud-drive (网盘) links, Telegram
chats, and torrent/magnet links are handled by the GUI app, not here.
