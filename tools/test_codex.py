"""Smoke test the installed plugin against a local audio fixture."""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import wave

script = Path(sys.argv[1]).resolve() / "skills/link-downloader/download.py"
with tempfile.TemporaryDirectory() as tmp:
    src = Path(tmp) / "sample.wav"
    with wave.open(str(src), "wb") as f:
        f.setparams((1, 2, 8000, 0, "NONE", ""))
        f.writeframes(bytes(16000))
    handler = partial(SimpleHTTPRequestHandler, directory=tmp)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/sample.wav"

        def run(action, text):
            return json.loads(subprocess.check_output(
                [sys.executable, script, action, "--text", text], cwd=tmp, timeout=30))

        assert run("links", f"分享 {url} {url} BV1xx411c7mD") == [
            url, "https://www.bilibili.com/video/BV1xx411c7mD"]
        assert run("info", url)["ext"] == "wav"
        assert not (Path(tmp) / "downloads").exists()
        dest = Path(run("download", url)["files"][0])
        assert dest.parent == (Path(tmp) / "downloads").resolve()
        assert dest.read_bytes() == src.read_bytes()
        server.shutdown()
        print("PASS")
