"""Deterministic personal diet summaries from one owner-scoped read snapshot."""
import calendar
import json
import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from diet_records import DietError


KST = timezone(timedelta(hours=9))
NUTRIENTS = ("food_kcal", "carb_g", "protein_g", "fat_g", "sugars_g", "fiber_g", "sodium_mg")
INTAKE = (*NUTRIENTS, "alcohol_kcal", "total_kcal")
GOALS = {"total_kcal": "daily_kcal", "carb_g": "carb_g", "protein_g": "protein_g", "fat_g": "fat_g"}
BODY = ("weight_kg", "skeletal_muscle_kg", "fat_mass_kg", "fat_percent", "lean_weight_kg",
        "bmi", "basal_kcal", "visceral_index", "abdominal_fat_ratio", "waist_cm")
ACTIVITY = ("steps", "active_min", "active_kcal", "total_kcal")
SLOTS = ("breakfast", "lunch", "dinner", "snack")
MAX_CONTEXT_BYTES = 100 * 1024  # Reserve the rest for the MCP text and structured envelopes.


def _stat(value, known, eligible, partial=False):
    if eligible > 1_000_000 or (value is not None and not math.isfinite(value)):
        raise DietError("LIMIT")
    return {"value": value, "known_n": known, "eligible_n": eligible,
            "partial": partial or known < eligible}


def _aggregate(values, *, mean=False):
    values = list(values)
    known = [v for v in values if v is not None]
    value = math.fsum(known) if known else None
    if mean and known:
        value /= len(known)
    return _stat(value, len(known), len(values))


def _complete(stat):
    return None if stat["partial"] else stat["value"]


def _value(obj, field):
    return (obj.get(field) or {}).get("value")


def _alcohol(item, field):
    if "alcohol" not in item:
        return None
    drink = item["alcohol"]
    if drink is None:
        return 0
    return _value(drink, "kcal") if field == "kcal" else drink.get(field)


def _intake(items):
    result = {k: _aggregate(_value(item["nutrition"], k) for item in items) for k in NUTRIENTS}
    result["alcohol_kcal"] = _aggregate(_alcohol(item, "kcal") for item in items)
    # Count fully known items, but retain confirmed food or drink contributions to a partial subtotal.
    contributions = []
    complete = 0
    for item in items:
        food = _value(item["nutrition"], "food_kcal")
        alcohol = _alcohol(item, "kcal")
        if food is not None:
            contributions.append(food)
        if alcohol is not None and (food is not None or item.get("alcohol") is not None):
            contributions.append(alcohol)
        if food is not None and alcohol is not None:
            complete += 1
    result["total_kcal"] = _stat(math.fsum(contributions) if contributions else None,
                                 complete, len(items))
    return result


def _iso_days(start, end):
    return [date.fromordinal(n).isoformat() for n in range(start.toordinal(), end.toordinal() + 1)]


def _shift(day, delta):
    return date.fromordinal(max(1, min(date.max.toordinal(), day.toordinal() + delta)))


def _public(row):
    if row is None:
        return None
    return {k: row[k] for k in ("id", "revision", "source", "source_key", "data")}


def _order(row):
    return row["day_kst"], (row.get("event_utc") or "").removesuffix("Z"), row["id"]


def _period_rows(read, days):
    by_day = {day: {} for day in days}
    for kind in ("meal", "activity", "exercise", "sleep"):
        for row in read.rows(kind, days[0], days[-1]):
            by_day[row["day_kst"]].setdefault(kind, []).append(row)
    goals = sorted(read.rows("goal", end=days[-1]), key=_order)
    next_goal = 0
    goal = None
    for day in days:
        while next_goal < len(goals) and goals[next_goal]["day_kst"] <= day:
            goal = goals[next_goal]
            next_goal += 1
        by_day[day]["goal"] = goal
    return by_day


def _targets(intake, goal):
    goal = goal["data"] if goal else {}
    result = {}
    for metric, field in GOALS.items():
        value, target = _complete(intake[metric]), goal.get(field)
        ratio = value / target * 100 if value is not None and target else None
        result[metric] = _aggregate([ratio])
    return result


def _daily(day, rows):
    meals = rows.get("meal", [])
    foods = [item for row in meals for item in row["data"]["items"]]
    intake = _intake(foods)
    activities = rows.get("activity", [])
    activity = activities[0]["data"] if activities else {}
    activity_stats = {k: _aggregate([activity.get(k)]) for k in ACTIVITY}
    sessions = rows.get("exercise", [])
    sleep = _aggregate(row["data"].get("asleep_min") for row in rows.get("sleep", []))
    exercise = {k: _aggregate(row["data"].get(k) for row in sessions)
                for k in ("duration_min", "exercise_kcal")}
    exercise["sessions"] = _aggregate([len(sessions) if sessions else None])
    consumed, spent = _complete(intake["total_kcal"]), activity.get("total_kcal")
    balance = consumed - spent if consumed is not None and spent is not None else None
    alcohol = _aggregate(_alcohol(item, "volume_ml") for item in foods)
    missing = [k for k in ("meal", "activity", "exercise", "sleep") if not rows.get(k)]
    missing.extend("intake." + k for k, v in intake.items() if _complete(v) is None)
    missing.extend("activity." + k for k, v in activity_stats.items() if _complete(v) is None)
    if _complete(sleep) is None:
        missing.append("sleep.asleep_min")
    if _complete(alcohol) is None:
        missing.append("alcohol.volume_ml")
    missing.extend("exercise." + k for k in ("duration_min", "exercise_kcal")
                   if _complete(exercise[k]) is None)
    targets = _targets(intake, rows.get("goal"))
    return {"day": day, "intake": intake, "target_pct": targets, "activity": activity_stats,
            "exercise": exercise, "alcohol_ml": alcohol, "sleep_min": sleep,
            "balance_kcal": _aggregate([balance]), "missing": missing}


def daily_summary(read, day):
    """Compute one day inside the caller's existing owner-scoped transaction."""
    return _daily(day, _period_rows(read, [day])[day])


def _mean_intake(summaries):
    return {k: _aggregate((_complete(row[k]) for row in summaries), mean=True) for k in INTAKE}


def _period_targets(daily, by_day):
    result = {}
    for metric, field in GOALS.items():
        amounts, targets = [], []
        for row in daily:
            goal = by_day[row["day"]]["goal"]
            target = goal["data"].get(field) if goal else None
            amount = _complete(row["intake"][metric])
            if amount is not None and target:
                amounts.append(amount)
                targets.append(target)
        value = math.fsum(amounts) / math.fsum(targets) * 100 if targets else None
        result[metric] = _stat(value, len(targets), len(daily))
    return result


def _period_total(stats):
    """Period subtotal preserves available daily contributions and flags incomplete days."""
    stats = list(stats)
    known = [s["value"] for s in stats if s["value"] is not None]
    return _stat(math.fsum(known) if known else None,
                 sum(_complete(s) is not None for s in stats), len(stats))


def _period(daily, by_day):
    slots = defaultdict(list)
    missing = []
    for day, rows in by_day.items():
        if not rows.get("meal"):
            missing.append(day)
        for row in rows.get("meal", []):
            meal = row["data"]
            slots[meal["slot"]].append(_intake(meal["items"]))
    exercise_days = [row["exercise"]["sessions"]["value"] for row in daily]
    return {
        "from": daily[0]["day"], "to": daily[-1]["day"], "daily": daily,
        "recorded_meal_days": len(daily) - len(missing), "missing_meal_days": missing,
        "mean_daily_intake": _mean_intake([row["intake"] for row in daily]),
        "by_slot": {slot: _mean_intake(slots[slot]) for slot in SLOTS},
        "goal_attainment_pct": _period_targets(daily, by_day),
        "alcohol": {"beverage_ml": _period_total(row["alcohol_ml"] for row in daily),
                    "alcohol_kcal": _period_total(row["intake"]["alcohol_kcal"] for row in daily)},
        "exercise": {"sessions": _aggregate(exercise_days),
                     "days": _aggregate(1 if n is not None else None for n in exercise_days),
                     "duration_min": _period_total(row["exercise"]["duration_min"] for row in daily)},
        "daily_activity_mean": {k: _aggregate((row["activity"][k]["value"] for row in daily), mean=True)
                                for k in ("steps", "total_kcal")},
        "balance_sum_kcal": _aggregate(row["balance_kcal"]["value"] for row in daily),
        "mean_sleep_min": _aggregate((_complete(row["sleep_min"]) for row in daily), mean=True),
    }


class _WeightSeries:
    def __init__(self, rows, device=None):
        # UTC timestamps are canonical. Later missing values never erase a valid reading.
        self.by_device = defaultdict(dict)
        for row in sorted(rows, key=_order):
            key = row["device_key"]
            if device is not None and device != key:
                continue
            n = date.fromisoformat(row["day_kst"]).toordinal()
            readings = self.by_device[key].setdefault(n, {})
            for field in BODY:
                value = _value(row["data"], field)
                if value is not None:
                    readings[field] = value

    def keys(self, start, end, newest_first=False):
        first = {key: min(days) for key, days in self.by_device.items()}
        days = range(start.toordinal(), end.toordinal() + 1)
        devices = sorted(first, reverse=newest_first)
        for n in reversed(days) if newest_first else days:
            for key in devices:
                if n >= first[key]:
                    yield {"day": date.fromordinal(n).isoformat(), "device_key": key}

    def point(self, key):
        history = self.by_device[key["device_key"]]
        n = date.fromisoformat(key["day"]).toordinal()
        window = [history.get(i, {}).get("weight_kg") for i in range(n - 13, n + 1)]
        current = _aggregate(window[7:], mean=True)
        prior = _aggregate(window[:7], mean=True)
        delta = None
        if current["known_n"] and prior["known_n"]:
            delta = current["value"] - prior["value"]
        return {**key, "last": {f: _aggregate([history.get(n, {}).get(f)]) for f in BODY},
                "mean_weight_7d": current, "previous_mean_weight_7d": prior,
                "week_on_week_kg": _stat(delta, current["known_n"] + prior["known_n"], 14)}


def _section(items, limit):
    selected, total = [], 0
    for item in items:
        total += 1
        if total <= limit:
            selected.append(item)
    if total > 1_000_000:
        raise DietError("LIMIT")
    return {"coverage": {"total": total, "returned": len(selected),
                         "truncated": len(selected) < total}, "items": selected}


def _recent(rows):
    return [_public(row) for row in sorted(rows, key=_order, reverse=True)]


def _size(value):
    # Measure UTF-8, including JSON escaping and whitespace. The MCP layer checks both envelopes.
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def _fit_context(result, sections):
    # Reserve summary and coverage metadata first. Admit recent entries round-robin across sections.
    pending = {}
    for name, section in sections.items():
        pending[name] = list(section["items"])
        section["items"].clear()
        section["coverage"].update(returned=0, truncated=section["coverage"]["total"] > 0)
    size = _size({"success": True, "data": result})
    for i in range(max((len(v) for v in pending.values()), default=0)):
        for name, values in pending.items():
            section = sections[name]
            items = section["items"]
            if i >= len(values) or len(items) != i:
                continue
            # 16 bytes also covers separator and coverage count growth.
            cost = _size(values[i]) + 16
            if size + cost <= MAX_CONTEXT_BYTES:
                size += cost
                items.append(values[i])
                section["coverage"].update(returned=len(items),
                                           truncated=len(items) < section["coverage"]["total"])
    if _size({"success": True, "data": result}) > MAX_CONTEXT_BYTES:
        raise DietError("LIMIT")
    return result


def _context(read, args):
    as_of = date.fromisoformat(args["as_of"]) if "as_of" in args else datetime.now(KST).date()
    start = _shift(as_of, 1 - args.get("recent_days", 7))
    trend_start = _shift(as_of, 1 - args.get("trend_days", 30))
    limit = args.get("section_limit", 30)
    days = _iso_days(start, as_of)
    by_day = _period_rows(read, days)
    daily = [_daily(d, by_day[d]) for d in days]

    def recent_period(kind):
        return _recent(row for records in by_day.values() for row in records.get(kind, []))

    cutoff = as_of.isoformat()
    profiles = _recent(read.rows("profile", end=cutoff))
    profile = profiles[0] if profiles else None
    bodies = sorted(read.rows("body", end=cutoff), key=_order, reverse=True)
    latest = {}
    for row in bodies:
        latest.setdefault(row["device_key"], _public(row))
    trend_floor = _shift(trend_start, -13).isoformat()
    series = _WeightSeries(r for r in bodies if r["day_kst"] >= trend_floor)
    trend = _section(series.keys(trend_start, as_of, newest_first=True), limit)
    trend["items"] = [series.point(k) for k in trend["items"]]
    notes = sorted(read.rows("note", end=cutoff), key=_order, reverse=True)
    week_start = _shift(as_of, -as_of.weekday()).isoformat()
    week_end = _shift(as_of, 6 - as_of.weekday()).isoformat()
    # Menus describe plans for the requested week, including later days within that week.
    menus = read.rows("menu", week_start, week_end)
    meals = recent_period("meal")
    drinks = [{"day": m["data"]["day"], "meal_id": m["id"], "item": item}
              for m in meals for item in m["data"]["items"] if item.get("alcohol") is not None]
    sections = {
        "latest_by_device": _section(latest.values(), limit),
        "meals": _section(meals, limit), "exercises": _section(recent_period("exercise"), limit),
        "activities": _section(recent_period("activity"), limit), "alcohol": _section(drinks, limit),
        "trend": trend, "weekly_menu": _section(_recent(menus), limit),
        "notes": _section((_public(r) for r in notes if r["day_kst"] >= days[0]), limit),
        "active_restrictions": _section((_public(r) for r in notes if
                                         r["data"]["category"] == "restriction" and
                                         r["data"]["status"] == "active" and
                                         (r["data"].get("active_until") or cutoff) >= cutoff), limit),
    }
    result = {
        "as_of": cutoff, "from": days[0], "trend_from": trend_start.isoformat(), "profile": profile,
        "active_goal": _public(by_day[cutoff]["goal"]), "mean_intake": _mean_intake([r["intake"] for r in daily]),
        "guidance": profile["data"].get("guidance") if profile else None,
        "missing": [{"day": r["day"], "fields": r["missing"]} for r in daily if r["missing"]],
        **sections, "alcohol": sections["alcohol"]["items"],
        "alcohol_coverage": sections["alcohol"]["coverage"],
    }
    return _fit_context(result, sections)


def _range(name, args):
    if name == "diet_get_daily_summary":
        start = end = date.fromisoformat(args["day"])
    elif name == "diet_get_weekly_summary":
        day = date.fromisoformat(args["week_of"])
        start, end = _shift(day, -day.weekday()), _shift(day, 6 - day.weekday())
    elif name == "diet_get_monthly_summary":
        start = date.fromisoformat(args["month"] + "-01")
        end = start.replace(day=calendar.monthrange(start.year, start.month)[1])
    else:
        start, end = (date.fromisoformat(args[k]) for k in ("from", "to"))
        if end < start:
            raise DietError("VALIDATION", "to")
        if (end - start).days >= 366:
            raise DietError("LIMIT", "to")
    return start, end


def call_stats(store, name, args):
    """Return the inner success data for validated MCP arguments."""
    try:
        with store.snapshot() as read:
            if name == "diet_get_context":
                return _context(read, args)
            start, end = _range(name, args)
            if name == "diet_get_daily_summary":
                return daily_summary(read, start.isoformat())
            if name == "diet_get_weight_trend":
                rows = read.rows("body", _shift(start, -13).isoformat(), end.isoformat())
                series = _WeightSeries(rows, args.get("device_key"))
                keys = series.keys(start, end)
                page, cursor = read.page(name, args, keys, lambda p: (p["day"], p["device_key"]))
                return {"items": [series.point(k) for k in page], "next_cursor": cursor}
            days = _iso_days(start, end)
            by_day = _period_rows(read, days)
            daily = [_daily(d, by_day[d]) for d in days]
            if name in ("diet_get_weekly_summary", "diet_get_monthly_summary"):
                return _period(daily, by_day)
            if name == "diet_get_energy_balance":
                return {"from": days[0], "to": days[-1], "days": [
                    {"day": r["day"], "intake_kcal": r["intake"]["total_kcal"],
                     "expenditure_kcal": r["activity"]["total_kcal"], "balance_kcal": r["balance_kcal"]}
                    for r in daily], "cumulated_kcal": _aggregate(r["balance_kcal"]["value"] for r in daily)}
            raise DietError("VALIDATION")
    except DietError:
        raise
    except ArithmeticError:
        raise DietError("LIMIT") from None
    except (KeyError, ValueError):
        raise DietError("VALIDATION") from None
