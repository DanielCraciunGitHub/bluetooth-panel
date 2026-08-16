import asyncio
import re
from typing import Optional
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter()

# ── YouTube URL detection ──────────────────────────────────────────────────────
YOUTUBE_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?.*v=|shorts/|embed/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})"
)

# ── Global playback state ──────────────────────────────────────────────────────
_ffmpeg_proc: Optional[asyncio.subprocess.Process] = None
_current_url: Optional[str] = None      # original URL as entered by user
_current_title: Optional[str] = None    # resolved title (YouTube) or None


# ── Helpers ────────────────────────────────────────────────────────────────────
async def _get_bt_sink() -> Optional[str]:
    """Return the first bluez PulseAudio sink name found via pactl, or None."""
    proc = await asyncio.create_subprocess_exec(
        "pactl", "list", "sinks", "short",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await proc.communicate()
    for line in stdout.decode().splitlines():
        if "bluez" in line:
            # Format: <index>\t<name>\t<module>\t<sample spec>\t<state>
            parts = line.split("\t")
            if len(parts) >= 2:
                return parts[1]
    return None


async def _pactl(*args) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "pactl", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    stdout, _ = await proc.communicate()
    return proc.returncode, stdout.decode()


def _yt_extract_sync(url: str) -> tuple[str, str]:
    """
    Synchronous yt-dlp extraction — runs in a thread-pool executor.
    Returns (direct_stream_url, video_title).
    """
    import yt_dlp  # imported here so startup is not delayed if yt-dlp is absent

    ydl_opts = {
        "format": "bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        # Prevent yt-dlp from writing anything to disk
        "skip_download": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    # yt-dlp may return a playlist; take the first entry
    if "entries" in info:
        info = info["entries"][0]

    stream_url = info.get("url")
    title = info.get("title", "YouTube video")
    if not stream_url:
        raise RuntimeError("yt-dlp returned no stream URL")
    return stream_url, title


async def _resolve_url(url: str) -> tuple[str, Optional[str]]:
    """
    Resolve the playback URL and its title.
    - YouTube links  → use yt-dlp to get a direct audio stream URL + title
    - Everything else → pass through unchanged, no title
    """
    if not YOUTUBE_RE.search(url):
        return url, None

    loop = asyncio.get_event_loop()
    try:
        stream_url, title = await asyncio.wait_for(
            loop.run_in_executor(None, _yt_extract_sync, url),
            timeout=30.0,
        )
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Timed out resolving YouTube URL. Try again.")
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Could not resolve YouTube URL: {exc}")

    return stream_url, title


# ── Models ─────────────────────────────────────────────────────────────────────
class PlayRequest(BaseModel):
    url: str

class VolumeRequest(BaseModel):
    level: int   # 0–100


# ── Routes ─────────────────────────────────────────────────────────────────────
@router.get("/status")
async def audio_status():
    sink = await _get_bt_sink()
    playing = _ffmpeg_proc is not None and _ffmpeg_proc.returncode is None
    return {
        "playing": playing,
        "url": _current_url,
        "title": _current_title,
        "bt_sink": sink,
    }


@router.post("/play")
async def play_stream(req: PlayRequest):
    global _ffmpeg_proc, _current_url, _current_title

    # Stop any existing playback cleanly
    if _ffmpeg_proc and _ffmpeg_proc.returncode is None:
        _ffmpeg_proc.kill()
        await _ffmpeg_proc.wait()

    sink = await _get_bt_sink()
    if not sink:
        raise HTTPException(
            status_code=503,
            detail="No Bluetooth audio sink found. Connect a speaker first.",
        )

    # Resolve YouTube → direct stream URL (or pass-through for radio/direct URLs)
    stream_url, title = await _resolve_url(req.url)

    # Set BT sink as PulseAudio default
    await _pactl("set-default-sink", sink)

    # Stream resolved URL → ffmpeg → PulseAudio A2DP sink
    _ffmpeg_proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-i", stream_url,
        "-vn",                   # strip video — audio only
        "-acodec", "pcm_s16le",
        "-ar", "44100",
        "-ac", "2",
        "-f", "pulse",
        sink,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    _current_url = req.url
    _current_title = title
    return {"status": "playing", "url": req.url, "title": title, "sink": sink}


@router.post("/stop")
async def stop_stream():
    global _ffmpeg_proc, _current_url, _current_title
    if _ffmpeg_proc and _ffmpeg_proc.returncode is None:
        _ffmpeg_proc.kill()
        await _ffmpeg_proc.wait()
    _ffmpeg_proc = None
    _current_url = None
    _current_title = None
    return {"status": "stopped"}


@router.post("/volume")
async def set_volume(req: VolumeRequest):
    level = max(0, min(100, req.level))
    sink = await _get_bt_sink()
    target = sink if sink else "@DEFAULT_SINK@"
    rc, out = await _pactl("set-sink-volume", target, f"{level}%")
    if rc != 0:
        raise HTTPException(status_code=500, detail=f"Failed to set volume: {out}")
    return {"status": "ok", "level": level}
