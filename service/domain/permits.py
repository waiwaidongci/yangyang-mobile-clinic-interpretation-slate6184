"""Interpretation permits: deduplicated baseline, frozen shifts and tight usage briefings.

This module extends the interpretation service with the巡诊队 permit workflow:

* Receipts (回单) are keyed by stable permit number.  An identical re-delivery of
  the same number changes nothing; a same-number receipt with contradictory
  content opens a dispute that names the number and blocks shift opening until
  the dispute is adjudicated.
* Only permits whose validity window covers the whole query interval are counted.
* A multilingual permit is one disjoint combination bucket keyed by its sorted
  language set (e.g. ``ar+fr``).  Language-group queries may overlap on such
  buckets; combination-list queries sum disjoint buckets.
* Opening a shift freezes the batch (a snapshot).  Late receipts enter the live
  baseline but never change an already opened shift.
* Every briefing prints integer inclusive ``[lower, upper]`` ranges.  All ranges
  ever printed for a shift are accumulated as constraints on the disjoint bucket
  counts with the public total.  Protected combinations must each remain
  explainable at 0, 1 and 2 permits and every joint assignment in
  ``{0,1,2}**K`` must have a whole-shift distribution behind it.  The planner
  returns the coordinate-wise tightest intervals at a fixed point: no single
  item can be narrowed while the other printed items stay unchanged.

The pure solver functions are independent of SQLite and are exercised directly
by the regression suite.
"""
from __future__ import annotations

import json
from itertools import product
import re
import secrets
import sqlite3
import uuid

from ..codec import payload_hash
from ..errors import ServiceError

# ---------------------------------------------------------------------------
# Constants and small normalization helpers
# ---------------------------------------------------------------------------

TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}\Z")
COMBO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z")
MAX_AT = 4_102_444_799
MAX_WINDOW_SECONDS = 86400 * 90
MAX_RECEIPTS_PER_BATCH = 100
MAX_ITEMS_PER_APPLICATION = 12
PROTECTED_DOMAIN = (0, 1, 2)

LANGUAGE_NAMES = {
    "fr": "法语",
    "ar": "阿语",
    "so": "索马里语",
    "en": "英语",
    "zh": "中文",
    "es": "西班牙语",
    "de": "德语",
    "ja": "日语",
    "ru": "俄语",
    "pt": "葡萄牙语",
    "it": "意大利语",
    "sw": "斯瓦希里语",
}


def language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code)


def combo_key(languages) -> str:
    """Canonical disjoint-bucket key for a permit's full language set."""
    return "+".join(sorted(normalize_languages(languages)))


def normalize_languages(value, *, name="languages", cap=8) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= cap:
        raise ValueError(f"{name} requires a list of 1–{cap} language codes")
    parsed = []
    for entry in value:
        if not isinstance(entry, str) or TOKEN_RE.fullmatch(entry) is None:
            raise ValueError(f"{name} contains an invalid language code: {entry!r}")
        code = entry.lower()
        if code not in parsed:
            parsed.append(code)
    return parsed


def token(value, name, pattern=TOKEN_RE):
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(f"{name} needs a stable identifier of 1–40 characters")
    return value


def bounded_int(value, name, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def normalize_window(data, left="start_at", right="end_at"):
    start = bounded_int(data[left], left, 0, MAX_AT)
    end = bounded_int(data[right], right, 0, MAX_AT)
    if not 0 < end - start <= MAX_WINDOW_SECONDS:
        raise ValueError("Supply a nonempty interval of at most 90 days")
    return start, end


def window_from_data(data: dict):
    """Accept the service's canonical window keys plus common aliases."""
    if "start_at" in data or "end_at" in data:
        return normalize_window(data)
    if "start" in data or "end" in data:
        return normalize_window(data, "start", "end")
    if "from_at" in data or "until_at" in data:
        return normalize_window(data, "from_at", "until_at")
    if "valid_from" in data or "valid_until" in data:
        return normalize_window(data, "valid_from", "valid_until")
    raise ValueError("A query window requires start_at and end_at")


def _pick(data: dict, *names, default=None):
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return default


def shift_id_from(data: dict) -> str:
    return token(_pick(data, "shift_id", "shift", "shift_number"), "shift_id", COMBO_RE)


def report_id_from(data: dict) -> str:
    return token(_pick(data, "report_id", "report_number", "briefing_id",
                       "briefing_no", "report_no"), "report_id", TOKEN_RE)


def normalize_receipt(raw) -> dict:
    """Validate and canonicalize one permit receipt."""
    if not isinstance(raw, dict):
        raise ValueError("A receipt must be a JSON object")
    number = token(_pick(raw, "number", "permit_number", "code"), "number")
    languages = sorted(normalize_languages(
        _pick(raw, "languages", "language", "langs"), name="languages"))
    start_value = _pick(raw, "valid_from", "from_at", "start_at", "start")
    end_value = _pick(raw, "valid_until", "until_at", "end_at", "end")
    start = bounded_int(start_value, "valid_from", 0, MAX_AT)
    end = bounded_int(end_value, "valid_until", 0, MAX_AT)
    if not 0 < end - start <= MAX_WINDOW_SECONDS:
        raise ValueError("Supply a nonempty interval of at most 90 days")
    return {
        "number": number,
        "languages": languages,
        "valid_from": start,
        "valid_until": end,
    }


def receipt_digest(receipt: dict) -> str:
    return payload_hash(receipt)


def covers_window(receipt: dict, start: int, end: int) -> bool:
    """True when the permit is valid for every instant of ``[start, end)``."""
    return receipt["valid_from"] <= start and end <= receipt["valid_until"]


def combo_display(key: str) -> str:
    languages = key.split("+") if key else []
    return "+".join(language_name(code) for code in languages) + f"（{key}）"


# ---------------------------------------------------------------------------
# Baseline compilation (pure)
# ---------------------------------------------------------------------------

def compile_baseline(receipts, start: int, end: int) -> dict:
    """Group window-covering receipts into disjoint combination buckets."""
    selected = [r for r in receipts if covers_window(r, start, end)]
    buckets: dict[str, dict] = {}
    for receipt in selected:
        key = combo_key(receipt["languages"])
        bucket = buckets.setdefault(key, {
            "key": key,
            "languages": sorted(receipt["languages"]),
            "count": 0,
            "numbers": [],
        })
        bucket["count"] += 1
        bucket["numbers"].append(receipt["number"])
    combinations = [buckets[key] for key in sorted(buckets, key=lambda k: (-buckets[k]["count"], k))]
    by_language: dict[str, int] = {}
    for bucket in buckets.values():
        for language in bucket["languages"]:
            by_language[language] = by_language.get(language, 0) + bucket["count"]
    return {
        "window": {"start_at": start, "end_at": end},
        "total": len(selected),
        "combinations": combinations,
        "counts_by_combination": {b["key"]: b["count"] for b in combinations},
        "by_language": dict(sorted(by_language.items())),
        "receipts": sorted(selected, key=lambda r: r["number"]),
    }


# ---------------------------------------------------------------------------
# Query items and linear expressions over bucket variables
# ---------------------------------------------------------------------------

def normalize_item(raw, index: int) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"item {index + 1} must be an object")
    item_id = raw.get("id") or f"item-{index + 1}"
    item_id = token(item_id, "item id")
    priority = raw.get("priority", 0)
    if type(priority) is not int or not -10_000 <= priority <= 10_000:
        raise ValueError(f"item {item_id}: priority must be an integer")
    select = raw.get("select", raw)
    if not isinstance(select, dict):
        raise ValueError(f"item {item_id}: a selector object is required")
    if "combination" in select:
        values = [token(select["combination"], "combination", COMBO_RE)]
        mode = "combinations"
    elif "combinations" in select:
        raw_values = select["combinations"]
        if not isinstance(raw_values, list) or not 1 <= len(raw_values) <= 8:
            raise ValueError(f"item {item_id}: combinations needs 1–8 keys")
        values = []
        for value in raw_values:
            key = token(value, "combination", COMBO_RE)
            if key not in values:
                values.append(key)
        mode = "combinations"
    elif "language" in select:
        values = normalize_languages([select["language"]], name="language", cap=1)
        mode = "languages"
    elif "languages" in select:
        values = normalize_languages(select["languages"], name="languages")
        mode = "languages"
    else:
        raise ValueError(
            f"item {item_id}: selector needs one of combination/combinations/language/languages"
        )
    return {"id": item_id, "priority": priority, "selector": {"mode": mode, "values": values}}


def normalize_items(raw_items) -> list[dict]:
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= MAX_ITEMS_PER_APPLICATION:
        raise ValueError(f"items must be an array of 1–{MAX_ITEMS_PER_APPLICATION} queries")
    items = [normalize_item(raw, i) for i, raw in enumerate(raw_items)]
    ids = [item["id"] for item in items]
    if len(set(ids)) != len(ids):
        raise ValueError("item ids must be unique within one application")
    return items


def compile_expression(item: dict, keys: list[str], counts: dict[str, int]) -> dict:
    """Compile one item into 0/1 coefficients over the canonical sorted buckets."""
    index = {key: i for i, key in enumerate(keys)}
    coeffs = [0] * len(keys)
    mode = item["selector"]["mode"]
    values = item["selector"]["values"]
    if mode == "combinations":
        for key in values:
            if key in index:
                coeffs[index[key]] = 1
    else:
        wanted = set(values)
        for i, key in enumerate(keys):
            bucket_languages = set(key.split("+"))
            if bucket_languages.issuperset(wanted):
                coeffs[i] = 1
    truth = sum(coeffs[i] * counts.get(keys[i], 0) for i in range(len(keys)))
    label = render_selector(item["selector"], keys)
    return {"id": item["id"], "priority": item["priority"], "selector": item["selector"],
            "coeffs": tuple(coeffs), "truth": truth, "label": label}


def render_selector(selector: dict, keys: list[str] | None = None) -> str:
    mode = selector["mode"]
    values = selector["values"]
    if mode == "combinations":
        labels = []
        for key in values:
            if keys is not None and key in keys:
                labels.append(combo_display(key))
            else:
                labels.append(combo_display(key))
        if len(labels) == 1:
            return labels[0]
        return "合计（" + "、".join(labels) + "）"
    names = "+".join(language_name(code) for code in values)
    return f"{names}语别"


def render_paper_line(expr: dict, lower: int, upper: int) -> str:
    if lower == upper:
        return f"{expr['label']}：{lower} 张"
    return f"{expr['label']}：{lower}–{upper} 张（含端点）"


# ---------------------------------------------------------------------------
# Integer constraint solver
#
# Variables are the disjoint combination buckets with non-negative integer
# counts.  Every world satisfies sum(x) == total and a list of interval
# constraints on non-negative linear expressions (our expressions are 0/1 sums).
# ---------------------------------------------------------------------------

def enumerate_distributions(keys, total: int):
    """Yield every tuple ``(x_0, ..., x_{m-1})`` of non-negative ints summing to total."""
    m = len(keys)
    if m == 0:
        if total == 0:
            yield ()
        return

    def compose(pos: int, remaining: int, current: list[int]):
        if pos == m - 1:
            yield tuple(current + [remaining])
            return
        for value in range(remaining + 1):
            current.append(value)
            yield from compose(pos + 1, remaining - value, current)
            current.pop()

    yield from compose(0, total, [])


def _prune_constraints(constraints, assign, assigned_mask, remaining_sum):
    """Return False when partial assignment already violates interval bounds."""
    for coeffs, low, high in constraints:
        contributed = 0
        max_future = 0
        for j, coefficient in enumerate(coeffs):
            if coefficient == 0:
                continue
            if assigned_mask[j]:
                contributed += coefficient * assign[j]
            else:
                # Each remaining bucket can hold at most the whole residual total.
                max_future += coefficient * remaining_sum
        if contributed > high or contributed + max_future < low:
            return False
    return True


def solve_assignment(keys, total: int, constraints=(), fixed=None):
    """Find one whole-shift distribution satisfying total + constraints.

    ``constraints`` is an iterable of ``(coeffs_tuple, lower, upper)``.
    ``fixed`` maps bucket index to a required value.  Returns the assignment
    tuple or ``None``.
    """
    m = len(keys)
    if m == 0:
        if total != 0 or any(low > 0 or high < 0 for _, low, high in constraints):
            return None
        return ()
    fixed = dict(fixed or {})
    for j, value in fixed.items():
        if not (0 <= j < m and type(value) is int and value >= 0):
            raise ValueError("invalid fixed bucket assignment")
    if sum(fixed.values()) > total:
        return None
    constraints = [(tuple(c), int(lo), int(hi)) for c, lo, hi in constraints]
    for coeffs, low, high in constraints:
        if len(coeffs) != m or low > high:
            raise ValueError("malformed constraint")

    assign = [0] * m
    assigned_mask = [False] * m
    # Fixed variables first, then the rest in canonical order.
    order = sorted(range(m), key=lambda j: (0 if j in fixed else 1, j))

    def dfs(pos: int, remaining: int):
        if pos == m:
            if remaining != 0:
                return None
            for coeffs, low, high in constraints:
                value = sum(c * assign[j] for j, c in enumerate(coeffs))
                if not low <= value <= high:
                    return None
            return tuple(assign)
        j = order[pos]
        if j in fixed:
            values = (fixed[j],)
        else:
            values = range(remaining + 1)
        for value in values:
            if value < 0 or value > remaining:
                continue
            assign[j] = value
            assigned_mask[j] = True
            if _prune_constraints(constraints, assign, assigned_mask, remaining - value):
                found = dfs(pos + 1, remaining - value)
                if found is not None:
                    return found
            assigned_mask[j] = False
            assign[j] = 0
        return None

    return dfs(0, total)


def protection_check(keys, total: int, constraints, protected_idx,
                     domain=PROTECTED_DOMAIN):
    """Check the strong protection rule.

    For every joint assignment of the protected buckets to values in
    ``domain`` (default 0/1/2) there must be a total-matching distribution
    satisfying every printed constraint.  Returns ``(ok, witnesses, failure)``
    where ``witnesses`` maps a protected-value tuple to its distribution.
    """
    protected_idx = list(protected_idx)
    witnesses: dict[tuple[int, ...], tuple[int, ...]] = {}
    for combo in product(domain, repeat=len(protected_idx)):
        if sum(combo) > total:
            return False, witnesses, {"kind": "total", "protected": combo,
                                     "reason": f"公开总张数 {total} 容不下受保护组合搭配 {combo}"}
        fixed = {idx: value for idx, value in zip(protected_idx, combo)}
        solution = solve_assignment(keys, total, constraints, fixed=fixed)
        if solution is None:
            return False, witnesses, {
                "kind": "constraints", "protected": combo,
                "reason": f"已印数字与受保护搭配 {combo} 不相容，找不到总数为 {total} 的整班分布",
            }
        witnesses[combo] = solution
    return True, witnesses, None


def expression_cap(expr: dict, total: int) -> int:
    return sum(expr["coeffs"]) * total if any(c > 1 for c in expr["coeffs"]) else total


# ---------------------------------------------------------------------------
# Tightest safe interval planning
# ---------------------------------------------------------------------------

def _interval_constraint(expr: dict, lower: int, upper: int):
    return (expr["coeffs"], lower, upper)


def _largest_feasible_lower(keys, expr, active, protected_idx, total, current_l, fixed_h, truth):
    """Largest lower bound ``l`` in [current_l, truth] with protection still feasible."""
    def feasible(lower):
        ok, _, _ = protection_check(
            keys, total,
            [*active, _interval_constraint(expr, lower, fixed_h)], protected_idx,
        )
        return ok

    if not feasible(current_l):
        # Should not happen on a maintained feasible vector; fall back to 0.
        current_l = 0
        if not feasible(0):
            return None
    lo, hi = current_l, truth
    best = current_l
    while lo <= hi:
        mid = (lo + hi) // 2
        if feasible(mid):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _smallest_feasible_upper(keys, expr, active, protected_idx, total, fixed_l, current_h, cap):
    """Smallest upper bound ``h`` in [truth, current_h] (search extended to cap)."""
    def feasible(upper):
        ok, _, _ = protection_check(
            keys, total,
            [*active, _interval_constraint(expr, fixed_l, upper)], protected_idx,
        )
        return ok

    low, high = expr["truth"], max(current_h, expr["truth"])
    if not feasible(high):
        # Widen the search up to the absolute expression cap.
        high = cap
        if not feasible(high):
            return None
    best = high
    lo, hi = low, high
    while lo <= hi:
        mid = (lo + hi) // 2
        if feasible(mid):
            best = mid
            hi = mid - 1
        else:
            lo = mid + 1
    return best


def tighten_item_interval(keys, expr, active, protected_idx, total, lower, upper):
    """Coordinate endpoint tightening for one item given the other constraints."""
    truth = expr["truth"]
    cap = expression_cap(expr, total)
    lower = max(0, min(lower, truth))
    upper = max(truth, min(upper, cap))
    for _ in range(8):
        new_l = _largest_feasible_lower(
            keys, expr, active, protected_idx, total, lower, upper, truth)
        if new_l is None:
            return None
        new_h = _smallest_feasible_upper(
            keys, expr, active, protected_idx, total, new_l, upper, cap)
        if new_h is None:
            return None
        if (new_l, new_h) == (lower, upper):
            return [lower, upper]
        lower, upper = new_l, new_h
    return [lower, upper]


def plan_application(*, snapshot: dict, prior_constraints=(), items: list[dict],
                     protected_keys=()) -> dict:
    """Decide the printed intervals for one application against all prior prints.

    Returns ``{"intervals": [[l,h], ...] aligned with ``items``,
    "order": [indices], "witnesses": ..., "tightness_verified": bool}``.

    Raises ``ServiceError(409, "briefing_cannot_issue")`` when even the public
    total plus the already issued numbers cannot accommodate protection.
    """
    keys = list(snapshot["keys"])
    total = snapshot["total"]
    counts = snapshot["combinations"]
    counts_by_key = {key: bucket["count"] for key, bucket in counts.items()}
    key_index = {key: i for i, key in enumerate(keys)}
    missing = [key for key in protected_keys if key not in key_index]
    if missing:
        raise ServiceError(422, "unknown_protected_combination",
                           f"保护名单包含本班不存在的语种组合：{missing}")
    protected_idx = [key_index[key] for key in protected_keys]
    exprs = [compile_expression(item, keys, counts_by_key) for item in items]
    prior = [tuple(c) if not isinstance(c, tuple) else c for c in prior_constraints]
    prior = [(tuple(constraint[0]), int(constraint[1]), int(constraint[2]))
             for constraint in prior]

    ok, _, failure = protection_check(keys, total, prior, protected_idx)
    if not ok:
        raise ServiceError(409, "briefing_cannot_issue",
                           "本班已发出的数字与公开总张数无法容纳保护搭配，停止开报："
                           + failure["reason"],
                           details={"reason": failure["reason"], "failure": failure})

    order = sorted(range(len(items)), key=lambda i: (items[i]["priority"], i))
    intervals: list[list[int] | None] = [None] * len(items)

    # Phase 1 — priority construction.  Earlier items claim precision first;
    # later items are still free to absorb protection slack.  Each item starts
    # from its fully wide interval (known feasible) and is tightened to the
    # narrowest interval compatible with the earlier fixed items.
    for pos, i in enumerate(order):
        active = list(prior)
        for j in order[:pos]:
            active.append(_interval_constraint(exprs[j], intervals[j][0], intervals[j][1]))
        cap = expression_cap(exprs[i], total)
        result = tighten_item_interval(
            keys, exprs[i], active, protected_idx, total, 0, cap,
        )
        if result is None:
            raise ServiceError(409, "briefing_cannot_issue",
                               f"第 {i + 1} 个问项无法在保护要求下给出可解释范围")
        intervals[i] = result

    # Phase 2 — coordinate descent to the exact per-item fixed point.
    for _pass in range(64):
        changed = False
        for i in order:
            active = list(prior)
            for j in range(len(items)):
                if j == i:
                    continue
                active.append(_interval_constraint(exprs[j], intervals[j][0], intervals[j][1]))
            tightened = tighten_item_interval(
                keys, exprs[i], active, protected_idx, total,
                intervals[i][0], intervals[i][1])
            if tightened != intervals[i]:
                intervals[i] = tightened
                changed = True
        if not changed:
            break

    final_constraints = list(prior)
    for i, expr in enumerate(exprs):
        final_constraints.append(_interval_constraint(expr, intervals[i][0], intervals[i][1]))  # type: ignore[index]

    ok, witnesses, failure = protection_check(keys, total, final_constraints, protected_idx)
    if not ok:
        raise ServiceError(409, "briefing_cannot_issue",
                           "规划结果未通过保护核对，停止开报：" + failure["reason"],
                           details={"reason": failure["reason"], "failure": failure})

    tight = verify_individual_tightness(
        keys, total, prior, exprs, intervals, protected_idx)  # type: ignore[arg-type]
    if not tight:
        # The issuance criterion requires every item to be individually at its
        # tightest compatible interval; never ship a plan that fails it.
        raise ServiceError(
            409, "briefing_cannot_issue",
            "规划的区间仍存在可单独收窄的问项，未达到逐项最紧要求，停止开报")

    witness_view = _serialize_witnesses(keys, protected_keys, witnesses)
    return {
        "keys": keys,
        "exprs": exprs,
        "intervals": intervals,
        "order": order,
        "witnesses": witness_view,
        "tightness_verified": tight,
    }


def verify_individual_tightness(keys, total, prior, exprs, intervals, protected_idx) -> bool:
    """Return True when no single printed endpoint can move one step inward."""
    for i, expr in enumerate(exprs):
        lower, upper = intervals[i]
        truth = expr["truth"]
        others = list(prior)
        for j, other in enumerate(exprs):
            if j == i:
                continue
            others.append(_interval_constraint(other, intervals[j][0], intervals[j][1]))
        if lower < truth:
            ok, _, _ = protection_check(
                keys, total, [*others, _interval_constraint(expr, lower + 1, upper)],
                protected_idx)
            if ok:
                return False
        if upper > truth:
            ok, _, _ = protection_check(
                keys, total, [*others, _interval_constraint(expr, lower, upper - 1)],
                protected_idx)
            if ok:
                return False
    return True


def _serialize_witnesses(keys, protected_keys, witnesses):
    if not witnesses:
        return {}
    result = {}
    for combo, assignment in witnesses.items():
        label = ",".join(f"{key}={value}" for key, value in zip(protected_keys, combo))
        result[label] = {key: value for key, value in zip(keys, assignment)}
    return result


def reconcile_printed_set(*, snapshot: dict, printed: list[dict], protected_keys=()) -> dict:
    """Independently reconcile every printed range of one shift."""
    keys = list(snapshot["keys"])
    total = snapshot["total"]
    key_index = {key: i for i, key in enumerate(keys)}
    protected_idx = [key_index[key] for key in protected_keys if key in key_index]
    constraints = []
    numbered = []
    for row in printed:
        coeffs = tuple(row["coeffs"])
        lower, upper = int(row["lower"]), int(row["upper"])
        constraints.append((coeffs, lower, upper))
        numbered.append({"report_id": row.get("report_id"), "item_id": row.get("item_id"),
                         "lower": lower, "upper": upper})
    solution = solve_assignment(keys, total, constraints)
    consistent = solution is not None
    protection_ok, witnesses, failure = protection_check(
        keys, total, constraints, protected_idx)
    issues = []
    if not consistent:
        issues.append("全部已印范围与公开总张数不相容，找不到整班分布")
    if not protection_ok:
        issues.append(failure["reason"] if failure else "保护搭配无法解释")
    return {
        "shift_id": snapshot.get("shift_id"),
        "total": total,
        "report_item_count": len(printed),
        "printed_numbers": numbered,
        "consistent": consistent,
        "protection_holds": protection_ok,
        "feasible_distribution": dict(zip(keys, solution)) if solution else None,
        "protection_witnesses": _serialize_witnesses(keys, protected_keys, witnesses),
        "issues": issues,
        "ok": consistent and protection_ok,
    }


# ---------------------------------------------------------------------------
# SQLite persistence and action layer
# ---------------------------------------------------------------------------

_CACHE: dict[str, tuple[int, list[dict]]] = {}


def configure(db: sqlite3.Connection) -> None:
    statements = (
        """
        CREATE TABLE IF NOT EXISTS permit_receipts (
            number TEXT PRIMARY KEY,
            languages TEXT NOT NULL,
            valid_from INTEGER NOT NULL,
            valid_until INTEGER NOT NULL,
            digest TEXT NOT NULL,
            deliveries INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'clean',
            first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS permit_receipt_versions (
            number TEXT NOT NULL,
            digest TEXT NOT NULL,
            payload TEXT NOT NULL,
            seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (number, digest)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS permit_disputes (
            number TEXT PRIMARY KEY,
            first_digest TEXT NOT NULL,
            conflicting_digest TEXT NOT NULL,
            detail TEXT NOT NULL,
            resolved INTEGER NOT NULL DEFAULT 0,
            resolution TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            resolved_at TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS permit_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS permit_shifts (
            shift_id TEXT PRIMARY KEY,
            start_at INTEGER NOT NULL,
            end_at INTEGER NOT NULL,
            total INTEGER NOT NULL,
            protected TEXT NOT NULL,
            snapshot TEXT NOT NULL,
            note TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS permit_briefings (
            report_id TEXT PRIMARY KEY,
            shift_id TEXT NOT NULL REFERENCES permit_shifts(shift_id),
            application_id TEXT,
            request_digest TEXT,
            station TEXT,
            items TEXT NOT NULL,
            constraints TEXT NOT NULL,
            paper TEXT NOT NULL,
            plan TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (shift_id, application_id)
        )
        """,
        "INSERT OR IGNORE INTO permit_meta(key, value) VALUES ('state_version', '0')",
    )
    for statement in statements:
        db.execute(statement)
    # A per-file token makes the process-wide coverage cache safe if a database
    # path is deleted and recreated inside one long-running test process.
    db.execute(
        "INSERT OR IGNORE INTO permit_meta(key, value) VALUES('cache_token', ?)",
        (secrets.token_hex(8),),
    )


def _version(db) -> int:
    row = db.execute("SELECT value FROM permit_meta WHERE key='state_version'").fetchone()
    return int(row["value"]) if row else 0


def _bump_version(db) -> None:
    db.execute(
        "UPDATE permit_meta SET value=CAST(CAST(value AS INTEGER)+1 AS TEXT) WHERE key='state_version'"
    )


def _db_path(db) -> str:
    row = db.execute("PRAGMA database_list").fetchone()
    return row[2] if row and row[2] else ":memory:"


def _all_receipt_rows(db) -> list[dict]:
    return [dict(row) for row in db.execute(
        "SELECT number, languages, valid_from, valid_until, digest, deliveries, status "
        "FROM permit_receipts ORDER BY number")]


def _cached_receipts(db) -> tuple[int, list[dict]]:
    path = _db_path(db)
    token_row = db.execute(
        "SELECT value FROM permit_meta WHERE key='cache_token'").fetchone()
    cache_key = (path, token_row["value"] if token_row else "missing-token")
    version = _version(db)
    cached = _CACHE.get(cache_key)
    if cached is not None and cached[0] == version:
        return cached
    rows = _all_receipt_rows(db)
    _CACHE[cache_key] = (version, rows)
    return version, rows


def _row_to_receipt(row: dict) -> dict:
    return {
        "number": row["number"],
        "languages": json.loads(row["languages"]),
        "valid_from": row["valid_from"],
        "valid_until": row["valid_until"],
    }


def _unresolved_disputes(db) -> list[dict]:
    return [dict(row) for row in db.execute(
        "SELECT number, first_digest, conflicting_digest, detail, created_at "
        "FROM permit_disputes WHERE resolved=0 ORDER BY number")]


def _dispute_view(row: dict) -> dict:
    import json
    detail = json.loads(row["detail"])
    return {
        "number": row["number"],
        "first_digest": row["first_digest"],
        "conflicting_digest": row["conflicting_digest"],
        "existing": detail.get("existing"),
        "incoming": detail.get("incoming"),
        "created_at": row["created_at"],
    }


def coverage(db, data: dict) -> dict:
    """Registrar's language-coverage entry: the live in-hospital baseline."""
    start, end = window_from_data(data)
    _, rows = _cached_receipts(db)
    clean_receipts = []
    for row in rows:
        if row["status"] == "clean":
            clean_receipts.append(_row_to_receipt(row))
    baseline = compile_baseline(clean_receipts, start, end)
    disputes = [_dispute_view(row) for row in _unresolved_disputes(db)]
    relevant = [d for d in disputes if _dispute_touches_window(db, d["number"], start, end)]
    result = {
        "window": baseline["window"],
        "status": "disputed" if relevant else "ok",
        "total": baseline["total"],
        "combination_count": len(baseline["combinations"]),
        "combinations": [
            {**bucket, "language_labels": [language_name(code) for code in bucket["languages"]]}
            for bucket in baseline["combinations"]
        ],
        "counts_by_combination": baseline["counts_by_combination"],
        "by_language": baseline["by_language"],
        "receipts": [
            {**r, "language_labels": [language_name(c) for c in r["languages"]]}
            for r in baseline["receipts"]
        ],
        "disputed_numbers": [d["number"] for d in relevant],
        "disputes": relevant,
        "state_version": _version(db),
    }
    return result


def _dispute_touches_window(db, number: str, start: int, end: int) -> bool:
    """A dispute blocks a window batch if any stored version covers the window."""
    for row in db.execute(
        "SELECT payload FROM permit_receipt_versions WHERE number=?", (number,)
    ):
        import json
        receipt = json.loads(row["payload"])
        if covers_window(receipt, start, end):
            return True
    return False


def ingest_receipt(db, data: dict) -> dict:
    payload = data
    if isinstance(data, dict) and "number" not in data and isinstance(data.get("receipt"), dict):
        payload = data["receipt"]
    receipt = normalize_receipt(payload)
    outcome = _ingest_one(db, receipt)
    return {"outcome": outcome["outcome"], "number": receipt["number"],
            "baseline_changed": outcome["changed"], **{k: v for k, v in outcome.items()
                                                       if k in ("dispute",)}}


def _ingest_one(db, receipt: dict) -> dict:
    import json
    number = receipt["number"]
    digest = receipt_digest(receipt)
    db.execute(
        "INSERT OR IGNORE INTO permit_receipt_versions(number, digest, payload) VALUES(?,?,?)",
        (number, digest, json.dumps(receipt, ensure_ascii=False, sort_keys=True)),
    )
    existing = db.execute("SELECT * FROM permit_receipts WHERE number=?", (number,)).fetchone()
    if existing is None:
        db.execute(
            "INSERT INTO permit_receipts(number, languages, valid_from, valid_until, digest, "
            "deliveries, status) VALUES(?,?,?,?,?,1,'clean')",
            (number, json.dumps(receipt["languages"], ensure_ascii=False),
             receipt["valid_from"], receipt["valid_until"], digest),
        )
        _bump_version(db)
        return {"outcome": "recorded", "changed": True}

    if existing["digest"] == digest:
        # Same number, identical receipt re-delivered: the baseline is untouched.
        db.execute(
            "UPDATE permit_receipts SET deliveries=deliveries+1, last_seen_at=CURRENT_TIMESTAMP "
            "WHERE number=?", (number,),
        )
        return {"outcome": "duplicate", "changed": False, "deliveries": existing["deliveries"] + 1}

    # Same number but contradictory content: record the disputed number and hold.
    dispute = db.execute("SELECT * FROM permit_disputes WHERE number=?", (number,)).fetchone()
    if dispute is not None and not dispute["resolved"] and dispute["conflicting_digest"] == digest:
        db.execute("UPDATE permit_receipts SET last_seen_at=CURRENT_TIMESTAMP WHERE number=?",
                   (number,))
        return {"outcome": "disputed", "changed": False}

    existing_receipt = {
        "number": existing["number"],
        "languages": json.loads(existing["languages"]),
        "valid_from": existing["valid_from"],
        "valid_until": existing["valid_until"],
    }
    detail = json.dumps({"existing": existing_receipt, "incoming": receipt},
                        ensure_ascii=False, sort_keys=True)
    if dispute is None:
        db.execute(
            "INSERT INTO permit_disputes(number, first_digest, conflicting_digest, detail) "
            "VALUES(?,?,?,?)",
            (number, existing["digest"], digest, detail),
        )
    else:
        db.execute(
            "UPDATE permit_disputes SET first_digest=?, conflicting_digest=?, detail=?, "
            "resolved=0, resolution=NULL, resolved_at=NULL WHERE number=?",
            (existing["digest"], digest, detail, number),
        )
    db.execute("UPDATE permit_receipts SET status='disputed', last_seen_at=CURRENT_TIMESTAMP "
               "WHERE number=?", (number,))
    _bump_version(db)
    return {"outcome": "disputed", "changed": True,
            "dispute": {"number": number, "existing": existing_receipt, "incoming": receipt}}


def ingest_batch(db, data: dict) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("receipts", data.get("rows")), list):
        raise ValueError("receipts must be an array of receipt objects")
    raw_receipts = data.get("receipts") or data.get("rows")
    if not 1 <= len(raw_receipts) <= MAX_RECEIPTS_PER_BATCH:
        raise ValueError(f"receipts must contain 1–{MAX_RECEIPTS_PER_BATCH} records")
    results, rejected = [], []
    counts = {"recorded": 0, "duplicate": 0, "disputed": 0}
    for offset, raw in enumerate(raw_receipts, 1):
        try:
            receipt = normalize_receipt(raw)
            outcome = _ingest_one(db, receipt)
            counts[outcome["outcome"]] += 1
            results.append({"line": offset, "number": receipt["number"],
                            "outcome": outcome["outcome"]})
        except (ValueError, KeyError, TypeError) as exc:
            rejected.append({"line": offset, "reason": str(exc)})
    if not results and rejected:
        raise ServiceError(422, "empty_receipt_batch", "All receipts were rejected",
                           details={"rejected": rejected})
    return {"results": results, "rejected": rejected, **counts}


def list_disputes(db, data: dict) -> dict:
    rows = _unresolved_disputes(db)
    return {"disputes": [_dispute_view(row) for row in rows], "count": len(rows)}


def resolve_dispute(db, data: dict) -> dict:
    import json
    number = token(data.get("number"), "number")
    choice = data.get("choice", "keep_first")
    dispute = db.execute("SELECT * FROM permit_disputes WHERE number=?", (number,)).fetchone()
    if dispute is None:
        raise ServiceError(404, "dispute_not_found", f"没有编号为 {number} 的争议回单")
    if dispute["resolved"]:
        return {"number": number, "resolved": True, "already_resolved": True,
                "resolution": dispute["resolution"]}
    if choice == "keep_first":
        digest = dispute["first_digest"]
    elif choice == "use_incoming":
        digest = dispute["conflicting_digest"]
    elif choice == "receipt":
        chosen = normalize_receipt(data.get("receipt"))
        if chosen["number"] != number:
            raise ValueError("resolution receipt number must match the disputed number")
        digest = receipt_digest(chosen)
        db.execute(
            "INSERT OR IGNORE INTO permit_receipt_versions(number, digest, payload) VALUES(?,?,?)",
            (number, digest, json.dumps(chosen, ensure_ascii=False, sort_keys=True)),
        )
    else:
        raise ValueError("choice must be keep_first, use_incoming or receipt")
    version = db.execute(
        "SELECT payload FROM permit_receipt_versions WHERE number=? AND digest=?",
        (number, digest),).fetchone()
    if version is None:
        raise ServiceError(409, "dispute_version_missing", "争议对应的回单内容已不存在")
    receipt = json.loads(version["payload"])
    db.execute(
        "UPDATE permit_receipts SET languages=?, valid_from=?, valid_until=?, digest=?, "
        "status='clean', last_seen_at=CURRENT_TIMESTAMP WHERE number=?",
        (json.dumps(receipt["languages"], ensure_ascii=False), receipt["valid_from"],
         receipt["valid_until"], digest, number),
    )
    db.execute(
        "UPDATE permit_disputes SET resolved=1, resolution=?, resolved_at=CURRENT_TIMESTAMP "
        "WHERE number=?", (choice, number),
    )
    _bump_version(db)
    return {"number": number, "resolved": True, "resolution": choice, "receipt": receipt}


# ---------------------------------------------------------------------------
# Shift snapshots
# ---------------------------------------------------------------------------

def _load_shift(db, shift_id: str) -> dict:
    row = db.execute("SELECT * FROM permit_shifts WHERE shift_id=?", (shift_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "shift_not_found", f"找不到班次 {shift_id}")
    import json
    return {**dict(row), "protected_list": json.loads(row["protected"]),
            "snapshot_data": json.loads(row["snapshot"])}


def open_shift(db, data: dict) -> dict:
    start, end = window_from_data(data)
    protected_raw = data.get("protected_combinations", data.get("protected", []))
    if not isinstance(protected_raw, list) or not len(protected_raw) <= 8:
        raise ValueError("protected_combinations must be a list of at most 8 combo keys")
    protected = []
    for key in protected_raw:
        key = token(key, "protected_combinations", COMBO_RE)
        if key not in protected:
            protected.append(key)
    note = data.get("note")
    if note is not None:
        if not isinstance(note, str) or len(note) > 200:
            raise ValueError("note must be a text of at most 200 characters")
        note = note.strip() or None

    shift_id = _pick(data, "shift_id", "shift", "shift_number")
    if shift_id is not None:
        shift_id = token(shift_id, "shift_id", COMBO_RE)
        existing = db.execute("SELECT * FROM permit_shifts WHERE shift_id=?", (shift_id,)).fetchone()
        if existing is not None:
            import json
            if existing["start_at"] != start or existing["end_at"] != end \
                    or json.loads(existing["protected"]) != protected:
                raise ServiceError(409, "shift_conflict",
                                   f"班次 {shift_id} 已以不同圈定参数开班")
            snapshot = json.loads(existing["snapshot"])
            view = _shift_view(existing, snapshot, already_open=True)
            view["report_count"] = db.execute(
                "SELECT COUNT(*) AS n FROM permit_briefings WHERE shift_id=?",
                (shift_id,)).fetchone()["n"]
            return view

    _, rows = _cached_receipts(db)
    clean = [_row_to_receipt(r) for r in rows if r["status"] == "clean"]
    disputed = _unresolved_disputes(db)
    blocking = [d["number"] for d in disputed
                if _dispute_touches_window(db, d["number"], start, end)]
    if blocking:
        raise ServiceError(
            409, "permit_batch_disputed",
            "本批许可存在内容相抵的同号回单，争议编号：" + "、".join(blocking)
            + "；请先指出并处理争议，再圈定班次开报。",
            details={"disputed_numbers": blocking,
                     "disputes": [_dispute_view(d) for d in disputed
                                  if d["number"] in blocking]},
        )

    baseline = compile_baseline(clean, start, end)
    keys = [bucket["key"] for bucket in baseline["combinations"]]
    unknown_protected = [key for key in protected if key not in keys]
    if unknown_protected:
        raise ValueError(f"保护名单中的组合不在本班批次内：{unknown_protected}")

    if shift_id is None:
        shift_id = "SH-" + uuid.uuid4().hex[:12].upper()

    snapshot = {
        "shift_id": shift_id,
        "start_at": start,
        "end_at": end,
        "total": baseline["total"],
        "keys": keys,
        "combinations": {b["key"]: {
            "key": b["key"], "languages": b["languages"], "count": b["count"],
            "numbers": b["numbers"],
        } for b in baseline["combinations"]},
        "receipts": baseline["receipts"],
    }
    import json
    db.execute(
        "INSERT INTO permit_shifts(shift_id, start_at, end_at, total, protected, snapshot, note) "
        "VALUES(?,?,?,?,?,?,?)",
        (shift_id, start, end, baseline["total"],
         json.dumps(protected, ensure_ascii=False),
         json.dumps(snapshot, ensure_ascii=False, sort_keys=True), note),
    )
    row = db.execute("SELECT * FROM permit_shifts WHERE shift_id=?", (shift_id,)).fetchone()
    return _shift_view(row, snapshot)


def _shift_view(row, snapshot: dict, *, already_open: bool = False) -> dict:
    report_count = 0
    return {
        "shift_id": row["shift_id"],
        "start_at": row["start_at"],
        "end_at": row["end_at"],
        "total": row["total"],
        "protected_combinations": json_loads(row["protected"]),
        "combinations": [
            {**snapshot["combinations"][key],
             "language_labels": [language_name(c) for c in snapshot["combinations"][key]["languages"]]}
            for key in snapshot["keys"]
        ],
        "by_language": _language_totals(snapshot),
        "note": row["note"],
        "status": row["status"],
        "created_at": row["created_at"],
        "report_count": report_count,
        "already_open": already_open,
    }


def json_loads(value):
    import json
    return json.loads(value)


def _language_totals(snapshot: dict) -> dict:
    totals: dict[str, int] = {}
    for key in snapshot["keys"]:
        bucket = snapshot["combinations"][key]
        for language in bucket["languages"]:
            totals[language] = totals.get(language, 0) + bucket["count"]
    return dict(sorted(totals.items()))


def inspect_shift(db, data: dict) -> dict:
    shift_id = shift_id_from(data)
    row = db.execute("SELECT * FROM permit_shifts WHERE shift_id=?", (shift_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "shift_not_found", f"找不到班次 {shift_id}")
    import json
    snapshot = json.loads(row["snapshot"])
    view = _shift_view(row, snapshot)
    view["report_count"] = db.execute(
        "SELECT COUNT(*) AS n FROM permit_briefings WHERE shift_id=?", (shift_id,)
    ).fetchone()["n"]
    view["reports"] = [dict(r) for r in db.execute(
        "SELECT report_id, application_id, station, created_at FROM permit_briefings "
        "WHERE shift_id=? ORDER BY rowid", (shift_id,))]
    return view


def close_shift(db, data: dict) -> dict:
    shift_id = shift_id_from(data)
    row = db.execute("SELECT status FROM permit_shifts WHERE shift_id=?", (shift_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "shift_not_found", f"找不到班次 {shift_id}")
    db.execute("UPDATE permit_shifts SET status='closed' WHERE shift_id=?", (shift_id,))
    return {"shift_id": shift_id, "status": "closed"}


# ---------------------------------------------------------------------------
# Briefing issuance, readback and reconciliation
# ---------------------------------------------------------------------------

def _prior_constraints(db, shift_id: str):
    """All printed constraints accumulated for a shift, in issuance order."""
    rows = db.execute(
        "SELECT items FROM permit_briefings WHERE shift_id=? ORDER BY rowid", (shift_id,)
    ).fetchall()
    constraints = []
    for row in rows:
        import json
        for item in json.loads(row["items"]):
            constraints.append((tuple(item["coeffs"]), item["lower"], item["upper"]))
    return constraints


def issue_briefing(db, data: dict) -> dict:
    shift_id = shift_id_from(data)
    shift = _load_shift(db, shift_id)
    if shift["status"] != "open":
        raise ServiceError(409, "shift_closed", f"班次 {shift_id} 已封班，不能继续开报")
    snapshot = shift["snapshot_data"]
    protected = shift["protected_list"]

    application_id = (data.get("application_id") or data.get("request_key")
                      or data.get("request_id"))
    if application_id is not None:
        application_id = token(application_id, "application_id", TOKEN_RE)
    station = data.get("station")
    if station is not None:
        if not isinstance(station, str) or not 1 <= len(station) <= 60 or not station.strip():
            raise ValueError("station must be a nonempty text of at most 60 characters")
        station = station.strip()
    note = data.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > 200):
        raise ValueError("note must be a text of at most 200 characters")

    items = normalize_items(_pick(data, "items", "queries", "questions", default=[]))
    request_digest = payload_hash({"items": items, "station": station, "note": note})

    if application_id is not None:
        prior = db.execute(
            "SELECT * FROM permit_briefings WHERE shift_id=? AND application_id=?",
            (shift_id, application_id)).fetchone()
        if prior is not None:
            if prior["request_digest"] != request_digest:
                raise ServiceError(409, "request_conflict",
                                   f"申请号 {application_id} 已用于不同的问项")
            return _briefing_record(prior, shift, business_replayed=True)

    prior_constraints = _prior_constraints(db, shift_id)
    plan = plan_application(snapshot=snapshot, prior_constraints=prior_constraints,
                           items=items, protected_keys=protected)
    exprs = plan["exprs"]
    intervals = plan["intervals"]

    printed_items = []
    paper_lines = []
    new_constraints = []
    for item, expr, interval in zip(items, exprs, intervals):
        lower, upper = interval
        line = render_paper_line(expr, lower, upper)
        paper_lines.append(line)
        printed = {
            "id": item["id"],
            "priority": item["priority"],
            "selector": item["selector"],
            "label": expr["label"],
            "coeffs": list(expr["coeffs"]),
            "actual": expr["truth"],
            "lower": lower,
            "upper": upper,
            "range": [lower, upper],
            "exact": lower == upper,
            "paper_line": line,
        }
        printed_items.append(printed)
        new_constraints.append({"item_id": item["id"], "coeffs": list(expr["coeffs"]),
                               "lower": lower, "upper": upper})

    report_id = "BR-" + secrets.token_hex(8).upper()
    cumulative = [{"item_id": None, "coeffs": list(coeffs), "lower": lo, "upper": hi}
                  for coeffs, lo, hi in prior_constraints]
    cumulative.extend(new_constraints)
    constraints_blob = json.dumps(cumulative, ensure_ascii=False, sort_keys=True)
    plan_blob = json.dumps({
        "order": [items[i]["id"] for i in plan["order"]],
        "tightness_verified": plan["tightness_verified"],
        "protection_domain": list(PROTECTED_DOMAIN),
        "protection_witnesses": plan["witnesses"],
    }, ensure_ascii=False, sort_keys=True)
    db.execute(
        "INSERT INTO permit_briefings(report_id, shift_id, application_id, request_digest, "
        "station, items, constraints, paper, plan) VALUES(?,?,?,?,?,?,?,?,?)",
        (report_id, shift_id, application_id, request_digest, station,
         json.dumps(printed_items, ensure_ascii=False, sort_keys=True),
         constraints_blob,
         json.dumps(paper_lines, ensure_ascii=False), plan_blob),
    )
    row = db.execute("SELECT * FROM permit_briefings WHERE report_id=?", (report_id,)).fetchone()
    return _briefing_record(row, shift, business_replayed=False)


def _briefing_record(row, shift, *, business_replayed: bool) -> dict:
    import json
    items = json.loads(row["items"])
    paper = json.loads(row["paper"])
    plan = json.loads(row["plan"])
    return {
        "report_id": row["report_id"],
        "report_number": row["report_id"],
        "briefing_id": row["report_id"],
        "shift_id": row["shift_id"],
        "application_id": row["application_id"],
        "station": row["station"],
        "issued_at": row["created_at"],
        "total": shift["total"],
        "window": {"start_at": shift["start_at"], "end_at": shift["end_at"]},
        "protected_combinations": shift["protected_list"],
        "items": items,
        "paper": paper,
        "paper_lines": paper,
        "sheet": {
            "title": "口译许可班次用量简报",
            "report_id": row["report_id"],
            "shift_id": row["shift_id"],
            "station": row["station"],
            "issued_at": row["created_at"],
            "total": shift["total"],
            "window": {"start_at": shift["start_at"], "end_at": shift["end_at"]},
            "protected_combinations": shift["protected_list"],
            "lines": paper,
            "note": "范围为整数上下限且端点包含；全部数字与本班公开总张数联合可解释。",
        },
        "protection": {
            "required_values": plan.get("protection_domain", list(PROTECTED_DOMAIN)),
            "witnesses": plan.get("protection_witnesses", {}),
            "tightness_verified": plan.get("tightness_verified", False),
            "precision_order": plan.get("order", []),
        },
        "business_replayed": business_replayed,
    }


def inspect_briefing(db, data: dict) -> dict:
    report_id = report_id_from(data)
    row = db.execute("SELECT * FROM permit_briefings WHERE report_id=?", (report_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "briefing_not_found", f"找不到报号 {report_id}")
    shift = _load_shift(db, row["shift_id"])
    record = _briefing_record(row, shift, business_replayed=False)
    record["shift_snapshot"] = {
        "shift_id": shift["shift_id"],
        "start_at": shift["start_at"],
        "end_at": shift["end_at"],
        "total": shift["total"],
        "protected_combinations": shift["protected_list"],
        "combinations": [
            {**shift["snapshot_data"]["combinations"][key],
             "language_labels": [language_name(c)
                                 for c in shift["snapshot_data"]["combinations"][key]["languages"]]}
            for key in shift["snapshot_data"]["keys"]
        ],
    }
    # Return the record both flat and under ``report`` for callers that prefer
    # the nested readback envelope.
    envelope = dict(record)
    envelope["report"] = record
    return envelope


def list_briefings(db, data: dict) -> dict:
    shift_id = shift_id_from(data)
    if not db.execute("SELECT 1 FROM permit_shifts WHERE shift_id=?", (shift_id,)).fetchone():
        raise ServiceError(404, "shift_not_found", f"找不到班次 {shift_id}")
    limit = data.get("limit", 25)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer between 1 and 100")
    rows = db.execute(
        "SELECT report_id, application_id, station, items, paper, created_at "
        "FROM permit_briefings WHERE shift_id=? ORDER BY rowid DESC LIMIT ?",
        (shift_id, limit)).fetchall()
    import json
    reports = []
    for row in rows:
        items = json.loads(row["items"])
        reports.append({
            "report_id": row["report_id"],
            "application_id": row["application_id"],
            "station": row["station"],
            "issued_at": row["created_at"],
            "paper": json.loads(row["paper"]),
            "items": [{"id": i["id"], "selector": i["selector"], "label": i["label"],
                       "lower": i["lower"], "upper": i["upper"], "range": i["range"],
                       "exact": i["exact"]} for i in items],
        })
    return {"shift_id": shift_id, "reports": reports, "count": len(reports)}


def reconcile_briefings(db, data: dict) -> dict:
    shift_id = shift_id_from(data)
    shift = _load_shift(db, shift_id)
    import json
    printed = []
    for row in db.execute(
            "SELECT report_id, items FROM permit_briefings WHERE shift_id=? ORDER BY rowid",
            (shift_id,)):
        for item in json.loads(row["items"]):
            printed.append({"report_id": row["report_id"], "item_id": item["id"],
                            "coeffs": item["coeffs"], "lower": item["lower"],
                            "upper": item["upper"]})
    verdict = reconcile_printed_set(snapshot=shift["snapshot_data"], printed=printed,
                                     protected_keys=shift["protected_list"])
    verdict["shift_id"] = shift_id
    verdict["report_count"] = db.execute(
        "SELECT COUNT(*) AS n FROM permit_briefings WHERE shift_id=?", (shift_id,)
    ).fetchone()["n"]
    return verdict


# ---------------------------------------------------------------------------
# Action registry (kebab-case, same contract as the rest of the service)
# ---------------------------------------------------------------------------

ACTIONS = {
    # Receipt intake and the registrar's coverage entry.
    "record-permit-receipt": ingest_receipt,
    "submit-permit-receipt": ingest_receipt,
    "add-permit-receipt": ingest_receipt,
    "ingest-permit-receipts": ingest_batch,
    "import-permit-receipts": ingest_batch,
    "list-permit-disputes": list_disputes,
    "permit-disputes": list_disputes,
    "resolve-permit-dispute": resolve_dispute,
    "coverage-permit-baseline": coverage,
    "permit-coverage-baseline": coverage,
    "permit-coverage": coverage,
    "coverage-baseline": coverage,
    "inspect-permit-baseline": coverage,
    "inspect-permit-language-coverage": coverage,
    # Shift circling and readback.
    "open-permit-shift": open_shift,
    "create-permit-shift": open_shift,
    "circle-permit-shift": open_shift,
    "start-permit-shift": open_shift,
    "inspect-permit-shift": inspect_shift,
    "get-permit-shift": inspect_shift,
    "close-permit-shift": close_shift,
    # Briefings.
    "issue-usage-briefing": issue_briefing,
    "create-usage-briefing": issue_briefing,
    "generate-usage-briefing": issue_briefing,
    "issue-briefing": issue_briefing,
    "create-briefing": issue_briefing,
    "usage-briefing": issue_briefing,
    "inspect-usage-briefing": inspect_briefing,
    "read-usage-briefing": inspect_briefing,
    "get-usage-briefing": inspect_briefing,
    "inspect-briefing": inspect_briefing,
    "list-usage-briefings": list_briefings,
    "list-briefings": list_briefings,
    "reconcile-usage-briefings": reconcile_briefings,
    "check-briefing-accumulation": reconcile_briefings,
    "reconcile-briefings": reconcile_briefings,
}

# Only the issuance action is safe to replay through the transport receipt
# table; business-level application_id deduplication lives inside the action.
REPLAY_ACTIONS = {
    name for name, fn in ACTIONS.items()
    if fn is issue_briefing
}
