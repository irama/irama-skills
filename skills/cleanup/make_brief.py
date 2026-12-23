#!/usr/bin/env python3
"""Rows and brief for /cleanup (spec sections 4 and 5).

  make_brief.py rows  <discover.json> --run-dir DIR   discover JSON -> DIR/rows.json, plus one
                                                      DIR/abandoned/<key>.prompt.md per Abandoned row
  make_brief.py brief <DIR/rows.json> [--read-only] [--render]
                                                      rows (+ any <key>.answer.md a subagent wrote)
                                                      -> DIR/cleanup.md (and .html with --render)

Read-only: git reads, register reads, transcript streaming. Nothing on disk changes outside DIR.
"""
import argparse
import html
import importlib.util
import gzip
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import discover as D  # noqa: E402
import resume as RS  # noqa: E402

DIFF_CAP = 400
EXCERPT_CAP = 2000
MAX_TRANSCRIPTS = 15  # ponytail: newest 15 candidate transcripts per row; widen if a session is missed
MAX_HANDOFF_BYTES = 64 * 1024
ENV = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")

PUSH_NOW, PUSH_LATER, HOLD = "Push now", "Push when the running work lands", "Hold, ask me again next cleanup"
RESUME, MERGE, PARK, DELETE = "Resume from its handoff", "Merge and push", "Park for 30 days", "Delete"
REMOVE_VOL, KEEP_VOL = "Remove this volume", "Keep it"
# A run row (every Abandoned worktree of one driver or conductor run) has run-level roads, offered in this order.
RUN_RESUME, RUN_DELETE, INVESTIGATE = "Resume, complete the work, and flush all", "Delete all", "Investigate"
RUN_ORDER = [MERGE, RUN_RESUME, RUN_DELETE, INVESTIGATE, PARK]
NO_DIFF = {"text": "", "lines": 0, "truncated": False, "stat": ""}
HELD_STATES = {"waiting-on-user", "blocked"}
LABELS = ["Mission", "Status", "Why it stopped", "Recommended"]
OLD_LABELS = ["For you", "What the change does", "How far it got"]  # answers written before the v2 format still read
# The owner's fixed Status keywords (11 Dec 2026). A subagent's Status line must start with one of these exact strings.
STATUSES = ["Finished -> Pushed", "Finished -> Merged", "Finished -> Committed",
            "Partial -> Pushed", "Partial -> Merged", "Partial -> Committed",
            "Abandoned changes", "No work started"]
# One question for every finished worktree, and one for every clear volume removal. Keys are fixed: the brief-id is per run.
BULK_KEY, BULK_DELETE = "bulk-finished", "Delete all of them"
VOL_BULK_KEY, VOL_BULK_REMOVE = "bulk-volumes", "Remove all of them"
BULK_OPTIONS = {BULK_KEY: BULK_DELETE, VOL_BULK_KEY: VOL_BULK_REMOVE}


def git(cwd, *args):
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, env=ENV, timeout=30)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def under(p, root):
    p, root = os.path.realpath(p), os.path.realpath(root)
    return p == root or p.startswith(root + os.sep)


def home_rel(p):
    h = str(Path.home())
    return "~" + p[len(h):] if p.startswith(h + os.sep) else p


def sha7(s):
    return (s or "0000000")[:7]


def slug(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-")


# ── push rows ────────────────────────────────────────────────────────────────

def push_recommendation(held, running):
    """Spec section 5 table: Hold beats everything, then running work defers, else push now."""
    if held:
        return HOLD
    return PUSH_LATER if running else PUSH_NOW


MERGE_RE = re.compile(r"^merge (\S+) into ")


def push_row(repo, self_cwd):
    name = Path(repo["path"]).name
    wts = repo["worktrees"]
    # The run's own worktree is this cleanup thread, not work that will land on the default branch.
    running = [Path(w["path"]).name for w in wts if w["group"] == "Running" and not under(self_cwd, w["path"])]
    held = [{"thread": c.get("thread"), "key": c.get("key"), "state": c.get("state"), "note": c.get("note") or ""}
            for c in repo["push"]["held_claims"]]
    commits = [{"sha": c["sha"], "subject": c["subject"], "date": c["author_date"][:10],
                "from": (MERGE_RE.match(c["subject"]) or [None, ""])[1]} for c in repo["push"]["commits"]]
    return {"key": f"push-{slug(name)}-{sha7(commits[-1]['sha'])}", "repo": name, "path": repo["path"],
            "default_branch": repo["default_branch"], "commits": commits, "running": running, "held": held,
            "ready": [Path(w["path"]).name for w in wts if w["group"] == "Ready"],
            "options": [PUSH_NOW, PUSH_LATER, HOLD], "recommendation": push_recommendation(held, running)}


# ── abandoned rows: the inputs one subagent gets ─────────────────────────────

def diff_of(path, base):
    """Working tree against the merge base, capped; a longer diff keeps a by-file summary."""
    if not base:
        return {"text": "", "lines": 0, "truncated": False, "stat": ""}
    full = git(path, "diff", "--no-color", "--no-ext-diff", base) or ""
    lines = full.splitlines()
    out = {"lines": len(lines), "truncated": len(lines) > DIFF_CAP, "text": "\n".join(lines[:DIFF_CAP]), "stat": ""}
    if out["truncated"]:
        out["stat"] = (git(path, "diff", "--stat=120", base) or "").rstrip()
    return out


def merge_base(path, repo, tip):
    ref = f"origin/{repo['default_branch']}" if repo["has_origin"] else repo["default_branch"]
    mb = git(path, "merge-base", ref, tip) or git(path, "merge-base", repo["default_branch"], tip)
    return mb.strip() if mb else None


def needles(w):
    n = [w["path"], home_rel(w["path"]), "/" + Path(w["path"]).name]
    return n + ([w["branch"]] if w.get("branch") else [])


def mentions(fp, keys):
    try:
        with open(fp, "rb") as fh:
            text = fh.read(MAX_HANDOFF_BYTES).decode("utf-8", "ignore")
    except OSError:
        return False
    return any(k in text for k in keys)


def find_handoffs(w, main):
    keys = needles(w)
    found = []
    for root in dict.fromkeys([w["path"], main]):
        ls = git(root, "ls-files", "-co", "--exclude-standard") or ""
        cands = [Path(root) / f for f in ls.splitlines() if "handoff" in f.lower()]
        cands += list((Path(root) / ".scratch").glob("driver-runs/*/handoffs/*.md"))
        found += [str(p) for p in cands[:500] if p.is_file() and mentions(p, keys)]
    return sorted(set(found))


def find_closings(w, home):
    keys = [k for k in needles(w) if not k.startswith("/") or os.sep in k[1:]]  # a bare folder name is too loose here
    d = home / ".claude" / "closings"
    return sorted(str(p) for p in d.glob("*.md") if mentions(p, keys)) if d.is_dir() else []


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def excerpt(transcript):
    """First user message and last assistant message, streamed, each capped."""
    first, last = None, None
    try:
        with _open_text(transcript) as fh:
            for line in fh:
                if '"type":"user"' not in line and '"type":"assistant"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                msg = rec.get("message") or {}
                t = text_of(msg.get("content")).strip()
                if not t:
                    continue
                if rec.get("type") == "user" and first is None and not rec.get("isMeta"):
                    first = t
                elif rec.get("type") == "assistant":
                    last = t
    except OSError:
        return None
    return {"transcript": transcript, "first_user": (first or "")[:EXCERPT_CAP], "last_assistant": (last or "")[:EXCERPT_CAP]}


def _open_text(p):
    """Read a transcript as text; a .gz one is streamed, never unzipped to disk."""
    if str(p).endswith(".gz"):
        return gzip.open(p, "rt", encoding="utf-8", errors="ignore")
    return open(p, encoding="utf-8", errors="ignore")


def encode(p):
    return re.sub(r"[^A-Za-z0-9]", "-", p)


def find_session(w, main, home, register_sessions):
    """The session that entered the worktree: the warden's cwd index first, then a bounded scan."""
    for s in register_sessions:
        if s.get("cwd") and under(s["cwd"], w["path"]) and s.get("transcript"):
            return s["transcript"]
    born = w.get("folder_birthtime") or w.get("folder_ctime") or 0
    proj = home / ".claude" / "projects"
    cands = []
    for d in dict.fromkeys([encode(w["path"]), encode(main)]):
        for ext in ("*.jsonl", "*.jsonl.gz"):
            cands += [p for p in (proj / d).glob(ext) if p.stat().st_mtime >= born]
    needle = f'"cwd":"{w["path"]}'
    for p in sorted(cands, key=lambda p: p.stat().st_mtime, reverse=True)[:MAX_TRANSCRIPTS]:
        try:
            with _open_text(p) as fh:
                if any(needle in line for line in fh):
                    return str(p)
        except OSError:
            continue
    return None


def load_register_sessions(home):
    path = home / ".claude" / "skills" / "threads" / "assets" / "register.py"
    try:
        spec = importlib.util.spec_from_file_location("cleanup_register_rows", path)
        reg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reg)
        return [{"cwd": s.get("cwd"), "transcript": reg.transcript_of(s)} for s in reg.sessions(reg.read()).values()]
    except Exception:  # no register: fall back to the transcript scan
        return []


def abandoned_options(w, handoffs, commits):
    opts = [RESUME] if handoffs else []
    if w.get("branch") and not w.get("detached") and commits:
        opts.append(MERGE)
    opts.append(PARK)
    if not (w.get("detached") or w.get("has_nested") or w.get("status_failed")):
        opts.append(DELETE)
    return opts


def never_moved_safe(w):
    """A clean, never-moved branch with no nested worktree: Delete loses no commit.
    Only called on Abandoned rows, and Abandoned is the evidence of no live session (live_reason found none).
    This deliberately drops the classifier's 3-day folder-age rule (discover.py NEVER_MOVED_DAYS) for these rows:
    that rule protected brand-new threads, and the live-session check already does. Ignored secret files are
    not a blocker: apply.py's Delete path moves them to kept/. An unknown creation point (None) never qualifies."""
    return bool(w.get("branch") and not w.get("detached") and not w.get("status_failed")
                and w.get("commits_since_creation") == 0
                and w.get("dirty_count") == 0 and w.get("untracked_count") == 0 and not w.get("has_nested"))


def delete_safe(w):
    """True only when Delete loses no commit: classify said so, the branch never moved (never_moved_safe), or a
    branch that moved has every commit on the remote default."""
    if w.get("recommendation") == DELETE or never_moved_safe(w):
        return True
    clean = w.get("dirty_count") == 0 and w.get("untracked_count") == 0
    return bool(clean and w.get("branch") and w.get("commits_since_creation")
                and w.get("ahead_of_remote_default") == 0)


def closing_decides(row):
    """A never-moved row the classifier did not mark Delete: a closing note means the thread finished, so Delete."""
    return bool(row.get("never_moved") and not row.get("classified_delete") and row.get("closings")
                and row["delete_safe"] and DELETE in row["options"])


def default_recommendation(row):
    if row.get("members"):  # a run: Delete all once it landed, else finish it; Park only when the row writer says so
        if row["landed"] and RUN_DELETE in row["options"]:
            return RUN_DELETE
        return RUN_RESUME if RUN_RESUME in row["options"] else INVESTIGATE
    if row["delete_safe"] and DELETE in row["options"]:
        if not row.get("never_moved") or row.get("classified_delete") or row.get("closings"):
            return DELETE
    return RESUME if RESUME in row["options"] else PARK


PARKED_STATUS = "status-5"  # the board column named "parked": Orca assigns ids, so the name does not work (dev-hygiene-spike.md)
IN_REVIEW_STATUS = "in-review"


def _orca_set(path, status):
    r = subprocess.run(["orca", "worktree", "set", "--worktree", f"path:{path}", "--workspace-status", status, "--json"],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    if r.returncode:
        raise RuntimeError((r.stdout + r.stderr).strip()[:200])


orca_set = _orca_set  # tests swap in a fake


def set_orca_status(w, status):
    """Move an Orca worktree's board card. Non-Orca rows make no call. A failure never fails the caller: log it."""
    if not (w.get("orca_managed") or w.get("orca")):
        return True
    try:
        orca_set(w["path"], status)
        return True
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"orca status {status} for {w['path']} failed: {e}", file=sys.stderr)
        return False


def end_parks(d, home):
    """The one place a park ending is handled: move the Orca card to in-review, then drop the ended entry
    from parked.json so a later rebuild cannot undo a column the user picked by hand. A failed call keeps the entry for a retry."""
    ended = [w for r in d["repos"] for w in r["worktrees"] if w.get("park_expired")]
    if not ended:
        return
    f = home / ".claude" / "cleanup" / "parked.json"
    try:
        data = json.loads(f.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(data, list):
        return
    done = {os.path.realpath(w["path"]) for w in ended if set_orca_status(w, IN_REVIEW_STATUS)}
    keep = [p for p in data if os.path.realpath(p.get("path") or "") not in done]
    if len(keep) != len(data):
        tmp = f.with_name(f.name + ".new")
        tmp.write_text(json.dumps(keep, indent=1))
        os.replace(tmp, f)


def abandoned_row(repo, w, home, register_sessions):
    main = next((x["path"] for x in repo["worktrees"] if x.get("is_main")), repo["path"])
    name = Path(w["path"]).name
    base = merge_base(w["path"], repo, w["tip"]) if w.get("tip") else None
    log = git(w["path"], "log", "--format=%h %ad %s", "--date=short", "-50", f"{base}..{w['tip']}") if base else ""
    handoffs = find_handoffs(w, main)
    tr = find_session(w, main, home, register_sessions)
    row = {"key": f"wt-{slug(Path(repo['path']).name)}-{slug(name)}-{sha7(w.get('tip'))}",
           "repo": Path(repo["path"]).name, "name": name, "path": w["path"], "branch": w.get("branch"),
           "tip": w.get("tip"), "reason": ("park expired. " if w.get("park_expired") else "") + w["reason"], "detached": w.get("detached"),
           "dirty_files": w.get("dirty_files") or [], "dirty_count": w.get("dirty_count"),
           "untracked_count": w.get("untracked_count"), "commits": len((log or "").splitlines()),
           "ahead_of_remote_default": w.get("ahead_of_remote_default"),
           "last_commit_ts": w.get("last_commit_ts"), "log": (log or "").rstrip(),
           "handoffs": handoffs, "closings": find_closings(w, home),
           "session": excerpt(tr) if tr else None, "diff": diff_of(w["path"], base),
           "delete_safe": delete_safe(w), "never_moved": never_moved_safe(w),
           "classified_delete": w.get("recommendation") == DELETE}
    row["options"] = abandoned_options(w, handoffs, row["commits"])
    row["recommendation"] = default_recommendation(row)
    return row


PROMPT = """You write one row of a cleanup brief: a git worktree that looks abandoned.
The owner reads it cold, on a phone, with no memory of the work. Plain words, Australian spelling,
no em dash, one idea per sentence. No commit SHAs or file paths unless the owner must act on one.

Write at most 8 lines to {answer} with exactly these four labels, each starting a line:
Mission: what the thread was for, in one plain sentence. Add what the change does only when the mission alone
  does not say it. Never repeat yourself.
Status: start with exactly one of these keywords, copied character for character:
  {statuses}.
  "Finished" means the work was done; "Partial" means it stopped part-way. The word after -> is how far the
  commits went: Pushed (on the remote's default branch), Merged (on the local default branch only), Committed
  (on its own branch only). "Abandoned changes": edits never committed. "No work started": no changes at all.
  Then, only if it adds something, " - " and one short clause, for example: Finished -> Merged - The tour is live in production.
Why it stopped: one short sentence: waiting on the owner's decision, the thread died or closed, or other.
Recommended: exactly one of: {options}.
  Rules: {resume_rule} "{merge}" only when the work is complete and the evidence shows its tests pass.
  {delete_rule} Otherwise "{park}".

Read only the inputs below and the files they name. Change nothing on disk except {answer}.

## Facts
Repo: {repo}. Worktree: {path}. Branch: {branch}. Tip: {tip}.
Classifier reason: {reason}.
Changed files not committed: {dirty_count}; untracked: {untracked}. {dirty}

## Commit log against its merge base
{log}

## Handoff files that name it
{handoffs}

## Closing notes that name it
{closings}

## The session that entered it
{session}

## Diff against its merge base ({lines} lines{trunc})
{diff}

Return the same lines you wrote, nothing else: 8 lines at most.
If anything contradicts the assumptions above, stop and return what you saw verbatim rather than working around it.
"""


def write_prompt(row, run_dir):
    d = run_dir / "abandoned"
    d.mkdir(parents=True, exist_ok=True)
    answer = d / f"{row['key']}.answer.md"
    s = row["session"]
    sess = ("none found" if not s else f"Transcript: {s['transcript']}\nFirst user message:\n{s['first_user']}\n\n"
            f"Last assistant message:\n{s['last_assistant']}")
    df = row["diff"]
    # The diff goes in its own file: a reader with a per-read size cap would otherwise see only the prompt's head.
    diff_ref = "(empty)"
    if df["lines"]:
        dp = d / f"{row['key']}.diff"
        dp.write_text((df["stat"] + "\n\n" if df["stat"] else "") + df["text"] + "\n")
        diff_ref = f"In {dp}. Read all of it, in ranges of 150 lines if one read is refused for size."
    text = PROMPT.format(
        answer=answer, statuses=", ".join(f'"{k}"' for k in STATUSES), options=", ".join(f'"{o}"' for o in row["options"]), merge=MERGE, park=PARK,
        resume_rule=f'"{RESUME}" when a handoff exists.' if RESUME in row["options"] else "",
        delete_rule=((f'"{DELETE}" is allowed: the branch never moved, so no commit would be lost. Pick it when the session '
                      f'shows the work finished or abandoned with nothing left to keep.' if row.get("never_moved") else
                      f'"{DELETE}" is allowed: no commit would be lost.') if row["delete_safe"] and DELETE in row["options"]
                     else f'Never "{DELETE}": it would lose work nobody has read.'),
        repo=row["repo"], path=row["path"], branch=row["branch"] or "none (detached)", tip=row["tip"],
        reason=row["reason"], dirty_count=row["dirty_count"], untracked=row["untracked_count"],
        dirty=("Files: " + ", ".join(row["dirty_files"][:40])) if row["dirty_files"] else "",
        log=row["log"] or "no commits of its own", handoffs="\n".join(row["handoffs"]) or "none",
        closings="\n".join(row["closings"]) or "none", session=sess, lines=df["lines"],
        trunc=f", first {DIFF_CAP} shown" if df["truncated"] else "",
        diff=diff_ref)
    p = d / f"{row['key']}.prompt.md"
    p.write_text(text)
    row["prompt"], row["answer_path"] = str(p), str(answer)


def conductor_open(row):
    """True when Resume can start `/conductor <programme>`: the record is a conductor run and its programme is still open.
    A closed or unknown programme falls back to the stand-alone handoff Resume, or no Resume."""
    return bool(row.get("conductor")) and row.get("pstatus") in RS.OPEN_STATUSES


def run_options(row, members, lead):
    """Merge and push, Resume, Delete, Investigate, Park: only the ones that apply, always in that order."""
    opts = []
    if not row["landed"] and (lead.get("branch") or "").startswith("driver/") and lead.get("commits") and not lead.get("detached"):
        opts.append(MERGE)  # the run's integration branch carries every merged ticket
    if not row["landed"] and (conductor_open(row) or row["handoffs"]):
        opts.append(RUN_RESUME)
    if row["delete_safe"] and all(DELETE in m["options"] for m in members):
        opts.append(RUN_DELETE)
    return opts + [INVESTIGATE, PARK]


def make_run_row(repo, rid, members, rec=None, landed=False, titles=(), work=()):
    """One row for every Abandoned worktree of one run. Members keep their own facts for apply's per-worktree safety path.
    `landed`: the conductor's record says the run landed. A run whose every member deletes safely counts as landed too."""
    members = sorted(members, key=lambda m: m["name"])
    lead = next((m for m in members if (m.get("branch") or "").startswith("driver/")), members[0])
    total = lambda k: sum(m.get(k) or 0 for m in members)
    aheads = [m.get("ahead_of_remote_default") for m in members]
    landed = bool(landed or all(m["delete_safe"] for m in members))
    rec = rec or {}
    if rec.get("label"):
        mission = f"{rec['label']} (run {rec.get('id') or rid})."
    else:
        mission = ("Driver run building: " + "; ".join(titles) + ".") if titles else f"Driver run {rid}."
    row = {"key": f"run-{slug(repo)}-{slug(rid)}", "run_id": rid, "repo": repo, "name": f"run {rid}",
           "path": lead["path"], "branch": lead.get("branch"), "tip": lead.get("tip"), "detached": False,
           "reason": f"{plural(len(members), 'worktree')} of one run, each Abandoned",
           "dirty_files": [], "dirty_count": total("dirty_count"), "untracked_count": total("untracked_count"),
           "commits": total("commits"), "ahead_of_remote_default": None if None in aheads else sum(aheads),
           "last_commit_ts": max((m.get("last_commit_ts") or 0 for m in members), default=0), "log": "",
           # a conductor run's own per-ticket handoffs are the loop's inputs, never a resume point for the run
           "handoffs": sorted({h for m in members for h in m.get("handoffs") or []
                               if not (rec and f"/driver-runs/{rid}/handoffs/" in h)}),
           "closings": sorted({c for m in members for c in m.get("closings") or []}),
           "session": None, "diff": NO_DIFF, "conductor": bool(rec), "programme": rec.get("programme"), "solo": bool(rec.get("solo")), "pstatus": rec.get("pstatus"), "work": rec.get("work") or list(work), "prun": rec.get("id"), "rstatus": rec.get("status"),
           "landed": landed, "delete_safe": landed, "never_moved": False, "classified_delete": False,
           "mission_facts": mission, "stopped_facts": rec.get("blocked_reason") or rec.get("last_event"),
           "unique": [m["name"] for m in members if dirty_of(m)],
           "members": [{k: v for k, v in m.items() if k not in ("diff", "session", "prompt", "answer_path")} for m in members]}
    row["options"] = run_options(row, members, lead)
    row["recommendation"] = default_recommendation(row)
    return row


def ticket_titles(repo, rid):
    """The driver run's ticket titles, from its state.json in the main checkout (keys are ticket file paths)."""
    main = next((x["path"] for x in repo["worktrees"] if x.get("is_main")), repo["path"])
    try:
        st = json.loads((Path(main) / ".scratch" / "driver-runs" / rid / "state.json").read_text())
    except (OSError, ValueError):
        return []
    return [re.sub(r"^\d+[-_ ]*", "", Path(k).stem).replace("-", " ") for k in st if k != "_run"][:8]


def standalone_work(repo, rid):
    """A stand-alone driver run's work worktree path(s), from `_run.work` in its state.json in the main checkout."""
    main = next((x["path"] for x in repo["worktrees"] if x.get("is_main")), repo["path"])
    try:
        w = json.loads((Path(main) / ".scratch" / "driver-runs" / rid / "state.json").read_text())["_run"].get("work")
        return [os.path.realpath(x) for x in ([w] if isinstance(w, str) else w or []) if isinstance(x, str)]
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return []


def group_runs(items, home):
    """(row, repo, w) Abandoned items -> rows, with every worktree of one run folded into one run row.
    A conductor run matches by its record (discover.run_hits, one hit only); a stand-alone driver run, with no record hit, by run_id_of(branch)."""
    progs = D.load_programmes(home)
    out, runs = [], {}
    for row, repo, w in items:
        recs = progs.get(os.path.realpath(repo["path"]), [])
        hits = D.run_hits(w, recs)
        rec = hits[0] if len(hits) == 1 else None
        # two matching records is ambiguous: keep the worktree on its own row, never fall back to the branch's run ID
        rid = (rec.get("run_id") or rec.get("id")) if rec else None if hits else D.run_id_of(w.get("branch"))
        if not rid:
            out.append(row)
            continue
        g = runs.setdefault((repo["path"], rid), {"repo": repo, "rec": rec, "items": []})
        g["items"].append((row, w))
    for (_, rid), g in runs.items():
        repo, rec = g["repo"], g["rec"]
        landed = bool(rec) and all(D.tip_landed(repo, w, [rec]) for _, w in g["items"])  # every member tip in the landed work
        out.append(make_run_row(Path(repo["path"]).name, rid, [r for r, _ in g["items"]], rec, landed,
                                [] if rec and rec.get("label") else ticket_titles(repo, rid),
                                [] if rec else standalone_work(repo, rid)))
    return out


RUN_PROMPT = """You write one row of a cleanup brief: one driver or conductor run whose {n} worktrees all look abandoned.
The owner reads it cold, on a phone, with no memory of the work. Plain words, Australian spelling,
no em dash, one idea per sentence. No commit SHAs or file paths unless the owner must act on one.

Write at most 8 lines to {answer} with exactly these four labels, each starting a line:
Mission: what the run set out to do, in one plain sentence.
Status: start with exactly one of these keywords, copied character for character:
  {statuses}.
  Judge the whole run by its least finished worktree: an unlanded commit anywhere makes it unlanded.
  Then, only if it adds something, " - " and one short clause, for example: Partial -> Committed - 14 of 18 tickets merged.
Why it stopped: one short sentence, for example the run died on an API timeout, or it waits on the owner.
Recommended: exactly one of: {options}.
  Rules: {rules}

Read only the inputs below and the files they name. Change nothing on disk except {answer}.

## Facts
Repo: {repo}. Run: {run}. {conductor}
What it set out to do (from the record): {mission}
Why it stopped (from the record): {stopped}
Landed on the default branch: {landed}.

## Its worktrees
{members}

## Handoff files that name a worktree of this run
{handoffs}

## Closing notes that name a worktree of this run
{closings}

Return the same lines you wrote, nothing else: 8 lines at most.
If anything contradicts the assumptions above, stop and return what you saw verbatim rather than working around it.
"""


def write_run_prompt(row, run_dir):
    """One row-writer prompt for the whole run, never one per member."""
    d = run_dir / "abandoned"
    d.mkdir(parents=True, exist_ok=True)
    answer = d / f"{row['key']}.answer.md"
    rules = [f'"{MERGE}" only when the run\'s integration branch is complete and the evidence shows its tests pass.']
    if RUN_RESUME in row["options"]:
        rules.append(f'"{RUN_RESUME}" when the run did not land and its work should be finished.')
    if RUN_DELETE in row["options"]:
        rules.append(f'"{RUN_DELETE}" when the run landed and nothing left in its worktrees is worth keeping.')
    rules.append(f'"{INVESTIGATE}" when it is unclear what finished. "{PARK}" only when the evidence says the owner is coming back to it.')
    members = "\n".join(
        f"- {m['name']} on {m.get('branch') or 'no branch (detached)'}: {m['commits']} commit(s), "
        f"{(m.get('dirty_count') or 0)} changed and {(m.get('untracked_count') or 0)} untracked file(s). {m['reason']}."
        + (" Files: " + ", ".join(m["dirty_files"][:10]) if m.get("dirty_files") else "") for m in row["members"])
    text = RUN_PROMPT.format(
        n=len(row["members"]), answer=answer, statuses=", ".join(f'"{k}"' for k in STATUSES),
        options=", ".join(f'"{o}"' for o in row["options"]), rules=" ".join(rules), repo=row["repo"], run=row["run_id"],
        conductor=f"A conductor run of programme {row['programme']}." if row["conductor"] else "A stand-alone driver run.",
        mission=row["mission_facts"], stopped=row["stopped_facts"] or "not recorded", landed="yes" if row["landed"] else "no",
        members=members, handoffs="\n".join(row["handoffs"]) or "none", closings="\n".join(row["closings"]) or "none")
    p = d / f"{row['key']}.prompt.md"
    p.write_text(text)
    row["prompt"], row["answer_path"] = str(p), str(answer)


def running_row(repo, w):
    claims = [c for c in repo["claims"] if c.get("cwd") and under(c["cwd"], w["path"])
              and c.get("state") not in ("incomplete", "abandoned", "done", "released")]
    c = max(claims, key=lambda c: c.get("ts") or "", default=None)
    return {"name": Path(w["path"]).name, "repo": Path(repo["path"]).name,
            "doing": f"{c.get('note') or c.get('key')} ({c['state']})" if c else w["reason"]}


def build_rows(d, run_dir, run_id, self_cwd, home=None):
    home = home or Path.home()
    regs = load_register_sessions(home)
    end_parks(d, home)
    rows = {"run_id": run_id, "brief_id": f"cleanup-{run_id}", "generated": time.strftime("%Y-%m-%d %H:%M"),
            "counts": d["counts"], "groups": d["groups"], "running": [], "pruned": [], "push": [], "abandoned": [],
            "skipped": [], "docker": docker_of(run_dir), "volumes": [], "pruned_done": bool(d.get("pruned_done")), "parked": 0, "landing_left": 0, "fetch_failed": []}
    items = []
    for r in d["repos"]:
        if r["fetch_failed"]:
            rows["fetch_failed"].append(Path(r["path"]).name)
        for w in r["worktrees"]:
            g = w["group"]
            if g == "Running":
                rows["running"].append(running_row(r, w))
            elif g == "Pruned" or (g == "Landing" and w.get("landing_action") == "remove"):
                pr = w.get("prune") or {}
                rows["pruned"].append({"name": Path(w["path"]).name, "repo": Path(r["path"]).name,
                                       "landing": g == "Landing", "why": w["reason"] + (". Removed: " + pr["did"] if pr else "")})
            elif g == "Landing":
                rows["landing_left"] += 1
            elif g == "Parked":
                rows["parked"] += 1
            elif g == "Skipped":
                rows["skipped"].append({"name": Path(w["path"]).name, "repo": Path(r["path"]).name, "why": w["reason"]})
            elif g == "Abandoned":
                items.append((abandoned_row(r, w, home, regs), r, w))
        if r.get("push"):
            rows["push"].append(push_row(r, self_cwd))
    try:
        rows["abandoned"] = group_runs(items, home)
    except Exception as e:  # the weekly run must still get a brief: fall back to one row per worktree
        print(f"run grouping failed, so one row per worktree: {e!r}", file=sys.stderr)
        rows["abandoned"] = [row for row, _, _ in items]
    for row in rows["abandoned"]:
        (write_run_prompt if row.get("members") else write_prompt)(row, run_dir)
    rows["volumes"] = []
    for v in rows["docker"].get("volumes", []):
        rec = REMOVE_VOL if v.get("recommendation") == "remove" else KEEP_VOL  # no inspection: Keep, as before
        rows["volumes"].append({"key": f"vol-{slug(v['name'])}", "name": v["name"], "size": v["size"], "holds": v.get("holds"),
                                "why": v.get("why"), "options": [REMOVE_VOL, KEEP_VOL], "recommendation": rec,
                                **({"bulk": VOL_BULK_KEY} if rec == REMOVE_VOL else {})})
    return rows


def docker_of(run_dir):
    """The Docker step's report (docker_tidy.py writes it before the rows). Absent file: the step did not run."""
    try:
        return json.loads((Path(run_dir) / "docker.json").read_text())
    except (OSError, ValueError):
        return {"skipped": True, "lines": ["The Docker step did not run this week."], "volumes": []}


# ── the brief ────────────────────────────────────────────────────────────────

def read_answer(row):
    """Labelled lines from the subagent; the recommendation must survive the row's own facts."""
    p = row.get("answer_path")
    try:
        text = Path(p).read_text() if p else ""
    except OSError:
        text = ""
    got, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"\s*\**(%s)\**\s*:\s*\**\s*(.*)" % "|".join(map(re.escape, LABELS + OLD_LABELS)), line)
        if m:
            cur = m.group(1)
            got[cur] = m.group(2).strip()
        elif cur and line.strip():
            got[cur] += " " + line.strip()
    rec = got.pop("Recommended", "").strip().strip('".*')
    rec = next((o for o in row["options"] if rec.lower().startswith(o.lower())), None)
    if rec == DELETE and not row["delete_safe"]:
        rec = None
    if rec == RESUME and not row["handoffs"]:
        rec = None
    if closing_decides(row) and rec in (None, PARK, RESUME):  # the owner's rule: a closing note overrides Park or Resume
        rec = DELETE
    if not got.get("Mission") and got.get("For you"):  # an answer in the old five-label format
        got["Mission"] = got["For you"]
    return got, rec or default_recommendation(row)


def dirty_of(row):
    return (row.get("dirty_count") or 0) + (row.get("untracked_count") or 0)


def facts_status(row):
    """The Status keyword from git facts alone, for a row with no valid subagent Status line."""
    if not row["commits"]:
        return "Abandoned changes" if dirty_of(row) else "No work started"
    if ahead(row) == 0 and not dirty_of(row):
        return "Finished -> Pushed"  # every commit is already on the remote default branch
    return "Partial -> Committed"


def finish_rank(kw):
    """Higher is less finished. A member with no work started never makes a run look less finished."""
    return -1 if kw == "No work started" else STATUSES.index(kw)


def run_floor(row):
    """A run's status from its members' git facts: its least finished member. A landed run's commits are on the remote."""
    ks = [facts_status(dict(m, ahead_of_remote_default=0) if row["landed"] else m) for m in row["members"]]
    return max(ks, key=finish_rank)


def status_of(row, got):
    """(keyword, clause). The keyword must be one of STATUSES; anything else falls back to the facts.
    A run never reads more finished than its least finished member."""
    s = re.sub(r"\s*(\u2192|=>|-+>)\s*", " -> ", (got.get("Status") or "").replace("*", "")).strip()
    kw, clause = facts_status(row), ""
    for k in STATUSES:
        if s.lower().startswith(k.lower()):
            kw, clause = k, s[len(k):].lstrip(" -:,.\u2013\u2014").rstrip()
            break
    if row.get("members"):
        floor = run_floor(row)
        if not got.get("Status") or finish_rank(floor) > finish_rank(kw):
            kw, clause = floor, ""  # the clause was written for the rejected keyword
    return kw, clause


def is_finished(row, rec, kw):
    """Joins the bulk Delete question: Delete is recommended and safe, nothing uncommitted is lost, and the
    Status keyword says the work finished or never started. Everything else is an edge case with its own question."""
    return (rec in (DELETE, RUN_DELETE) and row["delete_safe"] and not dirty_of(row)
            and (kw.startswith("Finished") or kw == "No work started"))


def mission_of(got, row=None):
    m = (got.get("Mission") or "").strip()
    if m and not m.lower().startswith("unknown"):
        return m
    return (row or {}).get("mission_facts") or "Not found: no session, handoff or closing note names it."


def stopped_of(got, row):
    w = got.get("Why it stopped") or row.get("stopped_facts")
    return w.rstrip(".") + "." if w else "Unknown. Cleanup saw: " + row["reason"] + "."


def run_costs(row):
    """Each run road's cost, benefit and likelihood. Resume, Merge and Investigate act once for the run."""
    n, dirty = len(row["members"]), dirty_of(row)
    why = {}
    if MERGE in row["options"]:
        why[MERGE] = (f"merges the run's integration branch ({plural(ahead(row), 'commit')} across the run) once, after the merge "
                      "gates and review, then pushes. The gates refuse it if its tests fail")
    if RUN_RESUME in row["options"]:
        why[RUN_RESUME] = ("costs 1 new thread for the whole run, never one per worktree. It finishes the remaining work, "
                           + "lands it and then flushes it to production. "
                           + "Likely to help when the run stopped on an error, not a wrong design")
    if RUN_DELETE in row["options"]:
        why[RUN_DELETE] = (f"removes all {plural(n, 'worktree')} and their branches. Each tip is tagged first and secret files are moved aside"
                           + (f", but {plural(dirty, 'uncommitted or untracked file')} are lost" if dirty else ", so no commit is lost")
                           + ". Certain: the folders and branches are removed")
    why[INVESTIGATE] = ("costs 1 read-only thread for the whole run. It reads the run, its worktrees and logs, changes no file, "
                        "and writes a closing note with what finished and the road it recommends")
    why[PARK] = (f"costs nothing: no file changes in any of the {plural(n, 'worktree')} for 30 days. Buys time to decide. "
                 "Certain: the run comes back when the park ends")
    return why


def choices(key, opts, rec, why=None):
    """A tick-box group pre-ticked through its hidden note (a hand-written `checked` is ignored).
    `why` maps an option to its cost, benefit and likelihood, shown in its label; the value stays the bare option."""
    sug, tag, why = ' class="suggested"', " (Recommended)", why or {}
    rows = [f'  <label{sug if o == rec else ""}><input type="checkbox" value="{html.escape(o)}"> '
            f'{html.escape(o)}{tag if o == rec else ""}' + (f": {html.escape(plain(why[o]))}" if o in why else "") +
            '</label>' for o in opts]
    return (":::html\n<fieldset data-note-group class=\"cleanup-choice\">\n" + "\n".join(rows) +
            f'\n  <textarea data-note="{key}" data-note-label="{key}" hidden>{html.escape(rec)}</textarea>\n</fieldset>\n:::\n')


def plain(s):
    """Text from outside (claim notes, subagent lines, commit subjects, names) made safe to place in the brief.
    No em dash (the brief bans it). No line break, so it never starts a line and cannot open a raw HTML block.
    No run of colons, so it cannot open or close a `:::` container or split a `::` heading. Inline HTML the
    builder does not allowlist is escaped by build-brief itself."""
    s = re.sub(r"\s*\u2014\s*", ", ", str(s))
    s = re.sub(r"\s*[\r\n\u2028\u2029]+\s*", " ", s)
    return re.sub(r":(?=:)", ": ", s)


def cell(s):
    return plain(s).replace("|", "\\|").replace("\n", " ")


def plural(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


def diff_block(row):
    df = row["diff"]
    if not df["lines"]:
        return ""
    head = f"The diff: {plural(df['lines'], 'line')}" + (f", first {DIFF_CAP} shown" if df["truncated"] else "")
    body = (df["stat"] + "\n\n" if df["stat"] else "") + df["text"]
    return (f":::html\n<details class=\"example\"><summary>{head}</summary>\n"
            # A diff is quoted material and keeps its own em dashes, as an entity so the prose lint stays on authored text.
            # A diff line that starts with a colon (" :::html") would open or close the container: entity it.
            f"<pre><code>{re.sub(r'(?m)^(\s*):', r'\1&#58;', html.escape(body).replace(chr(0x2014), '&#8212;'))}"
            "</code></pre>\n</details>\n:::\n")


def ahead(row):
    """Commits a merge would ship: the remote-default count when known (0 is a real answer), else the branch's own."""
    n = row["ahead_of_remote_default"]
    return row["commits"] if n is None else n


def road_costs(row):
    """Each road's cost, benefit and likelihood, in numbers, for its own tick-box label."""
    n = ahead(row)
    dirty = (row["dirty_count"] or 0) + (row["untracked_count"] or 0)
    files = plural(dirty, "uncommitted or untracked file")
    why = {}
    if RESUME in row["options"]:
        hp, _ = RS.pick_handoff(row)
        cmd = f"it will ask you which of {len(row['handoffs'])} handoffs to use" if hp is None and len(row["handoffs"]) > 1 else \
            "the exact command that will run is " + (RS.handoff_command(hp) if hp else "none (no handoff file found)")
        why[RESUME] = (f"costs 1 new thread, started from {plural(len(row['handoffs']), 'handoff')}; {cmd}. "
                       "Buys the work going on where it stopped. Likely to help only if the handoff still matches the tip")
    if MERGE in row["options"]:
        why[MERGE] = (f"ships {plural(n, 'commit')} to the remote after the merge gates and review. "
                      + ("Buys nothing: there is no commit to ship" if not n else "Buys the work landing on main")
                      + ". The gates refuse it if its tests fail, so a broken branch does not ship")
    why[PARK] = ("costs nothing: no file changes for 30 days. Buys time to decide with nothing lost. "
                 "Certain: the row comes back when the park ends or the tip moves")
    if DELETE in row["options"]:
        if row["delete_safe"] or not n:
            lose = "loses no commit" + (f", but does lose {files}" if dirty else "")
        else:
            lose = (f"will tag the tip first, so its {plural(n, 'commit')} nobody has merged stay restorable from a local tag"
                    + (f"; the tag holds commits only, so {files} are lost" if dirty else ""))
        why[DELETE] = (f"{lose}. Only ignored secret files (.env and key files) are moved aside. "
                       "Buys a free folder and branch. Certain: the folder and branch are removed")
    return why


def push_costs(p):
    """Push now, Push later and Hold: cost, benefit and likelihood, in numbers."""
    n, run, ready = len(p["commits"]), p["running"], p["ready"]
    names = ", ".join(map(plain, run))
    prune = f", and cleanup prunes {plural(len(ready), 'worktree')} it ships" if ready else ""
    held = f"{plural(len(p['held']), 'thread')} held this push back, so main may not be ready to deploy" if p["held"] else ""
    now = f"ships all {n} commits on local {plain(p['default_branch'])} to the remote now. Buys them going live today{prune}. "
    now += (held if held else
            f"{plural(len(run), 'worktree')} still running ({names}), so a second push is likely when it lands" if run else
            "Nothing else runs in this repo, so one push carries everything and nothing waits behind it")
    later = (f"ships nothing until {names} lands, up to 24 hours; then one push carries the {n} commits plus what landed. "
             "Buys one deploy instead of two. If it has not landed in 24 hours, nothing ships and you get an ask"
             if run else f"nothing runs in this repo, so this ships the {n} commits now, the same as Push now")
    hold = (f"the {n} commits stay unpushed until the next cleanup asks again. Buys no deploy"
            + (f", which respects the {plural(len(p['held']), 'thread')} holding it" if p["held"] else "")
            + ". Certain: nothing changes on the remote")
    return {PUSH_NOW: now, PUSH_LATER: later, HOLD: hold}


DEFS = [("Worktree", "a second working folder of a repo, on its own branch, where one thread builds without touching another's files"),
        ("The warden", "the shared work register every thread claims work in; the source for what is live and its status"),
        ("Local main", "the default branch on this machine; a merge lands work here and a push sends all of it to the remote"),
        ("Prune", "remove a worktree folder and its branch, refused while it holds uncommitted or unmerged work"),
        ("Driver run", "an unattended build that works through tickets, each in its own worktree, and lands them one at a time")]


def answered(results, key, q, question, tag):
    """Round one asks `Qn question`; round two keeps the section as `Your Qn answer: <what was picked>`."""
    if results and key in results:  # an --only apply leaves the other rows unanswered: they keep their question
        return f"## Your Q{q} answer: {plain(results[key]['label'])} :: {tag}\n"
    return f"## Q{q} {question} :: {tag}\n"


def outcome_md(r):
    """What ran for one answered row: the outcome, then how to undo it."""
    out = f"**What ran:** {plain(r['text'])}\n"
    if r.get("undo"):
        out += f"\n**To undo:** {plain(r['undo'])}\n"
    return out


def counts(r):
    """Outcomes per status: a run row carries one per member, any other row is its own status once."""
    return r.get("counts") or {r["status"]: 1}


def results_call(results):
    """The call and its price, in one sentence: what cleanup did with the returned brief."""
    n = lambda st: sum(counts(r).get(st, 0) for r in results.values())
    files = sum(len(r.get("kept") or []) for r in results.values())
    parts = [(n("parked"), f"parked {n('parked')} (nothing on disk changed)"),
             (n("deleted"), f"deleted {n('deleted')} (each tagged first, so its commits stay restorable, with {plural(files, 'secret file')} moved aside)"),
             (n("held"), f"held {n('held')}"), (n("none"), f"left {n('none')} alone"),
             (n("asked"), f"asked you about {n('asked')}"),
             (n("pushed"), f"pushed {n('pushed')} repo(s) after a range check"),
             (n("merged and pushed"), f"merged and pushed {n('merged and pushed')}"), (n("merged"), f"merged {n('merged')} without pushing"),
             (n("waiting"), f"left {n('waiting')} push(es) waiting for running work"),
             (n("launched"), f"started {n('launched')} thread(s) in Orca from handoffs"),
             (n("bubble"), f"started no thread for {n('bubble')} resume row(s) and sent each as a done bubble with its command"),
             (n("volume removed"), f"removed {n('volume removed')} Docker volume(s) you ticked"), (n("kept"), f"kept {n('kept')} Docker volume(s)"),
             (n("unsupported"), f"did nothing for {n('unsupported')} that cleanup cannot run"),
             (n("partly done"), f"finished part of {n('partly done')} run(s), with each worktree's outcome on its row")]
    parts = [t for c, t in parts if c] or ["did nothing"]
    bad = n("failed") + n("refused")
    return "Cleanup " + ", ".join(parts) + (f", and could not finish {bad}" if bad else "") + ("" if any(n(x) for x in ("pushed", "merged", "merged and pushed")) else "; nothing was pushed or merged") + "."


def vol_label(v):
    """A 64-hex anonymous volume name is noise to the owner: show its first 12 characters."""
    n = v["name"]
    return f"anonymous volume {n[:12]}" if re.fullmatch(r"[0-9a-f]{64}", n) else n


def status_md(kw, clause):
    return f"**{kw}**" + (f" - {plain(clause)}" if clause else "")


def fin_count(fin):
    """Worktrees in the bulk question: a run row counts each of its members."""
    return sum(len(a.get("members") or [a]) for a, *_ in fin)


def bulk_md(fin, results):
    """Q1: every finished worktree, one line each, one tick for all of them."""
    n = fin_count(fin)
    lines = "".join(f"- {plain(a['repo'])} / {plain(a['name'])} - Status **{kw}**: Mission: {plain(mission_of(got, a))}"
                    + (f" {plain(clause)}" if clause and not a.get("members") else "")
                    + (f" {plural(len(a['members']), 'worktree')}. Why it stopped: All work complete." if a.get("members") else "")
                    + (f" **What ran:** {plain(results[a['key']]['text'])}" if results and a["key"] in results else "") + "\n"
                    for a, got, (kw, clause) in fin)
    done = bool(results) and any(a["key"] in results for a, _, _ in fin)  # an --only apply answers no bulk member
    if done:
        ran = [results[a["key"]] for a, _, _ in fin if a["key"] in results]
        label = BULK_DELETE if any(counts(r).get("deleted") for r in ran) else "Left alone"
        head = f"## Your Q1 answer: {label} :: {plural(n, 'worktree')}\n"
    else:
        head = f"## Q1 Delete these finished worktrees? :: {plural(n, 'worktree')}\n"
    body = ("Each one is finished or never started, its commits (if any) are safe, and it has no uncommitted file. "
            "Orca will not let these threads remove their own worktrees, so they wait here. Untick to keep them all for next cleanup.\n\n" + lines)
    tick = "" if done else "\n" + choices(BULK_KEY, [BULK_DELETE], BULK_DELETE, {BULK_DELETE: (
        f"removes {plural(n, 'folder')} and their branches. Each tip is tagged first and secret files are moved aside, "
        "so nothing is lost for good")})
    return head + body + tick


def render(rows, read_only=False, results=None, consumed=None):
    """results (key -> outcome) makes this round two: answered rows become `Your Qn answer`."""
    run, pr, ab, pu = rows["running"], rows["pruned"], rows["abandoned"], rows["push"]
    answers = [read_answer(a) for a in ab]
    status = []
    for a, (got, rec) in zip(ab, answers):
        a["recommendation"] = rec
        status.append(status_of(a, got))
        a.pop("bulk", None)  # apply.py reads membership from rows.json, so it is set here, where it is shown
        if is_finished(a, rec, status[-1][0]):
            a["bulk"] = BULK_KEY
    fin = [(a, got, st) for a, (got, _), st in zip(ab, answers, status) if a.get("bulk")]
    edge = [(a, got, rec, st) for a, (got, rec), st in zip(ab, answers, status) if not a.get("bulk")]
    n_commits = sum(len(p["commits"]) for p in pu)
    tally = {o: sum(p["recommendation"] == o for p in pu) for o in (PUSH_NOW, PUSH_LATER, HOLD)}
    roads = {}
    for a in ab:  # a run's Resume and Delete all count with the worktree roads of the same verb
        v = a["recommendation"].split(" ")[0].rstrip(",").lower()
        roads[v] = roads.get(v, 0) + 1
    road_txt = ", ".join(f"{n} {v}" for v, n in roads.items()) or "none"
    run_rows = [a for a in ab if a.get("members")]
    resumes = sum(a["recommendation"] == RUN_RESUME for a in run_rows)
    vols = rows.get("volumes", [])
    vbulk = [v for v in vols if v.get("bulk")]
    decisions = len(pu) + len(edge) + bool(fin) + bool(vbulk) + len(vols) - len(vbulk)
    would = read_only and not rows.get("pruned_done")  # an auto-prune ran: the Pruned group reports real removals
    verb = "would prune" if would else "pruned"
    finished = sum(not p["landing"] for p in pr)
    c = rows["counts"]
    pushed = {o: sum(len(p["commits"]) for p in pu if p["recommendation"] == o) for o in (PUSH_NOW, PUSH_LATER)}
    merged = sum(ahead(a) for a in ab if a["recommendation"] == MERGE)
    rows_txt = (f"{plural(len(ab), 'abandoned row')} ({plural(len(run_rows), 'whole run')} covering "
                f"{plural(sum(len(a['members']) for a in run_rows), 'worktree')})" if run_rows else plural(len(ab), 'abandoned worktree'))
    # The call and its price, in numbers: the sub line's first sentence and the verdict both carry it.
    push_txt = (f"push {plural(tally[PUSH_NOW], 'repo')} now ({plural(pushed[PUSH_NOW], 'commit')} to the remote), "
                f"push {tally[PUSH_LATER]} after their running work lands ({plural(pushed[PUSH_LATER], 'commit')}), "
                f"hold {tally[HOLD]}, and " if pu else "")  # no push rows: the clause is all zeros, so leave it out
    call = (f"Sending this back untouched approves {plural(decisions, 'decision')}: {push_txt}{road_txt} for the "
            f"{rows_txt}" + (f" (the merges ship {plural(merged, 'commit')})" if roads.get("merge") else "")
            + (f" (run resumes finish and flush each run, {plural(resumes, 'thread')} in all)" if resumes else "")
            + (f", the {plural(fin_count(fin), 'finished worktree')} in one question" if fin else "")
            + (f", and remove {plural(len(vbulk), 'unused Docker volume')} for good" if vbulk else "") + ".")
    if results:
        call = results_call(results)
    md = [f"""---
title: Cleanup, {rows['generated'][:10]}
head-title: Cleanup | {c['worktrees']} worktrees across {c['repos']} repos
brief-id: {rows['brief_id']}
{('consumed: ' + consumed) if consumed else ''}
eyebrow: /cleanup · run {rows['run_id']}{' · round two, what ran' if results else ''}{' · read-only run, nothing is acted on' if read_only else ''}
sub: {call}{' This run is read-only, so nothing is acted on.' if read_only else ''} Below, every worktree on this machine, sorted into what is running, what cleanup {verb} on its own, what is ready to push, and what looks abandoned.
---

## Answers

{'What did cleanup do with your answers?' + chr(10) + ': ' + call + chr(10) if results else ''}
What is still running?
: {plural(len(run), 'worktree')}. Nothing to decide.

What {'would cleanup prune' if would else 'did cleanup prune'} on its own?
: {plural(len(pr), 'folder')}: {finished} finished worktrees whose work is on the remote, and {len(pr) - finished} landing scratch folders.

What is ready to push?
: {plural(len(pu), 'repo')} hold {plural(n_commits, 'unpushed commit')} on local main, one question per repo, because a push ships the whole of main.

Which worktrees are finished?
: {plural(fin_count(fin), 'worktree')} whose work is done or never started, in one question: delete them all.

What looks abandoned?
: {plural(len(edge), 'edge case')}, one question each: {plural(len(edge), 'worktree')} that need a real decision.

{call}{' This run is read-only, so nothing is acted on.' if read_only else ''}{'' if results else ' One box per row.'}

## Contents

{('# Finished' + chr(10) + chr(10) + 'Nothing here needs thought: one tick deletes them all.' + chr(10) + chr(10) + bulk_md(fin, results) + chr(10)) if fin else ''}# Running

Nothing here needs you. Each row comes from the warden's claim, or the reason cleanup saw it as live.

## Still working :: {plural(len(run), 'worktree')}, no action

"""]
    md.append("| Worktree | Repo | Doing, and its status |\n| --- | --- | --- |\n" +
              "".join(f"| {cell(r['name'])} | {cell(r['repo'])} | {cell(r['doing'])} |\n" for r in run)
              if run else "No worktree is running.\n")
    md.append(f"""
# Pruned

Cleanup {verb} these without asking, because each one passed the prune guards and no session was using it.{' This run is read-only: nothing was removed.' if would else ''}

## {'Would prune' if would else 'Pruned automatically'} :: {plural(len(pr), 'folder')}

""")
    md.append("| Folder | Repo | Why it was safe |\n| --- | --- | --- |\n" +
              "".join(f"| {cell(p['name'])} | {cell(p['repo'])} | {cell(p['why'])} |\n" for p in pr) if pr else "Nothing to prune.\n")
    extra = []
    if rows["landing_left"]:
        extra.append(f"{plural(rows['landing_left'], 'landing scratch folder')} left alone (newer than 24 hours or in use)")
    if rows["parked"]:
        extra.append(f"{plural(rows['parked'], 'parked worktree')} hidden until its park ends")
    if rows["skipped"]:
        extra.append(f"{plural(len(rows['skipped']), 'worktree')} skipped: " + "; ".join(plain(f"{s['repo']}/{s['name']} ({s['why']})") for s in rows["skipped"]))
    if rows["fetch_failed"]:
        extra.append("fetch failed, so nothing was pruned or pushed in: " + ", ".join(map(plain, rows["fetch_failed"])))
    if extra:
        md.append("\n" + ". ".join(e[0].upper() + e[1:] for e in extra) + ".\n")

    md.append("""
# Ready to push

**A push ships everything on local main, not one thread's work.** So this part has one question per repo, listing every commit the push carries.
""")
    q = 2 if fin else 1
    for p in pu:
        n = len(p["commits"])
        md.append(answered(results, p["key"], q, f"Push {plain(p['repo'])} now?", plural(n, 'commit')))
        md.append(f"**What ships:** {plural(n, 'commit')} on local {plain(p['default_branch'])}, oldest first. "
                  "Each box below says what it costs, what it buys and how likely that is.\n")
        md.append("| Date | Subject | From |\n| --- | --- | --- |\n" +
                  "".join(f"| {c['date']} | {cell(c['subject'])} | {cell(c['from'])} |\n" for c in p["commits"]))
        if p["held"]:
            md.append("**Already waiting:** " + "; ".join(
                f"thread {plain(h['thread'])} holds {plain(h['key'])} at {plain(h['state'])}" + (f": {plain(h['note'])}" if h["note"] else "") for h in p["held"]) +
                ". That thread may know main is not ready to deploy, so Hold is recommended.\n")
        md.append(outcome_md(results[p["key"]]) if results and p["key"] in results else choices(p["key"], p["options"], p["recommendation"], push_costs(p)))
        q += 1
    if not pu:
        md.append("\nNo repo has unpushed commits on local main.\n")

    md.append(f"""
# Looks abandoned

Only the edge cases: work that is partial, uncommitted, unmerged or waiting on a handoff. Pick one road per row. Delete is never recommended where it loses a commit nobody has read.
""")
    for a, got, rec, (kw, clause) in edge:
        if a.get("members"):  # one question for the whole run, in the owner's three-line format
            md.append(answered(results, a["key"], q, f"{plain(a['repo'])} / {plain(a['name'])}: what happens to the whole run?",
                               plural(len(a["members"]), "worktree")))
            md.append(f"**Run mission:** {plain(mission_of(got, a))}\n")
            md.append(f"**Status:** {status_md(kw, clause)}\n")
            md.append(f"**Why it stopped:** {plain(stopped_of(got, a))}\n")
            if a["unique"]:
                md.append("**Worktrees holding uncommitted or untracked files:** " + ", ".join(map(plain, a["unique"])) + ".\n")
            md.append(outcome_md(results[a["key"]]) if results and a["key"] in results else choices(a["key"], a["options"], rec, run_costs(a)))
            q += 1
            continue
        md.append(answered(results, a["key"], q, f"{plain(a['repo'])} / {plain(a['name'])}: what happens to it?", plain(a['branch'] or 'detached')))
        md.append(f"**Thread mission:** {plain(mission_of(got))}\n")
        md.append(f"**Status:** {status_md(kw, clause)}\n")
        md.append(f"**Why it stopped:** {plain(got.get('Why it stopped') or 'Unknown. Cleanup saw: ' + a['reason'] + '.')}\n")
        if MERGE in a["options"] or dirty_of(a):  # the diff belongs only on a row where the owner judges code
            md.append(diff_block(a))
        md.append(outcome_md(results[a["key"]]) if results and a["key"] in results else choices(a["key"], a["options"], rec, road_costs(a)))
        q += 1
    if not edge:
        md.append("\nNo edge cases this week.\n")

    dk = rows.get("docker") or {"lines": [], "volumes": []}
    md.append("\n# Docker\n\nDocker is tidied on its own each week. Cleanup never removes a volume unless you tick it.\n")
    md.append(f"\n## Docker tidy-up :: {plural(len(vols), 'unused volume')}\n")
    md.append("\n".join("- " + plain(x) for x in dk["lines"]) + "\n")
    if vbulk:
        vdone = bool(results) and any(v["key"] in results for v in vbulk)  # an --only apply answers no bulk member
        if vdone:
            ran = [results[v["key"]] for v in vbulk if v["key"] in results]
            label = VOL_BULK_REMOVE if any(r.get("status") == "volume removed" for r in ran) else "Kept"
            md.append(f"## Your Q{q} answer: {label} :: {plural(len(vbulk), 'volume')}\n")
        else:
            md.append(f"## Q{q} Remove these unused Docker volumes? :: {plural(len(vbulk), 'volume')}\n")
        md.append("Cleanup looked inside each one. Every volume here is safe to remove for the reason on its line.\n\n" + "".join(
            f"- {plain(vol_label(v))} ({plain(v['size'])}): holds {plain(v.get('holds') or 'contents not read')}. {plain(v.get('why') or '')}"
            + (f" **What ran:** {plain(results[v['key']]['text'])}" if results and v["key"] in results else "") + "\n" for v in vbulk))
        if not vdone:
            md.append("\n" + choices(VOL_BULK_KEY, [VOL_BULK_REMOVE], VOL_BULK_REMOVE, {VOL_BULK_REMOVE: (
                f"frees {plural(len(vbulk), 'volume')}. The data in them is gone for good. Certain: no container uses them now")}))
        q += 1
    for v in vols:
        if v.get("bulk"):
            continue
        md.append(answered(results, v["key"], q, f"Remove the unused Docker volume {plain(vol_label(v))}?", plain(v["size"])))
        md.append(f"**What it holds:** {plain(v.get('holds') or 'contents not read')}.\n")
        if v.get("why"):
            md.append(f"**Why {'keep' if v['recommendation'] == KEEP_VOL else 'remove'} it:** {plain(v['why'])}\n")
        md.append(outcome_md(results[v["key"]]) if results and v["key"] in results else choices(
            v["key"], v["options"], v["recommendation"],
            {REMOVE_VOL: f"frees {plain(v['size'])} and the data in it is gone for good. Certain: no container uses it now",
             KEEP_VOL: "costs the disk space it holds. Nothing is lost"}))
        q += 1
    md.append("""
# Words used here

The terms this brief leans on, so a row reads the same to anyone.

## Definitions :: the five terms this brief uses

:::html
<p class="defs-h">Used here</p>
<div class="defs-in">
""" + "".join(f'  <div class="term"><h4>{t}</h4><ul><li><span class="k">In this brief</span> {d}</li></ul></div>\n' for t, d in DEFS) +
"""</div>
:::
""")
    return "\n".join(md)


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("rows")
    r.add_argument("discover_json")
    r.add_argument("--run-dir", required=True)
    r.add_argument("--self-cwd", default=os.getcwd())
    b = sub.add_parser("brief")
    b.add_argument("rows_json")
    b.add_argument("--read-only", action="store_true")
    b.add_argument("--render", action="store_true", help="also build the HTML and lint it")
    b.add_argument("--results", help="results.json from apply.py: build round two")
    a = ap.parse_args(argv)
    if a.cmd == "rows":
        run_dir = Path(a.run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        rows = build_rows(json.loads(Path(a.discover_json).read_text()), run_dir, run_dir.name, a.self_cwd)
        (run_dir / "rows.json").write_text(json.dumps(rows, indent=1))
        print(f"{run_dir / 'rows.json'}: {len(rows['abandoned'])} abandoned prompts in {run_dir / 'abandoned'}")
        return 0
    rp = Path(a.rows_json)
    rows = json.loads(rp.read_text())
    md = rp.parent / "cleanup.md"
    results = json.loads(Path(a.results).read_text()) if a.results else None
    md.write_text(render(rows, a.read_only and not results, results, f"r2-{int(time.time())}" if results else None))
    if not results:  # apply.py needs the recommendation each row showed
        rp.write_text(json.dumps(rows, indent=1))
    print(md)
    if a.render:
        assets = Path.home() / ".claude" / "skills" / "peakstate-brief" / "assets"
        out = md.with_suffix(".html")
        subprocess.run(["node", str(assets / "build-brief.mjs"), str(md), str(out)], check=True)
        return subprocess.run([sys.executable, str(assets / "brief-lint.py"), str(out)]).returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
