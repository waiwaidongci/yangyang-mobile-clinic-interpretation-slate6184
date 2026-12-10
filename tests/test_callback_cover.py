"""Check language fit, time boundaries and report-only permission aggregation."""
from service.domain import callback_cover
from tests.test_domain_workflow import Workbench


class CallbackTests(Workbench):
    def setUp(self):
        super().setUp()
        self.catalog = {row["id"]: callback_cover.asset(row) for row in self.inventory["rows"][:-1]}
        self.rows = [callback_cover.measurement(row) for row in self.initial["measurements"]]
        self.query = callback_cover.query({key: self.steps[3]["data"][key] for key in callback_cover.REQUIRED})

    def test_full_language_coverage_overrides_faster_single_language_route(self):
        result = callback_cover.rank(self.catalog, self.rows, self.query, self.at)
        self.assertEqual([option["id"] for option in result], ["staff-17"])
        self.assertEqual(result[0]["coverage"], ["ar", "fr"])

    def test_packed_windows_are_coalesced_before_earliest_callback(self):
        appointments = [{"start_at": 30, "end_at": 160}, {"start_at": 150, "end_at": 200}]
        self.assertEqual(callback_cover.available(appointments, 0, 260, 60), 200)
        self.assertIsNone(callback_cover.available(appointments, 0, 259, 60))

    def test_permission_scope_expansion_is_not_allowed(self):
        query = self.query | {"needed": ["fr", "so"]}
        self.assertFalse(callback_cover.rank(self.catalog, self.rows, query, self.at))

    def test_expiration_is_measured_in_overrun_seconds(self):
        consent = self.rows[1]
        too_long = self.rows[2] | {"end_at": consent["end_at"] + 24}
        issue = callback_cover.analyze(self.catalog, [consent, too_long])[0]
        self.assertEqual((issue["rule"], issue["residual"]), ("consent_window", 24))

    def test_withdrawn_consent_blocks_existing_and_new_use(self):
        withdrawn = self.rows[0] | {"status": "withdrawn"}
        self.assertFalse(callback_cover.rank(self.catalog, [withdrawn, *self.rows[1:]], self.query, self.at))
        self.assertEqual(callback_cover.consent_violation(withdrawn, self.rows[2]), ("consent_unavailable", 1))

    def test_operational_coverage_exposes_counts_without_permission_ids(self):
        self.start()
        result = self.app.dispatch("inspect-callback-language-coverage", {"stream": self.stream,
                                   "start_at": self.at + 2000, "end_at": self.at + 2100})[0]
        self.assertEqual(result["active_permissions_by_language"], {"ar": 1, "fr": 1})
        self.assertNotIn(self.rows[0]["permission"], str(result))
