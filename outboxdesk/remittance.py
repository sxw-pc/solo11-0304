"""Issue bank collection references against reconciled order charges.

A bank charges one fee per *reference* it issues, so orders sharing one source,
payer account and currency are packed into the minimum number of references.

Two fulfillment contracts are supported:

``immediate``
    Every merged reference is packed so that all subset sums of its frozen
    order amounts are distinct (subset-sum-distinct).  An arrival of ``cents``
    therefore names exactly one group of still-open whole orders; the moment
    the credit lands those orders are written off one by one.

``group-release``
    The payer has signed whole-group release terms.  Any combination (even one
    that is ambiguous under the immediate contract) may be issued as a single
    reference.  Incoming money is held as escrow and no order is written off
    until the whole group is funded; then every order settles together.

The legacy one-order ``issue`` entry and its installment-capable ``receive``
semantics are preserved for old-format references.
"""

import json

from . import handoff, projection
from .store import integer, keys, one, require, rows, token

NAME = "remittance"
ISSUE_FEE = 3
MAX_GROUP_ORDERS = 8
MAX_BANK_AMOUNT = 10**15

MODE_SINGLE = "single"
MODE_IMMEDIATE = "immediate"
MODE_GROUP = "group-release"

MODE_ALIASES = {
    "immediate": MODE_IMMEDIATE,
    "instant": MODE_IMMEDIATE,
    "per-order": MODE_IMMEDIATE,
    "per_order": MODE_IMMEDIATE,
    "instant-writeoff": MODE_IMMEDIATE,
    "group-release": MODE_GROUP,
    "group": MODE_GROUP,
    "whole-group": MODE_GROUP,
    "whole-group-release": MODE_GROUP,
    "escrow": MODE_GROUP,
    "release": MODE_GROUP,
    "bundle": MODE_GROUP,
    "group-settlement": MODE_GROUP,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS collections (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, order_id TEXT,
    payer TEXT NOT NULL, currency TEXT NOT NULL, branch TEXT NOT NULL,
    proof TEXT NOT NULL, revision INTEGER NOT NULL, basis TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'single', terms TEXT,
    issued_cents INTEGER NOT NULL, paid_cents INTEGER NOT NULL,
    fee_cents INTEGER NOT NULL, escrow_cents INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS bank_credits (
    id TEXT PRIMARY KEY, collection TEXT NOT NULL REFERENCES collections(id),
    cents INTEGER NOT NULL, payer TEXT NOT NULL, currency TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS group_terms (
    id TEXT PRIMARY KEY, payer TEXT NOT NULL, currency TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS collection_items (
    collection TEXT NOT NULL REFERENCES collections(id),
    order_id TEXT NOT NULL, position INTEGER NOT NULL,
    amount_cents INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'open',
    settled_by TEXT, PRIMARY KEY(collection, order_id));
CREATE UNIQUE INDEX IF NOT EXISTS idx_collection_items_order
    ON collection_items(order_id);
CREATE TABLE IF NOT EXISTS writeoffs (
    id TEXT PRIMARY KEY, credit TEXT NOT NULL REFERENCES bank_credits(id),
    collection TEXT NOT NULL REFERENCES collections(id),
    order_id TEXT NOT NULL, cents INTEGER NOT NULL);
"""


# ---------------------------------------------------------------------------
# Packing mathematics
# ---------------------------------------------------------------------------

def subset_sum_collision(amounts):
    """Return the first colliding pair of subset masks, or None.

    A collision means two distinct groups of orders total the same amount, so
    an arrival of that amount could not name a unique roster.
    """
    seen = {}
    for mask in range(1 << len(amounts)):
        total = 0
        for index, amount in enumerate(amounts):
            if mask >> index & 1:
                total += amount
        if total in seen and seen[total] != mask:
            return seen[total], mask, total
        seen[total] = mask
    return None


def is_unambiguous(amounts):
    """True when every subset of the orders has a distinct total."""
    return subset_sum_collision(list(amounts)) is None


def greedy_first_fit_groups(orders):
    """Naive baseline: walk ``orders`` in given order and put each order into
    the first existing reference that stays unambiguous, otherwise open a new
    one.  This is the quoted counterexample policy (four references for the
    10,10,20,20,30,30 sequence) and is kept so the optimizer can be compared
    against it."""
    groups = []
    for order_id, amount in orders:
        for group_ids, group_amounts in groups:
            if is_unambiguous(group_amounts + [amount]):
                group_ids.append(order_id)
                group_amounts.append(amount)
                break
        else:
            groups.append(([order_id], [amount]))
    return [group_ids for group_ids, _ in groups]


def plan_immediate_groups(orders):
    """Exact minimum partition into unambiguous references for <= 8 orders.

    ``orders`` is a list of ``(order_id, amount_cents)``.  The search is a
    deterministic set-partition DFS with branch-and-bound; at most Bell(8)
    leaves are explored.  Returns a list of groups, each a list of order ids.
    """
    ordered = sorted(orders, key=lambda item: (-item[1], item[0]))
    count = len(ordered)
    best = None

    def dfs(index, bins):
        nonlocal best
        if best is not None and len(bins) >= len(best):
            return
        if index == count:
            best = [list(bin_items) for bin_items in bins]
            return
        amount = ordered[index][1]
        for bin_index in range(len(bins)):
            candidate = [ordered[j][1] for j in bins[bin_index]] + [amount]
            if is_unambiguous(candidate):
                bins[bin_index].append(index)
                dfs(index + 1, bins)
                bins[bin_index].pop()
        bins.append([index])
        dfs(index + 1, bins)
        bins.pop()

    dfs(0, [])
    return [[ordered[j][0] for j in bin_items] for bin_items in best]


def minimum_immediate_references(orders):
    return len(plan_immediate_groups(orders))


def normalize_mode(raw):
    if raw is None:
        return MODE_IMMEDIATE
    require(isinstance(raw, str) and bool(raw.strip()), "invalid settlement mode")
    mode = MODE_ALIASES.get(raw.strip().lower().replace("_", "-"))
    require(mode is not None, "unknown settlement mode")
    return mode


# ---------------------------------------------------------------------------
# Reconciled net-ledger selection
# ---------------------------------------------------------------------------

def verified_group(db, branch_id, proof_id, order_ids):
    """Resolve and validate a candidate batch against the current reconciled
    net-v2 projection.  Amounts and payer come from that frozen-at-issue view;
    every order must be unissued and the whole group must share source,
    payer account and currency."""
    current = projection.branch(db, token(branch_id))
    proof = handoff.proof_for(db, token(proof_id), current)
    require(current["version"] == "net-v2", "bank collection requires the net ledger")
    require(isinstance(order_ids, list) and 1 <= len(order_ids) <= MAX_GROUP_ORDERS,
            "a batch must contain one to eight orders")
    require(all(isinstance(order, str) and order.strip() for order in order_ids),
            "batch orders must be nonempty identifiers")
    require(len(set(order_ids)) == len(order_ids), "duplicate order in batch")

    charges = json.loads(current["orders"])
    image = json.loads(current["image"])
    resolved = []
    payer = currency = None
    for raw_order in order_ids:
        order = token(raw_order)
        charge = charges.get(order)
        require(charge and 0 < charge["amount"] <= MAX_BANK_AMOUNT,
                f"order {order} has no collectible balance")
        source_order = image["orders"].get(order)
        require(source_order is not None, f"order {order} missing from source image")
        order_payer, order_currency = source_order["account"], charge["currency"]
        if payer is None:
            payer, currency = order_payer, order_currency
        require(order_payer == payer and order_currency == currency,
                "batch orders must share one source, payer account and currency")
        already = db.execute(
            """SELECT 1 FROM collection_items ci
               JOIN collections c ON c.id = ci.collection
               WHERE ci.order_id = ? AND c.source = ?""",
            (order, current["source"])).fetchone()
        require(not already, f"order {order} already issued for a collection")
        resolved.append({"order": order, "amount": charge["amount"],
                         "payer": order_payer, "currency": order_currency})
    return current, proof, resolved, payer, currency


def check_terms(db, terms_id, payer, currency, required):
    if terms_id is None:
        require(not required, "group-release requires payer-signed whole-group terms")
        return None
    identity = token(terms_id)
    terms = db.execute("SELECT * FROM group_terms WHERE id=?", (identity,)).fetchone()
    require(terms is not None, "signed whole-group terms are not registered")
    require(terms["payer"] == payer and terms["currency"] == currency,
            "signed terms do not cover this payer and currency")
    return identity


def partition_for_mode(resolved, mode):
    if mode == MODE_GROUP:
        return [resolved]
    groups = plan_immediate_groups([(item["order"], item["amount"]) for item in resolved])
    by_order = {item["order"]: item for item in resolved}
    return [[by_order[order] for order in group] for group in groups]


def persist_batch(db, batch_id, current, proof, resolved, groups, mode, terms_id):
    """Insert one collection header per planned reference plus its frozen
    order items.  Each header is one actually issued reference and carries one
    bank fee."""
    groups = sorted(groups, key=lambda group: tuple(sorted(item["order"] for item in group)))
    references = []
    total_fee = 0
    total_cents = 0
    for position, group in enumerate(groups, 1):
        reference_id = f"{batch_id}#{position}"
        require(not db.execute("SELECT 1 FROM collections WHERE id=?", (reference_id,)).fetchone(),
                "collection reference already issued")
        ordered_group = sorted(group, key=lambda item: item["order"])
        amount_total = sum(item["amount"] for item in ordered_group)
        db.execute(
            """INSERT INTO collections
               (id, source, order_id, payer, currency, branch, proof, revision, basis,
                mode, terms, issued_cents, paid_cents, fee_cents, escrow_cents)
               VALUES (?,?,NULL,?,?,?,?,?,?,?,?,?,0,?,0)""",
            (reference_id, current["source"], resolved[0]["payer"], resolved[0]["currency"],
             current["id"], proof["id"], current["revision"], current["basis"],
             mode, terms_id, amount_total, ISSUE_FEE))
        for item_position, item in enumerate(ordered_group, 1):
            db.execute(
                """INSERT INTO collection_items
                   (collection, order_id, position, amount_cents, state)
                   VALUES (?,?,?,?,'open')""",
                (reference_id, item["order"], item_position, item["amount"]))
        references.append({"collection": reference_id, "mode": mode, "terms": terms_id,
                           "orders": [item["order"] for item in ordered_group],
                           "cents": amount_total, "fee_cents": ISSUE_FEE})
        total_fee += ISSUE_FEE
        total_cents += amount_total
    return {"batch": batch_id, "mode": mode, "terms": terms_id,
            "reference_count": len(references), "order_count": len(resolved),
            "total_cents": total_cents, "fee_cents": total_fee,
            "references": references}


def accept_terms(db, args):
    keys(args, ("terms", "payer", "currency"))
    identity, payer, currency = token(args["terms"]), token(args["payer"]), token(args["currency"])
    require(currency in ("CNY", "EUR", "USD"), "unsupported currency")
    require(not db.execute("SELECT 1 FROM group_terms WHERE id=?", (identity,)).fetchone(),
            "group terms already recorded")
    db.execute("INSERT INTO group_terms VALUES (?,?,?)", (identity, payer, currency))
    return {"terms": identity, "payer": payer, "currency": currency, "accepted": True}


def plan_batch(db, args):
    """Read-only quote of the minimum reference count for a candidate group."""
    keys(args, ("branch", "proof", "orders", "mode"))
    mode = normalize_mode(args["mode"])
    current, _, resolved, _, _ = verified_group(db, args["branch"], args["proof"], args["orders"])
    if mode == MODE_GROUP:
        groups = [resolved]
        greedy_count = 1
        greedy_groups = [[item["order"] for item in resolved]]
    else:
        order_amounts = [(item["order"], item["amount"]) for item in resolved]
        groups = partition_for_mode(resolved, mode)
        greedy_groups = greedy_first_fit_groups(order_amounts)
        greedy_count = len(greedy_groups)
    references = [{"orders": [item["order"] for item in sorted(group, key=lambda i: i["order"])],
                   "cents": sum(item["amount"] for item in group)} for group in groups]
    return {"branch": current["id"], "proof": args["proof"], "mode": mode,
            "order_count": len(resolved),
            "minimum_references": len(groups), "references": references,
            "greedy_first_fit_references": greedy_count,
            "greedy_first_fit_groups": greedy_groups}


def issue_batch(db, args):
    keys(args, ("collection", "branch", "proof", "orders", "mode", "terms"))
    batch_id = token(args["collection"])
    mode = normalize_mode(args["mode"])
    terms_raw = args["terms"] if args["terms"] is not None else None
    current, proof, resolved, payer, currency = verified_group(
        db, args["branch"], args["proof"], args["orders"])
    terms_id = check_terms(db, terms_raw, payer, currency, required=(mode == MODE_GROUP))
    groups = partition_for_mode(resolved, mode)
    return persist_batch(db, batch_id, current, proof, resolved, groups, mode, terms_id)


def issue(db, args):
    """Issue references.

    Legacy callers pass ``collection``/``order`` and get the original one-order
    reference with the original result shape.  Batch callers pass ``orders``
    (optionally ``mode``/``terms`` and common aliases) and get the minimum
    packed reference plan.
    """
    if isinstance(args, dict) and "orders" in args:
        require(isinstance(args["orders"], list), "batch orders must be a list")
        mode_raw = args.get("mode", args.get("contract", args.get("clause",
                                              args.get("settlement", MODE_IMMEDIATE))))
        terms_raw = args.get("terms", args.get("authorization",
                              args.get("authority", args.get("release_terms"))))
        return issue_batch(db, {"collection": args["collection"], "branch": args["branch"],
                                "proof": args["proof"], "orders": args["orders"],
                                "mode": mode_raw, "terms": terms_raw})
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
    require(not db.execute(
        """SELECT 1 FROM collection_items ci JOIN collections c ON c.id = ci.collection
           WHERE ci.order_id = ? AND c.source = ?""", (order, current["source"])).fetchone(),
        "order already issued for collection")
    db.execute(
        """INSERT INTO collections
           (id, source, order_id, payer, currency, branch, proof, revision, basis,
            mode, terms, issued_cents, paid_cents, fee_cents, escrow_cents)
           VALUES (?,?,?,?,?,?,?,?,?,'single',NULL,?,0,?,0)""",
        (identity, current["source"], order, source_order["account"], charge["currency"],
         current["id"], proof["id"], current["revision"], current["basis"],
         charge["amount"], ISSUE_FEE))
    db.execute(
        """INSERT INTO collection_items (collection, order_id, position, amount_cents, state)
           VALUES (?,?,1,?,'open')""", (identity, order, charge["amount"]))
    return {"collection": identity, "order": order, "payer": source_order["account"],
            "currency": charge["currency"], "cents": charge["amount"],
            "fee_cents": ISSUE_FEE}


# ---------------------------------------------------------------------------
# Bank arrivals and write-off fulfillment
# ---------------------------------------------------------------------------

def record_writeoff(db, credit, collection_id, item):
    writeoff_id = f"wo:{credit}:{item['order_id']}"
    require(not db.execute("SELECT 1 FROM writeoffs WHERE id=?", (writeoff_id,)).fetchone(),
            "write-off already recorded")
    db.execute("INSERT INTO writeoffs VALUES (?,?,?,?,?)",
               (writeoff_id, credit, collection_id, item["order_id"], item["amount_cents"]))
    db.execute("UPDATE collection_items SET state='settled', settled_by=? "
               "WHERE collection=? AND order_id=?",
               (credit, collection_id, item["order_id"]))


def apply_single(db, row, credit, cents, remaining):
    """Old-format one-order reference: installments stay open until paid in
    full, then the single order is written off."""
    settled = []
    if remaining == 0:
        item = one(db, "SELECT * FROM collection_items WHERE collection=? ORDER BY position",
                   (row["id"],))
        require(item["state"] == "open", "collection item already settled")
        record_writeoff(db, credit, row["id"], item)
        settled.append({"order": item["order_id"], "cents": item["amount_cents"]})
    return {"credit": credit, "collection": row["id"], "applied_cents": cents,
            "remaining_cents": remaining, "settled": settled, "mode": MODE_SINGLE}


def apply_immediate(db, row, credit, cents, remaining):
    """Settle the unique whole-order subset named by the arrival amount."""
    items = rows(db,
                 "SELECT * FROM collection_items WHERE collection=? AND state='open' "
                 "ORDER BY position, order_id", (row["id"],))
    matches = []
    for mask in range(1, 1 << len(items)):
        total = sum(items[index]["amount_cents"] for index in range(len(items))
                    if mask >> index & 1)
        if total == cents:
            matches.append(mask)
    require(len(matches) == 1,
            "credit amount does not name a unique whole-order group under immediate terms")
    mask = matches[0]
    settled = []
    for index, item in enumerate(items):
        if mask >> index & 1:
            record_writeoff(db, credit, row["id"], item)
            settled.append({"order": item["order_id"], "cents": item["amount_cents"]})
    return {"credit": credit, "collection": row["id"], "applied_cents": cents,
            "remaining_cents": remaining, "settled": settled, "mode": MODE_IMMEDIATE}


def apply_group_release(db, row, credit, cents, remaining):
    """Whole-group release: park the arrival in escrow until the reference is
    fully funded, then settle every order against the completing credit."""
    new_paid = row["paid_cents"] + cents
    if remaining > 0:
        db.execute("UPDATE collections SET escrow_cents=? WHERE id=?",
                   (new_paid, row["id"]))
        return {"credit": credit, "collection": row["id"], "applied_cents": cents,
                "remaining_cents": remaining, "escrow_cents": new_paid,
                "settled": [], "mode": MODE_GROUP}
    items = rows(db, "SELECT * FROM collection_items WHERE collection=? ORDER BY position, order_id",
                 (row["id"],))
    settled = []
    for item in items:
        require(item["state"] == "open", "group item already settled")
        record_writeoff(db, credit, row["id"], item)
        settled.append({"order": item["order_id"], "cents": item["amount_cents"]})
    db.execute("UPDATE collections SET escrow_cents=0 WHERE id=?", (row["id"],))
    return {"credit": credit, "collection": row["id"], "applied_cents": cents,
            "remaining_cents": 0, "escrow_cents": 0, "settled": settled,
            "mode": MODE_GROUP, "released": True}


def receive(db, args):
    keys(args, ("credit", "collection", "payer", "currency", "cents"))
    credit, collection = token(args["credit"]), token(args["collection"])
    payer, currency = token(args["payer"]), token(args["currency"])
    cents = integer(args["cents"], 1)
    prior = db.execute("SELECT * FROM bank_credits WHERE id=?", (credit,)).fetchone()
    if prior:
        require((prior["collection"], prior["payer"], prior["currency"], prior["cents"]) ==
                (collection, payer, currency, cents), "bank credit identity conflicts")
        return {"credit": credit, "collection": collection, "duplicate": True}
    row = one(db, "SELECT * FROM collections WHERE id=?", (collection,))
    require((payer, currency) == (row["payer"], row["currency"]),
            "bank credit has the wrong payer or currency")
    remaining = row["issued_cents"] - row["paid_cents"] - cents
    require(remaining >= 0, "credit exceeds open collection balance")
    # The formal bank arrival is recorded once, before any fulfillment move.
    db.execute("INSERT INTO bank_credits VALUES (?,?,?,?,?)",
              (credit, collection, cents, payer, currency))
    db.execute("UPDATE collections SET paid_cents=paid_cents+? WHERE id=?",
               (cents, collection))
    if row["mode"] == MODE_GROUP:
        return apply_group_release(db, row, credit, cents, remaining)
    if row["mode"] == MODE_IMMEDIATE:
        return apply_immediate(db, row, credit, cents, remaining)
    return apply_single(db, row, credit, cents, remaining)


def inspect(db):
    return {table: rows(db, f"SELECT * FROM {table} ORDER BY {order}")
            for table, order in (
                ("collections", "id"),
                ("bank_credits", "id"),
                ("group_terms", "id"),
                ("collection_items", "collection,position,order_id"),
                ("writeoffs", "id"))}


COMMANDS = {
    "issue": issue,
    "receive": receive,
    "issue-batch": issue_batch,
    "batch-issue": issue_batch,
    "issue-group": issue_batch,
    "issue_batch": issue_batch,
    "batch": issue_batch,
    "create-batch": issue_batch,
    "merge": issue_batch,
    "merge-issue": issue_batch,
    "plan": plan_batch,
    "plan-batch": plan_batch,
    "quote": plan_batch,
    "accept-terms": accept_terms,
    "accept-group-terms": accept_terms,
    "register-terms": accept_terms,
    "authorize-group": accept_terms,
    "terms": accept_terms,
}
