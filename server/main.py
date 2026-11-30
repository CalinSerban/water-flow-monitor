"""
Water Flow Monitor — FastAPI server
------------------------------------
Each ESP32 connects to /ws/esp32/{location_slug} and pushes one JSON
reading per second. Every reading is persisted (db.add_reading) so
consumption can later be summed over any arbitrary time window —
independent of the live dashboard's running totals, which live only
in memory and can be reset without touching history.

Browser dashboards connect to /ws/dashboard/{location_slug} and get
live pushes scoped to that one location.

A background loop (scheduler.py) watches for stays whose check-out
time has passed and emails a consumption report for that stay.

Run with:
    uvicorn main:app --host 0.0.0.0 --port 8000 --reload
"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, Set

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator

import db
import scheduler

load_dotenv()

logging.basicConfig(level=logging.INFO)

BASE_DIR = Path(__file__).parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    task = asyncio.create_task(scheduler.run_stay_report_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Water Flow Monitor", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


def default_state() -> dict:
    return {
        "flow_rate_lpm": 0.0,
        "total_liters": 0.0,
        "pulses": 0,
        "connected": False,
        "updated_at": None,
    }


# In-memory, per-location live state — purely for the dashboard. The
# database (db.py) is the durable record used for stay reports.
locations_state: Dict[str, dict] = {}
esp32_sockets: Dict[str, WebSocket] = {}


class DashboardHub:
    """Tracks connected browser dashboards per location and broadcasts to them."""

    def __init__(self) -> None:
        self.clients: Dict[str, Set[WebSocket]] = {}

    async def connect(self, location_slug: str, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.setdefault(location_slug, set()).add(ws)

    def disconnect(self, location_slug: str, ws: WebSocket) -> None:
        self.clients.get(location_slug, set()).discard(ws)

    async def broadcast(self, location_slug: str, message: dict) -> None:
        dead = []
        for ws in self.clients.get(location_slug, set()):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients[location_slug].discard(ws)


hub = DashboardHub()


# ------------------------------------------------------------------ pages

NO_CACHE_HEADERS = {"Cache-Control": "no-store"}


@app.get("/")
async def landing() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "locations.html", headers=NO_CACHE_HEADERS)


@app.get("/dashboard")
async def dashboard_page() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "index.html", headers=NO_CACHE_HEADERS)


# -------------------------------------------------------------- locations

@app.get("/api/locations")
async def api_locations() -> list:
    return [
        {"slug": loc.slug, "name": loc.name, **locations_state.get(loc.slug, default_state())}
        for loc in db.list_locations()
    ]


@app.get("/api/locations/{slug}")
async def api_location(slug: str) -> dict:
    loc = db.get_location_by_slug(slug)
    if not loc:
        raise HTTPException(404, "location not found")
    return {"slug": loc.slug, "name": loc.name, **locations_state.get(slug, default_state())}


@app.post("/api/locations/{slug}/reset")
async def reset_measurement(slug: str) -> dict:
    """Zero out the live dashboard's total volume / pulse count for one location.

    Does not touch stored readings — stay reports are unaffected.
    """
    state = locations_state.setdefault(slug, default_state())
    state.update(total_liters=0.0, pulses=0, updated_at=datetime.now().isoformat(timespec="seconds"))

    ws = esp32_sockets.get(slug)
    if ws is not None:
        try:
            await ws.send_text(json.dumps({"cmd": "reset"}))
        except Exception:
            pass

    await hub.broadcast(slug, {**state, "event": "reset"})
    return {"status": "ok", **state}


# ------------------------------------------------------------------ stays

class StayIn(BaseModel):
    location_slug: str
    recipient_email: str
    check_in: datetime
    check_out: datetime

    @field_validator("recipient_email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        if "@" not in v or "." not in v.split("@")[-1]:
            raise ValueError("not a valid email address")
        return v


def serialize_stay(stay: db.Stay, location_slug: Optional[str] = None) -> dict:
    return {
        "id": stay.id,
        "location_slug": location_slug,
        "recipient_email": stay.recipient_email,
        "check_in": stay.check_in.isoformat(timespec="minutes"),
        "check_out": stay.check_out.isoformat(timespec="minutes"),
        "status": stay.status,
        "total_liters": stay.total_liters,
        "sent_at": stay.sent_at.isoformat(timespec="minutes") if stay.sent_at else None,
        "error": stay.error,
    }


@app.post("/api/stays")
async def api_create_stay(payload: StayIn) -> dict:
    if payload.check_out <= payload.check_in:
        raise HTTPException(400, "check_out must be after check_in")

    location = db.get_or_create_location(payload.location_slug)
    stay = db.create_stay(location.id, payload.recipient_email, payload.check_in, payload.check_out)
    return serialize_stay(stay, location.slug)


@app.get("/api/stays")
async def api_list_stays(location_slug: Optional[str] = None) -> list:
    location_id = None
    if location_slug:
        loc = db.get_location_by_slug(location_slug)
        location_id = loc.id if loc else -1  # -1 -> guaranteed empty result for unknown slug
    return [serialize_stay(s, location_slug) for s in db.list_stays(location_id)]


@app.delete("/api/stays/{stay_id}")
async def api_delete_stay(stay_id: int) -> dict:
    if not db.delete_stay(stay_id):
        raise HTTPException(404, "stay not found")
    return {"status": "deleted", "id": stay_id}


# -------------------------------------------------------------- websockets

@app.websocket("/ws/esp32/{location_slug}")
async def esp32_endpoint(websocket: WebSocket, location_slug: str) -> None:
    """One ESP32 connects here per location and pushes one JSON reading per second."""
    await websocket.accept()
    location = db.get_or_create_location(location_slug)
    esp32_sockets[location_slug] = websocket

    state = locations_state.setdefault(location_slug, default_state())
    state["connected"] = True
    await hub.broadcast(location_slug, {**state, "event": "device_connected"})
    logging.info("[ESP32] %s connected", location_slug)

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue

            flow_rate_lpm = float(data.get("flow_rate_lpm", state["flow_rate_lpm"]))
            total_liters = float(data.get("total_liters", state["total_liters"]))
            pulses = int(data.get("pulses", state["pulses"]))
            tick_liters = float(data.get("tick_liters", 0.0))

            db.add_reading(location.id, flow_rate_lpm, tick_liters, pulses)

            state.update(
                flow_rate_lpm=flow_rate_lpm,
                total_liters=total_liters,
                pulses=pulses,
                connected=True,
                updated_at=datetime.now().isoformat(timespec="seconds"),
            )
            await hub.broadcast(location_slug, {**state, "event": "reading"})
    except WebSocketDisconnect:
        pass
    finally:
        if esp32_sockets.get(location_slug) is websocket:
            esp32_sockets.pop(location_slug, None)
        state["connected"] = False
        state["flow_rate_lpm"] = 0.0
        logging.info("[ESP32] %s disconnected", location_slug)
        await hub.broadcast(location_slug, {**state, "event": "device_disconnected"})


@app.websocket("/ws/dashboard/{location_slug}")
async def dashboard_endpoint(websocket: WebSocket, location_slug: str) -> None:
    """Browser dashboards connect here to receive live pushes for one location."""
    await hub.connect(location_slug, websocket)
    state = locations_state.get(location_slug, default_state())
    try:
        await websocket.send_json({**state, "event": "init"})
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        hub.disconnect(location_slug, websocket)
