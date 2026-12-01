"""Offline incident forensics over deterministic shadow replays.

The production database is never a source of forensic facts. A case keeps a
trusted public starting sequence and the few call fragments recovered after an
incident. Every candidate ordering is replayed from the same public start in a
disposable shadow database using the real handlers and stable receipts of
:mod:`outboxdesk.store`. Calls whose observed interval ends before another
starts cannot be swapped; overlapping calls may run in either order.

Two durable authorization records exist:

* a conditional drill order (``drill``) replays one chosen, actually replayable
  explanation in an isolated shadow database and runs a subscription recovery
  action. It never grants formal repair qualification;
* a formal repair decision (``repair``) is issued only when the recovery action
  produces the same successful subscriber under every compatible explanation.
"""
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from . import handoff, outbox, projection
from .store import Desk, Rejected, digest, encode, integer, keys, prepare_command, require, token

NAME = "incident"
SHADOW_MODULES = (outbox, projection, handoff)
MAX_OBSERVATIONS = 8

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
    key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS baseline(
    seq INTEGER PRIMARY KEY, id TEXT NOT NULL, raw TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS observations(
    obs_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, channel TEXT NOT NULL,
    started INTEGER NOT NULL, finished INTEGER NOT NULL,
    command TEXT NOT NULL, observed TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reports(
    report_no INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT NOT NULL,
    observation_count INTEGER NOT NULL, ordering_count INTEGER NOT NULL,
    compatible_count INTEGER NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS records(
    record_no INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
    report_no INTEGER NOT NULL REFERENCES reports(report_no),
    explanation_index INTEGER, decision TEXT NOT NULL, payload TEXT NOT NULL);
"""


def deep_contains(actual, expected):
    """Every observed field must match; unobserved fields are unconstrained."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return all(key in actual and deep_contains(actual[key], value) for key, value in expected.items())
    if isinstance(expected, list):
        return (isinstance(actual, list) and len(actual) == len(expected)
                and all(deep_contains(left, right) for left, right in zip(actual, expected)))
    return actual == expected


def deep_merge(base, extra):
    if isinstance(base, dict) and isinstance(extra, dict):
        merged = dict(base)
        for key, value in extra.items():
            merged[key] = deep_merge(merged[key], value) if key in merged else value
        return merged
    require(base == extra, "observed field conflicts with an earlier observation")
    return base


class IncidentDesk:
    """Persistent forensic case bookkeeping; shadow replays stay ephemeral."""

    def __init__(self, path):
        self.path = Path(path)
        with closing(self.connect()) as db:
            db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    # ------------------------------------------------------------------ case
    def open_case(self, args):
        keys(args, ("case", "baseline"))
        identity = token(args["case"])
        baseline = args["baseline"]
        require(isinstance(baseline, list) and baseline, "expected a nonempty baseline command array")
        prepared = [prepare_command(command) for command in baseline]
        # The trusted public start must itself execute deterministically.
        with TemporaryDirectory() as temp:
            shadow = Desk(Path(temp) / "baseline.sqlite", SHADOW_MODULES)
            outcomes = [shadow.submit(command) for command in baseline]
        with closing(self.connect()) as db:
            require(not db.execute("SELECT 1 FROM meta WHERE key='case'").fetchone(),
                    "forensic case already opened")
            db.execute("INSERT INTO meta VALUES ('case',?)", (identity,))
            db.execute("INSERT INTO meta VALUES ('baseline_digest',?)", (digest(baseline),))
            db.executemany("INSERT INTO baseline(seq,id,raw) VALUES (?,?,?)",
                           [(index, item[0], item[1]) for index, item in enumerate(prepared, 1)])
        return {"case": identity, "baseline_commands": len(baseline),
                "baseline_accepted": sum(1 for item in outcomes if item["status"] == "accepted"),
                "baseline_digest": digest(baseline)}

    def _case_open(self, db):
        row = db.execute("SELECT value FROM meta WHERE key='case'").fetchone()
        require(row is not None, "open a forensic case first")
        return row["value"]

    def _baseline(self, db):
        return [json.loads(row["raw"]) for row in db.execute("SELECT raw FROM baseline ORDER BY seq")]

    # ------------------------------------------------------------- observation
    def observe(self, args):
        keys(args, ("observation", "channel", "started", "finished", "command", "observed"))
        identity = token(args["observation"])
        channel = token(args["channel"])
        started, finished = integer(args["started"]), integer(args["finished"])
        require(finished >= started, "observation cannot finish before it starts")
        command = args["command"]
        command_id, raw, _, _ = prepare_command(command)
        observed = args["observed"]
        require(isinstance(observed, dict) and observed, "expected the observed receipt fields")
        with closing(self.connect()) as db:
            self._case_open(db)
            require(not db.execute("SELECT 1 FROM observations WHERE obs_id=?", (identity,)).fetchone(),
                    "observation already recorded")
            count = db.execute("SELECT COUNT(*) AS n FROM observations").fetchone()["n"]
            require(count < MAX_OBSERVATIONS, "at most eight incident calls can be admitted")
            seq = count + 1
            db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?)",
                       (identity, seq, channel, started, finished, raw, encode(observed)))
        return {"observation": identity, "seq": seq, "channel": channel,
                "interval": [started, finished], "command_id": command_id}

    def amend_observation(self, args):
        keys(args, ("observation", "observed"))
        identity = token(args["observation"])
        extra = args["observed"]
        require(isinstance(extra, dict) and extra, "expected the additional observed fields")
        with closing(self.connect()) as db:
            self._case_open(db)
            row = db.execute("SELECT observed FROM observations WHERE obs_id=?", (identity,)).fetchone()
            require(row is not None, "unknown observation")
            merged = deep_merge(json.loads(row["observed"]), extra)
            db.execute("UPDATE observations SET observed=? WHERE obs_id=?", (encode(merged), identity))
        return {"observation": identity, "observed": merged}

    def _load_observations(self, db):
        loaded = []
        for row in db.execute("SELECT * FROM observations ORDER BY seq"):
            command = json.loads(row["command"])
            loaded.append({"obs_id": row["obs_id"], "seq": row["seq"], "channel": row["channel"],
                           "started": row["started"], "finished": row["finished"],
                           "command": command, "prepared": prepare_command(command),
                           "observed": json.loads(row["observed"])})
        return loaded

    # ------------------------------------------------------------- enumeration
    @staticmethod
    def _predecessors(observations):
        predecessors = {item["obs_id"]: set() for item in observations}
        for left in observations:
            for right in observations:
                if left["obs_id"] != right["obs_id"] and left["finished"] < right["started"]:
                    predecessors[right["obs_id"]].add(left["obs_id"])
        return predecessors

    def _linear_extensions(self, names, predecessors):
        """All topological orderings of the interval partial order."""
        results = []

        def extend(done, remaining):
            if not remaining:
                results.append(list(done))
                return
            for name in sorted(remaining):
                if predecessors[name].issubset(set(done)):
                    extend(done + [name], remaining - {name})

        extend([], set(names))
        return results

    def _replay_candidate(self, baseline, ordering, by_id):
        """Replay one concrete ordering on a fresh shadow; None if it cannot match."""
        with TemporaryDirectory() as temp:
            shadow = Desk(Path(temp) / "candidate.sqlite", SHADOW_MODULES)
            with closing(shadow.connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                for command in baseline:
                    shadow.apply_command(connection, *prepare_command(command))
                receipts = {}
                for name in ordering:
                    item = by_id[name]
                    identity, raw, checksum, command = item["prepared"]
                    outcome = shadow.apply_command(connection, identity, raw, checksum, command)
                    if not deep_contains(outcome, item["observed"]):
                        return None
                    receipts[name] = outcome
            return receipts

    def _enumerate(self, db):
        """Replay every interval-consistent ordering on isolated shadow databases."""
        observations = self._load_observations(db)
        by_id = {item["obs_id"]: item for item in observations}
        predecessors = self._predecessors(observations)
        candidates = self._linear_extensions(by_id, predecessors)
        baseline = self._baseline(db)
        explanations = []
        for ordering in candidates:
            receipts = self._replay_candidate(baseline, ordering, by_id)
            if receipts is not None:
                explanations.append({"order": ordering, "receipts": receipts})
        return observations, len(candidates), explanations

    # ----------------------------------------------------------------- report
    def report(self, args=None):
        if args is not None:
            keys(args, ())
        with closing(self.connect()) as db:
            case = self._case_open(db)
            observations, total, explanations = self._enumerate(db)
            status = "compatible" if explanations else "inconclusive"
            payload = {
                "case": case,
                "status": status,
                "observations": [{"observation": item["obs_id"], "seq": item["seq"],
                                  "channel": item["channel"],
                                  "interval": [item["started"], item["finished"]],
                                  "command": item["command"], "observed": item["observed"]}
                                 for item in observations],
                "ordering_count": total,
                "compatible_count": len(explanations),
                "explanations": explanations,
            }
            cur = db.execute(
                "INSERT INTO reports(status,observation_count,ordering_count,compatible_count,payload) "
                "VALUES (?,?,?,?,?)",
                (status, len(observations), total, len(explanations), encode(payload)))
            report_no = cur.lastrowid
        return {"report_no": report_no, **payload}

    def _report_payload(self, db, report_no):
        row = db.execute("SELECT * FROM reports WHERE report_no=?", (report_no,)).fetchone()
        require(row is not None, "unknown forensic report")
        return json.loads(row["payload"])

    # ------------------------------------------------------ replay one ordering
    def _replay_ordering(self, db, ordering, action=None):
        """Replay baseline + one concrete ordering on an isolated shadow DB."""
        observations = {item["obs_id"]: item for item in self._load_observations(db)}
        with TemporaryDirectory() as temp:
            target = Path(temp) / "replay.sqlite"
            shadow = Desk(target, SHADOW_MODULES)
            with closing(shadow.connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                for command in self._baseline(db):
                    shadow.apply_command(connection, *prepare_command(command))
                receipts = {}
                for name in ordering:
                    item = observations[name]
                    identity, raw, checksum, command = item["prepared"]
                    receipts[name] = shadow.apply_command(connection, identity, raw, checksum, command)
                action_receipt = None
                if action is not None:
                    action_receipt = shadow.apply_command(connection, *prepare_command(action))
                connection.execute("COMMIT")
            # Reopen through the normal public API on a fresh connection, so the
            # durable subscriber rows are queried independently of the replay work.
            reopened = Desk(target, SHADOW_MODULES)
            subscribers = reopened.inspect("handoff")["subscribers"]
        return receipts, action_receipt, subscribers

    def _check_action_identity(self, db, action):
        action_id = prepare_command(action)[0]
        baseline_ids = {row["id"] for row in db.execute("SELECT id FROM baseline")}
        observed_commands = {item["prepared"][0] for item in self._load_observations(db)}
        require(action_id not in baseline_ids and action_id not in observed_commands,
                "recovery action must use its own command identity")

    # ------------------------------------------------------------------ drill
    def drill(self, args):
        keys(args, ("report", "explanation_index", "action"))
        report_no = integer(args["report"], 1)
        index = integer(args["explanation_index"])
        action = args["action"]
        with closing(self.connect()) as db:
            self._case_open(db)
            payload = self._report_payload(db, report_no)
            explanations = payload["explanations"]
            self._check_action_identity(db, action)
        require(explanations, "no compatible explanation remains; forensics cannot proceed")
        require(0 <= index < len(explanations), "explanation index out of range")
        ordering = explanations[index]["order"]
        with closing(self.connect()) as db:
            receipts, action_receipt, subscribers = self._replay_ordering(db, ordering, action)
        decision = "shadow_opened" if action_receipt["status"] == "accepted" else "shadow_rejected"
        record_payload = {
            "kind": "conditional_drill",
            "report_no": report_no,
            "explanation_index": index,
            "explanation_order": ordering,
            "explanation_receipts": receipts,
            "action": action,
            "action_receipt": action_receipt,
            "subscribers_after_action": subscribers,
            "decision": decision,
            "formal_repair_qualification": False,
        }
        with closing(self.connect()) as db:
            cur = db.execute(
                "INSERT INTO records(kind,report_no,explanation_index,decision,payload) VALUES (?,?,?,?,?)",
                ("conditional_drill", report_no, index, decision, encode(record_payload)))
            record_no = cur.lastrowid
        return {"record_no": record_no, **record_payload}

    # ----------------------------------------------------------------- repair
    def repair(self, args):
        keys(args, ("report", "action"))
        report_no = integer(args["report"], 1)
        action = args["action"]
        with closing(self.connect()) as db:
            self._case_open(db)
            payload = self._report_payload(db, report_no)
            explanations = payload["explanations"]
            self._check_action_identity(db, action)
        if not explanations:
            raise Rejected(
                "forensics failed: no compatible explanation; missing receipts cannot be backfilled")
        replays = []
        accepted_results = []
        with closing(self.connect()) as db:
            for index, explanation in enumerate(explanations):
                receipts, action_receipt, _ = self._replay_ordering(db, explanation["order"], action)
                replays.append({"explanation_index": index,
                                "explanation_order": explanation["order"],
                                "explanation_receipts": receipts,
                                "action_receipt": action_receipt})
                if action_receipt["status"] == "accepted":
                    accepted_results.append(action_receipt["result"])
        unique_success = {encode(result) for result in accepted_results}
        if len(accepted_results) == len(explanations) and len(unique_success) == 1:
            decision = "formal_repair_issued"
            record_payload = {"kind": "formal_repair", "report_no": report_no, "decision": decision,
                              "action": action, "replays": replays, "success_result": accepted_results[0]}
            with closing(self.connect()) as db:
                cur = db.execute(
                    "INSERT INTO records(kind,report_no,explanation_index,decision,payload) VALUES (?,?,?,?,?)",
                    ("formal_repair", report_no, None, decision, encode(record_payload)))
                record_no = cur.lastrowid
            return {"record_no": record_no, **record_payload}
        success = next((item for item in replays if item["action_receipt"]["status"] == "accepted"), None)
        failure = next((item for item in replays if item["action_receipt"]["status"] == "rejected"), None)
        return {"status": "rejected",
                "reason": "recovery action is not a uniform success across every compatible explanation",
                "decision": "formal_repair_withheld",
                "replayable_success": success,
                "replayable_failure": failure,
                "replays": replays}

    # ------------------------------------------------------------- read back
    def get_record(self, args):
        keys(args, ("record",))
        record_no = integer(args["record"], 1)
        with closing(self.connect()) as db:
            self._case_open(db)
            row = db.execute("SELECT * FROM records WHERE record_no=?", (record_no,)).fetchone()
            require(row is not None, "unknown forensic record")
            payload = json.loads(row["payload"])
            verification = self._verify(db, row, payload)
        return {"record_no": record_no, "kind": row["kind"], "report_no": row["report_no"],
                "explanation_index": row["explanation_index"], "decision": row["decision"],
                "verification": verification, **payload}

    def _verify(self, db, row, payload):
        """Re-run the stored shadow work from stored commands and compare receipts."""
        action = payload["action"]
        if row["kind"] == "conditional_drill":
            ordering = payload["explanation_order"]
            receipts, action_receipt, subscribers = self._replay_ordering(db, ordering, action)
            _, _, current = self._enumerate(db)
            return {
                "reverified": (receipts == payload["explanation_receipts"]
                               and action_receipt == payload["action_receipt"]
                               and subscribers == payload["subscribers_after_action"]),
                "explanation_still_compatible": any(
                    explanation["order"] == ordering for explanation in current),
                "shadow_receipt_matches": (
                    receipts == payload["explanation_receipts"]
                    and action_receipt == payload["action_receipt"]
                    and subscribers == payload["subscribers_after_action"]),
            }
        checks = []
        for replay in payload["replays"]:
            receipts, action_receipt, _ = self._replay_ordering(
                db, replay["explanation_order"], action)
            checks.append({"explanation_order": replay["explanation_order"],
                           "matches": (receipts == replay["explanation_receipts"]
                                       and action_receipt == replay["action_receipt"])})
        return {"reverified": all(item["matches"] for item in checks), "replays": checks}

    def inspect(self, args=None):
        if args is not None:
            keys(args, ())
        with closing(self.connect()) as db:
            case = self._case_open(db)
            observations = [dict(row) for row in db.execute(
                "SELECT obs_id,seq,channel,started,finished FROM observations ORDER BY seq")]
            reports = [dict(row) for row in db.execute(
                "SELECT report_no,status,observation_count,ordering_count,compatible_count "
                "FROM reports ORDER BY report_no")]
            records = [dict(row) for row in db.execute(
                "SELECT record_no,kind,report_no,explanation_index,decision FROM records ORDER BY record_no")]
        return {"case": case, "observations": observations, "reports": reports, "records": records}


COMMANDS = {
    "open": IncidentDesk.open_case,
    "observe": IncidentDesk.observe,
    "amend": IncidentDesk.amend_observation,
    "report": IncidentDesk.report,
    "drill": IncidentDesk.drill,
    "repair": IncidentDesk.repair,
    "record": IncidentDesk.get_record,
    "inspect": IncidentDesk.inspect,
}
