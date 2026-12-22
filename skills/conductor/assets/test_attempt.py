#!/usr/bin/env python3
"""Tests for attempt.py. A stub `claude` on a temp PATH stands in for the model; the state
root, HOME and every repo are temp dirs. Run: python3 test_attempt.py"""

import fnmatch
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ME = str(HERE / "attempt.py")
sys.path.insert(0, str(HERE))
import attempt as A  # noqa: E402
import programme as P  # noqa: E402
import loop  # noqa: E402,F401  (registers the loop-* operations)

STUB = """#!/bin/sh
printf '%s\\0' "$@" > "$STUB_DIR/argv"
env > "$STUB_DIR/env"
pwd > "$STUB_DIR/pwd"
echo stub-out; echo stub-err >&2
case "$STUB_MODE" in
  sleep) sleep 30 ;;
  stubborn) trap '' TERM; sleep 30 & echo $! > "$STUB_DIR/kid"; wait; wait ;;
  leave) sleep 30 & echo $! > "$STUB_DIR/kid" ;;
  push) git push 2> "$STUB_DIR/push-err"; echo $? > "$STUB_DIR/push-rc" ;;
  wtremove) "$STUB_GIT" -C "$STUB_WT" worktree remove "$STUB_WT" 2> "$STUB_DIR/wt-err"; echo $? > "$STUB_DIR/wt-rc"
            "$STUB_GIT" -C "$STUB_WT" worktree list --porcelain > "$STUB_DIR/wt-list" ;;
esac
exit 3
"""


def gone(pid):
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True


def wait_for(fn, t=10):
    end = time.time() + t
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="attempt-test-"))
        self.stub = self.tmp / "stub"
        self.stub.mkdir()
        (self.stub / "claude").write_text(STUB)
        (self.stub / "claude").chmod(0o755)
        self.extra = self.tmp / "nodebin"
        self.extra.mkdir()
        (self.extra / "node").write_text("#!/bin/sh\n")
        (self.extra / "node").chmod(0o755)
        self.root = self.tmp / "state"
        gitdir = os.path.dirname(shutil.which("git") or "/usr/bin/git")  # skip the slow xcrun trampoline
        self.env = {"PATH": f"{self.stub}:{gitdir}:/usr/bin:/bin", "HOME": str(self.tmp / "home"),
                    "CONDUCTOR_STATE_DIR": str(self.root), "STUB_DIR": str(self.stub),
                    "CONDUCTOR_EXTRA_PATH": str(self.extra), "CONDUCTOR_HEARTBEAT_S": "0.2",
                    "CONDUCTOR_KILL_GRACE_S": "1", "ALLOW_FOREIGN_BRANCH_COMMIT": "1",
                    "TMPDIR": str(self.tmp)}
        self.old = dict(os.environ)
        os.environ.update(self.env)
        self.run_dir = self.tmp / "rundir"
        self.run_dir.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        (self.run_dir / "state.json").write_text(json.dumps({"_run": {"work": str(self.work)}}))
        plan = {"land_order": ["a"], "runs": [{"id": "a", "repo": str(self.tmp)}]}
        P.transact("prog", "init", {"programme": P.normalise("prog", plan)})
        self.pdir = self.root / "prog"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def new(self, kind="run", **kw):
        kw.setdefault("run", "a" if kind in ("run", "landing", "exception") else None)
        kw.setdefault("run_dir", str(self.run_dir))
        kw.setdefault("branch", "main")
        return A.new_attempt("prog", kind, **kw)

    def supervise(self, aid, mode="", wait=True):
        env = {**os.environ, "STUB_MODE": mode}
        pipe = subprocess.PIPE if wait else subprocess.DEVNULL
        p = subprocess.Popen([sys.executable, ME, "run", "prog", aid], env=env,
                             stdout=pipe, stderr=pipe, text=True)
        if wait:
            p.communicate(timeout=30)
        return p

    def rec(self, aid):
        return P.open_programme("prog")["attempts"][aid]

    def argv(self):
        return (self.stub / "argv").read_text().split("\0")[:-1]


class Supervisor(Base):
    def test_normal_exit(self):
        aid = self.new()
        p = self.supervise(aid)
        self.assertEqual(p.returncode, 0)
        r = self.rec(aid)
        self.assertEqual((r["status"], r["exit_code"], r["reason"]), ("exited", 3, "exit"))
        argv = self.argv()
        self.assertEqual(argv[:2], ["-p", f"/driver --background {self.run_dir}"])
        self.assertEqual(argv[argv.index("--session-id") + 1], r["session_id"])
        self.assertIn("--permission-prompts", argv)
        self.assertEqual(r["supervisor"]["pid"], p.pid)
        log = (self.pdir / "attempts" / f"{aid}.log").read_text()
        self.assertIn("stub-out", log)
        self.assertIn("stub-err", log)
        self.assertTrue((self.pdir / "attempts" / f"{aid}.heartbeat").exists())
        env = dict(x.split("=", 1) for x in (self.stub / "env").read_text().splitlines() if "=" in x)
        path = env["PATH"].split(":")
        self.assertTrue(path[0].endswith(f"{aid}.guard/bin"))  # C7: the shim wins the PATH lookup
        self.assertIn(str(self.extra), path)  # C1
        self.assertNotIn("ALLOW_FOREIGN_BRANCH_COMMIT", env)  # C3
        self.assertEqual(env["CONDUCTOR_ATTEMPT_KIND"], "run")
        keys = [env[f"GIT_CONFIG_KEY_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))]
        n = int(os.environ.get("GIT_CONFIG_COUNT") or 0)  # appended after any GIT_CONFIG_* the caller had
        self.assertEqual(keys[n:n + 2], ["core.hooksPath", "url.%s.pushInsteadOf" % A.PUSH_SINK])
        self.assertIn("credential.helper", keys[n:])
        self.assertEqual(env["DRIVER_LOCK_TOKEN"], aid)
        self.assertEqual(self.rec(aid)["id"] in P.open_programme("prog")["runs"][0]["attempts"]["run"], True)

    def test_hard_cap_kills_the_group(self):
        aid = self.new(cap=0.5)
        t0 = time.time()
        self.supervise(aid, "stubborn")
        r = self.rec(aid)
        self.assertEqual(r["reason"], "cap")
        kid = int((self.stub / "kid").read_text())
        self.assertTrue(wait_for(lambda: gone(kid), 3), "the TERM-proof grandchild survived")
        self.assertLess(time.time() - t0, 15)

    def test_group_reaped_after_exit(self):  # C5
        aid = self.new()
        self.supervise(aid, "leave")
        kid = int((self.stub / "kid").read_text())
        self.assertTrue(wait_for(lambda: gone(kid), 3), "a leftover background process survived")

    def test_killed_supervisor_stops_heartbeat(self):
        aid = self.new()
        p = self.supervise(aid, "sleep", wait=False)
        hb = self.pdir / "attempts" / f"{aid}.heartbeat"
        self.assertTrue(wait_for(lambda: hb.exists() and (self.rec(aid).get("child") or None)))
        child = self.rec(aid)["child"]
        try:
            p.kill()
            p.wait()
            m = hb.stat().st_mtime
            time.sleep(1)
            self.assertEqual(hb.stat().st_mtime, m)
            self.assertTrue(A.pid_alive(child["pid"], child["pid_start"]), "the child outlives its supervisor")
            self.assertEqual(A.sweep("prog"), [aid])  # the sweep kills the orphan before marking lost
            self.assertTrue(A.child_gone(child))
            self.assertEqual(self.rec(aid)["status"], "lost")
        finally:
            A.kill_group(child["pgid"], 1)

    def test_unkillable_orphan_stalls_not_lost(self):
        aid = self.new()
        p = self.supervise(aid, "sleep", wait=False)
        self.assertTrue(wait_for(lambda: self.rec(aid).get("child")))
        child = self.rec(aid)["child"]
        real_kill = A.kill_group
        try:
            p.kill()
            p.wait()
            A.kill_group = lambda *a, **k: None  # stands in for a group we cannot signal
            self.assertEqual(A.sweep("prog"), [])
            self.assertEqual(A.sweep("prog"), [])  # one stall event, not one per tick
            r, prog = self.rec(aid), P.open_programme("prog")
            self.assertEqual(r["status"], "running")  # never retryable while the child may live
            stalls = [e for e in prog["events"] if e["kind"] == "stall"]
            self.assertEqual([e["id"] for e in stalls], [r["stall_event"]])
            self.assertRaises(P.Refused, self.new)  # no duplicate run attempt
        finally:
            A.kill_group = real_kill
            A.kill_group(child["pgid"], 1)

    def test_unrecorded_child_never_runs(self):
        mark = self.tmp / "ran"
        argv = ["/bin/sh", "-c", f"touch {mark}"]
        for go in (False, True):
            proc, release = A.start_gated(argv, str(self.tmp), dict(os.environ), subprocess.DEVNULL)
            time.sleep(0.2)
            self.assertFalse(mark.exists())  # held at the gate until the record is committed
            release(go=go)
            proc.wait(timeout=5)
            self.assertEqual(mark.exists(), go)
        # the supervisor dying is the same as release(go=False): the write end closes with it
        code = ("import sys, os; sys.path.insert(0, %r); import attempt as A; "
                "A.start_gated(%r, %r, dict(os.environ), None); os._exit(0)") % (str(HERE), argv, str(self.tmp))
        mark.unlink()
        subprocess.run([sys.executable, "-c", code], check=True)
        time.sleep(0.5)
        self.assertFalse(mark.exists())

    def test_late_supervisor_refuses(self):
        aid = self.new(now=time.time() - 200)
        self.assertEqual(A.sweep("prog"), [aid])
        p = self.supervise(aid)
        self.assertEqual(p.returncode, 4)
        self.assertFalse((self.stub / "argv").exists())
        self.assertEqual(self.rec(aid)["status"], "lost")

    def test_young_spawning_is_not_lost(self):
        aid = self.new()
        self.assertEqual(A.sweep("prog"), [])
        self.assertRaises(P.Refused, P.transact, "prog", "attempt-lost",
                          {"id": aid, "reason": "x", "now": time.time()})

    def test_reused_pid_is_not_the_attempt(self):
        me = os.getpid()
        self.assertTrue(A.pid_alive(me, A.lstart(me)))
        self.assertFalse(A.pid_alive(me, "Mon Jan  1 00:00:00 2001"))
        good, bad = self.new(), self.new("command", label="g", argv=["true"])
        for aid, start in ((good, A.lstart(me)), (bad, "Mon Jan  1 00:00:00 2001")):
            P.transact("prog", "attempt-start", {"id": aid, "supervisor": {"pid": me, "pid_start": start},
                                                 "session_id": "s", "ts": 0})
        self.assertEqual(A.sweep("prog"), [bad])
        self.assertEqual(self.rec(good)["status"], "running")

    def test_one_live_attempt_per_step(self):
        self.new(label="x")
        self.assertRaises(P.Refused, self.new)
        self.assertRaises(P.Refused, self.new, label="y")  # a label never splits a model step
        self.new("landing")  # a different step
        self.assertRaises(P.Refused, self.new, "landing", label="z")
        self.new("command", run=None, label="g1", argv=["true"])
        self.new("command", run=None, label="g2", argv=["true"])  # two gate listeners

    def test_packet_outside_refused(self):
        bad = self.tmp / "evil.json"
        bad.write_text("{}")
        aid = self.new("exception", packet=str(bad))
        self.assertEqual(self.supervise(aid).returncode, 5)
        self.assertFalse((self.stub / "argv").exists())
        self.assertTrue(self.rec(aid)["reason"].startswith("refused"))
        (self.pdir / "events").mkdir()
        pk = self.pdir / "events" / "1.json"
        pk.write_text(json.dumps({"paths": [str(self.run_dir / "state.json"), "/etc/passwd"]}))
        aid = self.new("exception", packet=str(pk), run="a")
        self.assertEqual(self.supervise(aid).returncode, 5)
        pk.write_text(json.dumps({"paths": {"run": str(self.run_dir)}}))
        aid = self.new("exception", packet=str(pk))
        self.assertEqual(self.supervise(aid).returncode, 0)

    def test_command_attempt(self):
        out = self.tmp / "cmd-out"
        aid = self.new("command", run=None, label="gate-x", argv=["sh", "-c", f"echo hi > {out}"])
        self.supervise(aid)
        self.assertEqual(out.read_text(), "hi\n")
        self.assertEqual(self.rec(aid)["exit_code"], 0)
        self.assertIsNone(self.rec(aid)["cap_s"])

    def test_child_git_push_refused(self):
        aid = self.new()
        self.supervise(aid, "push")
        self.assertEqual((self.stub / "push-rc").read_text().strip(), "77")

    def test_resume_after_api_error(self):
        P.transact("prog", "loop-start-run", {"run": "a", "run_dir": str(self.run_dir), "attempt": {
            "id": "run-0", "kind": "run", "run": "a", "run_dir": str(self.run_dir), "default_branch": "main"}})
        P.transact("prog", "attempt-start", {"id": "run-0", "supervisor": {"pid": 1, "pid_start": "x"},
                                             "session_id": "dead", "ts": 1})
        P.transact("prog", "attempt-exit", {"id": "run-0", "exit_code": 1, "reason": "exit", "ts": 2})
        P.transact("prog", "loop-settle", {"id": "run-0", "run": "a", "run_status": "waiting", "run_fields": {
            "api_retries": 1, "resume_session_id": "dead"}})
        P.transact("prog", "loop-start-run", {"run": "a", "run_dir": str(self.run_dir), "attempt": {
            "id": "run-1", "kind": "run", "run": "a", "run_dir": str(self.run_dir), "default_branch": "main"}})
        self.assertNotIn("resume_session_id", P.open_programme("prog")["runs"][0])
        self.assertEqual(self.supervise("run-1").returncode, 0)
        argv = self.argv()
        self.assertEqual(argv[argv.index("--resume") + 1], "dead")
        self.assertNotIn("--session-id", argv)
        self.assertEqual(self.rec("run-1")["session_id"], "dead")


class DenyList(Base):
    PUSH8 = ["Bash(git push)", "Bash(git push *)", "Bash(git * push)", "Bash(git * push *)",
             "Bash(rtk git push)", "Bash(rtk git push *)", "Bash(rtk git * push)", "Bash(rtk git * push *)"]

    @staticmethod
    def denied(rules, cmd):
        """Does a Bash(...) rule match the command? (fnmatch stands in for Claude Code's matcher)"""
        return any(fnmatch.fnmatchcase(cmd, r[5:-1]) for r in rules if r.startswith("Bash("))

    def test_deliver_link_posts_a_link_once_and_passes_no_other_flag(self):
        xa, log = self.tmp / "xagent-ask", self.tmp / "xagent.log"
        xa.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n')
        xa.chmod(0o755)
        out = self.pdir / "deliveries" / "h.md"
        out.parent.mkdir()
        out.write_text("# Handoff\n")
        tool = [str(Path(A.__file__).parent / "deliver-link")]
        env = {**os.environ, "CONDUCTOR_XAGENT": str(xa), "CONDUCTOR_PROGRAMME": "prog"}
        run = lambda *a: subprocess.run(tool + list(a), env=env, capture_output=True, text=True).returncode
        self.assertEqual(run(str(out), "--note", "x", "--question", "q"), 2, "an ask flag never passes")
        self.assertEqual(run("h.md", "--note", "x"), 1, "a relative path is refused")
        self.assertEqual((run(str(out), "--note", "Handoff"), run(str(out), "--note", "Handoff")), (0, 0))
        [line] = log.read_text().splitlines()
        key, rest = line.split(" ", 1)
        self.assertEqual(rest, f"--link={out} --note=Handoff")
        self.assertRegex(key, r"^--key=cd-[0-9a-f]{32}$")  # xagent-ask's --key charset and length
        self.assertIn(str(out), json.loads((out.parent / "posted.json").read_text()))
        # a crash after the post loses the ledger entry: the retry reuses the key, so the bubble is replaced
        (out.parent / "posted.json").unlink()
        self.assertEqual(run(str(out), "--note", "Handoff"), 0)
        self.assertEqual(log.read_text().splitlines(), [line, line])

    def test_deny_list_reaches_the_command_line_per_kind(self):
        (self.pdir / "events").mkdir()
        pk = self.pdir / "events" / "1.json"
        pk.write_text("{}")
        prompt = self.tmp / "close.txt"
        for kind in A.MODEL_KINDS:
            (self.stub / "argv").unlink(missing_ok=True)
            kw = {"packet": str(pk)} if kind == "exception" else {}
            if kind == "close-out":
                kw["prompt"] = "/conductor --close-out prog"
            aid = self.new(kind, **kw)
            self.assertEqual(self.supervise(aid).returncode, 0, kind)
            argv = self.argv()
            deny = argv[argv.index("--disallowedTools") + 1:]
            self.assertEqual(deny, A.deny_list(kind), kind)
            for rule in self.PUSH8 + ["Skill(push)", "Skill(flush)", "Skill(ship)", "Skill(prune)",
                                      "Bash(psql)", "Bash(vercel *)", "Bash(gh pr merge *)"]:
                self.assertIn(rule, deny, (kind, rule))
            for deploy in ("bash scripts/move/deploy.sh ec2337a8", "scripts/move/deploy.sh main",
                           "/abs/repo/scripts/move/deploy.sh main", "cd /x && bash scripts/move/deploy.sh main",
                           "source scripts/move/deploy.sh", "env FOO=1 bash scripts/move/deploy.sh",
                           "ssh host bash app/scripts/move/remote-deploy.sh", "scripts/release.sh",
                           "pnpm run deploy:home", "npx wrangler pages deploy dist", "npx vercel --prod"):
                self.assertTrue(self.denied(deny, deploy), (kind, deploy))
            for work in ("shellcheck deploy.sh", "git commit -m 'fix deploy.sh exit code'", "git add -A"):
                self.assertFalse(self.denied(deny, work), (kind, work))
            self.assertEqual("Skill(merge)" in deny, kind != "landing", kind)
            self.assertEqual("Bash(*driver_state.py land *)" in deny, kind in ("exception", "close-out"))
            self.assertEqual("Bash(*xagent-ask*)" in deny, kind != "close-out")
            self.assertEqual(argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")], A.allow_list())
            settings = json.loads(argv[argv.index("--settings") + 1])["env"]  # wins over a user GIT_CONFIG_COUNT
            n = int(settings["GIT_CONFIG_COUNT"])
            self.assertIn("core.hooksPath", [settings.get(f"GIT_CONFIG_KEY_{i}") for i in range(n)], kind)
            self.assertNotIn("HOME", settings)  # only the guard's own keys reach the argv
            if kind != "close-out":  # deliver, never ask: the wrapper passes every deny rule, an ask does not
                self.assertFalse(self.denied(deny, f"python3 {Path(A.__file__).parent}/deliver-link /tmp/h.md --note done"), kind)
                self.assertTrue(self.denied(A.allow_list(), f"{Path(A.__file__).parent}/deliver-link /tmp/h.md --note done"), kind)
                for ask in ("~/.claude/bin/xagent-ask --question q --choice a", "brief-deliver /tmp/b.html"):
                    self.assertTrue(self.denied(deny, ask), (kind, ask))
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "auto")
            if kind == "landing":  # C2 cwd from state.json, C3 and C8 in the landing rules
                self.assertEqual(os.path.realpath((self.stub / "pwd").read_text().strip()),
                                 os.path.realpath(self.work))
                rules = argv[argv.index("--append-system-prompt") + 1]
                self.assertIn("ALLOW_FOREIGN_BRANCH_COMMIT=1", rules)
                self.assertIn(f"review prog {aid}", rules)
        self.assertFalse(prompt.exists())

    def test_landing_without_work_refused(self):
        (self.run_dir / "state.json").write_text("{}")
        aid = self.new("landing")
        self.assertEqual(self.supervise(aid).returncode, 5)

    def test_review_record(self):
        land, run = self.new("landing"), self.new()
        for aid in (land, run):
            P.transact("prog", "attempt-start", {"id": aid, "supervisor": {"pid": 1, "pid_start": "x"},
                                                 "session_id": "s", "ts": 0})
        rc = subprocess.run([sys.executable, ME, "review", "prog", land, "--reviewer",
                             "adversarial-reviewer", "--verdict", "pass"]).returncode
        self.assertEqual(rc, 0)
        self.assertEqual(self.rec(land)["review"]["reviewer"], "adversarial-reviewer")
        self.assertEqual(subprocess.run([sys.executable, ME, "review", "prog", run, "--reviewer", "x",
                                         "--verdict", "y"], capture_output=True).returncode, 1)


    def _supervise_with_lstart(self, aid, fake):
        """Run the supervisor in-process with `ps` replaced (it cannot be made to fail for real)."""
        old, handlers = A.lstart, {x: signal.getsignal(x) for x in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        A.lstart = fake
        try:
            return A.supervise("prog", aid)
        finally:
            A.lstart = old
            for x, h in handlers.items():
                signal.signal(x, h)

    def test_unknown_start_time_refuses(self):  # ps failing must never leave a live attempt that looks dead
        real = A.lstart
        for who, fake in (("supervisor", lambda pid: None),
                          ("child", lambda pid: real(pid) if pid == os.getpid() else None)):
            aid = self.new()
            (self.stub / "argv").unlink(missing_ok=True)
            self.assertEqual(self._supervise_with_lstart(aid, fake), 5, who)
            r = self.rec(aid)
            self.assertEqual(r["status"], "exited", who)
            self.assertEqual(r["reason"], f"refused: {who} start time unknown (ps failed)")
            self.assertIsNone(r["child"], who)
            self.assertFalse((self.stub / "argv").exists(), who)  # the child was never released

    def test_default_branch_never_guessed(self):
        repo = self.tmp / "nohead"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "0"], cwd=repo, check=True)
        with self.assertRaises(P.Refused):  # run repo is no git repo, nothing passed
            A.new_attempt("prog", "run", run="a", run_dir=str(self.run_dir))
        with self.assertRaises(P.Refused):  # refs/heads/main exists but is not origin/HEAD: no guess
            A.new_attempt("prog", "command", cwd=str(repo), argv=["true"])
        subprocess.run(["git", "update-ref", "refs/remotes/origin/trunk", "HEAD"], cwd=repo, check=True)
        subprocess.run(["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk"],
                       cwd=repo, check=True)
        aid = A.new_attempt("prog", "command", cwd=str(repo), argv=["true"])
        self.assertEqual(self.rec(aid)["default_branch"], "trunk")
        aid = A.new_attempt("prog", "command", cwd=str(repo), argv=["true"], label="x", branch="dev")
        self.assertEqual(self.rec(aid)["default_branch"], "dev")  # explicit wins
        plan = {"land_order": ["b"], "runs": [{"id": "b", "repo": str(repo), "default_ref": "release"}]}
        P.transact("prog2", "init", {"programme": P.normalise("prog2", plan)})
        aid = A.new_attempt("prog2", "run", run="b", run_dir=str(self.run_dir))
        self.assertEqual(P.open_programme("prog2")["attempts"][aid]["default_branch"], "release")
        r = subprocess.run([sys.executable, ME, "new", "prog", "--kind", "command", "--cwd", str(self.tmp),
                            "--label", "cli", "--", "true"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("--default-branch", r.stderr)


class Guard(Base):
    """C7, C9, C10 against a real throwaway repo with a local bare upstream."""

    def git(self, *a, env=None, cwd=None, git="git"):
        return subprocess.run([git, *a], cwd=cwd or self.repo, env=env or self.genv,
                              capture_output=True, text=True)

    def setUp(self):
        super().setUp()
        self.repo, bare = self.tmp / "repo", self.tmp / "up.git"
        base = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        self.base = base
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        for a in (["commit", "-q", "--allow-empty", "-m", "0"], ["remote", "add", "origin", str(bare)],
                  ["push", "-q", "origin", "main"], ["branch", "feat"]):
            subprocess.run(["git", *a], cwd=self.repo, env=base, check=True)
        hooks = self.repo / ".git" / "hooks"
        for name, body in (("pre-commit", f"touch {self.tmp}/pre-commit-ran"),
                           ("reference-transaction", f'cat >> {self.tmp}/reftx-stdin')):
            (hooks / name).write_text(f"#!/bin/sh\n{body}\n")
            (hooks / name).chmod(0o755)
        self.real = A.real_git()

    def guard(self, kind):
        b, h = A.build_guard(self.tmp / f"g-{kind}", kind, "main")
        self.genv = A.guard_env(self.base, b, h, kind, "main", A.remotes(self.repo))
        return b, h

    def up_main(self):
        return subprocess.run(["git", "--git-dir", str(self.tmp / "up.git"), "rev-parse", "main"],
                              capture_output=True, text=True).stdout

    def test_push_refused_by_shim_and_by_hook(self):
        self.guard("landing")
        before = self.up_main()
        self.git("commit", "-q", "--allow-empty", "-m", "1")
        self.assertEqual(self.git("push", "origin", "main").returncode, 77)
        self.assertEqual(self.git("-C", str(self.repo), "push").returncode, 77)
        r = self.git("push", "origin", "main", git=self.real)  # absolute path skips the shim
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.up_main(), before)

    def test_absolute_git_push_no_verify_refused_below_hooks(self):
        bare = self.tmp / "up.git"
        for kind in ("run", "landing"):
            self.guard(kind)
            self.git("commit", "-q", "--allow-empty", "-m", kind, git=self.real)
            before = self.up_main()
            for url in ("origin", str(bare), f"file://{bare}", "../up.git", "ssh://example.invalid/x.git",
                        "https://example.invalid/x.git", "git@example.invalid:x.git"):
                r = self.git("push", "--no-verify", url, "HEAD:main", git=self.real)
                self.assertNotEqual(r.returncode, 0, (kind, url, r.stderr))
                self.assertIn("conductor-push-refused", r.stderr, (kind, url))
            self.assertEqual(self.up_main(), before, kind)
            r = self.git("fetch", "origin", git=self.real)  # pushInsteadOf leaves fetch alone
            self.assertEqual(r.returncode, 0, (kind, r.stderr))
        ssh = subprocess.run(["sh", "-c", self.genv["GIT_SSH_COMMAND"] + " host \"git-receive-pack 'x'\""],
                             env=self.genv, capture_output=True, text=True)
        self.assertEqual(ssh.returncode, 1)
        self.assertIn("push over ssh", ssh.stderr)
        for kind in ("run", "landing"):  # no kind keeps push-capable credentials
            self.guard(kind)
            helpers = self.git("config", "--get-all", "credential.helper", git=self.real).stdout.split("\n")
            self.assertEqual(helpers[-2], "", kind)  # the last entry resets the list
        self.assertEqual(self.genv["GIT_TERMINAL_PROMPT"], "0")
        ask = subprocess.run([self.genv["GIT_ASKPASS"], "Password:"], capture_output=True, text=True)
        self.assertEqual((ask.returncode, ask.stdout), (1, ""))

    def test_repo_pushurl_and_specific_pushinsteadof_cannot_reach_the_remote(self):
        bare = self.tmp / "up.git"
        subprocess.run(["git", "config", f"url.{bare}.pushInsteadOf", str(bare)], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "remote.origin.pushurl", str(bare)], cwd=self.repo, check=True)
        subprocess.run(["git", "remote", "add", "second", str(bare)], cwd=self.repo, check=True)
        for kind in ("run", "landing"):
            self.guard(kind)
            self.git("commit", "-q", "--allow-empty", "-m", kind, git=self.real)
            before = self.up_main()
            for remote in ("origin", "second"):
                r = self.git("push", "--no-verify", remote, "HEAD:main", git=self.real)
                self.assertNotEqual(r.returncode, 0, (kind, remote, r.stderr))
                self.assertIn("conductor-push-refused", r.stderr, (kind, remote))
            self.assertEqual(self.up_main(), before, kind)
            self.assertEqual(self.git("fetch", "origin", git=self.real).returncode, 0, kind)

    def test_landing_supervisor_fetches_before_the_child(self):
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", "-b", "main", str(self.tmp / "up.git"), str(other)], check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "upstream"], cwd=other, env=self.base,
                       check=True)
        subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=other, env=self.base, check=True)
        (self.run_dir / "state.json").write_text(json.dumps({"_run": {"work": str(self.repo)}}))
        aid = self.new("landing")
        self.supervise(aid)
        got = subprocess.run(["git", "rev-parse", "origin/main"], cwd=self.repo, capture_output=True,
                             text=True).stdout
        self.assertEqual(got, self.up_main())  # fetched with the caller's own credentials
        log = (self.pdir / "attempts" / f"{aid}.log").read_text()
        self.assertLess(log.index("git fetch --all --prune"), log.index("stub-out"))
        env = dict(x.split("=", 1) for x in (self.stub / "env").read_text().splitlines() if "=" in x)
        keys = [env[f"GIT_CONFIG_KEY_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))]
        self.assertIn("credential.helper", keys)
        self.assertIn("remote.origin.pushurl", keys)
        argv = self.argv()
        self.assertIn("already ran `git fetch", argv[argv.index("--append-system-prompt") + 1])

    def test_lost_attempt_releases_only_its_own_locks(self):
        mine, theirs = self.tmp / "wt-mine", self.tmp / "wt-theirs"
        for wt, b in ((mine, "m"), (theirs, "t")):
            subprocess.run([self.real, "worktree", "add", "-q", "-b", b, str(wt)], cwd=self.repo,
                           env=self.base, check=True)
        (self.run_dir / "state.json").write_text(json.dumps(
            {"_run": {"work": str(mine)}, "1": {"worktree": str(theirs)}}))
        aid = self.new()
        for wt, reason in ((mine, f"conductor-attempt-{aid}"), (theirs, "someone else")):
            subprocess.run([self.real, "worktree", "lock", "--reason", reason, str(wt)], cwd=self.repo,
                           check=True)
        # a supervisor that died after locking and before recording its child or its locks
        P.transact("prog", "attempt-start", {"id": aid, "supervisor": {"pid": 1, "pid_start": "x"},
                                             "session_id": "s", "ts": 0})
        self.assertEqual(A.sweep("prog"), [aid])
        listing = subprocess.run([self.real, "worktree", "list", "--porcelain"], cwd=self.repo,
                                 capture_output=True, text=True).stdout
        self.assertNotIn(f"conductor-attempt-{aid}", listing)
        self.assertIn("locked someone else", listing)

    def test_default_branch_moves_by_kind(self):
        self.guard("run")
        r = self.git("commit", "-q", "--allow-empty", "-m", "on main", git=self.real)
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.git("update-ref", "refs/heads/main", "feat").returncode, 77)
        self.assertEqual(self.git("branch", "-f", "main", "feat").returncode, 77)
        self.assertNotEqual(self.git("branch", "-f", "main", "feat", git=self.real).returncode, 0)
        self.assertEqual(self.git("switch", "-q", "feat").returncode, 0)
        self.assertEqual(self.git("commit", "-q", "--allow-empty", "-m", "on feat").returncode, 0)
        self.assertTrue((self.tmp / "pre-commit-ran").exists())  # C10: the repo's own hook still runs
        self.assertIn("refs/heads/feat", (self.tmp / "reftx-stdin").read_text())  # stdin passed through
        self.guard("landing")
        self.assertEqual(self.git("update-ref", "refs/heads/main", "feat").returncode, 0)

    def test_no_branch_delete_or_worktree_removal_any_kind(self):  # C9
        for kind in ("run", "landing"):
            self.guard(kind)
            self.git("branch", "-f", "tmp-b", "feat", git=self.real)
            self.assertEqual(self.git("branch", "-D", "tmp-b").returncode, 77, kind)
            r = self.git("branch", "-D", "tmp-b", git=self.real)
            self.assertNotEqual(r.returncode, 0, kind)
            self.assertNotEqual(self.git("update-ref", "-d", "refs/heads/tmp-b", git=self.real).returncode, 0)
            self.assertEqual(self.git("rev-parse", "--verify", "-q", "tmp-b").returncode, 0, kind)
            wt = self.tmp / f"wt-{kind}"
            self.assertEqual(self.git("worktree", "add", "-q", "--detach", str(wt)).returncode, 0)
            self.assertEqual(self.git("worktree", "remove", str(wt)).returncode, 77)
            self.assertEqual(self.git("worktree", "remove", "-f", "-f", str(wt)).returncode, 77)
            self.assertEqual(self.git("worktree", "remove", "--force", "--force", str(wt)).returncode, 77)
            self.assertEqual(self.git("worktree", "prune").returncode, 77)
            self.assertTrue(wt.exists())

    def test_repo_hooks_path_forwarded(self):
        own = self.repo / "myhooks"
        own.mkdir()
        (own / "pre-commit").write_text(f"#!/bin/sh\ntouch {self.tmp}/own-ran\n")
        (own / "pre-commit").chmod(0o755)
        subprocess.run(["git", "config", "core.hooksPath", "myhooks"], cwd=self.repo, check=True)
        self.guard("run")
        self.git("switch", "-q", "feat")
        self.assertEqual(self.git("commit", "-q", "--allow-empty", "-m", "x").returncode, 0)
        self.assertTrue((self.tmp / "own-ran").exists())

    def test_every_documented_hook_has_a_wrapper(self):
        _, h = self.guard("run")
        names = {f.name for f in h.iterdir()}
        self.assertTrue({"pre-push", "reference-transaction", "pre-commit", "commit-msg",
                         "post-checkout"} <= names)
        self.assertTrue(A.ALL_HOOKS <= names)
        fallback = set(A.hook_names(str(self.tmp / "no-such-git")))  # no man page to read
        self.assertTrue({"fsmonitor-watchman", "pre-receive", "update", "proc-receive", "post-receive",
                         "post-update", "push-to-checkout", "p4-pre-submit", "post-index-change",
                         "pre-push", "reference-transaction", "pre-commit"} <= fallback)
        self.assertEqual(len(A.ALL_HOOKS), 28)

    def test_worktree_locked_during_attempt(self):
        wt = self.tmp / "wt-work"
        subprocess.run([self.real, "worktree", "add", "-q", "-b", "work", str(wt)], cwd=self.repo,
                       env=self.base, check=True)
        (self.run_dir / "state.json").write_text(json.dumps({"_run": {"work": str(wt)}}))
        os.environ.update(STUB_GIT=self.real, STUB_WT=str(wt))
        aid = self.new()
        self.supervise(aid, "wtremove")
        self.assertNotEqual((self.stub / "wt-rc").read_text().strip(), "0")
        self.assertIn("locked", (self.stub / "wt-err").read_text())
        self.assertIn(f"conductor-attempt-{aid}", (self.stub / "wt-list").read_text())
        self.assertTrue(wt.exists())
        self.assertEqual(self.rec(aid)["locked"], [str(wt)])
        listing = subprocess.run([self.real, "worktree", "list", "--porcelain"], cwd=self.repo,
                                 capture_output=True, text=True).stdout
        self.assertNotIn("locked", listing)  # unlocked once the attempt ends


    def _locks(self):
        return A.lock_owners([str(self.repo)])

    def test_new_run_worktree_locked_mid_attempt(self):
        wt1, wt2 = self.tmp / "wt-1", self.tmp / "wt-2"
        for wt, b in ((wt1, "w1"), (wt2, "w2")):
            subprocess.run([self.real, "worktree", "add", "-q", "-b", b, str(wt)], cwd=self.repo,
                           env=self.base, check=True)
        (self.run_dir / "state.json").write_text(json.dumps({"_run": {"work": str(wt1)}}))
        aid = self.new(cap=3)
        p = self.supervise(aid, "sleep", wait=False)
        self.assertTrue(wait_for(lambda: os.path.realpath(wt1) in self._locks()))
        self.assertNotIn(os.path.realpath(wt2), self._locks())
        # the background run creates a ticket worktree mid-attempt
        (self.run_dir / "state.json").write_text(json.dumps(
            {"_run": {"work": str(wt1)}, "7": {"worktree": str(wt2)}}))
        self.assertTrue(wait_for(lambda: self._locks().get(os.path.realpath(wt2)) == aid))
        self.assertTrue(wait_for(lambda: str(wt2) in self.rec(aid)["locked"]))
        p.wait(timeout=20)
        self.assertEqual(self.rec(aid)["reason"], "cap")
        self.assertEqual(self._locks(), {})  # both released at the end

    def test_sweep_releases_locks_first_and_stale_ones(self):
        wt, wt2 = self.tmp / "wt-s", self.tmp / "wt-x"
        for w, b in ((wt, "s"), (wt2, "x")):
            subprocess.run([self.real, "worktree", "add", "-q", "-b", b, str(w)], cwd=self.repo,
                           env=self.base, check=True)
        (self.run_dir / "state.json").write_text(json.dumps({"_run": {"work": str(wt)}}))
        aid = self.new()
        subprocess.run([self.real, "worktree", "lock", "--reason", A.LOCK_PREFIX + aid, str(wt)],
                       cwd=self.repo, check=True)
        P.transact("prog", "attempt-start", {"id": aid, "supervisor": {"pid": 1, "pid_start": "x"},
                                             "session_id": "s", "ts": 0})
        old = A.unlock_worktrees
        A.unlock_worktrees = lambda paths: None  # an unlock that fails
        try:
            self.assertEqual(A.sweep("prog"), [])
        finally:
            A.unlock_worktrees = old
        self.assertEqual(self.rec(aid)["status"], "running")  # not terminal while its lock stands
        self.assertEqual(A.sweep("prog"), [aid])
        self.assertEqual(self._locks(), {})
        # a finished attempt whose lock outlived it (supervisor crashed after its terminal commit)
        P.transact("prog", "set", {"target": "a", "fields": {}}) if False else None
        done = self.new()
        P.transact("prog", "attempt-start", {"id": done, "supervisor": {"pid": 1, "pid_start": "x"},
                                             "session_id": "s", "ts": 0})
        P.transact("prog", "attempt-exit", {"id": done, "exit_code": 0, "reason": "exit", "ts": 0})
        P.transact("prog", "attempt-locked", {"id": done, "locked": [str(wt2)]})
        subprocess.run([self.real, "worktree", "lock", "--reason", A.LOCK_PREFIX + done, str(wt2)],
                       cwd=self.repo, check=True)
        self.assertEqual(A.sweep("prog"), [])
        self.assertEqual(self._locks(), {})


if __name__ == "__main__":
    unittest.main()
