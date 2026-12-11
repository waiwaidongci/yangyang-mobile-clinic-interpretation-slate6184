"""Runnable walk-through of the permit baseline and briefing rules.

Run with::

    python3 -m service --db state/permit-demo.sqlite3 permit-demo

The script replays the six-permit story from the task brief, asserts every
numeric contract and prints the paper lines a partner station would receive.
It uses only the public Application action contract.
"""
from __future__ import annotations

import time
from pathlib import Path

from .application import Application
from .domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from .errors import ServiceError

START = 1_796_947_200          # 2026-12-11T00:00:00Z
END = 1_797_033_600              # 24-hour shift window
WINDOW = {"start_at": START, "end_at": END}

SIX = [
    {"number": "P-FR-01", "languages": ["fr"], "valid_from": START, "valid_until": END},
    {"number": "P-FR-02", "languages": ["fr"], "valid_from": START, "valid_until": END},
    {"number": "P-FR-03", "languages": ["fr"], "valid_from": START, "valid_until": END},
    {"number": "P-AR-01", "languages": ["ar"], "valid_from": START, "valid_until": END},
    {"number": "P-AR-02", "languages": ["ar"], "valid_from": START, "valid_until": END},
    {"number": "P-SO-01", "languages": ["so"], "valid_from": START, "valid_until": END},
]


def _line(message: str) -> None:
    print(message, flush=True)


def run(db_path: str | Path) -> dict:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    app = Application(path, configure, ACTIONS, REPLAY_ACTIONS)
    checks: dict[str, object] = {}

    _line("== 1. 巡诊队收六张整班有效许可：法语3、阿语2、索马里语1 ==")
    batch = app.dispatch("ingest-permit-receipts", {"receipts": SIX})[0]
    assert batch["recorded"] == 6, batch
    # The French receipt was delivered once more as an identical extra copy.
    duplicate = app.dispatch("record-permit-receipt",
                             {"number": "P-FR-01", "languages": ["fr"],
                              "valid_from": START, "valid_until": END})[0]
    assert duplicate["outcome"] == "duplicate"
    baseline = app.dispatch("coverage-permit-baseline", WINDOW)[0]
    counts = baseline["counts_by_combination"]
    _line(f"   语种覆盖底数：总张数={baseline['total']} 组合={counts}")
    assert baseline["total"] == 6 and counts == {"fr": 3, "ar": 2, "so": 1}, counts
    checks["dedup_french_count"] = counts["fr"]

    _line("== 2. 登记员接连二十次核对同一份院内底数（100ms 契约） ==")
    latencies = []
    for _ in range(20):
        t0 = time.perf_counter()
        app.dispatch("coverage-permit-baseline", WINDOW)
        latencies.append((time.perf_counter() - t0) * 1000)
    fast = sum(ms < 100.0 for ms in latencies)
    _line(f"   二十次中 {fast} 次低于 100ms，最大 {max(latencies):.2f}ms")
    assert fast >= 19, latencies
    checks["coverage_fast_of_20"] = fast
    checks["coverage_max_ms"] = round(max(latencies), 2)

    _line("== 3. 同号回单内容相抵：指出争议编号并暂缓开报 ==")
    conflict = app.dispatch("record-permit-receipt",
                            {"number": "P-FR-01", "languages": ["fr", "ar"],
                             "valid_from": START, "valid_until": END})[0]
    assert conflict["outcome"] == "disputed"
    disputed = app.dispatch("coverage-permit-baseline", WINDOW)[0]
    _line(f"   争议编号：{disputed['disputed_numbers']}，底数状态={disputed['status']}")
    assert disputed["disputed_numbers"] == ["P-FR-01"]
    blocked = None
    try:
        app.dispatch("open-permit-shift",
                     {"shift_id": "SHIFT-DEMO", **WINDOW,
                      "protected_combinations": ["so"]})
    except ServiceError as exc:
        blocked = {"status": exc.status, "code": exc.code, "message": str(exc)}
        _line(f"   开报被停发：[{exc.code}] {exc}")
        assert exc.code == "permit_batch_disputed"
        assert exc.details["disputed_numbers"] == ["P-FR-01"]
    assert blocked is not None
    checks["dispute_number"] = "P-FR-01"

    _line("== 4. 经办人裁定以首份回单为准，圈定本班批次并保护索马里语组合 ==")
    resolved = app.dispatch("resolve-permit-dispute",
                            {"number": "P-FR-01", "choice": "keep_first"})[0]
    assert resolved["resolved"]
    shift = app.dispatch("open-permit-shift",
                         {"shift_id": "SHIFT-DEMO", **WINDOW,
                          "protected_combinations": ["so"]})[0]
    _line(f"   班次 {shift['shift_id']} 圈定 {shift['total']} 张，"
          f"组合 {[(c['key'], c['count']) for c in shift['combinations']]}，"
          f"保护名单 {shift['protected_combinations']}")
    assert shift["total"] == 6

    _line("== 5. 合作站同一张申请问阿语确数与法语紧上下限（阿语优先） ==")
    report, replayed = app.dispatch("issue-usage-briefing", {
        "shift_id": "SHIFT-DEMO",
        "application_id": "DEMO-APP-1",
        "station": "桥西合作站",
        "items": [
            {"id": "arabic-vouchers", "select": {"combination": "ar"}, "priority": 1},
            {"id": "french-stock", "select": {"language": "fr"}, "priority": 2},
        ],
    })
    assert not replayed
    for paper_line in report["paper"]:
        _line(f"   简报 {report['report_id']} 纸面：{paper_line}")
    by_id = {item["id"]: item for item in report["items"]}
    assert by_id["arabic-vouchers"]["range"] == [2, 2]
    assert by_id["french-stock"]["range"] == [2, 4]
    assert report["protection"]["tightness_verified"]
    checks["report_id"] = report["report_id"]
    checks["arabic_range"] = [2, 2]
    checks["french_range"] = [2, 4]

    _line("== 6. 反证：阿语2与法语3都印死会让索马里语被推断为恰好1张 ==")
    from .domain.permits import protection_check
    ok, _, failure = protection_check(
        ["fr", "ar", "so"], 6,
        [((0, 1, 0), 2, 2), ((1, 0, 0), 3, 3)], [2])
    _line(f"   双确数方案通过保护核对？{ok}（{failure['reason'] if failure else ''}）")
    assert not ok

    _line("== 7. 合作站第二次来问；两站全部简报摊在一起核对 ==")
    second, _ = app.dispatch("issue-usage-briefing", {
        "shift_id": "SHIFT-DEMO",
        "application_id": "DEMO-APP-2",
        "station": "桥西合作站（第二次）",
        "items": [{"id": "fr-reask", "select": {"language": "fr"}},
                  {"id": "ar-reask", "select": {"language": "ar"}}],
    })
    verdict = app.dispatch("reconcile-usage-briefings",
                            {"shift_id": "SHIFT-DEMO"})[0]
    _line(f"   第二份纸面：{second['paper']}")
    _line(f"   累计核对：consistent={verdict['consistent']} "
          f"protection_holds={verdict['protection_holds']} ok={verdict['ok']}")
    assert verdict["ok"], verdict["issues"]

    _line("== 8. 断线重试不重复开报；凭报号回读 ==")
    retry, _framework_replayed = app.dispatch("issue-usage-briefing", {
        "shift_id": "SHIFT-DEMO",
        "application_id": "DEMO-APP-1",
        "station": "桥西合作站",
        "items": [
            {"id": "arabic-vouchers", "select": {"combination": "ar"}, "priority": 1},
            {"id": "french-stock", "select": {"language": "fr"}, "priority": 2},
        ],
    })
    assert retry["business_replayed"] is True
    assert retry["report_id"] == report["report_id"]
    readback = app.dispatch("inspect-usage-briefing",
                            {"report_id": report["report_id"]})[0]
    _line(f"   回读 {report['report_id']}：班次 {readback['shift_id']}、"
          f"问项 {[i['id'] for i in readback['items']]}、"
          f"范围 {[i['range'] for i in readback['items']]}")
    assert readback["shift_id"] == "SHIFT-DEMO"

    _line("== 9. 晚到的中文许可进入院内底数，但已圈定班次仍按开班批次续报 ==")
    app.dispatch("record-permit-receipt",
                 {"number": "P-ZH-01", "languages": ["zh"],
                  "valid_from": START, "valid_until": END})
    later_baseline = app.dispatch("coverage-permit-baseline", WINDOW)[0]
    frozen = app.dispatch("inspect-permit-shift", {"shift_id": "SHIFT-DEMO"})[0]
    _line(f"   院内底数总数={later_baseline['total']}；"
          f"班次 SHIFT-DEMO 冻结总数={frozen['total']}")
    assert later_baseline["total"] == 7 and frozen["total"] == 6

    _line("== 演示通过：去重/争议/有效期/性能/快照/紧区间/保护/幂等/回读全部符合 ==")
    return {"ok": True, "checks": checks, "report_id": report["report_id"],
            "paper": report["paper"]}
