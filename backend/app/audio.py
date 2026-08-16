import asyncio
import logging
import re
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter()

# ── Logging ────────────────────────────────────────────────────────────────────

logger = logging.getLogger(__name__)


# ── Bluetooth speaker ──────────────────────────────────────────────────────────

BT_MAC = "B8:D5:0B:90:7F:C2"
BT_SINK_FRAGMENT = BT_MAC.replace(":", "_")


# ── YouTube URL detection ──────────────────────────────────────────────────────

YOUTUBE_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?.*v=|shorts/|embed/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})"
)


# ── Global playback state ──────────────────────────────────────────────────────

_ffmpeg_proc: Optional[asyncio.subprocess.Process] = None
_current_url: Optional[str] = None
_current_title: Optional[str] = None


# ── Bluetooth / PipeWire helpers ───────────────────────────────────────────────

async def _bluetooth_connect() -> tuple[bool, str]:
    logger.info("Connecting to Bluetooth speaker %s", BT_MAC)

    proc = await asyncio.create_subprocess_exec(
        "bluetoothctl",
        "connect",
        BT_MAC,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    stdout, _ = await proc.communicate()
    output = stdout.decode(errors="replace").strip()

    logger.info(
        "bluetoothctl connect exited with code %s",
        proc.returncode,
    )
    logger.info("bluetoothctl output: %s", output)

    return proc.returncode == 0, output


async def _get_bt_sink() -> Optional[str]:
    logger.debug("Looking for PipeWire/PulseAudio sink for %s", BT_MAC)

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

    logger.debug("pactl sinks output:\n%s", output)

    for line in output.splitlines():
        parts = line.split("\t")

        if len(parts) >= 2:
            sink = parts[1]

            if BT_SINK_FRAGMENT in sink:
                logger.info(
                    "Found Bluetooth sink for %s: %s",
                    BT_MAC,
                    sink,
                )
                return sink

    logger.warning(
        "No PipeWire/PulseAudio sink found for Bluetooth speaker %s",
        BT_MAC,
    )

    return None


async def _wait_for_bt_sink(timeout: float = 5.0) -> Optional[str]:
    logger.info(
        "Waiting up to %.1fs for Bluetooth sink for %s",
        timeout,
        BT_MAC,
    )

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    attempts = 0

    while loop.time() < deadline:
        attempts += 1

        sink = await _get_bt_sink()

        if sink:
            logger.info(
                "Bluetooth sink became available after %d attempts: %s",
                attempts,
                sink,
            )
            return sink

        await asyncio.sleep(0.1)

    logger.error(
        "Timed out waiting for Bluetooth sink for %s after %.1fs",
        BT_MAC,
        timeout,
    )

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

    logger.debug(
        "pactl exited with code %s: %s",
        proc.returncode,
        output.strip(),
    )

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
    logger.debug(
        "yt-dlp returned stream URL: %s",
        stream_url,
    )

    return stream_url, title


async def _resolve_url(url: str) -> tuple[str, Optional[str]]:
    if not YOUTUBE_RE.search(url):
        logger.info(
            "URL is not recognised as YouTube; passing through unchanged: %s",
            url,
        )
        return url, None

    logger.info("Detected YouTube URL: %s", url)

    loop = asyncio.get_running_loop()

    try:
        stream_url, title = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                _yt_extract_sync,
                url,
            ),
            timeout=30.0,
        )

        logger.info(
            "YouTube resolution successful: title=%r",
            title,
        )

        return stream_url, title

    except asyncio.TimeoutError:
        logger.error(
            "Timed out resolving YouTube URL after 30 seconds: %s",
            url,
        )

        raise HTTPException(
            status_code=504,
            detail="Timed out resolving YouTube URL. Try again.",
        )

    except Exception as exc:
        logger.exception(
            "Failed to resolve YouTube URL: %s",
            url,
        )

        raise HTTPException(
            status_code=422,
            detail=f"Could not resolve YouTube URL: {exc}",
        )


# ── Playback helpers ──────────────────────────────────────────────────────────

async def _stop_ffmpeg() -> None:
    global _ffmpeg_proc

    if not _ffmpeg_proc:
        logger.debug("No FFmpeg process currently running")
        return

    if _ffmpeg_proc.returncode is not None:
        logger.debug(
            "FFmpeg process already exited with code %s",
            _ffmpeg_proc.returncode,
        )
        _ffmpeg_proc = None
        return

    logger.info(
        "Stopping FFmpeg process PID=%s",
        _ffmpeg_proc.pid,
    )

    _ffmpeg_proc.kill()

    try:
        await asyncio.wait_for(
            _ffmpeg_proc.wait(),
            timeout=2.0,
        )

        logger.info(
            "FFmpeg process stopped with exit code %s",
            _ffmpeg_proc.returncode,
        )

    except asyncio.TimeoutError:
        logger.warning(
            "FFmpeg did not exit within 2 seconds"
        )

    _ffmpeg_proc = None


# ── Models ─────────────────────────────────────────────────────────────────────

class PlayRequest(BaseModel):
    url: str


class VolumeRequest(BaseModel):
    level: int


# ── Routes ─────────────────────────────────────────────────────────────────────

@router.get("/status")
async def audio_status():
    sink = await _get_bt_sink()

    playing = (
        _ffmpeg_proc is not None
        and _ffmpeg_proc.returncode is None
    )

    logger.debug(
        "Audio status: playing=%s url=%r title=%r sink=%r",
        playing,
        _current_url,
        _current_title,
        sink,
    )

    return {
        "playing": playing,
        "url": _current_url,
        "title": _current_title,
        "bt_mac": BT_MAC,
        "bt_sink": sink,
    }


@router.post("/play")
async def play_stream(req: PlayRequest):
    global _ffmpeg_proc
    global _current_url
    global _current_title

    logger.info("=" * 70)
    logger.info("PLAY REQUEST")
    logger.info("URL: %s", req.url)
    logger.info("Target Bluetooth speaker: %s", BT_MAC)

    # ── Stop existing playback ────────────────────────────────────────────────

    logger.info("Stopping any existing playback")

    await _stop_ffmpeg()

    # ── Connect to Bluetooth speaker ──────────────────────────────────────────

    connected, bluetooth_output = await _bluetooth_connect()

    if not connected:
        logger.error(
            "Failed to connect to Bluetooth speaker %s",
            BT_MAC,
        )

        raise HTTPException(
            status_code=503,
            detail=(
                f"Could not connect to Bluetooth speaker {BT_MAC}. "
                f"bluetoothctl output: {bluetooth_output}"
            ),
        )

    logger.info(
        "Bluetooth connection command succeeded for %s",
        BT_MAC,
    )

    # ── Wait for PipeWire sink ────────────────────────────────────────────────

    sink = await _wait_for_bt_sink(timeout=5.0)

    if not sink:
        logger.error(
            "Bluetooth speaker connected but PipeWire sink did not appear"
        )

        raise HTTPException(
            status_code=503,
            detail=(
                f"Bluetooth speaker {BT_MAC} connected, "
                "but its PipeWire/PulseAudio audio sink did not appear."
            ),
        )

    logger.info(
        "Using Bluetooth audio sink: %s",
        sink,
    )

    # ── Resolve URL ──────────────────────────────────────────────────────────

    logger.info("Resolving playback URL")

    stream_url, title = await _resolve_url(req.url)

    logger.info(
        "Playback resolved: title=%r sink=%s",
        title,
        sink,
    )

    # ── Start FFmpeg ─────────────────────────────────────────────────────────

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
        "-ar", "44100",
        "-ac", "2",

        "-f", "pulse",
        sink,
    ]

    logger.info(
        "Starting FFmpeg → PipeWire sink %s",
        sink,
    )

    logger.debug(
        "FFmpeg command: %s",
        " ".join(ffmpeg_command),
    )

    _ffmpeg_proc = await asyncio.create_subprocess_exec(
        *ffmpeg_command,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )

    logger.info(
        "FFmpeg started successfully: PID=%s",
        _ffmpeg_proc.pid,
    )

    _current_url = req.url
    _current_title = title

    logger.info(
        "Playback started: title=%r sink=%s",
        title,
        sink,
    )

    logger.info("=" * 70)

    return {
        "status": "playing",
        "url": req.url,
        "title": title,
        "sink": sink,
        "bluetooth_mac": BT_MAC,
    }


@router.post("/stop")
async def stop_stream():
    global _current_url
    global _current_title

    logger.info("STOP REQUEST")

    await _stop_ffmpeg()

    _current_url = None
    _current_title = None

    logger.info("Playback stopped")

    return {
        "status": "stopped",
    }


@router.post("/volume")
async def set_volume(req: VolumeRequest):
    level = max(0, min(100, req.level))

    logger.info(
        "VOLUME REQUEST: requested=%s clamped=%s",
        req.level,
        level,
    )

    sink = await _get_bt_sink()

    if not sink:
        logger.error(
            "Cannot set volume: Bluetooth speaker %s is not available",
            BT_MAC,
        )

        raise HTTPException(
            status_code=503,
            detail=(
                f"Bluetooth speaker {BT_MAC} is not currently "
                "available as an audio sink."
            ),
        )

    logger.info(
        "Setting volume of sink %s to %s%%",
        sink,
        level,
    )

    rc, output = await _pactl(
        "set-sink-volume",
        sink,
        f"{level}%",
    )

    if rc != 0:
        logger.error(
            "Failed to set volume: rc=%s output=%s",
            rc,
            output,
        )

        raise HTTPException(
            status_code=500,
            detail=f"Failed to set volume: {output}",
        )

    logger.info(
        "Volume successfully set to %s%% on %s",
        level,
        sink,
    )

    return {
        "status": "ok",
        "level": level,
        "sink": sink,
        "bluetooth_mac": BT_MAC,
    }