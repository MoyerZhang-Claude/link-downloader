# Headless CLI

Run link-downloader without the GUI, from a terminal. The headless CLI
covers **video links only**: cloud-drive (网盘) links, Telegram chats,
and torrent/magnet links are handled by the GUI app, not here.

There is no second executable and no POSIX launcher script: the CLI is
the same `LinkDownloader.exe` with `--cli` (packaged build), or the
project's `.venv-headless` Python run directly (source, Windows/POSIX).

## 1. Installed / portable exe (Windows)

Use the already-built `LinkDownloader.exe` (installed or portable zip,
same file the GUI uses) with `--cli` followed by the CLI arguments.
No window opens, no single-instance check runs:

```bat
LinkDownloader.exe --cli parse "watch this https://example.com/video"
LinkDownloader.exe --cli parse "https://example.com/a https://example.com/b" --json
LinkDownloader.exe --cli download "https://example.com/v" --output-dir ./Downloads
LinkDownloader.exe --cli download "https://example.com/v" --quality 1080p-h264 --json
```

`--cli` with no subcommand prints usage (exit 2). Everything after
`--cli` is passed to the CLI; `parse`/`download` work exactly as in
the source form below.

## 2. Windows source

Create the venv once (see [Setup](#setup-uv-python-312)), then invoke
the venv interpreter directly — this exact path, no activation needed:

```bat
.venv-headless\Scripts\python.exe -m app.cli parse "https://example.com/video"
.venv-headless\Scripts\python.exe -m app.cli parse "https://example.com/video" --json
.venv-headless\Scripts\python.exe -m app.cli download "https://example.com/v" --output-dir .\Downloads
.venv-headless\Scripts\python.exe -m app.cli download "https://example.com/v" --audio-only
.venv-headless\Scripts\python.exe -m app.cli download "https://example.com/v" --save-cover
```

## 3. POSIX source

No launcher script is provided yet; call the venv Python directly:

```sh
.venv-headless/bin/python -m app.cli parse "https://example.com/video"
.venv-headless/bin/python -m app.cli parse "https://example.com/video" --json
.venv-headless/bin/python -m app.cli download "https://example.com/v" --output-dir ./Downloads
```

## Setup (uv, Python 3.12)

Requires [uv](https://docs.astral.sh/uv/) and a Python 3.12
interpreter. Create the headless venv and install the pinned
headless-only dependencies (no PySide6 / Qt needed):

```sh
uv venv --python 3.12 .venv-headless
uv pip install --python .venv-headless/bin/python -r requirements-headless.txt
```

Windows (same, with the Windows interpreter path):

```bat
uv venv --python 3.12 .venv-headless
uv pip install --python .venv-headless\Scripts\python.exe -r requirements-headless.txt
```

`requirements-headless.txt` (pinned to match `requirements.txt`):

- `yt-dlp[default,curl-cffi]==2026.11.23`
- `yt-dlp-ejs==0.8.0`
- `curl_cffi==0.16.3`

External (not pip) requirements:

- **ffmpeg**: on Windows the exe/source looks for `ffmpeg.exe` in a
  `ffmpeg/` folder next to the program (`<app_root>\ffmpeg\ffmpeg.exe`);
  without it, formats that need merging/remuxing will fail. On POSIX
  source, the core / yt-dlp use the system `ffmpeg` and `ffprobe` from
  `PATH` — no bundled `ffmpeg/` folder is needed there.
- **JS runtime** (for YouTube signature/n-sig solving): Deno, Node,
  or Bun. Priority: the Deno downloaded on demand into the data
  directory (`%APPDATA%\VideoDownloader` on Windows) > program
  directory > system `PATH` (`deno`, `node`, `bun`). If no runtime is
  found, the first YouTube parse downloads Deno automatically
  (YouTube parsing may miss formats or fail until it is present).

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
never a traceback.

## Encoding (UTF-8 human output, ASCII JSON)

After the CLI streams exist, **both** stdout and stderr are configured
as UTF-8 with `errors='backslashreplace'` (for the frozen exe, the
streams are built around the inherited OS handles / attached parent
console — see `app/cli_stdio.py`; inherited handles are inspected
first, so subprocess pipes and file redirection keep working, and
`AttachConsole` is only called when those handles are unusable).
Human-mode titles, uploader names, and error lines containing CJK or
emoji therefore encode as UTF-8 bytes instead of raising
`UnicodeEncodeError` on cp950/cp1252 consoles — a successful parse
stays exit 0. Characters that still cannot be represented are emitted
as `\xNN`-style backslash escapes rather than failing the command.

`--json` output is unchanged: it is emitted with `ensure_ascii=True`,
so stdout is pure ASCII (valid JSON, `\uXXXX`-escaped) and encodes
identically on any console.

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

## Output directory and timeout

Download directory precedence (first match wins):

1. `--output-dir PATH` flag
2. `LINKDL_DOWNLOAD_DIR` environment variable
3. GUI `Settings.download_dir` (the download directory saved in app
   settings; Settings is loaded once per download and reused)
4. Platform default: `~/Downloads/link-downloader`

Downloaded files and resumable `.part` partials are kept there.
`--timeout` (parse timeout, seconds) defaults to the
`LINKDL_PARSE_TIMEOUT` environment variable, then 120.

Exit codes: 0 ok, 1 failure, 2 usage error, 130 interrupted (Ctrl-C).

## Interactive CMD: `start /wait`

`AttachConsole` (used by the windowed exe only when no usable console
handle was inherited) controls **where** output goes — which console
the process is attached to. It does **not** make the calling shell
wait for the CLI, propagate its exit code, or deliver Ctrl-C to it.

In an interactive `cmd.exe` window the windowed exe is started
asynchronously, so the prompt returns immediately and the exit code is
not available there. To wait for completion (and get the exit code in
`%ERRORLEVEL%`), launch it with `start /wait`:

```bat
start /wait LinkDownloader.exe --cli download "https://example.com/v" --output-dir .\Downloads
echo %ERRORLEVEL%
```

Any subprocess/pipe caller (Python `subprocess`, Node `child_process`,
`Start-Process -Wait -RedirectStandardOutput ...`) can call the exe
directly: the inherited stdout/stderr handles are used as-is and the
caller waits normally.

## PowerShell: keep the exe out of the last pipeline position

PowerShell decides how to run a native command from its PE header,
before it starts. For a GUI-subsystem exe (this one) that is the
**last** command in a pipeline, it runs it "in the background": it
does not wait, does not read the exe's output, and does not update
`$LASTEXITCODE` — even when you assign the output to a variable. So:

```powershell
$out = & .\LinkDownloader.exe --cli --help 2>&1     # $out is EMPTY, $LASTEXITCODE is stale
```

Add any downstream command and PowerShell waits, captures, and sets
`$LASTEXITCODE`:

```powershell
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()   # decode the exe's UTF-8 output
$out  = & .\LinkDownloader.exe --cli parse $url --json | Out-String
$code = $LASTEXITCODE
$data = $out | ConvertFrom-Json

# interactive use: wait for the output before the prompt returns
.\LinkDownloader.exe --cli --help 2>&1 | Out-Host
```

Include `2>&1` (or `2> file`) whenever stderr matters: a stream that
PowerShell does not redirect is passed as its own console handle,
which a GUI-subsystem child may not be able to use.

`| ForEach-Object { $_ }` keeps the output as an array of lines
instead of one string.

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
