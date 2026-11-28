"""Issue bank collection references against reconciled order charges."""

import json

from . import handoff, projection
from .store import integer, keys, one, require, rows, token

NAME = "remittance"
ISSUE_FEE = 3
MAX_BANK_AMOUNT = 10**15
SCHEMA = """
CREATE TABLE IF NOT EXISTS collections (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, order_id TEXT NOT NULL,
    payer TEXT NOT NULL, currency TEXT NOT NULL, branch TEXT NOT NULL,
    proof TEXT NOT NULL, revision INTEGER NOT NULL, basis TEXT NOT NULL,
    issued_cents INTEGER NOT NULL, paid_cents INTEGER NOT NULL,
    fee_cents INTEGER NOT NULL, UNIQUE(source, order_id));
CREATE TABLE IF NOT EXISTS bank_credits (
    id TEXT PRIMARY KEY, collection TEXT NOT NULL REFERENCES collections(id),
    cents INTEGER NOT NULL, payer TEXT NOT NULL, currency TEXT NOT NULL);
"""


def issue(db, args):
    keys(args, ("collection", "branch", "proof", "order"))
    identity = token(args["collection"])
    order = token(args["order"])
    current = projection.branch(db, token(args["branch"]))
    proof = handoff.proof_for(db, token(args["proof"]), current)
    require(current["version"] == "net-v2", "bank collection requires the net ledger")
    charge = json.loads(current["orders"]).get(order)
    require(charge and 0 < charge["amount"] <= MAX_BANK_AMOUNT, "order has no collectible balance")
    source_order = json.loads(current["image"])["orders"][order]
    require(not db.execute("SELECT 1 FROM collections WHERE id=?", (identity,)).fetchone(),
            "collection reference already issued")
    require(not db.execute("SELECT 1 FROM collections WHERE source=? AND order_id=?",
                           (current["source"], order)).fetchone(), "order already issued for collection")
    db.execute("INSERT INTO collections VALUES (?,?,?,?,?,?,?,?,?,?,0,?)", (
        identity, current["source"], order, source_order["account"], charge["currency"],
        current["id"], proof["id"], current["revision"], current["basis"], charge["amount"], ISSUE_FEE))
    return {"collection": identity, "order": order, "payer": source_order["account"],
            "currency": charge["currency"], "cents": charge["amount"], "fee_cents": ISSUE_FEE}


def receive(db, args):
    keys(args, ("credit", "collection", "payer", "currency", "cents"))
    credit, collection = token(args["credit"]), token(args["collection"])
    payer, currency, cents = token(args["payer"]), token(args["currency"]), integer(args["cents"], 1)
    prior = db.execute("SELECT * FROM bank_credits WHERE id=?", (credit,)).fetchone()
    if prior:
        require((prior["collection"], prior["payer"], prior["currency"], prior["cents"]) ==
                (collection, payer, currency, cents), "bank credit identity conflicts")
        return {"credit": credit, "collection": collection, "duplicate": True}
    row = one(db, "SELECT * FROM collections WHERE id=?", (collection,))
    require((payer, currency) == (row["payer"], row["currency"]), "bank credit has the wrong payer or currency")
    remaining = row["issued_cents"] - row["paid_cents"] - cents
    require(remaining >= 0, "credit exceeds open collection balance")
    db.execute("INSERT INTO bank_credits VALUES (?,?,?,?,?)", (credit, collection, cents, payer, currency))
    db.execute("UPDATE collections SET paid_cents=paid_cents+? WHERE id=?", (cents, collection))
    return {"credit": credit, "collection": collection, "applied_cents": cents, "remaining_cents": remaining}


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY id")
            for table in ("collections", "bank_credits")}


COMMANDS = {"issue": issue, "receive": receive}
