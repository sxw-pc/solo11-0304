"""Release whole cartons against a reconciled source order line."""

import json

from . import handoff, packing, projection, quality
from .store import keys, require, rows, token

NAME = "dispatch"
SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatches (
    id TEXT PRIMARY KEY, carton TEXT NOT NULL UNIQUE REFERENCES packing_containers(id),
    source TEXT NOT NULL, order_id TEXT NOT NULL, line_id TEXT NOT NULL,
    quantity INTEGER NOT NULL, branch TEXT NOT NULL, proof TEXT NOT NULL, basis TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS dispatch_line ON dispatches(source, line_id);
"""


def ship(db, args):
    keys(args, ("dispatch", "carton", "branch", "proof", "line"))
    identity, carton, line_id = token(args["dispatch"]), token(args["carton"]), token(args["line"])
    order_db = projection.branch(db, token(args["branch"]))
    proof = handoff.proof_for(db, token(args["proof"]), order_db)
    require(order_db["version"] == "net-v2", "dispatch requires the net ledger")
    carton_row = packing.ready(db, carton)
    image = json.loads(order_db["image"])
    line = image["lines"].get(line_id)
    require(line and image["orders"][line["order"]]["state"] == "posted", "line is not on a posted order")
    quality.gate(db, carton_row)
    shipped = db.execute("SELECT COALESCE(SUM(quantity),0) FROM dispatches WHERE source=? AND line_id=?",
                         (order_db["source"], line_id)).fetchone()[0]
    count = carton_row["quantity"]
    require(shipped + count <= line["quantity"], "carton exceeds unshipped order quantity")
    require(not db.execute("SELECT 1 FROM dispatches WHERE id=?", (identity,)).fetchone(), "dispatch already exists")
    db.execute("INSERT INTO dispatches VALUES (?,?,?,?,?,?,?,?,?)", (
        identity, carton, order_db["source"], line["order"], line_id, count, order_db["id"], proof["id"], order_db["basis"]))
    packing.consume(db, carton, count)
    return {"dispatch": identity, "carton": carton, "order": line["order"], "line": line_id, "quantity": count}


def inspect(db):
    return {"dispatches": rows(db, "SELECT * FROM dispatches ORDER BY id")}


COMMANDS = {"ship": ship}
