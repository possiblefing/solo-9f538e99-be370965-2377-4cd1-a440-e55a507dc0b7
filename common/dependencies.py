"""Service dependency graph and downstream impact tracking.

A dependency edge ``upstream -> downstream`` means the downstream service
relies on the upstream one: while an upstream fault *round* is firing, every
service reachable through the graph is treated as impacted by that round.

Design notes
------------
* The graph is kept acyclic: a new edge that would close a loop (including a
  self loop) is rejected before it is stored.
* Impact state is derived, never ad-hoc mutated. Every mutating operation
  (event ingestion in ``service``, edge add/remove here) calls
  :func:`reconcile_impacts` **inside its own write transaction**, so the
  persisted impacts always come from the same committed snapshot as the
  change that caused them.
* A firing round stays an impact as long as *any* dependency path reaches the
  target. Removing one edge while another path survives changes nothing;
  removing the last path ends the row with ``dependency_removed``; the source
  round recovering ends it with ``recovered``. Ended rows are kept for later
  inspection and a later re-impact inserts a fresh row whose
  ``first_affected_at`` is independent of the previous one.
"""
from __future__ import annotations

import sqlite3
import time
from typing import Any, Optional

from .db import transaction
# Reuse the core reject type so both HTTP runners already map it to 409.
from .service import Reject

END_RECOVERED = "recovered"
END_DEPENDENCY_REMOVED = "dependency_removed"


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def validate_edge(payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise Reject("invalid_payload", "dependency body must be a JSON object")
    upstream = payload.get("upstream")
    downstream = payload.get("downstream")
    if not isinstance(upstream, str) or not upstream.strip():
        raise Reject("invalid_payload", "upstream must be a non-empty string")
    if not isinstance(downstream, str) or not downstream.strip():
        raise Reject("invalid_payload", "downstream must be a non-empty string")
    if upstream == downstream:
        raise Reject("cyclic_dependency", "a service cannot depend on itself")
    return {"upstream": upstream, "downstream": downstream}


# --------------------------------------------------------------------------- #
# Graph helpers (call inside a transaction)
# --------------------------------------------------------------------------- _adjacency
def _adjacency(conn: sqlite3.Connection) -> dict[str, list[str]]:
    rows = conn.execute("SELECT upstream, downstream FROM dependencies").fetchall()
    graph: dict[str, list[str]] = {}
    for row in rows:
        graph.setdefault(row["upstream"], []).append(row["downstream"])
    return graph


def _has_path(graph: dict[str, list[str]], start: str, goal: str) -> bool:
    """Directed reachability from ``start`` to ``goal``."""
    seen: set[str] = set()
    stack = [start]
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(graph.get(node, ()))
    return False


def _reachable_downstreams(graph: dict[str, list[str]], source: str) -> set[str]:
    """Every service reachable from ``source`` along dependency edges.

    The graph is guaranteed acyclic, but the ``seen`` guard keeps the walk
    bounded regardless.
    """
    reached: set[str] = set()
    stack = list(graph.get(source, ()))
    while stack:
        node = stack.pop()
        if node in reached:
            continue
        reached.add(node)
        stack.extend(graph.get(node, ()))
    return reached


# --------------------------------------------------------------------------- #
# Impact reconciliation (the heart of the feature)
# --------------------------------------------------------------------------- #
def reconcile_impacts(conn: sqlite3.Connection, now: float) -> dict:
    """Bring stored impacts in line with the current graph and firing rounds.

    Must be called *inside* an open write transaction (it does not open one
    itself) so callers atomically commit "their change + its impact result".

    Expected active impacts are, for every firing alert (source, round), one
    row per reachable downstream target. Existing active rows that remain
    expected are left untouched (so ``first_affected_at`` never moves); rows
    that are no longer expected are closed with the appropriate reason and
    missing rows are inserted. Ended rows are never rewritten.
    """
    graph = _adjacency(conn)
    firing = conn.execute(
        "SELECT fingerprint, round FROM alerts WHERE status='firing'"
    ).fetchall()

    expected: dict[tuple[str, str, int], float] = {}
    for row in firing:
        for target in _reachable_downstreams(graph, row["fingerprint"]):
            # Deterministic insert timestamp for all rows of this reconciliation.
            expected[(target, row["fingerprint"], row["round"])] = now

    active_rows = conn.execute(
        "SELECT id, target, source, round FROM impacts WHERE ended_at IS NULL"
    ).fetchall()
    active_keys = {(r["target"], r["source"], r["round"]): r["id"] for r in active_rows}

    opened = 0
    for (target, source, round_no), ts in expected.items():
        if (target, source, round_no) not in active_keys:
            # A partial unique index guards against duplicate active rows; a
            # collision here would be a logic bug rather than a user error.
            conn.execute(
                "INSERT INTO impacts(target, source, round, first_affected_at) "
                "VALUES (?,?,?,?)",
                (target, source, round_no, ts),
            )
            opened += 1

    ended = 0
    for (target, source, round_no), row_id in active_keys.items():
        if (target, source, round_no) in expected:
            continue
        reason = END_RECOVERED
        source_row = conn.execute(
            "SELECT status FROM alerts WHERE fingerprint=? AND round=?",
            (source, round_no),
        ).fetchone()
        if source_row is not None and source_row["status"] == "firing":
            # The round is still firing: the impact ended because no edge path
            # from the source to this target remains.
            reason = END_DEPENDENCY_REMOVED
        conn.execute(
            "UPDATE impacts SET ended_at=?, end_reason=? WHERE id=?",
            (now, reason, row_id),
        )
        ended += 1

    return {"opened": opened, "ended": ended}


# --------------------------------------------------------------------------- #
# Dependency mutations
# --------------------------------------------------------------------------- #
def add_dependency(conn: sqlite3.Connection, payload: Any,
                   now: Optional[float] = None) -> dict:
    edge = validate_edge(payload)
    now = time.time() if now is None else now
    upstream, downstream = edge["upstream"], edge["downstream"]

    with transaction(conn):
        existing = conn.execute(
            "SELECT 1 FROM dependencies WHERE upstream=? AND downstream=?",
            (upstream, downstream),
        ).fetchone()
        if existing is not None:
            # Idempotent: re-adding the same edge changes no state at all.
            return {"result": "duplicate_replayed", "edge": edge,
                    "impact_changes": {"opened": 0, "ended": 0}}

        graph = _adjacency(conn)
        # Adding upstream -> downstream creates a cycle iff downstream can
        # already reach upstream through existing edges.
        if _has_path(graph, downstream, upstream):
            raise Reject(
                "cyclic_dependency",
                f"refusing {upstream} -> {downstream}: it would create a "
                "dependency cycle",
            )

        conn.execute(
            "INSERT INTO dependencies(upstream, downstream, created_at) VALUES (?,?,?)",
            (upstream, downstream, now),
        )
        changes = reconcile_impacts(conn, now)

    return {"result": "added", "edge": edge, "impact_changes": changes}


def remove_dependency(conn: sqlite3.Connection, payload: Any,
                      now: Optional[float] = None) -> dict:
    edge = validate_edge(payload)
    now = time.time() if now is None else now
    upstream, downstream = edge["upstream"], edge["downstream"]

    with transaction(conn):
        cur = conn.execute(
            "DELETE FROM dependencies WHERE upstream=? AND downstream=?",
            (upstream, downstream),
        )
        if cur.rowcount == 0:
            return {"result": "not_found", "edge": edge,
                    "impact_changes": {"opened": 0, "ended": 0}}
        changes = reconcile_impacts(conn, now)

    return {"result": "removed", "edge": edge, "impact_changes": changes}


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #
def list_dependencies(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT upstream, downstream, created_at FROM dependencies "
        "ORDER BY upstream, downstream"
    ).fetchall()
    return [dict(r) for r in rows]


def list_impacts(conn: sqlite3.Connection, limit: int = 500) -> list[dict]:
    """Impact history, active rows first then newest history first.

    ``active`` is a derived convenience flag for the UI; the persisted state
    stays purely in ``ended_at`` / ``end_reason``.
    """
    rows = conn.execute(
        "SELECT target, source, round, first_affected_at, ended_at, end_reason "
        "FROM impacts ORDER BY (ended_at IS NOT NULL), "
        "COALESCE(ended_at, first_affected_at) DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    result = []
    for r in rows:
        item = dict(r)
        item["active"] = item["ended_at"] is None
        result.append(item)
    return result
