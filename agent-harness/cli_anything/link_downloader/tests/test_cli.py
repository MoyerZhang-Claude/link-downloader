from click.testing import CliRunner

from cli_anything.link_downloader import cli


def test_help_lists_core_commands():
    result = CliRunner().invoke(cli.main, ["--help"])
    assert result.exit_code == 0
    assert "parse" in result.output
    assert "download" in result.output
    assert "pan" in result.output


def test_download_requires_explicit_confirmation(monkeypatch):
    monkeypatch.setattr(cli, "VideoSession", lambda _settings: (_ for _ in ()).throw(AssertionError("must not start")))
    result = CliRunner().invoke(cli.main, ["download", "https://example.invalid/video"])
    assert result.exit_code != 0
    assert "--allow-download" in result.output


def test_download_calls_existing_backend(monkeypatch, tmp_path):
    calls = {}

    class FakeSession:
        def __init__(self, _settings):
            pass

        def parse(self, url, timeout):
            calls["url"] = url
            calls["parse_timeout"] = timeout
            return {"title": "test", "platform": "test", "options": [{"label": "format 0"}], "_video": object()}

        def download(self, parsed, option_index, timeout):
            calls["download"] = (parsed["_video"], option_index, timeout)
            return {"status": "done", "path": str(tmp_path / "test.mp4")}

        def close(self):
            calls["closed"] = True

    monkeypatch.setattr(cli, "VideoSession", FakeSession)
    result = CliRunner().invoke(cli.main, [
        "--json", "--download-dir", str(tmp_path), "download", "https://example.invalid/video",
        "--allow-download", "--format", "0",
    ])
    assert result.exit_code == 0, result.output
    assert calls["url"] == "https://example.invalid/video"
    assert calls["download"][1] == 0
    assert calls["closed"] is True
    assert '"status": "done"' in result.output


def test_pan_open_reports_unrecognized_url(monkeypatch):
    class FakeSession:
        def __init__(self, _settings):
            pass

        def call(self, *_args, **_kwargs):
            return {"shares": []}

        def close(self):
            pass

    monkeypatch.setattr(cli, "PanSession", FakeSession)
    result = CliRunner().invoke(cli.main, ["pan", "open", "https://example.invalid/"])
    assert result.exit_code != 0
    assert "没有检测到" in result.output
