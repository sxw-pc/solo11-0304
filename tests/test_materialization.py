from contextlib import closing
import sqlite3
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from outboxdesk.cli import MODULES
from outboxdesk.store import Desk, Rejected

DEMO = json.loads((Path(__file__).parents[1] / "outboxdesk" / "demo.json").read_text(encoding="utf-8"))


class MaterializationTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "fresh.sqlite"
        self.assertFalse(self.path.exists())
        self.desk = Desk(self.path, MODULES)
        self.seq = 0

    def action(self, op, failure=None, **args):
        self.seq += 1
        outcome = self.desk.submit(dict(id=f"case-{self.seq}", op=op, args=args))
        if failure:
            self.assertEqual(outcome, {"status": "rejected", "reason": failure})
        else:
            self.assertEqual(outcome["status"], "accepted", outcome)
            return outcome["result"]

    def through(self, identity):
        outputs = {}
        for cmd in DEMO:
            outputs[cmd["id"]] = self.desk.submit(cmd)
            if cmd["id"] == identity:
                return outputs
        self.fail(identity)

    def commit(self, tx, failure=None):
        return self.action("outbox.commit", failure, source="bills", tx=tx)

    def begin(self, tx, base, expected):
        self.action("outbox.begin", source="bills", tx=tx, base=base, expected=expected)

    def fragment(self, tx, ordinal, bucket, key, before, after, failure=None):
        return self.action("outbox.fragment", failure, source="bills", tx=tx, ordinal=ordinal, table=bucket,
                           key=key, before=before, after=after)

    def advance(self, branch, revision, epoch=1, failure=None):
        return self.action("projection.advance", failure, branch=branch, through=revision, epoch=epoch)

    def reconcile(self, branch, proof):
        return self.action("handoff.verify", branch=branch, proof=proof)

    def switch(self, name, grant, proof, target="net", cursor=2, generation=1, failure=None):
        return self.action("handoff.switch", failure, switch=name, subscriber="finance", target=target, grant=grant,
                           proof=proof, cursor=cursor, generation=generation, now=3)

    def test_out_of_order_fragments_and_incomplete_commit_recovery(self):
        results = self.through("early-commit")
        self.assertEqual(results["early-commit"]["reason"], "transaction incomplete")
        self.assertEqual(self.desk.inspect("outbox")["source_image"], [])
        self.desk = Desk(self.path, MODULES)
        account = {"region": "north"}
        self.fragment("birth", 1, "accounts", "ac", None, account)
        self.assertEqual(self.fragment("birth", 1, "accounts", "ac", None, account)["duplicate"], 1)
        self.fragment("birth", 1, "accounts", "ac", None, {"region": "south"}, "conflicting fragment at same ordinal")
        self.assertEqual(self.commit("birth")["revision"], 1)
        self.assertEqual(len(self.desk.inspect("outbox")["source_image"]), 3)
        self.assertTrue(self.desk.audit()["verified"])

    def test_head_fence_and_before_image_rollback(self):
        self.through("commit-birth")
        self.begin("stale", 1, 1)
        self.begin("wrong-image", 1, 1)
        self.fragment("wrong-image", 1, "accounts", "ac", {"region": "west"}, {"region": "lake"})
        self.commit("wrong-image", "before-image mismatch: accounts/ac")
        self.begin("new", 1, 1)
        self.fragment("new", 1, "accounts", "ac", {"region": "north"}, {"region": "lake"})
        self.assertEqual(self.commit("new")["revision"], 2)
        self.commit("stale", "source head moved")
        self.action("outbox.abort", source="bills", tx="stale")
        self.commit("stale", "transaction is finalized")
        self.assertEqual(len(self.desk.inspect("outbox")["commits"]), 2)

    def test_referential_closure_and_transactional_compensation(self):
        self.through("commit-birth")
        self.begin("orphans", 1, 1)
        self.fragment("orphans", 1, "accounts", "ac", {"region": "north"}, None)
        self.commit("orphans", "order ord references missing account")
        self.assertEqual(len(self.desk.inspect("outbox")["source_image"]), 3)
        original = self.desk.inspect("outbox")["commits"][0]
        self.action("outbox.reverse-tip", "reversal target is not the source tip", source="bills", tx="wrong",
                    expected_tip=1, fingerprint="other")
        fix = self.action("outbox.reverse-tip", source="bills", tx="undo-birth", expected_tip=1, fingerprint=original["fingerprint"])
        self.assertEqual((fix["revision"], fix["reversed"]), (2, "birth"))
        self.assertEqual(self.desk.inspect("outbox")["source_image"], [])
        self.action("projection.open", source="bills", branch="compensated", version="gross-v1")
        self.assertEqual(self.advance("compensated", 2)["totals"], {})
        self.assertEqual(self.reconcile("compensated", "reverse-proof")["decision"], "reconciled")

    def test_cross_version_fork_recomputes_posting_and_region(self):
        outcomes = self.through("commit-post")
        self.assertEqual(outcomes["gross-first"]["result"]["totals"], {'["north","EUR"]': {"orders": 1, "amount": 300}})
        self.assertEqual(outcomes["net-fork"]["result"]["totals"], {})
        self.assertEqual(self.advance("net", 2)["totals"], {'["west","EUR"]': {"orders": 1, "amount": 270}})
        self.assertEqual(self.reconcile("net", "valid-net")["decision"], "reconciled")
        self.advance("net", 3, failure="requested revision beyond source head")
        self.assertEqual(self.reconcile("net", "unchanged-net")["revision"], 2)

    def test_behind_cursor_contracts_change_real_subscriber_route(self):
        self.through("replace")
        self.action("handoff.grant", "authority cannot grant this handoff contract", grant="forged", subscriber="finance",
                    kind="replace-view", authority="delivery_owner", expires=10)
        self.action("handoff.subscribe", subscriber="fixed", branch="gross", proof="gross2", supports=["gross-v1"],
                    allow_rebase=False)
        self.action("handoff.grant", "subscriber has not consented to replacement", grant="no-consent", subscriber="fixed",
                    kind="replace-view", authority="reconciliation_owner", expires=10)
        self.switch("denied", "keep", "net1", failure="target behind delivered cursor")
        state = next(row for row in self.desk.inspect("handoff")["subscribers"] if row["id"] == "finance")
        self.assertEqual((state["branch"], state["cursor"], state["generation"]), ("gross", 2, 1))
        outcome = self.switch("replace-now", "replace", "net1")
        self.assertEqual((outcome["branch"], outcome["cursor"], outcome["decision"]), ("net", 1, "replacement_required"))
        self.action("handoff.deliver", "subscriber delivery generation stale", subscriber="finance", generation=1, through=2, proof="gross2")
        published = self.action("handoff.deliver", subscriber="finance", generation=2, through=1, proof="net1")
        self.assertEqual(published["totals"], {})

    def test_rewind_replay_same_source_revision_needs_new_proof(self):
        self.through("replace")
        self.advance("net", 2)
        old = self.reconcile("net", "old-net2")
        rewind = self.action("projection.rewind", branch="net", epoch=1, snapshot="net-first")
        self.assertEqual((rewind["epoch"], rewind["revision"]), (2, 1))
        self.desk = Desk(self.path, MODULES)
        self.advance("net", 2, failure="branch generation stale")
        self.advance("net", 2, epoch=2)
        self.switch("old-proof", "keep", "old-net2", failure="proof is stale for branch")
        current = self.reconcile("net", "new-net2")
        self.assertEqual(current["revision"], old["revision"])
        self.assertEqual(self.switch("ready", "keep", "new-net2")["decision"], "cursor_preserved")
        self.action("projection.rewind", "move subscribers away before rewinding", branch="net", epoch=2, snapshot="net-first")
        self.assertTrue(self.desk.audit()["verified"])

    def test_independent_reconciliation_detects_projection_row_drift(self):
        self.through("replace")
        self.advance("net", 2)
        with closing(self.desk.connect()) as db:
            db.execute("UPDATE branches SET totals='{}' WHERE id='net'")
        result = self.reconcile("net", "damaged")
        self.assertEqual(result["mismatches"], ["region-currency-totals"])
        self.switch("bad", "keep", "damaged", failure="projection proof quarantined")
        with self.assertRaisesRegex(Rejected, "replay decision mismatch"):
            self.desk.audit()

    def test_transaction_that_moves_line_invalidates_both_order_buckets(self):
        self.through("commit-post")
        self.advance("net", 2)
        self.begin("move-line", 2, 2)
        self.fragment("move-line", 1, "orders", "other", None, {"account": "ac", "currency": "USD", "state": "posted"})
        line = {"order": "ord", "quantity": 3, "unit_cents": 100, "discount_cents": 30}
        self.fragment("move-line", 2, "lines", "ln", line, {**line, "order": "other"})
        self.commit("move-line")
        result = self.advance("net", 3)
        self.assertEqual(result["affected_orders"], ["ord", "other"])
        self.assertEqual(result["totals"], {'["west","EUR"]': {"orders": 1,"amount": 0}, '["west","USD"]': {"orders": 1,"amount": 270}})
        self.assertEqual(self.reconcile("net", "both")["decision"], "reconciled")

    def test_failed_head_write_rolls_back_image_and_commit_identity(self):
        self.through("part-birth-1")
        command = dict(id="retry", op="outbox.commit", args=dict(source="bills", tx="birth"))
        before = self.desk.snapshot()
        with closing(self.desk.connect()) as db:
            db.execute("""CREATE TRIGGER test_head_failure BEFORE UPDATE ON sources
                       BEGIN SELECT RAISE(ABORT,'forced write failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "forced write failure"):
            self.desk.submit(command)
        self.assertEqual(self.desk.snapshot(), before)
        with closing(self.desk.connect()) as db:
            db.execute("DROP TRIGGER test_head_failure")
        self.desk = Desk(self.path, MODULES)
        self.assertEqual(self.desk.submit(command)["result"]["revision"], 1)
        self.action("projection.open", branch="verify-recovered", source="bills", version="gross-v1")
        self.assertEqual(self.advance("verify-recovered", 1)["materialized"], 1)
        self.assertEqual(self.reconcile("verify-recovered", "proof-recovered")["decision"], "reconciled")
        self.assertTrue(self.desk.audit()["verified"])


if __name__ == "__main__":
    unittest.main()
