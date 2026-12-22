#!/usr/bin/env python3
"""Fixture checks for loop.py (spec docs/specs/conductor.md, Checks table). Every model session is
the stub `claude` in ../fixtures; every repo, HOME and state root is a temp dir. Time is
compressed: the supervisor's 60 s heartbeat is 0.05 s here. Run: python3 test_loop.py"""

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import time
import http.server
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "fixtures"))
import harness  # noqa: E402
import loop as L  # noqa: E402
import programme as P  # noqa: E402

COUNTER = []  # (programme, runs blocked with no exception attempt), printed at the end


class Base(unittest.TestCase):
    def setUp(self):
        self.fx = harness.Fixture()

    def tearDown(self):
        COUNTER.append((self.id().split(".")[-1], self.counter()))
        self.fx.close()

    def init(self, runs, **kw):
        P.transact("prog", "init", {"programme": P.normalise("prog", self.fx.plan(runs, **kw))})

    def prog(self):
        return P.open_programme("prog")

    def drive(self, until, timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            L.tick()
            if until(self.prog()):
                return self.prog()
            time.sleep(0.05)
        self.fail(f"timed out; programme:\n{P.render(self.prog())}\n{json.dumps(self.prog()['attempts'], indent=1)[:3000]}")

    def rn(self, p, rid):
        return next(r for r in p["runs"] if r["id"] == rid)

    def kinds(self, p, run=None):
        out = {}
        for a in p.get("attempts", {}).values():
            if run is None or a.get("run") == run:
                out[a["kind"]] = out.get(a["kind"], 0) + 1
        return out

    def counter(self):
        try:
            return L.report(self.prog())["blocked_without_exception_attempt"]
        except P.Refused:
            return []

    def first_rev(self, pred):
        for ln in (self.fx.root / "prog" / "events.ndjson").read_text().splitlines():
            e = json.loads(ln)
            if pred(e["state"]):
                return e["rev"]
        return None

    def done(self, p):
        return p["status"] == "done"


class Loop(Base):
    def test_two_independent_runs_and_session_count(self):
        os.environ["STUB_FULL_GUARD"] = "1"  # this one fixture runs every git hook wrapper too
        self.init([("a", ["1"], []), ("b", ["2"], [])])
        L.tick()
        p = self.prog()
        self.assertEqual({self.rn(p, "a")["status"], self.rn(p, "b")["status"]}, {"running"},
                         "both start in the same tick")
        p = self.drive(self.done)
        a, b = self.rn(p, "a"), self.rn(p, "b")
        self.assertEqual((a["status"], b["status"]), ("landed", "landed"))
        self.assertEqual(self.fx.git("rev-parse", "main"), b["landed_sha"])
        self.assertTrue(L.is_ancestor(self.fx.repo, a["landed_sha"], b["landed_sha"]))
        second = b["attempts"]["land"][-1]
        log = (self.fx.root / "prog" / "attempts" / f"{second}.log").read_text()
        self.assertIn(f"land base {a['landed_sha']}", log, "the second landing gates the combined tree")
        # No exceptions: sessions = N run attempts + N landings + 1 close-out, nothing else.
        self.assertEqual(self.kinds(p), {"run": 2, "landing": 2, "close-out": 1})
        self.assertEqual(len(self.fx.lines("sessions.ndjson")), 5)
        # Cleanup: only the main checkout is left, and only main as a branch.
        self.assertEqual(len(L.worktrees(self.fx.repo)), 1)
        self.assertEqual(self.fx.git("for-each-ref", "refs/heads", "--format=%(refname:short)"), "main")
        self.assertEqual(self.fx.git("status", "--porcelain"), "")
        self.assertTrue(all(r["cleanup"]["left"] == [] for r in p["runs"]))
        self.assertTrue((self.fx.stub / "xagent.log").exists(), "a wave bubble was posted")
        pk = json.loads((self.fx.root / "prog" / "events" / "close-out.json").read_text())
        self.assertEqual([x["on_default"] and x["reviewed"] for x in pk["landed"]], [True, True])
        self.assertEqual(pk["push"][0]["allowed"], True)

    def test_dependant_starts_only_after_landing(self):
        self.init([("a", ["1"], []), ("b", ["2"], ["a"])])
        p = self.drive(self.done)
        landed = self.first_rev(lambda s: self.rn(s, "a")["status"] == "landed")
        started = self.first_rev(lambda s: self.rn(s, "b")["status"] == "running")
        self.assertIsNotNone(landed)
        self.assertGreater(started, landed)
        self.assertEqual(self.rn(p, "b")["status"], "landed")

    def test_markdown_leases_released_on_landing_and_abandon(self):
        """Area C: a run's leases outlive its attempts and go only after landed_sha is on main;
        an abandon-leases decision frees a run that never lands."""
        ds = str(HERE.parent.parent / "driver" / "driver_state.py")
        repo = str(self.fx.repo)

        def claim(rid, *tickets):
            return subprocess.run([sys.executable, ds, "claim-tickets", *tickets, "--repo", repo,
                                   "--run-id", rid, "--run-dir", "/x", "--branch", f"driver/{rid}"],
                                  capture_output=True).returncode

        def held():
            return json.loads(subprocess.run([sys.executable, ds, "leases", "--repo", repo],
                                             capture_output=True, text=True).stdout)
        self.init([("a", ["1"], [])])
        L.tick()
        rid = Path(self.rn(self.prog(), "a")["run_dir"]).name
        self.assertEqual(claim(rid, "1"), 0)
        self.assertEqual(claim("other", "9"), 0)
        # A held claims lock: the landing goes ahead, but cleanup is not recorded (the leases would
        # leak); a later tick, with the lock free, releases them and records it.
        _, lock = L.D._claims_paths(repo)
        hold = L.D._flock(repo, "driver-claims", 0, path=lock)
        wait, L.LEASE_WAIT = L.LEASE_WAIT, 0.05
        try:
            self.drive(lambda p: self.rn(p, "a")["status"] == "landed")
            L.tick()
            self.assertIsNone(self.rn(self.prog(), "a").get("cleanup"), "no cleanup while leases are held")
            self.assertIn(rid, held()["1"]["run_id"])
        finally:
            hold.close()
            L.LEASE_WAIT = wait
        self.drive(lambda p: self.rn(p, "a")["status"] == "landed" and self.rn(p, "a").get("cleanup"))
        self.assertEqual(set(held()), {"9"}, "the landed run's lease is freed, no other")
        L.release_leases({"repo": repo, "run_dir": "/runs/other", "leases_abandoned": True})
        self.assertEqual(held(), {})

    def dead_run_with_leases(self, decision):
        """Run a is `running` with no attempt (its session died) and holds a lease; a stall event
        on it goes to a real exception attempt (the stub), which decides `decision`. Returns the
        lease reader. No further tick runs after the decision, so the caller sees its state."""
        ds = str(HERE.parent.parent / "driver" / "driver_state.py")
        repo = str(self.fx.repo)
        self.init([("a", ["1"], [])])
        P.transact("prog", "set", {"target": "a", "status": "running", "fields": {"run_dir": "/runs/rid-a"}})
        subprocess.run([sys.executable, ds, "claim-tickets", "1", "--repo", repo, "--run-id", "rid-a",
                        "--run-dir", "/x", "--branch", "driver/rid-a"], check=True, capture_output=True)
        self.fx.scenario({"decide": {"stall": decision}})
        P.transact("prog", "event", {"kind": "stall", "run": "a"})
        L.tick()  # spawns the exception attempt; the stub session decides the event
        end = time.time() + 20
        while time.time() < end and self.prog()["events"][0]["status"] in ("pending", "running"):
            time.sleep(0.05)
        self.assertEqual(self.kinds(self.prog(), "a").get("exception"), 1)
        return lambda: json.loads(subprocess.run([sys.executable, ds, "leases", "--repo", repo],
                                                 capture_output=True, text=True).stdout or "{}")

    def close_outs(self):
        return [e for e in self.prog()["events"] if e["kind"] == "close-out"]

    def test_blocked_run_leases_released_before_close_out(self):
        held = self.dead_run_with_leases("block")
        _, lock = L.D._claims_paths(str(self.fx.repo))
        hold = L.D._flock(str(self.fx.repo), "driver-claims", 0, path=lock)
        wait, L.LEASE_WAIT = L.LEASE_WAIT, 0.05
        try:
            L.tick()
            self.assertEqual(self.close_outs(), [], "no close-out while a blocked run holds leases")
            self.assertIsNone(self.rn(self.prog(), "a").get("leases_released"))
        finally:
            hold.close()
            L.LEASE_WAIT = wait
        self.assertIn("1", held())
        p = self.drive(self.done)
        self.assertEqual(held(), {})
        self.assertTrue(self.rn(p, "a")["leases_released"])
        self.assertEqual(len(self.close_outs()), 1)

    def test_abandon_leases_on_dead_running_run_blocks_it(self):
        held = self.dead_run_with_leases("abandon-leases")
        a = self.rn(self.prog(), "a")
        self.assertEqual((a["status"], a["blocked_reason"]), ("blocked", "abandoned, leases released"))
        p = self.drive(self.done)
        self.assertEqual(held(), {})
        self.assertEqual(self.rn(p, "a")["status"], "blocked")
        self.assertEqual(len(self.close_outs()), 1)

    def test_red_landing_gate(self):
        self.fx.scenario({"runs": {"a": {"land": "red"}}, "decide": {"land-failed": "retry-land"}})
        self.init([("a", ["1"], []), ("b", ["2"], []), ("c", ["3"], ["a"])])
        p = self.drive(self.done, timeout=60)
        a, b, c = (self.rn(p, x) for x in "abc")
        self.assertEqual((a["status"], b["status"], c["status"]), ("blocked", "landed", "waiting"))
        self.assertEqual(self.kinds(p, "a").get("exception"), P.EXCEPTION_CAP, "tried before the cap blocked it")
        self.assertIn("cap reached", a["blocked_reason"])
        pk = json.loads((self.fx.root / "prog" / "events" / "close-out.json").read_text())
        self.assertEqual([x["run"] for x in pk["blocked"]], ["a"])
        self.assertEqual(pk["waiting_on_blocked"], ["c"])

    def test_loop_killed_between_spawning_and_supervisor(self):
        self.init([("a", ["1"], [])])
        real = L.spawn

        def die(*_):
            raise SystemExit("loop killed")
        L.spawn = die
        try:
            with self.assertRaises(SystemExit):
                L.tick()
        finally:
            L.spawn = real
        p = self.prog()
        self.assertEqual([a["status"] for a in p["attempts"].values()], ["spawning"])
        L.tick(now=time.time() + 200)  # past the 2 min spawning window
        p = self.prog()
        st = sorted(a["status"] for a in p["attempts"].values())
        self.assertEqual(st.count("lost"), 1)
        self.assertEqual(sum(s in L.LIVE for s in st), 1, "exactly one new attempt")
        self.assertEqual(p["events"], [], "a never-started attempt raises no stall")
        p = self.drive(self.done)
        self.assertEqual(self.kinds(p), {"run": 2, "landing": 1, "close-out": 1})

    def test_supervisor_killed_mid_run_resumes(self):
        self.fx.scenario({"runs": {"a": {"sleep": {"2": 30}}}})
        self.init([("a", ["1", "2"], [])])
        p = self.drive(lambda p: any(b["ticket"] == "1" for b in self.fx.lines("builds.ndjson"))
                       and any(a["status"] == "running" and a.get("child") for a in p["attempts"].values()))
        sup = next(a for a in p["attempts"].values() if a["status"] == "running")["supervisor"]["pid"]
        os.kill(sup, signal.SIGKILL)
        p = self.drive(self.done)
        self.assertEqual([e["kind"] for e in p["events"]], ["stall", "close-out"])
        self.assertEqual(self.kinds(p), {"run": 2, "exception": 1, "landing": 1, "close-out": 1})
        builds = [b["ticket"] for b in self.fx.lines("builds.ndjson")]
        self.assertEqual(sorted(builds), ["1", "2"], "no landed ticket re-built")
        self.assertEqual(self.rn(p, "a")["status"], "landed")
        self.assertEqual(len(L.worktrees(self.fx.repo)), 1, "locks left by the killed supervisor were released")

    def test_two_ticks_race_one_event(self):
        self.init([("a", ["1"], [])])
        P.transact("prog", "event", {"kind": "needs", "run": "a", "detail": "x"})
        procs = [subprocess.Popen([sys.executable, str(HERE / "loop.py")], stdout=subprocess.DEVNULL)
                 for _ in range(2)]
        for x in procs:
            x.wait(timeout=30)
        L.tick()
        L.tick()
        p = self.prog()
        self.assertEqual(self.kinds(p).get("exception"), 1)
        self.drive(lambda p: p["events"][0]["status"] == "decided")

    def test_leftover_findings(self):
        self.fx.scenario({"runs": {"a": {"findings": ["P3 tidy the helper", "needs-judgement: rename X?"]}}})
        self.init([("a", ["1"], [])])
        p = self.drive(self.done)
        texts = [x["text"] for x in p["leftovers"]]
        self.assertTrue(any("P3 tidy the helper" in t for t in texts), texts)
        self.assertTrue(any("rename X?" in t for t in texts), texts)
        pk = json.loads((self.fx.root / "prog" / "events" / "close-out.json").read_text())
        self.assertEqual(len(pk["leftovers"]), 2, "every finding appears in the closing brief")

    def test_three_hour_worker_call_no_stall(self):
        # 3 h at a 60 s heartbeat is 180 beats; at 0.02 s a beat that is 3.6 s of live child.
        os.environ["CONDUCTOR_HEARTBEAT_S"] = "0.02"
        self.fx.scenario({"runs": {"a": {"sleep": {"1": 3.6}}}})
        self.init([("a", ["1"], [])])
        p = self.drive(self.done)
        self.assertEqual([e["kind"] for e in p["events"]], ["close-out"], "no stall event")
        self.assertNotIn("exception", self.kinds(p))

    def test_landing_without_review_is_not_reviewed(self):
        self.fx.scenario({"runs": {"a": {"land": "no-review"}}})
        self.init([("a", ["1"], [])])
        p = self.drive(self.done)
        a = self.rn(p, "a")
        self.assertEqual((a["status"], a["reviewed"]), ("landed", False))
        self.assertIn("needs-judgement", [e["kind"] for e in p["events"]])
        pk = json.loads((self.fx.root / "prog" / "events" / "close-out.json").read_text())
        self.assertFalse(pk["push"][0]["allowed"], "C8: no /push without a review record")

    def test_caps_count_other_launchers(self):
        self.init([("a", ["1"], [])])
        runs = self.fx.home / ".config" / "jobs" / "runs"
        runs.mkdir(parents=True)
        for n in range(3):
            (runs / f"{n}.json").write_text(json.dumps({"pid": os.getpid(), "kind": "x", "lanes": ["other"]}))
        L.tick()
        self.assertEqual(self.rn(self.prog(), "a")["status"], "waiting", "3 live poller runs fill the machine")
        for n in range(3):
            (runs / f"{n}.json").unlink()
        L.tick()
        self.assertEqual(self.rn(self.prog(), "a")["status"], "running")

    def test_owner_repo_lane_counts_for_its_repo(self):
        self.init([("a", ["1"], [])])
        runs = self.fx.home / ".config" / "jobs" / "runs"
        runs.mkdir(parents=True)
        lane = "owner/" + L.repo_name(str(self.fx.repo))
        for n in range(L.MAX_REPO):
            (runs / f"{n}.json").write_text(json.dumps({"pid": os.getpid(), "kind": "x", "lanes": [lane]}))
        self.assertEqual(L.live_load(None)[1].get(L.repo_name(str(self.fx.repo))), L.MAX_REPO)
        L.tick()
        self.assertEqual(self.rn(self.prog(), "a")["status"], "waiting", "owner/repo lanes fill the repo cap")

    def test_leftover_to_a_run_reaches_that_run(self):
        self.init([("a", ["1"], []), ("b", ["2"], ["a"])])
        P.transact("prog", "event", {"kind": "needs", "run": "a"})
        P.transact("prog", "set", {"target": "event:1", "status": "running", "fields": {"attempt": "x"}})
        P.transact("prog", "decide", {"event": 1, "decision": "leftover", "text": "fix X", "to": "b"})
        p = self.drive(self.done)
        b = self.rn(p, "b")
        self.assertEqual(json.loads((Path(b["run_dir"]) / "programme-run.json").read_text())["leftovers"], ["fix X"])
        self.assertIn(p["leftovers"][0]["consumed"], p["attempts"])
        pk = json.loads((self.fx.root / "prog" / "events" / "close-out.json").read_text())
        self.assertNotIn("fix X", [x["text"] for x in pk["leftovers"]], "consumed by run b")
        never = L.close_out_packet({"id": "q", "label": "q", "runs": [],
                                    "leftovers": [{"text": "late", "to": "b"}]}, self.fx.root)
        self.assertEqual([x["text"] for x in never["leftovers"]], ["late"], "an unconsumed one is listed")

    def test_packet_offers_only_valid_decisions(self):
        self.init([("a", ["1"], [])])
        for st in ("running", "finished", "landing", "landed"):
            P.transact("prog", "set", {"target": "a", "status": st})
        p = P.transact("prog", "event", {"kind": "needs-judgement", "run": "a"})
        pk = L.packet_for(p, p["events"][0], self.fx.root)
        self.assertEqual(pk["decisions"], ["leftover <text> --to <run-id|closing>"])

    def test_cleanup_spares_unrelated_branch_at_merged_commit(self):
        self.init([("a", ["1"], [])])
        real = L.cleanup

        def plant(pid, r, root):  # an unrelated branch at a commit on the run's own (merged) work
            self.fx.git("branch", "keep-me", r["finished_tip"])
            return real(pid, r, root)
        L.cleanup = plant
        try:
            p = self.drive(self.done)
        finally:
            L.cleanup = real
        self.assertNotIn("keep-me", self.rn(p, "a")["cleanup"]["branches"])
        self.assertEqual(sorted(self.fx.git("for-each-ref", "refs/heads", "--format=%(refname:short)").split()),
                         ["keep-me", "main"], "only the run's recorded branches were deleted")

    def test_pause_after_read_starts_nothing(self):
        self.init([("a", ["1"], [])])
        real = P.transact

        def racing(pid, op, args, root=None):  # a pause lands between step()'s read and the start op
            if op.startswith("loop-start-"):
                real(pid, "set", {"target": "programme", "status": "paused"}, root)
            return real(pid, op, args, root)
        P.transact = racing
        try:
            L.tick()
        finally:
            P.transact = real
        p = self.prog()
        self.assertEqual((p["status"], self.rn(p, "a")["status"]), ("paused", "waiting"))
        self.assertEqual(p.get("attempts", {}), {}, "no session was spawned")
        for op in ("loop-start-run", "loop-start-land", "loop-start-event"):
            with self.assertRaises(P.Refused, msg=op):
                P.OPS[op](json.loads(json.dumps(p)), {"run": "a", "event": "1", "attempt": {}})

    def _cleanup_with(self, plant_files):
        self.init([("a", ["1"], [])])
        real = L.cleanup

        def plant(pid, r, root):
            for w in L.worktrees(self.fx.repo)[1:]:
                plant_files(Path(w["path"]))
            return real(pid, r, root)
        L.cleanup = plant
        try:
            return self.drive(self.done)
        finally:
            L.cleanup = real

    def test_cleanup_keeps_worktree_with_real_env_file(self):
        p = self._cleanup_with(lambda w: (w / ".env.local").write_text("SECRET=1\n"))
        left = self.rn(p, "a")["cleanup"]["left"]
        self.assertTrue(left and all(".env.local" in x for x in left), left)
        kept = L.worktrees(self.fx.repo)[1:]
        self.assertTrue(kept and all((Path(w["path"]) / ".env.local").exists() for w in kept))
        self.assertTrue(all(L.rev(self.fx.repo, w["branch"]) for w in kept if w.get("branch")), "branch kept")
        self.assertTrue(any(x.get("source") == "cleanup" for x in p["leftovers"]), "listed for the close-out")

    def test_cleanup_removes_worktree_with_only_symlinks_and_caches(self):
        src = self.fx.tmp / "env-src"
        src.write_text("SECRET=1\n")
        mods = self.fx.tmp / "mods"
        mods.mkdir()

        def plant(w):
            (w / ".env.local").symlink_to(src)
            (w / "node_modules").symlink_to(mods)
            (w / ".next" / "cache").mkdir(parents=True)
            (w / ".next" / "cache" / "x").write_text("x")
            (w / "__pycache__").mkdir()
            (w / "__pycache__" / "m.cpython-312.pyc").write_text("x")
        p = self._cleanup_with(plant)
        self.assertEqual(self.rn(p, "a")["cleanup"]["left"], [])
        self.assertEqual(len(L.worktrees(self.fx.repo)), 1)
        self.assertTrue(src.exists(), "the symlink target is untouched")

    def test_unresolved_event_holds_the_landing(self):
        self.fx.scenario({"runs": {"a": {"findings": ["needs-judgement: rename X?"]}}})
        self.init([("a", ["1"], [])])
        p = self.drive(self.done)
        decided = self.first_rev(lambda s: any(e["kind"] == "needs-judgement" and e["status"] == "decided"
                                               for e in s["events"]))
        landing = self.first_rev(lambda s: self.rn(s, "a")["status"] == "landing")
        self.assertIsNotNone(decided)
        self.assertGreater(landing, decided, "the landing starts only after the event is decided")
        self.assertEqual(self.rn(p, "a")["status"], "landed")

    def test_announce_records_only_after_zero_exit(self):
        self.init([("a", ["1"], [])])
        p = self.prog()
        p["runs"][0]["status"] = "landed"  # a wave boundary in memory only
        fail = self.fx.tmp / "xagent-fail"
        fail.write_text("#!/bin/sh\nexit 3\n")
        fail.chmod(0o755)
        for tool in (str(self.fx.tmp / "no-such-xagent"), str(fail)):
            os.environ["CONDUCTOR_XAGENT"] = tool
            L.announce("prog", p, None)
            self.assertNotIn("announced", self.prog(), f"{tool}: not recorded")
        os.environ["CONDUCTOR_XAGENT"] = str(self.fx.tmp / "xagent-ask")
        L.announce("prog", p, None)
        self.assertEqual(self.prog()["announced"], {"landed": 1, "blocked": 0, "blocked_ids": []})

    def test_announce_links_the_board_card_or_the_file(self):
        self.init([("a", ["1"], [])])
        p = self.prog()
        p["runs"][0]["status"] = "landed"
        log = self.fx.stub / "xagent.log"
        os.environ["CONDUCTOR_BOARD_URL"] = "http://127.0.0.1:9/wip"  # nothing listens: board down
        L.announce("prog", p, None)
        self.assertIn(f"--link {P._paths(None, 'prog')[0]}", log.read_text())
        status = [200]

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(h):
                h.send_response(status[0])
                h.send_header("Location", "/login")
                h.end_headers()

            def log_message(h, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        board_root = L.BOARD_ROOT
        try:
            os.environ["CONDUCTOR_BOARD_URL"] = f"http://127.0.0.1:{srv.server_port}/wip"
            fallback = str(P._paths(None, "prog")[0])
            self.assertEqual(L.bubble_link("prog", None), fallback)  # a root the board does not read
            L.BOARD_ROOT = P.state_root(None)
            self.assertEqual(L.bubble_link("prog", None), f"{os.environ['CONDUCTOR_BOARD_URL']}#programme/prog")
            status[0] = 307  # unauthenticated: redirected to sign-in, so the file wins
            self.assertEqual(L.bubble_link("prog", None), fallback)
        finally:
            L.BOARD_ROOT = board_root
            srv.shutdown()
            os.environ.pop("CONDUCTOR_BOARD_URL")

    def test_wave_note_names_runs_that_need_you(self):
        p = {"label": "L", "runs": [{"id": "a", "status": "landed"},
                                    {"id": "b", "status": "blocked", "blocked_reason": "needs data"},
                                    {"id": "c", "status": "blocked", "blocked_reason": "gate g failed: after run b is blocked"}]}
        self.assertEqual(L.wave_note(p, {"landed": 1, "blocked": 2}),
                         "L: 1/3 landed. Needs you: b. 1 more waits on it. Run /conductor status for the reasons")
        p["runs"][1]["status"] = "waiting"
        self.assertEqual(L.wave_note(p, {"landed": 1, "blocked": 1}),
                         "L: 1/3 landed. 1 more waits on failed gates. Run /conductor status for the reasons")


class Gates(Base):
    """Human gates. The stub brief-deliver (../fixtures) posts nothing; 30 s of listener life is 0.3 s."""

    def setUp(self):
        super().setUp()
        os.environ.update(CONDUCTOR_BRIEF_DELIVER=str(harness.HERE / "brief-deliver"),
                          CONDUCTOR_GATE_ALIVE_S="0.3")
        self.brief = self.fx.tmp / "briefs" / "gate.html"
        self.brief.parent.mkdir()
        self.brief.write_text("<html>gate</html>\n")
        self.answer = self.brief.with_name("gate.responses.json")

    def init_gate(self, runs, after, before, modes):
        self.fx.scenario({"brief": modes})
        plan = self.fx.plan(runs)
        plan["gates"] = [{"id": "g", "after": after, "before": before, "brief": str(self.brief)}]
        P.transact("prog", "init", {"programme": P.normalise("prog", plan)})

    def gate(self, p):
        return p["gates"][0]

    def calls(self):
        return self.fx.lines("brief-deliver.ndjson")

    def test_gate_pauses_and_resumes_on_the_answer_file(self):
        self.answer.write_text("{}")  # an old answer file, older than the delivery: never counts
        os.utime(self.answer, (time.time() - 3600, time.time() - 3600))
        self.init_gate([("a", ["1"], []), ("b", ["2"], [])], ["a"], ["b"], ["listen"])
        p = self.drive(lambda p: self.gate(p)["status"] == "delivered")
        self.assertEqual(self.rn(p, "a")["status"], "landed", "delivered only after its `after` run landed")
        for _ in range(5):
            L.tick()
            time.sleep(0.1)
        p = self.prog()
        self.assertEqual((self.gate(p)["status"], self.rn(p, "b")["status"]), ("delivered", "waiting"))
        self.answer.write_text(json.dumps({"answers": {}}))
        p = self.drive(self.done)
        self.assertEqual((self.gate(p)["status"], self.rn(p, "b")["status"]), ("answered", "landed"))
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0]["argv"], [str(self.brief)])
        listener = p["attempts"][self.gate(p)["attempt"]]
        self.assertEqual((listener["kind"], listener["status"]), ("command", "exited"), "listener stopped")

    def test_notice_only_never_resumes(self):
        self.init_gate([("a", ["1"], [])], [], ["a"], ["notice"])
        p = self.drive(self.done)
        g = self.gate(p)
        self.assertEqual((g["status"], g["expired"]), ("failed", P.EXCEPTION_CAP + 1))
        self.assertEqual(self.rn(p, "a")["status"], "blocked")
        self.assertNotIn("run", self.kinds(p), "a notice alone never starts the guarded run")
        self.assertEqual(len(self.calls()), P.EXCEPTION_CAP + 1, "one fresh delivery per expiry")
        ev = [e.get("decision") for e in p["events"] if e["kind"] == "gate-expired"]
        self.assertEqual(ev, ["redeliver", "redeliver", "block"])
        log = (self.fx.root / "prog" / "attempts" / f"{g['attempt']}.log").read_text()
        self.assertIn("ANSWER", log)

    def test_listener_dies_at_start_three_tries_then_failed(self):
        # A `die` listener exits at once, but "lived" runs from supervisor start, so interpreter
        # startup on a busy machine outlived the 0.3 s window and the death read as an expiry.
        # An hour-long window makes every death "at start" with no timing race.
        os.environ["CONDUCTOR_GATE_ALIVE_S"] = "3600"
        self.init_gate([("a", ["1"], [])], [], ["a"], ["die"])
        p = self.drive(self.done)
        g, a = self.gate(p), self.rn(p, "a")
        self.assertEqual((g["status"], g["tries"], len(self.calls())), ("failed", 3, 3))
        self.assertEqual(a["status"], "blocked")
        self.assertIn("gate g failed", a["blocked_reason"])
        pk = json.loads((self.fx.root / "prog" / "events" / "close-out.json").read_text())
        self.assertEqual([b["run"] for b in pk["blocked"]], ["a"], "named in the closing brief")

    def test_expired_listener_is_redelivered_and_the_answer_resumes(self):
        self.init_gate([("a", ["1"], [])], [], ["a"], ["expire", "answer"])
        p = self.drive(self.done)
        g = self.gate(p)
        self.assertEqual((g["status"], g["expired"], len(self.calls())), ("answered", 1, 2))
        self.assertEqual(self.rn(p, "a")["status"], "landed")
        self.assertEqual([e.get("decision") for e in p["events"] if e["kind"] == "gate-expired"], ["redeliver"])

    def test_blocked_after_run_fails_the_gate_and_close_out_fires(self):
        self.fx.scenario({"runs": {"a": {"land": "red"}}, "decide": {"land-failed": "block"}})
        plan = self.fx.plan([("a", ["1"], []), ("b", ["2"], [])])
        plan["gates"] = [{"id": "g", "after": ["a"], "before": ["b"], "brief": str(self.brief)}]
        P.transact("prog", "init", {"programme": P.normalise("prog", plan)})
        p = self.drive(self.done)
        g, b = self.gate(p), self.rn(p, "b")
        self.assertEqual((self.rn(p, "a")["status"], g["status"], b["status"]), ("blocked", "failed", "blocked"))
        self.assertIn("after run a is blocked", g["failed_reason"])
        self.assertIn("gate g failed", b["blocked_reason"])
        self.assertEqual(self.calls(), [], "no brief for a gate that can never open")
        self.assertEqual(sum(e["kind"] == "close-out" for e in p["events"]), 1)

    def test_expiry_counted_once_across_a_crash_before_redelivery(self):
        self.init_gate([("a", ["1"], [])], [], ["a"], ["expire", "answer"])
        real, crashed = L.deliver, []

        def crash(pid, p, root, g, replaces=None):  # the tick dies after the expiry write
            if g["status"] == "delivered" and not crashed:
                crashed.append(1)
                return p
            return real(pid, p, root, g, replaces)
        L.deliver = crash
        try:
            self.drive(lambda p: crashed)
        finally:
            L.deliver = real
        p = self.drive(self.done)
        g = self.gate(p)
        self.assertEqual((g["status"], g["expired"], len(self.calls())), ("answered", 1, 2))
        self.assertEqual(sum(e["kind"] == "gate-expired" for e in p["events"]), 1)

    def test_ticket_folder_is_read_when_the_run_starts(self):
        folder = self.fx.repo / "docs" / "plans" / "x" / "issues"
        self.init([("plan", ["1"], []), ("build", ["docs/plans/x/issues"], ["plan"])])
        folder.mkdir(parents=True)  # written after init, as a plan run would
        for n in ("02-b.md", "01-a.md", "notes.txt"):
            (folder / n).write_text("t")
        p = self.drive(self.done)
        b = self.rn(p, "build")
        self.assertEqual(json.loads((Path(b["run_dir"]) / "programme-run.json").read_text())["tickets"],
                         ["docs/plans/x/issues/01-a.md", "docs/plans/x/issues/02-b.md"], "relative to the repo")

    def test_empty_ticket_folder_raises_needs_and_never_starts(self):
        (self.fx.repo / "empty").mkdir()
        self.init([("build", [str(self.fx.repo / "empty")], [])])
        L.tick()
        p = self.prog()
        self.assertEqual(self.rn(p, "build")["status"], "waiting")
        ev = [e for e in p["events"] if e["kind"] == "needs" and e["run"] == "build"]
        self.assertEqual(len(ev), 1)
        self.assertIn("no .md tickets", ev[0].get("detail") or "")
        L.tick()
        self.assertEqual(len([e for e in self.prog()["events"] if e["kind"] == "needs"]), 1, "one event, not one per tick")

    def test_run_with_an_open_event_waits_even_when_its_tickets_appear(self):
        folder = self.fx.repo / "later"
        self.init([("build", [str(folder)], [])])
        L.tick()  # empty folder: a needs event is raised
        folder.mkdir()
        (folder / "01-a.md").write_text("t")
        p = self.prog()
        self.assertTrue(any(e["kind"] == "needs" and e["status"] != "decided" for e in p["events"]))
        L.start_runs("prog", p, None)
        self.assertEqual(self.rn(self.prog(), "build")["status"], "waiting", "no start beside an open event")

    def test_missing_ticket_folder_counts_as_empty(self):
        self.init([("build", ["docs/plans/never-written/issues"], [])])
        L.tick()
        p = self.prog()
        self.assertEqual(self.rn(p, "build")["status"], "waiting")
        self.assertEqual(len([e for e in p["events"] if e["kind"] == "needs" and e["run"] == "build"]), 1)
        self.assertEqual(L.resolve_tickets({"repo": "/r", "tickets": ["#3", "https://x/y/1", "/r/a.md"]}),
                         (["#3", "https://x/y/1", "/r/a.md"], []))

    def test_gate_with_no_brief_fails_its_runs(self):
        self.init_gate([("a", ["1"], [])], [], ["a"], ["listen"])
        path = self.fx.root / "prog" / "programme.json"
        state = json.loads(path.read_text())
        del state["gates"][0]["brief"]  # state written before validate required a brief
        path.write_text(json.dumps(state))
        p = self.drive(self.done)
        self.assertEqual((self.gate(p)["status"], self.rn(p, "a")["status"]), ("failed", "blocked"))
        self.assertEqual(self.calls(), [])

    def test_stuck_counts_a_failed_gate(self):
        p = {"runs": [{"id": "b", "status": "waiting"}, {"id": "c", "status": "waiting", "depends_on": ["b"]}],
             "gates": [{"id": "g", "status": "failed", "after": [], "before": ["b"]}]}
        self.assertTrue(L.stuck(p, p["runs"][0]) and L.stuck(p, p["runs"][1]))

    def answered_events(self, p):
        return [e for e in p["events"] if e["kind"] == "gate-answered"]

    def test_answer_is_read_before_release_and_proceed_releases(self):
        self.init_gate([("a", ["1"], [])], [], ["a"], ["answer"])
        p = self.drive(self.done)
        [e] = self.answered_events(p)
        self.assertEqual((e["gate"], e["decision"]), ("g", "proceed"))
        a = self.rn(p, "a")
        self.assertEqual(a["status"], "landed")
        run_rev = self.first_rev(lambda s: self.rn(s, "a")["status"] == "running")
        decided = self.first_rev(lambda s: any(x["kind"] == "gate-answered" and x["status"] == "decided"
                                               for x in s["events"]))
        self.assertLess(decided, run_rev, "the run starts only after the answer is decided")
        pk = json.loads((self.fx.root / "prog" / "events" / f"{e['id']}.json").read_text())
        self.assertEqual(pk["answers"], {"answers": {"q1": "approve"}})
        self.assertEqual(pk["decisions"], ["proceed", "deliver <abs path> --note <line>", "hold <run-id> <reason>"])

    def test_deliver_posts_once_across_ticks(self):
        self.init_gate([("a", ["1"], [])], [], ["a"], ["answer"])
        self.fx.scenario({"brief": ["answer"], "decide": {"gate-answered": "deliver-twice"}})
        p = self.drive(self.done)
        [e] = self.answered_events(p)
        out = str(self.fx.root / "prog" / "deliveries" / "handoff.md")
        self.assertEqual((e["decision"], e["tries"], e["deliveries"]),
                         ("proceed", 2, [{"path": out, "note": "Handoff for the gate"}]))
        posts = [x for x in (self.fx.stub / "xagent.log").read_text().splitlines() if out in x]
        self.assertEqual([x.split(" ", 1)[1] for x in posts], [f"--link={out} --note=Handoff for the gate"],
                         "posted once, never asked")
        self.assertEqual(self.rn(p, "a")["status"], "landed")

    def test_hold_blocks_until_release(self):
        self.init_gate([("a", ["1"], [])], [], ["a"], ["answer"])
        self.fx.scenario({"brief": ["answer"], "decide": {"gate-answered": "deliver+hold"}})
        p = self.drive(lambda p: any(e.get("decision") == "proceed" for e in self.answered_events(p)))
        for _ in range(5):
            L.tick()
            time.sleep(0.1)
        p = self.prog()
        a = self.rn(p, "a")
        self.assertEqual((a["status"], a["held"]), ("waiting", {"g": "stub: the answer defers this run's decision"}))
        self.assertNotIn("run", self.kinds(p, "a"), "a held run never starts")
        self.assertFalse(any(e["kind"] == "close-out" for e in p["events"]), "a held run is not stuck")
        self.assertIn("a held by gate g: stub: the answer defers", P.render(p))
        self.assertEqual(P.main(["release", "prog", "a"]), 0)
        self.assertEqual(P.main(["release", "prog", "a"]), 1, "release refuses a run that is not held")
        p = self.drive(self.done)
        self.assertEqual(self.rn(p, "a")["status"], "landed")

    def test_undecided_answer_is_held_at_the_cap(self):
        self.init_gate([("a", ["1"], [])], [], ["a"], ["answer"])
        self.fx.scenario({"brief": ["answer"], "decide": {"gate-answered": "none"}})
        p = self.drive(lambda p: any(e["status"] == "decided" for e in self.answered_events(p)))
        [e] = self.answered_events(p)
        self.assertEqual((e["decision"], e["tries"]), ("hold", P.EXCEPTION_CAP + 1))
        self.assertIn("undecided", self.rn(p, "a")["held"]["g"])

    def test_two_gates_hold_one_run_and_release_one_leaves_it_held(self):
        p = {"runs": [{"id": "a", "status": "waiting"}], "gates": [],
             "events": [{"id": 1, "kind": "gate-answered", "gate": "g1", "status": "running"},
                        {"id": 2, "kind": "gate-answered", "gate": "g2", "status": "running"}]}
        P.op_decide(p, {"event": 1, "decision": "hold", "target": "a", "reason": "pick a colour"})
        P.op_decide(p, {"event": 2, "decision": "hold", "target": "a", "reason": "pick a font"})
        self.assertEqual(p["runs"][0]["held"], {"g1": "pick a colour", "g2": "pick a font"})
        P.op_release(p, {"run": "a", "gate": "g1"})
        self.assertEqual(p["runs"][0]["held"], {"g2": "pick a font"}, "the other gate's hold stays")
        with self.assertRaises(P.Refused):
            P.op_release(p, {"run": "a", "gate": "g1"})
        P.op_release(p, {"run": "a"})
        self.assertNotIn("held", p["runs"][0])

    def test_unreadable_answers_leave_the_event_pending(self):
        self.init_gate([("a", ["1"], [])], [], ["a"], ["garbled"])
        p = self.drive(lambda p: self.gate(p)["status"] == "answered")
        for _ in range(5):
            L.tick()
            time.sleep(0.05)
        p = self.prog()
        [e] = self.answered_events(p)
        self.assertEqual((e["status"], e.get("tries", 0)), ("pending", 0), "no attempt decides it blind")
        self.assertFalse(any(x["kind"] == "exception" for x in p.get("attempts", {}).values()))
        self.assertEqual(self.rn(p, "a")["status"], "waiting")
        self.answer.write_text(json.dumps({"answers": {"q1": "approve"}}))  # the file reads now
        p = self.drive(self.done)
        self.assertEqual((self.answered_events(p)[0]["decision"], self.rn(p, "a")["status"]), ("proceed", "landed"))

    def test_deliver_refuses_a_path_never_posted(self):
        self.init_gate([("a", ["1"], [])], [], ["a"], ["answer"])
        self.fx.scenario({"brief": ["answer"], "decide": {"gate-answered": "none"}})
        p = self.drive(lambda p: any(e["status"] == "running" for e in self.answered_events(p)))
        eid = self.answered_events(p)[0]["id"]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = P.main(["decide", "prog", str(eid), "deliver", str(self.brief), "--note", "x"])
        self.assertEqual(rc, 1)
        self.assertIn("was not posted", err.getvalue())


class Asks(Base):
    """Runtime asks: a decision the run is not confident to take reaches the owner at once,
    the rest of the programme runs on, and the run resumes from the answer."""

    def setUp(self):
        super().setUp()
        os.environ.update(CONDUCTOR_BRIEF_DELIVER=str(harness.HERE / "brief-deliver"),
                          CONDUCTOR_GATE_ALIVE_S="0.3")

    def calls(self):
        return self.fx.lines("brief-deliver.ndjson")

    def test_ask_is_delivered_and_the_run_resumes_on_the_answer(self):
        self.fx.scenario({"runs": {"a": {"ask": "2", "findings": ["DECIDED: used the existing table, reversible"]}},
                          "brief": ["answer"]})
        self.init([("a", ["1", "2"], []), ("b", ["3"], [])])
        p = self.drive(self.done)
        a = self.rn(p, "a")
        self.assertEqual((a["status"], self.rn(p, "b")["status"]), ("landed", "landed"))
        asks = [g for g in p["gates"] if g.get("runtime")]
        self.assertEqual([(g["status"], g["before"], g["ticket"]) for g in asks], [("answered", ["a"], "2")])
        self.assertTrue(asks[0].get("consumed"), "the resume attempt consumed the answer")
        self.assertEqual(len(self.calls()), 1, "one brief for one ask")
        self.assertFalse(any(e["kind"] == "needs" for e in p["events"]), "an ask is not an exception")
        builds = [b["ticket"] for b in self.fx.lines("builds.ndjson") if b["run"] == "a"]
        self.assertEqual(builds, ["1", "2"], "ticket 1 built first, ticket 2 after the answer")
        self.assertIn("used the existing table", " ".join(x["text"] for x in p["leftovers"] if x.get("source") == "decision"))

    def test_unanswered_ask_holds_its_run_and_the_close_out(self):
        self.fx.scenario({"runs": {"a": {"ask": "1"}}, "brief": ["listen"]})
        self.init([("a", ["1"], []), ("b", ["2"], [])])
        p = self.drive(lambda p: self.rn(p, "b")["status"] == "landed"
                       and any(g.get("runtime") and g["status"] == "delivered" for g in p["gates"]))
        for _ in range(5):
            L.tick()
            time.sleep(0.1)
        p = self.prog()
        self.assertEqual(self.rn(p, "a")["status"], "waiting", "waits for the owner, not blocked")
        self.assertFalse(any(e["kind"] == "close-out" for e in p["events"]), "no close-out while an ask is open")


    def test_failed_ask_blocks_its_run_without_an_exception(self):
        self.fx.scenario({"runs": {"a": {"ask": "1"}}, "brief": ["die"]})
        self.init([("a", ["1", "2"], [])])
        p = self.drive(self.done)
        a = self.rn(p, "a")
        self.assertEqual(a["status"], "blocked")
        self.assertIn("failed", a["blocked_reason"])
        self.assertFalse(any(e["kind"] == "needs" for e in p["events"]))

    def test_ask_written_at_exit_is_registered_before_settle(self):
        L.ASK_SETTLE_S = 3600  # even a brand-new file counts once the attempt has ended
        try:
            self.fx.scenario({"runs": {"a": {"ask": "1"}}, "brief": ["answer"]})
            self.init([("a", ["1"], [])])
            p = self.drive(self.done)
        finally:
            L.ASK_SETTLE_S = 5
        self.assertEqual(self.rn(p, "a")["status"], "landed")
        self.assertFalse(any(e["kind"] == "needs" for e in p["events"]))


class NameMatchedCleanup(Base):
    """cleanup() removes `ticket/*-<run_id>` worktrees and branches that state.json does not record."""
    RID = "20261222T102125-demo-ab12"

    def make(self, rid=None, tickets=("01-aaaa", "02-bbbb", "03-cccc"), extra=None):
        rid = rid or self.RID
        fx, repo = self.fx, self.fx.repo
        rd = fx.tmp / "runs" / rid
        rd.mkdir(parents=True)
        (rd / "state.json").write_text("{}")  # an empty ticket list: nothing is recorded
        fx.git("branch", f"driver/{rid}")
        tip = fx.git("rev-parse", "main")
        names = [f"ticket/{t}-{rid}" for t in tickets]
        for i, b in enumerate(names):
            fx.git("worktree", "add", "-q", "-b", b, str(fx.tmp / f"wt{i}"), "main")
        if extra:
            wt = fx.tmp / "wt0"
            (wt / "extra.txt").write_text("x")
            fx.git("add", "-A", cwd=wt)
            fx.git("commit", "-q", "-m", "late", cwd=wt)
        r = {"id": "a", "repo": str(repo), "default_ref": "main", "landed_sha": tip, "finished_tip": tip,
             "run_dir": str(rd), "branch": f"driver/{rid}"}
        return r, names

    def run_cleanup(self, r, programmes=None):
        real = L.all_programmes
        L.all_programmes = lambda root: programmes if programmes is not None else [{"runs": [r]}]
        try:
            return L.cleanup("prog", r, self.fx.root)
        finally:
            L.all_programmes = real

    def branches(self):
        return set(self.fx.git("for-each-ref", "refs/heads", "--format=%(refname:short)").split())

    def test_removes_all_ticket_worktrees_and_branches(self):
        r, names = self.make()
        done = self.run_cleanup(r)
        self.assertEqual(done["left"], [])
        self.assertEqual(sorted(done["branches"]), sorted(names + [f"driver/{self.RID}"]))
        self.assertEqual(self.branches(), {"main"})
        self.assertEqual(len(L.worktrees(self.fx.repo)), 1)

    def test_ticket_with_commit_outside_finished_tip_is_left(self):
        r, names = self.make(extra=True)
        done = self.run_cleanup(r)
        self.assertTrue(any(x.startswith(names[0]) for x in done["left"]), done["left"])
        self.assertIn(names[0], self.branches())
        self.assertTrue((self.fx.tmp / "wt0").is_dir())
        self.assertNotIn(names[1], self.branches())

    def test_wrong_shape_run_id_removes_no_name_matched_branch(self):
        r, names = self.make(rid="foo")
        self.fx.git("branch", "ticket/x-bar-foo", "main")
        self.run_cleanup(r)
        self.assertTrue(set(names) | {"ticket/x-bar-foo"} <= self.branches())

    def test_run_id_shared_by_two_programmes_removes_no_name_matched_branch(self):
        r, names = self.make()
        twin = dict(r, id="b")
        self.run_cleanup(r, programmes=[{"runs": [r]}, {"runs": [twin]}])
        self.assertTrue(set(names) <= self.branches())

    def test_unreadable_programme_file_removes_no_name_matched_branch(self):
        r, names = self.make()
        bad = L.P.state_root(self.fx.root) / "other"
        bad.mkdir(parents=True)
        (bad / "programme.json").write_text("{not json")
        try:
            self.run_cleanup(r)
            self.assertTrue(set(names) <= self.branches())
            self.assertTrue((self.fx.tmp / "wt0").is_dir())
        finally:
            (bad / "programme.json").unlink()  # the fixture teardown reads every programme

    def test_same_run_id_in_another_repo_does_not_block(self):
        r, names = self.make()
        other = dict(r, repo=str(self.fx.tmp / "elsewhere"))
        self.run_cleanup(r, programmes=[{"runs": [r]}, {"runs": [other]}])
        self.assertEqual(self.branches(), {"main"})


class UniqueFiles(unittest.TestCase):
    """unique_files() judges rebuildable files by the cleanup skill's one list (prune_auto.is_artefact)."""

    def repo(self, files):
        import tempfile
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d, True)
        subprocess.run(["git", "init", "-q", d], check=True)
        for f in files:
            os.makedirs(os.path.dirname(os.path.join(d, f)), exist_ok=True)
            open(os.path.join(d, f), "w").write("x")
        return d

    def test_rebuildable_files_are_not_unique(self):
        d = self.repo([".husky/_/h", ".agent-surface/conformance.json", ".claude/rules/xcoach-front-desk.md"])
        self.assertEqual(L.unique_files(d), [])
        self.assertFalse(hasattr(L, "CACHE_DIRS"))

    def test_allowed_file_under_wholly_ignored_dir_is_not_unique(self):
        d = self.repo([".gitignore", ".claude/rules/xcoach-front-desk.md"])
        open(os.path.join(d, ".gitignore"), "w").write(".claude/\n")
        subprocess.run(["git", "-C", d, "add", ".gitignore"], check=True)
        self.assertEqual(L.unique_files(d), [])
        open(os.path.join(d, ".claude", "mine.md"), "w").write("x")
        self.assertEqual(L.unique_files(d), [".claude/mine.md"])

    def test_other_files_are_unique(self):
        d = self.repo([".scratch/shots/a.png"])
        self.assertEqual(L.unique_files(d), [".scratch/shots/a.png"])

    def test_failed_import_fails_closed(self):
        d = self.repo([".husky/_/h"])
        real = L._load_is_artefact
        L._load_is_artefact = lambda: None
        try:
            self.assertTrue(L.unique_files(d))
        finally:
            L._load_is_artefact = real


class Install(unittest.TestCase):
    def test_install_loop_dry_run(self):
        sh = HERE / "install-loop.sh"
        self.assertEqual(subprocess.run(["bash", "-n", str(sh)]).returncode, 0)
        import tempfile
        tmp = Path(tempfile.mkdtemp(prefix="install-loop-"))
        env = {**os.environ, "HOME": str(tmp), "PATH": f"{harness.HERE}:{os.environ['PATH']}"}
        r = subprocess.run(["bash", str(sh), "--dry-run"], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("<integer>60</integer>", r.stdout)
        self.assertIn("AbandonProcessGroup", r.stdout)
        self.assertIn("loop.py", r.stdout)
        self.assertFalse((tmp / "Library").exists(), "dry run writes nothing")
        plist = r.stdout[r.stdout.index("<?xml"):]
        (tmp / "x.plist").write_text(plist)
        if subprocess.run(["which", "plutil"], capture_output=True).returncode == 0:
            self.assertEqual(subprocess.run(["plutil", "-lint", str(tmp / "x.plist")],
                                            capture_output=True).returncode, 0)
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


class ApiErrorResume(Base):
    """A run attempt that ends with an API-error result and no finished.json is resumed, twice at most."""

    def ended(self, tail, n=1):
        """Start a run attempt on run a, end it, write `tail` as its log, settle it. Returns (programme, attempt)."""
        if n == 1:
            self.init([("a", ["1"], [])])
        rd = self.fx.tmp / f"rd{n}"
        rd.mkdir()
        P.transact("prog", "loop-start-run", {"run": "a", "run_dir": str(rd), "attempt": {
            "id": f"run-{n}", "kind": "run", "run": "a", "run_dir": str(rd), "default_branch": "main"}})
        P.transact("prog", "attempt-start", {"id": f"run-{n}", "supervisor": {"pid": 1, "pid_start": "x"},
                                             "session_id": f"sess-{n}", "ts": 1})
        P.transact("prog", "attempt-exit", {"id": f"run-{n}", "exit_code": 1, "reason": "exit", "ts": 2})
        adir = self.fx.root / "prog" / "attempts"
        adir.mkdir(exist_ok=True)
        (adir / f"run-{n}.log").write_text(tail)
        L.settle("prog", self.prog(), self.fx.root)
        return self.prog()

    def api(self, n=1, sid=None):
        return json.dumps({"type": "result", "terminal_reason": "api_error", "session_id": sid or f"sess-{n}"})

    def test_api_error_resumes_without_a_stall(self):
        p = self.ended("noise\n" + self.api() + "\n")
        r = self.rn(p, "a")
        self.assertEqual((p["events"], r["status"], r["api_retries"], r["resume_session_id"]),
                         ([], "waiting", 1, "sess-1"))

    def test_third_api_error_stalls(self):
        for n in (1, 2):
            p = self.ended(self.api(n), n)
            self.assertEqual(self.rn(p, "a")["api_retries"], n)
        p = self.ended(self.api(3), 3)
        self.assertEqual([e["kind"] for e in p["events"]], ["stall"])

    def test_other_tails_stall(self):
        tails = ['{"type":"result","terminal_reason":"completed","session_id":"sess-1"}\n',
                 self.api(1, "other") + "\n", "", "not json at all\n"]
        for t in tails:
            self.tearDown()
            self.setUp()
            p = self.ended(t)
            self.assertEqual([e["kind"] for e in p["events"]], ["stall"], t)
            self.assertNotIn("resume_session_id", self.rn(p, "a"))

    def test_never_started_retry_keeps_the_resume_id(self):
        p = self.ended(self.api())
        rd = self.fx.tmp / "rd2"
        rd.mkdir()
        P.transact("prog", "loop-start-run", {"run": "a", "run_dir": str(rd), "attempt": {
            "id": "run-2", "kind": "run", "run": "a", "run_dir": str(rd), "default_branch": "main",
            "created": 1, "supervisor": None}})
        self.assertNotIn("resume_session_id", self.rn(self.prog(), "a"))  # consumed by the start
        P.transact("prog", "attempt-lost", {"id": "run-2", "reason": "never started", "now": time.time() + 500})
        L.settle("prog", self.prog(), self.fx.root)
        r = self.rn(self.prog(), "a")
        self.assertEqual((r["status"], r["api_retries"], r["resume_session_id"]), ("waiting", 1, "sess-1"))

    def test_old_programme_without_api_retries_validates(self):
        self.init([("a", ["1"], [])])
        self.assertEqual(P.validate(self.prog()), [])
        self.assertNotIn("api_retries", self.rn(self.prog(), "a"))


if __name__ == "__main__":
    prog = unittest.main(exit=False)
    bad = [(n, c) for n, c in COUNTER if c]
    print(f"counter-metric: runs blocked with no exception attempt = {sum(len(c) for _, c in COUNTER)}"
          + (f" {bad}" if bad else ""))
    sys.exit(0 if prog.result.wasSuccessful() and not bad else 1)
