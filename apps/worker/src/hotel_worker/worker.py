from __future__ import annotations

import os
import signal
import time
import uuid
from typing import Optional

from hotel_core.allocator import allocate_arrivals, is_room_valid_for_booking
from hotel_core.clock import CLEANER_COUNT, REPAIR_TECH_COUNT, format_hotel_hhmm, hotel_minutes_between
from hotel_core.config import Settings
from hotel_core.db import HotelDatabase
from hotel_core.housekeeping import select_cleaning_dispatches
from hotel_core.messages import classify_message, compose_reply_text
from hotel_core.notices import extract_notice_release_at
from hotel_core.models import (
    ALL_ROOMS,
    ActionSource,
    ActionStatus,
    ActionType,
    BookingStatus,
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
        self._last_exclusion_reset = time.monotonic()
        self._unknown_tried_rooms: dict[str, set[int]] = {}
        self._missing_placements: dict[str, int] = {}
        self._verify_placements = False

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
        self.db.recover_unsent_actions(self.settings.run_id)

    def stop(self) -> None:
        self._stop_requested = True
        self.db.release_worker_lock(self.settings.run_id, self.worker_id)

    def _current_lifecycle(self) -> WorkerLifecycle:
        return self.db.worker_lifecycle(self.settings.run_id, self.worker_id)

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

    def _observe_status(self, status: dict) -> tuple[str, bool]:
        hotel_time = str(status.get("hotel_time") or "")
        ended = bool(
            status.get("day_ended") or status.get("finished")
            or (hotel_time and format_hotel_hhmm(hotel_time) >= "22:00")
        )
        started = bool(status.get("day_started", True))
        if not started and not ended:
            # A pre-start placeholder must not overwrite yesterday's high-water mark.
            return hotel_time, False
        rotated = self.db.update_run_status(
            self.settings.run_id,
            hotel_time=hotel_time or None,
            day_started=started,
            day_ended=ended,
            official_score=status.get("score") or status.get("official_score"),
            check_new_day=True,
        )
        if rotated:
            self._bootstrapped = False
            self._last_bookings_hotel_time = None
            self._last_rooms_poll_mono = 0.0
            self._unknown_tried_rooms.clear()
            self._missing_placements.clear()
            self._verify_placements = False
        return hotel_time, started and not ended

    def _check_placements(self, rooms: list[dict], hotel_time: str) -> None:
        """Require two complete room reports before retrying an absent guest."""
        observed = set()
        occupants = {}
        for row in rooms:
            rn = int(row.get("room") or row.get("room_number") or 0)
            bid = row.get("occupied_by") or row.get("occupant_booking_id") or row.get("booking_id")
            if bid:
                occupants[str(bid)] = rn
            elif row.get("occupied") or ("occupied_by" not in row and "occupied" not in row):
                return
            observed.add(rn)
        if observed != set(ALL_ROOMS):
            return

        missing = {}
        with self.db.transaction() as conn:
            run = self.settings.run_id
            # Use the actual occupant when an hourly report still lists a previous room.
            conn.executemany(
                """UPDATE bookings SET status = 'checked_in', assigned_room = ?
                   WHERE run_id = ? AND booking_id = ? AND status IN ('waiting','checked_in','expected')
                   AND (assigned_room IS NOT ? OR status != 'checked_in')""",
                [(rn, run, bid, rn) for bid, rn in occupants.items()],
            )
            rows = conn.execute(
                """SELECT booking_id, assigned_room, arrival_deadline FROM bookings
                   WHERE run_id = ? AND status IN ('waiting','checked_in')
                   AND assigned_room IS NOT NULL AND arrival_deadline IS NOT NULL""",
                (run,),
            ).fetchall()
            for bid, rn, deadline in rows:
                if bid in occupants or hotel_minutes_between(hotel_time, deadline) <= 0:
                    continue
                if self._missing_placements.get(bid) != rn:
                    missing[bid] = rn
                    continue
                conn.execute(
                    """UPDATE bookings SET status = 'waiting', assigned_room = NULL
                       WHERE run_id = ? AND booking_id = ?""",
                    (run, bid),
                )
                self._unknown_tried_rooms.setdefault(bid, set()).add(rn)
                self._last_exclusion_reset = time.monotonic()
        self._missing_placements = missing
        self._verify_placements = bool(missing)

    def _poll_upstream(self) -> Optional[str]:
        """Poll status, drain event pages, refresh rooms, and hourly bookings."""
        hotel_time, active = self._observe_status(self.upstream.get_status())
        if not active:
            return None

        rooms_list = None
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
        cursor = self.db.get_run_cursor(self.settings.run_id) or "0"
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
        if self._bootstrapped and (
            total_new_events > 0 or self._verify_placements or now_mono - self._last_rooms_poll_mono >= 4.0
        ):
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

        if rooms_list is not None:
            self._check_placements(rooms_list, hotel_time)
        self._bootstrapped = True
        return hotel_time or None

    def step_once(self) -> None:
        """Execute one worker cycle: manual commands, poll, reconcile, and autonomous policy."""
        lifecycle = self._current_lifecycle()

        if lifecycle == WorkerLifecycle.STOPPED:
            self._stop_requested = True
            return
        if lifecycle != WorkerLifecycle.RUNNING:
            # In ARMED state, do a lightweight status check at most every 2s to stay connected
            if time.monotonic() - self._last_poll_mono >= 2.0:
                self._last_poll_mono = time.monotonic()
                try:
                    st = self.upstream.get_status()
                    ht, _ = self._observe_status(st)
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
            if hotel_time:
                self.dispatcher.reconcile_uncertain_intents()
            self.db.update_worker_heartbeat(
                self.settings.run_id,
                self.worker_id,
                lifecycle=WorkerLifecycle.RUNNING,
                upstream_connected=True,
                last_poll_at=hotel_time,
            )
        except UpstreamError as exc:
            if exc.status_code == 410:
                self.db.update_run_status(self.settings.run_id, day_ended=True)
            self.db.update_worker_heartbeat(
                self.settings.run_id,
                self.worker_id,
                lifecycle=WorkerLifecycle.RUNNING,
                upstream_connected=False,
                last_error=str(exc),
            )
            return

        snap = self.db.get_dashboard_snapshot(self.settings.run_id)
        if not hotel_time or snap.day_ended or not snap.day_started or snap.worker.lifecycle != WorkerLifecycle.RUNNING:
            return
        for intent in self.db.get_pending_manual_intents(self.settings.run_id):
            self.dispatcher.dispatch_intent(intent)

        self._run_autonomous_policy(snap.hotel_time or hotel_time or "")

    def _run_autonomous_policy(self, hotel_time: str) -> None:
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)

        if time.monotonic() - self._last_exclusion_reset >= 3:
            self._unknown_tried_rooms.clear()
            self._last_exclusion_reset = time.monotonic()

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
            r.room_number for r in snap.rooms
            if r.restriction_reason is not None or not r.last_observed_at
        }
        for n in snap.notices:
            release_at = extract_notice_release_at(n.original_text, n.deadline_at)
            if release_at and hotel_time and hotel_minutes_between(release_at, hotel_time) >= 0:
                continue
            notice_blocked_rooms.update(n.affected_rooms)

        for pending in self.db.get_uncertain_intents(self.settings.run_id):
            if pending.action_type == ActionType.ASSIGN:
                notice_blocked_rooms.add(int(pending.payload["room"]))

        # 1. Urgent safety replies first (never delayed by repair queue)
        for msg in snap.messages:
            if msg.replied or msg.reply_status == "not_found":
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
            intent = self.db.get_action_intent(self.settings.run_id, intent_id)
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
                and (not b.arrival_deadline or hotel_minutes_between(hotel_time, b.arrival_deadline) > 0)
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
                decisions = allocate_arrivals(
                    waiting, cur_snap.rooms,
                    future_bookings=cur_snap.bookings,
                    notice_blocked_rooms=notice_blocked_rooms,
                    excluded_by_booking=self._unknown_tried_rooms,
                )
                deadlines = {b.booking_id: b.arrival_deadline or "9999" for b in waiting}
                for dec in sorted(decisions, key=lambda decision: deadlines[decision.booking_id]):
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
                    intent = self.db.get_action_intent(self.settings.run_id, intent_id)
                    result = self.dispatcher.dispatch_intent(intent)
                    if result == ActionStatus.REJECTED:
                        self._unknown_tried_rooms.setdefault(dec.booking_id, set()).add(dec.room_number)
                    elif result == ActionStatus.CONFIRMED:
                        self._verify_placements = True

        # If a notice has ample headroom (>50m), seat urgent waiting arrivals (<20m left) first
        if min_notice_mins is not None and min_notice_mins > 50.0:
            _process_waiting_arrivals(only_imminent=True)
            snap = self.db.get_dashboard_snapshot(self.settings.run_id)

        # Plan each evacuation jointly using actual occupants. The hourly report
        # can list the wrong room or omit a newly checked-in guest entirely.
        for notice in snap.notices:
            end = extract_notice_release_at(notice.original_text, notice.deadline_at)
            if end and hotel_time and hotel_minutes_between(end, hotel_time) >= 0:
                continue
            if not notice.affected_rooms:
                continue
            affected = [r for r in snap.rooms if r.room_number in notice.affected_rooms]
            occupants = {
                r.occupant_booking_id for r in affected
                if r.last_observed_at and r.occupied and r.occupant_booking_id
            }
            if occupants:
                if occupants.difference(b.booking_id for b in snap.bookings):
                    self.db.fill_missing_occupants(self.settings.run_id)
                    snap = self.db.get_dashboard_snapshot(self.settings.run_id)
                moves = [
                    b for b in snap.bookings
                    if b.booking_id in occupants
                    and not self.db.has_active_intent(
                        self.settings.run_id, ActionType.ASSIGN, f"move:{b.booking_id}"
                    )
                ]
                decisions = allocate_arrivals(
                    moves, snap.rooms, future_bookings=snap.bookings,
                    notice_blocked_rooms=notice_blocked_rooms,
                    excluded_by_booking=self._unknown_tried_rooms,
                )
                for dec in decisions:
                    intent_id = self.db.record_action_intent(
                        run_id=self.settings.run_id,
                        action_type=ActionType.ASSIGN,
                        source=ActionSource.AUTO,
                        priority=3,
                        target_key=f"move:{dec.booking_id}",
                        payload={"booking_id": dec.booking_id, "room": dec.room_number},
                        reason=f"Notice {notice.notice_id}: {dec.reason}",
                        hotel_time=hotel_time,
                    )
                    intent = self.db.get_action_intent(self.settings.run_id, intent_id)
                    result = self.dispatcher.dispatch_intent(intent)
                    if result == ActionStatus.REJECTED:
                        self._unknown_tried_rooms.setdefault(dec.booking_id, set()).add(dec.room_number)
                    elif result == ActionStatus.UNCERTAIN:
                        notice_blocked_rooms.add(dec.room_number)
                self._verify_placements = True
                snap = self.db.get_dashboard_snapshot(self.settings.run_id)

            # Verify from a subsequent observation, never from optimistic POST effects.
            requires_clean = "clean" in notice.original_text.lower()
            ready = all(
                r.last_observed_at and not r.occupied and not r.cleaner_active
                and (not requires_clean or not r.dirty)
                for r in affected
            )
            actions = [
                a.model_copy(update={"completed": a.booking_id not in occupants})
                if a.action_kind == "move_guest" else a
                for a in notice.actions
            ]
            status = "acting"
            if notice.unresolved_detail:
                status = "needs_operator"
            elif ready and all(a.completed for a in actions):
                status = "verified"
            if status != notice.status or actions != notice.actions:
                self.db.update_notice_status(
                    self.settings.run_id, notice.notice_id, status,
                    [a.model_dump() for a in actions],
                )

        # Relocate any checked-in guest whose room became invalid after a booking.changed update
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)
        rooms_by_num = {r.room_number: r for r in snap.rooms}
        for b in snap.bookings:
            if (
                b.status == BookingStatus.CHECKED_IN
                and b.assigned_room is not None
                and b.assigned_room not in notice_blocked_rooms
                and rooms_by_num.get(b.assigned_room)
                and rooms_by_num[b.assigned_room].occupant_booking_id == b.booking_id
                and not self.db.has_active_intent(
                    self.settings.run_id, ActionType.ASSIGN, f"move:{b.booking_id}"
                )
            ):
                cur_room = rooms_by_num.get(b.assigned_room)
                if cur_room:
                    # Temporarily treat cur_room as unoccupied to test static room suitability constraints
                    test_room = cur_room.model_copy(
                        update={"occupied": False, "dirty": False, "cleaner_active": False,
                                "repair_active": False}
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
                            intent = self.db.get_action_intent(self.settings.run_id, intent_id)
                            self.dispatcher.dispatch_intent(intent)

        # 3. Simultaneous waiting arrivals
        _process_waiting_arrivals(only_imminent=False)

        # 4. Pending repairs (1 repair person, independent of reply queue)
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)
        active_repairs = len(
            {r.room_number for r in snap.rooms if r.repair_active}
            | {r.room_number for r in snap.repairs if r.status in ("dispatched", "in_progress")}
        )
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
                rep = min(pending_repairs, key=lambda job: job.deadline_at)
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
                intent = self.db.get_action_intent(self.settings.run_id, intent_id)
                self.dispatcher.dispatch_intent(intent)

        # Bound ordinary replies so a new emergency can be observed promptly.
        snap = self.db.get_dashboard_snapshot(self.settings.run_id)
        sent = 0
        for msg in sorted(snap.messages, key=lambda message: message.deadline_at):
            if sent >= 4:
                break
            if msg.replied or msg.reply_status == "not_found":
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
            intent = self.db.get_action_intent(self.settings.run_id, intent_id)
            self.dispatcher.dispatch_intent(intent)
            sent += 1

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
                intent = self.db.get_action_intent(self.settings.run_id, intent_id)
                self.dispatcher.dispatch_intent(intent)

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
