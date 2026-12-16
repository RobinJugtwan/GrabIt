import os
import re
import uuid
import tempfile
import asyncio
from contextlib import contextmanager
from typing import List, Optional
from fastapi import FastAPI, HTTPException, BackgroundTasks, Query, Form
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import yt_dlp

app = FastAPI(title="GrabIt Web API", version="1.1.0")

# Enable CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
TEMP_DOWNLOAD_DIR = os.path.join(tempfile.gettempdir(), "grabit_downloads")
os.makedirs(TEMP_DOWNLOAD_DIR, exist_ok=True)


def get_server_cookie_file() -> Optional[str]:
    """Locate server-configured cookies.txt from Render secret file or local disk."""
    render_secret = "/etc/secrets/cookies.txt"
    local_cookie = os.path.join(BASE_DIR, "cookies.txt")
    if os.path.exists(render_secret):
        return render_secret
    if os.path.exists(local_cookie):
        return local_cookie
    return None


@contextmanager
def resolve_cookie_file(user_cookies: Optional[str] = None):
    """Provide a temporary cookie file path from user input, COOKIES_TXT env, or server file."""
    temp_cookie_path = None
    try:
        raw_cookies = (user_cookies or "").strip() or os.environ.get("COOKIES_TXT", "").strip()
        if raw_cookies:
            temp_cookie_path = os.path.join(TEMP_DOWNLOAD_DIR, f"cookies_{uuid.uuid4().hex}.txt")
            with open(temp_cookie_path, "w", encoding="utf-8") as f:
                f.write(raw_cookies)
            yield temp_cookie_path
            return

        yield get_server_cookie_file()
    finally:
        if temp_cookie_path and os.path.exists(temp_cookie_path):
            try:
                os.remove(temp_cookie_path)
            except Exception:
                pass


class InfoRequest(BaseModel):
    url: str
    cookies: Optional[str] = None


class BatchInfoRequest(BaseModel):
    urls: List[str]
    cookies: Optional[str] = None


def clean_filename(title: str) -> str:
    """Sanitize title for safe cross-platform filename."""
    cleaned = re.sub(r'[\\/*?:"<>|]', "", title)
    return cleaned.strip()[:100] or "media_file"


def format_duration(seconds: Optional[int]) -> str:
    if not seconds:
        return "Unknown"
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def is_youtube_url(url: str) -> bool:
    lowered = url.lower()
    return "youtube.com/" in lowered or "youtu.be/" in lowered


def build_ydl_opts(
    url: str,
    cookie_path: Optional[str],
    extra_opts: Optional[dict] = None,
    use_yt_mobile_fallback: bool = False,
) -> dict:
    """Build unified yt-dlp options without breaking non-YouTube extractors."""
    opts = {
        "quiet": True,
        "no_warnings": True,
    }
    if cookie_path:
        opts["cookiefile"] = cookie_path
    if use_yt_mobile_fallback and is_youtube_url(url):
        opts["extractor_args"] = {
            "youtube": {
                "player_client": ["ios", "android"]
            }
        }
    if extra_opts:
        opts.update(extra_opts)
    return opts


def run_ydl_with_fallback(url: str, cookie_path: Optional[str], extra_opts: dict, download: bool):
    """Run yt-dlp with clean defaults first, retrying YouTube with mobile client fallback if needed."""
    primary_opts = build_ydl_opts(url, cookie_path, extra_opts, use_yt_mobile_fallback=False)
    try:
        with yt_dlp.YoutubeDL(primary_opts) as ydl:
            return ydl.extract_info(url, download=download), ydl
    except Exception as primary_err:
        if is_youtube_url(url):
            fallback_opts = build_ydl_opts(url, cookie_path, extra_opts, use_yt_mobile_fallback=True)
            try:
                with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                    return ydl.extract_info(url, download=download), ydl
            except Exception:
                pass
        raise primary_err


def extract_media_info(url: str, user_cookies: Optional[str] = None):
    with resolve_cookie_file(user_cookies) as cookie_path:
        info, _ = run_ydl_with_fallback(
            url,
            cookie_path,
            {"skip_download": True, "extract_flat": False},
            download=False,
        )
        if not info:
            raise ValueError("Could not extract media info")

        # In case of playlist, pick the first video or summary
        if "entries" in info and info["entries"]:
            info = info["entries"][0]

        formats_available = []
        if "formats" in info:
            resolutions = set()
            for f in info["formats"]:
                h = f.get("height")
                if h and h not in resolutions and f.get("vcodec") != "none":
                    resolutions.add(h)
                    formats_available.append({
                        "format_id": f.get("format_id"),
                        "resolution": f"{h}p",
                        "height": h,
                        "ext": f.get("ext", "mp4"),
                        "filesize_approx": f.get("filesize") or f.get("filesize_approx")
                    })
            formats_available.sort(key=lambda x: x["height"], reverse=True)

        return {
            "title": info.get("title", "Unknown Title"),
            "uploader": info.get("uploader") or info.get("channel") or info.get("extractor", "Unknown"),
            "duration": format_duration(info.get("duration")),
            "duration_sec": info.get("duration", 0),
            "thumbnail": info.get("thumbnail") or "",
            "platform": info.get("extractor_key") or info.get("extractor") or "Universal",
            "webpage_url": info.get("webpage_url", url),
            "formats": formats_available[:6],
            "direct_url": info.get("url") if info.get("vcodec") != "none" else None
        }


@app.get("/api/status")
async def get_status():
    """Return backend and server-side cookie status."""
    has_server_cookies = bool(os.environ.get("COOKIES_TXT", "").strip() or get_server_cookie_file())
    return {
        "status": "online",
        "has_server_cookies": has_server_cookies,
    }


@app.post("/api/info")
async def get_info(req: InfoRequest):
    """Extract metadata, thumbnail, duration, and format options for any URL."""
    if not req.url:
        raise HTTPException(status_code=400, detail="URL is required")
    try:
        data = await asyncio.to_thread(extract_media_info, req.url, req.cookies)
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to fetch media: {str(e)}")


@app.post("/api/batch-info")
async def get_batch_info(req: BatchInfoRequest):
    """Extract metadata for multiple URLs simultaneously."""
    results = []
    for url in req.urls[:15]:  # limit to 15 per batch for performance
        try:
            data = await asyncio.to_thread(extract_media_info, url, req.cookies)
            results.append({"url": url, "status": "success", "data": data})
        except Exception as e:
            results.append({"url": url, "status": "error", "error": str(e)})
    return {"results": results}


def remove_file(filepath: str):
    """Background task to remove temporary download file after serving to client."""
    try:
        if os.path.exists(filepath):
            os.remove(filepath)
    except Exception:
        pass


def execute_media_download(
    url: str,
    quality: str,
    codec: str,
    subs: str,
    user_cookies: Optional[str] = None,
):
    """Download media into TEMP_DOWNLOAD_DIR and return (filepath, download_name)."""
    if quality == "mp3":
        ydl_format = "bestaudio/best"
        postprocessors = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "320",
        }]
        ext = "mp3"
    elif quality == "m4a":
        ydl_format = "bestaudio[ext=m4a]/bestaudio/best"
        postprocessors = []
        ext = "m4a"
    elif quality == "1080p":
        ydl_format = "bestvideo[height<=1080]+bestaudio/best[height<=1080]"
        postprocessors = []
        ext = codec
    elif quality == "720p":
        ydl_format = "bestvideo[height<=720]+bestaudio/best[height<=720]"
        postprocessors = []
        ext = codec
    elif quality == "480p":
        ydl_format = "bestvideo[height<=480]+bestaudio/best[height<=480]"
        postprocessors = []
        ext = codec
    else:
        ydl_format = "bestvideo+bestaudio/best"
        postprocessors = []
        ext = codec

    file_prefix = uuid.uuid4().hex[:8]
    out_template = os.path.join(TEMP_DOWNLOAD_DIR, f"{file_prefix}_%(id)s_%(title).50s.%(ext)s")

    extra_opts = {
        "format": ydl_format,
        "outtmpl": out_template,
        "merge_output_format": codec if quality not in ["mp3", "m4a"] else None,
    }
    if postprocessors:
        extra_opts["postprocessors"] = postprocessors
    if subs != "none":
        extra_opts["writesubtitles"] = True
        extra_opts["subtitleslangs"] = ["en"]
        extra_opts["writeautomaticsub"] = (subs == "auto")

    with resolve_cookie_file(user_cookies) as cookie_path:
        info_dict, ydl = run_ydl_with_fallback(url, cookie_path, extra_opts, download=True)
        filename = ydl.prepare_filename(info_dict)
        if quality == "mp3":
            base, _ = os.path.splitext(filename)
            filename = base + ".mp3"
        elif quality not in ["mp3", "m4a"] and codec:
            base, _ = os.path.splitext(filename)
            filename = base + f".{codec}"

        if not os.path.exists(filename):
            base, _ = os.path.splitext(filename)
            for f in os.listdir(TEMP_DOWNLOAD_DIR):
                if f.startswith(os.path.basename(base)):
                    filename = os.path.join(TEMP_DOWNLOAD_DIR, f)
                    break

        if not os.path.exists(filename):
            raise RuntimeError("Failed to locate processed download file")

        raw_title = info_dict.get("title", "download")
        download_name = f"{clean_filename(raw_title)}.{ext}"
        return filename, download_name


async def serve_download_response(
    background_tasks: BackgroundTasks,
    url: str,
    quality: str,
    codec: str,
    subs: str,
    cookies: Optional[str] = None,
):
    try:
        filepath, download_name = await asyncio.to_thread(
            execute_media_download, url, quality, codec, subs, cookies
        )
        background_tasks.add_task(remove_file, filepath)
        return FileResponse(
            path=filepath,
            filename=download_name,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{download_name}"'}
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Download failed: {str(e)}")


@app.get("/api/download")
async def download_media_get(
    background_tasks: BackgroundTasks,
    url: str = Query(..., description="Target video/audio URL"),
    quality: str = Query("best", description="Resolution or format: best, 1080p, 720p, 480p, mp3, m4a"),
    codec: str = Query("mp4", description="mp4, mkv, webm"),
    subs: str = Query("none", description="none, en, auto")
):
    """Download media via GET query parameters."""
    return await serve_download_response(background_tasks, url, quality, codec, subs, None)


@app.post("/api/download")
async def download_media_post(
    background_tasks: BackgroundTasks,
    url: str = Form(...),
    quality: str = Form("best"),
    codec: str = Form("mp4"),
    subs: str = Form("none"),
    cookies: Optional[str] = Form(None),
):
    """Download media via POST form so browser-supplied cookies.txt stays out of URLs."""
    return await serve_download_response(background_tasks, url, quality, codec, subs, cookies)


# Serve static folder
if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
async def root():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_path):
        with open(index_path, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    return HTMLResponse("<h1>GrabIt Web Server is Running!</h1><p>static/index.html not found.</p>")


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    print(f"🚀 GrabIt Web starting at http://localhost:{port}")
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
