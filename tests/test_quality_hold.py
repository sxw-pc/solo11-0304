"""Quality hold and box-by-box review release for the sealed carton ledger.

The scenario replays the acceptance script from the quality-stop notice:

* a suspect lot ``R`` (2 pieces) and a normal lot ``G`` feed the same seals;
* the two signed routes are exercised on separate databases:
  - the quality owner's whole-line stop order detains every carton reachable
    from R, even after evidence proves Y clean, until the order is lifted;
  - the quality owner's box-by-box review authorization releases only cartons
    for which every compatible allocation puts zero held-lot pieces inside;
* a contradictory scan is rejected and the established evidence and an
  already-completed review dispatch survive;
* the order line is expanded through a real source transaction, the net branch
  is advanced and re-proved, and the SQLite file is reopened before the final
  outbound decisions;
* every database passes the independent receipt replay and table comparison
  performed by ``Desk.audit``.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from outboxdesk.cli import MODULES
from outboxdesk.store import Desk

AUTHORITY_REASON = "authority cannot sign a quality directive"
CONTRADICTION_REASON = "scan contradicts the sealed chain and valid evidence"

LINE_STOP_X = "quality line-stop order stop-all holds carton X"
LINE_STOP_Y = "quality line-stop order stop-all holds carton Y"
EVENT_HOLD_Y = "quality event evt-R holds carton Y pending a signed release directive"
REVIEW_X = ("quality review cannot release X: compatible allocations allow up to "
            "2 held-lot pieces")
REVIEW_Y_EARLY = ("quality review cannot release Y: compatible allocations allow up to "
                 "2 held-lot pieces")
REVIEW_U = ("quality review cannot release U: compatible allocations allow up to "
            "2 held-lot pieces")
ORDER_FULL = "carton exceeds unshipped order quantity"
CARTON_UNAVAILABLE = "carton is unavailable"
PROOF_STALE = "proof is stale for branch"


class QualityHoldTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "quality-hold.sqlite"
        self.desk = Desk(self.path, MODULES)
        self.seq = 0
        self.line = None

    # -- command helpers -------------------------------------------------
    def call(self, op, reason=None, **args):
        self.seq += 1
        outcome = self.desk.submit(dict(id=f"case-{self.seq}", op=op, args=args))
        if reason is not None:
            self.assertEqual(outcome, {"status": "rejected", "reason": reason}, outcome)
        else:
            self.assertEqual(outcome["status"], "accepted", outcome)
            return outcome["result"]

    def seed_reconciled_order(self, quantity=4, proof="proof-1"):
        """Create the 4-piece posted order line and a current net-v2 proof."""
        self.call("outbox.open", source="shop")
        self.call("outbox.begin", source="shop", tx="orders", base=0, expected=3)
        self.line = {"order": "order", "quantity": quantity, "unit_cents": 100,
                     "discount_cents": 0}
        self.call("outbox.fragment", source="shop", tx="orders", ordinal=1,
                  table="accounts", key="buyer", before=None,
                  after={"region": "east"})
        self.call("outbox.fragment", source="shop", tx="orders", ordinal=2,
                  table="orders", key="order", before=None,
                  after={"account": "buyer", "currency": "USD", "state": "posted"})
        self.call("outbox.fragment", source="shop", tx="orders", ordinal=3,
                  table="lines", key="line", before=None, after=self.line)
        self.call("outbox.commit", source="shop", tx="orders")
        self.call("projection.open", branch="net", source="shop", version="net-v2")
        self.call("projection.advance", branch="net", epoch=1, through=1)
        self.call("handoff.verify", branch="net", proof=proof)

    def seed_seal_chain(self):
        """R2 + G6 -> X4/Y4; G2 -> Z2 (four packing runs total in the script)."""
        self.call("packing.receive", lot="R", sku="widget", quantity=2)
        self.call("packing.receive", lot="G", sku="widget", quantity=8)
        self.call("packing.pack", run="mix-xy", sku="widget",
                  inputs={"R": 2, "G": 6}, outputs={"X": 4, "Y": 4})
        self.call("packing.pack", run="seal-z", sku="widget",
                  inputs={"G": 2}, outputs={"Z": 2})

    def open_event(self, event="evt-R", lot="R"):
        return self.call("quality.open", event=event, lot=lot)

    def issue_stop(self, order="stop-all", authority="quality_owner", reason=None,
                   event="evt-R"):
        return self.call("quality.stop", reason, order=order, event=event,
                         authority=authority)

    def lift_stop(self, order="stop-all", authority="quality_owner", reason=None):
        return self.call("quality.lift", reason, order=order, authority=authority)

    def grant_review(self, grant="review-1", authority="quality_owner", reason=None,
                     event="evt-R"):
        return self.call("quality.review", reason, grant=grant, event=event,
                         authority=authority)

    def scan(self, container, count, scan_id=None, reason=None, event="evt-R"):
        return self.call("quality.scan", reason,
                         scan=scan_id or f"scan-{container.lower()}-{count}",
                         event=event, container=container, count=count)

    def verdict(self, carton, event="evt-R"):
        return self.call("quality.verdict", event=event, carton=carton)

    def ship(self, carton, dispatch=None, proof="proof-1", reason=None,
             line="line", branch="net"):
        return self.call("dispatch.ship", reason,
                         dispatch=dispatch or f"ship-{carton.lower()}",
                         carton=carton, branch=branch, proof=proof, line=line)

    def quality_rows(self, table):
        return self.desk.inspect("quality")[table]

    def dispatch_rows(self):
        return self.desk.inspect("dispatch")["dispatches"]

    # -- route one: signed whole-line stop order -------------------------
    def test_line_stop_route_detains_traceable_boxes_until_lifted(self):
        self.seed_reconciled_order()
        self.seed_seal_chain()
        self.open_event()

        # Only the quality owner may sign a stop order; the forged order is
        # rejected and leaves no directive behind.
        self.issue_stop(order="stop-forged", authority="clerk",
                        reason=AUTHORITY_REASON)
        self.assertEqual([o["id"] for o in self.quality_rows("quality_orders")], [])

        self.assertEqual(
            self.issue_stop()["state"], "active")

        # Exact evidence pins all two R pieces inside X; Y is therefore provably
        # clean, but the active line-stop order still detains both mixed boxes.
        self.assertEqual(self.scan("X", 2, scan_id="scan-x")["count"], 2)
        self.ship("X", dispatch="ship-x-stop", reason=LINE_STOP_X)
        self.ship("Y", dispatch="ship-y-stop", reason=LINE_STOP_Y)

        # Z descends only from the normal G lot and is not reachable from R, so
        # the stop order has no jurisdiction over it and the real outbound
        # proceeds against the reconciled order line (2 of 4 pieces).
        shipped_z = self.ship("Z", dispatch="ship-z")
        self.assertEqual((shipped_z["carton"], shipped_z["quantity"]), ("Z", 2))

        # Lifting also requires the signing authority.
        self.lift_stop(authority="owner", reason=AUTHORITY_REASON)
        lifted = self.lift_stop()
        self.assertEqual(lifted["state"], "lifted")
        orders = {o["id"]: o for o in self.quality_rows("quality_orders")}
        self.assertEqual(orders["stop-all"]["state"], "lifted")

        # With the stop gone but no review authorization yet, the open event
        # still holds Y; the engine nevertheless records the zero-R verdict.
        verdict_y = self.verdict("Y")
        self.assertEqual((verdict_y["reachable"], verdict_y["release"],
                          verdict_y["line_stop"], verdict_y["review"],
                          verdict_y["max_bad"]),
                         (True, False, None, False, 0))
        self.ship("Y", dispatch="ship-y-after-lift", reason=EVENT_HOLD_Y)

        # Granting the box-review authority now makes the evidence verdict
        # actionable; Y is quality-releasable but the order line only has two
        # pieces left after Z, so real outbound is still quantity-limited.
        self.grant_review()
        self.assertTrue(self.verdict("Y")["release"])
        self.ship("Y", dispatch="ship-y-review", reason=ORDER_FULL)

        self.assertTrue(self.desk.audit()["verified"])

    # -- route two: box-by-box review with the full continuous scenario ---
    def test_review_route_continuous_scenario_with_reopen_and_audit(self):
        self.seed_reconciled_order(quantity=4, proof="proof-1")
        self.seed_seal_chain()
        self.open_event()

        # The review release power likewise needs the quality owner signature.
        self.grant_review(grant="review-forged", authority="officer",
                          reason=AUTHORITY_REASON)
        self.assertEqual([o["id"] for o in self.quality_rows("quality_orders")], [])
        self.assertEqual(self.grant_review()["kind"], "box-review")

        # Before any scan, the two R pieces can sit in X or Y in any split;
        # neither mixed box is provably zero and both review shipments fail.
        self.assertEqual(self.verdict("X")["max_bad"], 2)
        self.assertEqual(self.verdict("Y")["max_bad"], 2)
        self.ship("X", dispatch="ship-x-early", reason=REVIEW_X)
        self.ship("Y", dispatch="ship-y-early", reason=REVIEW_Y_EARLY)

        # Scan: X was sealed with exactly 2 R pieces.  Conservation across the
        # single mixed run forces Y to hold zero R pieces.
        self.scan("X", 2, scan_id="scan-x")
        self.assertEqual(self.verdict("X")["max_bad"], 2)
        verdict_y = self.verdict("Y")
        self.assertEqual((verdict_y["max_bad"], verdict_y["release"]), (0, True))

        # The review-authorized database performs the real Y outbound: the full
        # 4-piece carton against the current net-v2 proof and posted line.
        y_ship = self.ship("Y", dispatch="ship-y")
        self.assertEqual(y_ship, {"dispatch": "ship-y", "carton": "Y",
                                  "order": "order", "line": "line", "quantity": 4})
        y_record = next(row for row in self.dispatch_rows() if row["id"] == "ship-y")
        self.assertEqual((y_record["carton"], y_record["quantity"],
                          y_record["line_id"]), ("Y", 4, "line"))
        # The consumed carton identity cannot be shipped again.
        self.ship("Y", dispatch="ship-y-again", reason=CARTON_UNAVAILABLE)

        # Repack the opened X whole into U2 and V2.  The X scan is evidence on
        # the original physical identity; it is NOT an exact count for either
        # new box: U_R + V_R = 2 with an unconstrained split.
        self.call("packing.pack", run="repack-x", sku="widget",
                  inputs={"X": 4}, outputs={"U": 2, "V": 2})
        self.assertEqual(self.verdict("U")["max_bad"], 2)
        self.assertEqual(self.verdict("V")["max_bad"], 2)

        # Scans keep binding to the original identity even after X is opened:
        # a confirming scan is accepted, a contradictory one is rejected and
        # the established X=2 evidence is retained.
        self.scan("X", 2, scan_id="scan-x-recheck")
        self.scan("X", 1, scan_id="scan-x-conflict", reason=CONTRADICTION_REASON)
        x_scans = [row for row in self.quality_rows("quality_scans")
                   if row["container"] == "X"]
        self.assertEqual([(row["id"], row["count"]) for row in x_scans],
                         [("scan-x", 2), ("scan-x-recheck", 2)])

        # U is scanned with exactly 2 R; the inherited conservation then
        # forces V (which received the other half of X's four pieces) to zero.
        self.scan("U", 2, scan_id="scan-u")
        self.assertEqual(self.verdict("U")["release"], False)
        verdict_v = self.verdict("V")
        self.assertEqual((verdict_v["max_bad"], verdict_v["release"]), (0, True))

        # Internally merge the proven-clean V with the independently clean Z
        # into W2 and T2.  Re-judged from the actual new contents (no copied
        # safety label), both new cartons are provably zero; U stays detained.
        self.call("packing.pack", run="merge-vz", sku="widget",
                  inputs={"V": 2, "Z": 2}, outputs={"W": 2, "T": 2})
        self.assertEqual(self.verdict("W")["max_bad"], 0)
        self.assertTrue(self.verdict("W")["release"])
        self.assertEqual(self.verdict("T")["max_bad"], 0)
        self.assertTrue(self.verdict("T")["release"])
        self.assertEqual(self.verdict("U")["max_bad"], 2)

        # Claim W holds one R piece: incompatible with the whole chain (the
        # merge inputs are both forced to zero).  The scan is refused, no W
        # evidence is stored, and the earlier Y dispatch is untouched.
        self.scan("W", 1, scan_id="scan-w-bad", reason=CONTRADICTION_REASON)
        self.assertFalse(any(row["container"] == "W"
                             for row in self.quality_rows("quality_scans")))
        self.assertTrue(self.verdict("W")["release"])
        y_after = next(row for row in self.dispatch_rows() if row["id"] == "ship-y")
        self.assertEqual((y_after["carton"], y_after["quantity"]), ("Y", 4))

        # W now passes quality review, but the 4-piece order line is already
        # fully shipped by Y: the real outbound must honor the remaining net
        # quantity rather than the quality verdict alone.
        self.ship("W", dispatch="ship-w-early", reason=ORDER_FULL)

        # Grow the posted line 4 -> 6 through a genuine source transaction
        # (before-image matches the committed line), then advance the net branch
        # and re-run independent reconciliation with a fresh proof.
        self.call("outbox.begin", source="shop", tx="expand-line", base=1, expected=1)
        expanded = {**self.line, "quantity": 6}
        self.call("outbox.fragment", source="shop", tx="expand-line", ordinal=1,
                  table="lines", key="line", before=self.line, after=expanded)
        self.assertEqual(self.call("outbox.commit", source="shop", tx="expand-line")["revision"], 2)
        self.call("projection.advance", branch="net", epoch=1, through=2)
        self.assertEqual(self.call("handoff.verify", branch="net", proof="proof-2")["decision"],
                         "reconciled")
        # The old proof is now stale and cannot drive a real shipment.
        self.ship("W", dispatch="ship-w-stale", proof="proof-1", reason=PROOF_STALE)

        # Close and reopen the SQLite database; all quality evidence, directives
        # and the original Y outbound order must survive exactly.
        self.desk = Desk(self.path, MODULES)
        y_reopened = next(row for row in self.dispatch_rows() if row["id"] == "ship-y")
        self.assertEqual((y_reopened["id"], y_reopened["carton"],
                          y_reopened["quantity"]), ("ship-y", "Y", 4))
        self.assertEqual(self.verdict("W")["release"], True)
        self.assertEqual(self.verdict("T")["release"], True)

        # W (2 pieces) fits the two remaining pieces of the expanded line and
        # ships for real against the current proof.
        w_ship = self.ship("W", dispatch="ship-w", proof="proof-2")
        self.assertEqual((w_ship["carton"], w_ship["quantity"]), ("W", 2))

        # The line is now fully shipped (Y 4 + W 2 = 6); T is quality-clean but
        # blocked by the order's remaining quantity.  U is still quality-held
        # and the quality gate fires before the quantity check.
        self.ship("T", dispatch="ship-t", proof="proof-2", reason=ORDER_FULL)
        self.ship("U", dispatch="ship-u", proof="proof-2", reason=REVIEW_U)

        shipped = {row["id"]: (row["carton"], row["quantity"])
                   for row in self.dispatch_rows()}
        self.assertEqual(shipped, {"ship-y": ("Y", 4), "ship-w": ("W", 2)})

        # Independent audit replays every receipt (including rejected scans and
        # rejected shipments) and compares the full table snapshot.
        audit = self.desk.audit()
        self.assertTrue(audit["verified"])
        self.assertGreaterEqual(audit["decisions"], self.seq)

    # -- packing-prefixed aliases address the same quality ledger --------
    def test_packing_aliases_share_quality_ledger(self):
        self.seed_reconciled_order()
        self.seed_seal_chain()
        self.call("quality.open", event="evt-R", lot="R")
        # The seal-book address ``packing.scan`` runs the same validator and
        # records against the same quality scan table.
        result = self.call("packing.scan", scan="alias-scan-x", event="evt-R",
                           container="X", count=2)
        self.assertEqual(result["consistent"], True)
        self.assertEqual([row["id"] for row in self.quality_rows("quality_scans")],
                         ["alias-scan-x"])
        self.call("packing.quality-review", grant="alias-review", event="evt-R",
                  authority="quality_owner")
        self.assertTrue(self.verdict("Y")["release"])
        self.assertTrue(self.desk.audit()["verified"])


if __name__ == "__main__":
    unittest.main()
