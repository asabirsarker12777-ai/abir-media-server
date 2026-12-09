from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)

app = FastAPI(title="ABIR PLAYER Media Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
}


class InfoRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    format: str | None = None
    formatId: str | None = None
    quality: str | None = None
    ext: str | None = None


def _validate_http_url(raw_url: str) -> str:
    clean_url = (raw_url or "").strip()
    if not clean_url:
        raise HTTPException(status_code=400, detail="Enter a valid http:// or https:// media URL.")
    parsed = urlparse(clean_url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Enter a valid http:// or https:// media URL.")
    return clean_url


def _is_youtube_url(clean_url: str) -> bool:
    hostname = (urlparse(clean_url).hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return False
    return (
        hostname in YOUTUBE_HOSTS
        or hostname.endswith(".youtube.com")
        or hostname.endswith(".youtube-nocookie.com")
    )


def _format_duration(seconds: int | float | None) -> str | None:
    if seconds is None or seconds <= 0:
        return None
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _is_direct_http_format(fmt: dict[str, Any]) -> bool:
    url = str(fmt.get("url") or "").strip()
    if not url:
        return False
    protocol = str(fmt.get("protocol") or "").strip().lower()
    if protocol not in {"http", "https"}:
        return False
    ext = str(fmt.get("ext") or "").strip().lower()
    if ext in {"m3u8", "mpd"}:
        return False
    lower_path = url.lower().split("?", 1)[0]
    if lower_path.endswith(".m3u8") or lower_path.endswith(".mpd"):
        return False
    return True


def _video_codec_priority(fmt: dict[str, Any]) -> int:
    vcodec = str(fmt.get("vcodec") or "").strip().lower()
    if vcodec.startswith(("avc", "h264")):
        return 3
    if vcodec.startswith(("hvc", "hev", "h265", "hevc")):
        return 2
    if vcodec.startswith(("av01", "av1", "vp09", "vp9", "vp8")):
        return 0
    return 1


def _is_direct_video_container_for_mp4_mux(fmt: dict[str, Any]) -> bool:
    ext = str(fmt.get("ext") or "mp4").strip().lower()
    return ext in {"mp4", "m4v", "mov"}


STANDARD_QUALITIES = [144, 240, 360, 480, 540, 576, 720, 1080, 1440, 2160, 4320]
_RESOLUTION_RE = re.compile(r"^\s*(\d+)\s*[xX×]\s*(\d+)\s*$")


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value > 0:
        return int(round(value))
    return None


def _parse_resolution_pair(resolution: Any) -> tuple[int, int] | None:
    if not isinstance(resolution, str):
        return None
    match = _RESOLUTION_RE.match(resolution)
    if not match:
        return None
    w = int(match.group(1))
    h = int(match.group(2))
    if w > 0 and h > 0:
        return w, h
    return None


def _snap_to_standard_quality(value: int) -> int:
    if value <= 0:
        return 0
    nearest = min(STANDARD_QUALITIES, key=lambda std: abs(value - std))
    if abs(value - nearest) / nearest <= 0.05:
        return nearest
    return value


def get_quality_number(
    fmt: dict[str, Any],
    info: dict[str, Any],
    all_formats: list[dict[str, Any]],
) -> int:
    width = _positive_int(fmt.get("width"))
    height = _positive_int(fmt.get("height"))

    if width is not None and height is not None:
        raw_short = min(width, height)
        return _snap_to_standard_quality(raw_short)

    res_pair = _parse_resolution_pair(fmt.get("resolution"))
    if res_pair is not None:
        raw_short = min(res_pair[0], res_pair[1])
        return _snap_to_standard_quality(raw_short)

    if height is not None:
        ref_w = _positive_int(info.get("width"))
        ref_h = _positive_int(info.get("height"))

        if ref_w is None or ref_h is None:
            for candidate in all_formats:
                cw = _positive_int(candidate.get("width"))
                ch = _positive_int(candidate.get("height"))
                if cw is not None and ch is not None:
                    ref_w, ref_h = cw, ch
                    break

        if ref_w is not None and ref_h is not None:
            if ref_h > ref_w:
                raw_short = int(round(height * ref_w / ref_h))
            else:
                raw_short = height
            return _snap_to_standard_quality(raw_short)

        if height in {960, 1024, 1280, 1920} or (height > 1000 and height != 1080):
            raw_short = int(round(height * 9 / 16))
            return _snap_to_standard_quality(raw_short)

        return _snap_to_standard_quality(height)

    return 0


def _build_format_options(info: dict[str, Any]) -> list[dict[str, Any]]:
    raw_formats = info.get("formats") or []
    options: list[dict[str, Any]] = []
    seen_labels: set[str] = set()

    for fmt in raw_formats:
        logging.info(
            "Raw format: format_id=%s ext=%s protocol=%s vcodec=%s acodec=%s width=%s height=%s resolution=%s tbr=%s",
            fmt.get("format_id"),
            fmt.get("ext"),
            fmt.get("protocol"),
            fmt.get("vcodec"),
            fmt.get("acodec"),
            fmt.get("width"),
            fmt.get("height"),
            fmt.get("resolution"),
            fmt.get("tbr"),
        )

    video_exts = {"mp4", "m4v", "mov", "webm", "mkv", "3gp"}
    audio_exts = {"m4a", "mp3", "aac", "opus", "ogg", "wav", "flac"}

    # Audio-only formats (also used to pick the best audio stream for video-only options)
    audio_formats = [
        f for f in raw_formats
        if f.get("url")
        and (
            (f.get("vcodec") == "none" and f.get("acodec") not in {None, "none"})
            or (
                f.get("vcodec") in {None, "none"}
                and str(f.get("ext") or "").strip().lower() in audio_exts
            )
        )
    ]
    direct_audio_formats = [f for f in audio_formats if _is_direct_http_format(f)]
    direct_audio_formats.sort(
        key=lambda f: (
            1 if (f.get("ext") or "").lower() in {"m4a", "mp4"} else 0,
            f.get("abr") or f.get("tbr") or 0,
        ),
        reverse=True,
    )
    best_audio_url: str | None = (
        str(direct_audio_formats[0].get("url"))
        if direct_audio_formats and direct_audio_formats[0].get("url")
        else None
    )

    # Combined video + audio formats (including progressive MP4s like Facebook sd/hd where vcodec/acodec may be None)
    video_formats = [
        f for f in raw_formats
        if f.get("url")
        and (
            (f.get("vcodec") not in {None, "none"} and f.get("acodec") not in {None, "none"})
            or (
                f.get("vcodec") is None
                and f.get("acodec") is None
                and str(f.get("ext") or "").strip().lower() in video_exts
                and _is_direct_http_format(f)
            )
            or (
                f.get("vcodec") not in {None, "none"}
                and f.get("acodec") is None
                and str(f.get("format_id") or "").strip().lower() in {"hd", "sd"}
                and str(f.get("ext") or "").strip().lower() in video_exts
                and _is_direct_http_format(f)
            )
        )
    ]
    video_formats.sort(
        key=lambda f: (
            get_quality_number(f, info, raw_formats),
            1 if str(f.get("format_id") or "").strip().lower() == "hd" else 0,
            _video_codec_priority(f),
            f.get("tbr") or 0,
        ),
        reverse=True,
    )

    for fmt in video_formats:
        short_side = get_quality_number(fmt, info, raw_formats)
        ext = (fmt.get("ext") or "mp4").lower()
        fmt_id_lower = str(fmt.get("format_id") or "").strip().lower()
        if short_side > 0:
            label = f"{short_side}p {ext.upper()}"
        elif fmt_id_lower == "hd":
            label = f"HD {ext.upper()}"
        elif fmt_id_lower == "sd":
            label = f"SD {ext.upper()}"
        else:
            label = f"Video {ext.upper()}"
        logging.info(
            "Video format: format_id=%s vcodec=%s width=%s height=%s resolution=%s label=%s",
            fmt.get("format_id"),
            fmt.get("vcodec"),
            fmt.get("width"),
            fmt.get("height"),
            fmt.get("resolution"),
            label,
        )
        if label in seen_labels:
            continue
        seen_labels.add(label)
        size_bytes = fmt.get("filesize") or fmt.get("filesize_approx") or -1
        options.append(
            {
                "formatId": str(fmt.get("format_id") or "best"),
                "label": label,
                "ext": ext,
                "mediaType": "video",
                "mimeType": f"video/{'webm' if ext == 'webm' else 'mp4'}",
                "downloadUrl": fmt.get("url"),
                "sizeBytes": int(size_bytes) if size_bytes else -1,
            }
        )

    # Direct video-only formats (e.g. Facebook / Instagram HD streams paired with best audioUrl).
    # Prefer H.264 (avc1) over HEVC and AV1/VP9, while keeping AV1/VP9 if H.264 is absent.
    video_only_formats = [
        f for f in raw_formats
        if f.get("vcodec") not in {None, "none"}
        and f.get("acodec") in {None, "none"}
        and _is_direct_http_format(f)
        and _is_direct_video_container_for_mp4_mux(f)
    ]
    video_only_formats.sort(
        key=lambda f: (
            get_quality_number(f, info, raw_formats),
            _video_codec_priority(f),
            1 if (f.get("ext") or "").lower() == "mp4" else 0,
            f.get("tbr") or 0,
        ),
        reverse=True,
    )

    for fmt in video_only_formats:
        short_side = get_quality_number(fmt, info, raw_formats)
        ext = (fmt.get("ext") or "mp4").lower()
        label = f"{short_side}p {ext.upper()}" if short_side > 0 else f"Video {ext.upper()}"
        logging.info(
            "Video format: format_id=%s vcodec=%s width=%s height=%s resolution=%s label=%s",
            fmt.get("format_id"),
            fmt.get("vcodec"),
            fmt.get("width"),
            fmt.get("height"),
            fmt.get("resolution"),
            label,
        )
        if label in seen_labels:
            continue
        seen_labels.add(label)
        size_bytes = fmt.get("filesize") or fmt.get("filesize_approx") or -1
        option_dict: dict[str, Any] = {
            "formatId": str(fmt.get("format_id") or "bestvideo"),
            "label": label,
            "ext": ext,
            "mediaType": "video",
            "mimeType": f"video/{'webm' if ext == 'webm' else 'mp4'}",
            "downloadUrl": fmt.get("url"),
            "sizeBytes": int(size_bytes) if size_bytes else -1,
        }
        if best_audio_url:
            option_dict["audioUrl"] = best_audio_url
        options.append(option_dict)

    # Audio-only formats
    audio_formats.sort(key=lambda f: (f.get("abr") or f.get("tbr") or 0), reverse=True)

    for fmt in audio_formats:
        ext = (fmt.get("ext") or "m4a").lower()
        abr = fmt.get("abr")
        label = f"Audio {int(abr)}kbps {ext.upper()}" if abr else f"Audio {ext.upper()}"
        if label in seen_labels:
            continue
        seen_labels.add(label)
        size_bytes = fmt.get("filesize") or fmt.get("filesize_approx") or -1
        mime = "audio/webm" if ext == "webm" else ("audio/mpeg" if ext == "mp3" else "audio/mp4")
        options.append(
            {
                "formatId": str(fmt.get("format_id") or "bestaudio"),
                "label": label,
                "ext": ext,
                "mediaType": "audio",
                "mimeType": mime,
                "downloadUrl": fmt.get("url"),
                "sizeBytes": int(size_bytes) if size_bytes else -1,
            }
        )

    if not options and info.get("url"):
        ext = (info.get("ext") or "mp4").lower()
        options.append(
            {
                "formatId": str(info.get("format_id") or "best"),
                "label": f"Direct {ext.upper()}",
                "ext": ext,
                "mediaType": "video",
                "mimeType": f"video/{ext}",
                "downloadUrl": info.get("url"),
                "sizeBytes": int(info.get("filesize") or info.get("filesize_approx") or -1),
            }
        )

    return options


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/info")
def get_media_info(request: InfoRequest) -> dict[str, Any]:
    clean_url = _validate_http_url(request.url)

    if _is_youtube_url(clean_url):
        raise HTTPException(
            status_code=403,
            detail=(
                "YouTube stream extraction and unauthorized downloads are not supported. "
                "YouTube content is subject to YouTube's Terms of Service and copyright rules."
            ),
        )

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 15,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(clean_url, download=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Unable to inspect media URL: {exc}") from exc

    if not isinstance(info, dict):
        raise HTTPException(status_code=404, detail="No media metadata found for this URL.")

    formats = _build_format_options(info)
    if not formats:
        raise HTTPException(status_code=404, detail="No downloadable formats found for this URL.")

    return {
        "title": info.get("title") or "Media Stream",
        "author": info.get("uploader") or info.get("channel") or "Media Server",
        "thumbnail": info.get("thumbnail"),
        "durationLabel": _format_duration(info.get("duration")),
        "formats": formats,
    }


@app.post("/api/download")
def get_download_url(request: DownloadRequest) -> dict[str, Any]:
    clean_url = _validate_http_url(request.url)

    if _is_youtube_url(clean_url):
        raise HTTPException(
            status_code=403,
            detail=(
                "Unauthorized YouTube downloading is unavailable. "
                "Play YouTube videos through the official YouTube app or an authorized source."
            ),
        )

    requested_format = (request.formatId or request.format or "best").strip() or "best"
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 15,
        "format": requested_format,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(clean_url, download=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Unable to resolve download URL: {exc}") from exc

    if not isinstance(info, dict):
        raise HTTPException(status_code=404, detail="Could not resolve download URL.")

    direct_url = info.get("url")
    if not direct_url:
        for fmt in info.get("formats") or []:
            if str(fmt.get("format_id") or "") == requested_format and fmt.get("url"):
                direct_url = fmt.get("url")
                break
        if not direct_url:
            for fmt in info.get("formats") or []:
                if fmt.get("url"):
                    direct_url = fmt.get("url")
                    break

    if not direct_url:
        raise HTTPException(status_code=404, detail="No direct download URL available.")

    return {
        "downloadUrl": direct_url,
        "title": info.get("title") or "Media Download",
        "ext": info.get("ext") or request.ext or "mp4",
        }
