"""Joint planning for several pending displays with soft site and cloth reservations.

The scheduler first maximizes the number of displays that can actually be shown,
then, among every plan attaining that count, maximizes the total estimated
retention probability. Accepted options are persisted as reservations that hold
site capacity and the physical cloth until an on-site review signs them or a
wind-driven reshuffle releases them.
"""
import json
from hashlib import sha256

from runtime.dispatch import canonical
from runtime.errors import BusinessError

from domain import position_ranking, shore_map, stage_handoffs
from domain.input import code, integer, rows, transition

MAX_DOCKETS = 10


def plan(conn, key):
    found = conn.execute("SELECT * FROM batch_plans WHERE code=?", (key,)).fetchone()
    if not found:
        raise BusinessError("Joint batch plan not found", 404)
    result = dict(found)
    result["scope"] = json.loads(result.pop("scope_json"))
    result["reservations"] = [dict(row) for row in conn.execute(
        "SELECT * FROM batch_reservations WHERE plan=? ORDER BY id", (key,),
    )]
    return result


def _docket_codes(data):
    entries = rows(data, "dockets", MAX_DOCKETS)
    keys = []
    for item in entries:
        if not isinstance(item, str):
            raise BusinessError("dockets entries must be docket identifiers", 400)
        keys.append(code({"docket": item}, "docket"))
    if len(set(keys)) != len(keys):
        raise BusinessError("A display can appear only once in a joint plan", 400)
    return keys


def _live_reservation(conn, docket):
    row = conn.execute(
        "SELECT plan FROM batch_reservations WHERE docket=? AND state='reserved' LIMIT 1",
        (docket,),
    ).fetchone()
    return row["plan"] if row else None


def _option_sets(conn, keys, as_of, limit, exclude_plan=None):
    """One ranked option table per waiting docket, with blocked reasons and snapshot."""
    tables = {}
    blocked = {}
    dockets = {}
    for key in keys:
        showing = position_ranking.docket(conn, key)
        dockets[key] = showing
        if showing["state"] != "waiting":
            raise BusinessError(f"{key} is not a waiting display")
        holder = _live_reservation(conn, key)
        if holder is not None and holder != exclude_plan:
            raise BusinessError(f"{key} already holds a live reservation from plan {holder}")
        accepted, reasons, checksum = position_ranking.candidates(
            conn, showing, as_of, exclude_plan=exclude_plan,
        )
        ranked = sorted(accepted, key=lambda item: (-item["score"], item["position"]))[:limit]
        for option in ranked:
            option["snapshot_token"] = checksum
        tables[key] = ranked
        if not ranked:
            blocked[key] = reasons
    return tables, blocked, dockets


def _peak_with(intervals, start, end, crowd):
    """Simultaneous-occupancy peak of a window if crowd were added on top."""
    deltas = {start: 0, end: 0}
    for onset, finish, amount in intervals:
        if finish <= start or onset >= end:
            continue
        onset, finish = max(start, onset), min(end, finish)
        deltas[onset] = deltas.get(onset, 0) + amount
        deltas[finish] = deltas.get(finish, 0) - amount
    deltas[start] += crowd
    deltas[end] -= crowd
    running = peak = 0
    for stamp in sorted(deltas):
        running += deltas[stamp]
        peak = max(peak, running)
    return peak


def _feasible(option, placement, dockets, conn):
    key = option["_docket"]
    showing = dockets[key]
    place = shore_map.point(conn, option["position"])
    intervals = shore_map.busy_intervals(conn, place["code"], showing["starts"], showing["ends"])
    intervals.extend(
        (dockets[d]["starts"], dockets[d]["ends"], dockets[d]["crowd"])
        for d, chosen in placement.items() if chosen["position"] == place["code"]
    )
    if _peak_with(intervals, showing["starts"], showing["ends"], showing["crowd"]) > place["capacity"]:
        return False
    # One physical cloth may never serve two displays inside the same joint batch.
    return not any(dockets[d]["cloth"] == showing["cloth"] for d in placement)


def _schedule(keys, tables, dockets, conn):
    """Exact branch-and-bound: maximize placed count, then total retention probability."""
    pending = sorted(keys, key=lambda key: (len(tables[key]), key))
    best = {"assignments": {}, "value": (-1, -1.0)}

    def search(index, placement, retention):
        if len(placement) + (len(pending) - index) < best["value"][0]:
            return
        if index == len(pending):
            value = (len(placement), round(retention, 9))
            if value > best["value"]:
                best["value"] = value
                best["assignments"] = dict(placement)
            return
        key = pending[index]
        for option in tables[key]:
            tagged = {**option, "_docket": key}
            if not _feasible(tagged, placement, dockets, conn):
                continue
            placement[key] = tagged
            search(index + 1, placement, retention + option["estimated_retention"])
            del placement[key]
        search(index + 1, placement, retention)  # leave this docket unplaced

    search(0, {}, 0.0)
    return best


def _persist(conn, plan_code, as_of, keys, tables, blocked, dockets, best, origin=None):
    checksum = sha256(canonical({
        "as_of": as_of,
        "scope": keys,
        "options": tables,
        "blocked": blocked,
    }).encode()).hexdigest()
    conn.execute(
        "INSERT INTO batch_plans(code,origin_plan,as_of,scope_json,placed_count,total_retention,"
        "snapshot,state) VALUES(?,?,?,?,?,?,?,'active')",
        (plan_code, origin, as_of, canonical(keys), best["value"][0], best["value"][1], checksum),
    )
    for key in keys:
        if key not in best["assignments"]:
            blocked.setdefault(key, {})["_unplaced"] = "no_capacity_under_joint_plan"
            continue
        chosen = best["assignments"][key]
        quote_code = f"{plan_code}-Q-{key}"
        option = {k: v for k, v in chosen.items() if k != "_docket"}
        conn.execute(
            "INSERT INTO reroute_quotes VALUES(?,?,?,?,?,?)",
            (quote_code, key, as_of, 15, chosen["snapshot_token"],
             canonical({"quote": quote_code, "docket": key, "as_of": as_of,
                        "options": [option], "blocked": {},
                        "snapshot": chosen["snapshot_token"]})),
        )
        conn.execute(
            "INSERT INTO batch_reservations(plan,docket,destination,cloth,bulletin,quote,chance,state) "
            "VALUES(?,?,?,?,?,?,?,'reserved')",
            (plan_code, key, chosen["position"], dockets[key]["cloth"],
             chosen["bulletin"], quote_code, chosen["estimated_retention"]),
        )
    transition(conn, plan_code, "batch-plan-issued", f"{best['value'][0]}/{len(keys)} placed")
    return plan(conn, plan_code)


def create_plan(conn, data):
    plan_code = code(data, "plan")
    as_of = integer(data, "as_of")
    limit = integer(data, "limit", minimum=1, maximum=15)
    keys = _docket_codes(data)
    tables, blocked, dockets = _option_sets(conn, keys, as_of, limit)
    best = _schedule(keys, tables, dockets, conn)
    return _persist(conn, plan_code, as_of, keys, tables, blocked, dockets, best)

def confirm_reservation(conn, data):
    """On-site review passes: convert one soft reservation into a formal signed slot."""
    plan_code = code(data, "plan")
    docket_key = code(data, "docket")
    row = conn.execute(
        "SELECT * FROM batch_reservations WHERE plan=? AND docket=? AND state='reserved'",
        (plan_code, docket_key),
    ).fetchone()
    if not row:
        raise BusinessError("No live reservation for this display in the named plan", 404)
    signature = code(data, "signature")
    witness = code(data, "witness")
    when = integer(data, "as_of")
    signed = stage_handoffs.sign(conn, {
        "signature": signature, "quote": row["quote"],
        "destination": row["destination"], "as_of": when, "witness": witness,
        "exclude_plan": plan_code,
    })
    conn.execute("UPDATE batch_reservations SET state='signed' WHERE id=?", (row["id"],))
    transition(conn, docket_key, "reservation-consigned", signature)
    return {"plan": plan_code, "docket": docket_key, **signed, "reservation_state": "signed"}


def reshuffle(conn, data):
    """New wind invalidates placements: re-plan unsigned displays, keep signed ones."""
    old_code = code(data, "plan")
    new_code = code(data, "new_plan")
    as_of = integer(data, "as_of")
    limit = integer(data, "limit", minimum=1, maximum=15)
    current = plan(conn, old_code)
    if current["state"] != "active":
        raise BusinessError("Only an active plan can be reshuffled")
    signed = [row for row in current["reservations"] if row["state"] == "signed"]
    signed_keys = {row["docket"] for row in signed}
    # Scope includes dockets that could not be placed last time (no reservation row).
    scope = [key for key in current["scope"] if key not in signed_keys]
    # Release the soft reservations first, inside this transaction: unsigned displays
    # must not be blocked by their own stale holds while the new plan is computed.
    conn.execute("UPDATE batch_plans SET state='superseded' WHERE code=?", (old_code,))
    conn.execute(
        "UPDATE batch_reservations SET state='released' WHERE plan=? AND state='reserved'",
        (old_code,),
    )
    for row in current["reservations"]:
        if row["state"] == "reserved":
            transition(conn, row["docket"], "reservation-released", new_code)
    # Signed displays keep their confirmed slots and their mounted cloths untouched.
    tables, blocked, dockets = _option_sets(conn, scope, as_of, limit, exclude_plan=old_code)
    best = _schedule(scope, tables, dockets, conn)
    result = _persist(conn, new_code, as_of, scope, tables, blocked, dockets, best, origin=old_code)
    result["kept_signatures"] = [
        {"docket": row["docket"], "destination": row["destination"]} for row in signed
    ]
    return result


def overview(conn, data):
    return plan(conn, code(data, "plan"))
