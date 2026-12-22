#!/usr/bin/env python3
"""Hermetic check for sweep_done.py. Run: python3 skills/jobs/assets/test_sweep_done.py

Synthetic repos in a temp folder: Done+clean+merged goes; dirty, unmerged, reply pending, a live run
and a card not Done stay.
"""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sweep_done as S  # noqa: E402

E = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null", GIT_AUTHOR_NAME="t",
         GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
os.environ.update(E)


def g(cwd, *a):
    subprocess.run(["git", "-C", cwd, *a], check=True, capture_output=True, env=E)


with tempfile.TemporaryDirectory() as t:
    repo = os.path.join(t, "r")
    os.makedirs(repo)
    subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True, env=E)
    open(os.path.join(repo, ".gitignore"), "w").write("dist/\n.env\n")
    open(os.path.join(repo, "f"), "w").write("x")
    g(repo, "add", ".")
    g(repo, "commit", "-q", "-m", "A")
    wt = {}
    for i in (1, 2, 3, 4, 5, 6, 7):
        wt[i] = os.path.join(t, f"r-wt/job-{i}-x")
        g(repo, "worktree", "add", "-q", "-b", f"job/{i}-x", wt[i], "main")
    open(os.path.join(wt[2], "new"), "w").write("dirty")  # untracked: dirty
    open(os.path.join(wt[3], "c"), "w").write("c")  # unmerged commit
    g(wt[3], "add", "c")
    g(wt[3], "commit", "-q", "-m", "B")
    os.makedirs(os.path.join(wt[6], "dist"))  # regenerable output: does not count
    open(os.path.join(wt[6], "dist", "a"), "w").write("a")
    open(os.path.join(wt[7], ".env"), "w").write("SECRET")  # ignored secret only here: keeps it
    # job 8: commit already merged into main -> goes
    wt[8] = os.path.join(t, "r-wt/job-8-x")
    g(repo, "worktree", "add", "-q", "-b", "job/8-x", wt[8], "main")
    open(os.path.join(wt[8], "m"), "w").write("m")
    g(wt[8], "add", "m")
    g(wt[8], "commit", "-q", "-m", "M")
    g(repo, "merge", "-q", "--ff-only", "job/8-x")
    # showUntrackedFiles=no must not hide an untracked file (job 2 is dirty), and a hand-made worktree stays.
    g(repo, "config", "status.showUntrackedFiles", "no")
    wt[9] = os.path.join(t, "elsewhere-9")
    g(repo, "worktree", "add", "-q", "-b", "job/9-x", wt[9], "main")
    wt[10] = os.path.join(t, "r-wt/job-10-x")  # only the xcoach plugin's rule file: rebuilds, goes
    g(repo, "worktree", "add", "-q", "-b", "job/10-x", wt[10], "main")
    os.makedirs(os.path.join(wt[10], ".claude/rules"))
    open(os.path.join(wt[10], ".claude/rules/xcoach-front-desk.md"), "w").write("r")
    open(os.path.join(repo, ".git/info/exclude"), "a").write(".claude/\n")
    runs = os.path.join(t, "runs")
    os.makedirs(runs)
    open(os.path.join(runs, "5.json"), "w").write("{}")  # live run on job 5
    col = lambda i, c, **k: dict(id=i, column=c, **k)  # noqa: E731
    done = {"jobs": [col(1, "done"), col(2, "done"), col(3, "done"), col(4, "done", awaiting=True), col(5, "done"),
                     col(6, "done"), col(7, "done"), col(8, "done"), col(9, "done"), col(10, "done")]}
    awaiting = {"jobs": [col(4, "done", awaiting=True)]}
    S.is_live = lambda p: False  # no real sessions in a synthetic repo
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        S.sweep(done, awaiting, {"repos": [{"path": repo}, {"path": repo}]}, runs)
    out = buf.getvalue()
    assert "JOB-7 kept " in out and "job-7-x: unique ignored files (.env)" in out, out
    assert "job-2-x: dirty" in out, out
    assert "JOB-5 kept" in out and "run record present" in out, out
    assert "JOB-10 kept" not in out, out
    gone = {1, 6, 8, 10}
    for i in range(1, 11):
        exists = os.path.isdir(wt[i])
        has_branch = subprocess.run(["git", "-C", repo, "rev-parse", "-q", "--verify", f"refs/heads/job/{i}-x"],
                                    capture_output=True).returncode == 0
        assert exists != (i in gone), f"job {i}: worktree exists={exists}"
        assert has_branch != (i in gone), f"job {i}: branch exists={has_branch}"
    # A card not Done keeps its worktree.
    S.sweep({"jobs": [col(2, "in_review")]}, {}, {"repos": [{"path": repo}]}, runs)
    assert os.path.isdir(wt[2])
print("test_sweep_done: ok")
