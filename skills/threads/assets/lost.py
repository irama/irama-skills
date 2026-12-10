#!/usr/bin/env python3
"""/threads lost: sessions in an Orca workspace that vanished mid-turn.

Lists sessions from the last 14 days whose cwd is an Orca workspace, whose last
assistant text is not a final reply (no closing note, no `Committed` or later
state line), and whose workspace has no chat in `orca agent list`.

Transcripts are streamed line by line (plain or .jsonl.gz); the tail is kept in
a bounded deque, so no file is ever held whole.
"""
import collections
import gzip
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

DAYS = 14
AEST = timezone(timedelta(hours=10))  # Brisbane, no daylight saving
FINAL = ("Committed", "Merged", "Pushed", "Pruned", "Flushed")
STATE_LINE = re.compile(r"^###\s*(\w+)", re.M)
ORCA_DIRS = ("/orca/workspaces/", "/orca-workspaces/")


def opener(path):
    return gzip.open(path, "rt", errors="replace") if str(path).endswith(".gz") else open(path, errors="replace")


def text_of(msg):
    c = (msg or {}).get("content")
    if isinstance(c, str):
        return c
    return "\n".join(b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")


def scan(path):
    """One streamed pass: cwd, first user message, last assistant text, last timestamp."""
    cwd = first = last_text = ts = None
    mid = False
    with opener(path) as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            ts = d.get("timestamp") or ts
            cwd = d.get("cwd") or cwd
            kind = d.get("type")
            if kind in ("user", "assistant") and not d.get("isSidechain"):
                m = d.get("message") or {}
                # cut off mid-turn: the last record is a tool result or a tool call
                mid = kind == "user" or m.get("stop_reason") == "tool_use"
            if kind == "user" and first is None and not d.get("isSidechain"):
                t = text_of(d.get("message")).strip()
                if t and not t.startswith("<"):
                    first = t
            elif kind == "assistant" and not d.get("isSidechain"):
                t = text_of(d.get("message")).strip()
                if t:
                    last_text = t
    return {"cwd": cwd, "first": first or "", "last_text": last_text or "", "ts": ts, "mid": mid}


def is_final(last_text, closing_hit):
    if closing_hit:
        return True
    return any(s.startswith(FINAL) for s in STATE_LINE.findall(last_text))


def closing_text(closings):
    """All closing notes as one string, read once (small files, not transcripts)."""
    return "\n".join(p.read_text(errors="replace") for p in Path(closings).glob("*.md"))


def orca_json(args):
    try:
        out = subprocess.run(["orca", *args, "--json"], capture_output=True, text=True, timeout=20).stdout
        return json.loads(out)["result"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None


def shown_paths(agents):
    """Workspace paths that still show a chat. worktreeId is `<repo id>::<path>`."""
    return {a["worktreeId"].split("::", 1)[-1] for a in agents if a.get("worktreeId")}


def find_lost(projects, closings, agents, worktrees, now=None, days=DAYS):
    now = now or time.time()
    shown = shown_paths(agents)
    notes = closing_text(closings)
    names = {w["path"]: w.get("displayName") for w in worktrees}
    out = []
    # worktree sessions write under the main repo's project folder, so scan all
    for path in Path(projects).glob("*/*.jsonl*"):
        if not re.search(r"\.jsonl(\.gz)?$", path.name) or now - path.stat().st_mtime > days * 86400:
            continue
        sid = path.name.split(".jsonl")[0]
        info = scan(path)
        cwd = info["cwd"] or ""
        if info["first"].startswith("Generate a short git branch name"):
            continue  # Orca's own helper call, not a chat
        if not any(m in cwd + "/" for m in ORCA_DIRS) or cwd in shown:
            continue
        if is_final(info["last_text"], sid in notes):
            continue
        when = datetime.fromtimestamp(path.stat().st_mtime, AEST).strftime("%Y-%m-%d %H:%M AEST")
        repo = cwd.split("/workspaces/", 1)[-1].split("/")[0] if "/workspaces/" in cwd else Path(cwd).parent.name
        out.append({"session": sid, "repo": repo, "name": names.get(cwd) if os.path.isdir(cwd) else None,
                    "cwd": cwd, "first": " ".join(info["first"].split())[:120], "when": when,
                    "mtime": path.stat().st_mtime, "mid": info["mid"]})
    return sorted(out, key=lambda r: (not r["mid"], -r["mtime"]))


def render(rows):
    lines = []
    for r in rows:
        name = r["name"] or "(workspace gone: recreate it from its branch)"
        lines.append(f"{r['repo']}  [{name}]  {r['when']}{'  CUT OFF MID-TURN' if r['mid'] else ''}\n  \"{r['first']}\"\n"
                     f"  Get it back: open or recreate the workspace, start a chat, /resume, pick {r['session']}")
    lines.append('Not here? Full-text search: orca search "<words>"')
    return "\n".join(lines)


def main():
    agents = (orca_json(["agent", "list"]) or {}).get("agents")
    if agents is None:
        sys.exit("orca agent list failed: cannot tell which chats are still open")
    wts = (orca_json(["worktree", "list"]) or {}).get("worktrees", [])
    home = Path.home() / ".claude"
    print(render(find_lost(home / "projects", home / "closings", agents, wts)))


def selftest():
    import tempfile
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        proj, clos = t / "p" / "main", t / "closings"
        proj.mkdir(parents=True)
        clos.mkdir()
        wsp = t / "orca" / "workspaces" / "app"
        (wsp / "w1").mkdir(parents=True), (wsp / "w2").mkdir(), (wsp / "w3").mkdir()

        def sess(sid, cwd, last, gz=False, first="Fix the thing " + "x" * 200):
            recs = [{"type": "user", "cwd": str(cwd), "timestamp": "2026-12-10T01:00:00Z",
                     "message": {"role": "user", "content": first}},
                    {"type": "assistant", "cwd": str(cwd), "message": {"content": [{"type": "text", "text": last}]}}]
            if last.startswith("Working"):
                recs[1]["message"]["stop_reason"] = "tool_use"
            body = "".join(json.dumps(r) + "\n" for r in recs)
            f = proj / (sid + (".jsonl.gz" if gz else ".jsonl"))
            (gzip.open(f, "wt") if gz else open(f, "w")).write(body)
        sess("lost-1", wsp / "w1", "Working on it, running tests", gz=True)   # lost, compressed
        sess("done-2", wsp / "w1", "## App\n\n### Committed\n\nDone.")        # finished
        sess("open-3", wsp / "w2", "Still going")                              # chat still shown
        sess("closed-4", wsp / "w3", "Midway")                                 # closing note exists
        sess("plain-5", t, "Midway")                                           # not an Orca cwd
        (clos / "note.md").write_text("session closed-4")
        agents = [{"worktreeId": f"r::{wsp / 'w2'}"}]
        rows = find_lost(proj.parent, clos, agents, [{"path": str(wsp / "w1"), "displayName": "My chat"}])
        assert [r["session"] for r in rows] == ["lost-1"], rows
        assert rows[0]["name"] == "My chat" and len(rows[0]["first"]) == 120 and rows[0]["repo"] == "app"
        assert rows[0]["mid"] and "MID-TURN" in render(rows)
        assert "orca search" in render(rows) and "lost-1" in render(rows)
        assert find_lost(proj.parent, clos, agents, [], now=time.time() + 15 * 86400) == []
    print("lost selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
