"""Quality hold notices, signed release directives and evidence-based carton review.

The seal ledger (``packing``) only records how many pieces entered and left each
container.  Once a suspect incoming lot is mixed or repacked, the exact location
of its pieces is a constraint problem: every packing run conserves pieces, and
scans assert exact bad-lot counts on original physical container identities.

This module turns the seal chain into a bounded flow network of the held lot's
pieces and answers two questions:

* is a new scan compatible with every count and every valid scan so far?
* across all compatible physical allocations, what is the largest possible
  held-lot count inside a carton?  Review release is allowed only when that
  maximum is zero.

A signed line-stop order additionally detains every carton reachable from the
held lot through the seal graph until the order is lifted.
"""

from collections import deque
import json

from . import packing
from .store import integer, keys, one, require, rows, token

NAME = "quality"

#: The only role allowed to sign quality directives (the quality owner).
QUALITY_OWNER = "quality_owner"
AUTHORITY_REASON = "authority cannot sign a quality directive"
CONTRADICTION_REASON = "scan contradicts the sealed chain and valid evidence"

#: Capacities in the closing circulation edge are effectively unbounded; the
#: held lot never contains more than the domain piece limit.
FLOW_INF = 10**18

SCHEMA = """
CREATE TABLE IF NOT EXISTS quality_events (
    id TEXT PRIMARY KEY,
    lot TEXT NOT NULL UNIQUE REFERENCES packing_containers(id),
    sku TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quality_orders (
    id TEXT PRIMARY KEY,
    event TEXT NOT NULL REFERENCES quality_events(id),
    kind TEXT NOT NULL,
    authority TEXT NOT NULL,
    state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quality_scans (
    id TEXT PRIMARY KEY,
    event TEXT NOT NULL REFERENCES quality_events(id),
    container TEXT NOT NULL REFERENCES packing_containers(id),
    count INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS quality_scan_lookup ON quality_scans(event, container);
"""

SRC_NODE = ("held-lot-source",)
SINK_NODE = ("terminal-carton-sink",)


class _Dinic:
    """Small integer max-flow implementation for the feasibility oracle."""

    def __init__(self, size):
        self.size = size
        self.graph = [[] for _ in range(size)]

    def add_edge(self, source, target, capacity):
        graph = self.graph
        forward = [target, capacity, len(graph[target])]
        backward = [source, 0, len(graph[source])]
        graph[source].append(forward)
        graph[target].append(backward)

    def max_flow(self, source, sink):
        total = 0
        while True:
            level = [-1] * self.size
            level[source] = 0
            queue = deque([source])
            while queue:
                node = queue.popleft()
                for target, capacity, _rev in self.graph[node]:
                    if capacity > 0 and level[target] < 0:
                        level[target] = level[node] + 1
                        queue.append(target)
            if level[sink] < 0:
                return total
            next_edge = [0] * self.size

            def drain(node, pushed):
                if node == sink:
                    return pushed
                while next_edge[node] < len(self.graph[node]):
                    edge = self.graph[node][next_edge[node]]
                    target, capacity, reverse_index = edge
                    if capacity > 0 and level[target] == level[node] + 1:
                        sent = drain(target, min(pushed, capacity))
                        if sent:
                            edge[1] -= sent
                            self.graph[target][reverse_index][1] += sent
                            return sent
                    next_edge[node] += 1
                return 0

            while True:
                sent = drain(source, FLOW_INF)
                if not sent:
                    break
                total += sent


def _model(db, event):
    """Build the held-lot flow network for the event's sku.

    Each carton is one flow edge from the run that sealed it to the run that
    later opens it (or to the terminal sink when it is still in stock or has
    been dispatched).  A run that draws pieces directly from the held lot gets
    a fixed source injection equal to the recorded draw count; draws from other
    lots carry zero held pieces.  Valid scans fix a carton edge to an exact
    count.

    Returns ``(edges, scan_counts)`` where an edge is
    ``(u, v, low, high, key)`` and ``key`` is ``("carton", id)`` for carton
    edges so callers can override bounds for a candidate query.
    """
    sku = event["sku"]
    runs = rows(db, "SELECT id, inputs, outputs FROM packing_runs WHERE sku=? ORDER BY rowid",
               (sku,))
    containers = {row["id"]: row for row in rows(db, "SELECT * FROM packing_containers")}
    scan_counts = {}
    for scan in rows(db, "SELECT container, count FROM quality_scans WHERE event=?",
                     (event["id"],)):
        scan_counts[scan["container"]] = scan["count"]

    run_models = []
    consumer_of = {}
    for run in runs:
        inputs = json.loads(run["inputs"])
        outputs = json.loads(run["outputs"])
        run_models.append((run["id"], inputs, outputs))
        for container_id in inputs:
            container = containers.get(container_id)
            if container is not None and container["kind"] == "carton":
                consumer_of[container_id] = run["id"]

    edges = []
    for run_id, inputs, outputs in run_models:
        held_draw = inputs.get(event["lot"], 0)
        if held_draw:
            edges.append((SRC_NODE, ("run", run_id), held_draw, held_draw,
                          ("injection", run_id)))
        for container_id, sealed_count in outputs.items():
            container = containers.get(container_id)
            capacity = container["quantity"] if container is not None else sealed_count
            if container_id in scan_counts:
                low = high = scan_counts[container_id]
            else:
                low, high = 0, capacity
            destination = (("run", consumer_of[container_id])
                           if container_id in consumer_of else SINK_NODE)
            edges.append((("run", run_id), destination, low, high,
                          ("carton", container_id)))
    # Close the network into a circulation so lower-bound feasibility applies.
    edges.append((SINK_NODE, SRC_NODE, 0, FLOW_INF, ("closure",)))
    return edges, scan_counts


def feasible(edges, overrides=None):
    """Whether the bounded flow system admits an integer allocation.

    Uses the standard lower-bound circulation transformation with a
    super-source and super-sink; feasibility is certified by a max flow that
    saturates every lower-bound balance.
    """
    overrides = overrides or {}
    normalized = []
    nodes = set()
    for source, target, low, high, key in edges:
        if key in overrides:
            low, high = overrides[key]
        require(isinstance(low, int) and isinstance(high, int) and 0 <= low <= high,
                "quality flow bounds invalid")
        normalized.append((source, target, low, high))
        nodes.add(source)
        nodes.add(target)

    index = {node: i for i, node in enumerate(nodes)}
    count = len(nodes)
    super_source = count
    super_sink = count + 1
    flow = _Dinic(count + 2)
    balance = [0] * (count + 2)  # outgoing lower bound minus incoming lower bound

    for source, target, low, high in normalized:
        u, v = index[source], index[target]
        flow.add_edge(u, v, high - low)
        balance[u] += low
        balance[v] -= low

    required = 0
    for node_index in range(count):
        if balance[node_index] > 0:
            flow.add_edge(node_index, super_sink, balance[node_index])
            required += balance[node_index]
        elif balance[node_index] < 0:
            flow.add_edge(super_source, node_index, -balance[node_index])
    return flow.max_flow(super_source, super_sink) == required


def max_held_count(db, event, carton_id):
    """Largest held-lot count the carton can have in any compatible allocation."""
    edges, scan_counts = _model(db, event)
    if carton_id in scan_counts:
        return scan_counts[carton_id]
    target_key = ("carton", carton_id)
    target = next((edge for edge in edges if edge[4] == target_key), None)
    require(target is not None, "carton is outside the sealed chain")
    upper = target[3]

    low, high, best = 0, upper, 0
    while low <= high:
        middle = (low + high) // 2
        # Predicate: some allocation puts at least ``middle`` held pieces here.
        if feasible(edges, {target_key: (middle, upper)}):
            best = middle
            low = middle + 1
        else:
            high = middle - 1
    return best


def reachable_from_lot(db, lot_id):
    """All container identities reachable from a lot through seal runs."""
    runs = rows(db, "SELECT inputs, outputs FROM packing_runs")
    reachable = {lot_id}
    changed = True
    while changed:
        changed = False
        for run in runs:
            inputs = json.loads(run["inputs"])
            outputs = json.loads(run["outputs"])
            if any(container_id in reachable for container_id in inputs):
                for container_id in outputs:
                    if container_id not in reachable:
                        reachable.add(container_id)
                        changed = True
    return reachable


def active_stop(db, event_id):
    return db.execute(
        "SELECT id FROM quality_orders WHERE event=? AND kind='line-stop' AND state='active' "
        "ORDER BY id LIMIT 1", (event_id,)).fetchone()


def has_review_authorization(db, event_id):
    return db.execute(
        "SELECT 1 FROM quality_orders WHERE event=? AND kind='box-review' AND state='active' "
        "LIMIT 1", (event_id,)).fetchone() is not None


def assess(db, event, carton_row):
    """Evidence-based release verdict for one carton under one quality event."""
    carton_id = carton_row["id"]
    base = {"event": event["id"], "carton": carton_id, "reachable": False,
            "line_stop": None, "review": False, "max_bad": None,
            "release": False, "reason": None}
    if carton_id not in reachable_from_lot(db, event["lot"]):
        # The event's notice only governs boxes traceable to its held lot.
        base.update(reachable=False, release=True, max_bad=0)
        return base

    base["reachable"] = True
    stop = active_stop(db, event["id"])
    if stop is not None:
        base.update(line_stop=stop["id"],
                    reason=f"quality line-stop order {stop['id']} holds carton {carton_id}")
        return base

    # The evidence bound is computed regardless of the release authority so the
    # ledger can show what the chain proves; authorization decides whether the
    # zero bound is actionable.
    maximum = max_held_count(db, event, carton_id)
    authorized = has_review_authorization(db, event["id"])
    base.update(max_bad=maximum, review=authorized)
    if not authorized:
        base["reason"] = (f"quality event {event['id']} holds carton {carton_id} "
                          "pending a signed release directive")
        return base

    if maximum > 0:
        base["reason"] = (f"quality review cannot release {carton_id}: compatible "
                          f"allocations allow up to {maximum} held-lot pieces")
        return base
    base["release"] = True
    return base


def gate(db, carton_row):
    """Raise ``Rejected`` when the quality ledger forbids dispatching a carton."""
    events = rows(db, "SELECT * FROM quality_events WHERE sku=? ORDER BY id",
                  (carton_row["sku"],))
    for event in events:
        verdict = assess(db, event, carton_row)
        require(verdict["release"], verdict["reason"])
    return True


def _require_owner(args):
    authority = token(args["authority"])
    require(authority == QUALITY_OWNER, AUTHORITY_REASON)
    return authority


def open_event(db, args):
    keys(args, ("event", "lot"))
    event_id, lot_id = token(args["event"]), token(args["lot"])
    lot = packing.container(db, lot_id)
    require(lot["kind"] == "lot", "quality event must target a received lot")
    require(not db.execute("SELECT 1 FROM quality_events WHERE id=?", (event_id,)).fetchone(),
            "quality event already exists")
    require(not db.execute("SELECT 1 FROM quality_events WHERE lot=?", (lot_id,)).fetchone(),
            "quality event already opened for this lot")
    db.execute("INSERT INTO quality_events VALUES (?,?,?)", (event_id, lot_id, lot["sku"]))
    return {"event": event_id, "lot": lot_id, "sku": lot["sku"], "state": "open"}


def stop_order(db, args):
    keys(args, ("order", "event", "authority"))
    order_id, event_id = token(args["order"]), token(args["event"])
    _require_owner(args)
    one(db, "SELECT * FROM quality_events WHERE id=?", (event_id,))
    require(not db.execute("SELECT 1 FROM quality_orders WHERE id=?", (order_id,)).fetchone(),
            "quality order already exists")
    db.execute("INSERT INTO quality_orders VALUES (?,?,?,?,?)",
               (order_id, event_id, "line-stop", QUALITY_OWNER, "active"))
    return {"order": order_id, "event": event_id, "kind": "line-stop", "state": "active"}


def lift_stop(db, args):
    keys(args, ("order", "authority"))
    order_id = token(args["order"])
    _require_owner(args)
    order = one(db, "SELECT * FROM quality_orders WHERE id=?", (order_id,))
    require(order["kind"] == "line-stop", "only a line-stop order can be lifted")
    require(order["state"] == "active", "line-stop order is already lifted")
    db.execute("UPDATE quality_orders SET state='lifted' WHERE id=?", (order_id,))
    return {"order": order_id, "kind": "line-stop", "state": "lifted"}


def grant_review(db, args):
    keys(args, ("grant", "event", "authority"))
    grant_id, event_id = token(args["grant"]), token(args["event"])
    _require_owner(args)
    one(db, "SELECT * FROM quality_events WHERE id=?", (event_id,))
    require(not db.execute("SELECT 1 FROM quality_orders WHERE id=?", (grant_id,)).fetchone(),
            "quality order already exists")
    db.execute("INSERT INTO quality_orders VALUES (?,?,?,?,?)",
               (grant_id, event_id, "box-review", QUALITY_OWNER, "active"))
    return {"grant": grant_id, "event": event_id, "kind": "box-review", "state": "active"}


def scan(db, args):
    keys(args, ("scan", "event", "container", "count"))
    scan_id, event_id, container_id = (token(args["scan"]), token(args["event"]),
                                       token(args["container"]))
    count = integer(args["count"], 0)
    event = one(db, "SELECT * FROM quality_events WHERE id=?", (event_id,))
    carton = packing.container(db, container_id)
    require(carton["kind"] == "carton", "quality scan targets a sealed carton identity")
    require(carton["sku"] == event["sku"], "scan carton sku does not match the quality event")
    require(count <= carton["quantity"], "scan count exceeds the carton sealed quantity")
    require(not db.execute("SELECT 1 FROM quality_scans WHERE id=?", (scan_id,)).fetchone(),
            "scan identity already exists")
    for prior in db.execute("SELECT count FROM quality_scans WHERE event=? AND container=?",
                            (event_id, container_id)).fetchall():
        require(prior["count"] == count, CONTRADICTION_REASON)

    edges, _ = _model(db, event)
    target_key = ("carton", container_id)
    require(any(edge[4] == target_key for edge in edges), CONTRADICTION_REASON)
    require(feasible(edges, {target_key: (count, count)}), CONTRADICTION_REASON)

    db.execute("INSERT INTO quality_scans VALUES (?,?,?,?)",
               (scan_id, event_id, container_id, count))
    return {"scan": scan_id, "event": event_id, "container": container_id,
            "count": count, "consistent": True}


def verdict(db, args):
    keys(args, ("event", "carton"))
    event_id, carton_id = token(args["event"]), token(args["carton"])
    event = one(db, "SELECT * FROM quality_events WHERE id=?", (event_id,))
    carton = packing.container(db, carton_id)
    require(carton["kind"] == "carton", "quality verdict targets a carton")
    return assess(db, event, carton)


def inspect(db):
    return {table: rows(db, f"SELECT * FROM {table} ORDER BY id")
            for table in ("quality_events", "quality_orders", "quality_scans")}


COMMANDS = {"open": open_event, "stop": stop_order, "lift": lift_stop,
            "review": grant_review, "scan": scan, "verdict": verdict}
