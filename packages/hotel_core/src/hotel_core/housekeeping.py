from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from hotel_core.clock import CLEANING_DURATION_MIN, hotel_minutes_between
from hotel_core.models import (
    ROOM_TYPE_RANK,
    BookingState,
    BookingStatus,
    CleaningJob,
    RoomState,
)


@dataclass(frozen=True)
class CleaningDecision:
    job_id: str
    room_number: int
    reason: str
    urgency_score: float


def select_cleaning_dispatches(
    *,
    hotel_time: str,
    rooms: list[RoomState],
    cleaning_jobs: list[CleaningJob],
    waiting_arrivals: list[BookingState],
    expected_arrivals: list[BookingState],
    available_cleaners: int,
    pending_clean_rooms: set[int],
    notice_blocked_rooms: set[int],
    priority_clean_rooms: Optional[set[int]] = None,
    notice_clean_deadlines: Optional[dict[int, float]] = None,
) -> list[CleaningDecision]:
    """
    Choose which dirty, unoccupied rooms to clean now, balancing:
    1. Imminent guest needs (waiting arrivals that can still make their 30-min window, or soon expected arrivals)
    2. 4-hour post-checkout cleaning deadlines
    """
    if available_cleaners <= 0:
        return []

    rooms_by_num = {r.room_number: r for r in rooms}
    jobs_by_room = {
        j.room_number: j
        for j in cleaning_jobs
        if j.status == "pending"
    }

    priority_rooms = priority_clean_rooms or set()
    candidates: list[CleaningDecision] = []
    for rn, room in rooms_by_num.items():
        if not room.dirty:
            continue
        if room.occupied or room.cleaner_active or room.repair_active:
            continue
        if rn in pending_clean_rooms:
            continue
        if (rn in notice_blocked_rooms or room.restriction_reason) and rn not in priority_rooms:
            continue

        job = jobs_by_room.get(rn)
        job_id = job.job_id if job else f"clean-{rn}"
        mins_to_deadline = (
            hotel_minutes_between(hotel_time, job.deadline_at) if job else 240.0
        )

        # Check if cleaning this room can help a waiting arrival (30 min clean time)
        helps_waiting = False
        for b in waiting_arrivals:
            if ROOM_TYPE_RANK[room.room_type] < ROOM_TYPE_RANK[b.room_type]:
                continue
            if (b.step_free or b.parsed_requirements.step_free_required) and room.floor != 1:
                continue
            if b.arrival_deadline:
                mins_left = hotel_minutes_between(hotel_time, b.arrival_deadline)
                if mins_left >= CLEANING_DURATION_MIN:
                    helps_waiting = True
                    break

        helps_expected = any(
            ROOM_TYPE_RANK[room.room_type] >= ROOM_TYPE_RANK[b.room_type]
            and (not (b.step_free or b.parsed_requirements.step_free_required) or room.floor == 1)
            for b in expected_arrivals
            if b.status == BookingStatus.EXPECTED
        )

        # Lower score = higher priority
        score = mins_to_deadline
        reason_parts = [f"deadline in {max(0, int(mins_to_deadline))}m"]
        if rn in priority_rooms:
            notice_mins = (notice_clean_deadlines or {}).get(rn)
            if notice_mins is None or notice_mins <= 50.0:
                score = -500.0 + (notice_mins or 0.0)
            else:
                # Plenty of time before notice deadline: let urgent waiting arrivals go first, still finish early
                score = notice_mins - 100.0
            reason_parts = [f"required clean by notice ({int(notice_mins)}m left)" if notice_mins is not None else "required clean by notice"]
        elif helps_waiting:
            score -= 200.0
            reason_parts.insert(0, "needed for waiting arrival")
        elif helps_expected:
            score -= 50.0
            reason_parts.insert(0, "supports upcoming arrival")

        candidates.append(
            CleaningDecision(
                job_id=job_id,
                room_number=rn,
                reason=f"Clean room {rn} ({', '.join(reason_parts)})",
                urgency_score=score,
            )
        )

    candidates.sort(key=lambda c: (c.urgency_score, c.room_number))
    return candidates[:available_cleaners]
