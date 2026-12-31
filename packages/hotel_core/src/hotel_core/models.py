from __future__ import annotations

from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


class RoomType(str, Enum):
    SINGLE = "single"
    DOUBLE = "double"
    FAMILY = "family"


ROOM_TYPE_RANK: dict[RoomType, int] = {
    RoomType.SINGLE: 1,
    RoomType.DOUBLE: 2,
    RoomType.FAMILY: 3,
}

ALL_ROOMS: list[int] = [
    floor * 100 + pos for floor in range(1, 5) for pos in range(1, 6)
]


def room_floor(room_number: int) -> int:
    floor = room_number // 100
    if floor < 1 or floor > 4:
        raise ValueError(f"Invalid room number: {room_number}")
    return floor


def room_type_for_number(room_number: int) -> RoomType:
    unit = room_number % 10
    if unit in (1, 2):
        return RoomType.SINGLE
    if unit in (3, 4):
        return RoomType.DOUBLE
    if unit == 5:
        return RoomType.FAMILY
    raise ValueError(f"Invalid room number: {room_number}")


ALLOWED_TOPICS: tuple[str, ...] = (
    "room_problem",
    "noise",
    "late_arrival",
    "early_checkin",
    "refund",
    "lost_property",
    "safety",
    "question",
)


class BookingStatus(str, Enum):
    EXPECTED = "expected"
    WAITING = "waiting"
    CHECKED_IN = "checked_in"
    CHECKED_OUT = "checked_out"
    CANCELLED = "cancelled"
    NO_SHOW = "no_show"
    WALKED = "walked"


_BOOKING_STATUS_ALIASES: dict[str, BookingStatus] = {
    "in_house": BookingStatus.CHECKED_IN,
    "inhouse": BookingStatus.CHECKED_IN,
    "in-house": BookingStatus.CHECKED_IN,
    "checked-in": BookingStatus.CHECKED_IN,
    "checkedin": BookingStatus.CHECKED_IN,
    "occupied": BookingStatus.CHECKED_IN,
    "checked-out": BookingStatus.CHECKED_OUT,
    "checkedout": BookingStatus.CHECKED_OUT,
    "departed": BookingStatus.CHECKED_OUT,
    "canceled": BookingStatus.CANCELLED,
    "no-show": BookingStatus.NO_SHOW,
    "noshow": BookingStatus.NO_SHOW,
    "arriving": BookingStatus.EXPECTED,
}


def normalize_booking_status(raw: str | BookingStatus | None) -> BookingStatus:
    """Normalize upstream/DB booking status strings (e.g. 'in_house' -> 'checked_in')."""
    if isinstance(raw, BookingStatus):
        return raw
    if not raw:
        return BookingStatus.EXPECTED
    key = str(raw).strip().lower()
    if key in _BOOKING_STATUS_ALIASES:
        return _BOOKING_STATUS_ALIASES[key]
    try:
        return BookingStatus(key)
    except ValueError:
        return BookingStatus.EXPECTED


class ActionStatus(str, Enum):
    PENDING = "pending"
    IN_FLIGHT = "in_flight"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"


class ActionType(str, Enum):
    ASSIGN = "assign"
    CLEAN = "clean"
    REPAIR = "repair"
    REPLY = "reply"


class ActionSource(str, Enum):
    AUTO = "auto"
    MANUAL = "manual"


class WorkerLifecycle(str, Enum):
    ARMED = "armed"
    RUNNING = "running"
    STOPPED = "stopped"
    ERROR = "error"


class ParsedRequirements(BaseModel):
    step_free_required: bool = False
    preferred_floors: list[int] = Field(default_factory=list)
    forbidden_floors: list[int] = Field(default_factory=list)
    required_min_type: Optional[RoomType] = None
    forbidden_types: list[RoomType] = Field(default_factory=list)
    quiet_preferred: bool = False
    away_from_elevator: bool = False
    near_elevator: bool = False
    high_floor_preferred: bool = False
    low_floor_preferred: bool = False
    ambiguous_phrases: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class RoomState(BaseModel):
    room_number: int
    floor: int
    room_type: RoomType
    occupied: bool = False
    dirty: bool = False
    cleaner_active: bool = False
    repair_active: bool = False
    occupant_booking_id: Optional[str] = None
    restriction_reason: Optional[str] = None
    restricted_until: Optional[str] = None
    last_observed_at: Optional[str] = None


class BookingState(BaseModel):
    booking_id: str
    guest_name: str = "Guest"
    room_type: RoomType = RoomType.SINGLE
    status: BookingStatus = BookingStatus.EXPECTED
    assigned_room: Optional[int] = None
    check_in_time: Optional[str] = None
    check_out_time: Optional[str] = None
    arrival_time: Optional[str] = None
    arrival_deadline: Optional[str] = None
    step_free: bool = False
    comment: str = ""
    parsed_requirements: ParsedRequirements = Field(default_factory=ParsedRequirements)
    last_event_seq: int = 0
    last_event_time: Optional[str] = None


class MessageState(BaseModel):
    message_id: str
    booking_id: Optional[str] = None
    guest_name: Optional[str] = None
    room_number: Optional[int] = None
    text: str
    received_at: str
    deadline_at: str
    topics: list[str] = Field(default_factory=list)
    escalate: bool = False
    replied: bool = False
    reply_text: Optional[str] = None
    reply_status: Optional[str] = None


class RepairJob(BaseModel):
    repair_id: str
    room_number: int
    booking_id: Optional[str] = None
    fault_key: str
    description: str
    reported_at: str
    deadline_at: str
    status: Literal["pending", "dispatched", "in_progress", "finished", "uncertain"] = "pending"
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


class CleaningJob(BaseModel):
    job_id: str
    room_number: int
    reason: str
    created_at: str
    deadline_at: str
    status: Literal["pending", "dispatched", "in_progress", "finished", "cancelled", "uncertain"] = "pending"
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


class NoticeAction(BaseModel):
    action_kind: Literal["close_floor", "restrict_room", "move_guest", "manual_review"]
    description: str
    room_number: Optional[int] = None
    floor: Optional[int] = None
    booking_id: Optional[str] = None
    completed: bool = False


class NoticeState(BaseModel):
    notice_id: str
    original_text: str
    received_at: str
    deadline_at: Optional[str] = None
    status: Literal["received", "acting", "verified", "needs_operator"] = "received"
    completion_condition: str = ""
    unresolved_detail: Optional[str] = None
    affected_rooms: list[int] = Field(default_factory=list)
    affected_floors: list[int] = Field(default_factory=list)
    actions: list[NoticeAction] = Field(default_factory=list)


class ActionIntent(BaseModel):
    intent_id: str
    run_id: str
    action_type: ActionType
    source: ActionSource = ActionSource.AUTO
    priority: int = 50
    target_key: str
    payload: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""
    status: ActionStatus = ActionStatus.PENDING
    uncertainty_detail: Optional[str] = None
    http_status: Optional[int] = None
    created_at_hotel: Optional[str] = None
    updated_at: Optional[str] = None
    attempt_count: int = 0


class DecisionLog(BaseModel):
    decision_id: str
    run_id: str
    hotel_time: Optional[str] = None
    category: str
    trigger: str
    summary: str
    reason: str
    details: dict[str, Any] = Field(default_factory=dict)
    intent_id: Optional[str] = None
    created_at: str


class PriorityItem(BaseModel):
    item_id: str
    category: Literal["arrival", "safety_message", "message", "repair", "cleaning", "notice"]
    urgency_rank: int
    title: str
    subtitle: str
    deadline_at: Optional[str] = None
    minutes_remaining: Optional[float] = None
    action_needed: str
    room_number: Optional[int] = None
    booking_id: Optional[str] = None


class WorkerHealth(BaseModel):
    run_id: str
    worker_id: Optional[str] = None
    pid: Optional[int] = None
    lifecycle: WorkerLifecycle = WorkerLifecycle.STOPPED
    heartbeat_at: Optional[str] = None
    heartbeat_age_sec: Optional[float] = None
    upstream_connected: bool = False
    last_poll_at: Optional[str] = None
    last_error: Optional[str] = None


class LocalMetrics(BaseModel):
    arrivals_assigned: int = 0
    arrivals_waiting: int = 0
    arrivals_walked: int = 0
    cleanings_completed: int = 0
    cleanings_overdue: int = 0
    replies_sent: int = 0
    safety_replies_sent: int = 0
    repairs_finished: int = 0
    uncertain_actions: int = 0
    unresolved_items: int = 0


class DashboardSnapshot(BaseModel):
    run_id: str
    mode: str
    hotel_time: Optional[str] = None
    hotel_hhmm: str = "--:--"
    day_started: bool = False
    day_ended: bool = False
    stale_data: bool = False
    worker: WorkerHealth
    rooms: list[RoomState]
    bookings: list[BookingState]
    priority_queue: list[PriorityItem]
    messages: list[MessageState]
    repairs: list[RepairJob]
    cleaning_jobs: list[CleaningJob]
    notices: list[NoticeState]
    action_history: list[ActionIntent]
    decisions: list[DecisionLog]
    local_metrics: LocalMetrics
    official_score: Optional[dict[str, Any]] = None


class ManualAssignRequest(BaseModel):
    booking_id: str
    room: int
    reason: str = "Operator manual room assignment"


class ManualMoveRequest(BaseModel):
    booking_id: str
    target_room: int
    reason: str = "Operator manual guest move"


class ManualCleanRequest(BaseModel):
    room: int
    reason: str = "Operator manual cleaning dispatch"


class ManualRepairRequest(BaseModel):
    room: int
    reason: str = "Operator manual repair dispatch"


class ManualReplyRequest(BaseModel):
    message_id: str
    text: str
    topics: list[str]
    escalate: bool = False
    reason: str = "Operator manual reply"
