#!/usr/bin/env python3
"""Fixture checks for conduct.py and the packet-to-decide contract (spec areas G, H, J). No model
runs: packets come from loop.py, decisions go through programme.py, bubbles go to a stub tool.
Run: python3 test_conduct.py"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "fixtures"))
import conduct as C  # noqa: E402
import harness  # noqa: E402
import loop as L  # noqa: E402
import programme as P  # noqa: E402

P.OPS["t-edit"] = lambda p, a: (p["runs"][a["i"]].update(a["f"]), p)[1]  # test-only: replay needs no handler


def cli(*argv):
    r = subprocess.run([sys.executable, str(HERE / "programme.py"), *argv], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


class Base(unittest.TestCase):
    def setUp(self):
        self.fx = harness.Fixture()

    def tearDown(self):
        self.fx.close()

    def init(self, runs, pid="prog", status="running"):
        P.transact(pid, "init", {"programme": P.normalise(pid, self.fx.plan(runs), status)})

    def to(self, rid, *states):
        for s in states:
            P.transact("prog", "set", {"target": rid, "status": s, "fields": {}})


class Decisions(Base):
    """Each decision kind, once, from the form the loop's packet offers."""

    def decide_from_packet(self, kind, rid, decision, setup):
        self.init([("a", ["#1"], []), ("b", ["#2"], ["a"])])
        setup()
        p = P.transact("prog", "event", {"kind": kind, "run": rid, "detail": None})
        e = p["events"][-1]
        P.transact("prog", "set", {"target": f"event:{e['id']}", "status": "running", "fields": {}})
        p = P.open_programme("prog")
        pk = L.packet_for(p, e, Path(self.fx.tmp))
        form = next(d for d in pk["decisions"] if d.split()[0] == decision)
        argv = {"resume": [], "retry-land": [], "block": ["too risky"], "leftover": ["write the doc", "--to", "closing"],
                "reorder": ["--land-order", "a,b"], "abandon-leases": ["a"]}[decision]
        rc, out = cli("decide", "prog", str(e["id"]), decision, *argv)
        self.assertEqual(rc, 0, f"{form}: {out}")
        return P.open_programme("prog")

    def test_resume(self):
        p = self.decide_from_packet("stall", "a", "resume", lambda: self.to("a", "running"))
        self.assertEqual(p["runs"][0]["status"], "waiting")

    def test_retry_land(self):
        p = self.decide_from_packet("land-failed", "a", "retry-land", lambda: self.to("a", "running", "finished", "landing"))
        self.assertEqual(p["runs"][0]["status"], "finished")

    def test_block(self):
        p = self.decide_from_packet("needs", "a", "block", lambda: self.to("a", "running"))
        self.assertEqual(p["runs"][0]["status"], "blocked")

    def test_leftover(self):
        p = self.decide_from_packet("needs-judgement", "a", "leftover", lambda: self.to("a", "running"))
        self.assertEqual(p["leftovers"][0]["to"], "closing")

    def test_reorder(self):
        p = self.decide_from_packet("needs", "a", "reorder", lambda: self.to("a", "running"))
        self.assertEqual(p["land_order"], ["a", "b"])

    def test_abandon_leases(self):
        p = self.decide_from_packet("needs", "a", "abandon-leases", lambda: self.to("a", "running"))
        self.assertTrue(p["runs"][0]["leases_abandoned"])

    def test_decide_outside_the_packet_is_refused(self):
        self.init([("a", ["#1"], [])])
        self.to("a", "running")
        P.transact("prog", "event", {"kind": "stall", "run": "a", "detail": None})
        P.transact("prog", "set", {"target": "event:1", "status": "running", "fields": {}})
        self.assertEqual(cli("decide", "prog", "1", "retry-land")[0], 1)  # stall never offers retry-land
        self.assertEqual(cli("decide", "prog", "1", "close-out-done")[0], 1)


class Routing(Base):
    def test_init_cli_leaves_planned_and_route_activates(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            plan = Path(d) / "plan.json"
            plan.write_text(json.dumps(self.fx.plan([("a", ["#1"], []), ("b", ["#2"], [])])))
            self.assertEqual(cli("--root", d, "init", "x", "--from", str(plan))[0], 0)
            self.assertEqual(P.open_programme("x", d)["status"], "planned")
            self.assertEqual(C.route("x", d), 0)
            self.assertEqual(P.open_programme("x", d)["status"], "running")

    def test_solo_route_reserves_it_from_the_loop(self):
        self.init([("a", ["#1"], [])], status="planned")
        self.assertEqual(C.route("prog", None), 0)
        self.assertEqual(P.open_programme("prog")["status"], "solo")
        with self.assertRaises(P.Refused):  # a running-only op the loop uses
            L.op_start_run(P.open_programme("prog"), {"run": "a", "run_dir": "x"})

    def test_solo_done_refuses_an_unreserved_programme(self):
        self.init([("a", ["#1"], [])], status="planned")
        with self.assertRaises(P.Refused):
            C.solo_done("prog", "abc", None)

    def test_one_run_no_gate_is_solo_and_marks_done(self):
        self.init([("a", ["#1"], [])], status="planned")
        self.assertEqual(C.route("prog", None), 0)
        self.assertEqual(C.solo_done("prog", "abc1234", None), 0)
        p = P.open_programme("prog")
        self.assertEqual((p["status"], p["runs"][0]["status"], p["runs"][0]["landed_sha"]), ("done", "landed", "abc1234"))

    def test_two_runs_or_a_gate_go_through_the_loop(self):
        self.init([("a", ["#1"], []), ("b", ["#2"], ["a"])], status="planned")
        out = subprocess.run([sys.executable, str(HERE / "conduct.py"), "route", "prog"], capture_output=True, text=True)
        self.assertEqual(json.loads(out.stdout)["mode"], "loop")

    def test_status_lists_and_renders(self):
        self.init([("a", ["#1"], [])])
        out = subprocess.run([sys.executable, str(HERE / "conduct.py"), "status"], capture_output=True, text=True).stdout
        self.assertIn("prog  [running]  0/1 landed", out)
        out = subprocess.run([sys.executable, str(HERE / "conduct.py"), "status", "prog"], capture_output=True, text=True).stdout
        self.assertIn("RUN", out)


class CloseOut(Base):
    def land(self, repo, name, reviewed):
        """A commit on `main` that adds a migration; returns (pre, post)."""
        pre = self.fx.git("rev-parse", "HEAD", cwd=repo)
        (repo / "data" / "migrations").mkdir(parents=True, exist_ok=True)
        (repo / "data" / "migrations" / f"{name}.sql").write_text("select 1;\n")
        self.fx.git("add", "-A", cwd=repo)
        self.fx.git("commit", "-q", "-m", name, cwd=repo)
        return pre, self.fx.git("rev-parse", "HEAD", cwd=repo)

    def setup_two_repos(self):
        repo2 = self.fx.tmp / "repo2"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo2)], check=True)
        (repo2 / "README").write_text("x\n")
        self.fx.git("add", "-A", cwd=repo2)
        self.fx.git("commit", "-q", "-m", "init", cwd=repo2)
        self.init([("a", ["#1"], []), ("b", ["#2"], []), ("c", ["#3"], [])])
        P.transact("prog", "t-edit", {"i": 1, "f": {"repo": str(repo2)}})
        for i, (rid, repo, reviewed) in enumerate([("a", self.fx.repo, True), ("b", repo2, False)]):
            pre, post = self.land(repo, f"m{i}", reviewed)
            self.to(rid, "running", "finished", "landing", "landed")
            P.transact("prog", "t-edit", {"i": i, "f": {"landed_sha": post, "pre_land_sha": pre, "reviewed": reviewed}})
        self.to("c", "blocked")
        P.transact("prog", "t-edit", {"i": 2, "f": {"blocked_reason": "gate red twice"}})
        return repo2

    def packet(self):
        p = P.open_programme("prog")
        pk = L.close_out_packet(p, self.fx.tmp / "pdir")
        pk["leftovers"] = [{"text": "tidy the docs", "to": "closing"}]
        path = self.fx.tmp / "pdir" / "events" / "close-out.json"
        L.write_json(path, pk)
        return path, pk

    def test_one_brief_one_bubble_per_repo_and_done(self):
        self.setup_two_repos()
        p = P.transact("prog", "event", {"kind": "close-out", "run": None, "detail": None})
        eid = p["events"][-1]["id"]
        P.transact("prog", "set", {"target": f"event:{eid}", "status": "running", "fields": {}})
        path, pk = self.packet()
        self.assertEqual(C.note(str(path), None), 0)
        text = (self.fx.tmp / "pdir" / "closing.md").read_text()
        lead = text.split("# Closing\n\n", 1)[1].split("\n", 1)[0]
        # first sentence states the call and its price, without a table lookup
        self.assertTrue(lead.startswith("Push 1 repo (repo): 1 run landed"), lead)
        self.assertIn("applies 1 migration file", lead)  # the price of the call, in the same sentence
        self.assertEqual(text.count("(Recommended)"), 1)
        self.assertNotIn("repo2** (", text.split("## Next steps for you")[1].split("(Recommended)")[0].split("\n")[-1])
        self.assertIn("no review record", text)
        self.assertIn("gate red twice", text)
        self.assertIn("tidy the docs", text)
        self.assertEqual(C.finish(str(path), None), 0)
        log = (self.fx.stub / "xagent.log").read_text().splitlines()
        self.assertEqual(len(log), 2)  # one done bubble per repo
        self.assertEqual(sum("--copy /push" in x for x in log), 1)  # only the reviewed repo carries /push
        self.assertTrue(all("Run in" in x or "No /push for" in x for x in log))
        self.assertEqual(P.open_programme("prog")["status"], "done")
        self.assertEqual(C.finish(str(path), None), 1)  # nothing posted again
        self.assertEqual(len((self.fx.stub / "xagent.log").read_text().splitlines()), 2)

    def test_gate_tie_is_reported_and_not_recommended(self):
        self.setup_two_repos()
        path, pk = self.packet()
        pk["landed"][0]["gate_tie"] = True
        text, _ = C.build_note(pk, P.open_programme("prog"))
        self.assertIn("passed at a tie", text.split("# Closing\n\n", 1)[1].split("\n", 1)[0])
        self.assertNotIn("(Recommended)", text)

    def test_gate_tie_bubble_carries_no_push_command(self):
        self.setup_two_repos()
        p = P.transact("prog", "event", {"kind": "close-out", "run": None, "detail": None})
        P.transact("prog", "set", {"target": f"event:{p['events'][-1]['id']}", "status": "running", "fields": {}})
        path, pk = self.packet()
        pk["landed"][0]["gate_tie"] = True
        L.write_json(path, pk)
        self.assertEqual(C.finish(str(path), None), 0)
        log = (self.fx.stub / "xagent.log").read_text().splitlines()
        self.assertEqual(sum("--copy" in x for x in log), 0)
        self.assertTrue(any("held back" in x and "tie" in x for x in log))

    def test_migrations_of_a_row_off_default_are_listed_as_held(self):
        self.setup_two_repos()
        path, pk = self.packet()
        pk["landed"][0]["landed_sha"] = "0" * 40
        text, plan = C.build_note(pk, P.open_programme("prog"))
        self.assertEqual(plan[0]["migrations"], [])
        self.assertTrue(plan[0]["held_migrations"])
        now = text.split("## Migrations now on the local default branch")[1].split("##")[0]
        self.assertNotIn(plan[0]["held_migrations"][0], now)
        self.assertIn(plan[0]["held_migrations"][0], text.split("## Migrations held back")[1])

    def test_a_sha_not_on_default_is_not_offered(self):
        self.setup_two_repos()
        path, pk = self.packet()
        pk["landed"][0]["landed_sha"] = "0" * 40
        text, plan = C.build_note(pk, P.open_programme("prog"))
        self.assertFalse(plan[0]["ok"])
        self.assertIn("NOT on the default branch", text)
        self.assertNotIn("(Recommended)", text)

    def test_failed_bubble_decides_nothing(self):
        self.setup_two_repos()
        p = P.transact("prog", "event", {"kind": "close-out", "run": None, "detail": None})
        P.transact("prog", "set", {"target": f"event:{p['events'][-1]['id']}", "status": "running", "fields": {}})
        path, _ = self.packet()
        Path(self.fx.tmp / "xagent-ask").write_text("#!/bin/sh\nexit 3\n")
        self.assertEqual(C.finish(str(path), None), 1)
        self.assertEqual(P.open_programme("prog")["status"], "running")

    def test_origin_default_ref_checks_the_local_branch(self):
        self.setup_two_repos()
        P.transact("prog", "t-edit", {"i": 0, "f": {"default_ref": "origin/main"}})
        path, pk = self.packet()
        self.assertTrue(pk["landed"][0]["on_default"])
        pk["landed"][0]["default_branch"] = "origin/main"
        _, plan = C.build_note(pk, P.open_programme("prog"))
        self.assertTrue(plan[0]["ok"])

    def test_review_tie_reaches_the_packet_and_withholds_recommendation(self):
        self.setup_two_repos()
        P.transact("prog", "t-edit", {"i": 0, "f": {"review": {"reviewer": "x", "verdict": "tie", "ts": 0}}})
        path, pk = self.packet()
        self.assertTrue(pk["landed"][0]["gate_tie"])
        text, _ = C.build_note(pk, P.open_programme("prog"))
        self.assertNotIn("(Recommended)", text)

    def test_all_blocked_repo_is_held_back_with_folder_in_notes(self):
        repo2 = self.setup_two_repos()
        repo3 = self.fx.tmp / "repo3"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo3)], check=True)
        P.transact("prog", "t-edit", {"i": 2, "f": {"repo": str(repo3)}})
        p = P.transact("prog", "event", {"kind": "close-out", "run": None, "detail": None})
        P.transact("prog", "set", {"target": f"event:{p['events'][-1]['id']}", "status": "running", "fields": {}})
        path, pk = self.packet()
        self.assertEqual(len(pk["push"]), 3)
        text, plan = C.build_note(pk, P.open_programme("prog"))
        self.assertIn(f"repo3 ({repo3})", text)
        self.assertEqual(plan[0]["branch"], "main")
        self.assertEqual(C.finish(str(path), None), 0)
        log = (self.fx.stub / "xagent.log").read_text().splitlines()
        self.assertEqual(len(log), 3)
        self.assertTrue(any(f"No /push for repo3 ({repo3})" in x for x in log))
        self.assertTrue(any(f"Run in repo ({self.fx.repo})" in x and "local main" in x for x in log))

    def test_corrupt_marker_is_treated_as_absent(self):
        self.setup_two_repos()
        p = P.transact("prog", "event", {"kind": "close-out", "run": None, "detail": None})
        P.transact("prog", "set", {"target": f"event:{p['events'][-1]['id']}", "status": "running", "fields": {}})
        path, pk = self.packet()
        (self.fx.tmp / "pdir" / "closeout-posted.json").write_text("")
        self.assertEqual(C.finish(str(path), None), 0)
        self.assertFalse((self.fx.tmp / "pdir" / "closeout-posted.json.tmp").exists())


if __name__ == "__main__":
    unittest.main()
