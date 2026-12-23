#!/usr/bin/env python3
"""Hermetic self-check for make_brief.py. Run: python3 skills/cleanup/test_make_brief.py

A real git repo in a temp folder for the Abandoned-row inputs; hand-built rows for the brief.
Nothing real is read or changed (HOME points at the temp folder).
"""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import discover as D  # noqa: E402
import make_brief as M  # noqa: E402
import apply as A  # noqa: E402

FAILS = []
GENV = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  [{detail}]"))
    if not cond:
        FAILS.append(name)


def git(cwd, *a):
    r = subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, env=GENV)
    assert r.returncode == 0, (a, r.stderr)
    return r.stdout.strip()


def wt_facts(path, branch, tip, **kw):
    f = {"path": path, "branch": branch, "tip": tip, "detached": False, "has_nested": False,
         "dirty_count": 0, "untracked_count": 0, "dirty_files": [], "status_failed": False,
         "reason": "1 commit(s) on no default branch (no Delete option)", "recommendation": None,
         "commits_since_creation": 1, "ahead_of_remote_default": 1, "folder_ctime": 0}
    f.update(kw)
    return f


def test_abandoned_inputs(tmp):
    os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
    a = os.path.join(tmp, "repo")
    os.makedirs(a)
    git(a, "init", "-q", "-b", "main")
    open(os.path.join(a, "base.txt"), "w").write("base\n")
    git(a, "add", ".")
    git(a, "commit", "-qm", "base")
    w = os.path.join(tmp, "repo-wt", "feature")
    git(a, "worktree", "add", "-q", "-b", "feat/big", w)
    open(os.path.join(w, "big.txt"), "w").write("".join(f"line {i}\n" for i in range(600)))
    git(w, "add", ".")
    git(w, "commit", "-qm", "add a big file")
    tip = git(w, "rev-parse", "HEAD")
    # A handoff in the main repo that names the branch; another that does not.
    os.makedirs(os.path.join(a, "docs"))
    open(os.path.join(a, "docs", "HANDOFF-feature.md"), "w").write("Resume on feat/big.\n")
    open(os.path.join(a, "docs", "handoff-other.md"), "w").write("Nothing to see.\n")
    home = Path(tmp) / "home"
    (home / ".claude" / "closings").mkdir(parents=True)
    (home / ".claude" / "closings" / "x.md").write_text("Closed feat/big after review.\n")
    (home / ".claude" / "closings" / "y.md").write_text("Unrelated.\n")
    # A transcript in the main repo's project folder whose session entered the worktree.
    pd = home / ".claude" / "projects" / M.encode(a)
    pd.mkdir(parents=True)
    lines = [{"type": "user", "cwd": a, "message": {"role": "user", "content": "Make the big file " + "x" * 3000}},
             {"type": "assistant", "cwd": w, "message": {"content": [{"type": "text", "text": "first reply"}]}},
             {"type": "assistant", "cwd": w, "message": {"content": [{"type": "text", "text": "Stopped: waiting on you."}]}}]
    (pd / "s1.jsonl").write_text("\n".join(json.dumps(l, separators=(",", ":")) for l in lines) + "\n")
    repo = {"path": a, "default_branch": "main", "has_origin": False,
            "worktrees": [{"path": a, "is_main": True}, wt_facts(w, "feat/big", tip)]}
    row = M.abandoned_row(repo, repo["worktrees"][1], home, [])
    check("key carries repo, folder and tip sha7", row["key"] == f"wt-repo-feature-{tip[:7]}", row["key"])
    check("diff capped at 400 lines", len(row["diff"]["text"].splitlines()) == M.DIFF_CAP, row["diff"]["lines"])
    check("long diff marked truncated with a by-file summary",
          row["diff"]["truncated"] and "big.txt" in row["diff"]["stat"], row["diff"]["stat"])
    check("handoff naming the branch found, other ignored",
          [Path(p).name for p in row["handoffs"]] == ["HANDOFF-feature.md"], row["handoffs"])
    check("closing note naming the branch found", [Path(p).name for p in row["closings"]] == ["x.md"], row["closings"])
    s = row["session"] or {}
    check("session that entered the worktree found from the parent's folder", s.get("transcript", "").endswith("s1.jsonl"))
    # The same session after compression: the plain file is gone, only .jsonl.gz is left.
    import gzip
    plain = pd / "s1.jsonl"
    with gzip.open(str(plain) + ".gz", "wt") as gz:
        gz.write(plain.read_text())
    plain.unlink()
    gs = M.abandoned_row(repo, repo["worktrees"][1], home, [])["session"] or {}
    check("session found after its file is gzipped", gs.get("transcript", "").endswith("s1.jsonl.gz"), gs)
    check("gzipped session still gives the last reply", gs.get("last_assistant") == "Stopped: waiting on you.", gs)
    check("first user message capped at 2,000 chars", len(s.get("first_user", "")) == M.EXCERPT_CAP)
    check("last assistant message is the last one", s.get("last_assistant") == "Stopped: waiting on you.")
    check("handoff makes Resume the default", row["recommendation"] == M.RESUME, row["recommendation"])
    check("unmerged commit: Delete offered but not safe", M.DELETE in row["options"] and not row["delete_safe"])
    M.write_prompt(row, Path(tmp) / "run")
    p = Path(row["prompt"]).read_text()
    check("prompt has the 8-line budget and the contradiction clause",
          "8 lines at most" in p and "return what you saw verbatim" in p)
    check("prompt asks for Mission and every Status keyword", "Mission:" in p and all(k in p for k in M.STATUSES))
    check("prompt forbids Delete for unread commits", 'Never "Delete"' in p)
    check("prompt names the answer file", row["answer_path"] in p)
    dp = Path(row["prompt"]).with_suffix("").with_suffix(".diff")
    check("diff in its own file, prompt stays under one read (10 KB)",
          dp.is_file() and str(dp) in p and len(p.encode()) < 10_000, len(p.encode()))


def test_rules():
    check("Hold when a claim waits on the owner", M.push_recommendation([{"state": "waiting-on-user"}], []) == M.HOLD)
    check("Hold beats running work", M.push_recommendation([{"state": "blocked"}], ["x"]) == M.HOLD)
    check("running work defers the push", M.push_recommendation([], ["x"]) == M.PUSH_LATER)
    check("nothing running: push now", M.push_recommendation([], []) == M.PUSH_NOW)
    new = wt_facts("/x", "b", "t", commits_since_creation=0, ahead_of_remote_default=0)
    check("never-moved, clean, nested-free branch is delete-safe whatever its folder age", M.delete_safe(new))
    check("classifier Delete is safe", M.delete_safe(dict(new, recommendation="Delete")))
    check("reflog expired: never safe", not M.delete_safe(wt_facts("/x", "b", "t", commits_since_creation=None,
                                                                  ahead_of_remote_default=0)))
    det = wt_facts("/x", None, "t", detached=True)
    check("detached: no Delete, no Merge", M.abandoned_options(det, [], 2) == [M.PARK])
    check("nested: no Delete", M.DELETE not in M.abandoned_options(wt_facts("/x", "b", "t", has_nested=True), [], 1))


def test_never_moved():
    base = wt_facts("/x", "b", "t", commits_since_creation=0, ahead_of_remote_default=0)
    for name, kw in [("dirty", {"dirty_count": 2}), ("untracked", {"untracked_count": 1}), ("nested", {"has_nested": ["/y"]}),
                     ("unknown creation point", {"commits_since_creation": None}), ("detached", {"detached": True}),
                     ("git status failed", {"status_failed": True})]:
        check(f"never-moved but {name}: not delete-safe", not M.delete_safe(dict(base, **kw)), kw)
    check("Running never reaches here: a moved, unmerged branch is not delete-safe",
          not M.delete_safe(dict(base, commits_since_creation=1, ahead_of_remote_default=1)))
    row = {"delete_safe": True, "never_moved": True, "classified_delete": False, "options": [M.PARK, M.DELETE],
           "handoffs": [], "closings": [], "answer_path": None}
    check("no closing note, no writer answer: not pre-ticked Delete", M.default_recommendation(row) == M.PARK)
    check("closing note: build-time default is Delete", M.default_recommendation(dict(row, closings=["c.md"])) == M.DELETE)
    check("classifier Delete keeps Delete without a note", M.default_recommendation(dict(row, classified_delete=True)) == M.DELETE)
    with tempfile.TemporaryDirectory() as t:
        a = Path(t) / "a.md"
        a.write_text("Recommended: Park for 30 days\n")
        check("writer Park with no closing note stays Park", M.read_answer(dict(row, answer_path=str(a)))[1] == M.PARK)
        check("writer Park plus a closing note becomes Delete",
              M.read_answer(dict(row, answer_path=str(a), closings=["c.md"]))[1] == M.DELETE)
        a.write_text("Recommended: Resume from its handoff\n")
        check("writer Resume plus a closing note becomes Delete",
              M.read_answer(dict(row, answer_path=str(a), closings=["c.md"], handoffs=["h.md"],
                                 options=[M.RESUME, M.PARK, M.DELETE]))[1] == M.DELETE)
        a.write_text("Recommended: Delete\n")
        check("writer Delete stands without a note", M.read_answer(dict(row, answer_path=str(a)))[1] == M.DELETE)
        a.write_text("Recommended: Park for 30 days\n")
        moved = dict(row, never_moved=False, delete_safe=False, closings=["c.md"], answer_path=str(a))
        check("a row with commits keeps today's rule", M.read_answer(moved)[1] == M.PARK)


def test_replay():
    """Reads the 10 December run at test time (nothing copied in). Skipped when it is not on this machine."""
    run = Path.home() / ".claude" / "cleanup" / "2026-12-10-1615"
    if not (run / "rows.json").is_file() or not (run / "discover.json").is_file():
        print("skip replay: run folder not present")
        return
    rows = json.loads((run / "rows.json").read_text())["abandoned"]
    facts = {w["path"]: w for r in json.loads((run / "discover.json").read_text())["repos"] for w in r["worktrees"]}
    ticked = []
    for row in rows:
        w = facts[row["path"]]
        row = dict(row, delete_safe=M.delete_safe(w), never_moved=M.never_moved_safe(w),
                   classified_delete=w.get("recommendation") == M.DELETE,
                   answer_path=str(run / "abandoned" / f"{row['key']}.answer.md"))
        if M.read_answer(row)[1] == M.DELETE:
            ticked.append(row["name"])
    print("replay pre-ticks Delete on:", sorted(ticked))
    want = {"job-5343-job-inbox-triage-run", "job-5345-job-inbox-triage-run", "job-5347-job-inbox-triage-run",
            "job-5348-job-inbox-triage-run", "job-5350-job-inbox-triage-run", "scad", "weakfish", "starfish"}
    check("replay pre-ticks Delete on exactly the 8 never-moved rows the owner deleted", set(ticked) == want and len(ticked) == 8,
          sorted(ticked))


def sample_rows(tmp):
    ans = Path(tmp) / "a1.answer.md"
    ans.write_text("Mission: tidy the editor so lines stop\n  jumping — above the caret.\n"
                   "Status: **Partial -> Committed** - 1 commit.\nWhy it stopped: the thread closed.\nRecommended: Delete\n")
    ab = {"key": "wt-r-ed-abc1234", "repo": "r", "name": "ed", "path": "/x/ed", "branch": "fix/ed", "tip": "abc1234ff",
          "reason": "1 commit(s) on no default branch", "detached": False, "dirty_files": [], "dirty_count": 0,
          "untracked_count": 0, "commits": 1, "ahead_of_remote_default": 1, "log": "abc1234 fix",
          "handoffs": [], "closings": [], "session": None, "delete_safe": False, "answer_path": str(ans),
          "diff": {"text": "+a — b", "lines": 1, "truncated": False, "stat": ""},
          "options": [M.MERGE, M.PARK, M.DELETE], "recommendation": M.PARK}
    ab2 = dict(ab, key="wt-r-new-def5678", name="new", answer_path=None, delete_safe=True,
               options=[M.PARK, M.DELETE], recommendation=M.DELETE, diff={"text": "", "lines": 0, "truncated": False, "stat": ""})
    push = {"key": "push-r-0123456", "repo": "r", "path": "/x", "default_branch": "main",
            "commits": [{"sha": "0123456789", "subject": "merge feat into main", "date": "2026-11-01", "from": "feat"},
                        {"sha": "1111111999", "subject": "fix | pipe", "date": "2026-11-02", "from": ""}],
            "running": [], "held": [{"thread": "t1", "key": "r:push", "state": "waiting-on-user", "note": "range has others"}],
            "ready": ["feat"], "options": [M.PUSH_NOW, M.PUSH_LATER, M.HOLD], "recommendation": M.HOLD}
    return {"run_id": "2026-11-27-1400", "brief_id": "cleanup-2026-11-27-1400", "generated": "2026-11-27 14:00",
            "counts": {"repos": 2, "worktrees": 6}, "groups": {}, "running": [{"name": "w1", "repo": "r", "doing": "build (in-progress)"}],
            "pruned": [{"name": "old", "repo": "r", "landing": False, "why": "merged"}], "push": [push],
            "abandoned": [ab, ab2], "skipped": [], "parked": 1, "landing_left": 0, "fetch_failed": []}


def test_brief(tmp):
    md = M.render(sample_rows(tmp), read_only=True)
    parts = re.findall(r"^# (.+)$", md, re.M)
    check("four parts in order, then definitions",
          parts == ["Running", "Pruned", "Ready to push", "Looks abandoned", "Docker", "Words used here"], parts)
    check("per-run brief id", "brief-id: cleanup-2026-11-27-1400" in md)
    groups = re.findall(r"<fieldset data-note-group.*?</fieldset>", md, re.S)
    check("one fieldset per decision row (1 push + 2 abandoned)", len(groups) == 3, len(groups))
    notes = dict(re.findall(r'<textarea data-note="([^"]+)"[^>]*hidden>([^<]*)</textarea>', md))
    check("push pre-filled Hold", notes.get("push-r-0123456") == M.HOLD, notes)
    check("unsafe Delete from a subagent falls back to Park", notes.get("wt-r-ed-abc1234") == M.PARK, notes)
    check("no answer file: default recommendation kept", notes.get("wt-r-new-def5678") == M.DELETE, notes)
    check("no hand-written checked attribute", " checked" not in md)
    check("every commit listed by subject, with no SHA", "merge feat into main" in md and "fix \\| pipe" in md
          and not re.search(r"0123456|1111111", re.sub(r"<textarea[^>]*>", "", md)))
    check("held claim shown", "t1 holds r:push at waiting-on-user" in md)
    check("multi-line answer joined", "lines stop jumping, above the caret." in md)
    check("edge row reads Thread mission, Status keyword, Why it stopped",
          all(f"**{l}:**" in md for l in ["Thread mission", "Status", "Why it stopped"]) and "**Partial -> Committed** - 1 commit." in md)
    check("old labels gone", not any(f"**{l}:**" in md for l in M.OLD_LABELS))
    check("diff embedded collapsed", '<details class="example">' in md and "&#8212;" in md)
    check("no raw em dash anywhere", "—" not in md)
    check("Q numbering 1..3", re.findall(r"^## (Q\d+)", md, re.M) == ["Q1", "Q2", "Q3"])
    check("read-only said up front", "read-only run" in md)
    verdict = md.split("## Contents")[0].strip().splitlines()[-1]
    check("verdict under 400 chars and states what untouched approves",
          len(verdict) <= 400 and verdict.startswith("Sending this back untouched approves 3 decisions: push 0 repos now"), verdict)


BUILD = Path.home() / ".claude" / "skills" / "peakstate-brief" / "assets" / "build-brief.mjs"


def build_html(md, tmp, name):
    src = Path(tmp) / f"{name}.md"
    src.write_text(md)
    out = src.with_suffix(".html")
    r = subprocess.run(["node", str(BUILD), str(src), str(out)], capture_output=True, text=True)
    return out.read_text() if r.returncode == 0 and out.is_file() else ""


def test_untrusted_text_cannot_escape(tmp):
    """A diff line, a commit subject, a name or a subagent line that starts with ::: or carries raw HTML."""
    rows = sample_rows(tmp)
    ab = rows["abandoned"][0]
    ab["diff"] = {"text": " :::\n:::html\n<img src=x onerror=alert(1)>\n :::html\n<b>z</b>", "lines": 5,
                  "truncated": False, "stat": ""}
    Path(ab["answer_path"]).write_text("For you: x\n:::\n:::html\n<img src=x onerror=alert(1)>\nRecommended: Park\n")
    rows["push"][0]["commits"][1]["subject"] = "::: <img src=x onerror=alert(1)>"
    rows["push"][0]["held"][0]["note"] = "a\n:::html\n<img src=x onerror=alert(1)>\n:::"
    rows["skipped"] = [{"name": ":::html", "repo": "r", "why": "<img src=x onerror=alert(1)>\n:::"}]
    md = M.render(rows, read_only=True)
    fences = [l for l in md.splitlines() if l.strip().startswith(":::")]
    check("no untrusted line starts a container in the markdown",
          fences.count(":::html") == fences.count(":::") == 5 and len(fences) == 10, fences)
    page = build_html(md, tmp, "inject")
    page = page.split("<script")[0]  # the runtime's own comments name the fieldset
    check("built through build-brief.mjs", bool(page), BUILD)
    check("no live <img from untrusted text", "<img src=" not in page)
    details = re.findall(r'<details class="example">.*?</details>', page, re.S)
    check("diff stays inside one details, with no tick boxes in it",
          len(details) == 1 and "data-note-group" not in details[0] and "&lt;img" in details[0], len(details))
    check("every row's tick boxes are rendered", page.count("<fieldset data-note-group") == 3, page.count("<fieldset data-note-group"))


def test_bulk(tmp):
    """Finished rows join one Q1 question; edge rows keep their own, in the Thread mission + Status format."""
    rows = sample_rows(tmp)
    ed, new = rows["abandoned"]
    fin = Path(tmp) / "fin.answer.md"
    fin.write_text("Mission: A first-run welcome tour for ZERO.\nStatus: Finished -> Merged - The tour is live in production.\n"
                   "Why it stopped: the thread ended after sign-off.\nRecommended: Delete\n")
    done = dict(new, key="wt-zero-tope-1234567", repo="zero-app", name="tope", answer_path=str(fin))
    bad = Path(tmp) / "bad.answer.md"
    bad.write_text("Mission: x.\nStatus: Done and dusted\nRecommended: Delete\n")
    odd = dict(new, key="wt-r-odd-7654321", name="odd", commits=0, answer_path=str(bad))
    dirty = dict(new, key="wt-r-dirty-1111111", name="dirty", dirty_count=1, answer_path=str(fin),
                 diff={"text": "+lock", "lines": 1, "truncated": False, "stat": ""})
    rows["abandoned"] = [ed, done, odd, dirty]
    md = M.render(rows)
    qs = re.findall(r"^## (Q\d+) (.+?) ::", md, re.M)
    check("the first question is the bulk finished question", qs[0] == ("Q1", "Delete these finished worktrees?"), qs[:2])
    check("the bulk line is the owner's format",
          "- zero-app / tope - Status **Finished -> Merged**: Mission: A first-run welcome tour for ZERO. The tour is live in production.\n" in md,
          md[md.find("tope"):][:200])
    check("a bad Status keyword falls back to the facts (no commits, clean: No work started) and still joins the bulk",
          "/ odd - Status **No work started**" in md)
    notes = dict(re.findall(r'<textarea data-note="([^"]+)"[^>]*hidden>([^<]*)</textarea>', md))
    check("bulk members have no fieldset of their own, the bulk is pre-ticked",
          notes.get(M.BULK_KEY) == M.BULK_DELETE and "wt-zero-tope-1234567" not in notes and "wt-r-odd-7654321" not in notes, notes)
    check("an uncommitted file keeps a row out of the bulk", "wt-r-dirty-1111111" in notes and done.get("bulk") == M.BULK_KEY
          and not dirty.get("bulk"))
    check("the diff shows on the dirty row and the merge row only", md.count('<details class="example">') == 2)
    check("the verdict counts the bulk as one decision", "approves 4 decisions" in md, re.findall(r"approves \d+ decisions", md))
    res = {"wt-zero-tope-1234567": {"status": "deleted", "label": M.DELETE, "text": "Deleted the worktree."},
           "wt-r-odd-7654321": {"status": "deleted", "label": M.DELETE, "text": "Deleted the worktree."},
           "wt-r-dirty-1111111": {"status": "none", "label": "Left alone", "text": "Left alone."},
           "wt-r-ed-abc1234": {"status": "none", "label": "Left alone", "text": "Left alone."},
           "push-r-0123456": {"status": "held", "label": M.HOLD, "text": "Held."}}
    two = M.render(rows, results=res, consumed="r2-1")
    check("round two keeps the bulk as Your Q1 answer with each outcome",
          "## Your Q1 answer: Delete all of them :: 2 worktrees" in two and two.count("**What ran:** Deleted the worktree.") == 2)


def test_replay_v2(tmp):
    """The real 11 and 14 December runs re-rendered in the new format (read at test time, skipped when absent)."""
    for run_id in ("2026-12-11-2245", "2026-12-14-0801"):
        rp = Path.home() / ".claude" / "cleanup" / run_id / "rows.json"
        if not rp.is_file():
            print(f"skip replay {run_id}: not present")
            continue
        rows = json.loads(rp.read_text())
        md = M.render(rows)
        n_bulk = sum(1 for a in rows["abandoned"] if a.get("bulk"))
        edge = len(rows["abandoned"]) - n_bulk
        print(f"replay {run_id}: {n_bulk} in the bulk question, {edge} edge rows")
        check(f"{run_id}: bulk question first and finished rows grouped", n_bulk > 0 and "## Q1 Delete these finished worktrees?" in md)
        check(f"{run_id}: no old labels", not any(f"**{l}:**" in md for l in M.OLD_LABELS))
        check(f"{run_id}: every edge row has a Status keyword",
              md.count("**Status:** **") == edge, (md.count("**Status:** **"), edge))
        page = build_html(md, tmp, "replay-" + run_id)
        lint = subprocess.run([sys.executable, str(BUILD.parent / "brief-lint.py"), str(Path(tmp) / f"replay-{run_id}.html")],
                              capture_output=True, text=True)
        check(f"{run_id}: builds and lints clean", bool(page) and lint.returncode == 0, lint.stdout[-600:])


def test_costs():
    base = {"options": [M.MERGE, M.PARK, M.DELETE], "handoffs": [], "tip": "abc1234ff", "commits": 3,
            "ahead_of_remote_default": 0, "dirty_count": 2, "untracked_count": 1, "delete_safe": False}
    why = M.road_costs(base)
    check("0 ahead is not missing: Merge ships 0 commits", why[M.MERGE].startswith("ships 0 commits"), why[M.MERGE])
    check("0 ahead: Delete loses no commit but loses the files",
          why[M.DELETE].startswith("loses no commit, but does lose 3 uncommitted or untracked files"), why[M.DELETE])
    why = M.road_costs(dict(base, ahead_of_remote_default=None))
    check("unknown ahead falls back to the branch's own commits", why[M.MERGE].startswith("ships 3 commits"), why[M.MERGE])
    check("unsafe Delete tags first and says the tag holds commits only",
          "will tag the tip first" in why[M.DELETE] and "the tag holds commits only, so 3 uncommitted" in why[M.DELETE]
          and "recoverable)" not in why[M.DELETE], why[M.DELETE])
    words = ("cost", "ship", "lose")
    for o, t in M.road_costs(dict(base, options=[M.RESUME] + base["options"], handoffs=["h"])).items():
        check(f"{o}: cost, benefit and likelihood in its own text",
              any(w in t for w in words) and "Buys" in t and any(w in t for w in ("Certain", "Likely", "refuse")), t)
    push = {"commits": [{}] * 4, "running": ["w1"], "ready": [], "held": [], "default_branch": "main"}
    for o, t in M.push_costs(push).items():
        check(f"{o}: numbers, benefit and likelihood", re.search(r"\d", t) and "Buys" in t and
              any(w in t for w in ("likely", "Certain", "If it has not landed")), t)
    md = M.render(sample_rows(tempfile.mkdtemp()), read_only=False)
    labels = re.findall(r'<label[^>]*><input [^>]*> ([^<]*)</label>', md)
    check("every option label carries its own cost text", len(labels) == 8 and all(": " in l for l in labels), labels)
    sub = re.search(r"^sub: (.*)$", md, re.M).group(1)
    check("sub line opens with the call and its price in numbers",
          sub.startswith("Sending this back untouched approves 3 decisions: push 0 repos now (0 commits to the remote)"), sub)


RID = "20261218T023817-search-build-6b40"


def run_fixture(tmp, n=16):
    """A real repo with n ticket worktrees of one blocked conductor run, plus one stand-alone worktree."""
    a = os.path.join(tmp, "navx")
    os.makedirs(a)
    git(a, "init", "-q", "-b", "main")
    open(os.path.join(a, "base.txt"), "w").write("base\n")
    git(a, "add", ".")
    git(a, "commit", "-qm", "base")
    open(git(a, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"), "a").write(".scratch/\n")
    run_dir = os.path.join(a, ".scratch", "driver-runs", RID)
    os.makedirs(run_dir)
    paths = []
    for i in range(1, n + 1):
        w = os.path.join(tmp, "navx-wt", f"t{i:02d}")
        git(a, "worktree", "add", "-q", "-b", f"ticket/t{i:02d}-{RID}", w, "main")
        open(os.path.join(w, f"t{i}.txt"), "w").write("x\n")
        git(w, "add", ".")
        git(w, "commit", "-qm", f"ticket {i}")
        paths.append(w)
    solo = os.path.join(tmp, "navx-wt", "solo")
    git(a, "worktree", "add", "-q", "-b", "feat/solo", solo, "main")
    open(os.path.join(solo, "s.txt"), "w").write("s\n")
    git(solo, "add", ".")
    git(solo, "commit", "-qm", "solo")
    open(os.path.join(paths[2], "scratch.txt"), "w").write("left over\n")  # one member holds an untracked file
    home = Path(tmp) / "runhome"
    pd = home / ".claude" / "state" / "programmes" / "nav-two"
    pd.mkdir(parents=True)
    (pd / "programme.json").write_text(json.dumps({
        "id": "nav-two", "label": "Nav part two, the Search build", "status": "running",
        "events": [{"run": "search-build", "detail": "run attempt exited with no finished.json"}],
        "runs": [{"id": "search-build", "repo": a, "status": "blocked", "blocked_reason": "stall cap reached",
                  "run_dir": run_dir, "branch": None, "landed_sha": None}]}))
    (home / ".claude" / "cleanup").mkdir(parents=True)
    ctx = {"now": __import__("time").time(), "sessions": [], "proc_cwds": [], "parked": {}, "self_cwd": "/nonexistent",
           "orca_ok": True, "tmp": tmp}
    r = D.process_repo(Path(a), {}, False, lambda r_, rows: [])
    D.mark_nesting([r])
    D.classify_all([r], ctx, D.load_programmes(home))
    d = {"repos": [r], "groups": {}, "counts": {"repos": 1, "worktrees": len(r["worktrees"]), "fetch_failures": 0}}
    return d, home, a


def test_standalone_work(tmp):
    """A stand-alone driver run keeps its work worktree from state.json, so Resume and Investigate target it."""
    a = os.path.join(tmp, "sa")
    sd = Path(a) / ".scratch" / "driver-runs" / "R1"
    sd.mkdir(parents=True)
    wk = os.path.join(tmp, "sa-work")
    os.makedirs(wk)
    (sd / "state.json").write_text(json.dumps({"_run": {"work": wk}}))
    repo = {"path": a, "worktrees": [{"path": a, "is_main": True}]}
    got = M.standalone_work(repo, "R1")
    check("stand-alone work path read from state.json", got == [os.path.realpath(wk)], got)
    check("no state.json: empty", M.standalone_work(repo, "nope") == [])
    mem = {"name": "m", "path": wk, "branch": "driver/R1", "delete_safe": False, "options": [], "dirty_count": 0, "untracked_count": 0}
    row = M.make_run_row("sa", "R1", [mem], None, False, [], got)
    check("the run row serialises the stand-alone work worktree", row["work"] == got, row["work"])
    rec = {"id": "b", "status": "blocked", "programme": "p", "work": ["/x"]}
    row = M.make_run_row("sa", "R1", [mem], rec, False, [], got)
    check("a conductor record's work wins; its run id and status ride on the row", row["work"] == ["/x"] and row["prun"] == "b" and row["rstatus"] == "blocked", row)
    tk, own = "/m/.scratch/driver-runs/R1/handoffs/01.md", "/m/docs/HANDOFF.md"
    hm = dict(mem, handoffs=[tk, own])
    row = M.make_run_row("sa", "R1", [hm], rec, False, [], got)
    check("a conductor run drops its own per-ticket handoffs, keeps a real handoff", row["handoffs"] == [own], row["handoffs"])
    row = M.make_run_row("sa", "R1", [hm], None, False, [], got)
    check("a stand-alone driver run keeps its ticket handoffs", row["handoffs"] == sorted([tk, own]), row["handoffs"])


def test_runs(tmp):
    """Sixteen Abandoned worktrees of one run render as one question, in the owner's three-line format."""
    d, home, a = run_fixture(tmp)
    ab = [w for w in d["repos"][0]["worktrees"] if w.get("group") == "Abandoned"]
    check("setup: 17 Abandoned worktrees", len(ab) == 17, [(w["path"], w.get("group")) for w in d["repos"][0]["worktrees"]])
    run_dir = Path(tmp) / "runrun"
    rows = M.build_rows(d, run_dir, "r1", "/nonexistent", home=home)
    keys = sorted(r["key"] for r in rows["abandoned"])
    rr = next((r for r in rows["abandoned"] if r.get("members")), {})
    check("one run row plus the stand-alone row", len(keys) == 2 and rr.get("key") == f"run-navx-{RID}", keys)
    check("the run row holds all 16 members", len(rr.get("members", [])) == 16)
    prompts = sorted(p.name for p in (run_dir / "abandoned").glob("*.prompt.md"))
    check("one row-writer prompt for the run, none per member", len(prompts) == 2 and f"run-navx-{RID}.prompt.md" in prompts, prompts)
    pt = Path(rr["prompt"]).read_text()
    check("the run prompt names every member and the record's reason", all(f"t{i:02d}" in pt for i in range(1, 17)) and "stall cap reached" in pt)
    check("run options: Resume (conductor run), Investigate, Park", rr["options"] == [M.RUN_RESUME, M.INVESTIGATE, M.PARK], rr["options"])
    base = dict(rr, handoffs=[], landed=False)
    for st, want in (("planned", True), ("running", True), ("solo", True), ("done", False), ("stopped", False), (None, False)):
        check(f"programme status {st}: conductor Resume {'offered' if want else 'not offered without a handoff'}",
              (M.RUN_RESUME in M.run_options(dict(base, pstatus=st), rr["members"], rr["members"][0])) == want, st)
    closed = M.run_options(dict(base, pstatus="done", handoffs=["/h.md"]), rr["members"], rr["members"][0])
    check("closed programme with a handoff keeps the stand-alone handoff Resume", M.RUN_RESUME in closed, closed)
    check("closed programme with no handoff defaults to Investigate",
          M.default_recommendation(dict(base, pstatus="done", options=M.run_options(dict(base, pstatus="done"), rr["members"], rr["members"][0]))) == M.INVESTIGATE)
    md = M.render(rows)
    try:
        part = M.render(rows, False, {"push-other-abc": {"label": "Push now", "status": "pushed", "text": "x"}}, "r2-1")
    except KeyError as e:
        part = f"KeyError {e}"
    check("round two with only some rows answered keeps the others' questions", "KeyError" not in part and "## Q" in part, part[:200])
    check("an --only apply leaves the bulk Finished question unanswered", "Your Q1 answer" not in part, part[:400])
    qs = re.findall(r"^## Q\d+ (.+?) ::", md, re.M)
    check("exactly one question for the run, one for the solo worktree", len(qs) == 2 and sum("run " + RID in q for q in qs) == 1, qs)
    sec = md[md.find("run " + RID + ": what happens"):]
    i = [sec.find(x) for x in ("**Run mission:**", "**Status:**", "**Why it stopped:**")]
    check("three lines in order", -1 not in i and i == sorted(i), i)
    check("mission from the programme label, why from blocked_reason",
          "Nav part two, the Search build (run search-build)" in sec and "**Why it stopped:** stall cap reached." in sec, sec[:400])
    check("status is the least finished member (an untracked file: Partial -> Committed)", "**Status:** **Partial -> Committed**" in sec, sec[:400])
    check("the member holding a file is named", "uncommitted or untracked files:** t03." in sec)
    notes = dict(re.findall(r'<textarea data-note="([^"]+)"[^>]*hidden>([^<]*)</textarea>', md))
    check("default for an unlanded run is Resume, complete the work, and flush all", notes.get(rr["key"]) == M.RUN_RESUME, notes)
    first = re.search(r"^sub: (.*)$", md, re.M).group(1).split(". ")[0]
    check("the first sentence states the call and its price", first.startswith("Sending this back untouched approves 2 decisions")
          and "1 whole run covering 16 worktrees" in first and "1 thread in all" in first, first)
    # A crash in grouping falls back to one row per worktree, not a failed brief.
    real = M.group_runs
    M.group_runs = lambda *x: 1 / 0
    err = io.StringIO()  # the injected 1/0 is the only source of the fallback message: capture it, do not leak it
    try:
        with contextlib.redirect_stderr(err):
            fb = M.build_rows(d, Path(tmp) / "runfb", "r2", "/nonexistent", home=home)
    finally:
        M.group_runs = real
    check("grouping crash falls back to per-worktree rows", len(fb["abandoned"]) == 17 and not any(r.get("members") for r in fb["abandoned"]))
    check("grouping crash is reported on stderr", "run grouping failed" in err.getvalue() and "ZeroDivisionError" in err.getvalue())


def member(name, **kw):
    m = {"key": f"wt-r-{name}-abc1234", "repo": "r", "name": name, "path": f"/x/{name}", "branch": f"ticket/{name}-{RID}",
         "tip": "abc1234ff", "reason": "r", "detached": False, "dirty_files": [], "dirty_count": 0, "untracked_count": 0,
         "commits": 1, "ahead_of_remote_default": 1, "handoffs": [], "closings": [], "delete_safe": False,
         "options": [M.MERGE, M.PARK, M.DELETE], "recommendation": M.PARK}
    m.update(kw)
    return m


def test_run_rows(tmp):
    """Option order, the landed default, and a finished run as one line of the bulk question."""
    full = M.make_run_row("r", RID, [member("a", branch=f"driver/{RID}", handoffs=["/h.md"]), member("b")], rec={"id": "x"})
    check("option order: Merge and push, Resume, Investigate, Park",
          full["options"] == [M.MERGE, M.RUN_RESUME, M.INVESTIGATE, M.PARK], full["options"])
    landed = M.make_run_row("r", RID, [member("a"), member("b", untracked_count=1)], rec={"id": "x", "label": "L"}, landed=True)
    check("landed run: Delete all offered, no Resume or Merge", landed["options"] == [M.RUN_DELETE, M.INVESTIGATE, M.PARK], landed["options"])
    check("landed run defaults to Delete all", landed["recommendation"] == M.RUN_DELETE)
    done = M.make_run_row("r2", "20261217T101118-md-editor-5c00", [member("c", ahead_of_remote_default=0, delete_safe=True),
                                                                   member("d", ahead_of_remote_default=0, delete_safe=True)])
    check("a stand-alone run whose every member deletes safely counts as landed", done["landed"] and done["recommendation"] == M.RUN_DELETE)
    rows = sample_rows(tmp)
    rows["abandoned"] = [landed, done]
    md = M.render(rows)
    notes = dict(re.findall(r'<textarea data-note="([^"]+)"[^>]*hidden>([^<]*)</textarea>', md))
    check("the landed run with a left-over file keeps its own question, Delete all pre-ticked", notes.get(landed["key"]) == M.RUN_DELETE, notes)
    check("the finished run joins the bulk question", done.get("bulk") == M.BULK_KEY and done["key"] not in notes)
    check("its bulk line gives one status and All work complete",
          "- r2 / run 20261217T101118-md-editor-5c00 - Status **Finished -> Pushed**: Mission: Driver run 20261217T101118-md-editor-5c00. "
          "2 worktrees. Why it stopped: All work complete." in md, md[md.find("- r2 /"):][:300])
    res = {landed["key"]: {"status": "deleted", "label": M.RUN_DELETE, "text": "a: Deleted. b: Deleted."},
           done["key"]: {"status": "deleted", "label": M.RUN_DELETE, "text": "c: Deleted. d: Deleted."},
           "push-r-0123456": {"status": "held", "label": M.HOLD, "text": "Held."}}
    two = M.render(rows, results=res, consumed="r2-1")
    check("the bulk question counts the run's worktrees, not its row",
          "## Q1 Delete these finished worktrees? :: 2 worktrees" in md and "removes 2 folders" in md
          and ": 2 worktrees whose work is done" in md, re.findall(r"^## Q1 .*|removes \d+ folders?|: \d+ worktrees? whose work", md, re.M))
    check("round two: run rows become Your Qn answer", "## Your Q1 answer: Delete all of them :: 2 worktrees" in two
          and f"Your Q3 answer: {M.RUN_DELETE}" in two, re.findall(r"^## Your .*", two, re.M))
    res[done["key"]] = dict(A.run_outcome([({"key": "c", "name": "c"}, {"status": "deleted", "text": "Deleted."}),
                                           ({"key": "d", "name": "d"}, {"status": "asked", "text": "Nothing ran."})]), label=M.RUN_DELETE)
    mixed = M.render(rows, results=res, consumed="r2-2")
    check("round two: a mixed run deletion in the bulk question never reads Left alone",
          "## Your Q1 answer: Delete all of them" in mixed and "Left alone" not in mixed, re.findall(r"^## Your .*", mixed, re.M))
    job = dict(member("j", branch="job/5371-job-inbox-triage-run"), never_moved=True, delete_safe=True, options=[M.PARK, M.DELETE])
    check("a never-moved Job Inbox worktree keeps the Park default (the spec offers Delete, it does not default to it)",
          M.default_recommendation(job) == M.PARK)
    floor = dict(member("f", untracked_count=1), members=[member("f", untracked_count=1)], landed=False)
    check("a status the floor replaces loses the clause written for it",
          M.status_of(floor, {"Status": "Finished -> Pushed - all tickets are live"}) == ("Partial -> Committed", ""),
          M.status_of(floor, {"Status": "Finished -> Pushed - all tickets are live"}))
    pre = dict(member("e"), answer_path=None, delete_safe=True, options=[M.PARK, M.DELETE], recommendation=M.DELETE)
    check("an answer saved against a per-worktree key still reads", M.read_answer(pre)[1] == M.DELETE)


def test_ambiguous_run_match():
    """Two programme records that both match a worktree: no run row, and no fallback to the branch's run ID."""
    repo = {"path": "/x", "worktrees": []}
    items = [(member(n), repo, {"path": f"/x/{n}", "branch": f"ticket/{n}-{RID}"}) for n in ("a", "b")]
    recs = [{"run_id": RID, "id": "one", "branch": None, "work": set(), "status": "running"},
            {"run_id": "other", "id": "two", "branch": None, "work": {"/x/a", "/x/b"}, "status": "running"}]
    real = D.load_programmes
    D.load_programmes = lambda home: {os.path.realpath("/x"): recs}
    try:
        out = M.group_runs(items, Path("/nonexistent"))
    finally:
        D.load_programmes = real
    check("an ambiguous programme match keeps each worktree as its own row", len(out) == 2 and not any(r.get("members") for r in out),
          [r.get("key") for r in out])
    check("run_hits tells no match from two matches", len(D.run_hits(items[0][2], recs)) == 2 and D.run_hits({"path": "/y", "branch": "z"}, recs) == [])


def test_landed_run_leftover(tmp):
    """A landed conductor run whose ticket worktree holds a commit outside the landed work is not a landed row."""
    a = os.path.join(tmp, "lr")
    os.makedirs(a)
    git(a, "init", "-q", "-b", "main")
    open(os.path.join(a, "base.txt"), "w").write("base\n")
    git(a, "add", ".")
    git(a, "commit", "-qm", "base")
    rid = "20261222T090000-land-ab12"
    P = lambda n: os.path.join(tmp, "lr-wt", n)
    git(a, "worktree", "add", "-q", "-b", "driver/" + rid, P("integ"), "main")
    for t in ("t1", "t2"):
        git(a, "worktree", "add", "-q", "-b", f"ticket/{t}-{rid}", P(t), "driver/" + rid)
        open(os.path.join(P(t), t), "w").write(t)
        git(P(t), "add", ".")
        git(P(t), "commit", "-qm", t)
        git(P("integ"), "merge", "-q", "--no-ff", "-m", "merge " + t, f"ticket/{t}-{rid}")
    finished = git(P("integ"), "rev-parse", "HEAD")
    git(a, "merge", "-q", "--no-ff", "-m", "land", "driver/" + rid)
    landed = git(a, "rev-parse", "HEAD")
    open(os.path.join(P("t1"), "scratch.txt"), "w").write("x\n")  # inside the landed work, but holds a file
    open(os.path.join(P("t2"), "late"), "w").write("late\n")  # a commit after the run landed
    git(P("t2"), "add", ".")
    git(P("t2"), "commit", "-qm", "late")
    home = Path(tmp) / "lrhome"
    pd = home / ".claude" / "state" / "programmes" / "p"
    pd.mkdir(parents=True)
    (pd / "programme.json").write_text(json.dumps({"id": "p", "runs": [{
        "id": "land", "repo": a, "status": "landed", "landed_sha": landed, "finished_tip": finished,
        "run_dir": os.path.join(a, ".scratch", "driver-runs", rid), "branch": "driver/" + rid}]}))
    (home / ".claude" / "cleanup").mkdir(parents=True)
    ctx = {"now": __import__("time").time(), "sessions": [], "proc_cwds": [], "parked": {}, "self_cwd": "/nonexistent",
           "orca_ok": True, "tmp": tmp}
    r = D.process_repo(Path(a), {}, False, lambda r_, rows: [])
    D.mark_nesting([r])
    D.classify_all([r], ctx, D.load_programmes(home))
    g = {w["branch"]: w.get("group") for w in r["worktrees"]}
    check("setup: both tickets Abandoned", g.get(f"ticket/t1-{rid}") == g.get(f"ticket/t2-{rid}") == "Abandoned", g)
    d = {"repos": [r], "groups": {}, "counts": {"repos": 1, "worktrees": len(r["worktrees"]), "fetch_failures": 0}}
    rows = M.build_rows(d, Path(tmp) / "lrrun", "r1", "/nonexistent", home=home)
    rr = next((x for x in rows["abandoned"] if x.get("members")), {})
    check("a run with a member tip outside the landed work is not landed, and does not default to Delete all",
          rr and not rr["landed"] and rr["recommendation"] != M.RUN_DELETE, (rr.get("landed"), rr.get("recommendation")))


def main():
    tmp = os.path.realpath(tempfile.mkdtemp())
    test_abandoned_inputs(tmp)
    test_rules()
    test_never_moved()
    test_replay()
    test_brief(tmp)
    test_costs()
    test_untrusted_text_cannot_escape(tmp)
    test_bulk(tmp)
    test_replay_v2(tmp)
    test_standalone_work(tmp)
    test_runs(tmp)
    test_run_rows(tmp)
    test_landed_run_leftover(tmp)
    test_ambiguous_run_match()
    if FAILS:
        print(f"\nFAILED {len(FAILS)}: {FAILS}")
        sys.exit(1)
    print("\nPASS")


if __name__ == "__main__":
    main()
