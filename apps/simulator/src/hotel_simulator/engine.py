from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from hotel_core.clock import (
    ARRIVAL_WAIT_LIMIT_MIN,
    CLEANING_DURATION_MIN,
    REPAIR_DURATION_MIN,
    to_iso_utc,
)
from hotel_core.models import ALL_ROOMS, ROOM_TYPE_RANK, RoomType, room_floor, room_type_for_number


@dataclass
class SimRoom:
    room: int
    floor: int
    room_type: str
    occupied: bool = False
    dirty: bool = False
    cleaner_active: bool = False
    repair_active: bool = False
    occupant_booking_id: Optional[str] = None
    clean_finish_at: Optional[datetime] = None
    repair_finish_at: Optional[datetime] = None


@dataclass
class SimBooking:
    booking_id: str
    guest_name: str
    room_type: str
    status: str = "expected"
    assigned_room: Optional[int] = None
    step_free: bool = False
    comment: str = ""
    arrival_at: Optional[datetime] = None
    checkout_at: Optional[datetime] = None


@dataclass
class SimEvent:
    event_id: str
    type: str
    hotel_time: str
    payload: dict[str, Any]


@dataclass
class ScheduledTrigger:
    trigger_at_min: int  # minutes since 06:00
    fired: bool = False
    kind: str = ""
    data: dict[str, Any] = field(default_factory=dict)


class HotelSimulatorEngine:
    """Controllable 20-room hotel simulator covering 06:00 to 22:00."""

    def __init__(self, *, acceleration: float = 0.0, enforce_rate_limit: bool = True) -> None:
        self._lock = threading.Lock()
        self.base_date = datetime(2026, 6, 1, 6, 0, 0, tzinfo=timezone.utc)
        self.hotel_dt = self.base_date
        self.day_started = True
        self.day_ended = False
        self.acceleration = acceleration  # hotel minutes per real second (0 = manual clock)
        self.enforce_rate_limit = enforce_rate_limit
        self._last_real_tick = time.monotonic()
        self._req_timestamps: list[float] = []

        self.rooms: dict[int, SimRoom] = {
            rn: SimRoom(room=rn, floor=room_floor(rn), room_type=room_type_for_number(rn).value)
            for rn in ALL_ROOMS
        }
        self.bookings: dict[str, SimBooking] = {}
        self.events: list[SimEvent] = []
        self.replies: list[dict[str, Any]] = []
        self.triggers: list[ScheduledTrigger] = []
        self._hourly_bookings_snapshot: list[dict[str, Any]] = []
        self._last_snapshot_hour: int = -1
        self._event_counter = 0

        # Fault-injection hooks for testing
        self.fail_next_post_after_accept: Optional[str] = None  # e.g. "assign", "clean", "reply"

        self.load_default_day_scenario()

    def load_default_day_scenario(self) -> None:
        with self._lock:
            self.hotel_dt = self.base_date
            self.day_started = True
            self.day_ended = False
            self.rooms = {
                rn: SimRoom(room=rn, floor=room_floor(rn), room_type=room_type_for_number(rn).value)
                for rn in ALL_ROOMS
            }
            # Pre-dirty 2 rooms from previous night
            self.rooms[202].dirty = True
            self.rooms[303].dirty = True

            self.bookings = {
                "B001": SimBooking("B001", "Alice", "single", step_free=False, comment="Quiet room if possible"),
                "B002": SimBooking("B002", "Bob", "single", step_free=True, comment="Needs step-free access"),
                "B003": SimBooking("B003", "Clara", "double", comment="Not on floor 1 please"),
                "B004": SimBooking("B004", "David", "family", comment="Traveling with family"),
                "B005": SimBooking("B005", "Eva", "single", comment="Don't need step-free"),
                "B006": SimBooking("B006", "Frank", "double", comment="Early check-in if possible"),
            }
            self.events = []
            self.replies = []
            self._event_counter = 0
            self._last_snapshot_hour = -1
            self._refresh_hourly_snapshot_locked()

            self._emit_event_locked("day.started", {"message": "Hotel day 06:00 started"})

            self.triggers = [
                # Simultaneous arrivals at 06:30
                ScheduledTrigger(30, kind="arrival", data={"booking_id": "B001"}),
                ScheduledTrigger(30, kind="arrival", data={"booking_id": "B002"}),
                # Cancellation at 07:10 (between hourly snapshots!)
                ScheduledTrigger(70, kind="cancel", data={"booking_id": "B005"}),
                # Arrival + checkout
                ScheduledTrigger(90, kind="arrival", data={"booking_id": "B003"}),
                ScheduledTrigger(120, kind="arrival", data={"booking_id": "B004"}),
                ScheduledTrigger(180, kind="checkout", data={"booking_id": "B001"}),
                # Multi-topic message: safety + negated refund
                ScheduledTrigger(
                    210,
                    kind="message",
                    data={
                        "message_id": "M001",
                        "booking_id": "B003",
                        "guest_name": "Clara",
                        "text": "I don't want a refund, but the socket is sparking in my room!",
                    },
                ),
                # Refund + noise message
                ScheduledTrigger(
                    240,
                    kind="message",
                    data={
                        "message_id": "M002",
                        "booking_id": "B004",
                        "guest_name": "David",
                        "text": "There is loud construction noise next door and I want a refund.",
                    },
                ),
                # Midday notice at 12:00 (360 min after 06:00): close floor 3 by 13:30
                ScheduledTrigger(
                    360,
                    kind="notice",
                    data={
                        "notice_id": "N001",
                        "text": "Urgent maintenance: Floor 3 is closed due to a water pipe shutoff. Please vacate all guests from floor 3 by 13:30.",
                    },
                ),
                ScheduledTrigger(420, kind="arrival", data={"booking_id": "B006"}),
                ScheduledTrigger(600, kind="checkout", data={"booking_id": "B003"}),
                ScheduledTrigger(960, kind="day_end", data={}),
            ]

    def _now_iso_locked(self) -> str:
        return to_iso_utc(self.hotel_dt)

    def _emit_event_locked(self, ev_type: str, payload: dict[str, Any]) -> None:
        self._event_counter += 1
        self.events.append(
            SimEvent(
                event_id=f"sim-ev-{self._event_counter:04d}",
                type=ev_type,
                hotel_time=self._now_iso_locked(),
                payload=payload,
            )
        )

    def _refresh_hourly_snapshot_locked(self) -> None:
        self._hourly_bookings_snapshot = [
            {
                "booking_id": b.booking_id,
                "guest_name": b.guest_name,
                "room_type": b.room_type,
                "status": b.status,
                "assigned_room": b.assigned_room,
                "step_free": b.step_free,
                "comment": b.comment,
            }
            for b in self.bookings.values()
        ]
        self._last_snapshot_hour = self.hotel_dt.hour

    def _tick_real_clock_locked(self) -> None:
        if self.acceleration <= 0:
            return
        now = time.monotonic()
        elapsed = now - self._last_real_tick
        self._last_real_tick = now
        if elapsed > 0:
            self._advance_locked(elapsed * self.acceleration)

    def advance_minutes(self, minutes: float) -> str:
        with self._lock:
            self._advance_locked(minutes)
            return self._now_iso_locked()

    def _advance_locked(self, minutes: float) -> None:
        target = self.hotel_dt + timedelta(minutes=minutes)
        end_of_day = self.base_date + timedelta(hours=16)  # 22:00
        if target > end_of_day:
            target = end_of_day
        self.hotel_dt = target

        elapsed_min = (self.hotel_dt - self.base_date).total_seconds() / 60.0

        # Hourly booking snapshot refresh
        if self.hotel_dt.hour != self._last_snapshot_hour:
            self._refresh_hourly_snapshot_locked()

        # Complete cleaning & repair jobs
        for r in self.rooms.values():
            if r.cleaner_active and r.clean_finish_at and self.hotel_dt >= r.clean_finish_at:
                r.cleaner_active = False
                r.dirty = False
                r.clean_finish_at = None
                self._emit_event_locked("cleaning.finished", {"room": r.room})
            if r.repair_active and r.repair_finish_at and self.hotel_dt >= r.repair_finish_at:
                r.repair_active = False
                r.repair_finish_at = None
                self._emit_event_locked("repair.finished", {"room": r.room})

        # Walked waiting arrivals (> 30 hotel minutes)
        for b in self.bookings.values():
            if b.status == "waiting" and b.arrival_at:
                waited = (self.hotel_dt - b.arrival_at).total_seconds() / 60.0
                if waited > ARRIVAL_WAIT_LIMIT_MIN:
                    b.status = "walked"
                    self._emit_event_locked("guest.walked", {"booking_id": b.booking_id})

        # Fire scheduled triggers
        for trig in self.triggers:
            if not trig.fired and elapsed_min >= trig.trigger_at_min:
                trig.fired = True
                self._fire_trigger_locked(trig)

    def _fire_trigger_locked(self, trig: ScheduledTrigger) -> None:
        if trig.kind == "arrival":
            bid = trig.data["booking_id"]
            b = self.bookings.get(bid)
            if b and b.status == "expected":
                b.status = "waiting"
                b.arrival_at = self.hotel_dt
                self._emit_event_locked(
                    "guest.arrived",
                    {
                        "booking_id": b.booking_id,
                        "guest_name": b.guest_name,
                        "room_type": b.room_type,
                        "step_free": b.step_free,
                        "comment": b.comment,
                    },
                )
        elif trig.kind == "cancel":
            bid = trig.data["booking_id"]
            b = self.bookings.get(bid)
            if b and b.status in ("expected", "waiting"):
                b.status = "cancelled"
                self._emit_event_locked("booking.cancelled", {"booking_id": bid})
        elif trig.kind == "checkout":
            bid = trig.data["booking_id"]
            b = self.bookings.get(bid)
            if b and b.status == "checked_in" and b.assigned_room:
                rn = b.assigned_room
                b.status = "checked_out"
                b.checkout_at = self.hotel_dt
                r = self.rooms[rn]
                r.occupied = False
                r.occupant_booking_id = None
                r.dirty = True
                self._emit_event_locked(
                    "guest.checked_out", {"booking_id": bid, "room": rn}
                )
        elif trig.kind == "message":
            self._emit_event_locked("message.received", trig.data)
        elif trig.kind == "notice":
            self._emit_event_locked("notice.received", trig.data)
        elif trig.kind == "day_end":
            self.day_ended = True
            self._emit_event_locked("day.ended", {"message": "Hotel day 22:00 ended"})

    def check_rate_limit(self) -> Optional[float]:
        if not self.enforce_rate_limit:
            return None
        now = time.monotonic()
        self._req_timestamps = [t for t in self._req_timestamps if now - t < 1.0]
        if len(self._req_timestamps) >= 5:
            return 0.5
        self._req_timestamps.append(now)
        return None

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            self._tick_real_clock_locked()
            return {
                "hotel_time": self._now_iso_locked(),
                "day_started": self.day_started,
                "day_ended": self.day_ended,
            }

    def get_rooms(self) -> dict[str, Any]:
        with self._lock:
            self._tick_real_clock_locked()
            return {
                "hotel_time": self._now_iso_locked(),
                "rooms": [
                    {
                        "room": r.room,
                        "floor": r.floor,
                        "room_type": r.room_type,
                        "occupied": r.occupied,
                        "dirty": r.dirty,
                        "cleaner_active": r.cleaner_active,
                        "repair_active": r.repair_active,
                        "occupant_booking_id": r.occupant_booking_id,
                    }
                    for r in sorted(self.rooms.values(), key=lambda x: x.room)
                ],
            }

    def get_bookings(self) -> dict[str, Any]:
        with self._lock:
            self._tick_real_clock_locked()
            return {
                "hotel_time": self._now_iso_locked(),
                "bookings": list(self._hourly_bookings_snapshot),
            }

    def get_events(self, after: Optional[str] = None, page_size: int = 50) -> dict[str, Any]:
        with self._lock:
            self._tick_real_clock_locked()
            start_idx = 0
            if after is not None:
                try:
                    start_idx = int(after)
                except ValueError:
                    start_idx = 0
            page = self.events[start_idx : start_idx + page_size]
            next_idx = start_idx + len(page)
            return {
                "hotel_time": self._now_iso_locked(),
                "events": [
                    {
                        "event_id": e.event_id,
                        "type": e.type,
                        "hotel_time": e.hotel_time,
                        "payload": e.payload,
                    }
                    for e in page
                ],
                "next_cursor": str(next_idx),
                "has_more": next_idx < len(self.events),
            }

    def post_assign(self, booking_id: str, room_num: int) -> tuple[int, dict[str, Any]]:
        with self._lock:
            self._tick_real_clock_locked()
            b = self.bookings.get(booking_id)
            r = self.rooms.get(room_num)
            if not b or not r:
                return 404, {"detail": "Booking or room not found"}
            if b.status in ("cancelled", "checked_out", "walked"):
                return 409, {"detail": f"Booking {booking_id} is {b.status}"}
            if r.occupied or r.dirty or r.cleaner_active:
                return 409, {"detail": f"Room {room_num} is not available"}
            if ROOM_TYPE_RANK[RoomType(r.room_type)] < ROOM_TYPE_RANK[RoomType(b.room_type)]:
                return 400, {"detail": "Room is undersized"}
            if b.step_free and r.floor != 1:
                return 400, {"detail": "Step-free guest requires floor 1"}

            # If moving from previous room, vacate previous room
            if b.assigned_room and b.assigned_room != room_num:
                old_r = self.rooms[b.assigned_room]
                old_r.occupied = False
                old_r.occupant_booking_id = None
                old_r.dirty = True

            b.status = "checked_in"
            b.assigned_room = room_num
            r.occupied = True
            r.occupant_booking_id = booking_id
            self._emit_event_locked("guest.checked_in", {"booking_id": booking_id, "room": room_num})

            if self.fail_next_post_after_accept == "assign":
                self.fail_next_post_after_accept = None
                return 502, {"detail": "Simulated gateway failure after accepting assign"}
            return 200, {"ok": True, "hotel_time": self._now_iso_locked()}

    def post_clean(self, room_num: int) -> tuple[int, dict[str, Any]]:
        with self._lock:
            self._tick_real_clock_locked()
            r = self.rooms.get(room_num)
            if not r:
                return 404, {"detail": "Room not found"}
            if r.occupied:
                return 409, {"detail": "Room is occupied"}
            if r.cleaner_active:
                return 409, {"detail": "Cleaner already active"}
            active_cleaners = sum(1 for x in self.rooms.values() if x.cleaner_active)
            if active_cleaners >= 2:
                return 409, {"detail": "All cleaners busy"}
            r.cleaner_active = True
            r.clean_finish_at = self.hotel_dt + timedelta(minutes=CLEANING_DURATION_MIN)
            self._emit_event_locked("cleaning.started", {"room": room_num})
            if self.fail_next_post_after_accept == "clean":
                self.fail_next_post_after_accept = None
                return 502, {"detail": "Simulated gateway failure after accepting clean"}
            return 200, {"ok": True, "hotel_time": self._now_iso_locked()}

    def post_repair(self, room_num: int) -> tuple[int, dict[str, Any]]:
        with self._lock:
            self._tick_real_clock_locked()
            r = self.rooms.get(room_num)
            if not r:
                return 404, {"detail": "Room not found"}
            if r.repair_active:
                return 409, {"detail": "Repair already active in room"}
            active_repairs = sum(1 for x in self.rooms.values() if x.repair_active)
            if active_repairs >= 1:
                return 409, {"detail": "Repair technician busy"}
            r.repair_active = True
            r.repair_finish_at = self.hotel_dt + timedelta(minutes=REPAIR_DURATION_MIN)
            self._emit_event_locked("repair.started", {"room": room_num})
            return 200, {"ok": True, "hotel_time": self._now_iso_locked()}

    def post_reply(
        self, message_id: str, text: str, topics: list[str], escalate: bool
    ) -> tuple[int, dict[str, Any]]:
        with self._lock:
            self._tick_real_clock_locked()
            self.replies.append(
                {
                    "message_id": message_id,
                    "text": text,
                    "topics": topics,
                    "escalate": escalate,
                    "hotel_time": self._now_iso_locked(),
                }
            )
            if self.fail_next_post_after_accept == "reply":
                self.fail_next_post_after_accept = None
                return 502, {"detail": "Simulated gateway failure after accepting reply"}
            return 200, {"ok": True, "hotel_time": self._now_iso_locked()}
