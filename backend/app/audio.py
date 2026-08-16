import asyncio
import logging
import re
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter()

# ── Logging ────────────────────────────────────────────────────────────────────

logger = logging.getLogger(__name__)


# ── YouTube URL detection ──────────────────────────────────────────────────────

YOUTUBE_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?.*v=|shorts/|embed/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})"
)


# ── Global playback state ──────────────────────────────────────────────────────

_play_lock = asyncio.Lock()
_playback_generation: int = 0

_ffmpeg_proc: Optional[asyncio.subprocess.Process] = None
_ffmpeg_monitor_task: Optional[asyncio.Task] = None

_current_url: Optional[str] = None
_current_title: Optional[str] = None
_current_sink: Optional[str] = None
_playback_state: str = "stopped"
_last_error: Optional[str] = None


# ── PipeWire helpers ───────────────────────────────────────────────────────────

async def _get_bt_sink() -> Optional[str]:
    logger.debug("Looking for any bluez_output PipeWire sink")
    
    proc = await asyncio.create_subprocess_exec(
        "pactl",
        "list",
        "sinks",
        "short",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    
    stdout, _ = await proc.communicate()
    output = stdout.decode(errors="replace")
    
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            sink = parts[1]
            if "bluez_output" in sink:
                state = parts[4] if len(parts) >= 5 else "UNKNOWN"
                logger.debug("Found Bluetooth sink: %s (State: %s)", sink, state)
                return sink
                
    logger.debug("No PipeWire/PulseAudio sink containing 'bluez_output' was found")
    return None


async def _wait_for_bt_sink(timeout: float = 3.0) -> Optional[str]:
    logger.info("Waiting up to %.1fs for a Bluetooth sink to become available", timeout)
    
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    attempts = 0
    
    while loop.time() < deadline:
        attempts += 1
        sink = await _get_bt_sink()
        if sink:
            logger.info("Bluetooth sink became available after %d attempts: %s", attempts, sink)
            return sink
        await asyncio.sleep(0.5)
        
    logger.error("Timed out waiting for a Bluetooth sink after %.1fs", timeout)
    return None


async def _pactl(*args) -> tuple[int, str]:
    logger.debug("Running pactl command: pactl %s", " ".join(args))
    
    proc = await asyncio.create_subprocess_exec(
        "pactl",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    
    stdout, _ = await proc.communicate()
    output = stdout.decode(errors="replace")
    
    logger.debug("pactl exited with code %s: %s", proc.returncode, output.strip())
    return proc.returncode, output


# ── YouTube helpers ────────────────────────────────────────────────────────────

def _yt_extract_sync(url: str) -> tuple[str, str]:
    logger.info("Resolving YouTube URL with yt-dlp: %s", url)
    
    import yt_dlp
    
    ydl_opts = {
        "format": "bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
    }
    
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        
    if "entries" in info:
        logger.info("yt-dlp returned a playlist; using first entry")
        entries = info["entries"]
        if not entries:
            raise RuntimeError("yt-dlp returned an empty playlist")
        info = entries[0]
        
    stream_url = info.get("url")
    title = info.get("title", "YouTube video")
    
    if not stream_url:
        raise RuntimeError("yt-dlp returned no stream URL")
        
    logger.info("yt-dlp resolved title: %s", title)
    return stream_url, title


async def _resolve_url(url: str) -> tuple[str, Optional[str]]:
    if not YOUTUBE_RE.search(url):
        logger.info("URL is not recognised as YouTube; passing through unchanged.")
        return url, None
        
    logger.info("Detected YouTube URL.")
    loop = asyncio.get_running_loop()
    
    try:
        stream_url, title = await asyncio.wait_for(
            loop.run_in_executor(None, _yt_extract_sync, url),
            timeout=30.0,
        )
        logger.info("YouTube resolution successful: title=%r", title)
        return stream_url, title
    except asyncio.TimeoutError:
        logger.error("Timed out resolving YouTube URL after 30 seconds.")
        raise HTTPException(status_code=504, detail="Timed out resolving YouTube URL. Try again.")
    except Exception as exc:
        logger.exception("Failed to resolve YouTube URL.")
        raise HTTPException(status_code=422, detail=f"Could not resolve YouTube URL: {exc}")


# ── Playback helpers ───────────────────────────────────────────────────────────

async def _stop_ffmpeg() -> None:
    global _ffmpeg_proc, _ffmpeg_monitor_task, _playback_state
    
    if _ffmpeg_proc:
        if _ffmpeg_proc.returncode is None:
            logger.info("Stopping existing FFmpeg process PID=%s", _ffmpeg_proc.pid)
            _ffmpeg_proc.kill()
            try:
                await asyncio.wait_for(_ffmpeg_proc.wait(), timeout=2.0)
                logger.info("FFmpeg process stopped with exit code %s", _ffmpeg_proc.returncode)
            except asyncio.TimeoutError:
                logger.warning("FFmpeg did not exit within 2 seconds")
        _ffmpeg_proc = None

    if _ffmpeg_monitor_task and not _ffmpeg_monitor_task.done():
        _ffmpeg_monitor_task.cancel()
        _ffmpeg_monitor_task = None
        
    _playback_state = "stopped"


async def _monitor_ffmpeg(proc: asyncio.subprocess.Process, generation: int) -> None:
    global _playback_state, _last_error
    try:
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            line_str = line.decode(errors="replace").strip()
            if line_str:
                logger.debug("[FFmpeg] %s", line_str)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.error("Error reading FFmpeg stderr: %s", e)
    finally:
        await proc.wait()
        if _playback_generation == generation:
            logger.info("FFmpeg process exited with code %s", proc.returncode)
            # Exit code -9 (SIGKILL) is expected when we stop it cleanly
            if proc.returncode != 0 and proc.returncode is not None and proc.returncode != -9:
                _playback_state = "error"
                _last_error = f"FFmpeg exited unexpectedly with code {proc.returncode}"
            else:
                _playback_state = "stopped"


# ── Models ─────────────────────────────────────────────────────────────────────

class PlayRequest(BaseModel):
    url: str

class VolumeRequest(BaseModel):
    level: int


# ── Routes ─────────────────────────────────────────────────────────────────────

@router.get("/status")
async def audio_status():
    global _playback_state
    
    active_sink = await _get_bt_sink()
    
    logger.debug(
        "Audio status: state=%s playing=%s url=%r title=%r sink=%r active_sink=%r",
        _playback_state,
        _playback_state == "playing",
        _current_url,
        _current_title,
        _current_sink,
        active_sink,
    )
    
    return {
        "state": _playback_state,
        "playing": _playback_state == "playing",
        "url": _current_url,
        "title": _current_title,
        "sink": _current_sink,
        "active_sink": active_sink,
        "ffmpeg_pid": _ffmpeg_proc.pid if _ffmpeg_proc else None,
        "last_error": _last_error,
    }


@router.post("/play")
async def play_stream(req: PlayRequest):
    global _ffmpeg_proc, _ffmpeg_monitor_task
    global _current_url, _current_title, _current_sink
    global _playback_state, _last_error, _playback_generation

    logger.info("=" * 70)
    logger.info("PLAY REQUEST")
    logger.info("URL: %s", req.url)

    # 1. Acquire lock and safely stop any existing playback
    async with _play_lock:
        _playback_generation += 1
        my_generation = _playback_generation
        
        logger.info("Stopping any existing playback")
        _playback_state = "stopping"
        await _stop_ffmpeg()
        
        _last_error = None
        _current_url = req.url
        _current_title = None
        _current_sink = None
        _playback_state = "resolving"
        
    # 2. Resolve URL outside the lock to prevent blocking concurrent API requests
    try:
        logger.info("Resolving playback URL")
        stream_url, title = await _resolve_url(req.url)
    except Exception as e:
        async with _play_lock:
            if _playback_generation == my_generation:
                _playback_state = "error"
                _last_error = str(e)
        raise
        
    # 3. Re-acquire lock to start playback
    async with _play_lock:
        # Abort if a newer request superseded this one while resolving
        if _playback_generation != my_generation:
            logger.info("A newer playback request superseded this one; aborting.")
            return {"status": "superseded"}

        _current_title = title
        _playback_state = "starting"

        # 4. Wait for a PipeWire sink to become available
        sink = await _wait_for_bt_sink(timeout=3.0)
        if not sink:
            _playback_state = "error"
            _last_error = "No Bluetooth audio sink found. Connect a speaker first."
            logger.error(_last_error)
            raise HTTPException(status_code=503, detail=_last_error)

        _current_sink = sink

        # 5. Start FFmpeg, explicitely pointing to the sink with -f pulse <sink>
        ffmpeg_command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "warning",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-i", stream_url,
            "-vn",
            "-acodec", "pcm_s16le",
            "-ar", "48000",   # Match typical PipeWire/Bluetooth native rate
            "-ac", "2",
            "-f", "pulse",
            sink,
        ]

        logger.info("Starting FFmpeg → PipeWire sink %s", sink)
        
        try:
            _ffmpeg_proc = await asyncio.create_subprocess_exec(
                *ffmpeg_command,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as e:
            _playback_state = "error"
            _last_error = f"Failed to start FFmpeg subprocess: {e}"
            logger.error(_last_error)
            raise HTTPException(status_code=500, detail=_last_error)

        # Monitor stderr in the background
        _ffmpeg_monitor_task = asyncio.create_task(_monitor_ffmpeg(_ffmpeg_proc, my_generation))
        
        # Brief wait to catch immediate startup errors
        await asyncio.sleep(0.5)
        
        if _ffmpeg_proc.returncode is not None:
            _playback_state = "error"
            _last_error = f"FFmpeg exited immediately with code {_ffmpeg_proc.returncode}"
            logger.error(_last_error)
            raise HTTPException(status_code=500, detail=_last_error)

        logger.info("FFmpeg started successfully: PID=%s", _ffmpeg_proc.pid)
        logger.info("Playback started: title=%r sink=%s", title, sink)
        logger.info("=" * 70)

        _playback_state = "playing"
        
        return {
            "status": "playing",
            "url": req.url,
            "title": title,
            "sink": sink,
        }


@router.post("/stop")
async def stop_stream():
    global _current_url, _current_title, _current_sink, _playback_generation
    
    logger.info("STOP REQUEST")
    
    async with _play_lock:
        _playback_generation += 1
        await _stop_ffmpeg()
        _current_url = None
        _current_title = None
        _current_sink = None
        
    logger.info("Playback stopped")
    return {"status": "stopped"}


@router.post("/volume")
async def set_volume(req: VolumeRequest):
    level = max(0, min(100, req.level))
    
    logger.info("VOLUME REQUEST: requested=%s clamped=%s", req.level, level)
    
    # Target the currently playing sink if available, else look for an active one
    sink = _current_sink
    if not sink:
        sink = await _get_bt_sink()
        
    if not sink:
        logger.error("Cannot set volume: No Bluetooth sink is currently available.")
        raise HTTPException(
            status_code=503,
            detail="Cannot set volume: No Bluetooth sink is currently available."
        )

    logger.info("Setting volume of sink %s to %s%%", sink, level)
    
    rc, output = await _pactl("set-sink-volume", sink, f"{level}%")
    
    if rc != 0:
        logger.error("Failed to set volume: rc=%s output=%s", rc, output)
        raise HTTPException(status_code=500, detail=f"Failed to set volume: {output}")

    logger.info("Volume successfully set to %s%% on %s", level, sink)
    
    return {
        "status": "ok",
        "level": level,
        "sink": sink,
    }