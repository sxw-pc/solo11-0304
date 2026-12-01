"""Atomic command receipts and deterministic SQLite replay."""
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


class Rejected(ValueError):
    """A business rejection that can be recorded and replayed."""


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def token(value):
    require(isinstance(value, str) and bool(value.strip()), "expected a nonempty identifier")
    return value


def integer(value, minimum=0):
    require(type(value) is int and minimum <= value <= 2**62, "integer out of range")
    return value


def keys(value, expected):
    require(isinstance(value, dict) and set(value) == set(expected), "unexpected object fields")
    return value


def one(db, sql, args=()):
    row = db.execute(sql, args).fetchone()
    require(row is not None, "unknown or unavailable record")
    return row


def rows(db, sql, args=()):
    return [dict(row) for row in db.execute(sql, args)]


def prepare_command(command):
    """Validate a command and derive its stable raw form and checksum."""
    keys(command, ("id", "op", "args"))
    identity = token(command["id"])
    token(command["op"])
    require(isinstance(command["args"], dict), "expected command arguments")
    return identity, encode(command), digest(command), command


class Desk:
    def __init__(self, path, modules):
        self.path = Path(path)
        self.handlers = {}
        self.views = {}
        with closing(self.connect()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, raw TEXT NOT NULL,
                checksum TEXT NOT NULL, outcome TEXT NOT NULL)""")
            for module in modules:
                db.executescript(module.SCHEMA)
                for name, handler in module.COMMANDS.items():
                    self.handlers[f"{module.NAME}.{name}"] = handler
                self.views[module.NAME] = module.inspect
        self.modules = modules

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def submit(self, command):
        identity, raw, checksum, command = self.prepare(command)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return self.apply_command(db, identity, raw, checksum, command)

    def prepare(self, command):
        """Validate a command and derive its stable raw form and checksum."""
        return prepare_command(command)

    def apply_command(self, db, identity, raw, checksum, command):
        """Apply one command on an already-open transaction.

        Sharing one connection lets callers wrap applications in SAVEPOINTs
        for rollback-based replay exploration.
        """
        prior = db.execute("SELECT raw, outcome FROM receipts WHERE id=?", (identity,)).fetchone()
        if prior:
            require(raw == prior["raw"], "command ID already bound to different input")
            return json.loads(prior["outcome"])
        db.execute("SAVEPOINT business")
        try:
            handler = self.handlers.get(command["op"])
            require(handler is not None, "unknown operation")
            result = handler(db, command["args"])
            outcome = {"status": "accepted", "result": result}
        except Rejected as exc:
            db.execute("ROLLBACK TO business")
            outcome = {"status": "rejected", "reason": str(exc)}
        db.execute("RELEASE business")
        db.execute("INSERT INTO receipts(id,raw,checksum,outcome) VALUES (?,?,?,?)",
                   (identity, raw, checksum, encode(outcome)))
        return outcome

    def inspect(self, subsystem):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN")
            return self.views[subsystem](db)

    def snapshot(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN")
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            return {row[0]: sorted(rows(db, f'SELECT * FROM "{row[0].replace(chr(34), chr(34)*2)}"'),
                                  key=encode) for row in tables}

    def audit(self):
        state = self.snapshot()
        receipts = sorted(state["receipts"], key=lambda row: row["seq"])
        with TemporaryDirectory() as temp:
            target = Path(temp) / "replay.sqlite"
            assert not target.exists()
            fresh = Desk(target, self.modules)
            for receipt in receipts:
                command = json.loads(receipt["raw"])
                require(digest(command) == receipt["checksum"], "input checksum mismatch")
                require(fresh.submit(command) == json.loads(receipt["outcome"]), "replay decision mismatch")
            require(fresh.snapshot() == state, "replay state mismatch")
        return {"verified": True, "decisions": len(receipts), "tables": len(state)}
