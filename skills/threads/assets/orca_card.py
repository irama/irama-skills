#!/usr/bin/env python3
"""Orca card name and column for a thread. Stdlib only. Every call is skipped outside an Orca
workspace and never raises: a card is a courtesy, never a reason to fail a claim or a turn.

State file (one per session): ~/.claude/state/orca-card/<session>.json
  {"claim": "<last claim status>", "orca": "<last column this module set>"}
The Stop hook reads only this file, never the register (0.3 s) and never `orca` (0.4 s).

CLI (used by register.py and the shipping skills):
  orca_card.py rename <path> <name>            rename if displayNameMode is automatic (run detached)
  orca_card.py complete [--session <id>] [<path>]  set the column to completed, sticky until the next claim
"""
import json
import os
import subprocess
import sys
from pathlib import Path

TOPIC_MAX = 30


def in_orca(env=None):
    return bool((os.environ if env is None else env).get("ORCA_AGENT_SESSION_ID"))


def state_file(session):
    return Path.home() / ".claude" / "state" / "orca-card" / f"{session}.json"


def read_state(session):
    try:
        d = json.loads(state_file(session).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(session, **kv):
    try:
        f = state_file(session)
        f.parent.mkdir(parents=True, exist_ok=True)
        d = {**read_state(session), **kv}
        tmp = f.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(d))
        os.replace(tmp, f)
    except OSError:
        pass


def topic(note, limit=TOPIC_MAX):
    """The note cut to about `limit` characters at a word boundary."""
    note = " ".join((note or "").split())
    if len(note) <= limit:
        return note
    cut = note[:limit].rsplit(" ", 1)[0]
    return cut or note[:limit]


def card_name(app, note):
    t = topic(note)
    return f"{app} · {t}" if t else ""


def worktree_root(path):
    """Nearest folder at or above `path` that holds `.git` (file or folder); Orca takes only that root."""
    p = Path(path).resolve()
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return str(d)
    return str(p)


def _orca(args, timeout=10):
    return subprocess.run(["orca", *args], capture_output=True, text=True, timeout=timeout)


def rename_if_automatic(path, name, run=_orca):
    """Rename the card only when Orca says displayNameMode is automatic. True when renamed."""
    path = worktree_root(path)
    try:
        r = run(["worktree", "show", "--worktree", f"path:{path}", "--json"])
        wt = json.loads(r.stdout)["result"]["worktree"]
        if wt.get("displayNameMode") != "automatic":
            return False
        return run(["worktree", "set", "--worktree", f"path:{path}", "--display-name", name, "--json"]).returncode == 0
    except Exception:
        return False


def set_status(path, status, run=_orca):
    path = worktree_root(path)
    try:
        return run(["worktree", "set", "--worktree", f"path:{path}", "--workspace-status", status, "--json"]).returncode == 0
    except Exception:
        return False


def spawn(*args):
    """Run this module detached, so the caller returns at once. Failure is silent."""
    try:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), *args], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def on_claim(session, repo, note, cwd, spawner=spawn, env=None):
    """register.py claim: record the status, name the card in the background."""
    if not session:
        return
    write_state(session, claim="in-progress", orca=None)  # a new claim reopens a completed card
    if in_orca(env) and cwd:
        name = card_name(repo, note)
        if name:
            spawner("rename", cwd, name)


def on_signoff(session, status):
    if session:
        write_state(session, claim=status)


def wanted(state):
    return "in-review" if state.get("claim") == "waiting-on-user" else "in-progress"


def on_stop(session, cwd, spawner=spawn, env=None):
    """Stop hook body. Reads one small file; sets the column detached, only when it changes."""
    if not (session and cwd and in_orca(env)):
        return None
    st = read_state(session)
    if st.get("orca") == "completed":
        return None
    want = wanted(st)
    if st.get("orca") == want:
        return None
    spawner("status", cwd, want, session)  # the child writes orca= only after the set succeeds
    return want


def main(argv):
    a = argv[1:]
    if not a or not in_orca():
        return 0
    if a[0] == "rename" and len(a) == 3:
        rename_if_automatic(a[1], a[2])
    elif a[0] == "status" and len(a) in (3, 4):
        if set_status(a[1], a[2]) and len(a) == 4:
            write_state(a[3], orca=a[2])
    elif a[0] == "complete":
        rest, sid = a[1:], None
        if rest[:1] == ["--session"] and len(rest) >= 2:
            sid, rest = rest[1], rest[2:]
        path = rest[0] if rest else os.getcwd()
        if set_status(path, "completed") and sid:
            write_state(sid, orca="completed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
