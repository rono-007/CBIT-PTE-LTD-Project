from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
for rel in ("packages/hotel_core/src", "apps/worker/src", "apps/api/src", "apps/simulator/src"):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

from hotel_core.config import HotelMode, Settings
from hotel_core.db import HotelDatabase
from hotel_core.models import BookingStatus
from hotel_simulator.engine import HotelSimulatorEngine
from hotel_worker.worker import HotelWorker


class _SimUpstreamBridge:
    """In-process bridge from UpstreamClient interface to HotelSimulatorEngine."""

    def __init__(self, sim: HotelSimulatorEngine) -> None:
        self.sim = sim

    def get_status(self) -> dict[str, Any]:
        return self.sim.get_status()

    def get_rooms(self) -> dict[str, Any]:
        return self.sim.get_rooms()

    def get_bookings(self) -> dict[str, Any]:
        return self.sim.get_bookings()

    def get_events(self, after: Optional[str] = None) -> dict[str, Any]:
        return self.sim.get_events(after=after)

    def post_assign(self, booking_id: str, room: int) -> dict[str, Any]:
        code, data = self.sim.post_assign(booking_id, room)
        if code >= 400:
            raise RuntimeError(f"Sim assign failed {code}: {data}")
        return data

    def post_clean(self, room: int) -> dict[str, Any]:
        code, data = self.sim.post_clean(room)
        if code >= 400:
            raise RuntimeError(f"Sim clean failed {code}: {data}")
        return data

    def post_repair(self, room: int) -> dict[str, Any]:
        code, data = self.sim.post_repair(room)
        if code >= 400:
            raise RuntimeError(f"Sim repair failed {code}: {data}")
        return data

    def post_reply(self, message_id: str, text: str, topics: list[str], escalate: bool) -> dict[str, Any]:
        code, data = self.sim.post_reply(message_id, text, topics, escalate)
        if code >= 400:
            raise RuntimeError(f"Sim reply failed {code}: {data}")
        return data


class EndToEndSimulatorDayTest(unittest.TestCase):
    def test_full_simulator_day_06_to_22(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "e2e.db")
            cfg = Settings(
                hotel_mode=HotelMode.SIMULATOR,
                run_id="e2e-sim-day",
                hotel_db_path=db_path,
                worker_auto_engage=True,
            )
            db = HotelDatabase(db_path)
            sim = HotelSimulatorEngine(acceleration=0.0, enforce_rate_limit=False)
            bridge = _SimUpstreamBridge(sim)
            worker = HotelWorker(cfg, db=db, upstream=bridge)  # type: ignore[arg-type]
            worker.arm()

            # Step through 06:00 -> 22:00 in 15-minute hotel increments
            for _ in range(66):
                worker.step_once()
                sim.advance_minutes(15)
            worker.step_once()

            snap = db.get_dashboard_snapshot("e2e-sim-day")
            self.assertTrue(snap.day_ended)
            self.assertEqual(snap.hotel_hhmm, "22:00")
            # Zero walked guests
            self.assertEqual(snap.local_metrics.arrivals_walked, 0)
            # B005 cancellation preserved
            b5 = next(b for b in snap.bookings if b.booking_id == "B005")
            self.assertEqual(b5.status, BookingStatus.CANCELLED)
            # B002 step-free got floor 1
            b2 = next(b for b in snap.bookings if b.booking_id == "B002")
            self.assertEqual((b2.assigned_room or 0) // 100, 1)
            # Both messages replied, M001 escalated as safety (not refund)
            self.assertEqual(snap.local_metrics.replies_sent, 2)
            m1 = next(m for m in snap.messages if m.message_id == "M001")
            self.assertTrue(m1.replied)
            self.assertTrue(m1.escalate)
            self.assertIn("safety", m1.topics)
            self.assertNotIn("refund", m1.topics)
            # Floor 3 notice verified/evacuated (no floor 3 rooms occupied)
            floor3_occ = [r for r in snap.rooms if r.floor == 3 and r.occupied]
            self.assertEqual(len(floor3_occ), 0)
            # Dirty rooms cleaned
            self.assertGreaterEqual(snap.local_metrics.cleanings_completed, 2)


if __name__ == "__main__":
    unittest.main()
