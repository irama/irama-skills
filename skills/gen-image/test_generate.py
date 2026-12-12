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
print("ok")
