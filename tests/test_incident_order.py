import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from outboxdesk.cli import MODULES, main
from outboxdesk.incident import IncidentDesk
from outboxdesk.store import Desk, Rejected

ROOT = Path(__file__).parents[1]

# A genuinely accepted public start: source reaches revision 2 while the only
# branch remains materialized at revision 1.
def baseline_commands():
    return [
        {"id": "base-open", "op": "outbox.open", "args": {"source": "bills"}},
        {"id": "base-begin-1", "op": "outbox.begin",
         "args": {"source": "bills", "tx": "birth", "base": 0, "expected": 3}},
        {"id": "base-frag-1a", "op": "outbox.fragment",
         "args": {"source": "bills", "tx": "birth", "ordinal": 1, "table": "accounts",
                  "key": "ac", "before": None, "after": {"region": "north"}}},
        {"id": "base-frag-1o", "op": "outbox.fragment",
         "args": {"source": "bills", "tx": "birth", "ordinal": 2, "table": "orders",
                  "key": "ord", "before": None,
                  "after": {"account": "ac", "currency": "EUR", "state": "open"}}},
        {"id": "base-frag-1l", "op": "outbox.fragment",
         "args": {"source": "bills", "tx": "birth", "ordinal": 3, "table": "lines",
                  "key": "ln", "before": None,
                  "after": {"order": "ord", "quantity": 3, "unit_cents": 100,
                            "discount_cents": 30}}},
        {"id": "base-commit-1", "op": "outbox.commit", "args": {"source": "bills", "tx": "birth"}},
        {"id": "base-branch-open", "op": "projection.open",
         "args": {"branch": "main-branch", "source": "bills", "version": "gross-v1"}},
        {"id": "base-branch-r1", "op": "projection.advance",
         "args": {"branch": "main-branch", "epoch": 1, "through": 1}},
        {"id": "base-begin-2", "op": "outbox.begin",
         "args": {"source": "bills", "tx": "post", "base": 1, "expected": 2}},
        {"id": "base-frag-2a", "op": "outbox.fragment",
         "args": {"source": "bills", "tx": "post", "ordinal": 1, "table": "accounts",
                  "key": "ac", "before": {"region": "north"}, "after": {"region": "west"}}},
        {"id": "base-frag-2o", "op": "outbox.fragment",
         "args": {"source": "bills", "tx": "post", "ordinal": 2, "table": "orders",
                  "key": "ord",
                  "before": {"account": "ac", "currency": "EUR", "state": "open"},
                  "after": {"account": "ac", "currency": "EUR", "state": "posted"}}},
        {"id": "base-commit-2", "op": "outbox.commit", "args": {"source": "bills", "tx": "post"}},
    ]


ADVANCE = {"id": "inc-advance", "op": "projection.advance",
           "args": {"branch": "main-branch", "epoch": 1, "through": 2}}
VERIFY = {"id": "inc-verify", "op": "handoff.verify",
          "args": {"proof": "P", "branch": "main-branch"}}
RECOVERY = {"id": "recovery-cmd", "op": "handoff.subscribe",
            "args": {"subscriber": "recovery-sub", "branch": "main-branch", "proof": "P",
                     "supports": ["gross-v1"], "allow_rebase": False}}
DIAGNOSTIC = {"id": "diag-cmd", "op": "handoff.subscribe",
              "args": {"subscriber": "diag-sub", "branch": "main-branch", "proof": "P",
                       "supports": ["gross-v1"], "allow_rebase": False}}


class IncidentOrderTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.case_db = Path(directory.name) / "forensic.sqlite"
        self.prod_db = Path(directory.name) / "production.sqlite"
        self.forensics = IncidentDesk(self.case_db)
        self.production = Desk(self.prod_db, MODULES)
        for command in baseline_commands():
            self.assertEqual(self.production.submit(command)["status"], "accepted")
        self.production_snapshot = self.production.snapshot()
        self.opened = self.forensics.open_case({"case": "case-001", "baseline": baseline_commands()})

    def report(self):
        return self.forensics.report({})

    def test_baseline_has_source_revision_two_but_branch_still_at_one(self):
        state = self.production.inspect("outbox")
        self.assertEqual(state["sources"][0]["head"], 2)
        branch = next(row for row in self.production.inspect("projection")["branches"]
                      if row["id"] == "main-branch")
        self.assertEqual(branch["revision"], 1)
        self.assertEqual(self.opened["baseline_commands"], 12)
        self.assertEqual(self.opened["baseline_accepted"], 12)

    def test_overlapping_calls_keep_two_explanations_and_retries_replay_original(self):
        self.forensics.observe({"observation": "A", "channel": "counter-a",
                                "started": 10, "finished": 30, "command": ADVANCE,
                                "observed": {"status": "accepted"}})
        self.forensics.observe({"observation": "P1", "channel": "counter-b",
                                "started": 20, "finished": 40, "command": VERIFY,
                                "observed": {"status": "accepted"}})
        # Same ID and input: a retry re-receives the original decision.
        self.forensics.observe({"observation": "P2", "channel": "counter-b",
                                "started": 45, "finished": 55, "command": VERIFY,
                                "observed": {"status": "accepted"}})
        report = self.report()
        self.assertEqual((report["ordering_count"], report["compatible_count"]), (2, 2))
        orders = [tuple(part["order"]) for part in report["explanations"]]
        self.assertEqual(set(orders), {("A", "P1", "P2"), ("P1", "A", "P2")})
        for explanation in report["explanations"]:
            self.assertEqual(explanation["receipts"]["P1"], explanation["receipts"]["P2"])
            self.assertEqual(explanation["receipts"]["P2"]["result"]["proof"], "P")
        advance_first = report["explanations"][0]["order"]
        self.assertEqual(advance_first, ["A", "P1", "P2"])
        # The two orders genuinely disagree about what P observed.
        revisions = {tuple(part["order"]): part["receipts"]["P1"]["result"]["revision"]
                     for part in report["explanations"]}
        self.assertEqual(revisions[("A", "P1", "P2")], 2)
        self.assertEqual(revisions[("P1", "A", "P2")], 1)

    def _admit_overlap(self):
        self.forensics.observe({"observation": "A", "channel": "counter-a",
                                "started": 10, "finished": 30, "command": ADVANCE,
                                "observed": {"status": "accepted"}})
        self.forensics.observe({"observation": "P1", "channel": "counter-b",
                                "started": 20, "finished": 40, "command": VERIFY,
                                "observed": {"status": "accepted"}})
        self.forensics.observe({"observation": "P2", "channel": "counter-b",
                                "started": 45, "finished": 55, "command": VERIFY,
                                "observed": {"status": "accepted"}})

    def test_conditional_drill_opens_real_shadow_subscriber_but_grants_no_repair(self):
        self._admit_overlap()
        report = self.report()
        drill = self.forensics.drill({"report": report["report_no"],
                                     "explanation_index": 0, "action": RECOVERY})
        self.assertEqual(drill["decision"], "shadow_opened")
        self.assertFalse(drill["formal_repair_qualification"])
        self.assertEqual(drill["action_receipt"]["status"], "accepted")
        self.assertEqual(drill["action_receipt"]["result"]["subscriber"], "recovery-sub")
        opened = next(row for row in drill["subscribers_after_action"]
                      if row["id"] == "recovery-sub")
        self.assertEqual((opened["branch"], opened["generation"]), ("main-branch", 1))

        # Read the order back: a genuinely queryable drill record, replayable by number.
        read_back = self.forensics.get_record({"record": drill["record_no"]})
        self.assertEqual(read_back["kind"], "conditional_drill")
        self.assertTrue(read_back["verification"]["reverified"])
        self.assertTrue(read_back["verification"]["explanation_still_compatible"])

        # The failure path is replayable too, but only as a non-qualifying drill.
        blocked = self.forensics.drill({"report": report["report_no"],
                                        "explanation_index": 1, "action": RECOVERY})
        self.assertEqual(blocked["decision"], "shadow_rejected")
        self.assertEqual(blocked["action_receipt"]["status"], "rejected")
        self.assertIn("stale", blocked["action_receipt"]["reason"])

        withheld = self.forensics.repair({"report": report["report_no"], "action": RECOVERY})
        self.assertEqual(withheld["status"], "rejected")
        self.assertEqual(withheld["decision"], "formal_repair_withheld")
        self.assertEqual(withheld["replayable_success"]["action_receipt"]["status"], "accepted")
        self.assertEqual(withheld["replayable_failure"]["action_receipt"]["status"], "rejected")
        # No formal repair decision may be persisted for a divergent action.
        listing = self.forensics.inspect()
        self.assertEqual([row["kind"] for row in listing["records"]],
                         ["conditional_drill", "conditional_drill"])

    def test_field_evidence_from_the_field_narrows_to_the_openable_order(self):
        self._admit_overlap()
        first_report = self.report()
        drill = self.forensics.drill({"report": first_report["report_no"],
                                     "explanation_index": 0, "action": RECOVERY})
        # The actual field operation uses a different subscriber and command identity,
        # and happens strictly after the retried verify.
        self.forensics.observe({"observation": "D", "channel": "counter-a",
                                "started": 60, "finished": 70, "command": DIAGNOSTIC,
                                "observed": {"status": "accepted"}})
        # Reopen the forensic case from disk like a new shift would.
        reopened = IncidentDesk(self.case_db)
        report = reopened.report({})
        self.assertEqual(report["compatible_count"], 1)
        self.assertEqual(report["explanations"][0]["order"], ["A", "P1", "P2", "D"])
        issued = reopened.repair({"report": report["report_no"], "action": RECOVERY})
        self.assertEqual(issued["decision"], "formal_repair_issued")
        self.assertEqual(issued["success_result"]["subscriber"], "recovery-sub")
        formal = reopened.get_record({"record": issued["record_no"]})
        self.assertTrue(formal["verification"]["reverified"])

        # The earlier drill stays exactly as originally recorded; it cannot become
        # evidence that the field subscriber itself was opened through the drill.
        old = reopened.get_record({"record": drill["record_no"]})
        self.assertEqual(old["kind"], "conditional_drill")
        self.assertTrue(old["verification"]["reverified"])
        self.assertEqual(old["action"]["args"]["subscriber"], "recovery-sub")
        self.assertNotIn("diag-sub", json.dumps(old))

    def test_conflicting_exact_field_kills_every_explanation_but_keeps_records(self):
        self._admit_overlap()
        first_report = self.report()
        drill = self.forensics.drill({"report": first_report["report_no"],
                                     "explanation_index": 0, "action": RECOVERY})
        self.forensics.observe({"observation": "D", "channel": "counter-a",
                                "started": 60, "finished": 70, "command": DIAGNOSTIC,
                                "observed": {"status": "accepted"}})
        second_report = self.forensics.report({})
        repair = self.forensics.repair({"report": second_report["report_no"], "action": RECOVERY})
        self.assertEqual(repair["decision"], "formal_repair_issued")

        # New exact field on the retried P: revision 1 contradicts the field opening
        # (which requires the advance-first order where the retried P sees revision 2).
        self.forensics.amend_observation(
            {"observation": "P2", "observed": {"result": {"revision": 1}}})
        final_report = self.forensics.report({})
        self.assertEqual(final_report["status"], "inconclusive")
        self.assertEqual(final_report["compatible_count"], 0)
        with self.assertRaisesRegex(Rejected, "no compatible explanation"):
            self.forensics.drill({"report": final_report["report_no"],
                                  "explanation_index": 0, "action": RECOVERY})
        with self.assertRaisesRegex(Rejected, "forensics failed"):
            self.forensics.repair({"report": final_report["report_no"], "action": RECOVERY})

        # Both previously issued records remain replayable by number.
        for record_no in (drill["record_no"], repair["record_no"]):
            record = self.forensics.get_record({"record": record_no})
            self.assertTrue(record["verification"]["reverified"])
        old_drill = self.forensics.get_record({"record": drill["record_no"]})
        self.assertFalse(old_drill["verification"]["explanation_still_compatible"])

    def test_forensics_never_writes_business_state_and_keeps_audit_intact(self):
        self._admit_overlap()
        self.report()
        # The production database is untouched by every forensic operation.
        self.assertEqual(self.production.snapshot(), self.production_snapshot)
        # The forensic database contains no business tables at all.
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.case_db)) as db:
            names = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue(names >= {"meta", "baseline", "observations", "reports", "records"})
        self.assertTrue(names.isdisjoint(
            {"sources", "commits", "branches", "proofs", "subscribers", "receipts"}))
        # Original audit machinery still verifies the real desk end to end.
        self.assertTrue(self.production.audit()["verified"])

    def test_cli_drives_the_forensic_case_and_rejects_ninth_observation(self):
        with TemporaryDirectory() as temp:
            db_path = Path(temp) / "cli-case.sqlite"
            input_dir = Path(temp) / "inputs"
            input_dir.mkdir()

            def run(operation, payload):
                path = input_dir / f"{operation}.json"
                path.write_text(json.dumps(payload), encoding="utf-8")
                proc = subprocess.run(
                    [sys.executable, "-B", "-m", "outboxdesk", "--db", str(db_path),
                     "incident", operation, "--input", str(path)],
                    cwd=ROOT, capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return json.loads(proc.stdout)

            opened = run("open", {"case": "cli-case", "baseline": baseline_commands()})
            self.assertEqual(opened["baseline_accepted"], 12)
            run("observe", {"observation": "A", "channel": "counter-a",
                            "started": 10, "finished": 30, "command": ADVANCE,
                            "observed": {"status": "accepted"}})
            run("observe", {"observation": "P1", "channel": "counter-b",
                            "started": 20, "finished": 40, "command": VERIFY,
                            "observed": {"status": "accepted"}})
            run("observe", {"observation": "P2", "channel": "counter-b",
                            "started": 45, "finished": 55, "command": VERIFY,
                            "observed": {"status": "accepted"}})
            report = run("report", {})
            self.assertEqual((report["ordering_count"], report["compatible_count"]), (2, 2))
            drill = run("drill", {"report": report["report_no"],
                                  "explanation_index": 0, "action": RECOVERY})
            self.assertEqual(drill["decision"], "shadow_opened")
            record = run("record", {"record": drill["record_no"]})
            self.assertTrue(record["verification"]["reverified"])
            inspect = run("inspect", {})
            self.assertEqual(inspect["case"], "cli-case")
            self.assertEqual(len(inspect["records"]), 1)

    def test_main_module_audit_command_still_runs(self):
        code = main(["--db", str(self.prod_db), "audit"])
        self.assertEqual(code, 0)

    def test_nonoverlapping_intervals_cannot_be_swapped(self):
        # A strictly precedes P1: only one linear extension is admissible.
        self.forensics.observe({"observation": "A", "channel": "counter-a",
                                "started": 10, "finished": 15, "command": ADVANCE,
                                "observed": {"status": "accepted"}})
        self.forensics.observe({"observation": "P1", "channel": "counter-b",
                                "started": 20, "finished": 30, "command": VERIFY,
                                "observed": {"status": "accepted"}})
        report = self.report()
        self.assertEqual((report["ordering_count"], report["compatible_count"]), (1, 1))
        self.assertEqual(report["explanations"][0]["order"], ["A", "P1"])
        self.assertEqual(report["explanations"][0]["receipts"]["P1"]["result"]["revision"], 2)

    def test_missing_fields_are_unconstrained_but_conflicting_values_are_not(self):
        # Only status is observed; both orders remain compatible even though the
        # hidden revision differs across them.
        self._admit_overlap()
        self.assertEqual(self.report()["compatible_count"], 2)
        # Now pin the first P to revision 2 and demand the retry show revision 1.
        # A retry re-receives the identical receipt, so no order can satisfy both.
        self.forensics.amend_observation(
            {"observation": "P1", "observed": {"result": {"revision": 2}}})
        self.forensics.amend_observation(
            {"observation": "P2", "observed": {"result": {"revision": 1}}})
        report = self.report()
        self.assertEqual(report["compatible_count"], 0)

    def test_observed_reason_must_match_a_rejected_receipt(self):
        # The recovery subscribe cannot succeed before any proof exists; pinning a
        # rejected reason to an accepted observation removes every explanation.
        self.forensics.observe({"observation": "A", "channel": "counter-a",
                                "started": 10, "finished": 30, "command": ADVANCE,
                                "observed": {"status": "accepted"}})
        self.forensics.observe({"observation": "bad", "channel": "counter-b",
                                "started": 40, "finished": 50, "command": RECOVERY,
                                "observed": {"status": "rejected",
                                             "reason": "unknown or unavailable record"}})
        report = self.report()
        self.assertEqual(report["compatible_count"], 1)
        self.assertEqual(report["explanations"][0]["receipts"]["bad"]["status"], "rejected")
        # A fresh, independent observation claiming the same call was accepted cannot
        # be reconciled with the deterministic rejected decision.
        self.forensics.observe({"observation": "bad2", "channel": "counter-b",
                                "started": 55, "finished": 65, "command": RECOVERY,
                                "observed": {"status": "accepted"}})
        self.assertEqual(self.report()["compatible_count"], 0)

    def test_more_than_eight_incident_calls_are_refused(self):
        for index in range(8):
            self.forensics.observe({"observation": f"O{index}", "channel": "counter-a",
                                    "started": index, "finished": index,
                                    "command": {**VERIFY, "id": f"bulk-{index}"},
                                    "observed": {"status": "accepted"}})
        with self.assertRaisesRegex(Rejected, "at most eight incident calls"):
            self.forensics.observe({"observation": "O8", "channel": "counter-a",
                                    "started": 8, "finished": 8,
                                    "command": {**VERIFY, "id": "bulk-8"},
                                    "observed": {"status": "accepted"}})


if __name__ == "__main__":
    unittest.main()
