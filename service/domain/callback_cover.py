"""Rank interpreter callbacks using only synthetic consent and language-coverage metadata."""
from collections import defaultdict

from . import diagnostics as diag, inventory as fields

REQUIRED = ("permission", "needed", "channel", "start_at", "end_at", "seconds")
OPTIONAL = ("limit",)


def asset(data):
    fields.fields(data, ("id", "languages", "channels", "from_at", "until_at", "rating", "qualification"))
    begin, last = fields.interval(data, "from_at", "until_at")
    return {"id": fields.token(data["id"], "id"), "languages": fields.tags(data["languages"], "languages", 8),
            "channels": fields.tags(data["channels"], "channels", 3), "from_at": begin, "until_at": last,
            "rating": fields.number(data["rating"], "rating", 1, 10), "qualification": fields.number(data["qualification"], "qualification", 1, 3)}


def measurement(data):
    fields.fields(data, ("event", "kind"), ("permission", "status", "start_at", "end_at", "interpreter", "channel", "languages"))
    event = fields.token(data["event"], "event")
    kind = data["kind"]
    if kind == "permission":
        fields.fields(data, ("event", "kind", "permission", "status", "start_at", "end_at", "languages", "channel"))
        status = data["status"]
        if status not in ("granted", "withdrawn"):
            raise ValueError("Consent status must be granted or withdrawn")
        start, end = fields.interval(data)
        return {"event": event, "kind": kind, "permission": fields.token(data["permission"], "permission"), "status": status,
                "start_at": start, "end_at": end, "languages": fields.tags(data["languages"], "languages", 8),
                "channel": fields.token(data["channel"], "channel").lower()}
    fields.fields(data, ("event", "kind", "permission", "interpreter", "start_at", "end_at", "channel", "languages"))
    if kind != "callback":
        raise ValueError("Observation must be consent or callback schedule")
    start, end = fields.interval(data)
    return {"event": event, "kind": kind, "permission": fields.token(data["permission"], "permission"),
            "interpreter": fields.token(data["interpreter"], "interpreter"), "start_at": start, "end_at": end,
            "channel": fields.token(data["channel"], "channel").lower(), "languages": fields.tags(data["languages"], "languages", 8)}


def consent_violation(permission, row):
    if permission is None or permission["status"] != "granted":
        return "consent_unavailable", 1
    if row["channel"] != permission["channel"] or not set(permission["languages"]).issuperset(row["languages"]):
        return "consent_scope", 1
    lapse = max(0, permission["start_at"] - row["start_at"]) + max(0, row["end_at"] - permission["end_at"])
    return ("consent_window", lapse) if lapse else (None, 0)


def analyze(catalog, rows):
    permissions, callbacks, findings = {}, defaultdict(list), []
    for row in rows:
        if row["kind"] == "permission":
            key = row["permission"]
            if key in permissions:
                findings.append(diag.finding("duplicate_permission", row["event"], 1, {"permission": key}))
            else:
                permissions[key] = row
    for row in rows:
        if row["kind"] != "callback":
            continue
        event = row["event"]
        person = catalog.get(row["interpreter"])
        if person is None:
            findings.append(diag.finding("unknown_interpreter", event, 1, {"interpreter": row["interpreter"]}))
            continue
        key = row["permission"]
        reason, amount = consent_violation(permissions.get(key), row)
        if reason:
            findings.append(diag.finding(reason, event, amount, {"permission": key, "window": [row["start_at"], row["end_at"]]}))
        missing = sorted(set(row["languages"]) - set(person["languages"]))
        if missing or row["channel"] not in person["channels"]:
            findings.append(diag.finding("interpreter_scope", event, len(missing) or 1, {"missing_languages": missing, "interpreter": person["id"]}))
        if not person["from_at"] <= row["start_at"] < row["end_at"] <= person["until_at"]:
            findings.append(diag.finding("roster_window", event, 1, {"interpreter": person["id"], "availability_end": person["until_at"]}))
        callbacks[person["id"]].append(row)
    for person, calls in callbacks.items():
        for i, call in enumerate(calls):
            for previous in calls[:i]:
                overlap = min(call["end_at"], previous["end_at"]) - max(call["start_at"], previous["start_at"])
                if overlap > 0:
                    key = "+".join(sorted((call["event"], previous["event"])))
                    findings.append(diag.finding("callback_overlap", key, overlap, {"interpreter": person}))
    return findings


def query(data):
    start, end = fields.interval(data)
    return {"permission": fields.token(data["permission"], "permission"), "needed": fields.tags(data["needed"], "needed", 5),
            "channel": fields.token(data["channel"], "channel").lower(), "start_at": start, "end_at": end,
            "seconds": fields.number(data["seconds"], "seconds", 60, 7200),
            "limit": fields.number(data.get("limit", 4), "limit", 1, 8)}


def available(calls, start, end, duration):
    cursor = start
    blocks = sorted((item["start_at"], item["end_at"]) for item in calls)
    for low, high in blocks:
        if cursor + duration <= min(low, end):
            return cursor
        if cursor < high and low < end:
            cursor = high
    return cursor if cursor + duration <= end else None


def rank(catalog, rows, request, at):
    permission = next((row for row in rows if row["kind"] == "permission" and row["permission"] == request["permission"]), None)
    if permission is None or permission["status"] != "granted" or permission["channel"] != request["channel"]:
        return []
    languages = set(request["needed"])
    if not set(permission["languages"]).issuperset(languages):
        return []
    options = []
    for person in catalog.values():
        if request["channel"] not in person["channels"] or not set(person["languages"]).issuperset(languages):
            continue
        start = max(at, request["start_at"], permission["start_at"], person["from_at"])
        end = min(request["end_at"], permission["end_at"], person["until_at"])
        calls = [row for row in rows if row["kind"] == "callback" and (row["interpreter"] == person["id"] or row["permission"] == request["permission"])]
        next_call = available(calls, start, end, request["seconds"])
        if next_call is not None:
            objective = (next_call, -person["qualification"], -person["rating"], person["id"])
            options.append((objective, {"id": person["id"], "callback_at": next_call, "release_until": next_call,
                                        "consent_until": permission["end_at"], "end_at": next_call + request["seconds"],
                                        "coverage": sorted(languages), "channel": request["channel"], "qualification": person["qualification"]}))
    return [option for _, option in sorted(options)[:request["limit"]]]


def window_preview(db, data):
    """Return only aggregate consent coverage, without callbacks or operator identities."""
    from . import observations
    fields.fields(data, ("stream", "start_at", "end_at"))
    snapshot = observations.current_version(db, fields.token(data["stream"], "stream"))
    start, end = fields.interval(data)
    counts = defaultdict(int)
    for row in snapshot.rows:
        if row["kind"] != "permission" or row["status"] != "granted":
            continue
        if row["start_at"] <= start < end <= row["end_at"]:
            for language in row["languages"]:
                counts[language] += 1
    return snapshot.describe() | {"active_permissions_by_language": dict(sorted(counts.items()))}


ACTIONS = {"inspect-callback-language-coverage": window_preview}
