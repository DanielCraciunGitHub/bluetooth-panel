import asyncio
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import FileResponse
from app.bluetooth import router as bt_router, start_monitor
from app.audio import router as audio_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Start bluetoothctl monitor in background on startup
    asyncio.create_task(start_monitor())
    yield


app = FastAPI(title="Bluetooth Control Panel", lifespan=lifespan)

app.include_router(bt_router, prefix="/api")
app.include_router(audio_router, prefix="/api/audio")

# ── Static frontend ────────────────────────────────────────────────────────────
# main.py is at /app/app/main.py → dirname x2 = /app → join "frontend" = /app/frontend
_frontend = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend")



@app.get("/", include_in_schema=False)
async def serve_index():
    return FileResponse(os.path.join(_frontend, "index.html"))


@app.get("/style.css", include_in_schema=False)
async def serve_css():
    return FileResponse(os.path.join(_frontend, "style.css"))


@app.get("/app.js", include_in_schema=False)
async def serve_js():
    return FileResponse(os.path.join(_frontend, "app.js"))
