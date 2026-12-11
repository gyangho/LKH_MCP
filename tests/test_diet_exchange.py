"""Synthetic exchange, reconciliation and owner approval tests. No deployed service."""

import copy
from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from diet_exchange import approve_at_console, call_exchange
from diet_records import DietError, DietStore
from diet_stats import call_stats


def exercise(key, day, minutes):
    return {"kind": "exercise", "source": "fixture", "source_key": key,
            "data": {"day": day, "type": "walking", "duration_min": minutes,
                     "origin": "user", "source_label": "synthetic"}}


def batch(*records):
    return {"schema_version": 1, "records": list(records)}


class ExchangeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "isolated.sqlite"
        self.store = DietStore(self.path, "test-owner", b"x" * 32)
        self.a = exercise("one", "2026-12-07", 20)
        self.b = exercise("two", "2026-12-08", 30)

    def preview(self, payload):
        return call_exchange(self.store, "diet_import_records", {"mode": "dry_run", "batch": payload})

    def apply_args(self, payload, key):
        token = self.preview(payload)["preview_token"]
        # Only these mocks stand in for an operator typing a challenge on an owner-only TTY.
        with (patch("diet_exchange.sys.stdin.isatty", return_value=True),
              patch("diet_exchange.sys.stdout.isatty", return_value=True),
              patch("diet_exchange.secrets.token_hex", return_value="aabbccdd"),
              patch("builtins.input", return_value="aabbccdd"), patch("builtins.print")):
            reference = approve_at_console(self.store, payload, token, key)
        return {"mode": "apply", "batch": payload, "request_key": key,
                "preview_token": token, "approval_ref": reference}

    def apply(self, args):
        return call_exchange(self.store, "diet_import_records", args)

    def export(self, **kwargs):
        return call_exchange(self.store, "diet_export_records", kwargs)

    def test_absent_and_existing_database_preview_write_nothing(self):
        payload = batch(self.a)
        self.assertEqual(self.preview(payload)["counts"]["create"], 1)
        self.assertEqual(list(self.path.parent.iterdir()), [])
        self.store.initialize()
        def files():
            return {f.name: f.read_bytes() for f in self.path.parent.iterdir() if f.is_file()}
        before = files()
        preview = self.preview(payload)
        self.assertEqual(files(), before)
        self.assertIsNone(preview["rows"][0]["id"])
        self.assertFalse(preview["committed"])
        self.assertEqual(self.export()["records"], [])

    def test_out_of_band_confirmation_and_owner_binding(self):
        self.store.initialize()
        payload = batch(self.a)
        args = self.apply_args(payload, "transfer-a")
        with patch("diet_exchange.sys.stdin.isatty", return_value=False):
            with self.assertRaises(DietError) as rejected:
                approve_at_console(self.store, payload, args["preview_token"], "transfer-a")
        self.assertEqual(rejected.exception.code, "APPROVAL_REQUIRED")
        for changes in ({"approval_ref": "model invented"}, {"request_key": "another"},
                        {"approval_ref": args["preview_token"]}):
            with self.assertRaises(DietError) as rejected:
                self.apply(dict(args, **changes))
            self.assertEqual(rejected.exception.code, "APPROVAL_REQUIRED")
        other = DietStore(self.path, "other-owner", b"x" * 32)
        with self.assertRaises(DietError) as rejected:
            call_exchange(other, "diet_import_records", args)
        self.assertEqual(rejected.exception.code, "APPROVAL_REQUIRED")
        self.assertEqual(self.export()["records"], [])

    def test_duplicate_keys_bad_domain_values_and_immutable_goal(self):
        self.store.initialize()
        invalid = exercise("bad", "2026-12-09", 50)
        invalid["data"].update(mean_bpm=130, max_bpm=120)
        result = self.preview(batch(self.a, self.a, invalid))
        self.assertEqual(result["counts"]["error"], 3)
        self.assertIsNone(result["preview_token"])
        goal = {"kind": "goal", "source": "fixture", "source_key": "g",
                "data": {"effective_from": "2026-12-07", "reason": "synthetic target", "daily_kcal": 1}}
        self.apply(self.apply_args(batch(goal), "goal-create"))
        replacement = copy.deepcopy(goal)
        replacement["expected_revision"] = 1
        replacement["data"]["daily_kcal"] = 2
        self.assertEqual(self.preview(batch(replacement))["counts"]["error"], 1)
        replacement["source_key"] = "g2"
        replacement.pop("expected_revision")
        self.assertEqual(self.preview(batch(replacement))["counts"]["error"], 1)

    def test_dry_run_returns_only_safe_row_diagnostics(self):
        self.store.initialize()
        malformed = {"kind": "exercise", "source": "fixture", "source_key": "a"}
        invalid_kind = {"kind": {"untrusted": "value"}}
        result = self.preview(batch(self.a, malformed, invalid_kind, None))
        self.assertEqual(result["counts"], {"create": 1, "duplicate": 0, "update": 0, "error": 3})
        self.assertEqual([r["kind"] for r in result["rows"]], ["exercise", "exercise", None, None])
        self.assertEqual([r["code"] for r in result["rows"]], [None] + ["VALIDATION"] * 3)
        self.assertIsNone(result["preview_token"])

    def test_stale_and_tampered_approvals_rollback_entire_batch(self):
        self.store.initialize()
        args = self.apply_args(batch(self.a, self.b), "both")
        altered = copy.deepcopy(args)
        altered["batch"]["records"][1]["data"]["duration_min"] += 5
        with self.assertRaises(DietError) as rejected:
            self.apply(altered)
        self.assertEqual(rejected.exception.code, "STALE_PREVIEW")
        self.assertEqual(self.export()["records"], [])
        self.apply(self.apply_args(batch(self.b), "concurrent"))
        with self.assertRaises(DietError) as stale:
            self.apply(args)
        self.assertEqual(stale.exception.code, "STALE_PREVIEW")
        self.assertEqual(self.export()["records"], [self.b])

    def test_reconciliation_correction_and_replay(self):
        self.store.initialize()
        original = self.apply_args(batch(self.a, self.b), "initial")
        self.assertEqual(self.apply(original), self.apply(original))
        corrected = exercise("one", "2026-12-08", 0)
        corrected["expected_revision"] = 1
        payload = batch(corrected)
        preview = self.preview(payload)
        self.assertEqual(preview["affected_days"], ["2026-12-07", "2026-12-08"])
        self.assertEqual(preview["counts"]["update"], 1)
        result = self.apply(self.apply_args(payload, "move"))
        self.assertTrue(result["committed"])
        self.assertEqual(result["affected_days"], preview["affected_days"])
        self.assertEqual(self.preview(payload)["counts"]["error"], 1)
        for day, value, known in (("2026-12-07", None, 0), ("2026-12-08", 30, 2)):
            stats = call_stats(self.store, "diet_get_daily_summary", {"day": day})
            duration = stats["exercise"]["duration_min"]
            self.assertEqual((duration["value"], duration["known_n"]), (value, known))
        exported = self.export(**{"from": "2026-12-07", "to": "2026-12-08", "kinds": ["exercise"]})
        expected = [exercise("one", "2026-12-08", 0), self.b]
        self.assertCountEqual(exported["records"], expected)
        self.assertEqual(self.preview(batch(*exported["records"]))["counts"]["duplicate"], 2)
        self.assertEqual(self.export(**{"from": "2026-12-07", "to": "2026-12-07"})["records"], [])

    def test_cursor_consistency_expiry_and_size(self):
        self.store.initialize()
        self.apply(self.apply_args(batch(self.a, self.b), "two"))
        page = self.export(limit=1)
        cursor = page["next_cursor"]
        self.assertEqual(self.export(limit=1, cursor=cursor)["records"], [self.b])
        extra = batch(exercise("three", "2026-12-09", 10))
        args = self.apply_args(extra, "three")
        with patch("diet_exchange.time.time", return_value=10**11):
            with self.assertRaises(DietError) as expired:
                self.apply(args)
        self.assertEqual(expired.exception.code, "STALE_PREVIEW")
        self.apply(args)
        with self.assertRaises(DietError) as invalid:
            self.export(limit=1, cursor=cursor)
        self.assertEqual(invalid.exception.code, "INVALID_CURSOR")
        for bad in (batch(*([self.a] * 101)), batch(dict(self.a, source="z" * (1024*1024)))):
            with self.assertRaises(DietError) as limit:
                self.preview(bad)
            self.assertEqual(limit.exception.code, "LIMIT")

    def test_large_export_pages_can_each_be_reimported(self):
        self.store.initialize()
        measure = {"value": 1, "origin": "ai_estimate", "basis": "가" * 512}
        item = {"name": "synthetic menu", "expected": {"carb_g": measure, "protein_g": measure}}
        for week in range(2):
            start = date(2026, 7, 6) + timedelta(days=7 * week)
            days = [{"day": (start + timedelta(days=d)).isoformat(), "items": [item] * 26}
                    for d in range(7)]
            data = {"start": days[0]["day"], "end": days[-1]["day"], "days": days}
            with self.store.transaction() as write:
                write.put("menu", "fixture", str(week), data)
        first = self.export()
        self.assertIsNotNone(first["next_cursor"])
        second = self.export(cursor=first["next_cursor"])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual([p["records"][0]["source_key"] for p in (first, second)], ["0", "1"])
        for page in (first, second):
            self.assertEqual(self.preview(batch(*page["records"]))["counts"]["duplicate"], 1)
