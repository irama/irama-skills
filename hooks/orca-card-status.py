#!/usr/bin/env python3
"""Stop hook: move this thread's Orca card to in-review (claim is waiting-on-user) or in-progress.

Reads one small state file, never the register or `orca`; the `orca` call runs detached and only
when the column changes. Fails open and silent. See skills/threads/assets/orca_card.py.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills" / "threads" / "assets"))

try:
    import orca_card
    p = json.load(sys.stdin)
    orca_card.on_stop(p.get("session_id") or "", p.get("cwd") or "")
except Exception:
    pass
