from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from urllib.parse import urlparse
import yt_dlp

app = FastAPI(title="Personal Media Archiver API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class InfoRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    formatId: str | None = None
    format: str | None = None
    quality: str | None = None
    ext: str | None = None


def _validate_http_url(raw_url: str) -> str:
    clean = (raw_url or "").strip()
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Enter a valid http:// or https:// media URL.")
    return clean


def _format_duration(seconds: int | float | None) -> str | None:
    if not seconds or seconds <= 0:
        return None
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


@app.get("/")
def health():
    return {"status": "ok"}


@app.post("/api/info")
def get_media_info(req: InfoRequest):
    url = _validate_http_url(req.url)
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to inspect media URL: {exc}")

    formats_out = []
    seen_labels = set()
    raw_formats = info.get("formats") or []

    # ১. সরাসরি সেরা অডিও+ভিডিও যুক্ত ফরম্যাট (Facebook/Direct MP4-এর জন্য সবচেয়ে নির্ভরযোগ্য)
    formats_out.append({
        "formatId": "best[ext=mp4]/best",
        "label": "Best Video + Audio (MP4)",
        "ext": "mp4",
        "mediaType": "VIDEO",
        "mimeType": "video/mp4",
        "sizeBytes": -1,
    })
    seen_labels.add("Best Video + Audio (MP4)")

    # ২. অন্যান্য ভিডিও+অডিও যুক্ত ফরম্যাটগুলো বের করা (Facebook-এর unknown codec সহ)
    progressive_video = [
        f for f in raw_formats
        if f.get("url")
        and f.get("vcodec") != "none"
        and f.get("acodec") != "none"
        and f.get("ext") in ("mp4", "webm")
    ]
    progressive_video.sort(key=lambda x: x.get("height") or 0, reverse=True)

    for f in progressive_video:
        height = f.get("height")
        ext = (f.get("ext") or "mp4").lower()
        fmt_note = f.get("format_note") or ""
        if height:
            label = f"{height}p {ext.upper()}"
        elif fmt_note:
            label = f"{fmt_note} ({ext.upper()})"
        else:
            label = f"Video ({ext.upper()})"

        if label in seen_labels:
            continue
        seen_labels.add(label)
        formats_out.append({
            "formatId": str(f.get("format_id")),
            "label": label,
            "ext": ext,
            "mediaType": "VIDEO",
            "mimeType": "video/webm" if ext == "webm" else "video/mp4",
            "sizeBytes": f.get("filesize") or f.get("filesize_approx") or -1,
        })

    # ৩. শুধু অডিও ফরম্যাট (যদি ইউজার শুধু অডিও নামাতে চায়)
    audio_only = [
        f for f in raw_formats
        if f.get("url")
        and f.get("vcodec") == "none"
        and f.get("acodec") not in (None, "none")
    ]
    audio_only.sort(key=lambda x: x.get("abr") or 0, reverse=True)
    if audio_only:
        best_audio = audio_only[0]
        ext = (best_audio.get("ext") or "m4a").lower()
        formats_out.append({
            "formatId": str(best_audio.get("format_id")),
            "label": f"Audio Only ({ext.upper()})",
            "ext": ext,
            "mediaType": "AUDIO",
            "mimeType": "audio/mpeg" if ext == "mp3" else ("audio/webm" if ext == "webm" else "audio/mp4"),
            "sizeBytes": best_audio.get("filesize") or best_audio.get("filesize_approx") or -1,
        })

    return {
        "title": info.get("title") or "Media Stream",
        "author": info.get("uploader") or info.get("channel") or urlparse(url).netloc,
        "thumbnail": info.get("thumbnail"),
        "durationLabel": _format_duration(info.get("duration")),
        "formats": formats_out[:6],
    }


@app.post("/api/download")
def get_download_url(req: DownloadRequest):
    url = _validate_http_url(req.url)
    requested_id = req.formatId or req.format or "best[ext=mp4]/best"
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "format": requested_id,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not resolve download link: {exc}")

    direct_url = info.get("url")
    if not direct_url:
        for f in info.get("formats") or []:
            if str(f.get("format_id")) == str(requested_id) and f.get("url"):
                direct_url = f["url"]
                break

    if not direct_url:
        raise HTTPException(status_code=404, detail="No direct stream URL returned for the chosen format.")

    return {"downloadUrl": direct_url}
    
