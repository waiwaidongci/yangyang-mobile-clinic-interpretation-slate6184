"""Regression suite for the permit baseline and tight usage-briefing service.

Every paragraph of the task specification is exercised here:

* number-keyed idempotent receipts, contradictory same-number disputes;
* whole-interval validity filtering and multilingual combination buckets;
* the 20-coverage-reads / 19-within-100ms contract;
* frozen shift snapshots vs. late receipts;
* integer inclusive ranges, accumulated cross-report consistency and the
  {0,1,2} protection rule with an independent brute-force oracle;
* the canonical six-permit trade-off (protect Somali -> Arabic exact while
  French gets the tightest compatible range; both exact would leak Somali);
* business/application idempotency, transport Idempotency-Key replay,
  concurrent issuances and report-number readback;
* HTTP and CLI wiring.
"""
from concurrent.futures import ThreadPoolExecutor
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from http.client import HTTPConnection
from threading import Thread
import unittest

from service.application import Application
from service.domain import permits as P
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from service.http_api import ApiServer

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIFT_START = 1_796_947_200          # 2026-12-11T00:00:00Z
SHIFT_END = 1_797_033_600            # +24h
WINDOW = {"start_at": SHIFT_START, "end_at": SHIFT_END}


def receipt(number, languages, start=SHIFT_START, end=SHIFT_END):
    return {"number": number, "languages": list(languages),
            "valid_from": start, "valid_until": end}


SIX = [
    receipt("P-FR-1", ["fr"]), receipt("P-FR-2", ["fr"]), receipt("P-FR-3", ["fr"]),
    receipt("P-AR-1", ["ar"]), receipt("P-AR-2", ["ar"]),
    receipt("P-SO-1", ["so"]),
]


def canonical_snapshot(protected=("so",)):
    return {
        "shift_id": "SH-TEST", "start_at": SHIFT_START, "end_at": SHIFT_END, "total": 6,
        "keys": ["fr", "ar", "so"],
        "combinations": {
            "fr": {"key": "fr", "languages": ["fr"], "count": 3,
                   "numbers": ["P-FR-1", "P-FR-2", "P-FR-3"]},
            "ar": {"key": "ar", "languages": ["ar"], "count": 2,
                   "numbers": ["P-AR-1", "P-AR-2"]},
            "so": {"key": "so", "languages": ["so"], "count": 1,
                   "numbers": ["P-SO-1"]},
        },
        "protected": list(protected),
    }


# ---------------------------------------------------------------------------
# Independent brute-force oracle used by the tests
# ---------------------------------------------------------------------------

def brute_worlds(snapshot, constraints):
    keys = snapshot["keys"]
    worlds = list(P.enumerate_distributions(keys, snapshot["total"]))
    surviving = []
    for world in worlds:
        if all(low <= sum(c * v for c, v in zip(coeffs, world)) <= high
               for coeffs, low, high in constraints):
            surviving.append(world)
    return keys, worlds, surviving


def assert_report_invariants(testcase, snapshot, printed_rows, protected_keys,
                             *, check_tightness=True):
    """printed_rows: iterable of dicts with coeffs/lower/upper/actual/item_id."""
    keys, _, surviving = brute_worlds(
        snapshot, [(tuple(r["coeffs"]), r["lower"], r["upper"]) for r in printed_rows])
    testcase.assertTrue(surviving, "printed ranges must explain at least one distribution")
    truth = tuple(snapshot["combinations"][k]["count"] for k in keys)
    testcase.assertIn(truth, surviving, "every range must contain the true counts")
    kidx = [keys.index(k) for k in protected_keys]
    for combo in product(P.PROTECTED_DOMAIN, repeat=len(kidx)):
        testcase.assertTrue(
            any(all(world[i] == value for i, value in zip(kidx, combo)) for world in surviving),
            f"protected combination {combo} must remain explainable")
    if check_tightness:
        constraints = [(tuple(r["coeffs"]), r["lower"], r["upper"]) for r in printed_rows]
        for index, row in enumerate(printed_rows):
            truth_value = row["actual"]
            lower, upper = row["lower"], row["upper"]
            if lower < truth_value:
                narrowed = constraints.copy()
                narrowed[index] = (tuple(row["coeffs"]), lower + 1, upper)
                ok, _, _ = P.protection_check(keys, snapshot["total"], narrowed, kidx)
                testcase.assertFalse(
                    ok, f"item {row['item_id']} lower {lower} could be narrowed to {lower + 1}")
            if upper > truth_value:
                narrowed = constraints.copy()
                narrowed[index] = (tuple(row["coeffs"]), lower, upper - 1)
                ok, _, _ = P.protection_check(keys, snapshot["total"], narrowed, kidx)
                testcase.assertFalse(
                    ok, f"item {row['item_id']} upper {upper} could be narrowed to {upper - 1}")


class PureSolverTests(unittest.TestCase):
    def test_combo_keys_are_canonical_and_disjoint_buckets(self):
        self.assertEqual(P.combo_key(["ar", "fr"]), "ar+fr")
        self.assertEqual(P.combo_key(["FR", "fr"]), "fr")
        baseline = P.compile_baseline(
            [receipt("A", ["fr"]), receipt("B", ["fr", "ar"]), receipt("C", ["ar"])],
            SHIFT_START, SHIFT_END)
        self.assertEqual(baseline["total"], 3)
        self.assertEqual({b["key"]: b["count"] for b in baseline["combinations"]},
                         {"fr": 1, "ar+fr": 1, "ar": 1})
        self.assertEqual(baseline["by_language"], {"ar": 2, "fr": 2})

    def test_whole_interval_validity_and_endpoint_inclusion(self):
        base = receipt("OK", ["fr"], SHIFT_START, SHIFT_END)
        self.assertTrue(P.covers_window(base, SHIFT_START, SHIFT_END))
        # Left-closed / right-open permit window: equal endpoints still cover.
        self.assertTrue(P.covers_window(
            receipt("EDGE", ["fr"], SHIFT_START, SHIFT_END - 1),
            SHIFT_START, SHIFT_END - 1))
        self.assertFalse(P.covers_window(
            receipt("LATE-START", ["fr"], SHIFT_START + 1, SHIFT_END),
            SHIFT_START, SHIFT_END))
        self.assertFalse(P.covers_window(
            receipt("EARLY-END", ["fr"], SHIFT_START, SHIFT_END - 1),
            SHIFT_START, SHIFT_END))
        baseline = P.compile_baseline([
            base,
            receipt("PARTIAL", ["ar"], SHIFT_START + 3600, SHIFT_END),
            receipt("OUT", ["so"], SHIFT_START, SHIFT_START + 10),
        ], SHIFT_START, SHIFT_END)
        self.assertEqual({r["number"] for r in baseline["receipts"]}, {"OK"})

    def test_canonical_tradeoff_arabic_exact_french_tight_with_somali_protected(self):
        snap = canonical_snapshot()
        items = P.normalize_items([
            {"id": "arabic-vouchers", "select": {"combination": "ar"}, "priority": 1},
            {"id": "french-stock", "select": {"language": "fr"}, "priority": 2},
        ])
        plan = P.plan_application(snapshot=snap, items=items, protected_keys=["so"])
        by_id = {expr["id"]: interval for expr, interval in zip(plan["exprs"], plan["intervals"])}
        # The printing-critical Arabic item (first priority) is pinned exactly.
        self.assertEqual(by_id["arabic-vouchers"], [2, 2])
        # French gets the tightest range that keeps Somali at 0/1/2 explainable.
        self.assertEqual(by_id["french-stock"], [2, 4])
        self.assertTrue(plan["tightness_verified"])
        printed = [
            {"item_id": e["id"], "coeffs": e["coeffs"], "lower": iv[0], "upper": iv[1],
             "actual": e["truth"]}
            for e, iv in zip(plan["exprs"], plan["intervals"])
        ]
        assert_report_invariants(self, snap, printed, ["so"])
        # The leaky report (both exact) is exactly what protection forbids.
        ok, _, failure = P.protection_check(
            snap["keys"], 6,
            [(plan["exprs"][0]["coeffs"], 2, 2), (plan["exprs"][1]["coeffs"], 3, 3)], [2])
        self.assertFalse(ok)
        self.assertTrue(failure["reason"])
        self.assertEqual(failure["protected"], (0,))

    def test_single_language_asks_can_be_exact_under_protection(self):
        snap = canonical_snapshot()
        ar = P.plan_application(snapshot=snap,
                                items=P.normalize_items([{"id": "ar", "select": {"combination": "ar"}}]),
                                protected_keys=["so"])
        self.assertEqual(ar["intervals"], [[2, 2]])
        fr = P.plan_application(snapshot=snap,
                                items=P.normalize_items([{"id": "fr", "select": {"language": "fr"}}]),
                                protected_keys=["so"])
        self.assertEqual(fr["intervals"], [[3, 3]])

    def test_item_order_is_precision_allocation_policy(self):
        snap = canonical_snapshot()
        reversed_items = P.normalize_items([
            {"id": "french", "select": {"language": "fr"}},
            {"id": "arabic", "select": {"combination": "ar"}},
        ])
        plan = P.plan_application(snapshot=snap, items=reversed_items, protected_keys=["so"])
        by_id = {e["id"]: iv for e, iv in zip(plan["exprs"], plan["intervals"])}
        self.assertEqual(by_id["french"], [3, 3])
        self.assertEqual(by_id["arabic"], [1, 3])
        self.assertTrue(plan["tightness_verified"])

    def test_no_protection_means_every_item_exact(self):
        snap = canonical_snapshot()
        items = P.normalize_items([
            {"id": "ar", "select": {"combination": "ar"}},
            {"id": "fr-group", "select": {"language": "fr"}},
            {"id": "combo-sum", "select": {"combinations": ["fr", "ar"]}},
        ])
        plan = P.plan_application(snapshot=snap, items=items, protected_keys=[])
        self.assertEqual(plan["intervals"], [[2, 2], [3, 3], [5, 5]])

    def test_overlapping_language_groups_share_multilingual_bucket(self):
        snap = {
            "shift_id": "SH-OV", "total": 6,
            "keys": ["ar", "fr", "ar+fr", "so"],
            "combinations": {
                "ar": {"key": "ar", "languages": ["ar"], "count": 2},
                "fr": {"key": "fr", "languages": ["fr"], "count": 2},
                "ar+fr": {"key": "ar+fr", "languages": ["ar", "fr"], "count": 1},
                "so": {"key": "so", "languages": ["so"], "count": 1},
            },
        }
        items = P.normalize_items([
            {"id": "fr-group", "select": {"language": "fr"}},
            {"id": "ar-group", "select": {"language": "ar"}},
            {"id": "mono-sum", "select": {"combinations": ["fr", "ar"]}},
            {"id": "multi-bucket", "select": {"combination": "ar+fr"}},
        ])
        exprs = [P.compile_expression(it, snap["keys"],
                                      {k: b["count"] for k, b in snap["combinations"].items()})
                 for it in items]
        self.assertEqual([e["truth"] for e in exprs], [3, 3, 4, 1])
        plan = P.plan_application(snapshot=snap, items=items, protected_keys=["so"])
        printed = [{"item_id": e["id"], "coeffs": e["coeffs"], "lower": iv[0], "upper": iv[1],
                    "actual": e["truth"]}
                   for e, iv in zip(plan["exprs"], plan["intervals"])]
        assert_report_invariants(self, snap, printed, ["so"])

    def test_public_total_cannot_hold_two_protected_domains(self):
        snap = {"shift_id": "SH-TINY", "total": 3, "keys": ["ar", "fr", "so"],
                "combinations": {k: {"key": k, "languages": [k], "count": 1}
                                 for k in ("ar", "fr", "so")}}
        with self.assertRaises(ServiceError) as caught:
            P.plan_application(snapshot=snap,
                                items=P.normalize_items([{"id": "q", "select": {"combination": "ar"}}]),
                                protected_keys=["ar", "so"])
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "briefing_cannot_issue")
        self.assertIn("总张数", caught.exception.details["reason"])

    def test_reconcile_detects_impossible_printed_set(self):
        snap = canonical_snapshot()
        # ar=5 is still explainable with total 6 (e.g. ar=5, fr=1, so=0), but
        # it destroys the Somali 0/1/2 protection combinations.
        verdict = P.reconcile_printed_set(
            snapshot=snap,
            printed=[{"report_id": "R1", "item_id": "ar", "coeffs": (0, 1, 0),
                      "lower": 5, "upper": 5}],
            protected_keys=["so"])
        self.assertTrue(verdict["consistent"])
        self.assertFalse(verdict["protection_holds"])
        self.assertFalse(verdict["ok"])
        self.assertTrue(verdict["issues"])
        # A range beyond the public total is not explainable at all.
        impossible = P.reconcile_printed_set(
            snapshot=snap,
            printed=[{"report_id": "R2", "item_id": "ar", "coeffs": (0, 1, 0),
                      "lower": 7, "upper": 7}],
            protected_keys=[])
        self.assertFalse(impossible["consistent"])
        self.assertFalse(impossible["ok"])


class WorkflowTestBase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "permits.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)

    def seed_six(self, *, duplicate_french_copy=True):
        for row in SIX:
            self.app.dispatch("record-permit-receipt", row)
        if duplicate_french_copy:
            # The French receipt was delivered one extra time with identical content.
            self.app.dispatch("record-permit-receipt", receipt("P-FR-1", ["fr"]))

    def coverage(self):
        return self.app.dispatch("coverage-permit-baseline", WINDOW)[0]

    def open_canonical_shift(self, shift_id="SH-1", protected=("so",)):
        return self.app.dispatch("open-permit-shift", {
            "shift_id": shift_id, **WINDOW,
            "protected_combinations": list(protected)})[0]

    def issue_canonical(self, shift_id="SH-1", application_id="APP-1",
                        items=None, request_id=None):
        items = items or [
            {"id": "arabic", "select": {"combination": "ar"}, "priority": 1},
            {"id": "french", "select": {"language": "fr"}, "priority": 2},
        ]
        payload = {"shift_id": shift_id, "application_id": application_id,
                   "station": "partner-station", "items": items}
        return self.app.dispatch("issue-usage-briefing", payload, request_id)


class IngestionAndBaselineTests(WorkflowTestBase):
    def test_extra_duplicate_french_receipt_does_not_inflate_baseline(self):
        self.seed_six()
        baseline = self.coverage()
        self.assertEqual(baseline["status"], "ok")
        self.assertEqual(baseline["total"], 6)
        counts = baseline["counts_by_combination"]
        self.assertEqual(counts, {"fr": 3, "ar": 2, "so": 1})
        self.assertEqual(baseline["by_language"], {"fr": 3, "ar": 2, "so": 1})
        french = next(c for c in baseline["combinations"] if c["key"] == "fr")
        self.assertEqual(french["count"], 3)
        self.assertEqual(french["numbers"], ["P-FR-1", "P-FR-2", "P-FR-3"])

    def test_identical_receipt_replays_keep_baseline(self):
        self.seed_six(duplicate_french_copy=False)
        first = self.coverage()["state_version"]
        for _ in range(3):
            outcome = self.app.dispatch("record-permit-receipt", receipt("P-FR-2", ["fr"]))[0]
            self.assertEqual(outcome["outcome"], "duplicate")
            self.assertFalse(outcome["baseline_changed"])
        again = self.app.dispatch("ingest-permit-receipts", {
            "receipts": [receipt("P-FR-2", ["fr"]), receipt("P-AR-1", ["ar"])]})[0]
        self.assertEqual({r["outcome"] for r in again["results"]}, {"duplicate"})
        baseline = self.coverage()
        self.assertEqual(baseline["total"], 6)
        self.assertEqual(baseline["counts_by_combination"]["fr"], 3)
        self.assertEqual(self.coverage()["state_version"], first)

    def test_new_number_adds_exactly_one(self):
        self.seed_six()
        self.app.dispatch("record-permit-receipt", receipt("P-FR-4", ["fr"]))
        baseline = self.coverage()
        self.assertEqual(baseline["total"], 7)
        self.assertEqual(baseline["counts_by_combination"]["fr"], 4)

    def test_contradictory_same_number_names_dispute_and_holds_opening(self):
        self.seed_six()
        conflict = receipt("P-FR-1", ["fr", "ar"])
        outcome = self.app.dispatch("record-permit-receipt", conflict)[0]
        self.assertEqual(outcome["outcome"], "disputed")
        baseline = self.coverage()
        self.assertEqual(baseline["status"], "disputed")
        self.assertEqual(baseline["disputed_numbers"], ["P-FR-1"])
        dispute = baseline["disputes"][0]
        self.assertEqual(dispute["number"], "P-FR-1")
        self.assertEqual(dispute["existing"]["languages"], ["fr"])
        self.assertEqual(dispute["incoming"]["languages"], ["ar", "fr"])
        # The disputed number is excluded from the clean baseline.
        self.assertEqual(baseline["total"], 5)
        with self.assertRaises(ServiceError) as caught:
            self.open_canonical_shift()
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "permit_batch_disputed")
        self.assertIn("P-FR-1", str(caught.exception))
        self.assertEqual(caught.exception.details["disputed_numbers"], ["P-FR-1"])
        # No shift was created.
        with self.assertRaises(ServiceError):
            self.app.dispatch("inspect-permit-shift", {"shift_id": "SH-1"})

    def test_dispute_can_be_adjudicated_and_shift_opens(self):
        self.seed_six()
        self.app.dispatch("record-permit-receipt", receipt("P-FR-1", ["fr", "ar"]))
        resolved = self.app.dispatch("resolve-permit-dispute", {
            "number": "P-FR-1", "choice": "keep_first"})[0]
        self.assertTrue(resolved["resolved"])
        self.assertEqual(resolved["receipt"]["languages"], ["fr"])
        baseline = self.coverage()
        self.assertEqual(baseline["status"], "ok")
        self.assertEqual(baseline["disputed_numbers"], [])
        shift = self.open_canonical_shift()
        self.assertEqual(shift["total"], 6)
        # Re-resolving is idempotent.
        again = self.app.dispatch("resolve-permit-dispute", {
            "number": "P-FR-1", "choice": "keep_first"})[0]
        self.assertTrue(again["already_resolved"])

    def test_malformed_receipt_is_rejected_without_touching_baseline(self):
        self.seed_six()
        before = self.coverage()["total"]
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("record-permit-receipt",
                              {"number": "BAD NUMBER", "languages": ["fr"],
                               "valid_from": SHIFT_START, "valid_until": SHIFT_END})
        self.assertEqual(caught.exception.status, 422)
        self.assertEqual(self.coverage()["total"], before)
        batch = self.app.dispatch("ingest-permit-receipts", {"receipts": [
            receipt("P-NEW-1", ["en"]),
            {"number": "X", "languages": [], "valid_from": 1, "valid_until": 2},
        ]})[0]
        self.assertEqual(batch["recorded"], 1)
        self.assertEqual(len(batch["rejected"]), 1)

    def test_input_aliases_envelopes_and_sheet(self):
        # Single receipt wrapped in {"receipt": ...} with from_at/until_at keys.
        outcome = self.app.dispatch("record-permit-receipt", {"receipt": {
            "number": "P-EN-1", "language": ["en"],
            "from_at": SHIFT_START, "until_at": SHIFT_END}})[0]
        self.assertEqual(outcome["outcome"], "recorded")
        # Batch under the legacy "rows" key.
        batch = self.app.dispatch("ingest-permit-receipts", {"rows": [
            receipt("P-EN-2", ["en"])]})[0]
        self.assertEqual(batch["recorded"], 1)
        baseline = self.app.dispatch("coverage-baseline",
                                    {"start": SHIFT_START, "end": SHIFT_END})[0]
        self.assertEqual(baseline["counts_by_combination"]["en"], 2)
        shift = self.app.dispatch("create-permit-shift", {
            "shift": "ALIAS-SHIFT", "start": SHIFT_START, "end": SHIFT_END,
            "protected": []})[0]
        self.assertEqual(shift["shift_id"], "ALIAS-SHIFT")
        report, _ = self.app.dispatch("issue-briefing", {
            "shift": "ALIAS-SHIFT", "application_id": "ALIAS-APP",
            "queries": [{"id": "en", "select": {"language": "en"}}]})
        self.assertEqual(report["items"][0]["range"], [2, 2])
        self.assertEqual(report["sheet"]["total"], 2)
        readback = self.app.dispatch("get-usage-briefing",
                                     {"report_number": report["report_id"]})[0]
        self.assertEqual(readback["report_id"], report["report_id"])
        self.assertEqual(readback["report"]["sheet"]["lines"], report["paper"])

    def test_coverage_performance_twenty_consecutive_checks(self):
        self.seed_six()
        # Warm the process cache once, then measure exactly twenty registrations.
        self.coverage()
        elapsed_ms = []
        for _ in range(20):
            started = time.perf_counter()
            result = self.coverage()
            elapsed_ms.append((time.perf_counter() - started) * 1000)
        self.assertEqual(result["total"], 6)
        fast = sum(ms < 100.0 for ms in elapsed_ms)
        self.assertGreaterEqual(fast, 19, f"latencies ms={[round(x, 2) for x in elapsed_ms]}")


class ShiftAndBriefingTests(WorkflowTestBase):
    def test_canonical_briefing_ranges_paper_and_readback(self):
        self.seed_six()
        shift = self.open_canonical_shift()
        self.assertEqual([c["key"] for c in shift["combinations"]], ["fr", "ar", "so"])
        report, framework_replayed = self.issue_canonical()
        self.assertFalse(framework_replayed)
        self.assertEqual(report["total"], 6)
        self.assertEqual(report["protected_combinations"], ["so"])
        by_id = {item["id"]: item for item in report["items"]}
        self.assertEqual(by_id["arabic"]["range"], [2, 2])
        self.assertTrue(by_id["arabic"]["exact"])
        self.assertEqual(by_id["french"]["range"], [2, 4])
        self.assertFalse(by_id["french"]["exact"])
        self.assertEqual(report["paper"], [
            "阿语（ar）：2 张", "法语语别：2–4 张（含端点）"])
        self.assertTrue(report["protection"]["tightness_verified"])
        # Registrar readback by report number: shift, asked combos, printed ranges.
        readback = self.app.dispatch("inspect-usage-briefing",
                                     {"report_id": report["report_id"]})[0]["report"]
        self.assertEqual(readback["report_id"], report["report_id"])
        self.assertEqual(readback["shift_id"], "SH-1")
        self.assertEqual(readback["window"], WINDOW)
        self.assertEqual([(i["id"], i["selector"], i["range"]) for i in readback["items"]],
                         [("arabic", {"mode": "combinations", "values": ["ar"]}, [2, 2]),
                          ("french", {"mode": "languages", "values": ["fr"]}, [2, 4])])
        self.assertEqual(readback["shift_snapshot"]["total"], 6)
        self.assertEqual(readback["shift_snapshot"]["protected_combinations"], ["so"])
        listing = self.app.dispatch("list-usage-briefings", {"shift_id": "SH-1"})[0]
        self.assertEqual([r["report_id"] for r in listing["reports"]], [report["report_id"]])
        verdict = self.app.dispatch("reconcile-usage-briefings", {"shift_id": "SH-1"})[0]
        self.assertTrue(verdict["ok"], verdict["issues"])

    def test_late_receipt_enters_baseline_but_frozen_shift_keeps_batch(self):
        self.seed_six()
        self.open_canonical_shift()
        self.issue_canonical(application_id="APP-1")
        self.app.dispatch("record-permit-receipt", receipt("P-ZH-1", ["zh"]))
        baseline = self.coverage()
        self.assertEqual(baseline["total"], 7)
        self.assertEqual(baseline["by_language"]["zh"], 1)
        shift = self.app.dispatch("inspect-permit-shift", {"shift_id": "SH-1"})[0]
        self.assertEqual(shift["total"], 6)
        self.assertNotIn("zh", shift["by_language"])
        # A further briefing still plans against the opening batch.
        report, _ = self.issue_canonical(application_id="APP-2", items=[
            {"id": "so", "select": {"combination": "so"}}])
        self.assertEqual(report["items"][0]["actual"], 1)
        self.assertEqual(report["items"][0]["range"], [0, 2])

    def test_application_id_retry_does_not_reissue_and_conflicts_on_payload(self):
        self.seed_six()
        self.open_canonical_shift()
        first, _ = self.issue_canonical(application_id="RETRY-1")
        second, replayed = self.issue_canonical(application_id="RETRY-1")
        self.assertFalse(replayed)  # no transport key used
        self.assertTrue(second["business_replayed"])
        self.assertEqual(first["report_id"], second["report_id"])
        with self.assertRaises(ServiceError) as caught:
            self.issue_canonical(application_id="RETRY-1", items=[
                {"id": "other", "select": {"combination": "so"}}])
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "request_conflict")
        listing = self.app.dispatch("list-usage-briefings", {"shift_id": "SH-1"})[0]
        self.assertEqual(listing["count"], 1)

    def test_transport_idempotency_key_retries_once(self):
        self.seed_six()
        self.open_canonical_shift()
        payload = {"shift_id": "SH-1", "items": [{"id": "ar", "select": {"combination": "ar"}}]}
        first, replayed_first = self.app.dispatch(
            "issue-usage-briefing", payload, "IDEMPOTENCY-KEY-1")
        second, replayed_second = self.app.dispatch(
            "issue-usage-briefing", payload, "IDEMPOTENCY-KEY-1")
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_second)
        self.assertEqual(first["report_id"], second["report_id"])
        # Same key with different input is a conflict.
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("issue-usage-briefing",
                              {"shift_id": "SH-1",
                               "items": [{"id": "fr", "select": {"combination": "fr"}}]},
                              "IDEMPOTENCY-KEY-1")
        self.assertEqual(caught.exception.status, 409)

    def test_two_visits_accumulate_and_stay_explainable(self):
        self.seed_six()
        self.open_canonical_shift()
        first, _ = self.issue_canonical(application_id="STATION-A-VISIT-1")
        # Station B returns and re-asks French plus the overlapping Arabic group.
        second, _ = self.issue_canonical(
            application_id="STATION-B-VISIT-2",
            items=[{"id": "fr-again", "select": {"language": "fr"}},
                   {"id": "ar-again", "select": {"language": "ar"}}])
        self.assertNotEqual(first["report_id"], second["report_id"])
        verdict = self.app.dispatch("reconcile-usage-briefings", {"shift_id": "SH-1"})[0]
        self.assertTrue(verdict["ok"], verdict["issues"])
        rows = self._all_printed_rows("SH-1")
        assert_report_invariants(self, canonical_snapshot(), rows, ["so"],
                                 check_tightness=False)
        # Re-asking an expression already pinned by the first paper reproduces
        # the same tight range; the accumulated table cannot re-tighten it.
        fr_again = next(i for i in second["items"] if i["id"] == "fr-again")
        ar_again = next(i for i in second["items"] if i["id"] == "ar-again")
        self.assertEqual(fr_again["range"], [2, 4])
        self.assertEqual(ar_again["range"], [2, 2])

    def test_concurrent_stations_all_briefings_together_pass_checks(self):
        self.seed_six()
        self.open_canonical_shift()
        item_sets = [
            [{"id": "q-ar", "select": {"combination": "ar"}}],
            [{"id": "q-fr", "select": {"language": "fr"}}],
            [{"id": "q-so", "select": {"combination": "so"}}],
            [{"id": "q-arfr-sum", "select": {"combinations": ["ar", "fr"]}}],
            [{"id": "q-ar", "select": {"combination": "ar"}, "priority": 1},
             {"id": "q-fr", "select": {"language": "fr"}, "priority": 2}],
            [{"id": "q-fr", "select": {"language": "fr"}, "priority": 1},
             {"id": "q-ar", "select": {"combination": "ar"}, "priority": 2}],
        ]
        errors = []

        def worker(index):
            try:
                report, _ = self.app.dispatch("issue-usage-briefing", {
                    "shift_id": "SH-1", "application_id": f"RACE-APP-{index}",
                    "station": f"station-{index}", "items": item_sets[index]})
                return report["report_id"], report["protection"]["tightness_verified"]
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
                return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(worker, range(len(item_sets))))
        self.assertFalse(errors, errors)
        self.assertEqual(len({rid for rid, _ in outcomes}), len(item_sets))
        self.assertTrue(all(tight for _, tight in outcomes))
        verdict = self.app.dispatch("reconcile-usage-briefings", {"shift_id": "SH-1"})[0]
        self.assertTrue(verdict["ok"], verdict["issues"])
        rows = self._all_printed_rows("SH-1")
        self.assertEqual(len(rows), sum(len(items) for items in item_sets))
        assert_report_invariants(self, canonical_snapshot(), rows, ["so"],
                                 check_tightness=False)

    def test_concurrent_same_application_id_issues_once(self):
        self.seed_six()
        self.open_canonical_shift()
        payload = {"shift_id": "SH-1", "application_id": "SAME-APP-RACE",
                   "items": [{"id": "ar", "select": {"combination": "ar"}}]}
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda _: self.app.dispatch("issue-usage-briefing", payload), range(10)))
        ids = {body["report_id"] for body, _ in results}
        self.assertEqual(len(ids), 1)
        winners = sum(not body["business_replayed"] for body, _ in results)
        self.assertEqual(winners, 1)
        listing = self.app.dispatch("list-usage-briefings", {"shift_id": "SH-1"})[0]
        self.assertEqual(listing["count"], 1)

    def test_concurrent_same_transport_key_applies_once(self):
        self.seed_six()
        self.open_canonical_shift()
        payload = {"shift_id": "SH-1", "items": [{"id": "ar", "select": {"combination": "ar"}}]}
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(
                lambda _: self.app.dispatch("issue-usage-briefing", payload, "TRANSPORT-RACE"),
                range(10)))
        self.assertEqual(sum(not replayed for _, replayed in results), 1)
        self.assertEqual({body["report_id"] for body, _ in results},
                         {results[0][0]["report_id"]})

    def test_total_that_cannot_hold_protection_stops_issuance(self):
        # Three one-per-language permits, protect TWO combos: {0,1,2}^2 needs
        # total at least 4 even before any printed number.
        for row in [receipt("P-AR", ["ar"]), receipt("P-FR", ["fr"]), receipt("P-SO", ["so"])]:
            self.app.dispatch("record-permit-receipt", row)
        self.open_canonical_shift(shift_id="SH-TINY", protected=("ar", "so"))
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("issue-usage-briefing", {
                "shift_id": "SH-TINY", "application_id": "APP-TINY",
                "items": [{"id": "q", "select": {"combination": "ar"}}]})
        self.assertEqual(caught.exception.code, "briefing_cannot_issue")
        self.assertIn("停止开报", str(caught.exception))
        listing = self.app.dispatch("list-usage-briefings", {"shift_id": "SH-TINY"})[0]
        self.assertEqual(listing["count"], 0)

    def test_multilingual_shift_end_to_end_overlap_and_readback(self):
        rows = [
            receipt("MF-1", ["fr"]), receipt("MF-2", ["fr"]),
            receipt("MA-1", ["ar"]), receipt("MA-2", ["ar"]),
            receipt("MFA-1", ["fr", "ar"]),
            receipt("MS-1", ["so"]),
        ]
        for row in rows:
            self.app.dispatch("record-permit-receipt", row)
        baseline = self.coverage()
        self.assertEqual(baseline["total"], 6)
        self.assertIn("ar+fr", baseline["counts_by_combination"])
        self.assertEqual(baseline["by_language"]["fr"], 3)
        self.assertEqual(baseline["by_language"]["ar"], 3)
        self.open_canonical_shift(shift_id="SH-MULTI", protected=("so",))
        report, _ = self.app.dispatch("issue-usage-briefing", {
            "shift_id": "SH-MULTI", "application_id": "APP-MULTI",
            "items": [
                {"id": "fr-group", "select": {"language": "fr"}},
                {"id": "ar-group", "select": {"language": "ar"}},
                {"id": "mono-combos", "select": {"combinations": ["fr", "ar"]}},
                {"id": "multi", "select": {"combination": "ar+fr"}},
            ]})
        self.assertTrue(report["protection"]["tightness_verified"])
        snap = self.app.dispatch("inspect-permit-shift", {"shift_id": "SH-MULTI"})[0]
        snapshot = {
            "keys": [c["key"] for c in snap["combinations"]],
            "total": 6,
            "combinations": {c["key"]: {"count": c["count"]} for c in snap["combinations"]},
        }
        printed = [{"item_id": i["id"], "coeffs": i["coeffs"], "lower": i["lower"],
                    "upper": i["upper"], "actual": i["actual"]} for i in report["items"]]
        assert_report_invariants(self, snapshot, printed, ["so"])

    def _all_printed_rows(self, shift_id):
        with self.app.storage.connection() as db:
            rows = db.execute(
                "SELECT items FROM permit_briefings WHERE shift_id=? ORDER BY rowid",
                (shift_id,)).fetchall()
        printed = []
        for row in rows:
            for item in json.loads(row["items"]):
                printed.append({"report_id": None, "item_id": item["id"],
                                "coeffs": item["coeffs"], "lower": item["lower"],
                                "upper": item["upper"], "actual": item["actual"]})
        return printed


class HttpAndCliWiringTests(WorkflowTestBase):
    def setUp(self):
        super().setUp()
        self.server = ApiServer(("127.0.0.1", 0), self.app)
        self.worker = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.worker.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(2)

    def request(self, method, path, body=None, headers=None):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(conn.close)
        raw = json.dumps(body).encode() if body is not None else b"{}"
        headers = {"Content-Type": "application/json", **(headers or {})}
        conn.request(method, path, raw, headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_http_discovery_ingest_open_issue_replay_readback(self):
        status, actions = self.request("GET", "/v1/actions")
        self.assertEqual(status, 200)
        for name in ("coverage-permit-baseline", "open-permit-shift",
                     "issue-usage-briefing", "inspect-usage-briefing"):
            self.assertIn(name, actions["actions"])
        status, body = self.request("POST", "/v1/actions/ingest-permit-receipts",
                                     {"receipts": SIX})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["recorded"], 6)
        status, body = self.request("POST", "/v1/actions/record-permit-receipt",
                                    receipt("P-FR-1", ["fr"]))
        self.assertEqual(status, 200)
        status, body = self.request("POST", "/v1/actions/coverage-permit-baseline", WINDOW)
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["total"], 6)
        self.assertEqual(body["result"]["counts_by_combination"]["fr"], 3)
        status, body = self.request("POST", "/v1/actions/open-permit-shift",
                                    {"shift_id": "HTTP-SH-1", **WINDOW,
                                     "protected_combinations": ["so"]})
        self.assertEqual(status, 200, body)
        issue_body = {"shift_id": "HTTP-SH-1", "application_id": "HTTP-APP-1",
                      "items": [{"id": "ar", "select": {"combination": "ar"}},
                               {"id": "fr", "select": {"language": "fr"}}]}
        headers = {"Idempotency-Key": "HTTP-IDEM-1"}
        status, first = self.request("POST", "/v1/actions/issue-usage-briefing",
                                     issue_body, headers)
        self.assertEqual(status, 200, first)
        self.assertFalse(first["replayed"])
        self.assertEqual(first["result"]["items"][0]["range"], [2, 2])
        status, replay = self.request("POST", "/v1/actions/issue-usage-briefing",
                                      issue_body, headers)
        self.assertEqual(status, 200)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["result"]["report_id"], first["result"]["report_id"])
        status, readback = self.request("POST", "/v1/actions/inspect-usage-briefing",
                                        {"report_id": first["result"]["report_id"]})
        self.assertEqual(status, 200)
        self.assertEqual(readback["result"]["report"]["shift_id"], "HTTP-SH-1")

    def test_http_conflict_error_carries_disputed_numbers(self):
        status, body = self.request("POST", "/v1/actions/ingest-permit-receipts",
                                    {"receipts": [receipt("P-DUP", ["fr"])]})
        self.assertEqual(status, 200)
        status, _ = self.request("POST", "/v1/actions/record-permit-receipt",
                                 receipt("P-DUP", ["ar"]))
        self.assertEqual(status, 200)
        status, error = self.request("POST", "/v1/actions/open-permit-shift",
                                     {"shift_id": "HTTP-DISPUTE", **WINDOW,
                                      "protected_combinations": ["so"]})
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "permit_batch_disputed")
        self.assertEqual(error["error"]["details"]["disputed_numbers"], ["P-DUP"])

    def test_cli_subcommand_issues_and_replays(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "cli.sqlite3"
            batch_file = Path(directory) / "receipts.json"
            batch_file.write_text(json.dumps({"receipts": SIX}), encoding="utf-8")

            def run(*args):
                return subprocess.run(
                    [sys.executable, "-m", "service", "--db", str(db_path), *args],
                    cwd=REPO_ROOT, check=False, capture_output=True, text=True,
                    env={**os.environ, "PYTHONPATH": str(REPO_ROOT)})

            completed = run("ingest-permit-receipts", "--input", str(batch_file))
            self.assertEqual(completed.returncode, 0, completed.stderr)
            opened = run("open-permit-shift", "--json",
                         json.dumps({"shift_id": "CLI-SH-1", **WINDOW,
                                     "protected_combinations": ["so"]}))
            self.assertEqual(opened.returncode, 0, opened.stderr)
            issue_json = json.dumps({"shift_id": "CLI-SH-1", "application_id": "CLI-APP",
                                     "items": [{"id": "ar", "select": {"combination": "ar"}},
                                               {"id": "fr", "select": {"language": "fr"}}]})
            first = run("issue-usage-briefing", "--json", issue_json, "--request-id", "CLI-KEY")
            self.assertEqual(first.returncode, 0, first.stderr)
            first_doc = json.loads(first.stdout)
            self.assertFalse(first_doc["replayed"])
            self.assertEqual(first_doc["result"]["items"][0]["range"], [2, 2])
            second = run("issue-usage-briefing", "--json", issue_json, "--request-id", "CLI-KEY")
            self.assertEqual(second.returncode, 0, second.stderr)
            second_doc = json.loads(second.stdout)
            self.assertTrue(second_doc["replayed"])
            self.assertEqual(second_doc["result"]["report_id"],
                             first_doc["result"]["report_id"])
            help_output = subprocess.run(
                [sys.executable, "-m", "service", "--help"], cwd=REPO_ROOT,
                check=True, capture_output=True, text=True,
                env={**os.environ, "PYTHONPATH": str(REPO_ROOT)}).stdout
            self.assertIn("issue-usage-briefing", help_output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
