from __future__ import annotations

import re
from typing import Optional

from hotel_core.clock import add_hotel_minutes, format_hotel_hhmm, to_iso_utc
from hotel_core.models import (
    ALL_ROOMS,
    BookingState,
    BookingStatus,
    NoticeAction,
    NoticeState,
    RoomState,
)


def _extract_deadline_hhmm(text: str) -> Optional[str]:
    m = re.search(r"\b(?:by|before|at|from)\s+(\d{1,2}):(\d{2})\b", text, flags=re.IGNORECASE)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f"{hh:02d}:{mm:02d}"
    return None


def extract_notice_release_at(text: str, deadline_at: Optional[str]) -> Optional[str]:
    """Return HH:MM or ISO time when a timed notice restriction expires, or None if indefinite."""
    lower = text.lower()
    m_until = re.search(r"\b(?:until|to|till)\s+(\d{1,2}):(\d{2})\b", lower)
    if m_until:
        hh, mm = int(m_until.group(1)), int(m_until.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            hhmm = f"{hh:02d}:{mm:02d}"
            if deadline_at and "T" in deadline_at:
                return f"{deadline_at.split('T')[0]}T{hhmm}:00Z"
            return hhmm

    if not deadline_at:
        return None

    m_dur = re.search(
        r"\bfor\s+(one|two|three|four|\d+)\s+(hour|hours|hr|hrs|minute|minutes|min|mins)\b",
        lower,
    )
    if m_dur:
        word_map = {"one": 1, "two": 2, "three": 3, "four": 4}
        qty = word_map.get(m_dur.group(1), None)
        if qty is None:
            qty = int(m_dur.group(1))
        unit = m_dur.group(2)
        mins = qty * 60 if unit.startswith("h") else qty
        released_dt = add_hotel_minutes(deadline_at, mins)
        if "T" in deadline_at:
            return to_iso_utc(released_dt)
        return format_hotel_hhmm(released_dt)
    return None


def parse_notice(
    notice_id: str,
    text: str,
    received_at: str,
    rooms: list[RoomState],
    bookings: list[BookingState],
) -> NoticeState:
    """
    Parse a plain-English midday notice into affected floors/rooms, concrete actions,
    preconditions, completion conditions, and any ambiguous/unsupported details.
    """
    lower = text.lower()
    deadline_hhmm = _extract_deadline_hhmm(text)
    # Build deadline ISO if received_at has a date prefix
    deadline_at: Optional[str] = None
    if deadline_hhmm:
        if "T" in received_at:
            date_prefix = received_at.split("T")[0]
            deadline_at = f"{date_prefix}T{deadline_hhmm}:00Z"
        else:
            deadline_at = deadline_hhmm

    affected_floors: list[int] = []
    affected_rooms: list[int] = []
    actions: list[NoticeAction] = []
    unresolved: list[str] = []

    # Detect floor closures / evacuations ("floor 2", "2nd floor", "floors 2 and 3")
    floor_matches = re.findall(r"\bfloor\s*([1-4])\b|\b([1-4])(?:st|nd|rd|th)\s+floor\b", lower)
    for g1, g2 in floor_matches:
        fl = int(g1 or g2)
        if fl not in affected_floors:
            affected_floors.append(fl)
    for multi in re.findall(r"\bfloors\s+([1-4](?:\s*(?:,|and|&)\s*[1-4])+)", lower):
        for d in re.findall(r"[1-4]", multi):
            fl = int(d)
            if fl not in affected_floors:
                affected_floors.append(fl)

    # Detect specific room ranges (e.g., "201-205" or "201 to 205") and single room numbers (101-405)
    for r_start, r_end in re.findall(r"\b([1-4]0[1-5])\s*(?:-|to|through)\s*([1-4]0[1-5])\b", lower):
        s_num, e_num = int(r_start), int(r_end)
        for rn in range(min(s_num, e_num), max(s_num, e_num) + 1):
            if rn in ALL_ROOMS and rn not in affected_rooms:
                affected_rooms.append(rn)
    for m in re.findall(r"\b([1-4]0[1-5])\b", lower):
        rn = int(m)
        if rn not in affected_rooms:
            affected_rooms.append(rn)

    is_closure_or_evac = bool(
        re.search(
            r"\b(close|closed|closure|shut|evacuate|vacate|empty|stay that way|inspector|inspection|out of service|out of order|off-limits|unusable|uninhabitable|unavailable|maintenance|water shutoff|power out|fumigat)\b",
            lower,
        )
    )
    is_move_requested = bool(
        re.search(r"\b(move|moved|relocate|vacate|evacuate|transfer|clear|cleared)\b", lower)
    )

    rooms_by_num = {r.room_number: r for r in rooms}
    bookings_by_id = {b.booking_id: b for b in bookings}

    if affected_floors and is_closure_or_evac:
        for fl in affected_floors:
            actions.append(
                NoticeAction(
                    action_kind="close_floor",
                    description=f"Restrict floor {fl} from new assignments and cleaning",
                    floor=fl,
                    completed=True,
                )
            )
            for rn in ALL_ROOMS:
                if rn // 100 == fl and rn not in affected_rooms:
                    affected_rooms.append(rn)

    exceptions = set()
    for group in re.findall(
        r"\b(?:except(?: for)?|excluding)\s+(?:rooms?\s+)?([1-4]0[1-5](?:\s*(?:,|and|&)\s*[1-4]0[1-5])*)",
        lower,
    ):
        exceptions.update(int(n) for n in re.findall(r"[1-4]0[1-5]", group))
    affected_rooms = [rn for rn in affected_rooms if rn not in exceptions]
    if not (is_closure_or_evac or is_move_requested):
        affected_rooms = []

    if affected_rooms and is_closure_or_evac:
        for rn in sorted(affected_rooms):
            if rn // 100 not in affected_floors:
                actions.append(
                    NoticeAction(
                        action_kind="restrict_room",
                        description=f"Restrict room {rn} from new assignments",
                        room_number=rn,
                        completed=True,
                    )
                )

    # Schedule moves for any occupied or assigned guests in affected rooms
    if affected_rooms and (is_closure_or_evac or is_move_requested):
        for rn in sorted(affected_rooms):
            r = rooms_by_num.get(rn)
            if r and r.occupied and r.occupant_booking_id:
                b = bookings_by_id.get(r.occupant_booking_id)
                guest_label = b.guest_name if b else r.occupant_booking_id
                actions.append(
                    NoticeAction(
                        action_kind="move_guest",
                        description=f"Relocate {guest_label} ({r.occupant_booking_id}) out of room {rn} to a suitable clean room",
                        room_number=rn,
                        booking_id=r.occupant_booking_id,
                        completed=False,
                    )
                )
        # Also check bookings assigned to affected rooms not yet reflected in room.occupied
        for b in bookings:
            if (
                b.assigned_room in affected_rooms
                and b.status in (BookingStatus.CHECKED_IN, BookingStatus.WAITING)
                and not any(a.booking_id == b.booking_id for a in actions)
            ):
                actions.append(
                    NoticeAction(
                        action_kind="move_guest",
                        description=f"Relocate {b.guest_name} ({b.booking_id}) from restricted room {b.assigned_room}",
                        room_number=b.assigned_room,
                        booking_id=b.booking_id,
                        completed=False,
                    )
                )

    # Detect unsupported or ambiguous instructions
    if not actions:
        unresolved.append(
            "Notice could not be mapped to an automated floor/room restriction; operator review required."
        )
    if re.search(r"\b(vip|discount|voucher|compensat|shuttle|breakfast|catering|police|fire brigade)\b", lower):
        unresolved.append(
            "Notice mentions external/guest-service instructions beyond room/floor operations; verify manually."
        )

    if unresolved:
        actions.append(
            NoticeAction(
                action_kind="manual_review",
                description="Operator review required for unsupported notice details",
                completed=False,
            )
        )

    has_pending_moves = any(a.action_kind == "move_guest" and not a.completed for a in actions)
    if unresolved:
        status = "needs_operator"
    elif has_pending_moves or any(
        rn not in rooms_by_num or ("clean" in lower and rooms_by_num[rn].dirty)
        for rn in affected_rooms
    ):
        status = "acting"
    else:
        status = "verified"

    completion_cond = (
        f"All affected rooms ({', '.join(str(r) for r in sorted(affected_rooms))}) restricted and unoccupied"
        if affected_rooms
        else "Operator confirms notice handling"
    )

    return NoticeState(
        notice_id=notice_id,
        original_text=text,
        received_at=received_at,
        deadline_at=deadline_at,
        status=status,
        completion_condition=completion_cond,
        unresolved_detail=" ".join(unresolved) if unresolved else None,
        affected_rooms=sorted(affected_rooms),
        affected_floors=sorted(affected_floors),
        actions=actions,
    )
