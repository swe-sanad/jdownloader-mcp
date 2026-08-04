"""yt-dlp backend — download from the video/social sites JDownloader's plugins
struggle with (actively-maintained extractors, e.g. TikTok/YouTube). Standalone:
needs no JDownloader connection. Used as a fallback/router alongside the JD tools.
"""
from __future__ import annotations

import os
from typing import Any

# Hosts yt-dlp handles better than JD — route these to yt-dlp, not JDownloader.
VIDEO_HOSTS = (
    "tiktok.", "youtube.", "youtu.be", "twitter.", "x.com", "instagram.",
    "facebook.", "fb.watch", "vimeo.", "twitch.", "dailymotion.", "reddit.",
    "redd.it", "soundcloud.", "bilibili.", "streamable.", "ok.ru", "rumble.",
    "twitch.tv", "kick.com", "snapchat.", "pinterest.",
)


def is_video_host(url: str) -> bool:
    """True if the URL is a site yt-dlp should handle (vs a JD hoster)."""
    u = str(url).lower()
    return any(h in u for h in VIDEO_HOSTS)


def default_dest() -> str:
    return os.path.join(os.path.expanduser("~"), "Downloads")


def ytdlp_download(url: str, dest: str | None = None, audio_only: bool = False,
                   cookies_from_browser: str | None = None,
                   cookies_file: str | None = None,
                   ydl_factory: Any = None) -> dict:
    """Download one URL via yt-dlp; return the resulting file path + metadata.
    Raises yt_dlp.utils.DownloadError on failure (the server guard turns that
    into a clean error dict).

    `cookies_from_browser` (chrome|firefox|edge|brave|chromium|opera|vivaldi):
    read that browser's cookies so private/login-gated content (your own TikTok
    videos, members-only posts, ...) is reachable. `ydl_factory` is the
    YoutubeDL class (swapped in tests).
    """
    import yt_dlp

    outdir = dest or default_dest()
    os.makedirs(outdir, exist_ok=True)
    opts: dict = {
        "paths": {"home": outdir},
        "outtmpl": "%(title).150B [%(id)s].%(ext)s",
        "restrictfilenames": True,
        "quiet": True, "no_warnings": True, "noprogress": True,
        "noplaylist": True,
    }
    if cookies_file:
        opts["cookiefile"] = cookies_file
    elif cookies_from_browser:
        opts["cookiesfrombrowser"] = (cookies_from_browser,)
    if audio_only:
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio",
                                   "preferredcodec": "mp3"}]
    factory = ydl_factory or yt_dlp.YoutubeDL
    with factory(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        reqs = info.get("requested_downloads") or []
        path = reqs[0].get("filepath") if reqs else ydl.prepare_filename(info)
        if audio_only and path:
            path = os.path.splitext(path)[0] + ".mp3"
    return {"downloaded": True, "backend": "ytdlp",
            "title": info.get("title"), "filepath": path,
            "ext": "mp3" if audio_only else info.get("ext"),
            "duration_s": info.get("duration")}
