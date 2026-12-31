from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from hotel_core.models import (
    ROOM_TYPE_RANK,
    BookingState,
    BookingStatus,
    ParsedRequirements,
    RoomState,
    RoomType,
)

_FLOOR_WORD_MAP = {
    "1": 1,
    "1st": 1,
    "first": 1,
    "ground": 1,
    "2": 2,
    "2nd": 2,
    "second": 2,
    "3": 3,
    "3rd": 3,
    "third": 3,
    "4": 4,
    "4th": 4,
    "fourth": 4,
}


def parse_booking_comment(comment: str, step_free_flag: bool = False) -> ParsedRequirements:
    """Parse room requirements, preferences, negations, and ambiguities from a guest comment."""
    req = ParsedRequirements(step_free_required=step_free_flag)
    if not comment or not comment.strip():
        return req

    text = comment.strip()
    lower = text.lower().replace("’", "'").replace("‑", "-")

    # Split into clauses on punctuation and conjunctions to handle negation locally
    clauses = re.split(r"[.;!?]|\bbut\b|\bhowever\b|\bthough\b", lower)
    for clause in clauses:
        c = clause.strip()
        if not c:
            continue

        # Negated step-free ("don't need step-free", "no step-free", "not step free")
        if re.search(r"\b(don'?t|do not|no|not|without)\b[^,]{0,25}\b(step[- ]?free|ground floor|wheelchair|accessible)\b", c):
            if not step_free_flag:
                req.notes.append("Negated step-free/ground-floor requirement")
        elif re.search(r"\b(step[- ]?free|wheelchair|accessible|no stairs|cannot (do|use|climb) stairs|can'?t (do|use|climb) stairs)\b", c):
            req.step_free_required = True
            req.notes.append("Requires step-free access (floor 1)")

        # Floor range constraints ("nothing above 2nd floor", "floor 3 or higher", "below floor 3")
        handled_range_floors: set[int] = set()
        for word, fl in _FLOOR_WORD_MAP.items():
            fl_expr = rf"(?:the\s+)?(?:{word}\s*floor|floor\s*{word})"
            # Max floor inclusive: "nothing above X", "no higher than X", "X or lower/below", "at or below X"
            if re.search(
                rf"\b(nothing\s+above|not\s+above|no\s+higher\s+than|at\s+(?:or\s+)?below|max(?:imum)?(?:\s+floor)?)\b[^,]{{0,15}}{fl_expr}|{fl_expr}\s*(?:or\s+(?:lower|below)|and\s+below)",
                c,
            ):
                handled_range_floors.add(fl)
                for f in range(fl + 1, 5):
                    if f not in req.forbidden_floors:
                        req.forbidden_floors.append(f)
                req.notes.append(f"Max floor {fl}")
                continue
            if re.search(rf"\b(nothing|not)\s+below\s+{fl_expr}\b", c):
                handled_range_floors.add(fl)
                req.forbidden_floors = sorted(set(req.forbidden_floors).union(range(1, fl)))
                continue
            # Strict below: "below X", "under X"
            if re.search(rf"\b(below|under)\b[^,]{{0,10}}{fl_expr}", c):
                handled_range_floors.add(fl)
                for f in range(fl, 5):
                    if f not in req.forbidden_floors:
                        req.forbidden_floors.append(f)
                req.notes.append(f"Below floor {fl}")
                continue
            # Min floor inclusive: "X or higher/above", "at least X", "nothing below X", "from X up"
            if re.search(
                rf"\b(nothing\s+below|not\s+below|no\s+lower\s+than|at\s+least)\b[^,]{{0,15}}{fl_expr}|{fl_expr}\s*(?:or\s+(?:higher|above)|and\s+above)",
                c,
            ):
                handled_range_floors.add(fl)
                for f in range(1, fl):
                    if f not in req.forbidden_floors:
                        req.forbidden_floors.append(f)
                req.notes.append(f"Min floor {fl}")
                continue
            # Strict above: "above X"
            if re.search(rf"\babove\b[^,]{{0,10}}{fl_expr}", c):
                handled_range_floors.add(fl)
                for f in range(1, fl + 1):
                    if f not in req.forbidden_floors:
                        req.forbidden_floors.append(f)
                req.notes.append(f"Above floor {fl}")
                continue

        # Negated / single floor ("not on floor 1", "no ground floor", "avoid 1st floor", "prefer 2nd floor")
        for word, fl in _FLOOR_WORD_MAP.items():
            if fl in handled_range_floors:
                continue
            neg_pattern = rf"\b(not|no|avoid|never|except)\b[^,]{{0,20}}\b({word}\s*floor|floor\s*{word})\b"
            if re.search(neg_pattern, c):
                if fl not in req.forbidden_floors:
                    req.forbidden_floors.append(fl)
                    req.notes.append(f"Avoid floor {fl}")
                continue
            pos_pattern = rf"\b({word}\s*floor|floor\s*{word})\b"
            if re.search(pos_pattern, c):
                if re.search(r"\b(don'?t need|do not need|no need for)\b", c):
                    continue
                if re.search(r"\b(must|need|require|only|essential)\b", c) and not re.search(
                    r"\b(if possible|don'?t need|do not need|no need)\b", c
                ):
                    excluded = {1, 2, 3, 4} - {fl}
                    req.forbidden_floors = sorted(set(req.forbidden_floors) | excluded)
                    req.notes.append(f"Requires floor {fl}")
                elif word == "ground" and "please" in c and "if possible" not in c:
                    req.step_free_required = True
                    req.notes.append("Ground floor required")
                elif fl not in req.preferred_floors and fl not in req.forbidden_floors:
                    req.preferred_floors.append(fl)
                    req.notes.append(f"Prefers floor {fl}")

        # Room type negations or minimum upgrades
        if re.search(r"\b(not|no|avoid)\b[^,]{0,20}\bfamily\b", c):
            if RoomType.FAMILY not in req.forbidden_types:
                req.forbidden_types.append(RoomType.FAMILY)
                req.notes.append("Avoid family room")
        if re.search(r"\b(at least|minimum|need|require)\b[^,]{0,20}\bfamily\b", c):
            req.required_min_type = RoomType.FAMILY
            req.notes.append("Requires family room")
        elif re.search(
            r"\b(at least|minimum|need|upgrade to)\b[^,]{0,20}\bdouble\b"
            r"|\b(bigger|larger)\s+(bed|room)\b"
            r"|\bextra\s+bed\b"
            r"|\b(joining\s+me|two\s+of\s+us)\b",
            c,
        ):
            if req.required_min_type != RoomType.FAMILY:
                req.required_min_type = RoomType.DOUBLE
                req.notes.append("Requires at least double room")

        # Soft preferences
        if re.search(r"\bquiet\b|\bpeaceful\b|\baway from noise\b|\bstreet noise\b|\blight sleeper\b", c) and not re.search(r"\bnot quiet\b", c):
            req.quiet_preferred = True
        if re.search(r"\bscared of heights\b|\bafraid of heights\b|\bfear of heights\b", c):
            req.low_floor_preferred = True
        if re.search(r"\baway from (the )?(lift|elevator)\b|\bno (lift|elevator)\b", c):
            req.away_from_elevator = True
        elif re.search(r"\bnear (the )?(lift|elevator)\b|\bclose to (the )?(lift|elevator)\b", c):
            req.near_elevator = True
        if re.search(r"\bhigh(er)? floor\b|\btop floor\b", c) and not re.search(r"\bnot\b[^,]{0,10}\bhigh", c):
            req.high_floor_preferred = True
        if re.search(r"\blow(er)? floor\b", c) and not re.search(r"\bnot\b[^,]{0,10}\blow", c):
            req.low_floor_preferred = True

        # Ambiguous phrases to surface to operator
        for amb_pat in (
            r"\bif possible\b",
            r"\bmaybe\b",
            r"\bpreferabl[ey]\b",
            r"\bsomething nice\b",
            r"\bgood view\b",
            r"\bcorner room\b",
            r"\beither\b",
            r"\bnear each other\b",
            r"\badjoining\b",
        ):
            m = re.search(amb_pat, c)
            if m:
                phrase = m.group(0)
                if phrase not in req.ambiguous_phrases:
                    req.ambiguous_phrases.append(phrase)

    return req


def effective_min_room_type(booking: BookingState) -> RoomType:
    base = booking.room_type
    parsed_min = booking.parsed_requirements.required_min_type
    if parsed_min and ROOM_TYPE_RANK[parsed_min] > ROOM_TYPE_RANK[base]:
        return parsed_min
    return base


def is_room_valid_for_booking(
    room: RoomState,
    booking: BookingState,
    *,
    notice_blocked_rooms: Optional[set[int]] = None,
    pending_assigned_rooms: Optional[set[int]] = None,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if room.occupied:
        reasons.append("occupied")
    if room.dirty:
        reasons.append("dirty")
    if room.cleaner_active:
        reasons.append("cleaner_active")
    if room.repair_active:
        reasons.append("repair_active")
    if room.restriction_reason:
        reasons.append(f"restricted ({room.restriction_reason})")
    if notice_blocked_rooms and room.room_number in notice_blocked_rooms:
        reasons.append("blocked_by_notice")
    if pending_assigned_rooms and room.room_number in pending_assigned_rooms:
        reasons.append("pending_assignment")

    min_type = effective_min_room_type(booking)
    if ROOM_TYPE_RANK[room.room_type] < ROOM_TYPE_RANK[min_type]:
        reasons.append(f"undersized (needs {min_type.value}, room is {room.room_type.value})")

    req = booking.parsed_requirements
    needs_step_free = booking.step_free or req.step_free_required
    if needs_step_free and room.floor != 1:
        reasons.append("needs_step_free (floor 1 required)")
    if room.floor in req.forbidden_floors:
        reasons.append(f"forbidden_floor ({room.floor})")
    if room.room_type in req.forbidden_types:
        reasons.append(f"forbidden_type ({room.room_type.value})")

    return (len(reasons) == 0, reasons)


@dataclass(frozen=True)
class AllocationDecision:
    booking_id: str
    room_number: int
    score: float
    reason: str


def _room_assignment_cost(
    room: RoomState,
    booking: BookingState,
    *,
    future_step_free_demand: int,
    future_double_demand: int,
    future_family_demand: int,
) -> float:
    """Lower cost is better. Preserves scarce floor-1 and larger rooms."""
    req = booking.parsed_requirements
    needs_step_free = booking.step_free or req.step_free_required
    min_type = effective_min_room_type(booking)

    cost = 0.0

    # 1. Preserve floor-1 rooms for step-free guests
    if room.floor == 1 and not needs_step_free:
        cost += 40.0 + (15.0 * min(future_step_free_demand, 3))

    # 2. Preserve larger room types (upgrade penalty)
    size_diff = ROOM_TYPE_RANK[room.room_type] - ROOM_TYPE_RANK[min_type]
    if size_diff == 1:
        cost += 20.0 + (8.0 * min(future_double_demand if room.room_type == RoomType.DOUBLE else future_family_demand, 3))
    elif size_diff == 2:
        cost += 55.0 + (12.0 * min(future_family_demand, 3))

    # 3. Soft preferences
    if req.preferred_floors:
        if room.floor in req.preferred_floors:
            cost -= 8.0
        else:
            cost += 5.0
    if req.high_floor_preferred:
        cost += (4 - room.floor) * 2.5
    if req.low_floor_preferred:
        cost += (room.floor - 1) * 2.5
    if req.quiet_preferred:
        # Higher floors and end rooms (*01, *05) tend to be quieter
        cost += (4 - room.floor) * 1.0
        if room.room_number % 10 in (2, 3, 4):
            cost += 1.5

    # 4. Deterministic tie-breaker: prefer lower room number on non-floor-1 (or floor-1 if step-free)
    cost += room.room_number * 0.001
    return cost


def _build_reason(room: RoomState, booking: BookingState, all_valid: list[RoomState]) -> str:
    req = booking.parsed_requirements
    needs_step_free = booking.step_free or req.step_free_required
    parts = [f"Assigned {room.room_number} ({room.room_type.value}, floor {room.floor})"]
    if needs_step_free:
        parts.append("satisfies step-free floor-1 requirement")
    elif room.floor > 1 and any(r.floor == 1 for r in all_valid):
        parts.append("preserved floor-1 capacity")
    if room.room_type == effective_min_room_type(booking):
        parts.append("exact room-type match")
    else:
        parts.append(f"upgraded from {booking.room_type.value} due to availability")
    if req.preferred_floors and room.floor in req.preferred_floors:
        parts.append(f"matched preferred floor {room.floor}")
    if req.ambiguous_phrases:
        parts.append(f"ambiguous note: {', '.join(req.ambiguous_phrases)}")
    return "; ".join(parts) + "."


def allocate_arrivals(
    arrivals: list[BookingState],
    rooms: list[RoomState],
    *,
    future_bookings: Optional[list[BookingState]] = None,
    excluded_by_booking: Optional[dict[str, set[int]]] = None,
    pending_assigned_rooms: Optional[set[int]] = None,
    notice_blocked_rooms: Optional[set[int]] = None,
) -> list[AllocationDecision]:
    """
    Jointly allocate rooms for simultaneous waiting arrivals.
    Maximizes number of guests accommodated, then minimizes scarcity/preference cost.
    Deterministic regardless of input arrival ordering.
    """
    if not arrivals:
        return []

    future = [
        b
        for b in (future_bookings or [])
        if b.status == BookingStatus.EXPECTED and b.assigned_room is None
    ]
    future_step_free = sum(
        1 for b in future if b.step_free or b.parsed_requirements.step_free_required
    )
    future_double = sum(1 for b in future if effective_min_room_type(b) == RoomType.DOUBLE)
    future_family = sum(1 for b in future if effective_min_room_type(b) == RoomType.FAMILY)

    # Sort arrivals deterministically: most constrained / earliest deadline first
    candidates_by_booking: dict[str, list[RoomState]] = {}
    for b in arrivals:
        valid = [
            r
            for r in rooms
            if r.room_number not in (excluded_by_booking or {}).get(b.booking_id, ())
            and is_room_valid_for_booking(
                r,
                b,
                notice_blocked_rooms=notice_blocked_rooms,
                pending_assigned_rooms=pending_assigned_rooms,
            )[0]
        ]
        valid.sort(
            key=lambda r: _room_assignment_cost(
                r,
                b,
                future_step_free_demand=future_step_free,
                future_double_demand=future_double,
                future_family_demand=future_family,
            )
        )
        candidates_by_booking[b.booking_id] = valid

    ordered = sorted(
        arrivals,
        key=lambda b: (
            len(candidates_by_booking[b.booking_id]),
            b.arrival_deadline or "9999",
            b.booking_id,
        ),
    )

    # Each augmenting path seats one more guest. Reverse edges allow a
    # previous placement to change when a constrained guest needs its room.
    source, sink = "start", "end"
    edges: dict[str, dict[str, int]] = {source: {}, sink: {}}
    by_number = {r.room_number: r for r in rooms}
    for number in sorted(by_number):
        edges[f"room:{number}"] = {sink: 0}
    deadlines = sorted({b.arrival_deadline or "9999" for b in ordered})
    for b in ordered:
        node = f"guest:{b.booking_id}"
        # One deadline rank outweighs the full hotel's preference costs.
        edges[source][node] = deadlines.index(b.arrival_deadline or "9999") * 10_000_000
        edges[node] = {}
        for room in candidates_by_booking[b.booking_id]:
            cost = _room_assignment_cost(
                room, b, future_step_free_demand=future_step_free,
                future_double_demand=future_double, future_family_demand=future_family,
            )
            edges[node][f"room:{room.room_number}"] = round(cost * 1000)

    while edges[source]:
        # Bellman-Ford supports negative preference costs and reverse edges.
        distance = {source: 0}
        parent: dict[str, str] = {}
        for _ in range(len(edges) - 1):
            changed = False
            for node, neighbours in edges.items():
                if node not in distance or node == sink:
                    continue
                for target, cost in neighbours.items():
                    candidate = distance[node] + cost
                    if target != source and candidate < distance.get(target, float("inf")):
                        distance[target] = candidate
                        parent[target] = node
                        changed = True
            if not changed:
                break
        if sink not in parent:
            break
        node = sink
        while node != source:
            previous = parent[node]
            edges[node][previous] = -edges[previous].pop(node)
            node = previous

    best_mapping = {
        target.removeprefix("guest:"): room
        for number, room in by_number.items()
        for target in edges[f"room:{number}"]
        if target.startswith("guest:")
    }

    decisions: list[AllocationDecision] = []
    for b in sorted(arrivals, key=lambda x: x.booking_id):
        if b.booking_id in best_mapping:
            r = best_mapping[b.booking_id]
            c = _room_assignment_cost(
                r,
                b,
                future_step_free_demand=future_step_free,
                future_double_demand=future_double,
                future_family_demand=future_family,
            )
            decisions.append(
                AllocationDecision(
                    booking_id=b.booking_id,
                    room_number=r.room_number,
                    score=c,
                    reason=_build_reason(r, b, candidates_by_booking[b.booking_id]),
                )
            )
    return decisions
