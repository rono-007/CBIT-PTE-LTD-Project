from __future__ import annotations

import os
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from hotel_core.config import Settings
from hotel_simulator.engine import HotelSimulatorEngine


class AssignBody(BaseModel):
    booking_id: str
    room: int


class RoomBody(BaseModel):
    room: int


class ReplyBody(BaseModel):
    message_id: str
    text: str
    topics: list[str]
    escalate: bool


def create_simulator_app(engine: Optional[HotelSimulatorEngine] = None) -> FastAPI:
    accel = float(os.environ.get("SIMULATOR_ACCELERATION", "1.33"))
    sim = engine or HotelSimulatorEngine(acceleration=accel, enforce_rate_limit=True)
    app = FastAPI(title="Local Hotel Simulator", version="0.1.0")
    app.state.engine = sim

    def _rate_guard() -> Optional[JSONResponse]:
        retry = sim.check_rate_limit()
        if retry is not None:
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded (max 5 req/s)"},
                headers={"Retry-After": str(retry)},
            )
        return None

    @app.get("/api/hotel/v1/status")
    def get_status() -> Any:
        if guard := _rate_guard():
            return guard
        return sim.get_status()

    @app.get("/api/hotel/v1/rooms")
    def get_rooms() -> Any:
        if guard := _rate_guard():
            return guard
        return sim.get_rooms()

    @app.get("/api/hotel/v1/bookings")
    def get_bookings() -> Any:
        if guard := _rate_guard():
            return guard
        return sim.get_bookings()

    @app.get("/api/hotel/v1/events")
    def get_events(after: Optional[str] = Query(default=None)) -> Any:
        if guard := _rate_guard():
            return guard
        return sim.get_events(after=after)

    @app.post("/api/hotel/v1/assign")
    def post_assign(body: AssignBody, response: Response) -> Any:
        if guard := _rate_guard():
            return guard
        code, data = sim.post_assign(body.booking_id, body.room)
        response.status_code = code
        return data

    @app.post("/api/hotel/v1/clean")
    def post_clean(body: RoomBody, response: Response) -> Any:
        if guard := _rate_guard():
            return guard
        code, data = sim.post_clean(body.room)
        response.status_code = code
        return data

    @app.post("/api/hotel/v1/repair")
    def post_repair(body: RoomBody, response: Response) -> Any:
        if guard := _rate_guard():
            return guard
        code, data = sim.post_repair(body.room)
        response.status_code = code
        return data

    @app.post("/api/hotel/v1/reply")
    def post_reply(body: ReplyBody, response: Response) -> Any:
        if guard := _rate_guard():
            return guard
        code, data = sim.post_reply(body.message_id, body.text, body.topics, body.escalate)
        response.status_code = code
        return data

    @app.post("/sim/advance")
    def advance(minutes: float = 15.0) -> dict[str, Any]:
        ht = sim.advance_minutes(minutes)
        return {"hotel_time": ht}

    @app.post("/sim/reset")
    def reset() -> dict[str, Any]:
        sim.load_default_day_scenario()
        return {"status": "reset", "hotel_time": sim.get_status()["hotel_time"]}

    return app


def main() -> None:
    cfg = Settings.from_env()
    app = create_simulator_app()
    uvicorn.run(app, host=cfg.simulator_host, port=cfg.simulator_port, log_level="info")


if __name__ == "__main__":
    main()
