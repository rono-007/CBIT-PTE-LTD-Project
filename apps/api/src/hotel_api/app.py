from __future__ import annotations

import asyncio
import json
import re
from typing import Any, AsyncIterator

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from hotel_core.allocator import is_room_valid_for_booking
from hotel_core.config import Settings
from hotel_core.db import HotelDatabase
from hotel_core.models import (
    ALL_ROOMS,
    ALLOWED_TOPICS,
    ActionSource,
    ActionStatus,
    ActionType,
    BookingStatus,
    DashboardSnapshot,
    ManualAssignRequest,
    ManualCleanRequest,
    ManualMoveRequest,
    ManualRepairRequest,
    ManualReplyRequest,
    WorkerLifecycle,
)


def require_same_origin_header(
    x_hotel_ops_request: str | None = Header(default=None, alias="X-Hotel-Ops-Request"),
) -> None:
    if x_hotel_ops_request != "1":
        raise HTTPException(
            status_code=403,
            detail="Missing or invalid X-Hotel-Ops-Request header for state-changing request.",
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings.from_env()
    db = HotelDatabase(cfg.hotel_db_path)
    db.ensure_run(cfg.run_id, cfg.hotel_mode.value, cfg.active_upstream_base_url)

    app = FastAPI(title="Hotel Operations API", version="0.1.0")
    app.state.settings = cfg
    app.state.db = db

    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=cfg.allowed_hosts + ["testserver"],
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Hotel-Ops-Request"],
    )

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        snap = db.get_dashboard_snapshot(cfg.run_id)
        return {
            "ok": True,
            "run_id": cfg.run_id,
            "mode": cfg.hotel_mode.value,
            "hotel_time": snap.hotel_time,
            "worker": snap.worker.model_dump(),
        }

    @app.get("/api/state", response_model=DashboardSnapshot)
    def get_state() -> DashboardSnapshot:
        return db.get_dashboard_snapshot(cfg.run_id)

    @app.get("/api/stream")
    async def stream_state(request: Request) -> StreamingResponse:
        async def event_generator() -> AsyncIterator[str]:
            last_payload = ""
            ticks = 0
            while True:
                if await request.is_disconnected():
                    break
                snap = db.get_dashboard_snapshot(cfg.run_id)
                payload = snap.model_dump_json()
                if payload != last_payload:
                    last_payload = payload
                    yield f"event: snapshot\ndata: {payload}\n\n"
                    ticks = 0
                else:
                    ticks += 1
                    if ticks >= 20:
                        yield ": keepalive\n\n"
                        ticks = 0
                await asyncio.sleep(0.5)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/worker/engage", dependencies=[Depends(require_same_origin_header)])
    def engage_worker() -> dict[str, str]:
        db.set_worker_lifecycle_request(cfg.run_id, WorkerLifecycle.RUNNING)
        snap = db.get_dashboard_snapshot(cfg.run_id)
        db.add_decision(
            run_id=cfg.run_id,
            hotel_time=snap.hotel_time,
            category="worker",
            trigger="operator",
            summary="Worker engaged",
            reason="Operator engaged autonomous polling and dispatch.",
        )
        return {"status": "running"}

    @app.post("/api/worker/pause", dependencies=[Depends(require_same_origin_header)])
    def pause_worker() -> dict[str, str]:
        db.set_worker_lifecycle_request(cfg.run_id, WorkerLifecycle.ARMED)
        snap = db.get_dashboard_snapshot(cfg.run_id)
        db.add_decision(
            run_id=cfg.run_id,
            hotel_time=snap.hotel_time,
            category="worker",
            trigger="operator",
            summary="Worker armed (paused)",
            reason="Operator paused automatic dispatch; worker remains armed.",
        )
        return {"status": "armed"}

    @app.post("/api/actions/assign", dependencies=[Depends(require_same_origin_header)])
    def manual_assign(req: ManualAssignRequest) -> dict[str, Any]:
        if req.room not in ALL_ROOMS:
            raise HTTPException(status_code=400, detail=f"Invalid room number {req.room}.")
        snap = db.get_dashboard_snapshot(cfg.run_id)
        booking = next((b for b in snap.bookings if b.booking_id == req.booking_id), None)
        if booking is None:
            raise HTTPException(status_code=404, detail=f"Booking {req.booking_id} not found.")
        if booking.status in (BookingStatus.CANCELLED, BookingStatus.CHECKED_OUT, BookingStatus.WALKED):
            raise HTTPException(
                status_code=409,
                detail=f"Booking {req.booking_id} has terminal status '{booking.status.value}'.",
            )
        room = next(r for r in snap.rooms if r.room_number == req.room)
        valid, reasons = is_room_valid_for_booking(room, booking)
        if not valid:
            raise HTTPException(
                status_code=409,
                detail=f"Room {req.room} is not valid for {req.booking_id}: {', '.join(reasons)}",
            )

        intent_id = db.record_action_intent(
            run_id=cfg.run_id,
            action_type=ActionType.ASSIGN,
            source=ActionSource.MANUAL,
            priority=5,
            target_key=f"assign:{req.booking_id}",
            payload={"booking_id": req.booking_id, "room": req.room},
            reason=req.reason,
            hotel_time=snap.hotel_time,
            status=ActionStatus.PENDING,
        )
        return {"intent_id": intent_id, "status": "pending"}

    @app.post("/api/actions/move/preview", dependencies=[Depends(require_same_origin_header)])
    def preview_move(req: ManualMoveRequest) -> dict[str, Any]:
        if req.target_room not in ALL_ROOMS:
            raise HTTPException(status_code=400, detail=f"Invalid room number {req.target_room}.")
        snap = db.get_dashboard_snapshot(cfg.run_id)
        booking = next((b for b in snap.bookings if b.booking_id == req.booking_id), None)
        if booking is None:
            raise HTTPException(status_code=404, detail=f"Booking {req.booking_id} not found.")
        room = next(r for r in snap.rooms if r.room_number == req.target_room)
        valid, reasons = is_room_valid_for_booking(room, booking)
        warnings: list[str] = []
        if room.floor == 1 and not (booking.step_free or booking.parsed_requirements.step_free_required):
            warnings.append("Uses scarce floor-1 step-free capacity.")
        if room.room_type != booking.room_type:
            warnings.append(f"Room type changes from {booking.room_type.value} to {room.room_type.value}.")
        return {
            "valid": valid,
            "blocking_reasons": reasons,
            "warnings": warnings,
            "from_room": booking.assigned_room,
            "to_room": req.target_room,
            "guest_name": booking.guest_name,
        }

    @app.post("/api/actions/move", dependencies=[Depends(require_same_origin_header)])
    def manual_move(req: ManualMoveRequest) -> dict[str, Any]:
        if req.target_room not in ALL_ROOMS:
            raise HTTPException(status_code=400, detail=f"Invalid room number {req.target_room}.")
        snap = db.get_dashboard_snapshot(cfg.run_id)
        booking = next((b for b in snap.bookings if b.booking_id == req.booking_id), None)
        if booking is None:
            raise HTTPException(status_code=404, detail=f"Booking {req.booking_id} not found.")
        room = next(r for r in snap.rooms if r.room_number == req.target_room)
        valid, reasons = is_room_valid_for_booking(room, booking)
        if not valid:
            raise HTTPException(
                status_code=409,
                detail=f"Target room {req.target_room} invalid: {', '.join(reasons)}",
            )
        intent_id = db.record_action_intent(
            run_id=cfg.run_id,
            action_type=ActionType.ASSIGN,
            source=ActionSource.MANUAL,
            priority=4,
            target_key=f"move:{req.booking_id}:{req.target_room}",
            payload={"booking_id": req.booking_id, "room": req.target_room},
            reason=req.reason,
            hotel_time=snap.hotel_time,
            status=ActionStatus.PENDING,
        )
        return {"intent_id": intent_id, "status": "pending"}

    @app.post("/api/actions/clean", dependencies=[Depends(require_same_origin_header)])
    def manual_clean(req: ManualCleanRequest) -> dict[str, Any]:
        if req.room not in ALL_ROOMS:
            raise HTTPException(status_code=400, detail=f"Invalid room number {req.room}.")
        snap = db.get_dashboard_snapshot(cfg.run_id)
        room = next(r for r in snap.rooms if r.room_number == req.room)
        if room.occupied:
            raise HTTPException(status_code=409, detail=f"Room {req.room} is occupied; cannot clean.")
        if room.cleaner_active:
            raise HTTPException(status_code=409, detail=f"Room {req.room} already has an active cleaner.")
        if room.restriction_reason:
            raise HTTPException(status_code=409, detail=f"Room {req.room} is restricted: {room.restriction_reason}")

        intent_id = db.record_action_intent(
            run_id=cfg.run_id,
            action_type=ActionType.CLEAN,
            source=ActionSource.MANUAL,
            priority=15,
            target_key=f"clean:{req.room}",
            payload={"room": req.room},
            reason=req.reason,
            hotel_time=snap.hotel_time,
            status=ActionStatus.PENDING,
        )
        return {"intent_id": intent_id, "status": "pending"}

    @app.post("/api/actions/repair", dependencies=[Depends(require_same_origin_header)])
    def manual_repair(req: ManualRepairRequest) -> dict[str, Any]:
        if req.room not in ALL_ROOMS:
            raise HTTPException(status_code=400, detail=f"Invalid room number {req.room}.")
        snap = db.get_dashboard_snapshot(cfg.run_id)
        room = next(r for r in snap.rooms if r.room_number == req.room)
        if room.repair_active:
            raise HTTPException(status_code=409, detail=f"Room {req.room} already has an active repair.")

        intent_id = db.record_action_intent(
            run_id=cfg.run_id,
            action_type=ActionType.REPAIR,
            source=ActionSource.MANUAL,
            priority=10,
            target_key=f"repair:{req.room}",
            payload={"room": req.room},
            reason=req.reason,
            hotel_time=snap.hotel_time,
            status=ActionStatus.PENDING,
        )
        return {"intent_id": intent_id, "status": "pending"}

    @app.post("/api/actions/reply", dependencies=[Depends(require_same_origin_header)])
    def manual_reply(req: ManualReplyRequest) -> dict[str, Any]:
        if not req.text.strip():
            raise HTTPException(status_code=400, detail="Reply text must not be empty.")
        invalid_topics = [t for t in req.topics if t not in ALLOWED_TOPICS]
        if invalid_topics or not req.topics:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid topics {invalid_topics}; allowed: {ALLOWED_TOPICS}",
            )
        if re.search(r"\b(refund\s+(approved|issued|granted|processed)|we\s+will\s+refund)\b", req.text.lower()):
            raise HTTPException(
                status_code=400,
                detail="Policy violation: replies must never promise or approve a refund.",
            )
        escalate = req.escalate or ("refund" in req.topics) or ("safety" in req.topics)

        snap = db.get_dashboard_snapshot(cfg.run_id)
        msg = next((m for m in snap.messages if m.message_id == req.message_id), None)
        if msg is None:
            raise HTTPException(status_code=404, detail=f"Message {req.message_id} not found.")

        intent_id = db.record_action_intent(
            run_id=cfg.run_id,
            action_type=ActionType.REPLY,
            source=ActionSource.MANUAL,
            priority=2 if "safety" in req.topics else 12,
            target_key=f"reply:{req.message_id}",
            payload={
                "message_id": req.message_id,
                "text": req.text.strip(),
                "topics": req.topics,
                "escalate": escalate,
            },
            reason=req.reason,
            hotel_time=snap.hotel_time,
            status=ActionStatus.PENDING,
        )
        return {"intent_id": intent_id, "status": "pending"}

    @app.post("/api/notices/{notice_id}/verify", dependencies=[Depends(require_same_origin_header)])
    def verify_notice(notice_id: str) -> dict[str, str]:
        snap = db.get_dashboard_snapshot(cfg.run_id)
        notice = next((n for n in snap.notices if n.notice_id == notice_id), None)
        if notice is None:
            raise HTTPException(status_code=404, detail=f"Notice {notice_id} not found.")
        updated_actions = [a.model_copy(update={"completed": True}).model_dump() for a in notice.actions]
        db.update_notice_status(cfg.run_id, notice_id, "verified", updated_actions)
        db.add_decision(
            run_id=cfg.run_id,
            hotel_time=snap.hotel_time,
            category="notice",
            trigger="operator",
            summary=f"Notice {notice_id} verified",
            reason="Operator verified completion of notice actions.",
        )
        return {"status": "verified"}

    return app


def main() -> None:
    cfg = Settings.from_env()
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.api_host, port=cfg.api_port, log_level="info")


if __name__ == "__main__":
    main()
