"""Local acceptance tests for the independent audience disclosure entry.

The scenario uses four regions A, B, C, D with USD receivables at one verified
source cut (revision 1)::

    A = 10000, B = 20000, C = 30000, D = 40000 (cents)

Three local acceptances are exercised end to end:

1. Cumulative pair-sum inference.  The first public report carries A+B=30000 and
   B+C=50000; requesting A+C=40000 stacks a third independent equation and the
   three sums uniquely fix A, B and C.  Without cut-bound region-detail approval
   the third slice is blocked; independent business-reviewer / data-owner grants
   (each scoped to one audience and one precise proof cut) produce the verifiable
   real A+C output.  Another audience cannot borrow those rights.

2. Correction across a rebuilt proof.  After both artifacts are issued, A's unique
   order is legally corrected (A: 10000 -> 12000), the projection advances and a
   new proof is verified, and the database is reopened.  A new report explicitly
   citing the comparable unchanged B+C fact is judged against the already published
   exact facts: cuts stay distinct (corrected A@rev2 is never merged with A@rev1)
   while prior facts are pooled instead of being isolated by proof ID.  The corrected
   A singleton becomes inferable, so the report is blocked without a fresh grant
   at the new cut; a fresh cut-bound approval makes the corrected output verifiable.

3. Immutable history.  The two issued artifacts read back from their original drafts
   and verify against their original proofs.  Rewind is fenced by the attached
   internal delivery subscriber and duplicate resend is rejected; a rewind /
   re-advance / re-verify cycle on a branch without that subscriber still cannot
   erase the artifacts.  ``Desk.audit`` replays the internal handoff delivery and
   the two disclosure publication products.
"""
import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from outboxdesk.cli import MODULES
from outboxdesk.store import Desk, encode
from outboxdesk.disclosure import solve_system


REGIONS = ("A", "B", "C", "D")
CURRENCY = "USD"
AMOUNTS_R1 = {"A": 10000, "B": 20000, "C": 30000, "D": 40000}
AMOUNTS_R2 = {"A": 12000, "B": 20000, "C": 30000, "D": 40000}

AB = [{"key": "ab", "regions": ["A", "B"]}]
BC = [{"key": "bc", "regions": ["B", "C"]}]
AC = [{"key": "ac", "regions": ["A", "C"]}]
PAIR_SLICES = AB + BC + AC


class DisclosureAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "disclosure.sqlite"
        self.desk = Desk(self.path, MODULES)

    # -- command helpers -----------------------------------------------------

    def submit(self, receipt_id, op, **args):
        return self.desk.submit({"id": receipt_id, "op": op, "args": args})

    def ok(self, receipt_id, op, **args):
        outcome = self.submit(receipt_id, op, **args)
        self.assertEqual(outcome["status"], "accepted", outcome)
        return outcome["result"]

    def rejected(self, receipt_id, op, *fragments, **args):
        outcome = self.submit(receipt_id, op, **args)
        self.assertEqual(outcome["status"], "rejected", outcome)
        for fragment in fragments:
            self.assertIn(fragment, outcome["reason"], outcome)
        return outcome["reason"]

    def reopen(self):
        """Simulate a process restart: reopen the durable SQLite database."""
        self.desk = Desk(self.path, MODULES)

    def bucket(self, region, currency=CURRENCY):
        return encode([region, currency])

    # -- shared world construction -------------------------------------------

    def seed_world(self, internal_delivery=True):
        """Seed A-D USD rows at source revision 1 and a reconciled proof-r1."""
        self.ok("source-open", "outbox.open", source="bills")
        self.ok("seed-begin", "outbox.begin", source="bills", tx="seed", base=0, expected=12)
        ordinal = 0
        for region in REGIONS:  # four accounts, one per region
            ordinal += 1
            self.ok(f"seed-account-{region}", "outbox.fragment", source="bills", tx="seed",
                    ordinal=ordinal, table="accounts", key=f"acc-{region}",
                    before=None, after={"region": region})
        for region in REGIONS:  # one USD order per region
            ordinal += 1
            self.ok(f"seed-order-{region}", "outbox.fragment", source="bills", tx="seed",
                    ordinal=ordinal, table="orders", key=f"ord-{region}", before=None,
                    after={"account": f"acc-{region}", "currency": CURRENCY, "state": "open"})
        for region in REGIONS:  # one line per order with the region's exact amount
            ordinal += 1
            self.ok(f"seed-line-{region}", "outbox.fragment", source="bills", tx="seed",
                    ordinal=ordinal, table="lines", key=f"ln-{region}", before=None,
                    after={"order": f"ord-{region}", "quantity": 1,
                           "unit_cents": AMOUNTS_R1[region], "discount_cents": 0})
        self.assertEqual(ordinal, 12)
        committed = self.ok("seed-commit", "outbox.commit", source="bills", tx="seed")
        self.assertEqual(committed["revision"], 1)

        self.ok("ledger-open", "projection.open", branch="ledger", source="bills",
                version="gross-v1")
        advanced = self.ok("ledger-advance-r1", "projection.advance", branch="ledger",
                           epoch=1, through=1)
        for region in REGIONS:
            self.assertEqual(advanced["totals"][self.bucket(region)]["amount"],
                             AMOUNTS_R1[region])
        self.ok("snap-r1-seal", "projection.seal", branch="ledger", epoch=1,
                snapshot="snap-r1")
        proof = self.ok("proof-r1-verify", "handoff.verify", proof="proof-r1", branch="ledger")
        self.assertEqual(proof["decision"], "reconciled")
        self.assertEqual(proof["observed_total_groups"], 4)

        if internal_delivery:
            # The existing internal accounting channel still delivers the complete
            # exact region/currency total set on the same reconciled proof.
            self.ok("internal-subscribe", "handoff.subscribe", subscriber="internal-finance",
                    branch="ledger", proof="proof-r1", supports=["gross-v1"], allow_rebase=False)
            delivery = self.ok("internal-delivery-cmd", "handoff.deliver",
                               subscriber="internal-finance", generation=1, through=1,
                               proof="proof-r1")
            for region in REGIONS:
                self.assertEqual(delivery["totals"][self.bucket(region)]["amount"],
                                 AMOUNTS_R1[region])

        self.ok("aud-public-open", "disclosure.audience", audience="aud-public")
        return proof

    def correct_a(self):
        """Legally correct A's unique order line; advance and re-verify at rev 2."""
        old_line = {"order": "ord-A", "quantity": 1, "unit_cents": AMOUNTS_R1["A"],
                    "discount_cents": 0}
        new_line = {**old_line, "unit_cents": AMOUNTS_R2["A"]}
        self.ok("fix-a-begin", "outbox.begin", source="bills", tx="fix-a", base=1, expected=1)
        self.ok("fix-a-fragment", "outbox.fragment", source="bills", tx="fix-a", ordinal=1,
                table="lines", key="ln-A", before=old_line, after=new_line)
        committed = self.ok("fix-a-commit", "outbox.commit", source="bills", tx="fix-a")
        self.assertEqual(committed["revision"], 2)
        advanced = self.ok("ledger-advance-r2", "projection.advance", branch="ledger",
                            epoch=1, through=2)
        self.assertEqual(advanced["totals"][self.bucket("A")]["amount"], AMOUNTS_R2["A"])
        for region in ("B", "C", "D"):
            self.assertEqual(advanced["totals"][self.bucket(region)]["amount"],
                             AMOUNTS_R1[region])
        proof = self.ok("proof-r2-verify", "handoff.verify", proof="proof-r2", branch="ledger")
        self.assertEqual(proof["decision"], "reconciled")
        return proof

    def publish_initial_artifacts(self):
        """Acceptance-1 core: pub-1 (AB+BC), blocked AC, independent grants, pub-ac."""
        pub1 = self.ok("pub-1-cmd", "disclosure.publish", publication="pub-1",
                       audience="aud-public", proof="proof-r1", currency=CURRENCY, now=3,
                       slices=AB + BC)
        self.assertEqual({s["key"]: s["amount"] for s in pub1["slices"]},
                         {"ab": 30000, "bc": 50000})
        self.assertTrue(self.ok("pub-1-verify", "disclosure.verify",
                                publication="pub-1")["verified"])

        plan_ac = self.ok("plan-ac-before-grant", "disclosure.analyze", publication="plan-ac",
                          audience="aud-public", proof="proof-r1", currency=CURRENCY, now=3,
                          slices=AC)
        self.assertFalse(plan_ac["safe"])
        self.assertEqual(set(plan_ac["unauthorized"]), {"A@rev1", "B@rev1", "C@rev1"})
        self.assertEqual(plan_ac["minimal_suppression"], ["ac"])

        self.rejected("pub-ac-blocked-cmd", "disclosure.publish", "A@rev1", "B@rev1", "C@rev1",
                      "uniquely determine", publication="pub-ac-blocked",
                      audience="aud-public", proof="proof-r1", currency=CURRENCY, now=3,
                      slices=AC)
        self.assertEqual([p["id"] for p in self.desk.inspect("disclosure")["publications"]],
                         ["pub-1"])

        # The two independent approvers grant region detail at the precise r1 cut.
        self.rejected("grant-bad-authority", "disclosure.grant",
                      "authority cannot approve region details", grant="grant-forged",
                      audience="aud-public", proof="proof-r1", authority="delivery_owner",
                      regions=["A"], expires=10)
        biz = self.ok("grant-biz-cmd", "disclosure.grant", grant="grant-biz",
                      audience="aud-public", proof="proof-r1",
                      authority="business_reviewer", regions=["A", "B"], expires=10)
        self.assertEqual(biz["authority_label"], "业务审定方")
        data = self.ok("grant-data-cmd", "disclosure.grant", grant="grant-data",
                       audience="aud-public", proof="proof-r1",
                       authority="data_owner", regions=["C"], expires=10)
        self.assertEqual(data["authority_label"], "数据负责人")

        plan_ac_ok = self.ok("plan-ac-after-grant", "disclosure.analyze",
                             publication="plan-ac-ok", audience="aud-public",
                             proof="proof-r1", currency=CURRENCY, now=3, slices=AC)
        self.assertTrue(plan_ac_ok["safe"], plan_ac_ok)
        self.assertTrue(all(d["authorized"] for d in plan_ac_ok["determined"]))

        pub_ac = self.ok("pub-ac-cmd", "disclosure.publish", publication="pub-ac",
                         audience="aud-public", proof="proof-r1", currency=CURRENCY, now=3,
                         slices=AC)
        self.assertEqual(pub_ac["slices"][0]["amount"], 40000)
        self.assertTrue(self.ok("pub-ac-verify", "disclosure.verify",
                                publication="pub-ac")["verified"])
        return pub1, pub_ac

    def cross_cut_request(self):
        return [
            {"key": "bc2", "regions": ["B", "C"]},
            {"key": "ab2", "regions": ["A", "B"]},
        ], [{"slice": "bc2", "prior_fact": "pub-1.bc"}]

    # -- acceptance 1 + 2 + 3 in one durable scenario ------------------------

    def test_three_local_acceptances(self):
        self.seed_world()
        self.publish_initial_artifacts()

        # Another audience holds no rights and cannot borrow aud-public's grants.
        self.ok("aud-peer-open", "disclosure.audience", audience="aud-peer")
        self.rejected("peer-triple-blocked", "disclosure.publish",
                      "A@rev1", "B@rev1", "C@rev1",
                      publication="pub-peer-triple", audience="aud-peer", proof="proof-r1",
                      currency=CURRENCY, now=3, slices=PAIR_SLICES)
        peer_plan = self.ok("peer-plan-after-grants", "disclosure.analyze",
                            publication="plan-peer", audience="aud-peer", proof="proof-r1",
                            currency=CURRENCY, now=3, slices=PAIR_SLICES)
        self.assertFalse(peer_plan["safe"])
        self.assertTrue(all(not d["authorized"] for d in peer_plan["determined"]))

        # The original aggregate receipt stays readable and verifiable.
        read_pub1 = self.ok("read-pub-1", "disclosure.read", publication="pub-1")
        self.assertEqual([(s["key"], s["amount"]) for s in read_pub1["slices"]],
                         [("ab", 30000), ("bc", 50000)])
        self.assertTrue(self.ok("reverify-pub-1", "disclosure.verify",
                                publication="pub-1")["verified"])

        # ---- Acceptance 2: correct A, rebuild proof, reopen library ----------
        self.correct_a()
        self.reopen()

        # Established artifacts are still the original drafts at their original cut.
        read_pub1_after = self.ok("reopen-read-pub1", "disclosure.read", publication="pub-1")
        self.assertEqual(read_pub1_after["cut"]["revision"], 1)
        self.assertEqual([s["amount"] for s in read_pub1_after["slices"]], [30000, 50000])
        self.assertEqual(
            self.ok("reopen-read-pubac", "disclosure.read", publication="pub-ac")["slices"][0]["amount"],
            40000)
        self.assertTrue(self.ok("reopen-verify-pub1", "disclosure.verify",
                                publication="pub-1")["verified"])
        self.assertTrue(self.ok("reopen-verify-pubac", "disclosure.verify",
                                publication="pub-ac")["verified"])

        slices, references = self.cross_cut_request()
        cross = self.ok("plan-cross-cut", "disclosure.analyze", publication="plan-cross",
                        audience="aud-public", proof="proof-r2", currency=CURRENCY, now=3,
                        slices=slices, references=references)
        self.assertFalse(cross["safe"], cross)
        entries = {(d["region"], d["cut_revision"]): d for d in cross["determined"]}

        # The three r1 sums still fix the original A/B/C, authorized at r1.
        self.assertEqual(entries[("A", 1)]["amount"], 10000)
        self.assertTrue(entries[("A", 1)]["authorized"])
        self.assertEqual(entries[("B", 1)]["amount"], 20000)
        self.assertEqual(entries[("C", 1)]["amount"], 30000)

        # The corrected A is a SEPARATE cut variable carrying the corrected value.
        self.assertIn(("A", 2), entries)
        self.assertEqual(entries[("A", 2)]["amount"], 12000)
        self.assertFalse(entries[("A", 2)]["authorized"])
        # Unchanged B/C at the new cut are linked through the cited same-fact.
        self.assertEqual(entries[("B", 2)]["amount"], 20000)
        self.assertEqual(entries[("C", 2)]["amount"], 30000)
        self.assertFalse(entries[("B", 2)]["authorized"])
        self.assertFalse(entries[("C", 2)]["authorized"])
        self.assertIn("A@rev2", cross["unauthorized"])

        linked = {(item["region"], item["to_revision"]): item
                  for item in cross["continuity"] if item.get("verified")}
        self.assertEqual(set(linked), {("B", 2), ("C", 2)})
        self.assertEqual({key: value["amount"] for key, value in linked.items()},
                         {("B", 2): 20000, ("C", 2): 30000})
        self.assertTrue(all(item["via"].startswith("same-fact:pub-1.bc")
                            for item in linked.values()))

        # The full new report cannot be published: it would leak corrected A@rev2.
        self.rejected("pub-new-blocked-cmd", "disclosure.publish", "A@rev2",
                       publication="pub-new-blocked", audience="aud-public", proof="proof-r2",
                       currency=CURRENCY, now=3, slices=slices, references=references)
        self.assertEqual([p["id"] for p in self.desk.inspect("disclosure")["publications"]],
                         ["pub-1", "pub-ac"])

        # ---- Acceptance 3: history cannot be cleared by rewind/resend -------
        self.rejected("rewind-with-subscriber", "projection.rewind",
                      "move subscribers away before rewinding",
                      branch="ledger", epoch=1, snapshot="snap-r1")
        self.rejected("resend-pub1-same-id", "disclosure.publish",
                      "publication already recorded",
                      publication="pub-1", audience="aud-public", proof="proof-r1",
                      currency=CURRENCY, now=3,
                      slices=[{"key": "ab", "regions": ["A", "B"]},
                              {"key": "bc", "regions": ["B", "C"]}])

        publications = self.desk.inspect("disclosure")["publications"]
        self.assertEqual([p["id"] for p in publications], ["pub-1", "pub-ac"])
        facts = self.desk.inspect("disclosure")["published_facts"]
        self.assertEqual(sorted((f["id"], f["amount"]) for f in facts),
                         [("pub-1.ab", 30000), ("pub-1.bc", 50000), ("pub-ac.ac", 40000)])
        self.assertEqual(
            self.ok("final-read-pub1", "disclosure.read", publication="pub-1")["slices"][1]["amount"],
            50000)

        # The internal original delivery remains the complete exact total set.
        deliveries = self.desk.inspect("handoff")["deliveries"]
        self.assertEqual(len(deliveries), 1)
        delivery_body = json.loads(deliveries[0]["body"])
        for region, amount in AMOUNTS_R1.items():
            self.assertEqual(delivery_body["totals"][self.bucket(region)]["amount"], amount)

        # Full deterministic replay: internal delivery + two disclosure artifacts.
        audit = self.desk.audit()
        self.assertTrue(audit["verified"], audit)
        with closing(self.desk.connect()) as db:
            for receipt_id in ("internal-delivery-cmd", "pub-1-cmd", "pub-ac-cmd"):
                row = db.execute("SELECT outcome FROM receipts WHERE id=?", (receipt_id,)).fetchone()
                self.assertIsNotNone(row, receipt_id)
                outcome = json.loads(row["outcome"])
                self.assertEqual(outcome["status"], "accepted", (receipt_id, outcome))

    # -- acceptance 2 positive path: a fresh cut-bound approval unlocks it ----

    def test_corrected_cut_requires_fresh_approval_and_publishes_real_value(self):
        self.seed_world()
        self.publish_initial_artifacts()
        self.correct_a()
        self.reopen()

        slices, references = self.cross_cut_request()
        # r1 grants are bound to proof-r1 and must not authorize the r2 cut.
        self.rejected("pub-corrected-before-r2-grant", "disclosure.publish", "A@rev2",
                      publication="pub-corrected", audience="aud-public", proof="proof-r2",
                      currency=CURRENCY, now=3, slices=slices, references=references)

        self.ok("grant-r2-biz", "disclosure.grant", grant="grant-r2-biz",
                audience="aud-public", proof="proof-r2", authority="business_reviewer",
                regions=["A", "B", "C"], expires=10)
        published = self.ok("pub-corrected-cmd", "disclosure.publish",
                            publication="pub-corrected", audience="aud-public", proof="proof-r2",
                            currency=CURRENCY, now=3, slices=slices, references=references)
        self.assertEqual({s["key"]: s["amount"] for s in published["slices"]},
                         {"bc2": 50000, "ab2": 32000})
        verified = self.ok("pub-corrected-verify", "disclosure.verify",
                           publication="pub-corrected")
        self.assertTrue(verified["verified"], verified)
        body = self.ok("pub-corrected-read", "disclosure.read", publication="pub-corrected")
        self.assertEqual(body["cut"]["revision"], 2)
        self.assertEqual({s["key"]: s["amount"] for s in body["slices"]},
                         {"bc2": 50000, "ab2": 32000})
        # The corrected A value is independently reproducible from proof-r2.
        with closing(self.desk.connect()) as db:
            from outboxdesk.disclosure import cut_view
            proof, _branch, amounts = cut_view(db, "proof-r2")
            self.assertEqual(amounts[("A", CURRENCY)], AMOUNTS_R2["A"])
            self.assertEqual(proof["revision"], 2)
        self.assertTrue(self.desk.audit()["verified"])

    # -- acceptance 3 variant: rewind/reverify on a free branch cannot erase ----

    def test_rewind_reverify_cannot_clear_disclosure_history(self):
        self.seed_world(internal_delivery=False)
        self.ok("pub-1-cmd", "disclosure.publish", publication="pub-1",
                audience="aud-public", proof="proof-r1", currency=CURRENCY, now=3,
                slices=AB + BC)
        self.ok("grant-r1-all", "disclosure.grant", grant="grant-r1-all",
                audience="aud-public", proof="proof-r1", authority="data_owner",
                regions=["A", "B", "C"], expires=10)
        self.ok("pub-ac-cmd", "disclosure.publish", publication="pub-ac",
                audience="aud-public", proof="proof-r1", currency=CURRENCY, now=3,
                slices=AC)

        self.correct_a()
        rewound = self.ok("rewind-to-r1", "projection.rewind", branch="ledger", epoch=1,
                          snapshot="snap-r1")
        self.assertEqual((rewound["epoch"], rewound["revision"]), (2, 1))
        self.ok("advance-epoch2", "projection.advance", branch="ledger", epoch=2, through=2)
        self.ok("proof-r2b-verify", "handoff.verify", proof="proof-r2b", branch="ledger")
        self.reopen()

        # Both original artifacts survive the rewind / re-advance / re-verify cycle
        # and still verify against their original proof-r1 cut.
        self.assertTrue(self.ok("history-verify-pub1", "disclosure.verify",
                                 publication="pub-1")["verified"])
        self.assertTrue(self.ok("history-verify-pubac", "disclosure.verify",
                                 publication="pub-ac")["verified"])
        self.assertEqual([p["id"] for p in self.desk.inspect("disclosure")["publications"]],
                         ["pub-1", "pub-ac"])
        self.rejected("history-resend-duplicate", "disclosure.publish",
                      "publication already recorded",
                      publication="pub-1", audience="aud-public", proof="proof-r1",
                      currency=CURRENCY, now=3,
                      slices=[{"key": "ab", "regions": ["A", "B"]},
                              {"key": "bc", "regions": ["B", "C"]}])
        self.assertTrue(self.desk.audit()["verified"])

    # -- algebra unit checks ---------------------------------------------------

    def test_linear_solver_fixes_pair_sum_system_and_keeps_cuts_distinct(self):
        a1, b1, c1 = ("A", "b1"), ("B", "b1"), ("C", "b1")
        equations = [
            ({a1: 1, b1: 1}, 30000),   # A+B
            ({b1: 1, c1: 1}, 50000),   # B+C
            ({a1: 1, c1: 1}, 40000),   # A+C
        ]
        rank, fixed = solve_system(
            equations, sorted({symbol for coeffs, _rhs in equations for symbol in coeffs}))
        self.assertEqual(rank, 3)
        self.assertEqual(fixed, {a1: 10000, b1: 20000, c1: 30000})

        # Two cuts share region labels but are distinct symbols; a verified link is
        # the only thing that may equate them, and a changed A stays separate.
        a2, b2, c2 = ("A", "b2"), ("B", "b2"), ("C", "b2")
        cross = [
            ({a1: 1, b1: 1}, 30000),
            ({b1: 1, c1: 1}, 50000),
            ({a1: 1, c1: 1}, 40000),
            ({b2: 1, c2: 1}, 50000),
            ({a2: 1, b2: 1}, 32000),
            ({b2: 1, b1: -1}, 0),
            ({c2: 1, c1: -1}, 0),
        ]
        symbols = sorted({symbol for coeffs, _rhs in cross for symbol in coeffs})
        rank, fixed = solve_system(cross, symbols)
        self.assertEqual(rank, 6)
        self.assertEqual(fixed[a1], 10000)
        self.assertEqual(fixed[a2], 12000)
        self.assertEqual(fixed[b2], 20000)
        self.assertEqual(fixed[c2], 30000)

    def test_expired_detail_grant_does_not_authorize_even_at_same_cut(self):
        self.seed_world()
        self.ok("pub-1-cmd", "disclosure.publish", publication="pub-1",
                audience="aud-public", proof="proof-r1", currency=CURRENCY, now=3,
                slices=AB + BC)
        self.ok("grant-short-lived", "disclosure.grant", grant="grant-short",
                audience="aud-public", proof="proof-r1", authority="data_owner",
                regions=["A", "B", "C"], expires=10)
        # Within the validity window the stacked AC system is authorized.
        fresh = self.ok("plan-fresh", "disclosure.analyze", publication="plan-fresh",
                        audience="aud-public", proof="proof-r1", currency=CURRENCY, now=9,
                        slices=AC)
        self.assertTrue(fresh["safe"], fresh)
        # Past the expiry fence the same facts are no longer authorized.
        expired = self.ok("plan-expired", "disclosure.analyze", publication="plan-expired",
                          audience="aud-public", proof="proof-r1", currency=CURRENCY, now=10,
                          slices=AC)
        self.assertFalse(expired["safe"])
        self.assertEqual(set(expired["unauthorized"]), {"A@rev1", "B@rev1", "C@rev1"})
        self.rejected("pub-ac-after-expiry", "disclosure.publish", "A@rev1",
                      publication="pub-ac-expired", audience="aud-public", proof="proof-r1",
                      currency=CURRENCY, now=10, slices=AC)
        self.assertTrue(self.desk.audit()["verified"])

    def test_scope_rejects_more_than_four_regions_and_foreign_currency(self):
        self.seed_world()
        self.rejected("scope-five-regions", "disclosure.publish", "at most four regions",
                      publication="pub-wide", audience="aud-public", proof="proof-r1",
                      currency="USD", now=3,
                      slices=[{"key": "all5", "regions": ["A", "B", "C", "D", "E"]}])
        self.rejected("scope-bad-currency", "disclosure.publish", "unsupported disclosure currency",
                      publication="pub-eur", audience="aud-public", proof="proof-r1",
                      currency="JPY", now=3, slices=AC)
        self.rejected("scope-unknown-audience", "disclosure.publish", "unknown audience",
                      publication="pub-x", audience="aud-ghost", proof="proof-r1",
                      currency="USD", now=3, slices=AC)


if __name__ == "__main__":
    unittest.main()
