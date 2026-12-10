#!/usr/bin/env python3
"""Self-check for orca_card.py. Run: python3 skills/threads/assets/test_orca_card.py

Synthetic home folder and a fake slow `orca`, all in a temp folder."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import orca_card as OC  # noqa: E402

FAILS = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        FAILS.append(name)


tmp = Path(tempfile.mkdtemp())
os.environ["HOME"] = str(tmp)
ENV = {"ORCA_AGENT_SESSION_ID": "x"}

# rename skipped for fixed, done for automatic
calls = []


def fake(mode):
    def run(args):
        calls.append(args)
        out = json.dumps({"result": {"worktree": {"displayNameMode": mode}}}) if args[1] == "show" else "{}"
        return subprocess.CompletedProcess(args, 0, out, "")
    return run


check("rename skipped for fixed", OC.rename_if_automatic("/p", "n", fake("fixed")) is False
      and not any("--display-name" in c for c in calls))
calls.clear()
check("rename done for automatic", OC.rename_if_automatic("/p", "App · t", fake("automatic")) is True
      and any("--display-name" in c for c in calls))
check("orca failure never raises", OC.rename_if_automatic("/p", "n", lambda a: 1 / 0) is False)

# topic cut at a word boundary
t = OC.topic("fix the very long running thing that keeps going on")
check("topic <= 30 at a word", len(t) <= 30 and t == "fix the very long running")

# the selector uses the worktree root, found by walking up to .git (file or folder)
root = tmp / "wt"
(root / "sub" / "deep").mkdir(parents=True)
(root / ".git").write_text("gitdir: x")
check("subfolder resolves to the root", OC.worktree_root(str(root / "sub" / "deep")) == str(root.resolve()))
calls.clear()
OC.set_status(str(root / "sub"), "completed", fake("automatic"))
check("set uses path:<root>", calls and calls[-1][3] == f"path:{root.resolve()}")
check("no .git above: path unchanged", OC.worktree_root(str(tmp)) == str(tmp.resolve()))

# stop: status call only when it changes
spawned = []
sp = lambda *a: spawned.append(a)
OC.on_claim("s1", "app", "build the thing", "/wt", spawner=sp, env=ENV)
check("claim spawns a rename", spawned == [("rename", "/wt", "app · build the thing")])
spawned.clear()
check("first stop sets in-progress", OC.on_stop("s1", "/wt", sp, ENV) == "in-progress" and len(spawned) == 1)
check("state not written before the set succeeds", OC.read_state("s1").get("orca") is None
      and spawned[-1] == ("status", "/wt", "in-progress", "s1"))
OC.write_state("s1", orca="in-progress")  # what the child does on success
check("unchanged stop makes no call", OC.on_stop("s1", "/wt", sp, ENV) is None and len(spawned) == 1)
OC.on_signoff("s1", "waiting-on-user")
check("waiting-on-user sets in-review", OC.on_stop("s1", "/wt", sp, ENV) == "in-review" and len(spawned) == 2)
OC.write_state("s1", orca="in-review")
OC.on_signoff("s1", "done")
check("back to in-progress", OC.on_stop("s1", "/wt", sp, ENV) == "in-progress")
OC.write_state("s1", orca="completed")
check("completed is sticky", OC.on_stop("s1", "/wt", sp, ENV) is None)
check("no Orca, no call", OC.on_stop("s2", "/wt", sp, {}) is None and OC.on_claim("s2", "a", "n", "/wt", sp, {}) is None)
check("no Orca, no rename", ("rename", "/wt", "a · n") not in spawned[3:])

# hook timing under 50 ms of work with a slow fake orca on PATH (the call must be detached)
bindir = tmp / "bin"
bindir.mkdir()
(bindir / "orca").write_text("#!/bin/sh\nsleep 2\n")
(bindir / "orca").chmod(0o755)
OC.write_state("s3", claim="waiting-on-user")
env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", HOME=str(tmp), ORCA_AGENT_SESSION_ID="x")
hook = HERE.parent.parent.parent / "hooks" / "orca-card-status.py"
t0 = time.perf_counter()
subprocess.run([sys.executable, str(hook)], input=json.dumps({"session_id": "s3", "cwd": str(tmp)}),
               text=True, env=env, timeout=10)
dt = time.perf_counter() - t0
print(f"hook wall time {dt * 1000:.0f} ms (includes interpreter start)")
check("hook returns before the slow orca (< 1 s)", dt < 1.0)
for _ in range(60):  # the detached child writes the state once the slow orca returns
    if OC.read_state("s3").get("orca") == "in-review":
        break
    time.sleep(0.1)
check("hook recorded in-review after the set", OC.read_state("s3").get("orca") == "in-review")
# the real spawn against a slow orca on PATH: on_stop must return in under 50 ms
os.environ["PATH"] = f"{bindir}:{os.environ['PATH']}"
os.environ["ORCA_AGENT_SESSION_ID"] = "x"
OC.write_state("s4", claim="waiting-on-user")
t0 = time.perf_counter()
OC.on_stop("s4", str(root), env=ENV)
check("on_stop with real spawn < 50 ms", time.perf_counter() - t0 < 0.05)

sys.exit(1 if FAILS else 0)
