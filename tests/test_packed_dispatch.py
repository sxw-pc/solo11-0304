from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from outboxdesk.cli import MODULES
from outboxdesk.store import Desk


class PackedDispatchTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "desk.db"
        self.desk = Desk(self.path, MODULES)
        self.command = 0
        self.call("outbox.open", source="shop")
        self.call("outbox.begin", source="shop", tx="orders", base=0, expected=3)
        self.line = {"order": "order", "quantity": 4, "unit_cents": 100, "discount_cents": 0}
        for ordinal, (table, key, body) in enumerate([
            ("accounts", "buyer", {"region": "east"}),
            ("orders", "order", {"account": "buyer", "currency": "USD", "state": "posted"}),
            ("lines", "line", self.line),
        ], 1):
            self.call("outbox.fragment", source="shop", tx="orders", ordinal=ordinal,
                      table=table, key=key, before=None, after=body)
        self.call("outbox.commit", source="shop", tx="orders")
        self.call("projection.open", branch="net", source="shop", version="net-v2")
        self.call("projection.advance", branch="net", epoch=1, through=1)
        self.call("handoff.verify", branch="net", proof="first")

    def call(self, op, reason=None, **args):
        self.command += 1
        outcome = self.desk.submit({"id": f"command-{self.command}", "op": op, "args": args})
        if reason:
            self.assertEqual(outcome, {"status": "rejected", "reason": reason})
        else:
            self.assertEqual(outcome["status"], "accepted", outcome)
            return outcome["result"]

    def pack(self, run, inputs, outputs, reason=None):
        return self.call("packing.pack", reason, run=run, sku="widget", inputs=inputs, outputs=outputs)

    def ship(self, carton, proof="first", reason=None):
        return self.call("dispatch.ship", reason, dispatch=f"ship-{carton}", carton=carton,
                         branch="net", proof=proof, line="line")

    def test_repack_and_current_order_change_control_real_release(self):
        self.call("packing.receive", lot="r", sku="widget", quantity=2)
        self.call("packing.receive", lot="g", sku="widget", quantity=6)
        self.pack("one", {"r": 2, "g": 6}, {"x": 4, "y": 4})
        self.pack("broken", {"x": 3}, {"u": 3}, "repacking opens a whole carton")
        self.assertEqual(self.ship("y")["quantity"], 4)
        self.pack("bad", {"y": 4}, {"a": 4}, "packing input unavailable for sku and count")
        self.pack("two", {"x": 4}, {"u": 2, "v": 2})
        self.ship("x", reason="carton is unavailable")
        self.ship("v", reason="carton exceeds unshipped order quantity")
        self.call("outbox.begin", source="shop", tx="expand", base=1, expected=1)
        self.call("outbox.fragment", source="shop", tx="expand", ordinal=1,
                  table="lines", key="line", before=self.line, after={**self.line, "quantity": 6})
        self.call("outbox.commit", source="shop", tx="expand")
        self.call("projection.advance", branch="net", epoch=1, through=2)
        self.ship("v", reason="proof is stale for branch")
        self.call("handoff.verify", branch="net", proof="second")
        self.desk = Desk(self.path, MODULES)
        self.assertEqual(self.ship("v", "second")["quantity"], 2)
        self.ship("u", "second", "carton exceeds unshipped order quantity")
        self.assertEqual([row["carton"] for row in self.desk.inspect("dispatch")["dispatches"]], ["v", "y"])
        self.assertTrue(self.desk.audit()["verified"])
