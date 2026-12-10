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
