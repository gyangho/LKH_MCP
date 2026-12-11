"""Owner-scoped JSON exchange and trusted-console import approval."""

import argparse
from collections import Counter
from datetime import date, timedelta
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import sys
import time

from diet_records import DietError
from diet_stats import daily_summary

KINDS = ("profile", "goal", "meal", "body", "exercise", "activity", "sleep", "note", "menu")
MAX_BYTES = 1024 * 1024
PREVIEW_SECONDS = 300
TOKEN_FORMAT = re.compile(r"v1\.([0-9]{1,12})\.([a-f0-9]{32})\.([a-f0-9]{64})")


def _json(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise DietError("VALIDATION", "batch") from None


def _tag(store, purpose, *parts):
    message = _json([purpose, store.owner, *parts])
    return hmac.new(store.signing_key, message, hashlib.sha256).hexdigest()


def _affected(row):
    if row is None:
        return set()
    first = row["day_kst"]
    if row["kind"] != "menu":
        return {first}
    start = date.fromisoformat(first)
    length = (date.fromisoformat(row["end_day_kst"]) - start).days + 1
    return {(start + timedelta(days=i)).isoformat() for i in range(length)}


def _identity(row):
    return row["kind"], row["source"], row["source_key"]


def _verify_export(session, expected):
    """Read through the date index used by export and compare keys, counts and values."""
    for (kind, day), wanted in expected.items():
        found = {_identity(row): row["data"] for row in session.rows(kind, day, day)
                 if _identity(row) in wanted}
        if found != wanted:
            raise DietError("UNAVAILABLE")


def _batch_plan(session, batch, mode):
    """Run on an ephemeral clone for preview, or under the apply write lock."""
    from diet_tools import valid_exchange_row

    entries = batch["records"]
    valid = [valid_exchange_row(row) for row in entries]
    frequencies = Counter(_identity(row) for row, ok in zip(entries, valid) if ok)
    rows, evidence, days = [], [], set()
    expected_export, stats_days = {}, set()
    counts = dict.fromkeys(("create", "duplicate", "update", "error"), 0)
    outcomes = {"created": "create", "unchanged": "duplicate", "updated": "update"}
    for index, entry in enumerate(entries):
        kind = entry.get("kind") if isinstance(entry, dict) else None
        report = {"index": index, "kind": kind if kind in KINDS else None, "id": None, "code": None}
        try:
            if not valid[index]:
                raise DietError("VALIDATION", "records")
            identity = _identity(entry)
            if frequencies[identity] > 1:
                raise DietError("CONFLICT", "source_key")
            before = session.lookup(*identity)
            expected = entry.get("expected_revision")
            if expected is not None and (not before or before["revision"] != expected):
                raise DietError("CONFLICT", "expected_revision")
            write = session.put(*identity, entry["data"], expected_revision=expected,
                                reason="import")
            after = session.lookup(*identity)
            outcome = outcomes[write["outcome"]]
            if mode == "apply" or outcome != "create":
                report["id"] = write["id"]
            affected = _affected(before) | _affected(after)
            days.update(affected)
            if identity[0] in {"meal", "activity", "exercise", "sleep", "goal"}:
                stats_days.update(affected)
            expected_export.setdefault((identity[0], after["day_kst"]), {})[identity] = after["data"]
            # New IDs are generated twice, first in the clone, then on apply.
            # Bind existing IDs/revisions, normalized content and indexed dates.
            evidence.append([identity, expected, before and (before["id"], before["revision"]),
                             outcome, after["data"], after["day_kst"], after["end_day_kst"]])
        except DietError as exc:
            if exc.code not in {"VALIDATION", "LIMIT", "CONFLICT", "NOT_FOUND"}:
                raise
            if mode == "apply":
                raise DietError("STALE_PREVIEW", "preview_token") from None
            outcome = "error"
            report["code"] = exc.code
        counts[outcome] += 1
        report["outcome"] = outcome
        rows.append(report)
    report = {"mode": mode, "counts": counts, "preview_token": None, "committed": mode == "apply",
              "rows": rows, "affected_days": sorted(days)}
    _verify_export(session, expected_export)
    daily = [daily_summary(session, day) for day in sorted(stats_days)]
    fingerprint = hashlib.sha256(_json([batch["schema_version"], evidence, daily])).hexdigest()
    return report, fingerprint


def _preview(store, batch):
    with store.preview() as session:
        return _batch_plan(session, batch, "dry_run")


def _issue_preview(store, fingerprint):
    expires = int(time.time()) + PREVIEW_SECONDS
    nonce = secrets.token_hex(16)
    mac = _tag(store, "diet-import-preview-v1", expires, nonce, fingerprint)
    return f"v1.{expires}.{nonce}.{mac}"


def _verify_preview(store, token, fingerprint):
    match = TOKEN_FORMAT.fullmatch(token)
    if match:
        expires, nonce, mac = match.groups()
        deadline = int(expires)
        expected = _tag(store, "diet-import-preview-v1", deadline, nonce, fingerprint)
        if deadline > time.time() and hmac.compare_digest(mac, expected):
            return
    raise DietError("STALE_PREVIEW", "preview_token")


def _approval(store, preview_token, request_key):
    return _tag(store, "diet-import-owner-approval-v1", preview_token, request_key)


def _apply(store, args):
    token, key = args["preview_token"], args["request_key"]
    expected = _approval(store, token, key)
    if not hmac.compare_digest(expected.encode("ascii"), args["approval_ref"].encode("utf-8")):
        raise DietError("APPROVAL_REQUIRED", "approval_ref")
    digest = _tag(store, "diet-import-receipt-v1", args)
    with store.transaction() as session:
        previous = session.receipt(key, digest)
        if previous is not None:
            return previous
        result, fingerprint = _batch_plan(session, args["batch"], "apply")
        _verify_preview(store, token, fingerprint)
        session.save_receipt(key, digest, result)
        return result


def _export(store, args):
    start, end = args.get("from"), args.get("to")
    if (start is None) != (end is None):
        raise DietError("VALIDATION", "from")
    if start is not None:
        span = (date.fromisoformat(end) - date.fromisoformat(start)).days
        if span < 0:
            raise DietError("VALIDATION", "to")
        if span >= 366:
            raise DietError("LIMIT", "to")
    kinds = sorted(set(args.get("kinds", KINDS)))
    def order(row):
        return row["day_kst"], row["id"]
    with store.snapshot() as session:
        rows = sorted((row for kind in kinds for row in session.rows(kind, start, end)), key=order)
        filters = dict(args, kinds=kinds)
        page, cursor = session.page("diet_export_records", filters, rows, order)
        # Keep a page importable even with the longest supported server token
        # and a 100-character request key that requires JSON escaping.
        envelope = {"mode": "apply", "preview_token": "0" * 114, "approval_ref": "0" * 64,
                    "request_key": "\u0001" * 100, "batch": {"schema_version": 1, "records": []}}
        remaining = MAX_BYTES - len(_json(envelope))
        records = []
        for row in page:
            record = {k: row[k] for k in ("kind", "source", "source_key", "data")}
            size = len(_json(record)) + bool(records)
            if size > remaining:
                if not records:
                    raise DietError("LIMIT", "records")
                _, cursor = session.page("diet_export_records", filters, rows, order,
                                         take_at_most=len(records))
                break
            records.append(record)
            remaining -= size
        return {"schema_version": 1, "records": records, "next_cursor": cursor}


def call_exchange(store, name, args):
    if name == "diet_export_records":
        return _export(store, args)
    if name != "diet_import_records":
        raise DietError("NOT_FOUND")
    if len(_json(args)) > MAX_BYTES:
        raise DietError("LIMIT", "batch")
    batch = args["batch"]
    if type(batch.get("schema_version")) is not int or batch["schema_version"] != 1:
        raise DietError("VALIDATION", "schema_version")
    if not 1 <= len(batch["records"]) <= 100:
        raise DietError("LIMIT", "records")
    if args["mode"] == "apply":
        return _apply(store, args)
    if args["mode"] != "dry_run":
        raise DietError("VALIDATION", "mode")
    result, fingerprint = _preview(store, batch)
    if not result["counts"]["error"]:
        result["preview_token"] = _issue_preview(store, fingerprint)
    return result


def approve_at_console(store, batch, token, key):
    """Only called by the local owner-operated console, never registered on MCP."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise DietError("APPROVAL_REQUIRED")
    from diet_tools import validate_args

    validate_args("diet_import_records", {"mode": "dry_run", "batch": batch})
    if not 1 <= len(key) <= 100:
        raise DietError("VALIDATION", "request_key")
    result, fingerprint = _preview(store, batch)
    if result["counts"]["error"]:
        raise DietError("STALE_PREVIEW")
    _verify_preview(store, token, fingerprint)
    counts = result["counts"]
    days = result["affected_days"]
    print(f"신규 {counts['create']}건, 정정 {counts['update']}건, 중복 {counts['duplicate']}건")
    print("영향 날짜 (KST):", ", ".join(days))
    challenge = secrets.token_hex(4)
    if input(f"이 배치 한 건을 승인하려면 {challenge} 입력: ").strip() != challenge:
        raise DietError("APPROVAL_REQUIRED")
    _verify_preview(store, token, fingerprint)
    return _approval(store, token, key)


def main():
    from diet_config import DietConfig
    from getpass import getpass

    parser = argparse.ArgumentParser(description="소유자 전용 콘솔에서 식단 JSON 배치 승인")
    parser.add_argument("batch_file", type=Path, help="미리 본 schema_version=1 JSON 파일")
    path = parser.parse_args().batch_file
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise DietError("APPROVAL_REQUIRED")
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise DietError("LIMIT", "batch")
        batch = json.loads(raw)
        store = DietConfig.from_env().store()
        token = getpass("MCP 미리보기 토큰: ")
        key = input("이 배치의 request_key: ")
        ref = approve_at_console(store, batch, token, key)
        print("approval_ref:", ref)
        return 0
    except DietError as exc:
        print(exc.code, file=sys.stderr)
    except (EOFError, KeyboardInterrupt, OSError, UnicodeError, ValueError, RecursionError):
        print("승인을 완료할 수 없습니다.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
