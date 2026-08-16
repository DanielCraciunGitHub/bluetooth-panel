import asyncio
import json
import re
from typing import Optional, Dict, Set
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

router = APIRouter()

# ── Regex helpers ──────────────────────────────────────────────────────────────
MAC_RE          = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
NEW_DEVICE_RE   = re.compile(r"\[NEW\]\s+Device\s+([0-9A-Fa-f:]{17})\s+(.*)")
CHG_YES_RE      = re.compile(r"\[CHG\]\s+Device\s+([0-9A-Fa-f:]{17})\s+Connected:\s+yes")
CHG_NO_RE       = re.compile(r"\[CHG\]\s+Device\s+([0-9A-Fa-f:]{17})\s+Connected:\s+no")
DEVICES_LINE_RE = re.compile(r"Device\s+([0-9A-Fa-f:]{17})\s+(.*)")

# ── Global state ───────────────────────────────────────────────────────────────
discovered_devices: Dict[str, dict] = {}   # mac → {address, name}
connected_address: Optional[str] = None
scan_task: Optional[asyncio.Task] = None
monitor_process: Optional[asyncio.subprocess.Process] = None
ws_clients: Set[WebSocket] = set()


# ── Helpers ────────────────────────────────────────────────────────────────────
async def run_bt(*args, timeout: float = 15.0) -> tuple[int, str]:
    """Run `bluetoothctl <args>` and return (returncode, combined stdout+stderr)."""
    proc = await asyncio.create_subprocess_exec(
        "bluetoothctl", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, "timeout"
    return proc.returncode, stdout.decode(errors="replace")


async def broadcast(event: dict):
    """Push a JSON event to every connected WebSocket client."""
    dead: Set[WebSocket] = set()
    msg = json.dumps(event)
    for ws in ws_clients:
        try:
            await ws.send_text(msg)
        except Exception:
            dead.add(ws)
    ws_clients.difference_update(dead)


def _mac_from_name(name: str) -> Optional[str]:
    """Resolve a friendly name to a MAC address from the known-devices cache."""
    name_lower = name.lower()
    for addr, dev in discovered_devices.items():
        if dev.get("name", "").lower() == name_lower:
            return addr
    return None


# ── Background tasks ───────────────────────────────────────────────────────────
async def start_monitor():
    """
    Run `bluetoothctl monitor` forever and translate its output into WebSocket
    events (device_found, connected, disconnected).
    """
    global monitor_process, connected_address
    monitor_process = await asyncio.create_subprocess_exec(
        "bluetoothctl", "monitor",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    async for raw in monitor_process.stdout:
        line = raw.decode(errors="replace").strip()

        m = NEW_DEVICE_RE.search(line)
        if m:
            addr, name = m.group(1), m.group(2).strip()
            if addr not in discovered_devices:
                discovered_devices[addr] = {"address": addr, "name": name}
                await broadcast({"type": "device_found", "address": addr, "name": name})
            continue

        m = CHG_YES_RE.search(line)
        if m:
            connected_address = m.group(1)
            dev = discovered_devices.get(connected_address, {})
            await broadcast({
                "type": "connected",
                "address": connected_address,
                "name": dev.get("name", connected_address),
            })
            continue

        m = CHG_NO_RE.search(line)
        if m:
            connected_address = None
            await broadcast({"type": "disconnected", "address": m.group(1)})


async def _run_scan(duration: int = 12):
    """Scan for `duration` seconds then stop."""
    await run_bt("scan", "on", timeout=3.0)
    await asyncio.sleep(duration)
    await run_bt("scan", "off", timeout=5.0)
    await broadcast({"type": "scan_done"})


# ── API models ─────────────────────────────────────────────────────────────────
class ConnectRequest(BaseModel):
    address: Optional[str] = None
    name: Optional[str] = None


# ── Routes ─────────────────────────────────────────────────────────────────────
@router.get("/status")
async def get_status():
    rc, out = await run_bt("show")
    powered = "Powered: yes" in out
    dev = discovered_devices.get(connected_address) if connected_address else None
    return {
        "adapter_powered": powered,
        "connected_address": connected_address,
        "connected_name": dev.get("name") if dev else None,
        "discovered_count": len(discovered_devices),
    }


@router.get("/devices")
async def list_devices():
    """Return all paired + recently discovered devices, refreshing from bluetoothctl."""
    rc, out = await run_bt("devices")
    for line in out.splitlines():
        m = DEVICES_LINE_RE.search(line)
        if m:
            addr, name = m.group(1), m.group(2).strip()
            if addr not in discovered_devices:
                discovered_devices[addr] = {"address": addr, "name": name}
    return list(discovered_devices.values())


@router.post("/scan/start")
async def scan_start():
    global scan_task
    if scan_task and not scan_task.done():
        return {"status": "already_scanning"}
    scan_task = asyncio.create_task(_run_scan())
    return {"status": "scanning"}


@router.post("/scan/stop")
async def scan_stop():
    global scan_task
    if scan_task and not scan_task.done():
        scan_task.cancel()
    await run_bt("scan", "off", timeout=5.0)
    return {"status": "stopped"}


@router.post("/connect")
async def connect_device(req: ConnectRequest):
    global connected_address

    # Resolve address from name if needed
    address = req.address
    if not address and req.name:
        address = _mac_from_name(req.name)
        if not address:
            # Refresh paired device list and try again
            await list_devices()
            address = _mac_from_name(req.name)
    if not address:
        raise HTTPException(
            status_code=404,
            detail="Device not found. Try scanning first or check the name/address.",
        )
    if not MAC_RE.fullmatch(address.strip()):
        raise HTTPException(status_code=400, detail="Invalid MAC address format.")

    rc, out = await run_bt("connect", address.strip(), timeout=100.0)
    if rc != 0 or "Failed" in out or "not available" in out.lower():
        raise HTTPException(status_code=502, detail=f"Connection failed: {out.strip()}")

    connected_address = address.strip()
    dev = discovered_devices.get(connected_address, {})
    return {
        "status": "connected",
        "address": connected_address,
        "name": dev.get("name", connected_address),
    }


@router.post("/disconnect")
async def disconnect_device():
    global connected_address
    if not connected_address:
        return {"status": "not_connected"}
    rc, out = await run_bt("disconnect", connected_address, timeout=10.0)
    connected_address = None
    return {"status": "disconnected"}


@router.websocket("/ws/events")
async def ws_events(websocket: WebSocket):
    await websocket.accept()
    ws_clients.add(websocket)
    try:
        # Send current state immediately on connect
        await websocket.send_text(json.dumps({
            "type": "init",
            "connected_address": connected_address,
            "connected_name": discovered_devices.get(connected_address, {}).get("name") if connected_address else None,
            "devices": list(discovered_devices.values()),
        }))
        # Keep the connection alive; all events are pushed via broadcast()
        while True:
            await asyncio.sleep(30)
            await websocket.send_text(json.dumps({"type": "ping"}))
    except (WebSocketDisconnect, Exception):
        ws_clients.discard(websocket)
