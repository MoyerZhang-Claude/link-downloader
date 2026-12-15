"""Codex adapter for Link Downloader (2026-12-15)."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.core import extract_urls


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["links", "info", "download"])
    parser.add_argument("--text", required=True)
    parser.add_argument("--output", type=Path, default=Path("downloads"))
    parser.add_argument("--audio", action="store_true")
    args = parser.parse_args()
    urls = extract_urls(args.text)
    if args.action == "links":
        return urls
    if len(urls) != 1:
        parser.error("请提供一个链接或 BV 号")
    from yt_dlp import YoutubeDL
    from app.extractors import register

    out = args.output.resolve()
    save = args.action == "download"
    opts = dict(quiet=True, noprogress=True, noplaylist=True, playlistend=1, overwrites=False,
                cachedir=False, socket_timeout=20, retries=2,
                paths={"home": str(out)}, outtmpl="%(title).100s [%(id)s].%(ext)s")
    if args.audio:
        opts["format"] = "bestaudio"
    with YoutubeDL(opts, auto_init=False) as ydl:
        register(ydl)
        data = ydl.extract_info(urls[0], download=False)
        if not data or data.get("_type", "video") != "video" or "entries" in data:
            raise ValueError("仅支持单条媒体，请使用具体的视频链接")
        result = {k: data.get(k) for k in ("title", "duration", "extractor", "ext")}
        if save:
            out.mkdir(parents=True, exist_ok=True)
            # Process the resolved item without re-fetching the page.
            item = ydl.process_ie_result(data, download=True)
            files = item.get("requested_downloads") or [item]
            paths = [Path(f["filepath"]).resolve() for f in files]
            if not paths or any(not p.is_relative_to(out) or not p.is_file()
                                or not p.stat().st_size for p in paths):
                raise ValueError("无法确认下载文件")
            result["files"] = list(map(str, paths))
        return result


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=True))
    except Exception as exc:
        sys.exit(str(exc))
