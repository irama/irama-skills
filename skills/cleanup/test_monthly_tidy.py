#!/usr/bin/env python3
"""Hermetic self-check for monthly_tidy.py. Run: python3 skills/cleanup/test_monthly_tidy.py

Synthetic transcripts in a temp folder. Never touches real sessions or caches.
"""
import gzip
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import monthly_tidy as MT  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  [{detail}]"))
    if not cond:
        FAILS.append(name)


OLD = time.time() - 60 * 86400


def mk(home, proj, sid, text=None, age=OLD, nested=False):
    d = home / ".claude" / "projects" / proj
    f = (d / sid / "subagents" / "a.jsonl") if nested else d / f"{sid}.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text or (json.dumps({"cwd": "/somewhere", "n": sid}) + "\n") * 200)
    os.utime(f, (age, age))
    return f


with tempfile.TemporaryDirectory() as t:
    home = Path(t)
    plain = mk(home, "-p1", "s-plain")
    fresh = mk(home, "-p1", "s-fresh", age=time.time() - 86400)
    held = mk(home, "-p1", "s-held")
    claimed = mk(home, "-p1", "s-claimed")
    job = mk(home, "-p1", "s-job")
    parked_slug = mk(home, MT.slug(home / "wt-parked"), "s-parked")
    parked_cwd = mk(home, "-p2", "s-cwd", text=json.dumps({"cwd": str(home / "wt-parked" / "sub")}, separators=(",", ":")) + "\n")
    nested = mk(home, "-p1", "s-claimed", nested=True)  # subagent file under a claimed session folder
    dup = mk(home, "-p1", "s-dup"); Path(str(dup) + ".gz").write_bytes(b"x")
    holders = {"open": {str(held)}, "claimed": {"s-claimed"}, "parked": [str(home / "wt-parked")], "jobs": {"s-job"}}

    r = MT.tidy(home, dry_run=True, holders=holders)
    names = {Path(f).name for f in r["would_compress"]}
    check("dry run lists only the free old file", names == {"s-plain.jsonl"}, names)
    why = {Path(f).parent.name + "/" + Path(f).name: w for f, w in r["skipped"]}
    check("held, claimed, parked (slug and cwd), job sessions are skipped",
          {w for _, w in r["skipped"]} == {"held open", "conductor claim", "open job card", "parked worktree"} and len(r["skipped"]) == 6, r["skipped"])
    check("dry run changes nothing", plain.exists() and not Path(str(plain) + ".gz").exists())
    check("dry run reports the size", r["would_compress_bytes"] == plain.stat().st_size)

    # lsof or jobs hub failure: compress nothing
    bad = dict(holders, open=None)
    check("unknown holders: nothing compressed", not MT.tidy(home, dry_run=True, holders=bad)["would_compress"])

    # real pass (caches and kb faked out)
    MT.cache_prunes = lambda: []
    MT.kb_ingest = lambda h: True
    mtime, size = plain.stat().st_mtime_ns, plain.stat().st_size
    body = plain.read_bytes()
    r = MT.tidy(home, holders=holders)
    gz = Path(str(plain) + ".gz")
    check("compressed: gz exists, original gone", gz.exists() and not plain.exists(), r)
    check("gz decompresses to identical bytes", gzip.open(gz).read() == body)
    check("gz carries the source mtime", gz.stat().st_mtime_ns == mtime)
    check("held file untouched", held.exists() and not Path(str(held) + ".gz").exists())
    check("no temp file left", not list(home.glob("**/*.tmp")))
    check("bytes saved logged", r["bytes_saved"] == size - gz.stat().st_size > 0 and (home / ".claude/cleanup/monthly-tidy.log").exists())

    # corrupt gzip: original kept
    victim = mk(home, "-p1", "s-corrupt")
    def bad_open(path, mode="rb"):
        class F:
            def __enter__(s): return s
            def __exit__(s, *a): pass
            def read(s, n): raise EOFError("corrupt")
        return F()
    r = MT.tidy(home, holders=dict(holders, claimed=set(), jobs=set()) | {"open": set()}, opener=bad_open)
    check("corrupt gzip keeps the original", victim.exists() and not Path(str(victim) + ".gz").exists()
          and any("s-corrupt" in f["file"] for f in r["failed"]) and not list(home.glob("**/*.tmp")), r)

    # changed during compress: kept
    mismatch = mk(home, "-p1", "s-mismatch")
    def touch_open(path, mode="rb"):
        os.utime(mismatch, (OLD + 5, OLD + 5))
        return gzip.open(path, mode)
    try:
        MT.compress(mismatch, opener=touch_open); ok = False
    except ValueError:
        ok = mismatch.exists() and not Path(str(mismatch) + ".gz").exists()
    check("source changed mid-write keeps the original", ok)

    # P1: open job card guard reads the session id off a realistic `jobs.py list` payload
    jhome = Path(t) / "jh"; ja = jhome / ".claude/skills/jobs/assets"; ja.mkdir(parents=True)
    (ja / "jobs.py").write_text("")
    (jhome / ".config/jobs").mkdir(parents=True)
    (jhome / ".config/jobs/claims.json").write_text(json.dumps({"7": "9f1c0e5e-uuid4-claim-token"}))
    payload = {"jobs": [{"id": 7, "title": "x", "column": "in_progress", "session_id": "s-job-real"}], "next_cursor": None}
    real_sh = MT.sh
    MT.sh = lambda argv, timeout=600: (0, json.dumps(payload))
    got = MT.job_sessions(jhome)
    MT.sh = lambda argv, timeout=600: (1, "hub down")
    down = MT.job_sessions(jhome)
    MT.sh = real_sh
    check("job guard keys on the list payload's session id, not claims.json", got == {"s-job-real"}, got)
    check("jobs list failure: compress nothing", down is None)

    # P2: lsof timeout or OSError aborts; ps failure aborts
    import subprocess
    real_run = subprocess.run
    def boom(*a, **k): raise subprocess.TimeoutExpired("lsof", 1)
    subprocess.run = boom
    check("lsof timeout returns None", MT.open_paths() is None)
    check("ps failure returns None", MT.live_text() is None)
    subprocess.run = real_run

    # P4: a session id in a running claude's arguments, or a live register session, is skipped
    live = mk(home, "-p1", "s-live-ps"); reg = mk(home, "-p1", "s-live-reg")
    h4 = dict(holders, open=set(), claimed=set(), jobs=set(), ps="claude --resume s-live-ps", live={"s-live-reg"})
    r = MT.tidy(home, dry_run=True, holders=h4)
    sk = {Path(f).name: w for f, w in r["skipped"]}
    check("ps argument and live register session are skipped",
          sk.get("s-live-ps.jsonl") == "live session" and sk.get("s-live-reg.jsonl") == "live session", sk)
    r = MT.tidy(home, dry_run=True, holders=dict(h4, ps=None))
    check("ps failure aborts the pass", not r["would_compress"] and r.get("aborted"), r)

    # P2 window: an append landing after the rename keeps the original and no .gz
    win = mk(home, "-p1", "s-window")
    real_rename = os.rename
    def rename_then_append(a, b):
        real_rename(a, b)
        if str(b).endswith(".tidy-old"):
            with open(b, "ab") as fh: fh.write(b"late\n")
    os.rename = rename_then_append
    try:
        MT.compress(win); ok = False
    except ValueError:
        ok = True
    finally:
        os.rename = real_rename
    check("append during the rename window keeps the original", ok and win.exists() and win.read_bytes().endswith(b"late\n")
          and not Path(str(win) + ".gz").exists() and not list(home.glob("**/*.tmp")) and not list(home.glob("**/*.tidy-old")))

    # P3: a planted symlink at the temp name is not followed
    sym = mk(home, "-p1", "s-sym"); victim_f = home / "victim.txt"; victim_f.write_text("keep")
    os.symlink(victim_f, str(sym) + ".gz.tmp")
    MT.compress(sym)
    check("symlink at the temp name is not followed", victim_f.read_text() == "keep" and Path(str(sym) + ".gz").exists())

    # P3: install guard names every reader lacking the literal
    h3 = Path(t) / "h3"; (h3 / "LOCAL-DEV/xagent/kb").mkdir(parents=True)
    (h3 / "LOCAL-DEV/xagent/kb/sessions.py").write_text('".jsonl.gz"')
    miss = MT.readers_ready(h3)
    real_readers = MT.reader_files
    check("guard covers all six readers", len(MT.reader_files(h3)) == 6, MT.reader_files(h3))

    # install refuses when a reader lacks .gz support; plist holds no home path
    home2 = Path(t) / "h2"; (home2 / "LOCAL-DEV/xagent/kb").mkdir(parents=True)
    (home2 / "LOCAL-DEV/xagent/kb/sessions.py").write_text("no support")
    check("install refused: kb lacks .gz", any("kb" in m for m in MT.readers_ready(home2)))
    (home2 / "LOCAL-DEV/xagent/kb/sessions.py").write_text('x.endswith(".jsonl.gz")')
    check("kb with .gz support passes the kb probe", not any("kb" in m for m in MT.readers_ready(home2)))
    src = Path(HERE, "monthly_tidy.py").read_text()
    check("source has no hard-coded home path", "/Users/" not in src and "@" not in src.split('"""')[1])

print("\nFAILED: " + ", ".join(FAILS) if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
