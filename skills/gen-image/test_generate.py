#!/usr/bin/env python3
"""No-network checks for generate.py argument branching. Run: python3 test_generate.py"""
import argparse
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import generate as g


def args(**kw):
    d = dict(prompt="p", model="gpt25", quality=None, background=None, mask=None,
             size="16:9", ref=[])
    d.update(kw)
    return argparse.Namespace(**d)


def refused(**kw):
    try:
        g.build_body(args(**kw), lambda p: "https://up/x.png")
    except SystemExit as e:
        return str(e.code)
    return None


up = lambda p: "https://up/" + os.path.basename(p)
assert g.build_body(args(model="nb3"), up)["quality"] == "2K"
assert g.build_body(args(model="nb3", quality="4K", background="transparent"), up)["background"] == "transparent"
assert g.build_body(args(), up)["quality"] == "high"
assert refused(model="nb3", quality="high")
assert refused(model="gpt25", quality="2K")
assert refused(model="nb2", quality="2K")
assert refused(model="nb2", background="transparent")
assert refused(model="nb2", mask="https://x/m.png", ref=["https://x/a.png"])
assert refused(model="nb3", mask="https://x/m.png")  # mask without ref
assert refused(model="nb3", ref=["/no/such/file.png"])
with tempfile.NamedTemporaryFile(suffix=".png") as f:
    b = g.build_body(args(model="nb3", ref=[f.name, "https://x/a.png"], mask=f.name), up)
    assert b["image_urls"] == ["https://up/" + os.path.basename(f.name), "https://x/a.png"]
    assert b["mask_url"].startswith("https://up/")
assert g.billed({"usage": {"cost": {"usd": 0.05}}}) == 0.05 and g.billed({}) is None

# finish(): a `done` task-log line is written on empty results and on a post-submit error.
import json
import time as _t
g.time.sleep = lambda s: None


def run_finish(fake):
    log = tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False).name
    g.call = fake
    a = argparse.Namespace(timeout=60, task_log=log, out=log + ".png", all_results=False)
    try:
        g.finish(a, "k", "t1")
    except SystemExit as e:
        msg = str(e.code)
    lines = [json.loads(l) for l in open(log)]
    os.remove(log)
    return msg, lines


msg, lines = run_finish(lambda p, k, b=None: {"status": "completed", "results": [],
                                              "usage": {"cost": {"usd": 0.01}}})
assert lines[-1]["event"] == "done" and lines[-1]["results"] == 0 and lines[-1]["cost"] == 0.01

def boom(p, k, b=None):
    raise g.urllib.error.URLError("net down")
msg, lines = run_finish(boom)
assert lines[-1]["status"] == "error" and lines[-1]["cost"] is None and "t1" in msg
assert lines[-1]["task_id"] == "t1"
print("ok")
