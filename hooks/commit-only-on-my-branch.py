#!/usr/bin/env python3
"""PreToolUse(Bash): refuse `git commit` on a branch this session did not create.

Twice in one session a commit intended for `main` landed on another session's
active `/driver` branch, because that session switched HEAD in the shared
checkout between the state check and the commit. Reading `git status` first does
not help: the gap between reading and committing is exactly where it moves.

Allowed: the default branch, and any branch this session created itself (recorded
by the companion PostToolUse hook when `git switch -c` / `git checkout -b` /
`git worktree add -b` or EnterWorktree runs), and, inside a linked worktree, a branch a
live /driver run owns: its integration branch `driver/<run_id>` or one of its
`ticket/<id>-<run_id>` branches (the name background /driver must give them). A run is live when it leases tickets in
`<git-common-dir>/driver-claims.json` (markdown trackers), or when its run dir
`.scratch/driver-runs/<run_id>/` in the main checkout has state.json and no finished.json. Background workers run as fresh sessions,
so they never recorded the branch the run made for them. A linked worktree's HEAD does
not move under another thread, which is the incident this hook exists for, so the lease
is not honoured in the main checkout. Everything else is somebody else's branch.

Escape hatch: set ALLOW_FOREIGN_BRANCH_COMMIT=1 in the command when the commit
really does belong on a branch another session made.
"""

import json
import os
import re
import subprocess
import sys

STATE = os.path.expanduser("~/.claude/state/session-branches")

# Must sit at a command position, not merely appear somewhere in the string --
# otherwise the hook fires on its own test payloads and on any text quoting it.
# Launcher words (`command git`, `env git`, `rtk git`, `\git`) still count as that
# position: without them `command git commit` walked straight past the guard.
COMMIT = re.compile(
    r"(?:^|[;&|]|&&|\|\||\n)\s*"
    r"(?:(?:[A-Z_]+=\S+|command|env|exec|nice|rtk)\s+)*\\?"
    r"git\s+(?:-C\s+\S+\s+)?commit\b")
DEFAULTS = {"main", "master"}


def target_dir(cmd, default):
    """Where the git command will actually run.

    The hook is handed the session's cwd, but a command commonly changes it
    first (`cd /path && ...`) or targets another tree (`git -C /path`). Reading
    the session cwd instead blocks correct work in other repos -- which is
    exactly what this hook did the first time it fired.
    """
    m = re.search(r"\bgit\s+-C\s+(\S+)", cmd)
    if m:
        return os.path.expanduser(m.group(1).strip("'\""))
    m = re.search(r"(?:^|;|&&|\|\|)\s*cd\s+(\S+)", cmd)
    if m:
        d = os.path.expanduser(m.group(1).strip("'\""))
        if os.path.isdir(d):
            return d
    return default


def git(cwd, *args):
    try:
        r = subprocess.run(["git", "-C", cwd, *args],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def mine(session_id):
    try:
        with open(os.path.join(STATE, session_id), encoding="utf-8") as fh:
            return {l.strip() for l in fh if l.strip()}
    except OSError:
        return set()


def owns(run_id, branch):
    return branch == "driver/" + run_id or (
        branch.startswith("ticket/") and branch.endswith("-" + run_id))


def live_runs(common):
    """Run ids of unfinished /driver runs, from the main checkout's run dirs."""
    # ponytail: only background runs write finished.json, so an interactive run's dir reads as
    # live until it is deleted. The grant stays narrow anyway: that run's branches, in a linked
    # worktree. Check the run lock instead if this ever grants too much.
    runs = os.path.join(os.path.dirname(common), ".scratch", "driver-runs")
    try:
        names = os.listdir(runs)
    except OSError:
        return []
    return [n for n in names
            if os.path.isfile(os.path.join(runs, n, "state.json"))
            and not os.path.exists(os.path.join(runs, n, "finished.json"))]


def leased(cwd, branch):
    """True when a live /driver run owns `branch` and cwd is a linked worktree."""
    git_dir = git(cwd, "rev-parse", "--absolute-git-dir")
    common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not git_dir or not common or os.path.realpath(git_dir) == os.path.realpath(common):
        return False
    if any(owns(r, branch) for r in live_runs(common)):
        return True
    try:
        with open(os.path.join(common, "driver-claims.json"), encoding="utf-8") as fh:
            leases = json.load(fh)
    except (OSError, ValueError):
        return False
    for lease in leases.values() if isinstance(leases, dict) else ():
        run_id = lease.get("run_id") if isinstance(lease, dict) else None
        if not run_id:
            continue
        if branch == lease.get("branch") or owns(run_id, branch):
            return True
    return False


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return
    cmd = (payload.get("tool_input") or {}).get("command") or ""
    if not COMMIT.search(cmd) or "ALLOW_FOREIGN_BRANCH_COMMIT=1" in cmd:
        return

    cwd = target_dir(cmd, payload.get("cwd") or os.getcwd())
    branch = git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch or branch == "HEAD":       # detached: not a shared-branch risk
        return
    if branch in DEFAULTS or branch in mine(payload.get("session_id", "")):
        return
    if leased(cwd, branch):
        return

    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "HEAD in %s is on `%s`, a branch this session did not create — "
                "very likely another session's live /driver run, which can switch "
                "HEAD in a shared checkout at any moment. Commit in your own "
                "worktree, or cherry-pick onto the branch you meant. Prefix with "
                "ALLOW_FOREIGN_BRANCH_COMMIT=1 if it really belongs here."
                % (os.path.basename(cwd), branch)
            ),
        }
    }))


if __name__ == "__main__":
    main()
