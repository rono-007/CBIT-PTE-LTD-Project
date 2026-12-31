"""Additional regression cases for hotel rules and recovery."""
import tempfile
import unittest
from pathlib import Path
from time import perf_counter

from test_regressions import (
    _MockUpstream, HotelDatabase, HotelWorker, HotelMode, Settings,
    allocate_arrivals, parse_booking_comment, classify_message,
    ActionType, ActionSource, UpstreamError,
)


class Readiness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "audit.db")
        self.db = HotelDatabase(path)
        self.db.ensure_run("audit", "simulator", "http://127.0.0.1:8010/api/hotel/v1")
        self.mock = _MockUpstream()
        cfg = Settings(hotel_mode=HotelMode.SIMULATOR, run_id="audit", hotel_db_path=path)
        self.worker = HotelWorker(cfg, db=self.db, upstream=self.mock)
        self.seq = 0

    def event(self, kind, **data):
        self.seq += 1
        event = dict(event_id=str(self.seq), type=kind, data=data, occurred_at="10:00")
        self.db.persist_event_page_tx("audit", [event], str(self.seq), "10:00")

    def snapshot(self):
        return self.db.get_dashboard_snapshot("audit")

    def rooms(self, free):
        rows = [dict(room=r.room_number, clean=True, cleaner_inside=False,
                     occupied_by=None if r.room_number in free else "busy")
                for r in self.snapshot().rooms]
        self.db.merge_rooms_snapshot("audit", rows, "10:00")
        self.mock.rooms_data = rows

    def test_unobserved_rooms(self):
        self.event("guest.arrived", booking_id="Z", guest="Zoe")
        self.worker._run_autonomous_policy("10:01")
        self.assertEqual(self.mock.calls, [])

    def test_full_capacity(self):
        self.rooms(range(101, 406))
        for i, room in enumerate(self.snapshot().rooms):
            self.event("guest.arrived", booking_id=str(i), guest=f"Guest {i}",
                       room_type=room.room_type.value, step_free=room.floor == 1)
        snap = self.snapshot()
        start = perf_counter()
        result = allocate_arrivals(snap.bookings, snap.rooms)
        print(f"Full capacity: {len(result)} assigned in {perf_counter()-start:.4f}s")
        self.assertEqual(len({decision.room_number for decision in result}), 20)
        self.assertEqual(len({decision.booking_id for decision in result}), 20)

    def test_burst(self):
        self.rooms(range(101, 406))
        for i in range(9):
            self.event("guest.arrived", booking_id=str(i), guest=f"Guest {i}")
        snap = self.snapshot()
        start = perf_counter()
        result = allocate_arrivals(snap.bookings, snap.rooms)
        print(f"Nine arrivals, 20 free rooms: {len(result)} assigned in {perf_counter()-start:.3f}s")
        self.assertEqual(len(result), 9)

    def test_individual_exclusions(self):
        self.rooms({101, 201})
        self.event("guest.arrived", booking_id="A", guest="Alex")
        self.event("guest.arrived", booking_id="B", guest="Bob", step_free=True)
        self.worker._unknown_tried_rooms["A"] = {101}
        self.worker._run_autonomous_policy("10:01")
        self.assertIn(("post_assign", ("B", 101)), self.mock.calls)

    def test_expired_wait(self):
        self.rooms({201})
        self.event("guest.arrived", booking_id="A", guest="Alex")
        self.worker._run_autonomous_policy("10:31")
        self.assertFalse([c for c in self.mock.calls if c[0] == "post_assign"])

    def test_floor_only(self):
        self.rooms({101, 201})
        self.event("guest.arrived", booking_id="A", guest="Alex", comment="First floor only.")
        snap = self.snapshot()
        self.assertEqual(allocate_arrivals(snap.bookings, snap.rooms)[0].room_number, 101)

    def test_lower_bound(self):
        req = parse_booking_comment("Nothing below the third floor.")
        self.assertEqual(set(req.forbidden_floors), {1, 2})

    def test_stale_snapshot(self):
        self.event("booking.changed", booking_id="A", room_type="family")
        self.db.merge_bookings_snapshot("audit", [dict(booking_id="A", guest="Alex",
                                                       room_type="single")], "10:01")
        self.assertEqual(self.snapshot().bookings[0].room_type.value, "family")

    def test_late_comment(self):
        self.event("booking.created", booking_id="A", guest="Alex")
        self.db.merge_bookings_snapshot("audit", [dict(booking_id="A", guest="Alex",
                                                       comment="I need step-free access")], "10:01")
        self.assertTrue(self.snapshot().bookings[0].parsed_requirements.step_free_required)

    def test_cleaner_read_failure(self):
        self.db.merge_rooms_snapshot("audit", [dict(room=201, clean=False, occupied_by=None, cleaner_inside=False)], "10:00")
        self.db.record_action_intent(run_id="audit", action_type=ActionType.CLEAN,
            source=ActionSource.AUTO, priority=20, target_key="clean:201",
            payload={"room": 201}, reason="checkout", hotel_time="10:00")
        def unavailable():
            raise UpstreamError("timeout")
        self.mock.get_rooms = unavailable
        self.worker.dispatcher.dispatch_intent(self.snapshot().action_history[0])
        self.assertNotIn(("post_clean", 201), self.mock.calls)

    def test_refund_negation(self):
        self.assertFalse(classify_message("I don’t want a refund. What time is breakfast?").escalate)

    def test_notice_exception(self):
        self.rooms({201, 202})
        self.event("notice", text="Close floor 3 except room 301 by 11:00. Room 301 stays open.")
        self.assertNotIn(301, self.snapshot().notices[0].affected_rooms)

    def test_restart_before_send(self):
        self.rooms({201})
        self.event("guest.arrived", booking_id="A", guest="Alex")
        self.db.record_action_intent(run_id="audit", action_type=ActionType.ASSIGN,
            source=ActionSource.AUTO, priority=5, target_key="assign:A",
            payload={"booking_id": "A", "room": 201}, reason="arrival", hotel_time="10:00")
        self.mock.status_data["hotel_time"] = "10:01"
        self.worker.settings.worker_auto_engage = True
        self.worker.arm()
        self.worker.step_once()
        self.assertIn(("post_assign", ("A", 201)), self.mock.calls)

    def test_repair_capacity(self):
        for i in (201, 202):
            self.event("message.received", message_id=str(i), booking_id=str(i),
                       room=i, text="The shower is broken.")
        self.worker._run_autonomous_policy("10:01")
        self.worker._run_autonomous_policy("10:02")
        self.assertEqual(len([c for c in self.mock.calls if c[0] == "post_repair"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
