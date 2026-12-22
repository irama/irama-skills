#!/usr/bin/env python3
"""Remove the worktree of every job whose hub card is Done with no reply pending.

Usage: sweep_done.py DONE.json AWAITING.json RUNS_DIR JOBS_CMD...
Inputs are the poller's own `jobs.py list --column done` and `list --awaiting` output; JOBS_CMD runs
`repos --dry-run` only when a Done card has a local job/<id>-* branch, so an idle tick makes no extra call.
A worktree goes only when it sits at the poller's own path (REPO-wt/job-ID-slug), is not live
(discover.live_reason; any doubt keeps it), is clean, holds no ignored file that exists nowhere else
(prune_auto.unsafe_ignored) and its job branch has no commit outside the default branch. Then
the branch goes too. Prints one line per removal or failure, and `JOB-<id> kept <path>: <guard>` for each
Done job worktree it keeps. An idle tick with no Done job branch prints nothing.
Job worktrees are never Orca-managed, so plain `git worktree remove` is right here.
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "cleanup"))


TIMEOUT = 20  # seconds per git call; a timeout counts as keep


def git(repo, *a):
    try:
        r = subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    return r.returncode, r.stdout.strip() + (("\n" + r.stderr.strip()) if r.returncode else "")


def job_worktrees(repo):
    """(path, branch) of each job/<id>-* worktree of repo, the main checkout excluded."""
    rc, o = git(repo, "worktree", "list", "--porcelain")
    out, path, first = [], None, True
    for line in o.splitlines() + [""]:
        if line.startswith("worktree "):
            path = line[9:]
        elif line.startswith("branch refs/heads/job/") and not first:
            out.append((path, line[18:]))
        elif not line:
            first = False
    return out


def default_refs(repo):
    refs = []
    rc, o = git(repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    if rc == 0:
        refs.append(o)
    for r in ("origin/main", "origin/master", "main", "master"):
        if git(repo, "rev-parse", "-q", "--verify", f"refs/{'remotes' if r.startswith('origin') else 'heads'}/{r}")[0] == 0:
            refs.append(r)
    return refs


def is_live(path):
    """True when a session, process or Orca card holds the worktree. Any doubt counts as live."""
    try:
        import discover as D
        ctx = D.build_ctx(os.path.expanduser("~"), False, os.getcwd())
        return bool(D.live_reason({"path": path}, ctx))
    except Exception:  # noqa: BLE001
        return True


def has_job_branch(repo, ids):
    rc, o = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/job/")
    return any(b.split("/", 1)[1].split("-", 1)[0] in ids for b in o.splitlines() if rc == 0 and "/" in b)


def sweep(done, awaiting, repos, runs_dir):
    """repos: the `repos` JSON, or a callable that returns it."""
    try:
        import prune_auto as PA
    except ImportError as e:  # no safety check, no removal
        print(f"sweep skipped: cannot load prune_auto ({e})")
        return
    pending = {str(j["id"]) for j in awaiting.get("jobs", []) if j.get("awaiting")}
    ids = {str(j["id"]) for j in done.get("jobs", []) if j.get("column") == "done" and not j.get("awaiting")} - pending
    if not ids:
        return
    if callable(repos):
        repos = repos()
    seen = set()
    for r in repos.get("repos", []):
        repo = r.get("path") or ""
        if not os.path.isdir(repo) or os.path.realpath(repo) in seen:
            continue
        seen.add(os.path.realpath(repo))
        if not has_job_branch(repo, ids):
            continue
        refs = default_refs(repo)
        for path, br in job_worktrees(repo):
            jid = br.split("/", 1)[1].split("-", 1)[0]
            if jid not in ids or not os.path.isdir(path):
                continue

            def kept(why):
                print(f"JOB-{jid} kept {path}: {why}")
            if os.path.exists(os.path.join(runs_dir, jid + ".json")):
                kept("run record present")
                continue
            if os.path.realpath(path) != os.path.realpath(f"{repo}-wt/{br.replace('/', '-')}"):
                kept("not at the poller's path")
                continue
            if git(path, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")[1]:
                kept("dirty")
                continue
            if not refs:
                kept("no default ref")
                continue
            if git(repo, "rev-list", "--count", br, "--not", *refs)[1] != "0":
                kept("commits outside default")
                continue
            bad = PA.unsafe_ignored(repo, path)
            if bad:
                kept("unique ignored files (" + ", ".join(bad[:5]) + ")")
                continue
            if is_live(path):
                kept("live")
                continue
            rc, o = git(repo, "worktree", "remove", path)
            if rc:
                print(f"JOB-{jid} worktree {path} not removed: {(o.splitlines() or ["?"])[0][:200]}")
                continue
            git(repo, "branch", "-D", br)
            print(f"JOB-{jid} is Done: removed worktree {path} and branch {br}")


if __name__ == "__main__":
    def repos():
        try:
            return json.loads(subprocess.run(sys.argv[4:] + ["repos", "--dry-run"], capture_output=True, text=True, check=True, timeout=60).stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            print(f"sweep skipped: repos call failed ({type(e).__name__})")
            return {}

    sweep(json.load(open(sys.argv[1])), json.load(open(sys.argv[2])), repos, sys.argv[3])
