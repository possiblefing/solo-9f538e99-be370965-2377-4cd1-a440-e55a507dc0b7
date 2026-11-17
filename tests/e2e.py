"""End-to-end key-path tests using the stdlib runner (no third-party deps).

Run:  python3 -m tests.e2e
Both services are started in-process on real HTTP ports with isolated SQLite
databases; assertions cover every rule from the requirements.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from runner.http_runner import run_alert_service, run_notifier_service  # noqa: E402

ALERT_PORT = 18080
NOTIFIER_PORT = 18081
BASE = f"http://127.0.0.1:{ALERT_PORT}"
NOTIFIER = f"http://127.0.0.1:{NOTIFIER_PORT}"


def http(method: str, url: str, body=None, expect=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode())
            status = resp.status
    except urllib.error.HTTPError as exc:
        payload = json.loads(exc.read().decode())
        status = exc.code
    if expect is not None:
        assert status == expect, f"{method} {url} -> {status} (want {expect}): {payload}"
    return status, payload


def wait_until(desc, predicate, timeout=10.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for: {desc} (last={last!r})")


def alert_status(fp):
    _, data = http("GET", f"{BASE}/api/alerts")
    for a in data["alerts"]:
        if a["fingerprint"] == fp:
            return a
    return None


def outbox_rows(fp):
    _, data = http("GET", f"{BASE}/api/notifications")
    return [n for n in data["notifications"] if n["fingerprint"] == fp]


def received_nos():
    _, data = http("GET", f"{NOTIFIER}/api/notifications")
    return {n["notification_no"]: n for n in data["notifications"]}


def wait_delivered(fp, expected_count, timeout=10.0):
    def check():
        rows = sorted(outbox_rows(fp), key=lambda r: r["id"])
        if len(rows) != expected_count:
            return None
        return rows if all(r["status"] == "delivered" for r in rows) else None
    return wait_until(f"{fp} {expected_count} delivered", check, timeout)


# --------------------------------------------------------------------------- #
# Dependency / impact helpers
# --------------------------------------------------------------------------- #
def add_dep(upstream, downstream, expect=200):
    return http("POST", f"{BASE}/api/dependencies",
                {"upstream": upstream, "downstream": downstream}, expect=expect)


def remove_dep(upstream, downstream, expect=200):
    return http("DELETE", f"{BASE}/api/dependencies",
                {"upstream": upstream, "downstream": downstream}, expect=expect)


def dep_edges():
    _, data = http("GET", f"{BASE}/api/dependencies")
    return {(d["upstream"], d["downstream"]) for d in data["dependencies"]}


def impact_rows():
    _, data = http("GET", f"{BASE}/api/impacts")
    return data["impacts"]


def active_impacts():
    """Map (target, source, round) -> active impact row."""
    return {(i["target"], i["source"], i["round"]): i
            for i in impact_rows() if i["active"]}


def history_for(target, source, round_no):
    return [i for i in impact_rows()
            if i["target"] == target and i["source"] == source
            and i["round"] == round_no]


class E2ETestCase(unittest.TestCase):
    tmpdir: str
    alert_server = None
    notifier_server = None

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="alert-e2e-")
        os.environ["ALERT_DB_PATH"] = os.path.join(cls.tmpdir, "alerts.db")
        os.environ["NOTIFIER_DB_PATH"] = os.path.join(cls.tmpdir, "notifier.db")
        os.environ["NOTIFIER_URL"] = NOTIFIER
        os.environ["WORKER_INTERVAL_SECONDS"] = "0.1"
        cls.notifier_server = run_notifier_service("127.0.0.1", NOTIFIER_PORT)
        cls.alert_server = run_alert_service("127.0.0.1", ALERT_PORT)
        wait_until("services healthy", lambda: (
            http("GET", f"{BASE}/health")[0] == 200
            and http("GET", f"{NOTIFIER}/health")[0] == 200
        ))

    @classmethod
    def tearDownClass(cls):
        cls.alert_server.stop_event.set()
        cls.alert_server.shutdown()
        cls.alert_server.server_close()
        cls.notifier_server.shutdown()
        cls.notifier_server.server_close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_01_health_and_pages(self):
        self.assertEqual(http("GET", f"{BASE}/health", expect=200)[1]["service"],
                         "alert-console")
        self.assertEqual(http("GET", f"{NOTIFIER}/health", expect=200)[1]["service"],
                         "local-notifier")
        for url in (f"{BASE}/", f"{NOTIFIER}/"):
            with urllib.request.urlopen(url, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b"text/html", resp.headers["Content-Type"].encode())
        with urllib.request.urlopen(f"{BASE}/static/app.js", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn(b"javascript", resp.headers["Content-Type"].encode())
        with urllib.request.urlopen(f"{NOTIFIER}/static/notifier.js", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
        # path traversal must not escape the static directory (403 or 404 both safe)
        traversal_status, _ = http("GET", f"{BASE}/static/../../common/config.py")
        self.assertIn(traversal_status, (403, 404))

    def test_02_basic_firing_recovery_and_lost_receipt(self):
        fp = "svc/basic"
        s, r1 = http("POST", f"{BASE}/api/events",
                     {"fingerprint": fp, "seq": 1, "kind": "firing", "summary": "cpu high"},
                     expect=200)
        self.assertEqual(r1["result"], "accepted")
        self.assertEqual(r1["alert"]["status"], "firing")
        self.assertEqual(r1["alert"]["round"], 1)

        # identical replay keeps the same result, creates nothing new
        s, r2 = http("POST", f"{BASE}/api/events",
                     {"fingerprint": fp, "seq": 1, "kind": "firing", "summary": "cpu high"},
                     expect=200)
        self.assertEqual(r2["result"], "duplicate_replayed")

        # same seq different body -> rejected
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 1, "kind": "firing", "summary": "changed text"},
             expect=409)

        # recovery
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 2, "kind": "recovery", "summary": "cpu back"},
             expect=200)
        self.assertEqual(alert_status(fp)["status"], "recovered")

        # stale seq cannot rewrite state
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 2, "kind": "firing", "summary": "late trigger"},
             expect=409)
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 1, "kind": "recovery", "summary": "old recovery"},
             expect=409)
        self.assertEqual(alert_status(fp)["status"], "recovered")

        rows = wait_delivered(fp, 2)
        kinds = [r["kind"] for r in rows]
        self.assertEqual(kinds, ["firing", "recovery"])

        # notifier: each number stored exactly once despite retried receipts
        recv = received_nos()
        firing_no = next(r["notification_no"] for r in rows if r["kind"] == "firing")
        rec_no = next(r["notification_no"] for r in rows if r["kind"] == "recovery")
        self.assertIn(firing_no, recv)
        self.assertIn(rec_no, recv)
        self.assertGreaterEqual(recv[firing_no]["attempts_seen"], 1)
        self.assertEqual(recv[firing_no]["status"], "accepted")
        # ordering on the receiver side: firing arrived before recovery
        self.assertLess(recv[firing_no]["first_seen_at"], recv[rec_no]["first_seen_at"])

        # outbox attempts show the lost receipt was retried with the same number
        firing_row = next(r for r in rows if r["kind"] == "firing")
        self.assertGreaterEqual(firing_row["attempts"], 2)

    def test_03_silence_parks_new_firing_but_recovery_still_notifies(self):
        fp = "svc/silenced"
        # fault announced before the maintenance window
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 1, "kind": "firing", "summary": "disk full"},
             expect=200)
        wait_delivered(fp, 1)

        # enable silence
        _, sil = http("POST", f"{BASE}/api/silence",
                      {"duration_seconds": 30, "reason": "maintenance"}, expect=200)
        self.assertTrue(sil["active"])

        # new trigger during silence: alert updates, no notification enqueued
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 2, "kind": "firing", "summary": "disk fuller"},
             expect=200)
        a = alert_status(fp)
        self.assertEqual(a["status"], "firing")
        self.assertEqual(a["summary"], "disk fuller")
        time.sleep(0.3)
        self.assertEqual(len(outbox_rows(fp)), 1)

        # recovery of an already-announced fault MUST still be notified
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 3, "kind": "recovery", "summary": "disk ok"},
             expect=200)
        rows = wait_delivered(fp, 2)
        self.assertEqual([r["kind"] for r in rows], ["firing", "recovery"])

        # receiver shows both; no extra firing notification appeared
        recv = received_nos()
        self.assertEqual(
            sorted(k for k in recv if k.startswith(fp)),
            sorted(r["notification_no"] for r in rows),
        )
        http("DELETE", f"{BASE}/api/silence", expect=200)

    def test_04_silence_expiry_replays_only_still_firing_unannounced(self):
        fp = "svc/parked"
        http("POST", f"{BASE}/api/silence",
             {"duration_seconds": 1, "reason": "short window"}, expect=200)

        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 1, "kind": "firing", "summary": "latency"},
             expect=200)
        # also a second fingerprint that recovers during the silence
        fp2 = "svc/parked-recovered"
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp2, "seq": 1, "kind": "firing", "summary": "temp spike"},
             expect=200)
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp2, "seq": 2, "kind": "recovery", "summary": "spike gone"},
             expect=200)

        time.sleep(0.3)
        # nothing announced yet: fp2 recovered without ever being notified,
        # so it must never produce a notification for that round
        self.assertEqual(outbox_rows(fp), [])
        self.assertEqual(outbox_rows(fp2), [])

        # wait for the silence to expire and the worker sweep to release it
        rows = wait_delivered(fp, 1, timeout=8)
        self.assertEqual(rows[0]["kind"], "firing")
        time.sleep(0.3)
        self.assertEqual(outbox_rows(fp2), [], "recovered-during-silence round stays unannounced")

    def test_05_retrigger_after_recovery_is_a_new_round(self):
        fp = "svc/rounds"
        for seq, kind, text in [
            (1, "firing", "round1 fire"),
            (2, "recovery", "round1 rec"),
            (3, "firing", "round2 fire"),
            (4, "recovery", "round2 rec"),
        ]:
            http("POST", f"{BASE}/api/events",
                 {"fingerprint": fp, "seq": seq, "kind": kind, "summary": text}, expect=200)

        a = alert_status(fp)
        self.assertEqual(a["round"], 2)
        self.assertEqual(a["status"], "recovered")
        rows = wait_delivered(fp, 4)
        self.assertEqual([(r["round"], r["kind"]) for r in rows],
                         [(1, "firing"), (1, "recovery"), (2, "firing"), (2, "recovery")])
        # notification numbers are unique per round/kind
        self.assertEqual(len({r["notification_no"] for r in rows}), 4)

    def test_06_per_fingerprint_ordering_under_loss(self):
        fp = "svc/order"
        for seq, kind, text in [
            (1, "firing", "f1"),
            (2, "recovery", "r1"),
            (3, "firing", "f2"),
        ]:
            http("POST", f"{BASE}/api/events",
                 {"fingerprint": fp, "seq": seq, "kind": kind, "summary": text}, expect=200)
        rows = wait_delivered(fp, 3)
        self.assertEqual([r["kind"] for r in rows], ["firing", "recovery", "firing"])
        recv = received_nos()
        # Receiver first-seen timestamps must follow the outbox (id) order.
        times = [recv[r["notification_no"]]["first_seen_at"] for r in rows]
        self.assertEqual(times, sorted(times))

    def test_07_invalid_payloads(self):
        # stdlib runner maps validation rejects to 409; the FastAPI app uses
        # Pydantic and answers 422 for the same malformed input.
        http("POST", f"{BASE}/api/events", {"seq": 1, "kind": "firing", "summary": "x"},
             expect=409)
        http("POST", f"{BASE}/api/events",
             {"fingerprint": "x", "seq": -1, "kind": "firing", "summary": "x"}, expect=409)
        http("POST", f"{BASE}/api/events",
             {"fingerprint": "x", "seq": 1, "kind": "explode", "summary": "x"}, expect=409)
        http("POST", f"{BASE}/api/silence", {"duration_seconds": -3}, expect=422)

    def test_08_restart_does_not_lose_or_reorder(self):
        # Persist a partially delivered outbox, restart both servers, verify
        # everything converges with no duplicates on the receiver.
        fp = "svc/restart"
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 1, "kind": "firing", "summary": "before restart"},
             expect=200)
        wait_delivered(fp, 1)
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 2, "kind": "firing", "summary": "still firing text"},
             expect=200)  # same round refresh, no new notification

        before = received_nos()
        before_nos = {k: v["attempts_seen"] for k, v in before.items() if k.startswith(fp)}

        # restart both processes on the same database files
        self.alert_server.stop_event.set()
        self.alert_server.shutdown()
        self.alert_server.server_close()
        self.notifier_server.shutdown()
        self.notifier_server.server_close()
        time.sleep(0.2)
        type(self).notifier_server = run_notifier_service("127.0.0.1", NOTIFIER_PORT)
        type(self).alert_server = run_alert_service("127.0.0.1", ALERT_PORT)
        wait_until("services healthy after restart", lambda: (
            http("GET", f"{BASE}/health")[0] == 200
            and http("GET", f"{NOTIFIER}/health")[0] == 200
        ))

        # state survived
        self.assertEqual(alert_status(fp)["summary"], "still firing text")

        # post a recovery after restart; it must flow through and no duplicate
        # firing notification may be produced
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 3, "kind": "recovery", "summary": "after restart rec"},
             expect=200)
        rows = wait_delivered(fp, 2)
        self.assertEqual([r["kind"] for r in rows], ["firing", "recovery"])

        after = received_nos()
        for no, seen in before_nos.items():
            # the pre-restart notification number is still a single stored row
            self.assertIn(no, after)
            self.assertEqual(after[no]["first_seen_at"], before[no]["first_seen_at"])

        # a late, older trigger must not overwrite the recovered state
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 2, "kind": "firing", "summary": "late again"},
             expect=409)
        self.assertEqual(alert_status(fp)["status"], "recovered")

    # ------------------------------------------------------------------ #
    # Dependency impact tracking
    # ------------------------------------------------------------------ #
    def test_09_dependency_crud_and_cycle_rejection(self):
        a, b, c = "dep09/a", "dep09/b", "dep09/c"
        # self loop refused. The stdlib runner returns the error at top level;
        # the FastAPI app wraps the same code under {"detail": {...}}.
        status, body = add_dep(a, a, expect=409)
        self.assertEqual(body.get("error") or body["detail"]["error"],
                         "cyclic_dependency")
        # invalid payloads
        http("POST", f"{BASE}/api/dependencies", {"upstream": "", "downstream": b},
             expect=409)
        http("POST", f"{BASE}/api/dependencies", {"upstream": a}, expect=409)

        add_dep(a, b)
        add_dep(b, c)
        self.assertIn((a, b), dep_edges())
        self.assertIn((b, c), dep_edges())

        # c -> a would close the loop a -> b -> c -> a
        status, body = add_dep(c, a, expect=409)
        self.assertEqual(body.get("error") or body["detail"]["error"],
                         "cyclic_dependency")
        # nothing was stored, so the graph stays the same
        self.assertNotIn((c, a), dep_edges())

        # adding the same edge again is an idempotent no-op
        status, body = add_dep(a, b)
        self.assertEqual(body["result"], "duplicate_replayed")

        # deleting a missing edge reports not_found without side effects
        status, body = remove_dep(a, c)
        self.assertEqual(body["result"], "not_found")

        remove_dep(a, b)
        self.assertNotIn((a, b), dep_edges())
        self.assertIn((b, c), dep_edges())

    def test_10_multilevel_impact_and_recovery(self):
        db, cache, api, web = "dep10/db", "dep10/cache", "dep10/api", "dep10/web"
        add_dep(db, cache)
        add_dep(cache, api)
        add_dep(api, web)  # four-level chain

        # edges added before any fault: nothing active yet
        self.assertEqual(active_impacts(), {})

        # round 1 fires on the root: every transitive downstream is impacted
        http("POST", f"{BASE}/api/events",
             {"fingerprint": db, "seq": 1, "kind": "firing", "summary": "db down"},
             expect=200)
        active = active_impacts()
        for target in (cache, api, web):
            self.assertIn((target, db, 1), active)
        # the faulting service itself is not listed as its own downstream
        self.assertNotIn((db, db, 1), active)
        first_times = {k: v["first_affected_at"] for k, v in active.items()}

        # a mid-chain new edge while the round is firing extends the impact
        worker = "dep10/worker"
        add_dep(cache, worker)
        active = active_impacts()
        self.assertIn((worker, db, 1), active)
        # pre-existing first-affected timestamps never move
        for k, ts in first_times.items():
            self.assertEqual(active[k]["first_affected_at"], ts)

        # recovery of round 1 ends every impact with reason 'recovered'
        http("POST", f"{BASE}/api/events",
             {"fingerprint": db, "seq": 2, "kind": "recovery", "summary": "db back"},
             expect=200)
        self.assertEqual(active_impacts(), {})
        for target in (cache, api, web, worker):
            rows = history_for(target, db, 1)
            self.assertEqual(len(rows), 1)
            self.assertFalse(rows[0]["active"])
            self.assertEqual(rows[0]["end_reason"], "recovered")
            self.assertIsNotNone(rows[0]["ended_at"])

        # re-trigger = round 2 opens fresh impact rows with new first times
        http("POST", f"{BASE}/api/events",
             {"fingerprint": db, "seq": 3, "kind": "firing", "summary": "db down again"},
             expect=200)
        active = active_impacts()
        for target in (cache, api, web, worker):
            self.assertIn((target, db, 2), active)
            old = history_for(target, db, 1)[0]
            self.assertNotEqual(active[(target, db, 2)]["first_affected_at"],
                                old["first_affected_at"])
            # the ended round-1 row is still queryable
            self.assertEqual(len(history_for(target, db, 1)), 1)
        # cleanup so later tests start graph-clean
        remove_dep(cache, worker)

    def test_11_two_rounds_partial_recovery_and_alternate_paths(self):
        src, mid, dst = "dep11/src", "dep11/mid", "dep11/dst"
        add_dep(src, mid)
        add_dep(mid, dst)
        # direct alternate path src -> dst alongside src -> mid -> dst
        add_dep(src, dst)

        # round 1 fires
        http("POST", f"{BASE}/api/events",
             {"fingerprint": src, "seq": 1, "kind": "firing", "summary": "r1 fire"},
             expect=200)
        self.assertIn((dst, src, 1), active_impacts())
        self.assertIn((mid, src, 1), active_impacts())
        r1_first = active_impacts()[(dst, src, 1)]["first_affected_at"]

        # round 1 recovers, then round 2 fires: dst is impacted by both over time
        http("POST", f"{BASE}/api/events",
             {"fingerprint": src, "seq": 2, "kind": "recovery", "summary": "r1 rec"},
             expect=200)
        http("POST", f"{BASE}/api/events",
             {"fingerprint": src, "seq": 3, "kind": "firing", "summary": "r2 fire"},
             expect=200)
        active = active_impacts()
        self.assertNotIn((dst, src, 1), active)
        self.assertIn((dst, src, 2), active)
        r2_first = active[(dst, src, 2)]["first_affected_at"]
        self.assertNotEqual(r1_first, r2_first)
        # round-1 history stays queryable with its own first timestamp
        r1_hist = history_for(dst, src, 1)
        self.assertEqual(len(r1_hist), 1)
        self.assertEqual(r1_hist[0]["first_affected_at"], r1_first)
        self.assertEqual(r1_hist[0]["end_reason"], "recovered")

        # remove one path while round 2 still has another: impact must survive
        remove_dep(mid, dst)
        active = active_impacts()
        self.assertIn((dst, src, 2), active, "alternate path keeps the impact alive")
        self.assertEqual(active[(dst, src, 2)]["first_affected_at"], r2_first)
        # mid is still reached directly from src, so its impact survives too
        self.assertIn((mid, src, 2), active)

        # removing the last path ends round-2 impact with dependency_removed
        remove_dep(src, dst)
        active = active_impacts()
        self.assertNotIn((dst, src, 2), active)
        r2_hist = history_for(dst, src, 2)
        self.assertEqual(len(r2_hist), 1)
        self.assertEqual(r2_hist[0]["end_reason"], "dependency_removed")
        self.assertEqual(r2_hist[0]["first_affected_at"], r2_first)
        # the round is still firing (only its reachability changed)
        self.assertEqual(alert_status(src)["status"], "firing")

        # re-adding an edge while the round stays firing re-opens a NEW row:
        # the old ended row remains and the new one gets its own first time
        add_dep(src, dst)
        active = active_impacts()
        self.assertIn((dst, src, 2), active)
        new_row = active[(dst, src, 2)]
        self.assertGreaterEqual(new_row["first_affected_at"], r2_first)
        self.assertEqual(len(history_for(dst, src, 2)), 2)

        # a second, independent source impacting the same target coexists
        other = "dep11/other"
        add_dep(other, dst)
        http("POST", f"{BASE}/api/events",
             {"fingerprint": other, "seq": 1, "kind": "firing", "summary": "other fire"},
             expect=200)
        active = active_impacts()
        self.assertIn((dst, src, 2), active)
        self.assertIn((dst, other, 1), active)

        # recovering one round closes only that round's rows
        http("POST", f"{BASE}/api/events",
             {"fingerprint": src, "seq": 4, "kind": "recovery", "summary": "r2 rec"},
             expect=200)
        active = active_impacts()
        self.assertNotIn((dst, src, 2), active)
        self.assertNotIn((mid, src, 2), active)
        self.assertIn((dst, other, 1), active)
        # dst's round-2 history now holds both end reasons: the first path
        # died with the edge, the re-opened row ended on recovery (the API
        # orders history newest-ended first, so compare as a multiset)
        dst_r2 = history_for(dst, src, 2)
        self.assertEqual(sorted(r["end_reason"] for r in dst_r2),
                         ["dependency_removed", "recovered"])
        # mid stayed reachable the whole time, so its only row ends recovered
        self.assertEqual([r["end_reason"] for r in history_for(mid, src, 2)],
                         ["recovered"])

    def test_12_dependency_changes_never_touch_notifications(self):
        fp = "dep12/svc"
        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 1, "kind": "firing", "summary": "fire"},
             expect=200)
        wait_delivered(fp, 1)
        before = {k: v for k, v in received_nos().items() if k.startswith(fp)}

        downstream = "dep12/down"
        add_dep(fp, downstream)
        remove_dep(fp, downstream)
        add_dep(fp, downstream)
        time.sleep(0.3)

        # the outbox and the receiver still hold exactly the one notification
        self.assertEqual(len(outbox_rows(fp)), 1)
        after = {k: v for k, v in received_nos().items() if k.startswith(fp)}
        self.assertEqual(set(before), set(after))
        for no in before:
            self.assertEqual(after[no]["first_seen_at"], before[no]["first_seen_at"])

        http("POST", f"{BASE}/api/events",
             {"fingerprint": fp, "seq": 2, "kind": "recovery", "summary": "rec"},
             expect=200)
        wait_delivered(fp, 2)

    def test_13_impacts_survive_restart(self):
        root, leaf = "dep13/root", "dep13/leaf"
        add_dep(root, leaf)
        http("POST", f"{BASE}/api/events",
             {"fingerprint": root, "seq": 1, "kind": "firing", "summary": "fire"},
             expect=200)
        key = (leaf, root, 1)
        self.assertIn(key, active_impacts())
        first_before = active_impacts()[key]["first_affected_at"]
        edges_before = dep_edges()

        self.alert_server.stop_event.set()
        self.alert_server.shutdown()
        self.alert_server.server_close()
        time.sleep(0.2)
        type(self).alert_server = run_alert_service("127.0.0.1", ALERT_PORT)
        wait_until("alert healthy after restart",
                   lambda: http("GET", f"{BASE}/health")[0] == 200)

        # graph, active impact and its original first-affected time all persist
        self.assertEqual(dep_edges(), edges_before)
        active = active_impacts()
        self.assertIn(key, active)
        self.assertEqual(active[key]["first_affected_at"], first_before)

        # ending the round after restart keeps the historical row
        http("POST", f"{BASE}/api/events",
             {"fingerprint": root, "seq": 2, "kind": "recovery", "summary": "rec"},
             expect=200)
        self.assertNotIn(key, active_impacts())
        hist = history_for(leaf, root, 1)
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["end_reason"], "recovered")
        self.assertEqual(hist[0]["first_affected_at"], first_before)

    def test_14_interleaved_events_and_edges_are_consistent(self):
        import threading

        # Deterministic single-threaded interleaving: every response must
        # already match the state its own transaction committed.
        root, a, b = "dep14/root", "dep14/a", "dep14/b"
        add_dep(root, a)
        http("POST", f"{BASE}/api/events",
             {"fingerprint": root, "seq": 1, "kind": "firing", "summary": "fire"},
             expect=200)
        self.assertIn((a, root, 1), active_impacts())

        add_dep(a, b)  # transitive impact appears immediately
        self.assertIn((b, root, 1), active_impacts())
        remove_dep(a, b)
        self.assertNotIn((b, root, 1), active_impacts())
        self.assertIn((a, root, 1), active_impacts())

        # Concurrent stress: disjoint service prefixes per thread, then verify
        # the stored impacts equal a recomputation from the committed graph.
        def worker(tid: int) -> None:
            p = f"dep14/t{tid}"
            r, x, y = f"{p}/r", f"{p}/x", f"{p}/y"
            add_dep(r, x)
            http("POST", f"{BASE}/api/events",
                 {"fingerprint": r, "seq": 1, "kind": "firing",
                  "summary": f"t{tid} fire"}, expect=200)
            add_dep(x, y)
            assert (y, r, 1) in active_impacts()
            remove_dep(x, y)
            assert (y, r, 1) not in active_impacts()
            assert (x, r, 1) in active_impacts()
            # a cyclic attempt must always be rejected under any interleaving
            status, _ = add_dep(x, r, expect=409)
            assert status == 409
            http("POST", f"{BASE}/api/events",
                 {"fingerprint": r, "seq": 2, "kind": "recovery",
                  "summary": f"t{tid} rec"}, expect=200)
            assert (x, r, 1) not in active_impacts()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
            self.assertFalse(t.is_alive(), "worker thread deadlocked")

        # Final invariant: no active impact may reference a recovered round or
        # a target that is no longer reachable through the committed graph.
        edges = dep_edges()
        graph: dict[str, list[str]] = {}
        for u, d in edges:
            graph.setdefault(u, []).append(d)

        def reachable(source: str) -> set[str]:
            seen, stack = set(), list(graph.get(source, ()))
            while stack:
                node = stack.pop()
                if node not in seen:
                    seen.add(node)
                    stack.extend(graph.get(node, ()))
            return seen

        firing = {a_["fingerprint"]: a_["round"]
                  for a_ in http("GET", f"{BASE}/api/alerts")[1]["alerts"]
                  if a_["status"] == "firing"}
        for key, row in active_impacts().items():
            target, source, round_no = key
            self.assertEqual(round_no, firing.get(source),
                             f"active impact {key} references a non-firing round")
            self.assertIn(target, reachable(source),
                          f"active impact {key} has no committed dependency path")
            self.assertIsNone(row["ended_at"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
