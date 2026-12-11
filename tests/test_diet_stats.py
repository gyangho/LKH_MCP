"""Acceptance examples for owner-scoped diet statistics, with a fresh synthetic database per test."""
import json
import tempfile
import unittest
from pathlib import Path

from diet_records import DietError, DietStore
from diet_stats import call_stats


MON = "2026-12-07"
TUE = "2026-12-08"
ORIGIN = {"origin": "device", "source_label": "fixture"}


def measure(n):
    return {"value": n, "origin": "label"}


def food(kcal, **attributes):
    return {"item_id": "one", "name": "fixture", "nutrition": {"food_kcal": measure(kcal)},
            **attributes}


def meal(day, *items):
    return {"day": day, "slot": "dinner", "menu": "fixture", "items": list(items), "confirmed": True}


class DietStatsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = DietStore(Path(tmp.name) / "diet.sqlite3", "synthetic-owner", b"x" * 32)
        self.store.initialize()
        self.seq = 0

    def write(self, tool, data, **options):
        self.seq += 1
        args = {"request_key": f"request-{self.seq}", "data": data}
        if tool == "upsert_daily_activity":
            args.update(expected_revision=0, reason="synthetic fixture")
        elif tool != "update_meal":
            args.update(source="fixture", source_key=f"record-{self.seq}")
        return self.store.call("diet_" + tool, {**args, **options})

    def stats(self, name, **args):
        return call_stats(self.store, "diet_get_" + name, args)

    def test_partial_week_correction_activity_and_energy(self):
        drink = {"type": "fixture", "volume_ml": 250, "abv_percent": 4, "kcal": measure(100)}
        monday = meal(MON, food(400, alcohol=drink))
        saved = self.write("save_meal", monday)
        self.write("save_meal", meal(TUE, food(700, alcohol=None)))
        self.write("upsert_daily_activity", {"day": MON, "total_kcal": 2000, "steps": 0, **ORIGIN})
        self.write("save_exercise", {"day": MON, "type": "walk", "exercise_kcal": 300,
                                     "duration_min": 15, **ORIGIN})
        week = self.stats("weekly_summary", week_of=TUE)
        self.assertEqual(week["mean_daily_intake"]["total_kcal"],
                         {"value": 600, "known_n": 2, "eligible_n": 7, "partial": True})
        self.assertEqual(week["daily_activity_mean"]["steps"]["value"], 0)
        monday["items"][0]["nutrition"]["food_kcal"] = measure(450)
        self.write("update_meal", monday, id=saved["id"], expected_revision=1, reason="fixture correction")
        week = self.stats("weekly_summary", week_of=TUE)
        self.assertEqual(week["from"], MON)
        self.assertEqual(week["to"], "2026-12-13")
        self.assertEqual(week["mean_daily_intake"]["total_kcal"]["value"], 625)
        self.assertEqual(week["by_slot"]["dinner"]["total_kcal"]["eligible_n"], 2)
        self.assertEqual(week["daily"][0]["balance_kcal"]["value"], -1450)
        self.assertIsNone(week["daily"][1]["balance_kcal"]["value"])
        self.assertEqual(week["balance_sum_kcal"], {"value": -1450, "known_n": 1,
                                                     "eligible_n": 7, "partial": True})
        energy = self.stats("energy_balance", **{"from": MON, "to": "2026-12-13"})
        self.assertEqual(energy["cumulated_kcal"], week["balance_sum_kcal"])

    def test_unknown_alcohol_and_ranges_do_not_turn_into_zeros(self):
        # Explicit non-drinking establishes alcohol energy only, not food energy.
        unknown_food = {"item_id": "two", "name": "fixture", "nutrition": {}, "alcohol": None}
        self.write("save_meal", meal(MON, food(400), unknown_food))
        self.write("save_meal", meal(TUE, unknown_food))
        day = self.stats("daily_summary", day=MON)
        self.assertEqual(day["intake"]["food_kcal"]["value"], 400)
        self.assertTrue(day["intake"]["total_kcal"]["partial"])
        self.assertIn("alcohol.volume_ml", day["missing"])
        self.assertIsNone(self.stats("daily_summary", day=TUE)["intake"]["total_kcal"]["value"])
        week = self.stats("weekly_summary", week_of=MON)
        self.assertIsNone(week["mean_daily_intake"]["total_kcal"]["value"])
        self.assertIsNone(week["daily"][0]["exercise"]["sessions"]["value"])
        self.assertIsNone(week["mean_sleep_min"]["value"])

    def test_goal_denominator_changes_on_effective_date(self):
        for day, target in ((MON, 1000), (TUE, 2000), ("2026-12-09", 0), ("2027-01-01", 1)):
            self.write("update_goals", {"effective_from": day, "daily_kcal": target, "reason": "fixture"})
            self.write("save_meal", meal(day, food(600, alcohol=None)))
        week = self.stats("weekly_summary", week_of=TUE)
        stat = week["goal_attainment_pct"]["total_kcal"]
        self.assertEqual((stat["value"], stat["known_n"]), (40, 2))
        self.assertEqual(week["daily"][0]["target_pct"]["total_kcal"]["value"], 60)
        self.assertIsNone(week["daily"][2]["target_pct"]["total_kcal"]["value"])
        context = self.stats("context", as_of=TUE)
        self.assertEqual(context["active_goal"]["data"]["daily_kcal"], 2000)

    def test_device_history_offsets_and_kst_midnight(self):
        def body(key, at, **values):
            self.write("save_body_measurement", {"device_key": key, "device_label": key, "at": at,
                                                  **{k: measure(n) for k, n in values.items()}})
        body("A", "2026-11-30T08:00:00+09:00", weight_kg=76)
        body("A", "2026-12-06T15:00:00Z", weight_kg=79)
        body("A", "2026-12-07T08:00:00.123456+09:00", weight_kg=77)
        body("A", "2026-12-07T08:00:00.1234567+09:00", weight_kg=80)
        body("A", "2026-12-07T11:00:00+09:00", fat_percent=19)
        body("A", "2026-12-08T08:00:00+09:00", weight_kg=82)
        body("B", "2026-12-08T08:00:00+09:00", weight_kg=84)
        body("B", "2026-12-08T15:00:00Z", weight_kg=99)
        trend = self.stats("weight_trend", **{"from": MON, "to": TUE})["items"]
        monday, a, b = trend
        self.assertEqual(monday["last"]["weight_kg"]["value"], 80)
        self.assertEqual(monday["last"]["fat_percent"]["value"], 19)
        self.assertEqual((a["mean_weight_7d"]["value"], a["mean_weight_7d"]["known_n"]), (81, 2))
        self.assertEqual(a["previous_mean_weight_7d"]["known_n"], 1)
        self.assertEqual(a["week_on_week_kg"]["value"], 5)
        self.assertEqual(b["mean_weight_7d"]["value"], 84)
        self.assertIsNone(b["week_on_week_kg"]["value"])
        opts = {"from": MON, "to": TUE, "limit": 1}
        first = self.stats("weight_trend", **opts)
        second = self.stats("weight_trend", **opts, cursor=first["next_cursor"])
        self.assertEqual(second["items"][0], a)
        body("A", "2026-12-08T14:00:00+09:00", weight_kg=83)
        with self.assertRaises(DietError) as stale:
            self.stats("weight_trend", **opts, cursor=first["next_cursor"])
        self.assertEqual(stale.exception.code, "INVALID_CURSOR")

    def test_context_uses_all_days_keeps_old_restrictions_and_bounds_detail(self):
        note = {"category": "restriction", "evidence": "user_report", "description": "synthetic", "status": "active"}
        self.write("save_health_note", {"day": "2026-10-01", **note})
        self.write("save_health_note", {"day": "2026-11-01", **note, "active_until": "2026-12-01"})
        self.write("save_health_note", {"day": "2026-12-09", **note})
        self.write("save_meal", meal(MON, food(400, alcohol=None)))
        self.write("save_meal", meal(TUE, food(700, alcohol=None)))
        self.write("save_meal", meal("2026-12-09", food(5000, alcohol=None)))
        self.write("save_weekly_menu", {"start": MON, "end": TUE, "days": [{"day": TUE, "items": [
            {"name": "plan", "expected": {"food_kcal": measure(9000)}}]}]})
        ctx = self.stats("context", as_of=TUE, section_limit=1)
        self.assertEqual(ctx["meals"]["coverage"], {"total": 2, "returned": 1, "truncated": True})
        self.assertEqual(ctx["meals"]["items"][0]["data"]["day"], TUE)
        self.assertEqual(ctx["active_restrictions"]["items"][0]["data"]["day"], "2026-10-01")
        self.assertEqual(ctx["notes"]["items"], [])
        self.assertEqual(ctx["weekly_menu"]["coverage"]["total"], 1)
        self.assertEqual(ctx["mean_intake"]["total_kcal"]["value"], 550)
        self.assertIn("sleep", ctx["missing"][-1]["fields"])

    def test_context_size_can_drop_a_whole_record_and_retain_its_mean(self):
        # Valid but large ingredient provenance exceeds the entire context budget.
        nutrients = ("food_kcal", "carb_g", "protein_g", "fat_g", "sugars_g", "fiber_g", "sodium_mg")
        items = [{"item_id": str(i), "name": "sample", "alcohol": None, "nutrition": {
            k: {"value": 1, "origin": "ai_estimate", "basis": "예" * 300} for k in nutrients}}
                 for i in range(40)]
        self.write("save_meal", meal(MON, *items))
        ctx = self.stats("context", as_of=MON)
        self.assertEqual(ctx["meals"]["coverage"], {"total": 1, "returned": 0, "truncated": True})
        self.assertEqual(ctx["mean_intake"]["total_kcal"]["value"], 40)
        self.assertLessEqual(len(json.dumps(ctx, ensure_ascii=False).encode("utf-8")), 256 * 1024)

    def test_leap_month_sleep_uses_wake_day_and_actual_minutes(self):
        self.write("save_sleep", {"start": "2024-02-28T14:00:00Z", "end": "2024-02-28T16:00:00Z",
                                  "asleep_min": 80, **ORIGIN})
        self.write("save_sleep", {"start": "2024-03-01T01:00:00+09:00",
                                  "end": "2024-03-01T04:00:00+09:00", **ORIGIN})
        feb = self.stats("monthly_summary", month="2024-02")
        self.assertEqual(feb["to"], "2024-02-29")
        self.assertEqual(feb["mean_sleep_min"], {"value": 80, "known_n": 1, "eligible_n": 29,
                                                 "partial": True})
        self.assertIsNone(self.stats("daily_summary", day="2024-03-01")["sleep_min"]["value"])

    def test_inclusive_ranges(self):
        for start, end, code in ((TUE, MON, "VALIDATION"), ("2024-01-01", "2025-01-01", "LIMIT")):
            with self.subTest(code=code), self.assertRaises(DietError) as bad:
                self.stats("energy_balance", **{"from": start, "to": end})
            self.assertEqual(bad.exception.code, code)
