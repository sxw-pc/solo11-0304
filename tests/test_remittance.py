from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from outboxdesk.cli import MODULES
from outboxdesk.store import Desk


class RemittanceTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "desk.db"
        self.desk = Desk(self.path, MODULES)
        self.command = 0
        self.submit("outbox.open", source="merchant")
        self.submit("outbox.begin", source="merchant", tx="initial", base=0, expected=7)
        entries = [("accounts", "payer", {"region": "north"})]
        for name, balance in [("a", 20), ("b", 30), ("c", 50)]:
            entries.append(("orders", name, {"account": "payer", "currency": "USD", "state": "posted"}))
            entries.append(("lines", f"line-{name}", {"order": name, "quantity": 1,
                                                          "unit_cents": balance, "discount_cents": 0}))
        for ordinal, (table, key, after) in enumerate(entries, 1):
            self.submit("outbox.fragment", source="merchant", tx="initial", ordinal=ordinal,
                        table=table, key=key, before=None, after=after)
        self.submit("outbox.commit", source="merchant", tx="initial")
        self.submit("projection.open", source="merchant", branch="ledger", version="net-v2")
        self.submit("projection.advance", branch="ledger", epoch=1, through=1)
        self.submit("handoff.verify", branch="ledger", proof="correct")

    def submit(self, op, status="accepted", **args):
        self.command += 1
        outcome = self.desk.submit({"id": f"test-{self.command}", "op": op, "args": args})
        self.assertEqual(outcome["status"], status, outcome)
        return outcome.get("result", outcome)

    def issue(self, order, collection, proof="correct", status="accepted"):
        return self.submit("remittance.issue", status, branch="ledger", proof=proof,
                           order=order, collection=collection)

    def receive(self, credit, collection, cents, status="accepted", payer="payer"):
        return self.submit("remittance.receive", status, credit=credit, collection=collection,
                           payer=payer, currency="USD", cents=cents)

    def test_one_fee_per_order_and_independent_partial_credits(self):
        forms = [self.issue(order, f"collect-{order}") for order in "abc"]
        self.assertEqual(sum(form["fee_cents"] for form in forms), 9)
        self.assertEqual(self.receive("wire-1", "collect-b", 15)["remaining_cents"], 15)
        self.desk = Desk(self.path, MODULES)
        self.assertTrue(self.receive("wire-1", "collect-b", 15)["duplicate"])
        self.issue("b", "collect-b-again", status="rejected")
        self.receive("wire-1", "collect-c", 15, status="rejected")
        self.receive("wire-2", "collect-b", 16, status="rejected")
        self.receive("wire-2", "collect-b", 15, status="rejected", payer="outsider")
        self.assertEqual(self.receive("wire-2", "collect-b", 15)["remaining_cents"], 0)
        self.assertEqual([item["paid_cents"] for item in self.desk.inspect("remittance")["collections"]], [0, 30, 0])
        self.assertTrue(self.desk.audit()["verified"])

    def test_old_bank_reference_survives_proof_change(self):
        self.issue("a", "collect-a")
        self.submit("outbox.begin", source="merchant", tx="discount", base=1, expected=1)
        before = {"order": "a", "quantity": 1, "unit_cents": 20, "discount_cents": 0}
        self.submit("outbox.fragment", source="merchant", tx="discount", ordinal=1,
                    table="lines", key="line-a", before=before, after={**before, "discount_cents": 5})
        self.submit("outbox.commit", source="merchant", tx="discount")
        self.submit("projection.advance", branch="ledger", epoch=1, through=2)
        self.issue("b", "new-b", status="rejected")
        self.assertEqual(self.receive("wire-a", "collect-a", 20)["remaining_cents"], 0)
        self.submit("handoff.verify", branch="ledger", proof="new-proof")
        self.issue("a", "new-a", proof="new-proof", status="rejected")
        self.assertEqual(self.issue("b", "new-b", proof="new-proof")["cents"], 30)
        self.assertTrue(self.desk.audit()["verified"])
