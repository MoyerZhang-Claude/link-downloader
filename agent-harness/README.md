# CLI-Anything: Link Downloader

This harness exposes the existing Link Downloader parser, download manager, and Go `pan-engine` through an agent-friendly CLI. It reuses the app's real backends; it does not duplicate site extraction or transfer logic.

## Install for development

From the repository root, with the project environment installed:

```bash
python -m pip install -e agent-harness
cli-anything-link-downloader --help
```

The CLI can also be run without installation:

```bash
PYTHONPATH=agent-harness python -m cli_anything.link_downloader --help
```

## Scope

- Video and gallery URLs: parse using `app.core.Parser`; download using `app.core.DownloadManager`.
- Cloud-drive, Telegram, magnet, and torrent URLs: detection and share metadata via the existing Go `pan-engine`.
- Download queue operations and authenticated operations are intentionally limited until explicit CLI interfaces are implemented.
- `--json` produces machine-readable output; human-readable output is the default.

See `../CLI-ANYTHING.md` for command reference, examples, architecture and current limitations.
