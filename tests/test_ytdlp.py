"""Unit tests for the yt-dlp backend + host router (mocked YoutubeDL)."""
from __future__ import annotations

from jdownloader_mcp.ytdlp import is_video_host, ytdlp_download


def test_is_video_host():
    assert is_video_host("https://www.tiktok.com/@x/video/123")
    assert is_video_host("https://youtu.be/abc")
    assert is_video_host("https://x.com/u/status/1")
    assert is_video_host("https://www.reddit.com/r/x/comments/y")
    assert not is_video_host("https://mega.nz/file/abc")
    assert not is_video_host("https://rapidgator.net/file/xyz")
    assert not is_video_host("https://example.com/big.zip")


class _FakeYDL:
    last_opts: dict = {}

    def __init__(self, opts):
        _FakeYDL.last_opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download):
        assert download is True
        return {"title": "Vid", "ext": "mp4", "id": "id1", "duration": 12,
                "requested_downloads": [{"filepath": "D:/dl/Vid [id1].mp4"}]}

    def prepare_filename(self, info):
        return "D:/dl/Vid.mp4"


def test_ytdlp_download_returns_path(tmp_path):
    out = ytdlp_download("https://tiktok.com/x", dest=str(tmp_path),
                         ydl_factory=_FakeYDL)
    assert out["downloaded"] is True and out["backend"] == "ytdlp"
    assert out["filepath"] == "D:/dl/Vid [id1].mp4"      # from requested_downloads
    assert out["title"] == "Vid" and out["ext"] == "mp4"


def test_ytdlp_download_audio_only_sets_mp3(tmp_path):
    out = ytdlp_download("https://youtu.be/x", dest=str(tmp_path),
                         audio_only=True, ydl_factory=_FakeYDL)
    assert _FakeYDL.last_opts["format"] == "bestaudio/best"
    assert _FakeYDL.last_opts["postprocessors"][0]["key"] == "FFmpegExtractAudio"
    assert out["ext"] == "mp3" and out["filepath"].endswith(".mp3")
