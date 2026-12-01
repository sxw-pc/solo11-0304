"""Batch reference issuance, dual fulfillment contracts and fee assertions.

Covers the acceptance scenarios from the bank collection redesign:

* one payer's 20/30/50 receivables: immediate terms need 2 references (not 3),
  deterministic per-order write-off, replay/reroute idempotency;
* payer-signed whole-group release: one 100-cent reference, 50 arrives first
  with zero write-offs (escrow), the second 50 settles all three;
* the six-order counterexample 10,10,20,20,30,30: naive first-fit issues 4
  references while the exact optimum is 3;
* live source discount + new order + projection re-reconciliation, database
  reopen, old-credit replay and frozen-amount continuation;
* 20,30,60 discounted to 20,30,50 changes the optimal immediate count 1 -> 2;
* a legacy single 30-cent reference survives with two installments.
"""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from outboxdesk.cli import MODULES
from outboxdesk.store import Desk
from outboxdesk import remittance


class BatchRemittanceTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "desk.db"
        self.desk = Desk(self.path, MODULES)
        self.seq = 0

    # -- command / SQL helpers -------------------------------------------------

    def cmd(self, op, status="accepted", **args):
        self.seq += 1
        outcome = self.desk.submit({"id": f"case-{self.seq}", "op": op, "args": args})
        self.assertEqual(outcome["status"], status, outcome)
        return outcome.get("result", outcome)

    def sql(self, query, params=()):
        with closing(self.desk.connect()) as db:
            return [dict(row) for row in db.execute(query, params)]

    def sql_one(self, query, params=()):
        found = self.sql(query, params)
        self.assertEqual(len(found), 1, (query, found))
        return found[0]

    def reopen(self):
        self.desk = Desk(self.path, MODULES)

    def audit_ok(self):
        self.assertTrue(self.desk.audit()["verified"])

    def build_ledger(self, orders, proof="proof-1", source="merchant",
                     account="payer", currency="USD", branch="ledger"):
        """Create source + posted net-v2 branch reconciled at revision 1.

        ``orders`` is a list of ``(order_id, net_cents_at_birth)``; each order
        gets one quantity-1 line with zero discount.
        """
        self.source, self.branch, self.account, self.currency = source, branch, account, currency
        self.cmd("outbox.open", source=source)
        self.cmd("outbox.begin", source=source, tx="initial", base=0,
                 expected=1 + 2 * len(orders))
        self.cmd("outbox.fragment", source=source, tx="initial", ordinal=1,
                 table="accounts", key=account, before=None, after={"region": "north"})
        ordinal = 2
        for order_id, amount in orders:
            self.cmd("outbox.fragment", source=source, tx="initial", ordinal=ordinal,
                     table="orders", key=order_id, before=None,
                     after={"account": account, "currency": currency, "state": "posted"})
            ordinal += 1
            self.cmd("outbox.fragment", source=source, tx="initial", ordinal=ordinal,
                     table="lines", key=f"line-{order_id}", before=None,
                     after={"order": order_id, "quantity": 1, "unit_cents": amount,
                            "discount_cents": 0})
            ordinal += 1
        self.cmd("outbox.commit", source=source, tx="initial")
        self.cmd("projection.open", source=source, branch=branch, version="net-v2")
        self.cmd("projection.advance", branch=branch, epoch=1, through=1)
        result = self.cmd("handoff.verify", branch=branch, proof=proof)
        self.assertEqual(result["decision"], "reconciled")

    def add_order_tx(self, tx, base, order_id, amount):
        self.cmd("outbox.begin", source=self.source, tx=tx, base=base, expected=2)
        self.cmd("outbox.fragment", source=self.source, tx=tx, ordinal=1,
                 table="orders", key=order_id, before=None,
                 after={"account": self.account, "currency": self.currency, "state": "posted"})
        self.cmd("outbox.fragment", source=self.source, tx=tx, ordinal=2,
                 table="lines", key=f"line-{order_id}", before=None,
                 after={"order": order_id, "quantity": 1, "unit_cents": amount,
                        "discount_cents": 0})
        self.cmd("outbox.commit", source=self.source, tx=tx)

    def discount_tx(self, tx, base, order_id, unit_cents, old_discount, new_discount):
        before = {"order": order_id, "quantity": 1, "unit_cents": unit_cents,
                  "discount_cents": old_discount}
        after = {**before, "discount_cents": new_discount}
        self.cmd("outbox.begin", source=self.source, tx=tx, base=base, expected=1)
        self.cmd("outbox.fragment", source=self.source, tx=tx, ordinal=1,
                 table="lines", key=f"line-{order_id}", before=before, after=after)
        self.cmd("outbox.commit", source=self.source, tx=tx)

    def advance(self, through, epoch=1):
        return self.cmd("projection.advance", branch=self.branch, epoch=epoch, through=through)

    def reverify(self, proof):
        return self.cmd("handoff.verify", branch=self.branch, proof=proof)

    def accept_terms(self, terms_id="terms-1", payer="payer", currency="USD"):
        return self.cmd("remittance.accept-terms", terms=terms_id, payer=payer, currency=currency)

    def plan(self, orders, mode="immediate", proof="proof-1"):
        return self.cmd("remittance.plan", branch=self.branch, proof=proof,
                        orders=list(orders), mode=mode)

    def batch(self, orders, collection="batch", mode="immediate", terms=None,
              proof="proof-1", status="accepted", op="remittance.issue-batch"):
        return self.cmd(op, status, collection=collection, branch=self.branch, proof=proof,
                        orders=list(orders), mode=mode, terms=terms)

    def receive(self, credit, collection, cents, status="accepted",
                payer="payer", currency="USD"):
        return self.cmd("remittance.receive", status, credit=credit, collection=collection,
                        payer=payer, currency=currency, cents=cents)

    # -- SQLite state views ----------------------------------------------------

    def collections(self):
        return self.sql("SELECT * FROM collections ORDER BY id")

    def items(self):
        return self.sql("SELECT * FROM collection_items ORDER BY collection, position, order_id")

    def item(self, order_id):
        return self.sql_one("SELECT * FROM collection_items WHERE order_id=?", (order_id,))

    def writeoffs(self):
        return self.sql("SELECT * FROM writeoffs ORDER BY id")

    def credits(self):
        return self.sql("SELECT * FROM bank_credits ORDER BY id")

    def ref_for(self, order_id):
        return self.sql_one(
            "SELECT c.id AS collection FROM collection_items ci "
            "JOIN collections c ON c.id = ci.collection WHERE ci.order_id=?",
            (order_id,))["collection"]

    def settle_each_order(self, batch_result, credit_prefix):
        """Pay every bundled order with its own exact frozen amount; return
        the per-order settlement results."""
        amounts = {item["order_id"]: item["amount_cents"] for item in self.items()}
        results = []
        for ref in batch_result["references"]:
            for order_id in ref["orders"]:
                results.append(self.receive(
                    f"{credit_prefix}-{order_id}", ref["collection"], amounts[order_id]))
        return results

    # -- scenarios -------------------------------------------------------------

    def test_immediate_20_30_50_uses_two_refs_and_writes_off_per_order(self):
        self.build_ledger([("a", 20), ("b", 30), ("c", 50)])

        quote = self.plan(["a", "b", "c"], "immediate")
        self.assertEqual(quote["minimum_references"], 2)
        self.assertEqual(quote["greedy_first_fit_references"], 2)
        # The three amounts are not subset-sum-distinct: 50 == order c == a+b.
        self.assertFalse(remittance.is_unambiguous([20, 30, 50]))

        issued = self.batch(["a", "b", "c"], collection="imm235", mode="immediate")
        # Old per-order entry: three references, 3 * 3 = 9 fee cents.
        # Packed immediate plan: the minimum is two actually issued references.
        self.assertEqual(issued["reference_count"], 2)
        self.assertLess(issued["reference_count"], 3)
        self.assertEqual(issued["fee_cents"], 6)
        self.assertEqual(issued["total_cents"], 100)
        self.assertEqual([ref["fee_cents"] for ref in issued["references"]], [3, 3])

        cols = self.collections()
        self.assertEqual([c["id"] for c in cols], ["imm235#1", "imm235#2"])
        self.assertTrue(all(c["mode"] == "immediate" for c in cols))
        self.assertEqual(sum(c["fee_cents"] for c in cols), 6)
        self.assertEqual(sum(c["escrow_cents"] for c in cols), 0)

        items = {i["order_id"]: i for i in self.items()}
        self.assertEqual({o: items[o]["amount_cents"] for o in ("a", "b", "c")},
                         {"a": 20, "b": 30, "c": 50})
        for ref in issued["references"]:
            self.assertTrue(remittance.is_unambiguous(
                [items[o]["amount_cents"] for o in ref["orders"]]))
        self.assertFalse(any(set(ref["orders"]) == {"a", "b", "c"}
                             for ref in issued["references"]))

        # Every exact-order arrival names exactly that one roster member.
        results = self.settle_each_order(issued, "w235")
        for result, expected_order in zip(results,
                                          [o for ref in issued["references"]
                                           for o in ref["orders"]]):
            self.assertEqual([row["order"] for row in result["settled"]], [expected_order])

        self.assertEqual(sorted((w["order_id"], w["cents"]) for w in self.writeoffs()),
                         [("a", 20), ("b", 30), ("c", 50)])
        self.assertTrue(all(i["state"] == "settled" for i in self.items()))
        self.assertEqual(len(self.credits()), 3)
        self.assertEqual(sum(c["paid_cents"] for c in self.collections()), 100)

        # Retrying an old arrival (new receipt id, same credit number) is a
        # duplicate no-op ...
        ref_a, ref_c = self.ref_for("a"), self.ref_for("c")
        self.assertTrue(self.receive("w235-a", ref_a, 20)["duplicate"])
        # ... and routing the same credit number at another reference is a
        # identity conflict that cannot produce a second settlement.
        self.receive("w235-a", ref_c, 20, status="rejected")
        self.assertEqual(len(self.writeoffs()), 3)
        self.assertEqual({w["order_id"] for w in self.writeoffs()}, {"a", "b", "c"})
        self.audit_ok()

    def test_group_release_100_reference_escrows_50_then_settles_all(self):
        self.build_ledger([("a", 20), ("b", 30), ("c", 50)])

        # Under immediate terms the whole 20/30/50 group is not issuable ...
        self.assertEqual(self.plan(["a", "b", "c"], "immediate")["minimum_references"], 2)
        # ... but a signed whole-group release authorizes the one-reference
        # combination the immediate contract cannot pack.
        self.assertEqual(self.plan(["a", "b", "c"], "group-release")["minimum_references"], 1)

        self.batch(["a", "b", "c"], collection="no-terms", mode="group-release",
                   terms=None, status="rejected")
        self.accept_terms("terms-eur", payer="payer", currency="EUR")
        self.batch(["a", "b", "c"], collection="bad-terms", mode="group-release",
                   terms="terms-eur", status="rejected")

        self.accept_terms("terms-group-1", payer="payer", currency="USD")
        issued = self.batch(["a", "b", "c"], collection="release1",
                            mode="group-release", terms="terms-group-1")
        self.assertEqual(issued["reference_count"], 1)
        ref = issued["references"][0]["collection"]
        self.assertEqual((issued["references"][0]["cents"], issued["fee_cents"]), (100, 3))
        self.assertEqual(issued["references"][0]["orders"], ["a", "b", "c"])

        header = self.sql_one("SELECT * FROM collections WHERE id=?", (ref,))
        self.assertEqual((header["mode"], header["terms"], header["issued_cents"],
                          header["fee_cents"]),
                         ("group-release", "terms-group-1", 100, 3))

        # First formal arrival of 50: the group is short of 100, so the money
        # sits in escrow and NOT ONE order is written off (even though 20+30
        # would sum to 50 under the immediate rule).
        first = self.receive("gr-w1", ref, 50)
        self.assertEqual(first["remaining_cents"], 50)
        self.assertEqual(first["escrow_cents"], 50)
        self.assertEqual(first["settled"], [])
        self.assertTrue(all(i["state"] == "open" for i in self.items()))
        self.assertEqual(self.writeoffs(), [])
        header = self.sql_one("SELECT * FROM collections WHERE id=?", (ref,))
        self.assertEqual((header["paid_cents"], header["escrow_cents"]), (50, 50))

        # Replaying the first arrival changes nothing.
        self.assertTrue(self.receive("gr-w1", ref, 50)["duplicate"])
        self.assertEqual(self.writeoffs(), [])
        self.assertTrue(all(i["state"] == "open" for i in self.items()))

        # Second arrival of 50 funds the whole group -> all three settle at once.
        second = self.receive("gr-w2", ref, 50)
        self.assertEqual(second["remaining_cents"], 0)
        self.assertTrue(second["released"])
        self.assertEqual([row["order"] for row in second["settled"]], ["a", "b", "c"])
        states = {i["order_id"]: i["state"] for i in self.items()}
        self.assertEqual(states, {"a": "settled", "b": "settled", "c": "settled"})
        self.assertEqual(sorted((w["order_id"], w["cents"], w["credit"])
                               for w in self.writeoffs()),
                         [("a", 20, "gr-w2"), ("b", 30, "gr-w2"), ("c", 50, "gr-w2")])
        header = self.sql_one("SELECT * FROM collections WHERE id=?", (ref,))
        self.assertEqual((header["paid_cents"], header["escrow_cents"]), (100, 0))

        # No further money can be applied to a fully funded reference.
        self.receive("gr-w3", ref, 1, status="rejected")
        self.assertEqual(len(self.credits()), 2)
        self.audit_ok()

    def test_six_order_counterexample_greedy_four_optimal_three(self):
        six = [("o1", 10), ("o2", 10), ("o3", 20),
               ("o4", 20), ("o5", 30), ("o6", 30)]
        self.build_ledger(six)
        ids = [order_id for order_id, _ in six]
        amounts = dict(six)

        # The quoted naive policy: amount-order first-fit into the first
        # existing unambiguous reference issues exactly four references.
        greedy = remittance.greedy_first_fit_groups(six)
        self.assertEqual(greedy, [["o1", "o3"], ["o2", "o4"], ["o5"], ["o6"]])
        self.assertEqual(len(greedy), 4)
        for group in greedy:
            self.assertTrue(remittance.is_unambiguous([amounts[o] for o in group]))

        # The exact minimum partition is three ambiguity-free references.
        optimal = remittance.plan_immediate_groups(six)
        self.assertEqual(len(optimal), 3)
        self.assertEqual(remittance.minimum_immediate_references(six), 3)
        self.assertEqual(sorted(o for group in optimal for o in group), sorted(ids))
        for group in optimal:
            self.assertTrue(remittance.is_unambiguous([amounts[o] for o in group]))

        quote = self.plan(ids, "immediate")
        self.assertEqual((quote["minimum_references"],
                          quote["greedy_first_fit_references"]), (3, 4))

        issued = self.batch(ids, collection="six", mode="immediate")
        self.assertEqual(issued["reference_count"], 3)
        self.assertEqual(issued["fee_cents"], 9)
        self.assertEqual(sum(ref["cents"] for ref in issued["references"]), 120)

        results = self.settle_each_order(issued, "six-w")
        self.assertEqual(len(results), 6)
        self.assertEqual(len(self.writeoffs()), 6)
        self.assertEqual(sum(w["cents"] for w in self.writeoffs()), 120)
        self.assertTrue(all(i["state"] == "settled" for i in self.items()))
        # Every bank arrival was recorded against its own reference.
        self.assertEqual(len(self.credits()), 6)
        self.audit_ok()

    def test_reprojection_replay_and_frozen_old_instruction_continue(self):
        self.build_ledger([("a", 20), ("b", 30), ("c", 50)], proof="p1")
        issued = self.batch(["a", "b", "c"], collection="dyn", mode="immediate", proof="p1")
        ref_a, ref_bc = self.ref_for("a"), self.ref_for("c")
        self.assertEqual(ref_a, "dyn#1")
        self.assertEqual(ref_bc, "dyn#2")

        # Per the issuable plan, at least one order is actually written off
        # before the ledger moves.
        first = self.receive("dyn-w-c", ref_bc, 50)
        self.assertEqual([row["order"] for row in first["settled"]], ["c"])
        self.assertEqual(first["remaining_cents"], 30)
        self.assertEqual({w["order_id"] for w in self.writeoffs()}, {"c"})

        # Legal source evolution under the same payer account: a new order and
        # a discount on one still-in-flight order (b: 30 -> net 20).
        self.add_order_tx("grow", base=1, order_id="d", amount=40)
        self.discount_tx("disc-b", base=2, order_id="b", unit_cents=30,
                         old_discount=0, new_discount=10)
        self.advance(through=3)
        re_proof = self.reverify("p2")
        self.assertEqual(re_proof["decision"], "reconciled")
        self.assertEqual(re_proof["revision"], 3)

        # Close and reopen the database.
        self.reopen()

        # Replaying the old arrival cannot move the write-off set.
        replay = self.receive("dyn-w-c", ref_bc, 50)
        self.assertTrue(replay["duplicate"])
        # Routing the same arrival number at another reference is refused and
        # causes no duplicate satisfaction.
        self.receive("dyn-w-c", ref_a, 50, status="rejected")
        self.assertEqual({w["order_id"] for w in self.writeoffs()}, {"c"})
        self.assertEqual(self.item("c")["state"], "settled")
        # The old instruction keeps the frozen 30 amount for b even though the
        # re-projected net ledger now values b at 20.
        self.assertEqual((self.item("b")["state"], self.item("b")["amount_cents"]),
                         ("open", 30))
        self.assertEqual((self.item("a")["state"], self.item("a")["amount_cents"]),
                         ("open", 20))

        # New arrivals finish the remaining orders under the OLD instruction.
        settle_a = self.receive("dyn-w-a", ref_a, 20)
        self.assertEqual([row["order"] for row in settle_a["settled"]], ["a"])
        settle_b = self.receive("dyn-w-b", ref_bc, 30)
        self.assertEqual([row["order"] for row in settle_b["settled"]], ["b"])
        b_writeoff = next(w for w in self.writeoffs() if w["order_id"] == "b")
        self.assertEqual(b_writeoff["cents"], 30)
        self.assertEqual(sum(w["cents"] for w in self.writeoffs()), 100)
        self.assertTrue(all(self.item(o)["state"] == "settled" for o in ("a", "b", "c")))

        # The newly assessed ledger must not re-issue orders already bound to
        # issued references ...
        self.batch(["a", "b", "c", "d"], collection="again", mode="immediate",
                   proof="p2", status="rejected")
        self.assertEqual(len(self.items()), 3)  # only the original three links

        # ... while the genuinely new order d is issued at its new net amount.
        new_d = self.batch(["d"], collection="newd", mode="immediate", proof="p2")
        self.assertEqual(new_d["reference_count"], 1)
        d_ref = new_d["references"][0]["collection"]
        self.assertEqual(self.item("d")["amount_cents"], 40)
        self.assertEqual(len(self.items()), 4)
        settled_d = self.receive("dyn-w-d", d_ref, 40)
        self.assertEqual([row["order"] for row in settled_d["settled"]], ["d"])

        # Fee records: dyn batch 2 refs + newd 1 ref = 3 issued references.
        self.assertEqual(sum(c["fee_cents"] for c in self.collections()), 9)
        self.audit_ok()

    def test_discount_moves_optimal_immediate_count_from_one_to_two(self):
        self.build_ledger([("x", 20), ("y", 30), ("z", 60)], proof="p1")

        before = self.plan(["x", "y", "z"], "immediate", proof="p1")
        self.assertEqual(before["minimum_references"], 1)
        self.assertEqual(before["references"][0]["orders"], ["x", "y", "z"])
        self.assertEqual(before["references"][0]["cents"], 110)
        self.assertTrue(remittance.is_unambiguous([20, 30, 60]))
        # Planning is a quote only: no reference rows are persisted.
        self.assertEqual(self.collections(), [])

        # Discount the 60 order by 10 -> net 50, then re-project and re-verify.
        self.discount_tx("disc-z", base=1, order_id="z", unit_cents=60,
                          old_discount=0, new_discount=10)
        self.advance(through=2)
        self.assertEqual(self.reverify("p2")["decision"], "reconciled")

        after = self.plan(["x", "y", "z"], "immediate", proof="p2")
        self.assertEqual(after["minimum_references"], 2)
        self.assertFalse(remittance.is_unambiguous([20, 30, 50]))

        # Issuing under the new assessment freezes z at the discounted 50.
        issued = self.batch(["x", "y", "z"], collection="shift",
                            mode="immediate", proof="p2")
        self.assertEqual(issued["reference_count"], 2)
        self.assertEqual(issued["fee_cents"], 6)
        self.assertEqual(self.item("z")["amount_cents"], 50)
        self.assertEqual(sum(ref["cents"] for ref in issued["references"]), 100)

        results = self.settle_each_order(issued, "shift-w")
        self.assertEqual(len(results), 3)
        self.assertEqual(sorted((w["order_id"], w["cents"]) for w in self.writeoffs()),
                         [("x", 20), ("y", 30), ("z", 50)])
        self.audit_ok()

    def test_legacy_single_30_reference_survives_two_installments(self):
        self.build_ledger([("L", 30)], proof="p1")

        # The original entry still creates an old-format one-order reference.
        form = self.cmd("remittance.issue", collection="legacy30", branch=self.branch,
                        proof="p1", order="L")
        self.assertEqual(form, {"collection": "legacy30", "order": "L", "payer": "payer",
                                "currency": "USD", "cents": 30, "fee_cents": 3})
        header = self.sql_one("SELECT * FROM collections WHERE id=?", ("legacy30",))
        self.assertEqual((header["order_id"], header["mode"], header["issued_cents"],
                          header["paid_cents"], header["fee_cents"], header["escrow_cents"]),
                         ("L", "single", 30, 0, 3, 0))
        self.assertEqual(self.item("L")["amount_cents"], 30)

        # First installment of 20: partially paid, order not yet written off.
        first = self.receive("leg-w1", "legacy30", 20)
        self.assertEqual(first["remaining_cents"], 10)
        self.assertEqual(first["settled"], [])
        self.assertEqual(self.item("L")["state"], "open")
        self.assertEqual(self.writeoffs(), [])
        self.assertEqual(self.sql_one(
            "SELECT paid_cents FROM collections WHERE id=?", ("legacy30",))["paid_cents"], 20)

        # Reopen with the old reference and continue the installment schedule.
        self.reopen()
        self.assertTrue(self.receive("leg-w1", "legacy30", 20)["duplicate"])

        second = self.receive("leg-w2", "legacy30", 10)
        self.assertEqual(second["remaining_cents"], 0)
        self.assertEqual([row["order"] for row in second["settled"]], ["L"])
        self.assertEqual(self.item("L")["state"], "settled")
        writeoffs = self.writeoffs()
        self.assertEqual(len(writeoffs), 1)
        self.assertEqual((writeoffs[0]["order_id"], writeoffs[0]["cents"],
                          writeoffs[0]["credit"]), ("L", 30, "leg-w2"))
        self.assertEqual([(c["id"], c["cents"]) for c in self.credits()],
                         [("leg-w1", 20), ("leg-w2", 10)])

        # The legacy inspection shape (collections/bank_credits) is intact.
        inspected = self.desk.inspect("remittance")
        self.assertEqual({row["id"] for row in inspected["collections"]}, {"legacy30"})
        self.assertEqual({row["id"] for row in inspected["bank_credits"]},
                         {"leg-w1", "leg-w2"})
        self.audit_ok()

    def test_issue_entry_accepts_batch_arguments_and_caps_group_size(self):
        self.build_ledger([("p", 10), ("q", 20)], proof="p1")
        # The existing remittance.issue entry dispatches batch-style arguments
        # with mode aliases and derives the packed reference id.
        result = self.cmd("remittance.issue", collection="alias-batch",
                         branch=self.branch, proof="p1", orders=["p", "q"],
                         mode="instant")
        self.assertEqual(result["reference_count"], 1)
        ref = result["references"][0]["collection"]
        self.assertEqual(ref, "alias-batch#1")
        settled = self.receive("alias-wp", ref, 10)
        self.assertEqual([row["order"] for row in settled["settled"]], ["p"])
        settled = self.receive("alias-wq", ref, 20)
        self.assertEqual([row["order"] for row in settled["settled"]], ["q"])
        self.audit_ok()

        # Nine orders exceed the eight-order batch limit.
        self.build_ledger([(f"n{i}", 10) for i in range(9)], proof="proof-nine",
                          source="merchant9", branch="ledger9")
        self.batch([f"n{i}" for i in range(9)], collection="too-many",
                   mode="immediate", proof="proof-nine", status="rejected")
        # Duplicate order identifiers inside one batch are rejected too.
        self.batch(["n0", "n0"], collection="dup-order", mode="immediate",
                   proof="proof-nine", status="rejected")
        self.audit_ok()


if __name__ == "__main__":
    unittest.main()
