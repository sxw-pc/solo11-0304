"""Source-side transaction captures and immutable commit identities."""
import json
from .store import digest, encode, integer, keys, one, require, rows, token

NAME = "outbox"
TABLE_FIELDS = {"accounts": ("region",), "orders": ("account", "currency", "state"),
                "lines": ("order", "quantity", "unit_cents", "discount_cents")}
SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY, head INTEGER NOT NULL, basis TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS captures(
    source TEXT NOT NULL REFERENCES sources(id), tx TEXT NOT NULL, base INTEGER NOT NULL,
    expected INTEGER NOT NULL, status TEXT NOT NULL, PRIMARY KEY(source,tx));
CREATE TABLE IF NOT EXISTS fragments(
    source TEXT NOT NULL, tx TEXT NOT NULL, ordinal INTEGER NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(source,tx,ordinal), FOREIGN KEY(source,tx) REFERENCES captures(source,tx));
CREATE TABLE IF NOT EXISTS source_image(
    source TEXT NOT NULL REFERENCES sources(id), bucket TEXT NOT NULL, identity TEXT NOT NULL,
    body TEXT NOT NULL, last_tx TEXT NOT NULL, PRIMARY KEY(source,bucket,identity));
CREATE TABLE IF NOT EXISTS commits(
    source TEXT NOT NULL, revision INTEGER NOT NULL, tx TEXT NOT NULL, parent TEXT NOT NULL,
    changes TEXT NOT NULL, fingerprint TEXT NOT NULL, PRIMARY KEY(source,revision), UNIQUE(source,tx),
    FOREIGN KEY(source,tx) REFERENCES captures(source,tx));
"""


def source(db, identity):
    return one(db, "SELECT * FROM sources WHERE id=?", (identity,))


def genesis(identity):
    return digest(["outbox-source", identity])


def open_source(db, args):
    keys(args, ("source",))
    name = token(args["source"])
    require(not db.execute("SELECT 1 FROM sources WHERE id=?", (name,)).fetchone(), "source identity already exists")
    basis = genesis(name)
    db.execute("INSERT INTO sources VALUES (?,0,?)", (name, basis))
    return {"source": name, "revision": 0, "basis": basis}


def begin(db, args):
    keys(args, ("source", "tx", "base", "expected"))
    name, tx = token(args["source"]), token(args["tx"])
    current = source(db, name)
    base, count = integer(args["base"]), integer(args["expected"], 1)
    require(base == current["head"], "source head moved")
    require(count <= 1000, "transaction exceeds fragment limit")
    require(not db.execute("SELECT 1 FROM captures WHERE source=? AND tx=?", (name, tx)).fetchone(), "transaction identity already used")
    db.execute("INSERT INTO captures VALUES (?,?,?,?,'open')", (name, tx, base, count))
    return {"source": name, "tx": tx, "expected": count}


def validate(bucket, payload):
    if payload is None:
        return
    keys(payload, TABLE_FIELDS[bucket])
    if bucket == "accounts":
        token(payload["region"])
    elif bucket == "orders":
        token(payload["account"])
        require(payload["currency"] in ("CNY", "EUR", "USD"), "unsupported currency")
        require(payload["state"] in ("open", "posted", "void"), "unsupported order state")
    else:
        token(payload["order"])
        qty = integer(payload["quantity"], 1)
        unit = integer(payload["unit_cents"])
        require(qty <= 10**6 and unit <= 10**9, "line amount exceeds domain limit")
        require(integer(payload["discount_cents"]) <= qty * unit, "discount exceeds line gross")


def fragment(db, args):
    keys(args, ("source", "tx", "ordinal", "table", "key", "before", "after"))
    name, tx = token(args["source"]), token(args["tx"])
    capture = one(db, "SELECT * FROM captures WHERE source=? AND tx=?", (name, tx))
    require(capture["status"] == "open", "transaction is finalized")
    ordinal, bucket, identity = integer(args["ordinal"], 1), token(args["table"]), token(args["key"])
    require(ordinal <= capture["expected"] and bucket in TABLE_FIELDS, "fragment outside declared transaction")
    before, after = args["before"], args["after"]
    validate(bucket, before)
    validate(bucket, after)
    require(before != after, "no change in fragment")
    body = encode({"table": bucket, "key": identity, "before": before, "after": after})
    prior = db.execute("SELECT body FROM fragments WHERE source=? AND tx=? AND ordinal=?", (name, tx, ordinal)).fetchone()
    if prior:
        require(prior["body"] == body, "conflicting fragment at same ordinal")
        return {"tx": tx, "duplicate": ordinal}
    db.execute("INSERT INTO fragments VALUES (?,?,?,?)", (name, tx, ordinal, body))
    return {"tx": tx, "captured": ordinal}


def image(db, name):
    result = {bucket: {} for bucket in TABLE_FIELDS}
    for row in db.execute("SELECT * FROM source_image WHERE source=?", (name,)):
        result[row["bucket"]][row["identity"]] = json.loads(row["body"])
    return result


def evolve(tables, changes):
    for change in changes:
        bucket, identity = change["table"], change["key"]
        require(tables[bucket].get(identity) == change["before"], f"before-image mismatch: {bucket}/{identity}")
        if change["after"] is None:
            del tables[bucket][identity]
        else:
            tables[bucket][identity] = change["after"]
    return tables


def verify_references(tables):
    for identity, order in sorted(tables["orders"].items()):
        require(order["account"] in tables["accounts"], f"order {identity} references missing account")
    for identity, line in sorted(tables["lines"].items()):
        require(line["order"] in tables["orders"], f"line {identity} references missing order")


def commit_fingerprint(name, revision, tx, parent, changes):
    return digest([name, revision, tx, parent, changes])


def commit(db, args):
    keys(args, ("source", "tx"))
    name, tx = token(args["source"]), token(args["tx"])
    current = source(db, name)
    capture = one(db, "SELECT * FROM captures WHERE source=? AND tx=?", (name, tx))
    require(capture["status"] == "open", "transaction is finalized")
    require(capture["base"] == current["head"], "source head moved")
    staged = rows(db, "SELECT ordinal,body FROM fragments WHERE source=? AND tx=? ORDER BY ordinal", (name, tx))
    require(len(staged) == capture["expected"], "transaction incomplete")
    changes = [json.loads(row["body"]) for row in staged]
    verify_references(evolve(image(db, name), changes))
    revision = current["head"] + 1
    fingerprint = commit_fingerprint(name, revision, tx, current["basis"], changes)
    for change in changes:
        ref = name, change["table"], change["key"]
        if change["after"] is None:
            db.execute("DELETE FROM source_image WHERE source=? AND bucket=? AND identity=?", ref)
        else:
            db.execute("""INSERT INTO source_image VALUES (?,?,?,?,?) ON CONFLICT(source,bucket,identity)
                       DO UPDATE SET body=excluded.body,last_tx=excluded.last_tx""", (*ref, encode(change["after"]), tx))
    db.execute("INSERT INTO commits VALUES (?,?,?,?,?,?)", (name, revision, tx, current["basis"], encode(changes), fingerprint))
    db.execute("UPDATE sources SET head=?,basis=? WHERE id=?", (revision, fingerprint, name))
    db.execute("UPDATE captures SET status='committed' WHERE source=? AND tx=?", (name, tx))
    return {"source": name, "tx": tx, "revision": revision, "fingerprint": fingerprint}


def reverse_tip(db, args):
    """Issue a compensating transaction and retain the superseded source revision."""
    keys(args, ("source", "tx", "expected_tip", "fingerprint"))
    name, identity = token(args["source"]), token(args["tx"])
    tip = integer(args["expected_tip"], 1)
    current = source(db, name)
    require(tip == current["head"] and current["basis"] == args["fingerprint"], "reversal target is not the source tip")
    row = one(db, "SELECT * FROM commits WHERE source=? AND revision=?", (name, tip))
    changes = json.loads(row["changes"])
    require(commit_fingerprint(name, tip, row["tx"], row["parent"], changes) == current["basis"], "reversal basis mismatch")
    begin(db, {"source": name, "tx": identity, "base": tip, "expected": len(changes)})
    for ordinal, change in enumerate(reversed(changes), 1):
        fragment(db, {"source": name, "tx": identity, "ordinal": ordinal, "table": change["table"],
                      "key": change["key"], "before": change["after"], "after": change["before"]})
    return {**commit(db, {"source": name, "tx": identity}), "reversed": row["tx"]}


def abort(db, args):
    keys(args, ("source", "tx"))
    name, tx = token(args["source"]), token(args["tx"])
    result = db.execute("UPDATE captures SET status='aborted' WHERE source=? AND tx=? AND status='open'", (name, tx))
    require(result.rowcount == 1, "transaction is not open")
    return {"tx": tx, "aborted": True}


def stream(db, name, start, end, basis):
    require(end <= source(db, name)["head"], "requested revision beyond source head")
    chain = rows(db, "SELECT * FROM commits WHERE source=? AND revision>? AND revision<=? ORDER BY revision", (name, start, end))
    require(len(chain) == end - start, "source revision gap")
    for commit_row in chain:
        changes = json.loads(commit_row["changes"])
        expected = commit_fingerprint(name, commit_row["revision"], commit_row["tx"], basis, changes)
        require(commit_row["parent"] == basis and commit_row["fingerprint"] == expected, "transaction identity chain mismatch")
        basis = expected
        yield commit_row["revision"], changes, basis


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY " + order)
            for table, order in (("sources", "id"), ("captures", "source,tx"), ("fragments", "source,tx,ordinal"),
                                 ("commits", "source,revision"), ("source_image", "source,bucket,identity"))}


COMMANDS = {"open": open_source, "begin": begin, "fragment": fragment, "commit": commit, "reverse-tip": reverse_tip, "abort": abort}
