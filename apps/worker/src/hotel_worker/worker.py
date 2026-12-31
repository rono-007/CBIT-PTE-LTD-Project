from __future__ import annotations

import json
import os
import signal
import time
import uuid
from pathlib import Path
from typing import Optional

from hotel_core.allocator import allocate_arrivals, is_room_valid_for_booking
from hotel_core.clock import CLEANER_COUNT, REPAIR_TECH_COUNT, hotel_minutes_between
from hotel_core.config import Settings
from hotel_core.db import HotelDatabase
from hotel_core.housekeeping import select_cleaning_dispatches
from hotel_core.messages import classify_message, compose_reply_text
from hotel_core.notices import extract_notice_release_at
from hotel_core.models import (
    ActionSource,
    ActionStatus,
    ActionType,
    BookingStatus,
    ROOM_TYPE_RANK,
    RoomType,
    WorkerLifecycle,
)
from hotel_core.upstream import UpstreamClient, UpstreamError
from hotel_worker.dispatcher import Dispatcher


class HotelWorker:
    """Autonomous hotel operations worker with arm/engage/resume lifecycle."""

    def __init__(
        self,
        settings: Settings,
        db: Optional[HotelDatabase] = None,
        upstream: Optional[UpstreamClient] = None,
    ) -> None:
        self.settings = settings
        self.db = db or HotelDatabase(settings.hotel_db_path)
        self.upstream = upstream or UpstreamClient(settings)
        self.dispatcher = Dispatcher(self.db, self.upstream, settings.run_id)
        self.worker_id = f"worker-{uuid.uuid4().hex[:8]}"
        self.pid = os.getpid()
        self._stop_requested = False
        self._bootstrapped = False
        self._last_bookings_hotel_time: Optional[str] = None
        self._last_poll_mono = 0.0
        self._last_rooms_poll_mono = 0.0
        self._unknown_assign_attempts: dict[str, set[tuple[str, int]]] = {}
        self._unknown_tried_rooms: dict[str, set[int]] = {}

    def arm(self) -> None:
        """Initialize run, acquire single-worker lock, and verify local readiness."""
        self.db.ensure_run(
            self.settings.run_id,
            self.settings.hotel_mode.value,
            self.settings.active_upstream_base_url,
        )
        initial_lifecycle = (
            WorkerLifecycle.RUNNING if self.settings.worker_auto_engage else WorkerLifecycle.ARMED
        )
        self.db.acquire_worker_lock(
            self.settings.run_id,
            self.worker_id,
            self.pid,
            initial_lifecycle,
        )

    def stop(self) -> None:
        self._stop_requested = True
        self.db.release_worker_lock(self.settings.run_id, self.worker_id)

    def _current_lifecycle(self) -> WorkerLifecycle:
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)
        return snap.worker.lifecycle

    def _fetch_all_bookings(self, hotel_time: str) -> tuple[list[dict[str, object]], str]:
        """Fetch all pages of /bookings (supports Azzurro page/pages and cursor pagination)."""
        all_items: list[dict[str, object]] = []
        seen_ids: set[str] = set()
        ht_out = hotel_time

        def _collect(bk_resp: object) -> None:
            nonlocal ht_out
            bk_list = (
                bk_resp.get("bookings", []) if isinstance(bk_resp, dict) else bk_resp
            ) or []
            if isinstance(bk_resp, dict) and bk_resp.get("hotel_time"):
                ht_out = str(bk_resp["hotel_time"])
            for item in bk_list:
                bid = str(item.get("booking_id") or item.get("id") or "")
                if bid and bid not in seen_ids:
                    seen_ids.add(bid)
                    all_items.append(item)

        first_resp = self.upstream.get_bookings()
        if self.settings.hotel_mode.value != "simulator":
            try:
                Path("data").mkdir(parents=True, exist_ok=True)
                Path("data/bookings_raw.json").write_text(
                    json.dumps(first_resp, indent=2), encoding="utf-8"
                )
            except Exception:
                pass
        _collect(first_resp)

        if isinstance(first_resp, dict):
            cur_page = int(first_resp.get("page") or 1)
            total_pages = int(first_resp.get("pages") or 1)
            if total_pages > cur_page:
                for p in range(cur_page + 1, min(total_pages, 25) + 1):
                    try:
                        page_resp = self.upstream.get_bookings(page=p)
                    except TypeError:
                        page_resp = self.upstream._request("GET", "/bookings", params={"page": str(p)})
                    _collect(page_resp)
                return all_items, ht_out

            raw_next = (
                first_resp.get("next_cursor")
                if first_resp.get("next_cursor") is not None
                else first_resp.get("next")
            )
            has_more = first_resp.get("has_more")
            cursor: Optional[str] = str(raw_next) if raw_next is not None else None
            for _ in range(10):
                if not cursor or (has_more is False):
                    break
                before_count = len(all_items)
                next_resp = self.upstream._request("GET", "/bookings", params={"after": cursor})
                _collect(next_resp)
                if not isinstance(next_resp, dict) or len(all_items) == before_count:
                    break
                raw_next = (
                    next_resp.get("next_cursor")
                    if next_resp.get("next_cursor") is not None
                    else next_resp.get("next")
                )
                has_more = next_resp.get("has_more")
                cursor = str(raw_next) if raw_next is not None else None

        return all_items, ht_out

    def _poll_upstream(self) -> Optional[str]:
        """Poll status, drain event pages, refresh rooms, and hourly bookings."""
        status_data = self.upstream.get_status()
        hotel_time = str(status_data.get("hotel_time") or "")
        day_started = bool(status_data.get("day_started", True))
        day_ended = bool(status_data.get("day_ended", False))
        official_score = status_data.get("score") or status_data.get("official_score")

        self.db.update_run_status(
            self.settings.run_id,
            hotel_time=hotel_time or None,
            day_started=day_started,
            day_ended=day_ended,
            official_score=official_score,
        )

        # On bootstrap, load rooms & hourly bookings BEFORE draining events
        if not self._bootstrapped:
            rooms_resp = self.upstream.get_rooms()
            rooms_list = (
                rooms_resp.get("rooms", []) if isinstance(rooms_resp, dict) else rooms_resp
            ) or []
            ht = (
                str(rooms_resp.get("hotel_time") or hotel_time or "")
                if isinstance(rooms_resp, dict)
                else (hotel_time or "")
            )
            if ht:
                hotel_time = ht
            self.db.merge_rooms_snapshot(self.settings.run_id, rooms_list, hotel_time)
            self._last_rooms_poll_mono = time.monotonic()

            bk_list, ht = self._fetch_all_bookings(hotel_time)
            if ht:
                hotel_time = ht
            self.db.merge_bookings_snapshot(self.settings.run_id, bk_list, hotel_time)
            self._last_bookings_hotel_time = hotel_time

        # Drain event pages of up to 50 using opaque cursor
        cursor = self.db.get_run_cursor(self.settings.run_id)
        pages = 0
        total_new_events = 0
        while pages < 20:
            ev_resp = self.upstream.get_events(after=cursor)
            events_list = ev_resp.get("events") or []
            raw_next = (
                ev_resp.get("next_cursor")
                if ev_resp.get("next_cursor") is not None
                else ev_resp.get("next")
            )
            next_cursor = str(raw_next) if raw_next is not None else None
            ev_hotel_time = str(ev_resp.get("hotel_time") or hotel_time or "")
            if ev_hotel_time:
                hotel_time = ev_hotel_time
            if events_list or (next_cursor and next_cursor != cursor):
                applied = self.db.persist_event_page_tx(
                    self.settings.run_id,
                    events_list,
                    next_cursor,
                    hotel_time or None,
                )
                total_new_events += applied
                cursor = next_cursor
            has_more = ev_resp.get("has_more")
            if has_more is False or (has_more is None and len(events_list) < 50):
                break
            if not next_cursor or len(events_list) == 0:
                break
            pages += 1

        # Refresh rooms on new events or at least every 4 seconds while running
        now_mono = time.monotonic()
        if self._bootstrapped and (total_new_events > 0 or now_mono - self._last_rooms_poll_mono >= 4.0):
            rooms_resp = self.upstream.get_rooms()
            rooms_list = (
                rooms_resp.get("rooms", []) if isinstance(rooms_resp, dict) else rooms_resp
            ) or []
            ht = (
                str(rooms_resp.get("hotel_time") or hotel_time or "")
                if isinstance(rooms_resp, dict)
                else (hotel_time or "")
            )
            if ht:
                hotel_time = ht
            self.db.merge_rooms_snapshot(self.settings.run_id, rooms_list, hotel_time)
            self._last_rooms_poll_mono = now_mono

        if (
            self._bootstrapped
            and hotel_time
            and self._last_bookings_hotel_time
            and hotel_minutes_between(self._last_bookings_hotel_time, hotel_time) >= 60.0
        ):
            bk_list, ht = self._fetch_all_bookings(hotel_time)
            if ht:
                hotel_time = ht
            self.db.merge_bookings_snapshot(self.settings.run_id, bk_list, hotel_time)
            self._last_bookings_hotel_time = hotel_time

        self._bootstrapped = True
        return hotel_time or None

    def step_once(self) -> None:
        """Execute one worker cycle: manual commands, poll, reconcile, and autonomous policy."""
        lifecycle = self._current_lifecycle()

        # Always process queued manual commands if armed or running
        for intent in self.db.get_pending_manual_intents(self.settings.run_id):
            self.dispatcher.dispatch_intent(intent)

        if lifecycle != WorkerLifecycle.RUNNING:
            # In ARMED state, do a lightweight status check at most every 2s to stay connected
            if time.monotonic() - self._last_poll_mono >= 2.0:
                self._last_poll_mono = time.monotonic()
                try:
                    st = self.upstream.get_status()
                    ht = st.get("hotel_time")
                    if ht:
                        self.db.update_run_status(
                            self.settings.run_id,
                            hotel_time=str(ht),
                            day_started=bool(st.get("day_started", False)),
                            day_ended=bool(st.get("day_ended", False)),
                        )
                    self.db.update_worker_heartbeat(
                        self.settings.run_id,
                        self.worker_id,
                        lifecycle=lifecycle,
                        upstream_connected=True,
                        last_poll_at=str(ht) if ht else None,
                    )
                except UpstreamError as exc:
                    self.db.update_worker_heartbeat(
                        self.settings.run_id,
                        self.worker_id,
                        lifecycle=lifecycle,
                        upstream_connected=False,
                        last_error=str(exc),
                    )
            return

        # RUNNING state: poll upstream, reconcile uncertain writes, and run policy
        try:
            hotel_time = self._poll_upstream()
            self._last_poll_mono = time.monotonic()
            self.dispatcher.reconcile_uncertain_intents()
            self.db.update_worker_heartbeat(
                self.settings.run_id,
                self.worker_id,
                lifecycle=WorkerLifecycle.RUNNING,
                upstream_connected=True,
                last_poll_at=hotel_time,
            )
        except UpstreamError as exc:
            self.db.update_worker_heartbeat(
                self.settings.run_id,
                self.worker_id,
                lifecycle=WorkerLifecycle.RUNNING,
                upstream_connected=False,
                last_error=str(exc),
            )
            return

        snap = self.db.get_dashboard_snapshot(self.settings.run_id)
        if snap.day_ended:
            return

        self._run_autonomous_policy(snap.hotel_time or hotel_time or "")

    def _run_autonomous_policy(self, hotel_time: str) -> None:
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)

        # Release any timed notice restrictions whose hold window (e.g. "for one hour") has expired
        if hotel_time:
            expired_rooms = [
                r.room_number
                for r in snap.rooms
                if r.restriction_reason is not None
                and r.restricted_until is not None
                and hotel_minutes_between(r.restricted_until, hotel_time) >= 0
            ]
            if expired_rooms:
                with self.db.transaction() as conn:
                    for rn in expired_rooms:
                        conn.execute(
                            "UPDATE rooms SET restriction_reason = NULL, restricted_until = NULL WHERE run_id = ? AND room_number = ?",
                            (self.settings.run_id, rn),
                        )
                snap = self.db.get_dashboard_snapshot(self.settings.run_id)

        notice_blocked_rooms: set[int] = {
            r.room_number for r in snap.rooms if r.restriction_reason is not None
        }
        for n in snap.notices:
            release_at = extract_notice_release_at(n.original_text, n.deadline_at)
            if release_at and hotel_time and hotel_minutes_between(release_at, hotel_time) >= 0:
                continue
            notice_blocked_rooms.update(n.affected_rooms)

        # 1. Urgent safety replies first (never delayed by repair queue)
        for msg in snap.messages:
            if msg.replied:
                continue
            cls = classify_message(msg.text)
            if not cls.is_safety_urgent:
                continue
            if self.db.has_active_intent(self.settings.run_id, ActionType.REPLY, f"reply:{msg.message_id}"):
                continue
            repair_confirmed = bool(
                msg.room_number
                and any(
                    r.room_number == msg.room_number and r.status in ("dispatched", "in_progress")
                    for r in snap.repairs
                )
            )
            reply_text = compose_reply_text(
                cls,
                guest_name=msg.guest_name,
                room_number=msg.room_number,
                repair_confirmed=repair_confirmed,
            )
            intent_id = self.db.record_action_intent(
                run_id=self.settings.run_id,
                action_type=ActionType.REPLY,
                source=ActionSource.AUTO,
                priority=1,
                target_key=f"reply:{msg.message_id}",
                payload={
                    "message_id": msg.message_id,
                    "text": reply_text,
                    "topics": cls.topics,
                    "escalate": cls.escalate,
                },
                reason="Urgent safety message requires reply within 30 hotel minutes.",
                hotel_time=hotel_time,
            )
            intent = next(
                i
                for i in self.db.get_dashboard_snapshot(self.settings.run_id).action_history
                if i.intent_id == intent_id
            )
            self.dispatcher.dispatch_intent(intent)

        # Refresh snapshot after urgent replies
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)

        # Compute earliest active notice deadline to balance urgent arrivals vs. notice moves
        min_notice_mins: Optional[float] = None
        for n in snap.notices:
            if n.status != "verified" and n.deadline_at and hotel_time:
                mins = hotel_minutes_between(hotel_time, n.deadline_at)
                if min_notice_mins is None or mins < min_notice_mins:
                    min_notice_mins = mins

        def _process_waiting_arrivals(only_imminent: bool = False) -> None:
            cur_snap = self.db.get_dashboard_snapshot(self.settings.run_id)
            waiting = [
                b
                for b in cur_snap.bookings
                if b.status == BookingStatus.WAITING
                and b.assigned_room is None
                and not self.db.has_active_intent(
                    self.settings.run_id, ActionType.ASSIGN, f"assign:{b.booking_id}"
                )
            ]
            if only_imminent and hotel_time:
                waiting = [
                    b
                    for b in waiting
                    if b.arrival_deadline
                    and hotel_minutes_between(hotel_time, b.arrival_deadline) <= 20.0
                ]
            if waiting:
                for b in waiting:
                    extra_blocked = set(notice_blocked_rooms) | self._unknown_tried_rooms.get(b.booking_id, set())
                    decisions = allocate_arrivals(
                        [b],
                        cur_snap.rooms,
                        future_bookings=cur_snap.bookings,
                        notice_blocked_rooms=extra_blocked,
                    ) if len(waiting) == 1 else []
                if len(waiting) > 1:
                    all_excluded = set(notice_blocked_rooms)
                    for b in waiting:
                        all_excluded |= self._unknown_tried_rooms.get(b.booking_id, set())
                    decisions = allocate_arrivals(
                        waiting,
                        cur_snap.rooms,
                        future_bookings=cur_snap.bookings,
                        notice_blocked_rooms=all_excluded,
                    )
                for dec in decisions:
                    intent_id = self.db.record_action_intent(
                        run_id=self.settings.run_id,
                        action_type=ActionType.ASSIGN,
                        source=ActionSource.AUTO,
                        priority=5,
                        target_key=f"assign:{dec.booking_id}",
                        payload={"booking_id": dec.booking_id, "room": dec.room_number},
                        reason=dec.reason,
                        hotel_time=hotel_time,
                    )
                    intent = next(
                        i
                        for i in self.db.get_dashboard_snapshot(self.settings.run_id).action_history
                        if i.intent_id == intent_id
                    )
                    res = self.dispatcher.dispatch_intent(intent)
                    if res == ActionStatus.CONFIRMED:
                        b_obj = next((x for x in waiting if x.booking_id == dec.booking_id), None)
                        if b_obj and b_obj.guest_name == "Guest" and b_obj.last_event_seq > 0:
                            self._verify_unknown_booking_seated(b_obj.booking_id, dec.room_number, hotel_time)

        # If a notice has ample headroom (>50m), seat urgent waiting arrivals (<20m left) first
        if min_notice_mins is not None and min_notice_mins > 50.0:
            _process_waiting_arrivals(only_imminent=True)
            snap = self.db.get_dashboard_snapshot(self.settings.run_id)

        # 2. Notice-required guest moves (shifted to top priority before deadline)
        rooms_by_num = {r.room_number: r for r in snap.rooms}
        for notice in snap.notices:
            if notice.status == "verified":
                continue
            updated = False
            new_actions = []
            handled_bookings: set[str] = set()
            for act in notice.actions:
                if act.action_kind == "move_guest" and not act.completed and act.booking_id:
                    handled_bookings.add(act.booking_id)
                    booking = next((b for b in snap.bookings if b.booking_id == act.booking_id), None)
                    room_still_occupied = bool(
                        booking
                        and booking.assigned_room in notice.affected_rooms
                        and (
                            rooms_by_num.get(booking.assigned_room) is None
                            or rooms_by_num[booking.assigned_room].occupied
                        )
                    )
                    if booking is None or booking.assigned_room not in notice.affected_rooms or not room_still_occupied:
                        act = act.model_copy(update={"completed": True})
                        updated = True
                    elif not self.db.has_active_intent(
                        self.settings.run_id, ActionType.ASSIGN, f"move:{booking.booking_id}"
                    ):
                        decs = allocate_arrivals(
                            [booking],
                            snap.rooms,
                            future_bookings=snap.bookings,
                            notice_blocked_rooms=notice_blocked_rooms,
                        )
                        if decs:
                            dec = decs[0]
                            reason = f"Notice {notice.notice_id}: {dec.reason}"
                            intent_id = self.db.record_action_intent(
                                run_id=self.settings.run_id,
                                action_type=ActionType.ASSIGN,
                                source=ActionSource.AUTO,
                                priority=3,
                                target_key=f"move:{booking.booking_id}",
                                payload={"booking_id": booking.booking_id, "room": dec.room_number},
                                reason=reason,
                                hotel_time=hotel_time,
                            )
                            intent = next(
                                i
                                for i in self.db.get_dashboard_snapshot(self.settings.run_id).action_history
                                if i.intent_id == intent_id
                            )
                            res = self.dispatcher.dispatch_intent(intent)
                            if res == ActionStatus.CONFIRMED:
                                act = act.model_copy(update={"completed": True})
                                updated = True
                                snap = self.db.get_dashboard_snapshot(self.settings.run_id)
                                rooms_by_num = {r.room_number: r for r in snap.rooms}
                new_actions.append(act)

            # Catch any occupant in affected_rooms not originally listed in notice.actions
            for rn in notice.affected_rooms:
                r = rooms_by_num.get(rn)
                if (
                    r
                    and r.occupied
                    and r.occupant_booking_id
                    and r.occupant_booking_id not in handled_bookings
                    and not self.db.has_active_intent(
                        self.settings.run_id, ActionType.ASSIGN, f"move:{r.occupant_booking_id}"
                    )
                ):
                    booking = next(
                        (b for b in snap.bookings if b.booking_id == r.occupant_booking_id),
                        None,
                    )
                    if booking:
                        decs = allocate_arrivals(
                            [booking],
                            snap.rooms,
                            future_bookings=snap.bookings,
                            notice_blocked_rooms=notice_blocked_rooms,
                        )
                        if decs:
                            dec = decs[0]
                            intent_id = self.db.record_action_intent(
                                run_id=self.settings.run_id,
                                action_type=ActionType.ASSIGN,
                                source=ActionSource.AUTO,
                                priority=3,
                                target_key=f"move:{booking.booking_id}",
                                payload={"booking_id": booking.booking_id, "room": dec.room_number},
                                reason=f"Notice {notice.notice_id}: {dec.reason}",
                                hotel_time=hotel_time,
                            )
                            intent = next(
                                i
                                for i in self.db.get_dashboard_snapshot(self.settings.run_id).action_history
                                if i.intent_id == intent_id
                            )
                            self.dispatcher.dispatch_intent(intent)
                            updated = True

            # Verify notice only once moves are done AND required rooms are unoccupied (and clean if requested)
            requires_clean = "clean" in notice.original_text.lower()
            all_rooms_ready = all(
                (not rooms_by_num[rn].occupied)
                and (not requires_clean or not rooms_by_num[rn].dirty)
                for rn in notice.affected_rooms
                if rn in rooms_by_num
            )
            all_done = all(a.completed for a in new_actions) and all_rooms_ready
            if updated or (all_done and not notice.unresolved_detail):
                new_status = "verified" if all_done and not notice.unresolved_detail else notice.status
                self.db.update_notice_status(
                    self.settings.run_id,
                    notice.notice_id,
                    new_status,
                    [a.model_dump() for a in new_actions],
                )

        # Relocate any checked-in guest whose room became invalid after a booking.changed update
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)
        rooms_by_num = {r.room_number: r for r in snap.rooms}
        for b in snap.bookings:
            if (
                b.status == BookingStatus.CHECKED_IN
                and b.assigned_room is not None
                and b.assigned_room not in notice_blocked_rooms
                and not self.db.has_active_intent(
                    self.settings.run_id, ActionType.ASSIGN, f"move:{b.booking_id}"
                )
            ):
                cur_room = rooms_by_num.get(b.assigned_room)
                if cur_room:
                    # Temporarily treat cur_room as unoccupied to test static room suitability constraints
                    test_room = cur_room.model_copy(
                        update={"occupied": False, "dirty": False, "cleaner_active": False}
                    )
                    valid, reasons = is_room_valid_for_booking(test_room, b)
                    if not valid:
                        decs = allocate_arrivals(
                            [b],
                            snap.rooms,
                            future_bookings=snap.bookings,
                            notice_blocked_rooms=notice_blocked_rooms,
                        )
                        if decs:
                            dec = decs[0]
                            intent_id = self.db.record_action_intent(
                                run_id=self.settings.run_id,
                                action_type=ActionType.ASSIGN,
                                source=ActionSource.AUTO,
                                priority=4,
                                target_key=f"move:{b.booking_id}",
                                payload={"booking_id": b.booking_id, "room": dec.room_number},
                                reason=f"Booking change invalidated room {b.assigned_room} ({'; '.join(reasons)}): {dec.reason}",
                                hotel_time=hotel_time,
                            )
                            intent = next(
                                i
                                for i in self.db.get_dashboard_snapshot(self.settings.run_id).action_history
                                if i.intent_id == intent_id
                            )
                            self.dispatcher.dispatch_intent(intent)

        # 3. Simultaneous waiting arrivals
        _process_waiting_arrivals(only_imminent=False)

        # 4. Pending repairs (1 repair person, independent of reply queue)
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)
        active_repairs = sum(1 for r in snap.rooms if r.repair_active)
        if active_repairs < REPAIR_TECH_COUNT:
            pending_repairs = [
                r
                for r in snap.repairs
                if r.status == "pending"
                and not self.db.has_active_intent(
                    self.settings.run_id, ActionType.REPAIR, f"repair:{r.room_number}"
                )
            ]
            if pending_repairs:
                rep = pending_repairs[0]
                intent_id = self.db.record_action_intent(
                    run_id=self.settings.run_id,
                    action_type=ActionType.REPAIR,
                    source=ActionSource.AUTO,
                    priority=10,
                    target_key=f"repair:{rep.room_number}",
                    payload={"room": rep.room_number},
                    reason=f"Dispatch repair for {rep.fault_key} in room {rep.room_number} (deadline {rep.deadline_at}).",
                    hotel_time=hotel_time,
                )
                intent = next(
                    i
                    for i in self.db.get_dashboard_snapshot(self.settings.run_id).action_history
                    if i.intent_id == intent_id
                )
                self.dispatcher.dispatch_intent(intent)

        # 5. Normal guest replies
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)
        for msg in snap.messages:
            if msg.replied:
                continue
            if self.db.has_active_intent(self.settings.run_id, ActionType.REPLY, f"reply:{msg.message_id}"):
                continue
            cls = classify_message(msg.text)
            repair_confirmed = bool(
                msg.room_number
                and any(
                    r.room_number == msg.room_number and r.status in ("dispatched", "in_progress")
                    for r in snap.repairs
                )
            )
            reply_text = compose_reply_text(
                cls,
                guest_name=msg.guest_name,
                room_number=msg.room_number,
                repair_confirmed=repair_confirmed,
            )
            intent_id = self.db.record_action_intent(
                run_id=self.settings.run_id,
                action_type=ActionType.REPLY,
                source=ActionSource.AUTO,
                priority=15,
                target_key=f"reply:{msg.message_id}",
                payload={
                    "message_id": msg.message_id,
                    "text": reply_text,
                    "topics": cls.topics,
                    "escalate": cls.escalate,
                },
                reason=f"Reply to guest message ({', '.join(cls.topics)}).",
                hotel_time=hotel_time,
            )
            intent = next(
                i
                for i in self.db.get_dashboard_snapshot(self.settings.run_id).action_history
                if i.intent_id == intent_id
            )
            self.dispatcher.dispatch_intent(intent)

        # 6. Housekeeping (2 cleaners)
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)
        active_cleaners = sum(1 for r in snap.rooms if r.cleaner_active)
        pending_clean_rooms = {
            int(a.payload["room"])
            for a in snap.action_history
            if a.action_type == ActionType.CLEAN
            and a.status in (ActionStatus.PENDING, ActionStatus.IN_FLIGHT)
        }
        available_cleaners = CLEANER_COUNT - active_cleaners - len(pending_clean_rooms)
        priority_clean_rooms: set[int] = set()
        notice_clean_deadlines: dict[int, float] = {}
        for n in snap.notices:
            if "clean" in n.original_text.lower():
                priority_clean_rooms.update(n.affected_rooms)
                if n.deadline_at and hotel_time:
                    mins_left = hotel_minutes_between(hotel_time, n.deadline_at)
                    for rn in n.affected_rooms:
                        if rn not in notice_clean_deadlines or mins_left < notice_clean_deadlines[rn]:
                            notice_clean_deadlines[rn] = mins_left

        if available_cleaners > 0:
            clean_decisions = select_cleaning_dispatches(
                hotel_time=hotel_time,
                rooms=snap.rooms,
                cleaning_jobs=snap.cleaning_jobs,
                waiting_arrivals=[b for b in snap.bookings if b.status == BookingStatus.WAITING],
                expected_arrivals=[b for b in snap.bookings if b.status == BookingStatus.EXPECTED],
                available_cleaners=available_cleaners,
                pending_clean_rooms=pending_clean_rooms,
                notice_blocked_rooms=notice_blocked_rooms,
                priority_clean_rooms=priority_clean_rooms,
                notice_clean_deadlines=notice_clean_deadlines,
            )
            for cd in clean_decisions:
                intent_id = self.db.record_action_intent(
                    run_id=self.settings.run_id,
                    action_type=ActionType.CLEAN,
                    source=ActionSource.AUTO,
                    priority=20,
                    target_key=f"clean:{cd.room_number}",
                    payload={"room": cd.room_number},
                    reason=cd.reason,
                    hotel_time=hotel_time,
                )
                intent = next(
                    i
                    for i in self.db.get_dashboard_snapshot(self.settings.run_id).action_history
                    if i.intent_id == intent_id
                )
                self.dispatcher.dispatch_intent(intent)

    def _verify_unknown_booking_seated(
        self, booking_id: str, assigned_room: int, hotel_time: str
    ) -> None:
        """
        If an arrival had no /bookings metadata ('Guest') and Azzurro refused to check them into
        the guessed room (leaving occupied_by != booking_id), escalate guessed room requirements
        (larger type / floor 1) so the guest gets a suitable room on the next pass.
        """
        try:
            rooms_resp = self.upstream.get_rooms()
        except Exception:
            return
        rooms_list = (
            rooms_resp.get("rooms", []) if isinstance(rooms_resp, dict) else rooms_resp
        ) or []
        if not isinstance(rooms_list, list):
            return
        self.db.merge_rooms_snapshot(self.settings.run_id, rooms_list, hotel_time)
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)
        room_obj = next((r for r in snap.rooms if r.room_number == assigned_room), None)
        if not room_obj:
            return
        if room_obj.occupant_booking_id == booking_id:
            return  # Successfully seated!

        tried = self._unknown_assign_attempts.setdefault(booking_id, set())
        tried.add((room_obj.room_type.value, room_obj.floor))
        self._unknown_tried_rooms.setdefault(booking_id, set()).add(assigned_room)

        # Escalate constraints cleanly across (double -> floor1 single -> floor1 double -> family -> floor1 family)
        tried_double_2plus = any(ROOM_TYPE_RANK[RoomType(rt)] >= 2 and fl != 1 for rt, fl in tried)
        tried_floor1_single = any(rt == RoomType.SINGLE.value and fl == 1 for rt, fl in tried)
        tried_floor1_double = any(rt == RoomType.DOUBLE.value and fl == 1 for rt, fl in tried)
        tried_family_2plus = any(rt == RoomType.FAMILY.value and fl != 1 for rt, fl in tried)
        if not tried_double_2plus and not tried_floor1_single:
            next_type, need_step_free = RoomType.DOUBLE.value, False
        elif not tried_floor1_single:
            next_type, need_step_free = RoomType.SINGLE.value, True
        elif not tried_floor1_double:
            next_type, need_step_free = RoomType.DOUBLE.value, True
        elif not tried_family_2plus:
            next_type, need_step_free = RoomType.FAMILY.value, False
        else:
            next_type, need_step_free = RoomType.FAMILY.value, True
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE bookings SET
                    status = 'waiting',
                    assigned_room = NULL,
                    room_type = ?,
                    step_free = ?
                WHERE run_id = ? AND booking_id = ?
                """,
                (next_type, 1 if need_step_free else 0, self.settings.run_id, booking_id),
            )

    def run_forever(self, poll_interval_sec: float = 0.5) -> None:
        self.arm()

        def _handle_signal(signum: int, frame: object) -> None:
            self.stop()

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

        try:
            while not self._stop_requested:
                self.step_once()
                time.sleep(poll_interval_sec)
        finally:
            self.db.release_worker_lock(self.settings.run_id, self.worker_id)


def main() -> None:
    cfg = Settings.from_env()
    worker = HotelWorker(cfg)
    worker.run_forever()


if __name__ == "__main__":
    main()
