"""Independent source reconciliation and generation-fenced delivery handoff."""
from collections import Counter
import json
from . import outbox, projection
from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "handoff"
SCHEMA = """
CREATE TABLE IF NOT EXISTS proofs(
    id TEXT PRIMARY KEY, branch TEXT NOT NULL REFERENCES branches(id), epoch INTEGER NOT NULL,
    revision INTEGER NOT NULL, source_basis TEXT NOT NULL, projection_basis TEXT NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS subscribers(
    id TEXT PRIMARY KEY, branch TEXT NOT NULL REFERENCES branches(id), supports TEXT NOT NULL,
    cursor INTEGER NOT NULL, generation INTEGER NOT NULL, rebase INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS grants(
    id TEXT PRIMARY KEY, subscriber TEXT NOT NULL REFERENCES subscribers(id), kind TEXT NOT NULL,
    authority TEXT NOT NULL, expires INTEGER NOT NULL, used INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS switches(
    id TEXT PRIMARY KEY, subscriber TEXT NOT NULL REFERENCES subscribers(id),
    previous TEXT NOT NULL REFERENCES branches(id), target TEXT NOT NULL REFERENCES branches(id),
    proof TEXT NOT NULL REFERENCES proofs(id), grant_id TEXT NOT NULL REFERENCES grants(id),
    previous_cursor INTEGER NOT NULL, next_cursor INTEGER NOT NULL, generation INTEGER NOT NULL, action TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deliveries(
    subscriber TEXT NOT NULL REFERENCES subscribers(id), generation INTEGER NOT NULL, revision INTEGER NOT NULL,
    source_basis TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(subscriber,generation,revision));
"""
AUTHORITIES = {"preserve-cursor": "delivery_owner", "replace-view": "reconciliation_owner"}


def branch_basis(current):
    return digest([current[key] for key in ("id", "source", "epoch", "version", "revision", "basis", "image", "orders", "totals")])


def reference(db, current):
    """Rebuild the exact source prefix, then independently roll up rows in bulk."""
    tables = {table: {} for table in outbox.TABLE_FIELDS}
    basis = outbox.genesis(current["source"])
    for _, mutations, basis in outbox.stream(db, current["source"], 0, current["revision"], basis):
        outbox.evolve(tables, mutations)
    outbox.verify_references(tables)
    net = current["version"] == "net-v2"
    amounts = Counter()
    for line in tables["lines"].values():
        amounts[line["order"]] += line["quantity"] * line["unit_cents"] - (line["discount_cents"] if net else 0)
    accepted = {"posted"} if net else {"open", "posted"}
    orders, counts, totals = {}, Counter(), Counter()
    for identity, order in tables["orders"].items():
        if order["state"] in accepted:
            region = tables["accounts"][order["account"]]["region"]
            currency = order["currency"]
            amount = amounts[identity]
            orders[identity] = {"region": region, "currency": currency, "amount": amount}
            bucket = encode([region, currency])
            counts[bucket] += 1
            totals[bucket] += amount
    return basis, tables, orders, {bucket: {"orders": count, "amount": totals[bucket]} for bucket, count in counts.items()}


def verify(db, args):
    keys(args, ("proof", "branch"))
    identity = token(args["proof"])
    current = projection.branch(db, token(args["branch"]))
    require(not db.execute("SELECT 1 FROM proofs WHERE id=?", (identity,)).fetchone(), "proof already recorded")
    basis, tables, orders, totals = reference(db, current)
    mismatches = [label for label, actual, expected in (
        ("source-basis", current["basis"], basis), ("source-image", json.loads(current["image"]), tables),
        ("order-contributions", json.loads(current["orders"]), orders), ("region-currency-totals", json.loads(current["totals"]), totals),
    ) if actual != expected]
    result = {"proof": identity, "branch": current["id"], "revision": current["revision"], "epoch": current["epoch"],
              "decision": "reconciled" if not mismatches else "quarantined", "mismatches": mismatches,
              "observed_total_groups": len(totals)}
    db.execute("INSERT INTO proofs VALUES (?,?,?,?,?,?,?)", (identity, current["id"], current["epoch"], current["revision"],
               basis, branch_basis(current), encode(result)))
    return result


def proof_for(db, identity, current):
    proof = one(db, "SELECT * FROM proofs WHERE id=?", (identity,))
    require(proof["branch"] == current["id"] and proof["projection_basis"] == branch_basis(current), "proof is stale for branch")
    require(json.loads(proof["result"])["decision"] == "reconciled", "projection proof quarantined")
    return proof


def subscriber(db, identity):
    return one(db, "SELECT * FROM subscribers WHERE id=?", (identity,))


def subscribe(db, args):
    keys(args, ("subscriber", "branch", "proof", "supports", "allow_rebase"))
    identity = token(args["subscriber"])
    current = projection.branch(db, token(args["branch"]))
    proof_for(db, token(args["proof"]), current)
    require(isinstance(args["supports"], list) and type(args["allow_rebase"]) is bool, "invalid delivery contract")
    supported = sorted({projection.check_version(version) for version in args["supports"]})
    require(current["version"] in supported, "subscriber cannot read projection version")
    require(not db.execute("SELECT 1 FROM subscribers WHERE id=?", (identity,)).fetchone(), "subscriber already opened")
    db.execute("INSERT INTO subscribers VALUES (?,?,?,0,1,?)",
               (identity, current["id"], encode(supported), args["allow_rebase"]))
    return {"subscriber": identity, "branch": current["id"], "generation": 1}


def grant(db, args):
    keys(args, ("grant", "subscriber", "kind", "authority", "expires"))
    identity, member, kind, authority = (token(args[key]) for key in ("grant", "subscriber", "kind", "authority"))
    require(AUTHORITIES.get(kind) == authority, "authority cannot grant this handoff contract")
    reader = subscriber(db, member)
    require(kind != "replace-view" or reader["rebase"], "subscriber has not consented to replacement")
    require(not db.execute("SELECT 1 FROM grants WHERE id=?", (identity,)).fetchone(), "grant already exists")
    db.execute("INSERT INTO grants VALUES (?,?,?,?,?,0)", (identity, member, kind, authority, integer(args["expires"], 1)))
    return {"grant": identity, "kind": kind, "subscriber": member}


def deliver(db, args):
    keys(args, ("subscriber", "generation", "through", "proof"))
    identity = token(args["subscriber"])
    reader = subscriber(db, identity)
    require(integer(args["generation"], 1) == reader["generation"], "subscriber delivery generation stale")
    current = projection.branch(db, reader["branch"])
    proof_for(db, token(args["proof"]), current)
    end = integer(args["through"])
    require(end == current["revision"] and end >= reader["cursor"], "delivery must match current view at or beyond cursor")
    require(not db.execute("SELECT 1 FROM deliveries WHERE subscriber=? AND generation=? AND revision=?",
                           (identity, reader["generation"], end)).fetchone(), "view revision already delivered")
    document = {"version": current["version"], "totals": json.loads(current["totals"])}
    db.execute("INSERT INTO deliveries VALUES (?,?,?,?,?)", (identity, reader["generation"], end, current["basis"], encode(document)))
    db.execute("UPDATE subscribers SET cursor=? WHERE id=?", (end, identity))
    return {"subscriber": identity, "delivered": end, "generation": reader["generation"], **document}


def switch(db, args):
    keys(args, ("switch", "subscriber", "generation", "cursor", "target", "proof", "grant", "now"))
    identity, member, target_id, proof_id, grant_id = (token(args[key]) for key in ("switch", "subscriber", "target", "proof", "grant"))
    require(not db.execute("SELECT 1 FROM switches WHERE id=?", (identity,)).fetchone(), "handoff identity already applied")
    reader = subscriber(db, member)
    require(integer(args["generation"], 1) == reader["generation"] and integer(args["cursor"]) == reader["cursor"],
            "subscriber handoff fence changed")
    authorization = one(db, "SELECT * FROM grants WHERE id=?", (grant_id,))
    require(authorization["subscriber"] == member and not authorization["used"] and integer(args["now"]) < authorization["expires"],
            "handoff grant unavailable")
    previous, target = projection.branch(db, reader["branch"]), projection.branch(db, target_id)
    require(target_id != previous["id"] and target["source"] == previous["source"], "handoff target must share another branch's source")
    require(target["version"] in json.loads(reader["supports"]), "subscriber cannot read target version")
    proof_for(db, proof_id, target)
    if authorization["kind"] == "preserve-cursor":
        require(target["revision"] >= reader["cursor"], "target behind delivered cursor")
        next_cursor, action = reader["cursor"], "cursor_preserved"
    else:
        require(reader["rebase"], "subscriber has not consented to replacement")
        next_cursor, action = target["revision"], "replacement_required"
    generation = reader["generation"] + 1
    db.execute("UPDATE subscribers SET branch=?,cursor=?,generation=? WHERE id=?", (target_id, next_cursor, generation, member))
    db.execute("UPDATE grants SET used=1 WHERE id=?", (grant_id,))
    db.execute("INSERT INTO switches VALUES (?,?,?,?,?,?,?,?,?,?)",
               (identity, member, previous["id"], target_id, proof_id, grant_id, reader["cursor"], next_cursor, generation, action))
    return {"switch": identity, "subscriber": member, "branch": target_id, "cursor": next_cursor,
            "generation": generation, "decision": action}


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY " + order)
            for table, order in (("proofs", "id"), ("subscribers", "id"), ("grants", "id"),
                                 ("switches", "id"), ("deliveries", "subscriber,generation,revision"))}


COMMANDS = {"verify": verify, "subscribe": subscribe, "grant": grant, "deliver": deliver, "switch": switch}
