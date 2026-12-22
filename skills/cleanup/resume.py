#!/usr/bin/env python3
"""Resume rows: start a Claude thread in the worktree with the handoff's own next command. Spec: docs/specs/cleanup.md, section 6.

At most MAX_LAUNCH launches per run, one at a time. Anything else gets a done bubble with the same command:
rows past the cap, a worktree Orca cannot target, and a worktree whose Orca card was active in the last 24 hours
(never a second session beside a live card). The bubble is returned in the result; the thread posts it (never a subagent).
The `orca` call is injected as tools["orca_launch"](selector, prompt) -> (rc, text), so tests never start anything.
"""
import json
import os
import re

MAX_LAUNCH = 3
ACTIVE_HOURS = 24
VERB = re.compile(r"^[\s>*\-`]*(/[a-z][a-z0-9:_-]*)(?=[\s`]|$)([^`\n]*)", re.M)
FALLBACK_VERB = "/to-driver"  # the spec's example; used only when the handoff names no next command
ALLOWED_VERBS = ("/to-driver", "/driver", "/conductor")
OPEN_STATUSES = ("planned", "running", "solo")  # the only programme statuses `conduct.py route` accepts
# the conductor script, a sibling skill of this one, resolved from where this file loaded (as apply.py resolves HERE)
CONDUCT = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "conductor", "assets", "conduct.py")
PROGRAMME = os.path.join(os.path.dirname(CONDUCT), "programme.py")


def valid_programme_id(pid):
    """Mirrors programme.py _paths (the id check every conductor entry point uses), plus a shell-safe character set
    because the id lands in a command line. `release.v1` passes; `..`, separators, a leading dot, NUL and `$(id)` fail."""
    return (isinstance(pid, str) and bool(pid) and not pid.startswith(".") and ".." not in pid
            and "/" not in pid and "\\" not in pid and os.sep not in pid and "\0" not in pid and not os.path.isabs(pid)
            and re.fullmatch(r"[A-Za-z0-9._-]+", pid) is not None)
OK_OUTCOMES = ("journaled", "handed-to-terminal")


def pick_handoff(row):
    """(path, candidates). A handoff inside the worktree wins (the newest of those). Otherwise one candidate is taken,
    and more than one is ambiguous: path is None and the caller asks the owner."""
    files = [p for p in row.get("handoffs") or [] if os.path.isfile(p)]
    root = os.path.realpath(row.get("path") or "") + os.sep
    inside = [p for p in files if os.path.realpath(p).startswith(root)]
    if inside:
        return max(inside, key=os.path.getmtime), files
    return (files[0] if len(files) == 1 else None), files


def handoff_command(path):
    """The handoff's own next command: its last slash-line, if that is /to-driver or /driver with a real target.
    Anything else (a /flush line, a missing file) gets the fallback verb with the handoff path."""
    fallback = f"{FALLBACK_VERB} {path}"
    try:
        with open(path, "rb") as fh:
            text = fh.read(64 * 1024).decode("utf-8", "ignore")
    except OSError:
        return fallback
    found = [(v, a.strip()) for v, a in VERB.findall(text)]
    if not found:
        return fallback
    verb, arg = found[-1]
    if verb not in ALLOWED_VERBS:
        return fallback
    if verb == "/conductor":  # its argument is a programme id, never a path
        return f"{verb} {arg}" if valid_programme_id(arg) else fallback
    if not arg:
        return f"{verb} {path}"
    if not os.path.isabs(arg):
        return fallback
    ok = os.path.isfile(arg) or (verb == "/driver" and os.path.isdir(arg) and f"{os.sep}.scratch{os.sep}driver-runs{os.sep}" in arg + os.sep)
    return f"{verb} {arg}" if ok else fallback


def selector(orca):
    """id:<repoId>::<path>, from the Orca row (its own id already has that shape). None when Orca cannot target it."""
    if not orca:
        return None
    i = orca.get("id") or ""
    if "::" in i:
        return "id:" + i
    return None


def active_recently(orca, now):
    la = (orca or {}).get("lastActivityAt")
    if not la:
        return False
    la = la / 1000 if la > 1e11 else la
    return now - la < ACTIVE_HOURS * 3600


def parse_receipt(text):
    """(ok, receipt dict) from `orca agent launch --json` output."""
    i = text.find("{")
    try:
        data = json.loads(text[i:]) if i >= 0 else {}
    except ValueError:
        return False, {}
    launch = (data.get("result") or {}).get("launch") or data.get("launch") or {}
    outcome = (launch.get("prompt") or {}).get("outcome")
    return bool(data.get("ok")) and outcome in OK_OUTCOMES, {
        "kind": (launch.get("outcome") or {}).get("kind"), "handle": (launch.get("outcome") or {}).get("handle"),
        "prompt": outcome, "operationId": launch.get("operationId") or data.get("operationId")}


def bubble(row, cmd, why, kind="Resume"):
    note = f"{kind} {row['repo']}/{row['name']}: open a new thread in that worktree and paste. {why}"
    return {"note": note[:200], "copy": cmd[:4000]}


def resume(row, fresh, tools, now, launched):
    """One Resume row. `launched` = threads already started this run. Returns a result dict; "bubble" holds a done bubble to post."""
    path, files = pick_handoff(row)
    if not files:
        return {"status": "failed", "text": "Failed: the handoff file is gone, so nothing was started."}
    if not path:
        q = f"{row['repo']}/{row['name']}: {len(files)} handoffs mention this worktree and none is inside it. Which one should resume start from?"
        return {"status": "asked", "text": "Nothing started: more than one handoff matches. An Agent X ask went out.",
                "ask": {"question": q, "choices": [os.path.basename(p) for p in files]}}
    return launch(row, handoff_command(path), (fresh or {}).get("orca"), tools, now, launched)


def launch(row, cmd, orca, tools, now, launched, kind="Resume"):
    """Start one thread with `cmd` in the worktree `orca` names, behind the three guards (no selector, active card, cap)."""
    sel = selector(orca)
    why = None
    if not sel:
        why = "Orca cannot target this worktree."
    elif active_recently(orca, now):
        why = f"Its Orca card was active in the last {ACTIVE_HOURS} hours, so no second session started beside it."
    elif launched >= MAX_LAUNCH:
        why = f"This run already started {MAX_LAUNCH} threads, the most it starts."
    if why:
        return {"status": "bubble", "text": f"No thread started. {why} A done bubble with the command went to Agent X: {cmd}", "bubble": bubble(row, cmd, why, kind)}
    rc, out = tools["orca_launch"](sel, cmd)
    ok, rec = parse_receipt(out)
    if rc != 0 or not ok:
        # The launch may have started a thread: no paste bubble (it could make a second one). The owner checks Orca.
        op = rec.get("operationId") or "unknown"
        return {"status": "launch uncertain", "receipt": rec,
                "text": (f"Launch uncertain: Orca did not confirm the prompt (operation {op}), so a thread may or may not have started. Check Orca for a new card in this worktree. "
                         f"It counts against the {MAX_LAUNCH}-thread cap. To try again, run apply with --only {row['key']} --retry-launch. Command: {cmd}")}
    return {"status": "launched", "text": f"Started a Claude thread in Orca ({rec['kind'] or 'agent'} {rec['handle'] or ''}, prompt {rec['prompt']}) with: {cmd}".replace("  ", " "),
            "receipt": rec}


INVESTIGATE_PROMPT = """Investigate run {run} of {repo}. This is read-only: change no file, and never merge, push, flush or start another run.

Read, in this order, whichever of these exist: the programme record {programme}, the run's state.json, journal and attempt logs under .scratch/driver-runs/{run} in the repo's main checkout, and these worktrees of the run:
{members}

Then write one closing note, using the prune skill's closing template, in the closings folder under ~/.claude. It says what the run finished, what it did not finish, and the one road you recommend ({roads}) with its reason.
Your last message is that note's path and its one-line verdict."""


PROMPT_MAX = 3500  # the fallback bubble copies at most 4,000 characters


def run_command(row, kind):
    """The prompt for one run launch. Resume (conductor run only): the conductor's own command, then /flush (the owner's
    tick on Resume approves it). A solo run flushes at once. A loop run waits for the programme to be done first.
    Investigate: read-only."""
    run = row["run_id"]
    if kind == "resume":
        pid, prun = row["programme"], row.get("prun") or run
        if not (valid_programme_id(pid) and valid_programme_id(prun)):  # both ids land in shell and awk below
            return f"/conductor status {pid}" if valid_programme_id(pid) else "/conductor status"
        if row.get("rstatus") == "blocked":  # `/conductor <id>` only routes: the run must leave blocked first
            head = (f"First run this with the Bash tool: python3 {PROGRAMME} set {pid} {prun} waiting\n"
                    f"Then run /conductor {pid}\nResume run {run} of this programme and finish its remaining tickets.")
        else:
            head = f"/conductor {pid}\nResume run {run} of this programme and finish its remaining tickets."
        if row.get("solo"):
            return f"{head} When the run has landed, run /flush."
        poll = (f"until python3 {CONDUCT} status | grep -qF '{pid}  [done]' && python3 {PROGRAMME} show {pid} | "
                f"awk '$1==\"{prun}\" && $2==\"landed\" {{f=1}} END {{exit !f}}'; do sleep 60; done")
        return (f"{head} The loop finishes the other runs in its own time, so do not flush yet. Wait with the Monitor tool "
                f"(24 hour limit) on this loop: {poll}. When it ends, the programme is done and run {prun} reads landed, so run /flush. "
                f"If the Monitor times out, or the programme ends with run {prun} not landed, do not run /flush: post a done bubble "
                f"(xagent-ask --done --note \"<what stopped>\" --copy \"/conductor status {pid}\") for the owner to re-check.")
    roads = [o for o in row.get("options") or ["Merge and push", "Resume", "Delete all", "Park"] if o != "Investigate"]
    fmt = lambda members: INVESTIGATE_PROMPT.format(
        run=run, repo=row["repo"], members=members, roads=", ".join(roads),
        programme=f"{row['programme']} (the conductor's programme.json)" if row.get("programme") else "(none, a stand-alone driver run)")
    lines = [f"- {m['path']} (branch {m.get('branch') or 'detached'})" for m in row["members"]]
    for n in range(len(lines), -1, -1):  # keep the longest member list that fits
        text = fmt("\n".join(lines[:n] + ([f"- and {len(lines) - n} more worktrees: run `git worktree list` in the repo"] if n < len(lines) else [])))
        if len(text) <= PROMPT_MAX:
            return text
    return text


def run_launch(row, kind, orca, tools, now, launched):
    """One launch for a whole run row, in the run's work worktree (`orca`), or the repo's main checkout when that is gone.
    kind: "resume" (a conductor run) or "investigate"."""
    return launch(row, run_command(row, kind), orca, tools, now, launched, "Resume" if kind == "resume" else "Investigate")


def real_tools():
    import prune_auto as PA
    return {"orca_launch": lambda sel, prompt: PA.sh(["orca", "agent", "launch", "--agent", "claude", "--worktree", sel,
                                                       "--prompt", prompt, "--json"])}
