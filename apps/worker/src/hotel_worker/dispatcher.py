from __future__ import annotations

from typing import Optional

from hotel_core.allocator import is_room_valid_for_booking
from hotel_core.clock import hotel_minutes_between
from hotel_core.db import HotelDatabase
from hotel_core.models import (
    ActionIntent,
    ActionStatus,
    ActionType,
    BookingStatus,
)
from hotel_core.upstream import UpstreamClient, UpstreamError


class Dispatcher:
    """
    Single unified dispatcher for both automatic and manual upstream actions.
    Enforces pre-dispatch safety checks, records intent before POST,
    and reconciles uncertain writes against observable upstream state.
    """

    def __init__(self, db: HotelDatabase, upstream: UpstreamClient, run_id: str) -> None:
        self.db = db
        self.upstream = upstream
        self.run_id = run_id

    def _pre_dispatch_check(self, intent: ActionIntent) -> tuple[bool, str]:
        snap = self.db.get_dashboard_snapshot(self.run_id)
        if snap.day_ended:
            return False, "The hotel day has ended."
        rooms_by_num = {r.room_number: r for r in snap.rooms}
        bookings_by_id = {b.booking_id: b for b in snap.bookings}

        if intent.action_type == ActionType.ASSIGN:
            bid = str(intent.payload.get("booking_id", ""))
            rn = int(intent.payload.get("room", 0))
            booking = bookings_by_id.get(bid)
            room = rooms_by_num.get(rn)
            if not booking:
                return False, f"Booking {bid} no longer exists."
            if booking.status in (
                BookingStatus.CANCELLED,
                BookingStatus.CHECKED_OUT,
                BookingStatus.WALKED,
                BookingStatus.NO_SHOW,
            ):
                return False, f"Booking {bid} is in terminal status {booking.status.value}."
            if not room:
                return False, f"Room {rn} does not exist."
            if not room.last_observed_at:
                return False, "Room availability has not been observed."
            if booking.status == BookingStatus.WAITING and booking.arrival_deadline:
                now = snap.hotel_time or intent.created_at_hotel
                if now and hotel_minutes_between(now, booking.arrival_deadline) <= 0:
                    return False, "Arrival window expired."
            if booking.status == BookingStatus.CHECKED_IN and not intent.target_key.startswith("move:"):
                return False, "A staying guest requires an explicit move."
            valid, reasons = is_room_valid_for_booking(room, booking)
            if not valid:
                return False, f"Room {rn} failed pre-dispatch check: {', '.join(reasons)}."
            return True, "ok"

        if intent.action_type == ActionType.CLEAN:
            rn = int(intent.payload.get("room", 0))
            room = rooms_by_num.get(rn)
            if not room:
                return False, f"Room {rn} does not exist."
            if room.occupied:
                return False, f"Refused to clean occupied room {rn}."
            if room.cleaner_active:
                return False, f"Room {rn} already has an active cleaner."
            if room.restriction_reason:
                snap = self.db.get_dashboard_snapshot(self.run_id)
                notice_allows_clean = any(
                    "clean" in n.original_text.lower() and rn in n.affected_rooms
                    for n in snap.notices
                )
                if not notice_allows_clean:
                    return False, f"Room {rn} is restricted: {room.restriction_reason}."
            # Refresh live upstream room state before dispatching a cleaner to prevent disturbing occupied guests.
            try:
                rooms_resp = self.upstream.get_rooms()
                rooms_payload = (
                    rooms_resp.get("rooms", rooms_resp)
                    if isinstance(rooms_resp, dict)
                    else rooms_resp
                )
                if not isinstance(rooms_payload, list):
                    return False, "Room refresh unavailable."
                observed = next(
                    (row for row in rooms_payload if int(row.get("room") or row.get("room_number") or 0) == rn),
                    None,
                )
                if not observed or not ({"occupied_by", "occupied"} & observed.keys()):
                    return False, "Occupancy unknown."
                if not ({"cleaner_inside", "cleaner_active"} & observed.keys()):
                    return False, "Cleaner status unknown."
                ht = rooms_resp.get("hotel_time") if isinstance(rooms_resp, dict) else None
                self.db.merge_rooms_snapshot(self.run_id, rooms_payload, ht or intent.created_at_hotel or "")
                current = self.db.get_dashboard_snapshot(self.run_id)
                live_room = next(r for r in current.rooms if r.room_number == rn)
                if live_room.occupied or live_room.cleaner_active or not live_room.dirty:
                    return False, "Room is occupied, already being cleaned or clean."
                if sum(r.cleaner_active for r in current.rooms) >= 2:
                    return False, "Both cleaners are busy."
            except (UpstreamError, TypeError, ValueError, AttributeError):
                return False, "Could not verify the room. Recheck before cleaning."
            return True, "ok"

        if intent.action_type == ActionType.REPAIR:
            rn = int(intent.payload.get("room", 0))
            room = rooms_by_num.get(rn)
            if not room:
                return False, f"Room {rn} does not exist."
            if any(
                action.action_type == ActionType.REPAIR
                for action in self.db.get_uncertain_intents(self.run_id)
            ):
                return False, "Previous repair dispatch is unconfirmed."
            if any(r.repair_active for r in snap.rooms) or any(
                job.status in ("dispatched", "in_progress") for job in snap.repairs
            ):
                return False, "Technician is busy."
            return True, "ok"

        if intent.action_type == ActionType.REPLY:
            mid = str(intent.payload.get("message_id", ""))
            msg = next((m for m in snap.messages if m.message_id == mid), None)
            if msg is None:
                return False, "Unknown message."
            if msg.replied:
                return False, f"Message {mid} already replied."
            topics = set(intent.payload["topics"])
            if not set(msg.topics).issubset(topics):
                return False, "Missing required message topics."
            if bool(topics & {"refund", "safety"}) != intent.payload["escalate"]:
                return False, "Escalation does not match topics."
            return True, "ok"

        return False, f"Unknown action type {intent.action_type}"

    def dispatch_intent(self, intent: ActionIntent) -> ActionStatus:
        ok, check_msg = self._pre_dispatch_check(intent)
        if not ok:
            self.db.update_action_intent(
                intent.intent_id,
                status=ActionStatus.REJECTED,
                uncertainty_detail=check_msg,
            )
            self.db.add_decision(
                run_id=self.run_id,
                hotel_time=intent.created_at_hotel,
                category=intent.action_type.value,
                trigger=intent.source.value,
                summary=f"Pre-dispatch blocked {intent.action_type.value} ({intent.target_key})",
                reason=check_msg,
                intent_id=intent.intent_id,
            )
            return ActionStatus.REJECTED

        # Record IN_FLIGHT before sending POST
        self.db.update_action_intent(
            intent.intent_id,
            status=ActionStatus.IN_FLIGHT,
            increment_attempt=True,
        )

        try:
            resp: dict = {}
            if intent.action_type == ActionType.ASSIGN:
                resp = self.upstream.post_assign(
                    str(intent.payload["booking_id"]),
                    int(intent.payload["room"]),
                )
            elif intent.action_type == ActionType.CLEAN:
                resp = self.upstream.post_clean(int(intent.payload["room"]))
            elif intent.action_type == ActionType.REPAIR:
                resp = self.upstream.post_repair(int(intent.payload["room"]))
            elif intent.action_type == ActionType.REPLY:
                resp = self.upstream.post_reply(
                    str(intent.payload["message_id"]),
                    str(intent.payload["text"]),
                    list(intent.payload["topics"]),
                    bool(intent.payload["escalate"]),
                )

            hotel_time = resp.get("hotel_time") or intent.created_at_hotel
            # Persist the effect first. A crash here leaves an in-flight intent
            # for reconciliation instead of a confirmed but unrecorded reply.
            self._apply_confirmed_side_effects(intent, hotel_time)
            self.db.update_action_intent(
                intent.intent_id,
                status=ActionStatus.CONFIRMED,
                http_status=200,
            )
            self.db.add_decision(
                run_id=self.run_id,
                hotel_time=hotel_time,
                category=intent.action_type.value,
                trigger=intent.source.value,
                summary=f"Confirmed {intent.action_type.value} ({intent.target_key})",
                reason=intent.reason,
                details=intent.payload,
                intent_id=intent.intent_id,
            )
            return ActionStatus.CONFIRMED

        except UpstreamError as exc:
            if exc.uncertain_write:
                detail = (
                    f"{exc}. Write may have been accepted upstream; reconciliation required."
                )
                self.db.update_action_intent(
                    intent.intent_id,
                    status=ActionStatus.UNCERTAIN,
                    http_status=exc.status_code,
                    uncertainty_detail=detail,
                )
                self.db.add_decision(
                    run_id=self.run_id,
                    hotel_time=intent.created_at_hotel,
                    category=intent.action_type.value,
                    trigger=intent.source.value,
                    summary=f"Uncertain {intent.action_type.value} ({intent.target_key})",
                    reason=detail,
                    details=intent.payload,
                    intent_id=intent.intent_id,
                )
                return ActionStatus.UNCERTAIN

            if exc.status_code == 404 and intent.action_type == ActionType.REPLY:
                self.db.mark_missing_message(self.run_id, str(intent.payload["message_id"]))
            if exc.status_code == 410:
                self.db.update_run_status(self.run_id, day_ended=True)
            if exc.status_code == 409 and intent.action_type == ActionType.CLEAN:
                self._reconcile_clean_conflict(intent, str(exc))

            self.db.update_action_intent(
                intent.intent_id,
                status=ActionStatus.REJECTED,
                http_status=exc.status_code,
                uncertainty_detail=str(exc),
            )
            self.db.add_decision(
                run_id=self.run_id,
                hotel_time=intent.created_at_hotel,
                category=intent.action_type.value,
                trigger=intent.source.value,
                summary=f"Rejected {intent.action_type.value} ({intent.target_key})",
                reason=str(exc),
                details=intent.payload,
                intent_id=intent.intent_id,
            )
            return ActionStatus.REJECTED

    def _reconcile_clean_conflict(self, intent: ActionIntent, detail: str) -> None:
        """Refresh room state after a 409 on POST /clean so the worker does not tight-loop."""
        rn = int(intent.payload.get("room", 0))
        ht = intent.created_at_hotel or ""
        lowered = detail.lower()
        try:
            rooms_resp = self.upstream.get_rooms()
            rooms_payload = (
                rooms_resp.get("rooms", rooms_resp)
                if isinstance(rooms_resp, dict)
                else rooms_resp
            )
            if isinstance(rooms_payload, list):
                self.db.merge_rooms_snapshot(self.run_id, rooms_payload, ht)
                return
        except Exception:
            pass

        # Fallback: apply minimal conservative state update for the conflicting room.
        if rn <= 0:
            return
        if "already active" in lowered:
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE rooms SET cleaner_active = 1, last_observed_at = ? WHERE run_id = ? AND room_number = ?",
                    (ht, self.run_id, rn),
                )
            snap = self.db.get_dashboard_snapshot(self.run_id)
            for job in snap.cleaning_jobs:
                if job.room_number == rn and job.status == "pending":
                    self.db.mark_cleaning_dispatched(self.run_id, job.job_id, ht)
        elif "occupied" in lowered:
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE rooms SET occupied = 1, last_observed_at = ? WHERE run_id = ? AND room_number = ?",
                    (ht, self.run_id, rn),
                )

    def _apply_confirmed_side_effects(
        self, intent: ActionIntent, hotel_time: Optional[str]
    ) -> None:
        ht = hotel_time or ""
        if intent.action_type == ActionType.ASSIGN:
            bid = str(intent.payload["booking_id"])
            rn = int(intent.payload["room"])
            with self.db.transaction() as conn:
                # If guest was previously in another room (a move), vacate old room and mark dirty
                old_rooms = conn.execute(
                    "SELECT room_number FROM rooms WHERE run_id = ? AND occupant_booking_id = ? AND room_number != ?",
                    (self.run_id, bid, rn),
                ).fetchall()
                for row in old_rooms:
                    conn.execute(
                        "UPDATE rooms SET occupied = 0, dirty = 1, occupant_booking_id = NULL WHERE run_id = ? AND room_number = ?",
                        (self.run_id, row["room_number"]),
                    )
                conn.execute(
                    "UPDATE bookings SET assigned_room = ?, status = 'checked_in' WHERE run_id = ? AND booking_id = ?",
                    (rn, self.run_id, bid),
                )
                conn.execute(
                    "UPDATE rooms SET occupied = 1, occupant_booking_id = ? WHERE run_id = ? AND room_number = ?",
                    (bid, self.run_id, rn),
                )
        elif intent.action_type == ActionType.REPLY:
            self.db.mark_message_replied(
                self.run_id,
                str(intent.payload["message_id"]),
                str(intent.payload["text"]),
                "confirmed",
            )
        elif intent.action_type == ActionType.CLEAN:
            rn = int(intent.payload["room"])
            snap = self.db.get_dashboard_snapshot(self.run_id)
            for job in snap.cleaning_jobs:
                if job.room_number == rn and job.status == "pending":
                    self.db.mark_cleaning_dispatched(self.run_id, job.job_id, ht)
        elif intent.action_type == ActionType.REPAIR:
            rn = int(intent.payload["room"])
            snap = self.db.get_dashboard_snapshot(self.run_id)
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE rooms SET repair_active = 1 WHERE run_id = ? AND room_number = ?",
                    (self.run_id, rn),
                )
            for rep in snap.repairs:
                if rep.room_number == rn and rep.status == "pending":
                    self.db.mark_repair_dispatched(self.run_id, rep.repair_id, ht)

    def reconcile_uncertain_intents(self) -> None:
        """
        Reconcile any IN_FLIGHT or UNCERTAIN intents against observable upstream state.
        Replies have no documented read-back and remain surfaced as UNCERTAIN.
        """
        uncertain = self.db.get_uncertain_intents(self.run_id)
        if not uncertain:
            return

        snap = self.db.get_dashboard_snapshot(self.run_id)
        rooms_by_num = {r.room_number: r for r in snap.rooms}
        bookings_by_id = {b.booking_id: b for b in snap.bookings}

        for intent in uncertain:
            if intent.action_type == ActionType.ASSIGN:
                bid = str(intent.payload.get("booking_id", ""))
                rn = int(intent.payload.get("room", 0))
                b = bookings_by_id.get(bid)
                r = rooms_by_num.get(rn)
                if (b and b.assigned_room == rn) or (r and r.occupant_booking_id == bid):
                    self.db.update_action_intent(
                        intent.intent_id,
                        status=ActionStatus.CONFIRMED,
                        uncertainty_detail="Reconciled as confirmed from observed room/booking state.",
                    )
                    self._apply_confirmed_side_effects(intent, None)
                elif intent.status == ActionStatus.IN_FLIGHT:
                    # Worker crashed mid-flight and upstream has no record of assignment
                    self.db.update_action_intent(
                        intent.intent_id,
                        status=ActionStatus.UNCERTAIN,
                        uncertainty_detail="Worker restarted while POST /assign was in flight; not observed upstream.",
                    )
                else:
                    # Verify against live rooms before marking UNCERTAIN assign as failed so waiting guest can retry
                    try:
                        rooms_resp = self.upstream.get_rooms()
                        rooms_payload = (
                            rooms_resp.get("rooms", rooms_resp)
                            if isinstance(rooms_resp, dict)
                            else rooms_resp
                        )
                        if isinstance(rooms_payload, list):
                            self.db.merge_rooms_snapshot(
                                self.run_id,
                                rooms_payload,
                                str(rooms_resp.get("hotel_time") or "") if isinstance(rooms_resp, dict) else "",
                            )
                            fresh_snap = self.db.get_dashboard_snapshot(self.run_id)
                            fresh_r = next((x for x in fresh_snap.rooms if x.room_number == rn), None)
                            if fresh_r and fresh_r.occupant_booking_id == bid:
                                self.db.update_action_intent(
                                    intent.intent_id,
                                    status=ActionStatus.CONFIRMED,
                                    uncertainty_detail="Reconciled as confirmed from live room state.",
                                )
                                self._apply_confirmed_side_effects(intent, None)
                            else:
                                self.db.update_action_intent(
                                    intent.intent_id,
                                    status=ActionStatus.REJECTED,
                                    uncertainty_detail="Reconciled from live room state: assignment did not land upstream; retrying.",
                                )
                    except Exception:
                        pass

            elif intent.action_type == ActionType.CLEAN:
                rn = int(intent.payload.get("room", 0))
                r = rooms_by_num.get(rn)
                if r and (r.cleaner_active or not r.dirty):
                    self.db.update_action_intent(
                        intent.intent_id,
                        status=ActionStatus.CONFIRMED,
                        uncertainty_detail="Reconciled as confirmed from observed cleaner/room state.",
                    )
                elif intent.status == ActionStatus.IN_FLIGHT:
                    self.db.update_action_intent(
                        intent.intent_id,
                        status=ActionStatus.UNCERTAIN,
                        uncertainty_detail="Worker restarted while POST /clean was in flight; cleaner not observed.",
                    )

            elif intent.action_type == ActionType.REPAIR:
                rn = int(intent.payload.get("room", 0))
                r = rooms_by_num.get(rn)
                if r and r.repair_active:
                    self.db.update_action_intent(
                        intent.intent_id,
                        status=ActionStatus.CONFIRMED,
                        uncertainty_detail="Reconciled as confirmed from observed repair_active state.",
                    )
                elif intent.status == ActionStatus.IN_FLIGHT:
                    self.db.update_action_intent(
                        intent.intent_id,
                        status=ActionStatus.UNCERTAIN,
                        uncertainty_detail="Worker restarted while POST /repair was in flight; repair_active not observed.",
                    )

            elif intent.action_type == ActionType.REPLY:
                if intent.status == ActionStatus.IN_FLIGHT:
                    self.db.update_action_intent(
                        intent.intent_id,
                        status=ActionStatus.UNCERTAIN,
                        uncertainty_detail="Reply has no upstream read-back; outcome uncertain after interrupted write.",
                    )
