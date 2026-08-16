import asyncio
from typing import Optional
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter()

# ── Global playback state ──────────────────────────────────────────────────────
_ffmpeg_proc: Optional[asyncio.subprocess.Process] = None
_current_url: Optional[str] = None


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
        "bt_sink": sink,
    }


@router.post("/play")
async def play_stream(req: PlayRequest):
    global _ffmpeg_proc, _current_url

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

    # Set BT sink as PulseAudio default
    await _pactl("set-default-sink", sink)

    # Stream URL → ffmpeg → PulseAudio A2DP sink
    _ffmpeg_proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-i", req.url,
        "-vn",                   # no video
        "-acodec", "pcm_s16le",
        "-ar", "44100",
        "-ac", "2",
        "-f", "pulse",
        sink,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    _current_url = req.url
    return {"status": "playing", "url": req.url, "sink": sink}


@router.post("/stop")
async def stop_stream():
    global _ffmpeg_proc, _current_url
    if _ffmpeg_proc and _ffmpeg_proc.returncode is None:
        _ffmpeg_proc.kill()
        await _ffmpeg_proc.wait()
    _ffmpeg_proc = None
    _current_url = None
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
