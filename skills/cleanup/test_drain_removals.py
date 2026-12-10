#!/usr/bin/env python3
"""Hermetic self-check for drain_removals.py. Run: python3 skills/cleanup/test_drain_removals.py

Synthetic repos and a fake `orca` on PATH, all in a temp folder.
"""
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import drain_removals as DR  # noqa: E402

FAILS = []
GENV = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null", GIT_AUTHOR_NAME="t",
            GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
FAKE = """#!{py}
import json, os, shutil, sys
a = sys.argv[1:]
if a[:2] == ["agent", "list"]:
    print(json.dumps({{"result": {{"agents": [{{"state": os.environ.get("FAKE_STATE", "done")}}]}}}}))
elif a[:2] == ["worktree", "rm"]:
    if os.environ.get("FAKE_RM_NF"):
        shutil.rmtree(a[a.index("--worktree") + 1][5:]); print("selector_not_found"); sys.exit(1)
    if os.environ.get("FAKE_RM_FAIL"):
        print("boom"); sys.exit(1)
    p = a[a.index("--worktree") + 1][5:]
    open(os.environ["FAKE_LOG"], "a").write(" ".join(a) + "\\n")
    shutil.rmtree(p)
"""


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  [{detail}]"))
    if not cond:
        FAILS.append(name)


def git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True, env=GENV).stdout.strip()


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def setup(tmp, name):
    repo = tmp / f"repo-{name}"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a")
    git(repo, "add", "."); git(repo, "commit", "-qm", "init")
    wt = tmp / f"wt-{name}"
    git(repo, "worktree", "add", "-q", "-b", f"b-{name}", str(wt))
    return repo, wt


def entry(repo, wt, name, age=3600):
    return {"path": str(wt), "repo": str(repo), "branch": f"b-{name}", "tip": git(wt, "rev-parse", "HEAD"),
            "session_id": f"sess-{name}", "queued_at": iso(time.time() - age)}


def run(tmp, entries, **env):
    home = tmp / "home"
    (home / ".claude" / "cleanup").mkdir(parents=True, exist_ok=True)
    q = home / ".claude" / "cleanup" / "pending-removals.jsonl"
    q.write_text("".join(json.dumps(e) + "\n" for e in entries))
    os.environ.update({k: str(v) for k, v in env.items()})
    out = DR.drain(home=home)
    return out, [json.loads(x) for x in q.read_text().splitlines()]


with tempfile.TemporaryDirectory() as t:
    tmp = Path(t)
    bindir = tmp / "bin"; bindir.mkdir()
    (bindir / "orca").write_text(FAKE.format(py=sys.executable)); (bindir / "orca").chmod(0o755)
    os.environ["PATH"] = f"{bindir}:{os.environ['PATH']}"
    os.environ["FAKE_LOG"] = str(tmp / "rm.log")
    os.environ.pop("FAKE_STATE", None); os.environ.pop("FAKE_RM_FAIL", None); os.environ.pop("FAKE_RM_NF", None)

    # gone
    repo, wt = setup(tmp, "gone"); e = entry(repo, wt, "gone"); subprocess.run(["rm", "-rf", str(wt)])
    out, left = run(tmp, [e])
    check("gone: dropped and logged", out[0]["outcome"] == "gone" and not left, out)

    # not quiet: agent running, then transcript fresh
    repo, wt = setup(tmp, "busy"); e = entry(repo, wt, "busy")
    out, left = run(tmp, [e], FAKE_STATE="working")
    check("not quiet (agent running): kept, nothing logged", left == [e] and not out and wt.exists(), out)
    os.environ.pop("FAKE_STATE")
    tr = tmp / "home" / ".claude" / "projects" / "p"; tr.mkdir(parents=True); (tr / "sess-busy.jsonl").write_text("x")
    out, left = run(tmp, [e])
    check("not quiet (fresh transcript): kept", left == [e] and wt.exists(), out)
    old = time.time() - 3600; os.utime(tr / "sess-busy.jsonl", (old, old))
    out, left = run(tmp, [e])
    check("quiet transcript: removed, tag made", out[0]["outcome"] == "removed" and not wt.exists() and not left
          and git(repo, "tag", "-l", "cleanup/deleted/*") != "", out)

    # changed: new commit, then dirty file
    repo, wt = setup(tmp, "tip"); e = entry(repo, wt, "tip")
    (wt / "n.txt").write_text("n"); git(wt, "add", "."); git(wt, "commit", "-qm", "more")
    out, left = run(tmp, [e])
    check("tip changed: dropped, kept on disk", out[0]["outcome"] == "changed, kept" and not left and wt.exists(), out)
    repo, wt = setup(tmp, "dirty"); e = entry(repo, wt, "dirty"); (wt / "a.txt").write_text("edited")
    out, left = run(tmp, [e])
    check("dirty file: dropped, kept on disk", out[0]["outcome"] == "changed, kept" and wt.exists(), out)

    # secrets moved
    repo, wt = setup(tmp, "sec"); e = entry(repo, wt, "sec")
    (repo / ".gitignore").write_text(".env*\n"); git(repo, "add", "."); git(repo, "commit", "-qm", "ig")
    git(wt, "merge", "-q", "main"); e = entry(repo, wt, "sec")
    (wt / ".env.local").write_text("SECRET=1")
    out, left = run(tmp, [e])
    kept = list((tmp / "home" / ".claude" / "cleanup" / "drain-kept").glob("*/.env.local"))
    check("secrets moved out before rm", out[0]["outcome"] == "removed" and len(kept) == 1 and kept[0].read_text() == "SECRET=1", out)

    # tag clash
    repo, wt = setup(tmp, "clash"); e = entry(repo, wt, "clash")
    day = time.strftime("%Y%m%d", time.gmtime())
    (repo / "z").write_text("z"); git(repo, "add", "."); git(repo, "commit", "-qm", "z")
    git(repo, "tag", f"cleanup/deleted/b-clash-{day}", "HEAD")
    out, left = run(tmp, [e])
    check("tag clash: entry kept, worktree kept", out[0]["outcome"] == "tag clash" and left == [e] and wt.exists(), out)

    # rm failure removes the tag, then gave up after 7 days
    repo, wt = setup(tmp, "fail"); e = entry(repo, wt, "fail")
    out, left = run(tmp, [e], FAKE_RM_FAIL=1)
    check("rm failure: tag removed, entry kept", out[0]["outcome"] == "failed" and left == [e]
          and git(repo, "tag", "-l", "cleanup/deleted/*") == "", out)
    e2 = entry(repo, wt, "fail", age=8 * 86400)
    out, left = run(tmp, [e2], FAKE_RM_FAIL=1)
    check("gave up after 7 days: dropped", out[0]["outcome"] == "gave up" and not left, out)

    os.environ.pop("FAKE_RM_FAIL", None)

    # unsafe ignored file (not a secret, differs from main): kept
    repo, wt = setup(tmp, "ign")
    (repo / ".gitignore").write_text("*.dat\n"); git(repo, "add", "."); git(repo, "commit", "-qm", "ig")
    git(wt, "merge", "-q", "main"); e = entry(repo, wt, "ign"); (wt / "keep.dat").write_text("precious")
    out, left = run(tmp, [e])
    check("unsafe ignored file: kept on disk", out[0]["outcome"] == "changed, kept" and wt.exists(), out)

    # selector_not_found on rm counts as gone
    repo, wt = setup(tmp, "nf"); e = entry(repo, wt, "nf")
    out, left = run(tmp, [e], FAKE_RM_NF=1)
    check("selector_not_found: removed", out[0]["outcome"] == "removed" and not left, out)
    os.environ.pop("FAKE_RM_NF")

    # a bad entry does not stop the next one
    repo, wt = setup(tmp, "after"); e = entry(repo, wt, "after")
    out, left = run(tmp, [{"path": 5}, e])
    check("bad entry logged, next entry still drained", out[0]["outcome"] == "bad entry" and out[1]["outcome"] == "removed", out)

    # install writes a plist with run-time paths and makes the log folder
    home = tmp / "inst"; home.mkdir()
    calls = []
    DR.sh = lambda argv: (calls.append(argv), (0, ""))[1]
    DR.plist_path = lambda: home / "x.plist"
    os.environ["HOME"] = str(home)
    DR.install()
    pl = plistlib.loads((home / "x.plist").read_bytes())
    check("install: plist label and args", pl["Label"] == DR.LABEL and pl["ProgramArguments"][-1] == "drain"
          and pl["StartInterval"] == 900, pl)
    check("install: log folder made", (home / ".claude" / "cleanup").is_dir())
    check("source has no hard-coded home path", "/Users/" not in Path(HERE, "drain_removals.py").read_text())

print("\nFAILED: " + ", ".join(FAILS) if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
