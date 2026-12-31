"""Replay the provider's day boundary using only local fixtures."""
import tempfile
import unittest
from pathlib import Path

from test_regressions import (
    HotelDatabase, HotelWorker, Settings, UpstreamError, WorkerLifecycle, _MockUpstream,
)


class PracticeHotel(_MockUpstream):
    def __init__(self):
        super().__init__()
        self.status_data = {"hotel_time": "21:57"}
        self.rooms_data = [
            dict(room=floor * 100 + index, occupied_by=None, clean=True, cleaner_inside=False)
            for floor in range(1, 5) for index in range(1, 6)
        ]
        self.events = []
        self.cursor = 64

    def get_events(self, after=None):
        self.calls.append(("get_events", after))
        events = self.events[int(after or 0):]
        return {"events": events, "next": self.cursor, **self.status_data}

    def get_bookings(self, page=1):
        self.calls.append(("get_bookings", page))
        return {"bookings": self.bookings_data[page-1:page], "page": page,
                "pages": len(self.bookings_data), **self.status_data}

    def post_assign(self, booking_id, room):
        result = super().post_assign(booking_id, room)
        for row in self.rooms_data:
            if row["occupied_by"] == booking_id:
                row.update(occupied_by=None, clean=False)
            if row["room"] == room:
                row.update(occupied_by=booking_id)
        return result

    def post_clean(self, room):
        row = next(r for r in self.rooms_data if r["room"] == room)
        if row["occupied_by"] or row["clean"] or row["cleaner_inside"]:
            raise AssertionError("Invalid cleaning dispatch")
        row.update(cleaner_inside=True)
        return super().post_clean(room)

    def event(self, kind, **data):
        self.events.append(dict(event_id=f"E{len(self.events)+1}", type=kind,
                                occurred_at=self.status_data["hotel_time"], data=data))


class DayTransition(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Settings(hotel_db_path=str(Path(tmp.name) / "hotel.db"),
                            run_id="same-id", worker_auto_engage=True)
        self.hotel = PracticeHotel()
        self.db = HotelDatabase(self.cfg.hotel_db_path)
        self.worker = HotelWorker(self.cfg, db=self.db, upstream=self.hotel)
        self.worker.arm()

    def test_two_days_same_worker_and_reused_event_ids(self):
        h = self.hotel
        h.event("notice", text="Rooms 101 and 304 must be empty by 21:59.")
        h.event("message.received", message_id="M100", text="When is breakfast?")
        self.worker.step_once()
        self.assertEqual(self.db.get_run_cursor("same-id"), "64")
        h.calls.clear()
        h.status_data = {"hotel_time": "06:00"}
        h.events.clear()
        h.cursor = 0
        h.rooms_data[13]["occupied_by"] = "D"
        h.rooms_data[14]["occupied_by"] = "F"
        h.bookings_data = [
            dict(booking_id="D", room=304, status="in_house", room_type="double"),
            dict(booking_id="F", room=305, status="in_house", room_type="family"),
            dict(booking_id="A", status="expected", room_type="double", step_free=True),
        ]
        self.worker.step_once()
        self.assertIn(("get_events", "0"), h.calls)
        self.assertFalse([c for c in h.calls if c[0].startswith("post_")])
        h.status_data["hotel_time"] = "13:50"
        h.event("notice", text="A safety inspector is coming. Rooms 304 and 305 must be empty "
                "and clean at 16:50 and stay that way for one hour. Guests in those rooms need to be moved.")
        h.event("message.received", message_id="M100", booking_id="D", text="I want my money back.")
        h.event("guest.arrived", booking_id="A")
        h.cursor = 3
        self.worker.step_once()
        assignments = dict(value for kind, value in h.calls if kind == "post_assign")
        self.assertEqual(set(assignments), {"D", "F", "A"})
        self.assertIn(assignments["A"], (103, 104, 105))
        self.assertEqual(assignments["F"] % 10, 5)
        self.assertIn(("post_reply", ("M100", ["refund"], True)), h.calls)
        self.assertEqual({v for k,v in h.calls if k == "post_clean"}, {304,305})
        self.assertEqual(self.db.get_dashboard_snapshot("same-id").notices[0].affected_rooms, [304,305])
        with self.db.readonly() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE run_id != 'same-id'").fetchone()[0], 2)
        h.status_data["hotel_time"] = "14:21"
        for row in h.rooms_data:
            if row["cleaner_inside"]:
                row.update(clean=True, cleaner_inside=False)
                h.event("cleaning.finished", room=row["room"])
        h.cursor = 5
        self.worker.step_once()
        snap = self.db.get_dashboard_snapshot("same-id")
        self.assertEqual(snap.notices[0].status, "verified")
        self.assertEqual([r.room_number for r in snap.rooms if r.restriction_reason], [304, 305])
        h.status_data["hotel_time"] = "17:50"
        self.worker.step_once()
        self.assertFalse(any(r.restriction_reason for r in self.db.get_dashboard_snapshot("same-id").rooms))

    def test_armed_restart_and_closed_day(self):
        h = self.hotel
        h.event("message.received", message_id="M100", text="Where is reception?")
        self.worker.step_once()
        h.calls.clear()
        h.status_data = {"hotel_time": "22:00"}
        self.worker.step_once()
        self.assertTrue(self.db.get_dashboard_snapshot("same-id").day_ended)
        self.assertEqual(h.calls, [("get_status", None)])
        self.worker.stop()
        self.cfg.worker_auto_engage = False
        worker = HotelWorker(self.cfg, db=self.db, upstream=h)
        worker.arm()
        h.status_data = {"hotel_time": "06:05"}
        h.events.clear()
        h.cursor = 0
        worker.step_once()
        self.db.set_worker_lifecycle_request("same-id", WorkerLifecycle.RUNNING)
        worker.step_once()
        self.assertIn(("get_events", "0"), h.calls)
        self.assertFalse(self.db.get_dashboard_snapshot("same-id").messages)

    def test_accepted_assignment_missing_from_live_rooms(self):
        h = self.hotel
        h.status_data = {"hotel_time": "14:02"}
        h.bookings_data = [dict(booking_id="A", room_type="double", step_free=True)]
        h.event("guest.arrived", booking_id="A")
        h.cursor = 1
        self.worker.step_once()
        first_room = next(r for r in h.rooms_data if r["occupied_by"] == "A")
        first_room["occupied_by"] = None
        h.status_data["hotel_time"] = "14:04"
        self.worker.step_once()
        self.assertFalse(any(r["occupied_by"] == "A" for r in h.rooms_data))
        h.status_data["hotel_time"] = "14:06"
        self.worker.step_once()
        replacement = next(r for r in h.rooms_data if r["occupied_by"] == "A")
        self.assertIn(replacement["room"], (103, 104, 105))
        self.assertNotEqual(first_room["room"], replacement["room"])
        self.worker.step_once()
        self.assertEqual(len([c for c in h.calls if c[0] == "post_assign"]), 2)

    def test_notice_when_report_has_no_occupants(self):
        h = self.hotel
        h.status_data["hotel_time"] = "13:50"
        h.rooms_data[13]["occupied_by"] = "D"
        h.rooms_data[14]["occupied_by"] = "F"
        h.event("notice", text="Rooms 304 and 305 must be empty and clean at 16:50.")
        h.cursor = 1
        self.worker.step_once()
        assigned = dict(value for kind, value in h.calls if kind == "post_assign")
        self.assertEqual(set(assigned), {"D", "F"})
        self.assertEqual(assigned["F"] % 10, 5)
        self.assertIn(assigned["D"] % 10, (3, 4, 5))
        self.assertEqual({v for k,v in h.calls if k == "post_clean"}, {304, 305})

    def test_restart_same_day_does_not_repeat_writes(self):
        h = self.hotel
        h.status_data = {"hotel_time": "12:00"}
        h.event("guest.arrived", booking_id="A")
        h.event("message.received", message_id="M1", text="When is breakfast?")
        h.cursor = 2
        self.worker.step_once()
        self.worker.stop()
        h.calls.clear()
        h.status_data["hotel_time"] = "12:02"
        worker = HotelWorker(self.cfg, db=self.db, upstream=h)
        worker.arm()
        worker.step_once()
        self.assertIn(("get_events", "2"), h.calls)
        self.assertFalse([c for c in h.calls if c[0].startswith("post_")])

    def test_old_cursor_survives_in_legacy_db_after_clock_was_overwritten(self):
        h = self.hotel
        h.event("message.received", message_id="M100", text="Where is reception?")
        self.worker.step_once()
        self.db.update_run_status("same-id", hotel_time="06:00")
        h.status_data = {"hotel_time": "06:03"}
        h.calls.clear()
        h.events.clear()
        h.cursor = 0
        self.worker.step_once()
        self.assertIn(("get_events", "0"), h.calls)
        self.assertFalse(self.db.get_dashboard_snapshot("same-id").messages)

    def test_slow_request_does_not_disengage_worker(self):
        with self.db.transaction() as conn:
            conn.execute("UPDATE worker_locks SET heartbeat_at = '2000-01-01T00:00:00Z'")
        self.hotel.status_data = {"hotel_time": "09:00"}
        self.hotel.event("message.received", message_id="M1", text="When is breakfast?")
        self.worker.step_once()
        self.assertTrue(any(c[0] == "post_reply" for c in self.hotel.calls))

    def test_unknown_message_does_not_retry_forever(self):
        h = self.hotel
        h.event("message.received", message_id="M100", text="Where is reception?")
        h.fail_post["reply"] = UpstreamError("No such message", status_code=404)
        self.worker.step_once()
        self.worker.step_once()
        self.assertEqual(len([c for c in h.calls if c[0] == "post_reply"]), 1)
        self.assertFalse(self.db.get_dashboard_snapshot("same-id").messages[0].replied)
