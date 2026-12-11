"""Public behavior of the isolated diet repository."""
import concurrent.futures
import sqlite3
import tempfile
import unittest
from pathlib import Path

from diet_records import DietError, DietStore


class DietRecordTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "diet.sqlite3"
        self.store = DietStore(self.path, "owner-a", b"a" * 32)
        self.store.initialize()

    def meal(self, source_key="meal", day="2026-12-10"):
        return dict(source="fixture", source_key=source_key, request_key=source_key,
                    data=dict(day=day, slot="lunch", menu="sample", confirmed=True,
                              items=[dict(item_id="one", name="test", nutrition={}, alcohol=None)]))

    def test_retry_new_session_and_atomic_correction(self):
        req = self.meal()
        original = self.store.call("diet_save_meal", req)
        new = DietStore(self.path, "owner-a", b"a" * 32)
        self.assertEqual(new.call("diet_save_meal", req), original)
        self.assertEqual(new.call("diet_save_meal", dict(req, request_key="retry"))["outcome"], "unchanged")
        correction = dict(id=original["id"], expected_revision=1, reason="corrected day",
                          request_key="correction", data=dict(req["data"], day="2026-12-11"))
        updated = new.call("diet_update_meal", correction)
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(self.store.call("diet_save_meal", req), original)
        with self.assertRaises(DietError) as conflict:
            self.store.call("diet_update_meal", dict(correction, request_key="stale"))
        self.assertEqual(conflict.exception.code, "CONFLICT")
        with new.snapshot() as snapshot:
            self.assertFalse(snapshot.rows("meal", "2026-12-10", "2026-12-10"))
            self.assertEqual(len(snapshot.rows("meal", "2026-12-11", "2026-12-11")), 1)
            self.assertEqual(snapshot.version(), 2)
        with self.assertRaises(DietError) as denied:
            DietStore(self.path, "owner-b", b"b" * 32).call("diet_get_profile", {})
        self.assertEqual(denied.exception.code, "FORBIDDEN")

    def test_simultaneous_creates_have_one_revision(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as threads:
            outcomes = list(threads.map(lambda _: self.store.call("diet_save_meal", self.meal()), range(8)))
        self.assertTrue(all(row == outcomes[0] for row in outcomes))
        with self.store.snapshot() as snapshot:
            self.assertEqual(snapshot.version(), 1)

    def test_overlapping_sleep_and_invalid_intra_meal_portion(self):
        data = dict(start="2026-12-09T23:00:00+09:00", end="2026-12-10T05:00:00+09:00",
                    asleep_min=300, origin="user", source_label="test")
        self.store.call("diet_save_sleep", dict(self.meal("sleep"), data=data))
        bad = dict(data, start="2026-12-10T04:59:00+09:00", end="2026-12-11T00:00:00+09:00")
        with self.assertRaises(DietError) as conflict:
            self.store.call("diet_save_sleep", dict(self.meal("other"), data=bad))
        self.assertEqual(conflict.exception.code, "CONFLICT")
        req = self.meal()
        req["data"]["items"][0].update(served_qty=3, left_qty=4, unit="g")
        with self.assertRaises(DietError):
            self.store.call("diet_save_meal", req)
        with self.store.snapshot() as snapshot:
            self.assertEqual(snapshot.version(), 1)

    def test_cursor_binds_filters_owner_and_snapshot(self):
        for key in ["first", "second"]:
            self.store.call("diet_save_meal", self.meal(key))
        filters = {"from": "2026-12-10", "to": "2026-12-10", "limit": 1}
        first = self.store.call("diet_get_meals", filters)
        cursor = first["next_cursor"]
        second = self.store.call("diet_get_meals", dict(filters, cursor=cursor))
        self.assertNotEqual(first["items"][0]["id"], second["items"][0]["id"])
        for args in [dict(filters, cursor=cursor + "!"), dict(filters, cursor=cursor, limit=2)]:
            with self.assertRaises(DietError) as invalid:
                self.store.call("diet_get_meals", args)
            self.assertEqual(invalid.exception.code, "INVALID_CURSOR")
        self.store.call("diet_save_meal", self.meal("third"))
        with self.assertRaises(DietError) as invalid:
            self.store.call("diet_get_meals", dict(filters, cursor=cursor))
        self.assertEqual(invalid.exception.code, "INVALID_CURSOR")

    def test_dry_run_has_no_effect_on_closed_or_missing_database(self):
        before = {p.name: p.read_bytes() for p in self.path.parent.iterdir()}
        with self.store.preview() as preview:
            preview.put("meal", "fixture", "draft", self.meal()["data"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.path.parent.iterdir()})
        other = DietStore(self.path.with_name("missing.sqlite3"), "owner-a", b"a" * 32)
        with other.preview() as preview:
            self.assertEqual(preview.version(), 0)
        self.assertFalse(other.path.exists())

    def test_backup_restore_and_integrity(self):
        self.store.call("diet_save_meal", self.meal())
        restored_path = self.path.with_name("restored.sqlite3")
        with sqlite3.connect(self.path) as source, sqlite3.connect(restored_path) as destination:
            self.assertEqual(source.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            with self.store.snapshot() as snapshot:
                with self.assertRaises(DietError) as too_large:
                    snapshot.backup_to(destination, max_bytes=1)
                self.assertEqual(too_large.exception.code, "LIMIT")
                snapshot.backup_to(destination, max_bytes=1024 * 1024)
            self.assertEqual(destination.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(destination.execute("PRAGMA foreign_key_check").fetchall(), [])
        source.close()
        destination.close()
        restored_path.chmod(0o600)
        restored = DietStore(restored_path, "owner-a", b"a" * 32)
        with restored.snapshot() as snapshot:
            self.assertEqual(snapshot.version(), 1)
            self.assertEqual(snapshot.rows("meal")[0]["data"], self.meal()["data"])

    def test_goal_timeline_and_activity_compare_and_swap(self):
        for day, kcal in (("2026-12-01", 1700), ("2026-12-11", 1800)):
            self.store.call("diet_update_goals", dict(
                self.meal(day), data={"effective_from": day, "daily_kcal": kcal, "reason": "change"}))
        result = self.store.call("diet_get_goals", {"as_of": "2026-12-10", "from": "2026-12-11", "to": "2026-12-11"})
        self.assertEqual(result["active"]["data"]["daily_kcal"], 1700)
        self.assertEqual(result["history"][0]["data"]["daily_kcal"], 1800)
        activity = dict(day="2026-12-10", total_kcal=1500, origin="device", source_label="monitor")
        args = dict(request_key="activity1", reason="initial", expected_revision=0, data=activity)
        self.store.call("diet_upsert_daily_activity", args)
        with self.assertRaises(DietError) as conflict:
            self.store.call("diet_upsert_daily_activity", dict(args, request_key="stale", data=dict(activity, steps=1)))
        self.assertEqual(conflict.exception.code, "CONFLICT")
        updated = self.store.call("diet_upsert_daily_activity",
                                  dict(args, request_key="activity2", expected_revision=1, data=dict(activity, steps=0)))
        self.assertEqual(updated["revision"], 2)
        items = self.store.call("diet_get_daily_activity", {"from": activity["day"], "to": activity["day"]})["items"]
        self.assertEqual([row["data"]["steps"] for row in items], [0])

    def test_measurement_timezone_correction_and_device_filter(self):
        measure = dict(at="2026-12-10T15:00:00Z", weight_kg={"value": 0, "origin": "device"},
                       device_label="scale", device_key="scale-a")
        original = self.store.call("diet_save_body_measurement", dict(self.meal("body"), data=measure))
        filters = {"from": "2026-12-11", "to": "2026-12-11", "device_key": "scale-a"}
        self.assertEqual(self.store.call("diet_get_body_measurements", filters)["items"][0]["id"], original["id"])
        self.store.call("diet_update_body_measurement", dict(id=original["id"], expected_revision=1,
            data=dict(measure, device_key="scale-b", at="2026-12-10T14:59:59Z"), request_key="fix", reason="device/date"))
        self.assertEqual(self.store.call("diet_get_body_measurements", filters)["items"], [])
        newer = self.store.call("diet_get_body_measurements", {"from": "2026-12-10", "to": "2026-12-10",
                                                               "device_key": "scale-b"})
        self.assertEqual(newer["items"][0]["revision"], 2)

    def test_menu_interval_overlap_and_read_intersection(self):
        data = dict(start="2026-12-07", end="2026-12-13", days=[dict(day="2026-12-11", items=[{"name": "lunch"}])])
        stored = self.store.call("diet_save_weekly_menu", dict(self.meal("week"), data=data))
        selected = self.store.call("diet_get_weekly_menu", {"from": "2026-12-11", "to": "2026-12-11"})
        self.assertEqual(selected["items"][0]["id"], stored["id"])
        with self.assertRaises(DietError) as conflict:
            self.store.call("diet_save_weekly_menu", dict(self.meal("overlap"), data=data))
        self.assertEqual(conflict.exception.code, "CONFLICT")

    def test_submicrosecond_instants_survive_round_trip_and_interval_checks(self):
        day = "2026-12-10"
        at = day + "T12:00:00.1234567Z"
        measure = dict(at=at, device_key="scale", device_label="test", weight_kg={"value": 1, "origin": "user"})
        self.store.call("diet_save_body_measurement", dict(self.meal("subsecond"), data=measure))
        item = self.store.call("diet_get_body_measurements", {"from": day, "to": day})["items"][0]
        self.assertEqual(item["data"]["at"], at)
        with self.assertRaises(DietError) as changed:
            self.store.call("diet_save_body_measurement", dict(self.meal("subsecond"), request_key="next",
                            data=dict(measure, at=day + "T12:00:00.1234568Z")))
        self.assertEqual(changed.exception.code, "CONFLICT")
        sleep = {"start": day + "T12:00:00.123456Z", "end": at, "origin": "device", "source_label": "test"}
        self.store.call("diet_save_sleep", dict(self.meal("first"), data=sleep))
        following = dict(sleep, start=at, end=day + "T12:00:00.12345671Z")
        self.store.call("diet_save_sleep", dict(self.meal("second"), data=following))
        with self.assertRaises(DietError) as overlap:
            self.store.call("diet_save_sleep", dict(self.meal("third"), data=dict(sleep, end=following["end"])))
        self.assertEqual(overlap.exception.code, "CONFLICT")
