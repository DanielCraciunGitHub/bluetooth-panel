import asyncio
import re
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter()

# ── Bluetooth speaker ──────────────────────────────────────────────────────────
# The specific Sony SRS speaker we want to use.
BT_MAC = "B8:D5:0B:90:7F:C2"

# PipeWire/PulseAudio represents the MAC using underscores.
BT_MAC_FRAGMENT = BT_MAC.replace(":", "_")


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
    """
    Explicitly connect to our configured Bluetooth speaker.

    Returns:
        (success, bluetoothctl output)
    """
    proc = await asyncio.create_subprocess_exec(
        "bluetoothctl",
        "connect",
        BT_MAC,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    stdout, _ = await proc.communicate()
    output = stdout.decode(errors="replace")

    return proc.returncode == 0, output


async def _get_bt_sink() -> Optional[str]:
    """
    Return the PipeWire/PulseAudio sink belonging specifically to BT_MAC.

    We deliberately do NOT return the first 'bluez' sink because another
    Bluetooth device may be connected at the same time.
    """
    proc = await asyncio.create_subprocess_exec(
        "pactl",
        "list",
        "sinks",
        "short",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    stdout, _ = await proc.communicate()

    for line in stdout.decode(errors="replace").splitlines():
        parts = line.split("\t")

        if len(parts) >= 2:
            sink_name = parts[1]

            if BT_MAC_FRAGMENT in sink_name:
                return sink_name

    return None


async def _wait_for_bt_sink(timeout: float = 5.0) -> Optional[str]:
    """
    Wait until PipeWire exposes the configured Bluetooth speaker as a sink.

    Bluetooth connection and PipeWire sink creation are asynchronous, so
    checking only once is unreliable.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    while loop.time() < deadline:
        sink = await _get_bt_sink()

        if sink:
            return sink

        await asyncio.sleep(0.1)

    return None


async def _get_bt_card() -> Optional[str]:
    """
    Return the PulseAudio/PipeWire card name for our Bluetooth speaker.
    """
    proc = await asyncio.create_subprocess_exec(
        "pactl",
        "list",
        "cards",
        "short",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    stdout, _ = await proc.communicate()

    for line in stdout.decode(errors="replace").splitlines():
        parts = line.split("\t")

        if len(parts) >= 2:
            card_name = parts[1]

            if BT_MAC_FRAGMENT in card_name:
                return card_name

    return None


async def _set_a2dp_profile() -> bool:
    """
    Try to put the Bluetooth speaker into A2DP sink mode.

    Profile names vary between PipeWire/WirePlumber installations, so we
    inspect the available profiles and choose the first A2DP sink profile.
    """
    card = await _get_bt_card()

    if not card:
        return False

    proc = await asyncio.create_subprocess_exec(
        "pactl",
        "list",
        "cards",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    stdout, _ = await proc.communicate()
    text = stdout.decode(errors="replace")

    # Find the section belonging to our card.
    marker = f"Name: {card}"

    if marker not in text:
        return False

    section = text[text.find(marker):]

    # Stop at the next card if there is one.
    next_card = section.find("\nCard #", 1)
    if next_card != -1:
        section = section[:next_card]

    # Extract available profile names.
    profiles = []

    for line in section.splitlines():
        stripped = line.strip()

        if stripped.startswith("a2dp-sink"):
            profile_name = stripped.split(":")[0].strip()
            profiles.append(profile_name)

    if not profiles:
        # Some installations use names such as:
        # a2dp-sink-sbc
        # a2dp-sink-aac
        # etc.
        for line in section.splitlines():
            stripped = line.strip()

            if stripped.startswith("a2dp"):
                profile_name = stripped.split(":")[0].strip()

                if profile_name not in profiles:
                    profiles.append(profile_name)

    if not profiles:
        return False

    profile = profiles[0]

    rc, _ = await _pactl(
        "set-card-profile",
        card,
        profile,
    )

    return rc == 0


async def _pactl(*args) -> tuple[int, str]:
    """
    Run pactl and return (return_code, output).
    """
    proc = await asyncio.create_subprocess_exec(
        "pactl",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    stdout, _ = await proc.communicate()

    return proc.returncode, stdout.decode(errors="replace")


# ── YouTube helpers ────────────────────────────────────────────────────────────

def _yt_extract_sync(url: str) -> tuple[str, str]:
    """
    Synchronous yt-dlp extraction.

    Returns:
        (direct_stream_url, video_title)
    """
    import yt_dlp

    ydl_opts = {
        "format": "bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    # yt-dlp may return a playlist.
    if "entries" in info:
        entries = info["entries"]

        if not entries:
            raise RuntimeError("yt-dlp returned an empty playlist")

        info = entries[0]

    stream_url = info.get("url")
    title = info.get("title", "YouTube video")

    if not stream_url:
        raise RuntimeError("yt-dlp returned no stream URL")

    return stream_url, title


async def _resolve_url(url: str) -> tuple[str, Optional[str]]:
    """
    Resolve playback URL and title.

    YouTube:
        YouTube URL → yt-dlp → direct audio stream URL

    Other URLs:
        Passed through unchanged.
    """
    if not YOUTUBE_RE.search(url):
        return url, None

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

    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=504,
            detail="Timed out resolving YouTube URL. Try again.",
        )

    except Exception as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Could not resolve YouTube URL: {exc}",
        )

    return stream_url, title


# ── Playback helpers ──────────────────────────────────────────────────────────

async def _stop_ffmpeg() -> None:
    """
    Stop the current FFmpeg process.
    """
    global _ffmpeg_proc

    if _ffmpeg_proc and _ffmpeg_proc.returncode is None:
        _ffmpeg_proc.kill()

        try:
            await asyncio.wait_for(
                _ffmpeg_proc.wait(),
                timeout=2.0,
            )
        except asyncio.TimeoutError:
            try:
                _ffmpeg_proc.terminate()
            except ProcessLookupError:
                pass

    _ffmpeg_proc = None


# ── Models ─────────────────────────────────────────────────────────────────────

class PlayRequest(BaseModel):
    url: str


class VolumeRequest(BaseModel):
    level: int  # 0–100


# ── Routes ─────────────────────────────────────────────────────────────────────

@router.get("/status")
async def audio_status():
    sink = await _get_bt_sink()

    playing = (
        _ffmpeg_proc is not None
        and _ffmpeg_proc.returncode is None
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

    # ── Stop existing playback ────────────────────────────────────────────────

    await _stop_ffmpeg()

    # ── Connect specifically to our Bluetooth speaker ─────────────────────────

    connected, bluetooth_output = await _bluetooth_connect()

    if not connected:
        raise HTTPException(
            status_code=503,
            detail=(
                f"Could not connect to Bluetooth speaker {BT_MAC}. "
                f"bluetoothctl output: {bluetooth_output.strip()}"
            ),
        )

    # ── Put speaker into A2DP mode ────────────────────────────────────────────
    #
    # This is best-effort because profile naming differs between PipeWire
    # installations.

    await _set_a2dp_profile()

    # ── Wait for PipeWire to expose THIS speaker ──────────────────────────────

    sink = await _wait_for_bt_sink(timeout=5.0)

    if not sink:
        raise HTTPException(
            status_code=503,
            detail=(
                f"Bluetooth speaker {BT_MAC} connected, "
                "but its PipeWire/PulseAudio audio sink did not appear."
            ),
        )

    # ── Resolve YouTube ──────────────────────────────────────────────────────

    stream_url, title = await _resolve_url(req.url)

    # ── Start FFmpeg ─────────────────────────────────────────────────────────
    #
    # Audio only:
    #
    # YouTube
    #    ↓
    # yt-dlp direct stream
    #    ↓
    # FFmpeg
    #    ↓ PCM
    # PipeWire/PulseAudio
    #    ↓
    # Bluetooth A2DP
    #    ↓
    # Sony SRS

    _ffmpeg_proc = await asyncio.create_subprocess_exec(
        "ffmpeg",

        "-hide_banner",
        "-loglevel", "warning",

        # Network reconnection.
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",

        # Input.
        "-i", stream_url,

        # Audio only.
        "-vn",

        # PCM sent to PulseAudio/PipeWire.
        "-acodec", "pcm_s16le",
        "-ar", "44100",
        "-ac", "2",

        # Output directly to our specific Bluetooth sink.
        "-f", "pulse",
        sink,

        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )

    _current_url = req.url
    _current_title = title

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

    await _stop_ffmpeg()

    _current_url = None
    _current_title = None

    return {
        "status": "stopped",
    }


@router.post("/volume")
async def set_volume(req: VolumeRequest):
    level = max(0, min(100, req.level))

    # IMPORTANT:
    # Select our specific Bluetooth speaker rather than @DEFAULT_SINK@.
    sink = await _get_bt_sink()

    if not sink:
        raise HTTPException(
            status_code=503,
            detail=(
                f"Bluetooth speaker {BT_MAC} is not currently "
                "available as an audio sink."
            ),
        )

    rc, out = await _pactl(
        "set-sink-volume",
        sink,
        f"{level}%",
    )

    if rc != 0:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to set volume: {out}",
        )

    return {
        "status": "ok",
        "level": level,
        "sink": sink,
        "bluetooth_mac": BT_MAC,
    }