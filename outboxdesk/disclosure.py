"""Audience-scoped disclosure publication with cumulative exact-aggregate control.

The internal ``handoff`` channel delivers a complete region/currency total set on a
reconciled proof.  This module is the *independent audience entry*: an audience may
receive arbitrary composite slices (sums over subsets of regions) at one precise
source cut, but every publication is judged against **all exact slices the audience
has already received**.  Exact rational linear analysis decides whether the new
slices, stacked on the historical ones, uniquely fix an individual region amount the
audience is not authorized to read at that same cut.

Scope of this implementation: one reconciled proof per publication, one currency, at
most four regions.  Region-detail approvals are bound to one audience and one precise
proof cut and are issued independently by the business reviewer or the data owner;
rights are never shared between audiences or cuts.

Facts from different source cuts use distinct ``(region, cut_basis)`` variables.  A
cross-cut equality is added only for a same-fact reference that the engine itself
verifies by independently rebuilding both cuts -- a corrected region (for example A
before/after its unique order is fixed) is never merged with its earlier value.
"""
from fractions import Fraction
import json

from . import handoff
from .store import Rejected, encode, integer, keys, one, require, rows, token

NAME = "disclosure"

CURRENCIES = {"CNY", "EUR", "USD"}
MAX_REGIONS = 4
AUTHORITIES = {
    "business_reviewer": "业务审定方",
    "data_owner": "数据负责人",
}
CONTRACT_AGGREGATE = "aggregate-slices"

SCHEMA = """
CREATE TABLE IF NOT EXISTS audiences(
    id TEXT PRIMARY KEY,
    contract TEXT NOT NULL,
    seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS detail_grants(
    id TEXT PRIMARY KEY,
    audience TEXT NOT NULL REFERENCES audiences(id),
    proof TEXT NOT NULL REFERENCES proofs(id),
    authority TEXT NOT NULL,
    regions TEXT NOT NULL,
    cut_revision INTEGER NOT NULL,
    cut_basis TEXT NOT NULL,
    expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS publications(
    id TEXT PRIMARY KEY,
    audience TEXT NOT NULL REFERENCES audiences(id),
    proof TEXT NOT NULL REFERENCES proofs(id),
    currency TEXT NOT NULL,
    cut_revision INTEGER NOT NULL,
    cut_basis TEXT NOT NULL,
    decision TEXT NOT NULL,
    body TEXT NOT NULL,
    analysis TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS published_facts(
    id TEXT PRIMARY KEY,
    publication TEXT NOT NULL REFERENCES publications(id),
    audience TEXT NOT NULL REFERENCES audiences(id),
    proof TEXT NOT NULL REFERENCES proofs(id),
    currency TEXT NOT NULL,
    cut_revision INTEGER NOT NULL,
    cut_basis TEXT NOT NULL,
    slice_key TEXT NOT NULL,
    regions TEXT NOT NULL,
    amount INTEGER NOT NULL,
    UNIQUE(publication, slice_key));
"""


# ---------------------------------------------------------------------------
# Cut reconstruction: exact region/currency amounts at a recorded proof cut.
# ---------------------------------------------------------------------------

def cut_view(db, proof_id):
    """Rebuild the exact region->currency->amount map for a proof's cut.

    The proof row pins the source revision and the source chain basis; the rollup is
    rebuilt independently from the immutable outbox commit prefix (the same algorithm
    as ``handoff.verify``), so publication values never come from client input.
    """
    proof = one(db, "SELECT * FROM proofs WHERE id=?", (token(proof_id),))
    result = json.loads(proof["result"])
    require(result.get("decision") == "reconciled", "projection proof quarantined")
    branch = one(db, "SELECT * FROM branches WHERE id=?", (proof["branch"],))
    basis, _tables, _orders, totals = handoff.reference(
        db, {"source": branch["source"], "revision": proof["revision"], "version": branch["version"]})
    require(basis == proof["source_basis"], "proof source cut basis mismatch")
    amounts = {}
    for bucket, aggregate in totals.items():
        region, currency = json.loads(bucket)
        amounts[(region, currency)] = aggregate["amount"]
    return proof, branch, amounts


def region_amount(amounts, region, currency):
    return amounts.get((region, currency), 0)


# ---------------------------------------------------------------------------
# Exact linear inference over cut-distinct region variables.
# ---------------------------------------------------------------------------

def solve_system(equations, symbols):
    """Gauss-Jordan elimination over rationals.

    Returns ``(rank, fixed)`` where ``fixed`` maps each symbol uniquely determined by
    the equations to its integer value.  Symbols are ``(region, cut_basis)`` tuples;
    different cuts are different symbols unless an explicit verified equality links
    them.
    """
    width = len(symbols)
    matrix = []
    for coefficients, rhs in equations:
        row = [Fraction(coefficients.get(symbol, 0)) for symbol in symbols]
        row.append(Fraction(rhs))
        matrix.append(row)
    if not matrix:
        return 0, {}
    height = len(matrix)
    pivot_columns = []
    pivot_row = 0
    for column in range(width):
        candidate = next((i for i in range(pivot_row, height) if matrix[i][column] != 0), None)
        if candidate is None:
            continue
        matrix[pivot_row], matrix[candidate] = matrix[candidate], matrix[pivot_row]
        pivot = matrix[pivot_row][column]
        matrix[pivot_row] = [value / pivot for value in matrix[pivot_row]]
        for row_index in range(height):
            if row_index == pivot_row or matrix[row_index][column] == 0:
                continue
            factor = matrix[row_index][column]
            matrix[row_index] = [left - factor * right
                                 for left, right in zip(matrix[row_index], matrix[pivot_row])]
        pivot_columns.append(column)
        pivot_row += 1
        if pivot_row == height:
            break
    for row in matrix:
        if all(value == 0 for value in row[:width]) and row[width] != 0:
            raise Rejected("published exact facts are mutually inconsistent")
    pivot_set = set(pivot_columns)
    free_columns = [column for column in range(width) if column not in pivot_set]
    fixed = {}
    for row_index, column in enumerate(pivot_columns):
        row = matrix[row_index]
        if all(row[free_column] == 0 for free_column in free_columns):
            value = row[width]
            require(value.denominator == 1, "inferred region amount is not an integer")
            fixed[symbols[column]] = value.numerator
    return len(pivot_columns), fixed


def authorized_symbols(db, audience, now):
    """Symbols ``(region, cut_basis)`` this audience may read as detail at ``now``."""
    granted = set()
    grants = rows(db, "SELECT * FROM detail_grants WHERE audience=?", (audience,))
    for grant in grants:
        if integer(now, 0) >= grant["expires"]:
            continue
        for region in json.loads(grant["regions"]):
            granted.add((region, grant["cut_basis"]))
    return granted


def parse_request(args):
    require(isinstance(args, dict), "expected command arguments")
    for field in ("publication", "audience", "proof", "currency", "slices", "now"):
        require(field in args, f"missing argument: {field}")
    publication = token(args["publication"])
    audience = token(args["audience"])
    proof = token(args["proof"])
    currency = token(args["currency"])
    require(currency in CURRENCIES, "unsupported disclosure currency")
    now = integer(args["now"], 0)
    raw_slices = args["slices"]
    require(isinstance(raw_slices, list) and raw_slices, "at least one slice required")
    slices = []
    slice_keys = set()
    region_universe = set()
    for item in raw_slices:
        require(isinstance(item, dict), "slice must be an object")
        key = token(item["key"])
        require(key not in slice_keys, "duplicate slice key")
        slice_keys.add(key)
        raw_regions = item["regions"]
        require(isinstance(raw_regions, list) and raw_regions, "slice requires regions")
        regions = [token(region) for region in raw_regions]
        require(len(regions) == len(set(regions)), "duplicate region within slice")
        require(len(regions) <= MAX_REGIONS, "disclosure scope is at most four regions")
        region_universe.update(regions)
        slices.append({"key": key, "regions": regions})
    require(len(region_universe) <= MAX_REGIONS, "disclosure scope is at most four regions")
    references = args.get("references", [])
    require(isinstance(references, list), "references must be a list")
    parsed_refs = []
    for ref in references:
        require(isinstance(ref, dict), "reference must be an object")
        parsed_refs.append({"slice": token(ref["slice"]), "prior_fact": token(ref["prior_fact"])})
    continuity = args.get("continuity", [])
    require(isinstance(continuity, list), "continuity must be a list")
    parsed_continuity = []
    for link in continuity:
        require(isinstance(link, dict), "continuity link must be an object")
        parsed_continuity.append({"region": token(link["region"]),
                                  "prior_proof": token(link["prior_proof"])})
    return {"publication": publication, "audience": audience, "proof": proof,
            "currency": currency, "now": now, "slices": slices,
            "references": parsed_refs, "continuity": parsed_continuity}


def evaluate(db, request):
    """Cumulative inference report for a prospective publication.

    Combines every exact fact already received by the audience in this currency with
    the requested slices and verified cross-cut links, then reports which region/cut
    singleton amounts are uniquely determined and whether each is authorized.
    """
    audience = request["audience"]
    currency = request["currency"]
    now = request["now"]
    proof, current_branch, current_amounts = cut_view(db, request["proof"])
    current_basis = proof["source_basis"]
    current_revision = proof["revision"]

    candidate = []
    for slice_ in request["slices"]:
        candidate.append({
            "key": slice_["key"],
            "regions": slice_["regions"],
            "amount": sum(region_amount(current_amounts, region, currency)
                         for region in slice_["regions"]),
        })

    symbols = set()
    equations = []
    cut_info = {current_basis: {"revision": current_revision, "proof": proof["id"]}}

    # All exact aggregates the audience has already received (all cuts, this currency).
    stored = rows(db, "SELECT * FROM published_facts WHERE audience=? AND currency=? ORDER BY id",
                  (audience, currency))
    for fact in stored:
        regions = json.loads(fact["regions"])
        fact_symbols = [(region, fact["cut_basis"]) for region in regions]
        symbols.update(fact_symbols)
        equations.append(({symbol: 1 for symbol in fact_symbols}, fact["amount"]))
        cut_info.setdefault(fact["cut_basis"],
                            {"revision": fact["cut_revision"], "proof": fact["proof"]})

    # The new slices at the requested proof cut.
    for slice_ in candidate:
        slice_symbols = [(region, current_basis) for region in slice_["regions"]]
        symbols.update(slice_symbols)
        equations.append(({symbol: 1 for symbol in slice_symbols}, slice_["amount"]))

    continuity_report = []

    def link_cuts(region, old_basis, old_revision, old_proof, amount, via):
        new_symbol = (region, current_basis)
        old_symbol = (region, old_basis)
        symbols.update((new_symbol, old_symbol))
        equations.append(({new_symbol: 1, old_symbol: -1}, 0))
        cut_info.setdefault(old_basis, {"revision": old_revision, "proof": old_proof})
        continuity_report.append({
            "region": region, "amount": amount, "verified": True, "via": via,
            "from_revision": old_revision, "to_revision": current_revision,
        })

    # Explicit region continuity claims: verified by independent cut rebuilds.
    for link in request["continuity"]:
        _prior_proof, _prior_branch, prior_amounts = cut_view(db, link["prior_proof"])
        old_basis = _prior_proof["source_basis"]
        old_revision = _prior_proof["revision"]
        new_amount = region_amount(current_amounts, link["region"], currency)
        old_amount = region_amount(prior_amounts, link["region"], currency)
        require(new_amount == old_amount,
                f"continuity claim for region {link['region']} does not match the compared cuts")
        link_cuts(link["region"], old_basis, old_revision, link["prior_proof"],
                  new_amount, "explicit-continuity")

    # Explicit same-aggregate-fact references (e.g. a new B+C report citing the old
    # B+C receipt).  The citation must match regions and exact amount; constituent
    # regions are linked across cuts only when their own exact totals are unchanged.
    candidate_by_key = {slice_["key"]: slice_ for slice_ in candidate}
    for reference in request["references"]:
        slice_ = candidate_by_key.get(reference["slice"])
        require(slice_ is not None, "reference targets a slice not in this publication")
        prior = one(db, "SELECT * FROM published_facts WHERE id=?", (reference["prior_fact"],))
        require(prior["audience"] == audience and prior["currency"] == currency,
                "referenced fact belongs to another audience or currency")
        prior_regions = json.loads(prior["regions"])
        require(sorted(prior_regions) == sorted(slice_["regions"]),
                "referenced fact region set differs from the new slice")
        require(prior["amount"] == slice_["amount"],
                "referenced aggregate amount does not match the current proof cut")
        _prior_proof, _prior_branch, prior_amounts = cut_view(db, prior["proof"])
        for region in slice_["regions"]:
            new_amount = region_amount(current_amounts, region, currency)
            old_amount = region_amount(prior_amounts, region, currency)
            if new_amount == old_amount:
                link_cuts(region, prior["cut_basis"], prior["cut_revision"], prior["proof"],
                          new_amount, f"same-fact:{prior['id']}")
            else:
                continuity_report.append({
                    "region": region, "amount": new_amount, "prior_amount": old_amount,
                    "verified": False, "changed": True, "via": f"same-fact:{prior['id']}",
                    "from_revision": prior["cut_revision"], "to_revision": current_revision,
                })

    rank, fixed = solve_system(equations, sorted(symbols))
    granted_symbols = authorized_symbols(db, audience, now)
    determined = []
    unauthorized = []
    for symbol in sorted(fixed, key=lambda item: (item[0],
                                                  cut_info.get(item[1], {}).get("revision", 0),
                                                  item[1])):
        region, basis = symbol
        info = cut_info.get(basis, {"revision": None, "proof": None})
        authorized = symbol in granted_symbols
        entry = {"region": region, "amount": fixed[symbol], "cut_revision": info["revision"],
                 "proof": info["proof"], "authorized": authorized}
        determined.append(entry)
        if not authorized:
            unauthorized.append(f"{region}@rev{info['revision']}")

    return {
        "audience": audience,
        "contract": CONTRACT_AGGREGATE,
        "proof": request["proof"],
        "currency": currency,
        "cut_revision": current_revision,
        "cut_basis": current_basis,
        "accounting_version": current_branch["version"],
        "slices": candidate,
        "rank": rank,
        "determined": determined,
        "unauthorized": unauthorized,
        "continuity": continuity_report,
        "safe": not unauthorized,
    }


def build_report(db, request):
    """Evaluation plus the advisory minimal-reduction plan."""
    report = evaluate(db, request)
    report["minimal_suppression"] = minimal_suppression(db, request)
    return report


def minimal_suppression(db, request):
    """Fewest *new* slices to drop so the stacked system stays within rights.

    Stored facts are fixed history and cannot be suppressed.  Brute-forced over the
    candidate subset space; the supported scope (≤4 regions, small reports) keeps this
    tiny.  Returns the lexicographically smallest minimal list of slice keys.
    """
    keys = [slice_["key"] for slice_ in request["slices"]]
    if len(keys) > 10:
        return []

    def safe_for(kept):
        kept_set = set(kept)
        reduced = dict(request)
        reduced["slices"] = [slice_ for slice_ in request["slices"] if slice_["key"] in kept_set]
        reduced["references"] = [ref for ref in request["references"]
                                if ref["slice"] in kept_set]
        report = evaluate(db, reduced)
        return report["safe"]

    for size in range(0, len(keys) + 1):
        best = None
        for kept in _combinations(keys, size):
            if safe_for(list(kept)):
                removed = sorted(key for key in keys if key not in set(kept))
                candidate_removed = tuple(removed)
                if best is None or candidate_removed < best:
                    best = candidate_removed
        if best is not None:
            return list(best)
    return keys


def _combinations(items, size):
    if size == 0:
        yield ()
        return
    for index, item in enumerate(items):
        for tail in _combinations(items[index + 1:], size - 1):
            yield (item, *tail)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def open_audience(db, args):
    require(isinstance(args, dict), "expected command arguments")
    require("audience" in args, "missing argument: audience")
    identity = token(args["audience"])
    contract = args.get("contract", CONTRACT_AGGREGATE)
    require(contract == CONTRACT_AGGREGATE, "unsupported audience contract")
    require(not db.execute("SELECT 1 FROM audiences WHERE id=?", (identity,)).fetchone(),
            "audience already opened")
    seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM audiences").fetchone()[0]
    db.execute("INSERT INTO audiences VALUES (?,?,?)", (identity, contract, seq))
    return {"audience": identity, "contract": contract}


def grant_detail(db, args):
    keys(args, ("grant", "audience", "proof", "authority", "regions", "expires"))
    identity = token(args["grant"])
    audience = token(args["audience"])
    proof_id = token(args["proof"])
    authority = token(args["authority"])
    require(authority in AUTHORITIES, "authority cannot approve region details")
    require(db.execute("SELECT 1 FROM audiences WHERE id=?", (audience,)).fetchone(),
            "unknown audience")
    raw_regions = args["regions"]
    require(isinstance(raw_regions, list) and raw_regions, "detail grant requires regions")
    regions = [token(region) for region in raw_regions]
    require(len(regions) == len(set(regions)) and len(regions) <= MAX_REGIONS,
            "detail grant scope is at most four distinct regions")
    expires = integer(args["expires"], 1)
    proof, _branch, _amounts = cut_view(db, proof_id)
    require(not db.execute("SELECT 1 FROM detail_grants WHERE id=?", (identity,)).fetchone(),
            "detail grant already exists")
    db.execute("INSERT INTO detail_grants VALUES (?,?,?,?,?,?,?,?)",
               (identity, audience, proof_id, authority, encode(regions),
                proof["revision"], proof["source_basis"], expires))
    return {"grant": identity, "audience": audience, "authority": authority,
            "authority_label": AUTHORITIES[authority], "regions": regions,
            "proof": proof_id, "cut_revision": proof["revision"], "expires": expires}


def analyze(db, args):
    request = parse_request(args)
    report = build_report(db, request)
    return {"analyzed": request["publication"], **report}


def publish(db, args):
    request = parse_request(args)
    identity = request["publication"]
    require(not db.execute("SELECT 1 FROM publications WHERE id=?", (identity,)).fetchone(),
            "publication already recorded")
    require(db.execute("SELECT 1 FROM audiences WHERE id=?", (request["audience"],)).fetchone(),
            "unknown audience")
    report = build_report(db, request)
    if not report["safe"]:
        raise Rejected("cumulative slices would uniquely determine unauthorized region "
                       f"amount(s) at the same cut: {', '.join(report['unauthorized'])}")
    body = {
        "publication": identity,
        "audience": request["audience"],
        "contract": report["contract"],
        "proof": request["proof"],
        "accounting_version": report["accounting_version"],
        "currency": request["currency"],
        "cut": {"revision": report["cut_revision"], "source_basis": report["cut_basis"]},
        "slices": [{"key": slice_["key"], "regions": slice_["regions"], "amount": slice_["amount"]}
                   for slice_ in report["slices"]],
        "continuity": report["continuity"],
        "disclosure": {"rank": report["rank"],
                       "determined": report["determined"]},
        "decision": "published",
    }
    db.execute("INSERT INTO publications VALUES (?,?,?,?,?,?,?,?,?)",
               (identity, request["audience"], request["proof"], request["currency"],
                report["cut_revision"], report["cut_basis"], "published",
                encode(body), encode(report)))
    for slice_ in report["slices"]:
        fact_id = f"{identity}.{slice_['key']}"
        require(not db.execute("SELECT 1 FROM published_facts WHERE id=?", (fact_id,)).fetchone(),
                "published fact identity already used")
        db.execute("""INSERT INTO published_facts VALUES (?,?,?,?,?,?,?,?,?,?)""",
                   (fact_id, identity, request["audience"], request["proof"],
                    request["currency"], report["cut_revision"], report["cut_basis"],
                    slice_["key"], encode(slice_["regions"]), slice_["amount"]))
    return {"publication": identity, "audience": request["audience"],
            "decision": "published", "proof": request["proof"],
            "currency": request["currency"], "cut_revision": report["cut_revision"],
            "slices": body["slices"], "continuity": report["continuity"],
            "determined": report["determined"]}


def read_publication(db, args):
    keys(args, ("publication",))
    row = one(db, "SELECT * FROM publications WHERE id=?", (token(args["publication"]),))
    return json.loads(row["body"])


def verify_publication(db, args):
    keys(args, ("publication",))
    identity = token(args["publication"])
    row = one(db, "SELECT * FROM publications WHERE id=?", (identity,))
    body = json.loads(row["body"])
    proof, _branch, amounts = cut_view(db, row["proof"])
    require(proof["source_basis"] == row["cut_basis"], "publication cut basis mismatch")
    checked = []
    verified = True
    for slice_ in body["slices"]:
        recomputed = sum(region_amount(amounts, region, row["currency"])
                         for region in slice_["regions"])
        match = recomputed == slice_["amount"]
        verified = verified and match
        checked.append({"key": slice_["key"], "regions": slice_["regions"],
                        "stored": slice_["amount"], "recomputed": recomputed, "match": match})
    return {"publication": identity, "verified": verified, "proof": row["proof"],
            "cut_revision": row["cut_revision"], "currency": row["currency"], "slices": checked}


def inspect(db):
    return {table: rows(db, "SELECT * FROM " + table + " ORDER BY " + order)
            for table, order in (
                ("audiences", "id"),
                ("detail_grants", "id"),
                ("publications", "id"),
                ("published_facts", "publication,slice_key"))}


COMMANDS = {"audience": open_audience, "grant": grant_detail, "analyze": analyze,
            "publish": publish, "read": read_publication, "verify": verify_publication}
