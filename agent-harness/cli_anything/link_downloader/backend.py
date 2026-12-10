"""Adapters from Click commands to the existing parser/download/Go engine."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import core, core_update, pan, sysenv  # noqa: E402
from app.config import DATA, Settings, ffmpeg_tool  # noqa: E402


class BackendError(RuntimeError):
    pass


def jsonable(value: Any) -> Any:
    if is_dataclass(value):
        return {k: jsonable(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "__dict__"):
        return {k: jsonable(v) for k, v in vars(value).items() if not k.startswith("_")}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def settings_for(download_dir: str | None = None, proxy: str | None = None) -> Settings:
    settings = Settings.load()
    if download_dir:
        settings.download_dir = str(Path(download_dir).expanduser().resolve())
    if proxy is not None:
        settings.proxy = proxy
    Path(settings.download_dir).expanduser().mkdir(parents=True, exist_ok=True)
    return settings


class VideoSession:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.parser = core.Parser(lambda: settings, lambda level, message: self.events.put(("log", {
            "level": level, "message": message,
        })))
        self.manager = core.DownloadManager(lambda: settings, lambda task: self.events.put(("task", task)),
                                            lambda level, message: self.events.put(("log", {
                                                "level": level, "message": message,
                                            })))

    def parse(self, url: str, timeout: float = 300) -> dict:
        done = threading.Event()
        result: dict[str, Any] = {}

        def ok(_url, video):
            result["video"] = video
            done.set()

        def error(_url, message, raw):
            result["error"] = {"message": message, "raw": raw}
            done.set()

        self.parser.submit(url, ok, error, on_expand=lambda _url, collection: (
            result.update(collection=collection), done.set()), probe=False)
        if not done.wait(timeout):
            raise BackendError(f"解析超时（{timeout:g} 秒）：{url}")
        if "error" in result:
            raise BackendError(f"{result['error']['message']}: {result['error']['raw']}")
        if "collection" in result:
            raise BackendError("该链接返回播放列表/合集；CLI 暂不提供交互式选集，请传入单条视频链接")
        video = result["video"]
        return {
            "url": url,
            "title": video.title,
            "id": video.info.get("id"),
            "platform": video.platform,
            "duration": video.duration,
            "thumbnail": video.info.get("thumbnail"),
            "options": [jsonable(option) for option in video.options],
            "_video": video,
        }

    def download(self, parsed: dict, option_index: int = 0, timeout: float = 3600) -> dict:
        video = parsed["_video"]
        options = video.options
        if not 0 <= option_index < len(options):
            raise BackendError(f"清晰度序号无效；可选 0..{len(options) - 1}")
        task = core.DownloadTask(video, options[option_index], self.settings.download_dir,
                                 save_cover=self.settings.save_cover)
        task.save_subs = self.settings.save_subs
        task.save_danmaku = self.settings.save_danmaku
        completed = threading.Event()
        last_status = [None]

        def changed(updated):
            if updated is task:
                status = (task.status, task.progress, task.stage)
                if status != last_status[0]:
                    self.events.put(("progress", {
                        "status": task.status, "progress": task.progress,
                        "stage": task.stage, "speed": task.speed, "eta": task.eta,
                    }))
                    last_status[0] = status
                if task.status in (core.DONE, core.EXISTS, core.FAILED, core.CANCELED):
                    completed.set()

        self.manager.on_update = changed
        self.manager.add(task)
        if not completed.wait(timeout):
            task._stop = "pause"
            raise BackendError(f"下载等待超时（{timeout:g} 秒）；已请求暂停并保留可续传文件")
        result = {
            "id": task.id,
            "status": task.status,
            "path": task.filepath,
            "error": task.error,
            "size": os.path.getsize(task.filepath) if task.filepath and os.path.isfile(task.filepath) else 0,
            "quality": task.option.tag,
        }
        if task.status not in (core.DONE, core.EXISTS):
            raise BackendError(json.dumps(result, ensure_ascii=False))
        return result

    def close(self):
        self.parser.pool.shutdown(wait=False, cancel_futures=True)


class PanSession:
    """Owns the real Go engine process and sends its documented JSON-line protocol."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.events: queue.Queue[dict] = queue.Queue()
        self.proc: subprocess.Popen | None = None
        engine = pan.engine_path()
        if not os.path.isfile(engine):
            raise BackendError(f"找不到网盘引擎：{engine}（先运行 scripts/build_macos.sh）")
        Path(DATA).mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            [engine, "-data", str(Path(DATA) / "pan"), "-download", settings.download_dir,
             "-app-version", core_update.APP_VERSION if hasattr(core_update, "APP_VERSION") else "2.7.0"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace", bufsize=1,
        )
        self._counter = 0
        self._lock = threading.Lock()
        self._pending: dict[int, queue.Queue] = {}
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        self._stderr = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr.start()
        self._ready: queue.Queue = queue.Queue(maxsize=1)
        try:
            event = self.events.get(timeout=15)
        except queue.Empty as exc:
            self.close()
            raise BackendError("网盘引擎启动超时") from exc
        if event.get("event") == "fatal":
            self.close()
            raise BackendError(str(event.get("data")))
        if event.get("event") != "ready":
            self.close()
            raise BackendError(f"网盘引擎未就绪：{event}")

    def _read(self):
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "id" in message:
                waiter = self._pending.get(int(message["id"]))
                if waiter:
                    waiter.put(message)
            else:
                self.events.put(message)

    def _read_stderr(self):
        assert self.proc and self.proc.stderr
        for line in self.proc.stderr:
            text = line.rstrip()
            if text:
                self.events.put({"event": "log", "data": text})

    def call(self, method: str, params: dict | None = None, timeout: float = 60):
        if not self.proc or self.proc.poll() is not None:
            raise BackendError("网盘引擎已退出")
        with self._lock:
            self._counter += 1
            request_id = self._counter
            waiter: queue.Queue = queue.Queue(maxsize=1)
            self._pending[request_id] = waiter
        try:
            assert self.proc.stdin
            self.proc.stdin.write(json.dumps({"id": request_id, "method": method, "params": params or {}},
                                             ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
            try:
                response = waiter.get(timeout=timeout)
            except queue.Empty as exc:
                raise BackendError(f"{method} 请求超时") from exc
            if response.get("error"):
                raise BackendError(str(response["error"]))
            return response.get("result")
        finally:
            self._pending.pop(request_id, None)

    def open_share(self, link: dict, timeout: float = 180):
        return self.call("openShare", {"link": link, "pwd": link.get("pwd", "")}, timeout=timeout)

    def close(self):
        if not self.proc or self.proc.poll() is not None:
            return
        try:
            assert self.proc.stdin
            self.proc.stdin.write(json.dumps({"id": 0, "method": "shutdown", "params": {}}) + "\n")
            self.proc.stdin.flush()
            self.proc.wait(timeout=8)
        except Exception:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def log_message(message: dict, json_mode: bool):
    if json_mode:
        print(json.dumps(message, ensure_ascii=False))
    else:
        event = message.get("event", "event")
        print(f"[{event}] {message.get('data', '')}", file=sys.stderr)
