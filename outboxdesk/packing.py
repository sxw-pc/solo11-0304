"""Track counted lots and sealed cartons through local packing runs."""

from .store import encode, integer, keys, one, require, rows, token

NAME = "packing"
SCHEMA = """
CREATE TABLE IF NOT EXISTS packing_runs (
    id TEXT PRIMARY KEY, sku TEXT NOT NULL, inputs TEXT NOT NULL, outputs TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS packing_containers (
    id TEXT PRIMARY KEY, sku TEXT NOT NULL, kind TEXT NOT NULL,
    quantity INTEGER NOT NULL, available INTEGER NOT NULL,
    packed_by TEXT REFERENCES packing_runs(id));
"""


def container(db, identity):
    return one(db, "SELECT * FROM packing_containers WHERE id=?", (identity,))


def unused(db, identity):
    require(not db.execute("SELECT 1 FROM packing_containers WHERE id=?", (identity,)).fetchone(),
            "container identity already used")


def receive(db, args):
    keys(args, ("lot", "sku", "quantity"))
    identity, sku = token(args["lot"]), token(args["sku"])
    count = integer(args["quantity"], 1)
    require(count <= 1000, "lot quantity exceeds limit")
    unused(db, identity)
    db.execute("INSERT INTO packing_containers VALUES (?,?,'lot',?,?,NULL)", (identity, sku, count, count))
    return {"lot": identity, "sku": sku, "quantity": count}


def quantities(values):
    require(isinstance(values, dict) and 1 <= len(values) <= 8, "provide one to eight counted containers")
    result = {token(identity): integer(count, 1) for identity, count in values.items()}
    require(sum(result.values()) <= 1000, "packing run quantity exceeds limit")
    return result


def ready(db, identity):
    row = container(db, identity)
    require(row["kind"] == "carton" and row["available"] == row["quantity"], "carton is unavailable")
    return row


def consume(db, identity, count):
    db.execute("UPDATE packing_containers SET available=available-? WHERE id=?", (count, identity))


def pack(db, args):
    keys(args, ("run", "sku", "inputs", "outputs"))
    run, sku = token(args["run"]), token(args["sku"])
    inputs, outputs = quantities(args["inputs"]), quantities(args["outputs"])
    require(sum(inputs.values()) == sum(outputs.values()), "packing must conserve quantity")
    require(not db.execute("SELECT 1 FROM packing_runs WHERE id=?", (run,)).fetchone(), "packing run already exists")
    for identity, count in inputs.items():
        row = container(db, identity)
        require(row["sku"] == sku and row["available"] >= count, "packing input unavailable for sku and count")
        require(row["kind"] == "lot" or row["quantity"] == count, "repacking opens a whole carton")
    for identity in outputs:
        unused(db, identity)
    db.execute("INSERT INTO packing_runs VALUES (?,?,?,?)", (run, sku, encode(inputs), encode(outputs)))
    for identity, count in inputs.items():
        consume(db, identity, count)
    db.executemany("INSERT INTO packing_containers VALUES (?,?,'carton',?,?,?)",
                   [(identity, sku, count, count, run) for identity, count in sorted(outputs.items())])
    return {"run": run, "sku": sku, "packed": outputs}


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY id")
            for table in ("packing_containers", "packing_runs")}


COMMANDS = {"receive": receive, "pack": pack}
