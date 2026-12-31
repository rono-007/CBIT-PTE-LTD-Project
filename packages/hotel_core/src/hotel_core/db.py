from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from hotel_core.allocator import parse_booking_comment
from hotel_core.clock import (
    ARRIVAL_WAIT_LIMIT_MIN,
    CLEANING_DEADLINE_MIN,
    REPAIR_DEADLINE_MIN,
    REPLY_DEADLINE_MIN,
    SAFETY_REPLY_DEADLINE_MIN,
    add_hotel_minutes,
    format_hotel_hhmm,
    hotel_minutes_between,
    to_iso_utc,
)
from hotel_core.messages import classify_message
from hotel_core.models import (
    ALL_ROOMS,
    ActionIntent,
    ActionSource,
    ActionStatus,
    ActionType,
    BookingState,
    BookingStatus,
    normalize_booking_status,
    CleaningJob,
    DashboardSnapshot,
    DecisionLog,
    LocalMetrics,
    MessageState,
    NoticeState,
    ParsedRequirements,
    PriorityItem,
    RepairJob,
    RoomState,
    RoomType,
    WorkerHealth,
    WorkerLifecycle,
    room_floor,
    room_type_for_number,
)
from hotel_core.notices import extract_notice_release_at, parse_notice


class RunConflictError(RuntimeError):
    """Raised when a run_id is opened with a conflicting mode."""


class DuplicateWorkerError(RuntimeError):
    """Raised when a second worker attempts to lock an already active run."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    upstream_base_url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'initialized',
    hotel_time TEXT,
    day_started INTEGER NOT NULL DEFAULT 0,
    day_ended INTEGER NOT NULL DEFAULT 0,
    event_cursor TEXT,
    last_event_seq INTEGER NOT NULL DEFAULT 0,
    last_bookings_refresh_at TEXT,
    official_score_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS worker_locks (
    run_id TEXT PRIMARY KEY,
    worker_id TEXT NOT NULL,
    pid INTEGER NOT NULL,
    lifecycle TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    started_at TEXT NOT NULL,
    upstream_connected INTEGER NOT NULL DEFAULT 0,
    last_poll_at TEXT,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS rooms (
    run_id TEXT NOT NULL,
    room_number INTEGER NOT NULL,
    floor INTEGER NOT NULL,
    room_type TEXT NOT NULL,
    occupied INTEGER NOT NULL DEFAULT 0,
    dirty INTEGER NOT NULL DEFAULT 0,
    cleaner_active INTEGER NOT NULL DEFAULT 0,
    repair_active INTEGER NOT NULL DEFAULT 0,
    occupant_booking_id TEXT,
    restriction_reason TEXT,
    restricted_until TEXT,
    last_observed_at TEXT,
    PRIMARY KEY (run_id, room_number)
);

CREATE TABLE IF NOT EXISTS bookings (
    run_id TEXT NOT NULL,
    booking_id TEXT NOT NULL,
    guest_name TEXT NOT NULL,
    room_type TEXT NOT NULL,
    status TEXT NOT NULL,
    assigned_room INTEGER,
    check_in_time TEXT,
    check_out_time TEXT,
    arrival_time TEXT,
    arrival_deadline TEXT,
    step_free INTEGER NOT NULL DEFAULT 0,
    comment TEXT NOT NULL DEFAULT '',
    parsed_requirements_json TEXT NOT NULL,
    last_event_seq INTEGER NOT NULL DEFAULT 0,
    last_event_time TEXT,
    source_updated_at TEXT,
    PRIMARY KEY (run_id, booking_id)
);

CREATE TABLE IF NOT EXISTS events (
    run_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    hotel_time TEXT,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, event_id)
);

CREATE TABLE IF NOT EXISTS messages (
    run_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    booking_id TEXT,
    guest_name TEXT,
    room_number INTEGER,
    text TEXT NOT NULL,
    received_at TEXT NOT NULL,
    deadline_at TEXT NOT NULL,
    topics_json TEXT NOT NULL,
    escalate INTEGER NOT NULL DEFAULT 0,
    replied INTEGER NOT NULL DEFAULT 0,
    reply_text TEXT,
    reply_status TEXT,
    PRIMARY KEY (run_id, message_id)
);

CREATE TABLE IF NOT EXISTS repairs (
    run_id TEXT NOT NULL,
    repair_id TEXT NOT NULL,
    room_number INTEGER NOT NULL,
    booking_id TEXT,
    fault_key TEXT NOT NULL,
    description TEXT NOT NULL,
    reported_at TEXT NOT NULL,
    deadline_at TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    PRIMARY KEY (run_id, repair_id)
);

CREATE TABLE IF NOT EXISTS cleaning_jobs (
    run_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    room_number INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    deadline_at TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    PRIMARY KEY (run_id, job_id)
);

CREATE TABLE IF NOT EXISTS notices (
    run_id TEXT NOT NULL,
    notice_id TEXT NOT NULL,
    original_text TEXT NOT NULL,
    received_at TEXT NOT NULL,
    deadline_at TEXT,
    status TEXT NOT NULL,
    completion_condition TEXT NOT NULL,
    unresolved_detail TEXT,
    affected_rooms_json TEXT NOT NULL,
    affected_floors_json TEXT NOT NULL,
    actions_json TEXT NOT NULL,
    PRIMARY KEY (run_id, notice_id)
);

CREATE TABLE IF NOT EXISTS action_intents (
    intent_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    source TEXT NOT NULL,
    priority INTEGER NOT NULL,
    target_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    uncertainty_detail TEXT,
    http_status INTEGER,
    created_at_hotel TEXT,
    updated_at TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_action_intents_run_status
    ON action_intents (run_id, status, priority, updated_at);

CREATE TABLE IF NOT EXISTS decisions (
    decision_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    hotel_time TEXT,
    category TEXT NOT NULL,
    trigger TEXT NOT NULL,
    summary TEXT NOT NULL,
    reason TEXT NOT NULL,
    details_json TEXT NOT NULL,
    intent_id TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_decisions_run_created
    ON decisions (run_id, created_at DESC);
"""


class HotelDatabase:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    @contextmanager
    def readonly(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA_SQL)
        finally:
            conn.close()

    def ensure_run(self, run_id: str, mode: str, upstream_base_url: str) -> None:
        now = _utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT mode, upstream_base_url FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is not None:
                if row["mode"] != mode:
                    raise RunConflictError(
                        f"Run '{run_id}' already exists with mode='{row['mode']}', "
                        f"cannot open with mode='{mode}'. Use a distinct RUN_ID."
                    )
                conn.execute(
                    "UPDATE runs SET updated_at = ? WHERE run_id = ?", (now, run_id)
                )
            else:
                conn.execute(
                    """
                    INSERT INTO runs (
                        run_id, mode, upstream_base_url, status, created_at, updated_at
                    ) VALUES (?, ?, ?, 'initialized', ?, ?)
                    """,
                    (run_id, mode, upstream_base_url, now, now),
                )
            self._seed_rooms(conn, run_id)

    @staticmethod
    def _seed_rooms(conn: sqlite3.Connection, run_id: str) -> None:
        conn.executemany(
            """INSERT OR IGNORE INTO rooms (run_id, room_number, floor, room_type)
               VALUES (?, ?, ?, ?)""",
            [(run_id, rn, room_floor(rn), room_type_for_number(rn).value) for rn in ALL_ROOMS],
        )

    def _archive_day(self, conn: sqlite3.Connection, run_id: str, now: str) -> None:
        """Keep the dashboard/worker lock on the configured ID while rotating all day state."""
        archived = f"{run_id}-archive-{uuid.uuid4().hex}"
        for table in (
            "runs", "rooms", "bookings", "events", "messages", "repairs",
            "cleaning_jobs", "notices", "action_intents", "decisions",
        ):
            conn.execute(f"UPDATE {table} SET run_id = ? WHERE run_id = ?", (archived, run_id))
        conn.execute(
            """INSERT INTO runs (run_id, mode, upstream_base_url, created_at, updated_at)
               SELECT ?, mode, upstream_base_url, ?, ? FROM runs WHERE run_id = ?""",
            (run_id, now, now, archived),
        )
        self._seed_rooms(conn, run_id)

    def acquire_worker_lock(
        self,
        run_id: str,
        worker_id: str,
        pid: int,
        lifecycle: WorkerLifecycle,
        stale_after_sec: float = 15.0,
    ) -> None:
        now = _utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM worker_locks WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is not None and row["worker_id"] != worker_id:
                if row["lifecycle"] in (WorkerLifecycle.ARMED.value, WorkerLifecycle.RUNNING.value):
                    last_hb = datetime.fromisoformat(row["heartbeat_at"].replace("Z", "+00:00"))
                    age = (datetime.now(timezone.utc) - last_hb).total_seconds()
                    if age < stale_after_sec:
                        raise DuplicateWorkerError(
                            f"Another worker ({row['worker_id']}, pid={row['pid']}) is already active for run '{run_id}'."
                        )
            conn.execute(
                """
                INSERT INTO worker_locks (
                    run_id, worker_id, pid, lifecycle, heartbeat_at, started_at, upstream_connected
                ) VALUES (?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(run_id) DO UPDATE SET
                    worker_id = excluded.worker_id,
                    pid = excluded.pid,
                    lifecycle = excluded.lifecycle,
                    heartbeat_at = excluded.heartbeat_at,
                    started_at = excluded.started_at,
                    last_error = NULL
                """,
                (run_id, worker_id, pid, lifecycle.value, now, now),
            )

    def update_worker_heartbeat(
        self,
        run_id: str,
        worker_id: str,
        *,
        lifecycle: WorkerLifecycle,
        upstream_connected: bool,
        last_poll_at: Optional[str] = None,
        last_error: Optional[str] = None,
    ) -> None:
        now = _utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE worker_locks
                SET heartbeat_at = ?,
                    upstream_connected = ?,
                    last_poll_at = COALESCE(?, last_poll_at),
                    last_error = ?
                WHERE run_id = ? AND worker_id = ? AND lifecycle = ?
                """,
                (
                    now,
                    1 if upstream_connected else 0,
                    last_poll_at,
                    last_error,
                    run_id,
                    worker_id,
                    lifecycle.value,
                ),
            )

    def release_worker_lock(self, run_id: str, worker_id: str) -> None:
        now = _utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE worker_locks
                SET lifecycle = ?, heartbeat_at = ?
                WHERE run_id = ? AND worker_id = ?
                """,
                (WorkerLifecycle.STOPPED.value, now, run_id, worker_id),
            )

    def worker_lifecycle(self, run_id: str, worker_id: str) -> WorkerLifecycle:
        # The dashboard marks old heartbeats stopped. A slow request should
        # never make the owner forget that the operator engaged it.
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT lifecycle FROM worker_locks WHERE run_id = ? AND worker_id = ?",
                (run_id, worker_id),
            ).fetchone()
        return WorkerLifecycle(row["lifecycle"]) if row else WorkerLifecycle.STOPPED

    def set_worker_lifecycle_request(self, run_id: str, lifecycle: WorkerLifecycle) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE worker_locks SET lifecycle = ? WHERE run_id = ?",
                (lifecycle.value, run_id),
            )

    def get_run_cursor(self, run_id: str) -> Optional[str]:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT event_cursor FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return row["event_cursor"] if row else None

    def update_run_status(
        self,
        run_id: str,
        *,
        hotel_time: Optional[str] = None,
        day_started: Optional[bool] = None,
        day_ended: Optional[bool] = None,
        official_score: Optional[dict[str, Any]] = None,
        check_new_day: bool = False,
    ) -> bool:
        """Rotate before overwriting the saved clock. Only /status detects a new day."""
        now = _utc_now_iso()
        rotated = False
        with self.transaction() as conn:
            if check_new_day and hotel_time and day_started and not day_ended:
                previous = conn.execute(
                    """SELECT hotel_time, day_ended,
                              (SELECT hotel_time FROM events WHERE run_id = runs.run_id
                               ORDER BY seq DESC LIMIT 1) AS latest_event
                       FROM runs WHERE run_id = ?""", (run_id,)
                ).fetchone()
                # Allow slight clock skew between endpoints. A live day after
                # closing or a reset to morning gets an independent event cursor.
                if previous["day_ended"] or any(
                    clock and hotel_minutes_between(clock, hotel_time) < -2
                    for clock in (previous["hotel_time"], previous["latest_event"])
                ):
                    self._archive_day(conn, run_id, now)
                    rotated = True
            conn.execute(
                """
                UPDATE runs SET
                    hotel_time = COALESCE(?, hotel_time),
                    day_started = COALESCE(?, day_started),
                    day_ended = COALESCE(?, day_ended),
                    official_score_json = COALESCE(?, official_score_json),
                    updated_at = ?
                WHERE run_id = ?
                """,
                (
                    hotel_time,
                    (1 if day_started else 0) if day_started is not None else None,
                    (1 if day_ended else 0) if day_ended is not None else None,
                    json.dumps(official_score) if official_score is not None else None,
                    now,
                    run_id,
                ),
            )

        return rotated

    def merge_rooms_snapshot(
        self, run_id: str, rooms_payload: list[dict[str, Any]], hotel_time: str
    ) -> None:
        with self.transaction() as conn:
            for item in rooms_payload:
                rn = int(item.get("room") or item.get("room_number") or 0)
                if rn not in ALL_ROOMS:
                    continue
                if not (
                    ("occupied_by" in item or "occupied" in item)
                    and ("clean" in item or "dirty" in item)
                    and ("cleaner_inside" in item or "cleaner_active" in item)
                ):
                    conn.execute(
                        "UPDATE rooms SET last_observed_at = NULL WHERE run_id = ? AND room_number = ?",
                        (run_id, rn),
                    )
                    continue
                occ_booking = (
                    item.get("occupied_by")
                    or item.get("booking_id")
                    or item.get("occupant_booking_id")
                )
                occupied = 1 if (item.get("occupied") or bool(occ_booking)) else 0
                if "clean" in item and "dirty" not in item:
                    dirty = 0 if item.get("clean") else 1
                else:
                    dirty = 1 if item.get("dirty") else 0
                cleaner_active = (
                    1 if (item.get("cleaner_active") or item.get("cleaner_inside")) else 0
                )
                repair_active = (
                    int(bool(item.get("repair_active") or item.get("repair_inside")))
                    if "repair_active" in item or "repair_inside" in item else None
                )
                conn.execute(
                    """
                    UPDATE rooms SET
                        occupied = ?,
                        dirty = ?,
                        cleaner_active = ?,
                        repair_active = COALESCE(?, repair_active),
                        occupant_booking_id = ?,
                        last_observed_at = ?
                    WHERE run_id = ? AND room_number = ?
                    """,
                    (occupied, dirty, cleaner_active, repair_active, occ_booking, hotel_time, run_id, rn),
                )
                # Reconcile cleaning completion from live room observation
                if dirty == 0 and cleaner_active == 0:
                    conn.execute(
                        """
                        UPDATE cleaning_jobs
                        SET status = 'finished', finished_at = COALESCE(finished_at, ?)
                        WHERE run_id = ? AND room_number = ? AND status IN ('dispatched', 'in_progress')
                        """,
                        (hotel_time, run_id, rn),
                    )
                if repair_active == 0:
                    # Do not auto-finish pending repairs unless repair_active was previously observed or finished event arrived
                    pass

    def fill_missing_occupants(self, run_id: str) -> None:
        """For forced moves preserve current capacity and first-floor access until metadata arrives."""
        with self.transaction() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO bookings (
                       run_id, booking_id, guest_name, room_type, status, assigned_room,
                       step_free, parsed_requirements_json
                   )
                   SELECT run_id, occupant_booking_id, 'Guest', room_type, 'checked_in',
                          room_number, floor = 1, '{}'
                   FROM rooms WHERE run_id = ? AND occupied = 1
                     AND occupant_booking_id IS NOT NULL AND last_observed_at IS NOT NULL""",
                (run_id,),
            )

    def merge_bookings_snapshot(
        self, run_id: str, bookings_payload: list[dict[str, Any]], hotel_time: str
    ) -> None:
        terminal_statuses = {
            BookingStatus.CANCELLED.value,
            BookingStatus.CHECKED_OUT.value,
            BookingStatus.NO_SHOW.value,
            BookingStatus.WALKED.value,
        }
        with self.transaction() as conn:
            conn.execute(
                "UPDATE runs SET last_bookings_refresh_at = ?, updated_at = ? WHERE run_id = ?",
                (hotel_time, _utc_now_iso(), run_id),
            )
            # Replay field presence once per hourly report, including pre-upgrade runs.
            protected: dict[str, set[str]] = {}
            for row in conn.execute(
                """SELECT payload_json FROM events WHERE run_id = ? AND event_type IN
                   ('booking.created','booking.changed','booking.updated','guest.arrived')""",
                (run_id,),
            ):
                event = json.loads(row["payload_json"])
                data = event.get("payload") or event.get("data") or event
                fields = protected.setdefault(str(data.get("booking_id")), set())
                fields.update(data)
                if isinstance(data.get("changes"), dict):
                    fields.update(data["changes"])
            for item in bookings_payload:
                bid = str(item.get("booking_id") or item.get("id") or "")
                if not bid:
                    continue
                existing = conn.execute(
                    "SELECT * FROM bookings WHERE run_id = ? AND booking_id = ?",
                    (run_id, bid),
                ).fetchone()

                comment = str(item.get("comment") or item.get("notes") or "")
                step_free = bool(item.get("step_free", False))
                parsed = parse_booking_comment(comment, step_free_flag=step_free)
                raw_status = normalize_booking_status(
                    item.get("status") or BookingStatus.EXPECTED.value
                ).value
                raw_type = str(item.get("room_type") or RoomType.SINGLE.value).lower()
                assigned_room = item.get("assigned_room") or item.get("room")

                if existing is not None:
                    # Never resurrect a cancellation or revert event-derived state
                    if existing["status"] in terminal_statuses:
                        continue
                    if existing["last_event_seq"] > 0:
                        fields = protected.get(bid, set())
                        if "room_type" in fields or "room_type" not in item:
                            raw_type = existing["room_type"]
                        if "comment" in fields or not ("comment" in item or "notes" in item):
                            comment = existing["comment"]
                        if "step_free" in fields or "step_free" not in item:
                            step_free = bool(existing["step_free"])
                        parsed = parse_booking_comment(comment, step_free_flag=step_free)
                        conn.execute(
                            """UPDATE bookings SET guest_name = COALESCE(?, guest_name),
                               room_type = ?, step_free = ?, comment = ?,
                               parsed_requirements_json = ?, source_updated_at = ?,
                               arrival_time = COALESCE(arrival_time, ?)
                               WHERE run_id = ? AND booking_id = ?""",
                            (item.get("guest_name") or item.get("guest"), raw_type,
                             int(step_free), comment, parsed.model_dump_json(), hotel_time,
                             item.get("arrival_time"), run_id, bid),
                        )
                        continue

                conn.execute(
                    """
                    INSERT INTO bookings (
                        run_id, booking_id, guest_name, room_type, status, assigned_room,
                        check_in_time, check_out_time, arrival_time, arrival_deadline,
                        step_free, comment, parsed_requirements_json, last_event_seq,
                        last_event_time, source_updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)
                    ON CONFLICT(run_id, booking_id) DO UPDATE SET
                        guest_name = excluded.guest_name,
                        room_type = excluded.room_type,
                        status = excluded.status,
                        assigned_room = COALESCE(excluded.assigned_room, bookings.assigned_room),
                        check_in_time = COALESCE(excluded.check_in_time, bookings.check_in_time),
                        check_out_time = COALESCE(excluded.check_out_time, bookings.check_out_time),
                        step_free = excluded.step_free,
                        comment = excluded.comment,
                        parsed_requirements_json = excluded.parsed_requirements_json,
                        source_updated_at = excluded.source_updated_at
                    """,
                    (
                        run_id,
                        bid,
                        str(item.get("guest_name") or item.get("guest") or "Guest"),
                        raw_type,
                        raw_status,
                        int(assigned_room) if assigned_room else None,
                        item.get("check_in_time"),
                        item.get("check_out_time") or item.get("checkout_due"),
                        item.get("arrival_time"),
                        item.get("arrival_deadline"),
                        1 if step_free else 0,
                        comment,
                        parsed.model_dump_json(),
                        hotel_time,
                    ),
                )

    def persist_event_page_tx(
        self,
        run_id: str,
        events_payload: list[dict[str, Any]],
        next_cursor: Optional[str],
        hotel_time: Optional[str],
    ) -> int:
        """
        Persist an event page, derived state updates, and cursor advancement in ONE transaction.
        Deduplicates by (run_id, event_id). Returns count of newly applied events.
        """
        applied = 0
        now_iso = _utc_now_iso()
        with self.transaction() as conn:
            run_row = conn.execute(
                "SELECT last_event_seq FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            seq = int(run_row["last_event_seq"]) if run_row else 0

            for ev in events_payload:
                event_id = str(ev.get("event_id") or ev.get("id") or "")
                if not event_id:
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM events WHERE run_id = ? AND event_id = ?",
                    (run_id, event_id),
                ).fetchone()
                if exists is not None:
                    continue

                seq += 1
                ev_type = str(ev.get("type") or ev.get("event_type") or "unknown")
                ev_time = str(ev.get("occurred_at") or ev.get("hotel_time") or hotel_time or now_iso)
                conn.execute(
                    """
                    INSERT INTO events (run_id, event_id, seq, event_type, hotel_time, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (run_id, event_id, seq, ev_type, ev_time, json.dumps(ev), now_iso),
                )
                self._apply_event_in_tx(conn, run_id, seq, ev_type, ev_time, ev)
                applied += 1

            conn.execute(
                """
                UPDATE runs SET
                    event_cursor = COALESCE(?, event_cursor),
                    last_event_seq = ?,
                    hotel_time = COALESCE(?, hotel_time),
                    updated_at = ?
                WHERE run_id = ?
                """,
                (next_cursor, seq, hotel_time, now_iso, run_id),
            )
        return applied

    def _apply_event_in_tx(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        seq: int,
        ev_type: str,
        ev_time: str,
        ev: dict[str, Any],
    ) -> None:
        if isinstance(ev.get("payload"), dict):
            payload = ev["payload"]
        elif isinstance(ev.get("data"), dict):
            payload = ev["data"]
        else:
            payload = ev
        t = ev_type.lower()
        if t in ("booking.changed", "booking.updated") and isinstance(payload.get("changes"), dict):
            payload = {**payload, **payload["changes"], "booking_id": payload.get("booking_id")}

        if t in ("day.started", "hotel.opened"):
            conn.execute("UPDATE runs SET day_started = 1 WHERE run_id = ?", (run_id,))
        elif t in ("day.ended", "hotel.closed"):
            score = payload.get("score") or payload.get("official_score")
            conn.execute(
                "UPDATE runs SET day_ended = 1, official_score_json = COALESCE(?, official_score_json) WHERE run_id = ?",
                (json.dumps(score) if score is not None else None, run_id),
            )
        elif t in ("guest.arrived", "booking.arrived", "arrival"):
            bid = str(payload.get("booking_id") or "")
            if bid:
                deadline = to_iso_utc(add_hotel_minutes(ev_time, ARRIVAL_WAIT_LIMIT_MIN))
                comment = str(payload.get("comment") or "")
                step_free = bool(payload.get("step_free", False))
                parsed = parse_booking_comment(comment, step_free_flag=step_free)
                existing = conn.execute(
                    "SELECT comment, step_free, parsed_requirements_json FROM bookings WHERE run_id = ? AND booking_id = ?",
                    (run_id, bid),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO bookings (
                            run_id, booking_id, guest_name, room_type, status,
                            arrival_time, arrival_deadline, step_free, comment,
                            parsed_requirements_json, last_event_seq, last_event_time
                        ) VALUES (?, ?, ?, ?, 'waiting', ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            run_id,
                            bid,
                            str(payload.get("guest_name") or payload.get("guest") or "Guest"),
                            str(payload.get("room_type") or "single").lower(),
                            ev_time,
                            deadline,
                            1 if step_free else 0,
                            comment,
                            parsed.model_dump_json(),
                            seq,
                            ev_time,
                        ),
                    )
                else:
                    merged_comment = comment or existing["comment"]
                    merged_sf = step_free or bool(existing["step_free"])
                    merged_parsed = parse_booking_comment(merged_comment, step_free_flag=merged_sf)
                    conn.execute(
                        """
                        UPDATE bookings SET
                            status = CASE WHEN status IN ('cancelled','checked_out','checked_in','walked')
                                          THEN status ELSE 'waiting' END,
                            arrival_time = COALESCE(arrival_time, ?),
                            arrival_deadline = ?,
                            step_free = ?,
                            comment = ?,
                            parsed_requirements_json = ?,
                            last_event_seq = ?,
                            last_event_time = ?
                        WHERE run_id = ? AND booking_id = ?
                        """,
                        (
                            ev_time,
                            deadline,
                            1 if merged_sf else 0,
                            merged_comment,
                            merged_parsed.model_dump_json(),
                            seq,
                            ev_time,
                            run_id,
                            bid,
                        ),
                    )

        elif t in ("booking.cancelled", "guest.cancelled"):
            bid = str(payload.get("booking_id") or "")
            if bid:
                conn.execute(
                    """
                    INSERT INTO bookings (
                        run_id, booking_id, guest_name, room_type, status,
                        step_free, comment, parsed_requirements_json, last_event_seq, last_event_time
                    ) VALUES (?, ?, ?, ?, 'cancelled', 0, '', '{}', ?, ?)
                    ON CONFLICT(run_id, booking_id) DO UPDATE SET
                        status = 'cancelled',
                        last_event_seq = excluded.last_event_seq,
                        last_event_time = excluded.last_event_time
                    """,
                    (
                        run_id,
                        bid,
                        str(payload.get("guest_name") or payload.get("guest") or "Guest"),
                        str(payload.get("room_type") or "single").lower(),
                        seq,
                        ev_time,
                    ),
                )

        elif t in ("booking.changed", "booking.updated", "booking.created"):
            bid = str(payload.get("booking_id") or "")
            if bid:
                comment = payload.get("comment")
                existing = conn.execute(
                    "SELECT * FROM bookings WHERE run_id = ? AND booking_id = ?",
                    (run_id, bid),
                ).fetchone()
                if existing is None:
                    sf = bool(payload.get("step_free", False))
                    c_str = str(comment or "")
                    conn.execute(
                        """
                        INSERT INTO bookings (
                            run_id, booking_id, guest_name, room_type, status,
                            step_free, comment, parsed_requirements_json, last_event_seq, last_event_time
                        ) VALUES (?, ?, ?, ?, 'expected', ?, ?, ?, ?, ?)
                        """,
                        (
                            run_id,
                            bid,
                            str(payload.get("guest_name") or payload.get("guest") or "Guest"),
                            str(payload.get("room_type") or "single").lower(),
                            1 if sf else 0,
                            c_str,
                            parse_booking_comment(c_str, step_free_flag=sf).model_dump_json(),
                            seq,
                            ev_time,
                        ),
                    )
                elif existing["status"] != "cancelled":
                    sf = bool(payload.get("step_free", bool(existing["step_free"])))
                    c_str = str(comment) if comment is not None else existing["comment"]
                    rt = str(payload.get("room_type") or existing["room_type"]).lower()
                    new_status = (
                        normalize_booking_status(payload["status"]).value
                        if payload.get("status")
                        else existing["status"]
                    )
                    new_arrival = payload.get("arrival_time") or existing["arrival_time"]
                    new_room = (
                        int(payload["room"])
                        if payload.get("room") is not None
                        else existing["assigned_room"]
                    )
                    conn.execute(
                        """
                        UPDATE bookings SET
                            room_type = ?,
                            status = ?,
                            assigned_room = ?,
                            arrival_time = ?,
                            step_free = ?,
                            comment = ?,
                            parsed_requirements_json = ?,
                            last_event_seq = ?,
                            last_event_time = ?
                        WHERE run_id = ? AND booking_id = ?
                        """,
                        (
                            rt,
                            new_status,
                            new_room,
                            new_arrival,
                            1 if sf else 0,
                            c_str,
                            parse_booking_comment(c_str, step_free_flag=sf).model_dump_json(),
                            seq,
                            ev_time,
                            run_id,
                            bid,
                        ),
                    )

        elif t in ("guest.checked_in", "room.assigned", "booking.assigned"):
            bid = str(payload.get("booking_id") or "")
            rn = payload.get("room") or payload.get("room_number")
            if bid and rn:
                rn_int = int(rn)
                # Clear previous room if this was a move
                prev = conn.execute(
                    "SELECT assigned_room FROM bookings WHERE run_id = ? AND booking_id = ?",
                    (run_id, bid),
                ).fetchone()
                if prev and prev["assigned_room"] and prev["assigned_room"] != rn_int:
                    conn.execute(
                        """
                        UPDATE rooms SET occupied = 0, occupant_booking_id = NULL, dirty = 1
                        WHERE run_id = ? AND room_number = ?
                        """,
                        (run_id, prev["assigned_room"]),
                    )
                conn.execute(
                    """
                    UPDATE bookings SET
                        status = 'checked_in',
                        assigned_room = ?,
                        check_in_time = COALESCE(check_in_time, ?),
                        last_event_seq = ?,
                        last_event_time = ?
                    WHERE run_id = ? AND booking_id = ?
                    """,
                    (rn_int, ev_time, seq, ev_time, run_id, bid),
                )
                conn.execute(
                    """
                    UPDATE rooms SET occupied = 1, occupant_booking_id = ?
                    WHERE run_id = ? AND room_number = ?
                    """,
                    (bid, run_id, rn_int),
                )

        elif t in ("guest.checked_out", "checkout"):
            bid = str(payload.get("booking_id") or "")
            rn = payload.get("room") or payload.get("room_number")
            if bid:
                if not rn:
                    row = conn.execute(
                        "SELECT assigned_room FROM bookings WHERE run_id = ? AND booking_id = ?",
                        (run_id, bid),
                    ).fetchone()
                    rn = row["assigned_room"] if row else None
                conn.execute(
                    """
                    UPDATE bookings SET
                        status = 'checked_out',
                        check_out_time = ?,
                        last_event_seq = ?,
                        last_event_time = ?
                    WHERE run_id = ? AND booking_id = ?
                    """,
                    (ev_time, seq, ev_time, run_id, bid),
                )
            if rn:
                rn_int = int(rn)
                conn.execute(
                    """
                    UPDATE rooms SET occupied = 0, occupant_booking_id = NULL, dirty = 1
                    WHERE run_id = ? AND room_number = ?
                    """,
                    (run_id, rn_int),
                )
                deadline = to_iso_utc(add_hotel_minutes(ev_time, CLEANING_DEADLINE_MIN))
                job_id = f"clean-{rn_int}-{seq}"
                existing_job = conn.execute(
                    """
                    SELECT 1 FROM cleaning_jobs
                    WHERE run_id = ? AND room_number = ? AND status IN ('pending', 'dispatched', 'in_progress')
                    """,
                    (run_id, rn_int),
                ).fetchone()
                if not existing_job:
                    conn.execute(
                        """
                        INSERT INTO cleaning_jobs (
                            run_id, job_id, room_number, reason, created_at, deadline_at, status
                        ) VALUES (?, ?, ?, 'Post-checkout cleaning', ?, ?, 'pending')
                        """,
                        (run_id, job_id, rn_int, ev_time, deadline),
                    )

        elif t in ("guest.walked", "booking.walked", "guest.left"):
            bid = str(payload.get("booking_id") or "")
            if bid:
                conn.execute(
                    """
                    UPDATE bookings SET status = 'walked', last_event_seq = ?, last_event_time = ?
                    WHERE run_id = ? AND booking_id = ?
                    """,
                    (seq, ev_time, run_id, bid),
                )

        elif t in ("cleaning.started",):
            rn = payload.get("room") or payload.get("room_number")
            if rn:
                rn_int = int(rn)
                conn.execute(
                    "UPDATE rooms SET cleaner_active = 1 WHERE run_id = ? AND room_number = ?",
                    (run_id, rn_int),
                )
                conn.execute(
                    """
                    UPDATE cleaning_jobs SET status = 'in_progress', started_at = COALESCE(started_at, ?)
                    WHERE run_id = ? AND room_number = ? AND status IN ('pending', 'dispatched')
                    """,
                    (ev_time, run_id, rn_int),
                )

        elif t in ("cleaning.finished",):
            rn = payload.get("room") or payload.get("room_number")
            if rn:
                rn_int = int(rn)
                conn.execute(
                    "UPDATE rooms SET dirty = 0, cleaner_active = 0 WHERE run_id = ? AND room_number = ?",
                    (run_id, rn_int),
                )
                conn.execute(
                    """
                    UPDATE cleaning_jobs SET status = 'finished', finished_at = ?
                    WHERE run_id = ? AND room_number = ? AND status IN ('pending', 'dispatched', 'in_progress')
                    """,
                    (ev_time, run_id, rn_int),
                )

        elif t in ("repair.started",):
            rn = payload.get("room") or payload.get("room_number")
            if rn:
                rn_int = int(rn)
                conn.execute(
                    "UPDATE rooms SET repair_active = 1 WHERE run_id = ? AND room_number = ?",
                    (run_id, rn_int),
                )
                conn.execute(
                    """
                    UPDATE repairs SET status = 'in_progress', started_at = COALESCE(started_at, ?)
                    WHERE run_id = ? AND room_number = ? AND status IN ('pending', 'dispatched')
                    """,
                    (ev_time, run_id, rn_int),
                )

        elif t in ("repair.finished",):
            rn = payload.get("room") or payload.get("room_number")
            if rn:
                rn_int = int(rn)
                conn.execute(
                    "UPDATE rooms SET repair_active = 0 WHERE run_id = ? AND room_number = ?",
                    (run_id, rn_int),
                )
                conn.execute(
                    """UPDATE action_intents SET status = 'confirmed'
                       WHERE run_id = ? AND action_type = 'repair'
                       AND status IN ('in_flight', 'uncertain')
                       AND CAST(json_extract(payload_json, '$.room') AS INTEGER) = ?""",
                    (run_id, rn_int),
                )
                conn.execute(
                    """
                    UPDATE repairs SET status = 'finished', finished_at = ?
                    WHERE run_id = ? AND room_number = ? AND status IN ('pending', 'dispatched', 'in_progress')
                    """,
                    (ev_time, run_id, rn_int),
                )

        elif t in ("message.received", "guest.message", "message"):
            mid = str(payload.get("message_id") or payload.get("id") or f"msg-{seq}")
            bid = payload.get("booking_id")
            rn = payload.get("room") or payload.get("room_number")
            msg_guest_name = payload.get("guest_name") or payload.get("guest")
            if bid:
                b_row = conn.execute(
                    "SELECT assigned_room, guest_name FROM bookings WHERE run_id = ? AND booking_id = ?",
                    (run_id, str(bid)),
                ).fetchone()
                if b_row:
                    if not rn:
                        rn = b_row["assigned_room"]
                    if not msg_guest_name and b_row["guest_name"]:
                        msg_guest_name = b_row["guest_name"]
                if not rn:
                    r_row = conn.execute(
                        "SELECT room_number FROM rooms WHERE run_id = ? AND occupant_booking_id = ?",
                        (run_id, str(bid)),
                    ).fetchone()
                    if r_row:
                        rn = r_row["room_number"]
            text = str(payload.get("text") or payload.get("message") or "")
            cls = classify_message(text)
            deadline_min = SAFETY_REPLY_DEADLINE_MIN if cls.is_safety_urgent else REPLY_DEADLINE_MIN
            deadline_at = to_iso_utc(add_hotel_minutes(ev_time, deadline_min))

            conn.execute(
                """
                INSERT OR IGNORE INTO messages (
                    run_id, message_id, booking_id, guest_name, room_number, text,
                    received_at, deadline_at, topics_json, escalate, replied
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    run_id,
                    mid,
                    str(bid) if bid else None,
                    msg_guest_name,
                    int(rn) if rn else None,
                    text,
                    ev_time,
                    deadline_at,
                    json.dumps(cls.topics),
                    1 if cls.escalate else 0,
                ),
            )
            if cls.needs_repair and rn:
                rn_int = int(rn)
                fault_key = cls.fault_key or "general_maintenance"
                # Consolidate active repair for same room + fault_key
                existing_rep = conn.execute(
                    """
                    SELECT 1 FROM repairs
                    WHERE run_id = ? AND room_number = ? AND fault_key = ?
                      AND status IN ('pending', 'dispatched', 'in_progress')
                    """,
                    (run_id, rn_int, fault_key),
                ).fetchone()
                if not existing_rep:
                    rep_deadline = to_iso_utc(add_hotel_minutes(ev_time, REPAIR_DEADLINE_MIN))
                    conn.execute(
                        """
                        INSERT INTO repairs (
                            run_id, repair_id, room_number, booking_id, fault_key,
                            description, reported_at, deadline_at, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                        """,
                        (
                            run_id,
                            f"rep-{rn_int}-{seq}",
                            rn_int,
                            str(bid) if bid else None,
                            fault_key,
                            cls.fault_description or text[:120],
                            ev_time,
                            rep_deadline,
                        ),
                    )

        elif t in ("notice.received", "notice", "hotel.notice"):
            nid = str(payload.get("notice_id") or payload.get("id") or f"notice-{seq}")
            text = str(payload.get("text") or payload.get("notice") or "")
            rooms_list = self._load_rooms_conn(conn, run_id)
            bookings_list = self._load_bookings_conn(conn, run_id)
            parsed_notice = parse_notice(nid, text, ev_time, rooms_list, bookings_list)
            conn.execute(
                """
                INSERT OR IGNORE INTO notices (
                    run_id, notice_id, original_text, received_at, deadline_at,
                    status, completion_condition, unresolved_detail,
                    affected_rooms_json, affected_floors_json, actions_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    nid,
                    parsed_notice.original_text,
                    parsed_notice.received_at,
                    parsed_notice.deadline_at,
                    parsed_notice.status,
                    parsed_notice.completion_condition,
                    parsed_notice.unresolved_detail,
                    json.dumps(parsed_notice.affected_rooms),
                    json.dumps(parsed_notice.affected_floors),
                    json.dumps([a.model_dump() for a in parsed_notice.actions]),
                ),
            )
            # Apply room restrictions immediately (with optional finite release time, e.g. "for one hour")
            release_at = extract_notice_release_at(text, parsed_notice.deadline_at)
            for rn in parsed_notice.affected_rooms:
                conn.execute(
                    """
                    UPDATE rooms SET restriction_reason = ?, restricted_until = ?
                    WHERE run_id = ? AND room_number = ?
                    """,
                    (f"Notice {nid}: {text[:80]}", release_at, run_id, rn),
                )

    def get_action_intent(self, run_id: str, intent_id: str) -> ActionIntent:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM action_intents WHERE run_id = ? AND intent_id = ?",
                (run_id, intent_id),
            ).fetchone()
        if row is None:
            raise LookupError(f"Unknown action {intent_id} in run {run_id}")
        return self._row_to_intent(row)

    def record_action_intent(
        self,
        *,
        run_id: str,
        action_type: ActionType,
        source: ActionSource,
        priority: int,
        target_key: str,
        payload: dict[str, Any],
        reason: str,
        hotel_time: Optional[str],
        status: ActionStatus = ActionStatus.PENDING,
    ) -> str:
        intent_id = f"int-{uuid.uuid4().hex[:12]}"
        now = _utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO action_intents (
                    intent_id, run_id, action_type, source, priority, target_key,
                    payload_json, reason, status, created_at_hotel, updated_at, attempt_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    intent_id,
                    run_id,
                    action_type.value,
                    source.value,
                    priority,
                    target_key,
                    json.dumps(payload),
                    reason,
                    status.value,
                    hotel_time,
                    now,
                ),
            )
        return intent_id

    def update_action_intent(
        self,
        intent_id: str,
        *,
        status: ActionStatus,
        http_status: Optional[int] = None,
        uncertainty_detail: Optional[str] = None,
        increment_attempt: bool = False,
    ) -> None:
        now = _utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE action_intents SET
                    status = ?,
                    http_status = COALESCE(?, http_status),
                    uncertainty_detail = COALESCE(?, uncertainty_detail),
                    attempt_count = attempt_count + ?,
                    updated_at = ?
                WHERE intent_id = ?
                """,
                (
                    status.value,
                    http_status,
                    uncertainty_detail,
                    1 if increment_attempt else 0,
                    now,
                    intent_id,
                ),
            )

    def add_decision(
        self,
        *,
        run_id: str,
        hotel_time: Optional[str],
        category: str,
        trigger: str,
        summary: str,
        reason: str,
        details: Optional[dict[str, Any]] = None,
        intent_id: Optional[str] = None,
    ) -> str:
        decision_id = f"dec-{uuid.uuid4().hex[:12]}"
        now = _utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO decisions (
                    decision_id, run_id, hotel_time, category, trigger, summary,
                    reason, details_json, intent_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision_id,
                    run_id,
                    hotel_time,
                    category,
                    trigger,
                    summary,
                    reason,
                    json.dumps(details or {}),
                    intent_id,
                    now,
                ),
            )
        return decision_id

    def recover_unsent_actions(self, run_id: str) -> None:
        # No POST can precede the durable in_flight transition. Replan from current facts.
        with self.transaction() as conn:
            conn.execute(
                """UPDATE action_intents SET status = 'rejected',
                   uncertainty_detail = 'Unsent at restart. Replanning from current state.'
                   WHERE run_id = ? AND source = ? AND status = 'pending'""",
                (run_id, ActionSource.AUTO.value),
            )

    def get_pending_manual_intents(self, run_id: str) -> list[ActionIntent]:
        with self.readonly() as conn:
            rows = conn.execute(
                """
                SELECT * FROM action_intents
                WHERE run_id = ? AND source = 'manual' AND status = 'pending'
                ORDER BY priority ASC, updated_at ASC
                """,
                (run_id,),
            ).fetchall()
            return [self._row_to_intent(r) for r in rows]

    def get_uncertain_intents(self, run_id: str) -> list[ActionIntent]:
        with self.readonly() as conn:
            rows = conn.execute(
                """
                SELECT * FROM action_intents
                WHERE run_id = ? AND status IN ('in_flight', 'uncertain')
                ORDER BY updated_at ASC
                """,
                (run_id,),
            ).fetchall()
            return [self._row_to_intent(r) for r in rows]

    def has_active_intent(self, run_id: str, action_type: ActionType, target_key: str) -> bool:
        with self.readonly() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM action_intents
                WHERE run_id = ? AND action_type = ? AND target_key = ?
                  AND status IN ('pending', 'in_flight', 'uncertain')
                """,
                (run_id, action_type.value, target_key),
            ).fetchone()
            return row is not None

    def mark_missing_message(self, run_id: str, message_id: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """UPDATE messages SET reply_status = 'not_found'
                   WHERE run_id = ? AND message_id = ? AND replied = 0""",
                (run_id, message_id),
            )

    def mark_message_replied(
        self, run_id: str, message_id: str, reply_text: str, reply_status: str
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE messages SET replied = 1, reply_text = ?, reply_status = ?
                WHERE run_id = ? AND message_id = ?
                """,
                (reply_text, reply_status, run_id, message_id),
            )

    def mark_cleaning_dispatched(self, run_id: str, job_id: str, hotel_time: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE cleaning_jobs SET status = 'dispatched', started_at = COALESCE(started_at, ?)
                WHERE run_id = ? AND job_id = ?
                """,
                (hotel_time, run_id, job_id),
            )

    def mark_repair_dispatched(self, run_id: str, repair_id: str, hotel_time: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE repairs SET status = 'dispatched', started_at = COALESCE(started_at, ?)
                WHERE run_id = ? AND repair_id = ?
                """,
                (hotel_time, run_id, repair_id),
            )

    def update_notice_status(
        self, run_id: str, notice_id: str, status: str, actions: list[dict[str, Any]]
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE notices SET status = ?, actions_json = ?
                WHERE run_id = ? AND notice_id = ?
                """,
                (status, json.dumps(actions), run_id, notice_id),
            )

    def _load_rooms_conn(self, conn: sqlite3.Connection, run_id: str) -> list[RoomState]:
        rows = conn.execute(
            "SELECT * FROM rooms WHERE run_id = ? ORDER BY room_number ASC", (run_id,)
        ).fetchall()
        return [
            RoomState(
                room_number=r["room_number"],
                floor=r["floor"],
                room_type=RoomType(r["room_type"]),
                occupied=bool(r["occupied"]),
                dirty=bool(r["dirty"]),
                cleaner_active=bool(r["cleaner_active"]),
                repair_active=bool(r["repair_active"]),
                occupant_booking_id=r["occupant_booking_id"],
                restriction_reason=r["restriction_reason"],
                restricted_until=r["restricted_until"],
                last_observed_at=r["last_observed_at"],
            )
            for r in rows
        ]

    def _load_bookings_conn(self, conn: sqlite3.Connection, run_id: str) -> list[BookingState]:
        rows = conn.execute(
            "SELECT * FROM bookings WHERE run_id = ? ORDER BY booking_id ASC", (run_id,)
        ).fetchall()
        return [
            BookingState(
                booking_id=r["booking_id"],
                guest_name=r["guest_name"],
                room_type=RoomType(r["room_type"]),
                status=normalize_booking_status(r["status"]),
                assigned_room=r["assigned_room"],
                check_in_time=r["check_in_time"],
                check_out_time=r["check_out_time"],
                arrival_time=r["arrival_time"],
                arrival_deadline=r["arrival_deadline"],
                step_free=bool(r["step_free"]),
                comment=r["comment"],
                parsed_requirements=ParsedRequirements.model_validate_json(
                    r["parsed_requirements_json"]
                ),
                last_event_seq=r["last_event_seq"],
                last_event_time=r["last_event_time"],
            )
            for r in rows
        ]

    @staticmethod
    def _row_to_intent(r: sqlite3.Row) -> ActionIntent:
        return ActionIntent(
            intent_id=r["intent_id"],
            run_id=r["run_id"],
            action_type=ActionType(r["action_type"]),
            source=ActionSource(r["source"]),
            priority=r["priority"],
            target_key=r["target_key"],
            payload=json.loads(r["payload_json"]),
            reason=r["reason"],
            status=ActionStatus(r["status"]),
            uncertainty_detail=r["uncertainty_detail"],
            http_status=r["http_status"],
            created_at_hotel=r["created_at_hotel"],
            updated_at=r["updated_at"],
            attempt_count=r["attempt_count"],
        )

    def get_dashboard_snapshot(self, run_id: str) -> DashboardSnapshot:
        with self.readonly() as conn:
            run_row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if run_row is None:
                raise KeyError(f"Run '{run_id}' not found")

            lock_row = conn.execute(
                "SELECT * FROM worker_locks WHERE run_id = ?", (run_id,)
            ).fetchone()
            hb_age: Optional[float] = None
            if lock_row is not None:
                hb_dt = datetime.fromisoformat(lock_row["heartbeat_at"].replace("Z", "+00:00"))
                hb_age = round((datetime.now(timezone.utc) - hb_dt).total_seconds(), 1)
                lifecycle = WorkerLifecycle(lock_row["lifecycle"])
                if hb_age > 15.0 and lifecycle in (WorkerLifecycle.ARMED, WorkerLifecycle.RUNNING):
                    lifecycle = WorkerLifecycle.STOPPED
                worker_health = WorkerHealth(
                    run_id=run_id,
                    worker_id=lock_row["worker_id"],
                    pid=lock_row["pid"],
                    lifecycle=lifecycle,
                    heartbeat_at=lock_row["heartbeat_at"],
                    heartbeat_age_sec=hb_age,
                    upstream_connected=bool(lock_row["upstream_connected"]),
                    last_poll_at=lock_row["last_poll_at"],
                    last_error=lock_row["last_error"],
                )
            else:
                worker_health = WorkerHealth(run_id=run_id, lifecycle=WorkerLifecycle.STOPPED)

            rooms = self._load_rooms_conn(conn, run_id)
            bookings = self._load_bookings_conn(conn, run_id)

            msg_rows = conn.execute(
                "SELECT * FROM messages WHERE run_id = ? ORDER BY received_at DESC", (run_id,)
            ).fetchall()
            messages = [
                MessageState(
                    message_id=m["message_id"],
                    booking_id=m["booking_id"],
                    guest_name=m["guest_name"],
                    room_number=m["room_number"],
                    text=m["text"],
                    received_at=m["received_at"],
                    deadline_at=m["deadline_at"],
                    topics=json.loads(m["topics_json"]),
                    escalate=bool(m["escalate"]),
                    replied=bool(m["replied"]),
                    reply_text=m["reply_text"],
                    reply_status=m["reply_status"],
                )
                for m in msg_rows
            ]

            rep_rows = conn.execute(
                "SELECT * FROM repairs WHERE run_id = ? ORDER BY deadline_at ASC", (run_id,)
            ).fetchall()
            repairs = [
                RepairJob(
                    repair_id=r["repair_id"],
                    room_number=r["room_number"],
                    booking_id=r["booking_id"],
                    fault_key=r["fault_key"],
                    description=r["description"],
                    reported_at=r["reported_at"],
                    deadline_at=r["deadline_at"],
                    status=r["status"],
                    started_at=r["started_at"],
                    finished_at=r["finished_at"],
                )
                for r in rep_rows
            ]

            clean_rows = conn.execute(
                "SELECT * FROM cleaning_jobs WHERE run_id = ? ORDER BY deadline_at ASC", (run_id,)
            ).fetchall()
            cleaning_jobs = [
                CleaningJob(
                    job_id=c["job_id"],
                    room_number=c["room_number"],
                    reason=c["reason"],
                    created_at=c["created_at"],
                    deadline_at=c["deadline_at"],
                    status=c["status"],
                    started_at=c["started_at"],
                    finished_at=c["finished_at"],
                )
                for c in clean_rows
            ]

            notice_rows = conn.execute(
                "SELECT * FROM notices WHERE run_id = ? ORDER BY received_at DESC", (run_id,)
            ).fetchall()
            notices = [
                NoticeState(
                    notice_id=n["notice_id"],
                    original_text=n["original_text"],
                    received_at=n["received_at"],
                    deadline_at=n["deadline_at"],
                    status=n["status"],
                    completion_condition=n["completion_condition"],
                    unresolved_detail=n["unresolved_detail"],
                    affected_rooms=json.loads(n["affected_rooms_json"]),
                    affected_floors=json.loads(n["affected_floors_json"]),
                    actions=json.loads(n["actions_json"]),
                )
                for n in notice_rows
            ]

            intent_rows = conn.execute(
                "SELECT * FROM action_intents WHERE run_id = ? ORDER BY updated_at DESC LIMIT 100",
                (run_id,),
            ).fetchall()
            action_history = [self._row_to_intent(i) for i in intent_rows]

            dec_rows = conn.execute(
                "SELECT * FROM decisions WHERE run_id = ? ORDER BY created_at DESC LIMIT 100",
                (run_id,),
            ).fetchall()
            decisions = [
                DecisionLog(
                    decision_id=d["decision_id"],
                    run_id=d["run_id"],
                    hotel_time=d["hotel_time"],
                    category=d["category"],
                    trigger=d["trigger"],
                    summary=d["summary"],
                    reason=d["reason"],
                    details=json.loads(d["details_json"]),
                    intent_id=d["intent_id"],
                    created_at=d["created_at"],
                )
                for d in dec_rows
            ]

            hotel_time = run_row["hotel_time"]
            priority_queue = self._build_priority_queue(
                hotel_time=hotel_time,
                bookings=bookings,
                messages=messages,
                repairs=repairs,
                cleaning_jobs=cleaning_jobs,
                notices=notices,
            )

            metrics = LocalMetrics(
                arrivals_assigned=sum(
                    1 for b in bookings if b.assigned_room is not None and b.status != BookingStatus.CANCELLED
                ),
                arrivals_waiting=sum(1 for b in bookings if b.status == BookingStatus.WAITING),
                arrivals_walked=sum(1 for b in bookings if b.status == BookingStatus.WALKED),
                cleanings_completed=sum(1 for c in cleaning_jobs if c.status == "finished"),
                cleanings_overdue=sum(
                    1
                    for c in cleaning_jobs
                    if c.status in ("pending", "dispatched")
                    and hotel_time
                    and hotel_minutes_between(hotel_time, c.deadline_at) < 0
                ),
                replies_sent=sum(1 for m in messages if m.replied),
                safety_replies_sent=sum(1 for m in messages if m.replied and "safety" in m.topics),
                repairs_finished=sum(1 for r in repairs if r.status == "finished"),
                uncertain_actions=sum(1 for a in action_history if a.status == ActionStatus.UNCERTAIN),
                unresolved_items=len(priority_queue),
            )

            official_score = (
                json.loads(run_row["official_score_json"])
                if run_row["official_score_json"]
                else None
            )

            stale_data = bool(
                worker_health.lifecycle == WorkerLifecycle.RUNNING
                and (not worker_health.upstream_connected or (hb_age is not None and hb_age > 10.0))
            )

            return DashboardSnapshot(
                run_id=run_id,
                mode=run_row["mode"],
                hotel_time=hotel_time,
                hotel_hhmm=format_hotel_hhmm(hotel_time),
                day_started=bool(run_row["day_started"]),
                day_ended=bool(run_row["day_ended"]),
                stale_data=stale_data,
                worker=worker_health,
                rooms=rooms,
                bookings=bookings,
                priority_queue=priority_queue,
                messages=messages,
                repairs=repairs,
                cleaning_jobs=cleaning_jobs,
                notices=notices,
                action_history=action_history,
                decisions=decisions,
                local_metrics=metrics,
                official_score=official_score,
            )

    @staticmethod
    def _build_priority_queue(
        *,
        hotel_time: Optional[str],
        bookings: list[BookingState],
        messages: list[MessageState],
        repairs: list[RepairJob],
        cleaning_jobs: list[CleaningJob],
        notices: list[NoticeState],
    ) -> list[PriorityItem]:
        items: list[PriorityItem] = []

        def mins_left(deadline: Optional[str]) -> Optional[float]:
            if not hotel_time or not deadline:
                return None
            return round(hotel_minutes_between(hotel_time, deadline), 1)

        for m in messages:
            if not m.replied:
                is_safety = "safety" in m.topics
                ml = mins_left(m.deadline_at)
                items.append(
                    PriorityItem(
                        item_id=f"msg-{m.message_id}",
                        category="safety_message" if is_safety else "message",
                        urgency_rank=0 if is_safety else 2,
                        title=("SAFETY: " if is_safety else "Message: ") + (m.guest_name or m.message_id),
                        subtitle=m.text[:100],
                        deadline_at=m.deadline_at,
                        minutes_remaining=ml,
                        action_needed="Send escalated safety reply" if is_safety else "Send guest reply",
                        room_number=m.room_number,
                        booking_id=m.booking_id,
                    )
                )

        for b in bookings:
            if b.status == BookingStatus.WAITING:
                ml = mins_left(b.arrival_deadline)
                items.append(
                    PriorityItem(
                        item_id=f"arr-{b.booking_id}",
                        category="arrival",
                        urgency_rank=1,
                        title=f"Waiting Arrival: {b.guest_name} ({b.room_type.value})",
                        subtitle=b.comment or ("Step-free required" if b.step_free else "Standard arrival"),
                        deadline_at=b.arrival_deadline,
                        minutes_remaining=ml,
                        action_needed="Assign suitable clean room",
                        booking_id=b.booking_id,
                    )
                )

        for n in notices:
            if n.status != "verified":
                ml = mins_left(n.deadline_at)
                # Shift notice to top priority when deadline is within 45 min, missing, or needs operator
                notice_rank = 0 if (ml is None or ml <= 45.0 or n.status == "needs_operator") else 1
                items.append(
                    PriorityItem(
                        item_id=f"notice-{n.notice_id}",
                        category="notice",
                        urgency_rank=notice_rank,
                        title=f"Notice ({n.status})",
                        subtitle=n.original_text[:100],
                        deadline_at=n.deadline_at,
                        minutes_remaining=ml,
                        action_needed=n.unresolved_detail or n.completion_condition,
                    )
                )

        for r in repairs:
            if r.status in ("pending", "dispatched", "in_progress"):
                ml = mins_left(r.deadline_at)
                items.append(
                    PriorityItem(
                        item_id=f"rep-{r.repair_id}",
                        category="repair",
                        urgency_rank=3,
                        title=f"Repair Room {r.room_number} ({r.status})",
                        subtitle=r.description,
                        deadline_at=r.deadline_at,
                        minutes_remaining=ml,
                        action_needed="Dispatch repair technician" if r.status == "pending" else "Repair in progress",
                        room_number=r.room_number,
                        booking_id=r.booking_id,
                    )
                )

        for c in cleaning_jobs:
            if c.status in ("pending", "dispatched", "in_progress"):
                ml = mins_left(c.deadline_at)
                items.append(
                    PriorityItem(
                        item_id=f"clean-{c.job_id}",
                        category="cleaning",
                        urgency_rank=4,
                        title=f"Clean Room {c.room_number} ({c.status})",
                        subtitle=c.reason,
                        deadline_at=c.deadline_at,
                        minutes_remaining=ml,
                        action_needed="Dispatch cleaner" if c.status == "pending" else "Cleaning in progress",
                        room_number=c.room_number,
                    )
                )

        items.sort(
            key=lambda x: (
                x.urgency_rank,
                x.minutes_remaining if x.minutes_remaining is not None else 9999.0,
                x.item_id,
            )
        )
        return items
