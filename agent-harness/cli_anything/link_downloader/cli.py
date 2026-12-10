"""Click CLI exposing Link Downloader's existing parsing/download backends."""

from __future__ import annotations

import json
from pathlib import Path

import click

from .backend import BackendError, PanSession, VideoSession, jsonable, settings_for


class Context:
    def __init__(self):
        self.json_mode = False
        self.settings = None


def emit(value, json_mode: bool):
    if json_mode:
        click.echo(json.dumps(jsonable(value), ensure_ascii=False))
    elif isinstance(value, str):
        click.echo(value)
    else:
        click.echo(json.dumps(jsonable(value), ensure_ascii=False, indent=2))


@click.group()
@click.option("--json", "json_mode", is_flag=True, help="Emit machine-readable JSON.")
@click.option("--download-dir", type=click.Path(path_type=Path), help="Download destination.")
@click.option("--proxy", default=None, help="HTTP(S) proxy URL.")
@click.pass_context
def main(ctx, json_mode, download_dir, proxy):
    """CLI-Anything harness for Link Downloader.

    Uses the same Python parser/download manager and Go pan-engine as the desktop app.
    """
    ctx.obj = Context()
    ctx.obj.json_mode = json_mode
    ctx.obj.settings = settings_for(str(download_dir) if download_dir else None, proxy)


@main.command()
@click.argument("url")
@click.option("--timeout", type=click.FloatRange(min=1), default=300.0, show_default=True)
@click.pass_obj
def parse(ctx, url, timeout):
    """Parse one video URL and list available formats (no download)."""
    session = VideoSession(ctx.settings)
    try:
        try:
            result = session.parse(url, timeout=timeout)
            video = {k: v for k, v in result.items() if not k.startswith("_")}
            emit(video, ctx.json_mode)
        except BackendError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


@main.command()
@click.argument("url")
@click.option("--format", "format_index", type=click.IntRange(min=0), default=None,
              help="Zero-based format index from `parse`.")
@click.option("--highest", is_flag=True, help="Explicitly choose format index 0.")
@click.option("--allow-download", is_flag=True, help="Confirm that this command may download the URL.")
@click.option("--save-cover/--no-save-cover", default=None, help="Save a separate cover image.")
@click.option("--save-subs/--no-save-subs", default=None, help="Download subtitles.")
@click.option("--save-danmaku/--no-save-danmaku", default=None, help="Download Bilibili danmaku.")
@click.option("--timeout", type=click.FloatRange(min=1), default=3600.0, show_default=True)
@click.pass_obj
def download(ctx, url, format_index, highest, allow_download, save_cover, save_subs, save_danmaku, timeout):
    """Parse and download one video URL.

    Network transfer is a side effect. Pass --allow-download explicitly to proceed.
    """
    if not allow_download:
        raise click.ClickException("下载会访问 URL 并写入文件。确认后请添加 --allow-download")
    if format_index is not None and highest:
        raise click.ClickException("--format 和 --highest 不能同时使用")
    if save_cover is not None:
        ctx.settings.save_cover = save_cover
    if save_subs is not None:
        ctx.settings.save_subs = save_subs
    if save_danmaku is not None:
        ctx.settings.save_danmaku = save_danmaku
    session = VideoSession(ctx.settings)
    try:
        try:
            parsed = session.parse(url, timeout=min(timeout, 300))
            if highest:
                format_index = 0
            if format_index is None:
                raise click.ClickException("请先用 parse 查看可选格式，然后传入 --format N；如要最高排序项，请显式传 --highest")
            if not ctx.json_mode:
                click.echo(f"{parsed['title']} — {parsed['platform']}")
                for index, option in enumerate(parsed["options"]):
                    click.echo(f"  {index}: {option['label']}")
            result = session.download(parsed, option_index=format_index, timeout=timeout)
            emit(result, ctx.json_mode)
        except BackendError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        session.close()


@main.group()
def pan():
    """Inspect cloud-drive / Telegram / magnet / torrent links through pan-engine."""


@pan.command("detect")
@click.argument("text")
@click.pass_obj
def pan_detect(ctx, text):
    """Detect supported share links in TEXT without opening them."""
    engine = PanSession(ctx.settings)
    try:
        try:
            result = engine.call("detect", {"text": text})
            emit(result, ctx.json_mode)
        except BackendError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        engine.close()


@pan.command("open")
@click.argument("url")
@click.option("--password", default="", help="Share password, if required.")
@click.option("--timeout", type=click.FloatRange(min=1), default=180.0, show_default=True)
@click.pass_obj
def pan_open(ctx, url, password, timeout):
    """Open one share and list its first-level entries.

    This command does not enqueue downloads. Authenticated provider operations may require
    an existing login in the app's shared data directory.
    """
    engine = PanSession(ctx.settings)
    try:
        try:
            links = engine.call("detect", {"text": url})
            candidates = links.get("shares", []) if isinstance(links, dict) else []
            if not candidates:
                raise BackendError("没有检测到支持的网盘 / Telegram / 磁力 / 种子链接")
            link = candidates[0]
            if password:
                link["pwd"] = password
            result = engine.open_share(link, timeout=timeout)
            emit({"link": link, "share": result}, ctx.json_mode)
        except BackendError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        engine.close()


@pan.command("tasks")
@click.pass_obj
def pan_tasks(ctx):
    """List current Go-engine tasks."""
    engine = PanSession(ctx.settings)
    try:
        try:
            emit(engine.call("listTasks"), ctx.json_mode)
        except BackendError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        engine.close()


@main.command()
@click.pass_obj
def formats(ctx):
    """Print a short guide to selecting a format index."""
    emit({
        "usage": "cli-anything-link-downloader download URL --format INDEX --allow-download (or --highest)",
        "indexing": "0-based; use the `parse` output and select the desired options[index]",
        "highest": "explicitly selects options[0]",
    }, ctx.json_mode)


if __name__ == "__main__":
    main()
