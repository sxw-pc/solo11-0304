"""Incremental multi-table folding and sealed checkpoint lineage."""
from collections import defaultdict
import json
from . import outbox
from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "projection"
SCHEMA = """
CREATE TABLE IF NOT EXISTS branches(
    id TEXT PRIMARY KEY, source TEXT NOT NULL REFERENCES sources(id), version TEXT NOT NULL,
    revision INTEGER NOT NULL, basis TEXT NOT NULL, epoch INTEGER NOT NULL,
    image TEXT NOT NULL, orders TEXT NOT NULL, totals TEXT NOT NULL,
    origin TEXT REFERENCES snapshots(id));
CREATE TABLE IF NOT EXISTS snapshots(
    id TEXT PRIMARY KEY, branch TEXT NOT NULL REFERENCES branches(id), source TEXT NOT NULL,
    version TEXT NOT NULL, revision INTEGER NOT NULL, basis TEXT NOT NULL,
    image TEXT NOT NULL, orders TEXT NOT NULL, totals TEXT NOT NULL, checksum TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fork_history(
    branch TEXT NOT NULL REFERENCES branches(id), epoch INTEGER NOT NULL,
    snapshot TEXT NOT NULL REFERENCES snapshots(id), prior INTEGER NOT NULL, operation TEXT NOT NULL,
    PRIMARY KEY(branch,epoch));
"""
VERSIONS = {"gross-v1", "net-v2"}


def branch(db, identity):
    return one(db, "SELECT * FROM branches WHERE id=?", (identity,))


def check_version(raw):
    version = token(raw)
    require(version in VERSIONS, "unknown projection version")
    return version


def open_branch(db, args):
    keys(args, ("branch", "source", "version"))
    identity, name = token(args["branch"]), token(args["source"])
    version = check_version(args["version"])
    outbox.source(db, name)
    require(not db.execute("SELECT 1 FROM branches WHERE id=?", (identity,)).fetchone(), "branch already exists")
    db.execute("INSERT INTO branches VALUES (?,?,?,0,?,1,?,'{}','{}',NULL)",
               (identity, name, version, outbox.genesis(name), encode({table: {} for table in outbox.TABLE_FIELDS})))
    return {"branch": identity, "version": version, "revision": 0}


def contribution(version, image, identity):
    order = image["orders"].get(identity)
    if order is None or order["state"] == "void" or (version == "net-v2" and order["state"] != "posted"):
        return None
    amount = 0
    for line in image["lines"].values():
        if line["order"] == identity:
            amount += line["quantity"] * line["unit_cents"]
            if version == "net-v2":
                amount -= line["discount_cents"]
    region = image["accounts"][order["account"]]["region"]
    return {"region": region, "currency": order["currency"], "amount": amount}


def affected(image, changes):
    accounts = {change["key"] for change in changes if change["table"] == "accounts"}
    orders = {change["key"] for change in changes if change["table"] == "orders"}
    orders.update(identity for identity, order in image["orders"].items() if order["account"] in accounts)
    for change in changes:
        if change["table"] == "lines":
            orders.update(payload["order"] for payload in (change["before"], change["after"]) if payload)
    return orders


def adjust(totals, contribution_row, delta):
    key = encode([contribution_row["region"], contribution_row["currency"]])
    total = totals.setdefault(key, {"orders": 0, "amount": 0})
    total["orders"] += delta
    total["amount"] += delta * contribution_row["amount"]
    if total["orders"] == 0:
        del totals[key]


def advance(db, args):
    keys(args, ("branch", "epoch", "through"))
    identity, end = token(args["branch"]), integer(args["through"])
    current = branch(db, identity)
    require(integer(args["epoch"], 1) == current["epoch"], "branch generation stale")
    require(end > current["revision"], "advance requires a higher source revision")
    image, orders, totals = (json.loads(current[key]) for key in ("image", "orders", "totals"))
    basis = current["basis"]
    touched = set()
    for _, changes, basis in outbox.stream(db, current["source"], current["revision"], end, basis):
        impacted = affected(image, changes)
        outbox.evolve(image, changes)
        impacted.update(affected(image, changes))
        for order in sorted(impacted):
            prior = orders.pop(order, None)
            if prior is not None:
                adjust(totals, prior, -1)
            next_row = contribution(current["version"], image, order)
            if next_row is not None:
                orders[order] = next_row
                adjust(totals, next_row, 1)
        touched.update(impacted)
    db.execute("UPDATE branches SET revision=?,basis=?,image=?,orders=?,totals=? WHERE id=?",
               (end, basis, encode(image), encode(orders), encode(totals), identity))
    return {"branch": identity, "materialized": end, "basis": basis, "affected_orders": sorted(touched), "totals": totals}


def checksum(snapshot_row):
    return digest([snapshot_row[key] for key in ("id", "branch", "source", "version", "revision",
                                                  "basis", "image", "orders", "totals")])


def seal(db, args):
    keys(args, ("branch", "epoch", "snapshot"))
    current = branch(db, token(args["branch"]))
    identity = token(args["snapshot"])
    require(integer(args["epoch"], 1) == current["epoch"], "branch generation stale")
    require(not db.execute("SELECT 1 FROM snapshots WHERE id=?", (identity,)).fetchone(), "snapshot already exists")
    frozen = {**dict(current), "id": identity, "branch": current["id"]}
    seal_hash = checksum(frozen)
    db.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?)", (identity, current["id"], current["source"], current["version"],
               current["revision"], current["basis"], current["image"], current["orders"], current["totals"], seal_hash))
    return {"snapshot": identity, "revision": current["revision"], "checksum": seal_hash}


def sealed(db, identity):
    snapshot_row = one(db, "SELECT * FROM snapshots WHERE id=?", (identity,))
    require(snapshot_row["checksum"] == checksum(snapshot_row), "snapshot checksum mismatch")
    return snapshot_row


def fork(db, args):
    keys(args, ("snapshot", "branch", "version"))
    frozen = sealed(db, token(args["snapshot"]))
    identity, version = token(args["branch"]), check_version(args["version"])
    require(not db.execute("SELECT 1 FROM branches WHERE id=?", (identity,)).fetchone(), "branch already exists")
    if version == frozen["version"]:
        orders, totals = json.loads(frozen["orders"]), json.loads(frozen["totals"])
    else:
        image = json.loads(frozen["image"])
        orders, totals = {}, {}
        for order in image["orders"]:
            if row := contribution(version, image, order):
                orders[order] = row
                adjust(totals, row, 1)
    db.execute("INSERT INTO branches VALUES (?,?,?,?,?,1,?,?,?,?)", (identity, frozen["source"], version,
               frozen["revision"], frozen["basis"], frozen["image"], encode(orders), encode(totals), frozen["id"]))
    db.execute("INSERT INTO fork_history VALUES (?,1,?,?,'fork')", (identity, frozen["id"], frozen["revision"]))
    return {"fork": identity, "version": version, "resume_revision": frozen["revision"], "totals": totals}


def rewind(db, args):
    keys(args, ("branch", "epoch", "snapshot"))
    current = branch(db, token(args["branch"]))
    frozen = sealed(db, token(args["snapshot"]))
    require(integer(args["epoch"], 1) == current["epoch"], "branch generation stale")
    require(frozen["source"] == current["source"] and frozen["version"] == current["version"] and
            frozen["revision"] < current["revision"], "snapshot incompatible with rewind")
    require(not db.execute("SELECT 1 FROM subscribers WHERE branch=?", (current["id"],)).fetchone(),
            "move subscribers away before rewinding")
    epoch = current["epoch"] + 1
    db.execute("UPDATE branches SET revision=?,basis=?,image=?,orders=?,totals=?,epoch=? WHERE id=?",
               (frozen["revision"], frozen["basis"], frozen["image"], frozen["orders"], frozen["totals"], epoch, current["id"]))
    db.execute("INSERT INTO fork_history VALUES (?,?,?,?,'rewind')", (current["id"], epoch, frozen["id"], current["revision"]))
    return {"rewound": current["id"], "revision": frozen["revision"], "epoch": epoch}


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY " + order)
            for table, order in (("branches", "id"), ("snapshots", "id"), ("fork_history", "branch,epoch"))}


COMMANDS = {"open": open_branch, "advance": advance, "seal": seal, "fork": fork, "rewind": rewind}
