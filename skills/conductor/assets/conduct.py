#!/usr/bin/env python3
"""conduct.py: the deterministic parts of /conductor (spec docs/specs/conductor.md, areas H and J).

    conduct.py route <programme-id>            validate, then print {"mode": "solo"|"loop", ...} as JSON
    conduct.py solo-done <programme-id> --sha S    a one-run programme landed in this thread: mark it done
    conduct.py status [<programme-id>]         one line per programme, or one programme's table
    conduct.py note <packet>                   write the closing note (markdown) beside the packet's brief
    conduct.py finish <packet>                 one done bubble per repo, then close-out-done (programme done)

State root: $CONDUCTOR_STATE_DIR, else --root, else ~/.claude/state/programmes. The Agent X tool is
$CONDUCTOR_XAGENT, else ~/.claude/bin/xagent-ask. Exit 0 ok, 1 refused or a bubble failed, 2 usage.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import programme as P  # noqa: E402


def git_ok(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True).returncode == 0


def repo_name(path):
    return Path(path).name or str(path)


def local_ref(ref):
    """`origin/main` -> `main`: ancestry is checked against the LOCAL default branch."""
    return ref[len("origin/"):] if ref.startswith("origin/") else ref


def default_ref(run):
    if run.get("default_ref"):
        return local_ref(run["default_ref"])
    r = subprocess.run(["git", "-C", str(run["repo"]), "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"],
                       capture_output=True, text=True)
    return local_ref(r.stdout.strip()) or "main"


# ---------- /conductor <id> ----------

def route(pid, root):
    p = P.open_programme(pid, root)
    errs = P.validate(p)
    if errs:
        print("\n".join(errs), file=sys.stderr)
        return 1
    if p["status"] == "planned":  # the activation barrier: one transaction picks loop or solo
        p = P.transact(pid, "activate", {}, root)
    elif p["status"] not in ("running", "solo"):
        print(f"programme {pid} is {p['status']}, not planned or running", file=sys.stderr)
        return 1
    solo = p["status"] == "solo"
    r = p["runs"][0] if p["runs"] else {}
    print(json.dumps({"mode": "solo" if solo else "loop", "programme": pid, "label": p["label"],
                      "runs": len(p["runs"]), "gates": len(p["gates"]),
                      "run": {k: r.get(k) for k in ("id", "repo", "tickets", "gate", "default_ref")} if solo else None}))
    return 0


def solo_done(pid, sha, root):
    """The one-run thread path: the run built and landed in this thread, so walk the run to landed,
    then raise and decide the close-out event. Same ops the loop uses, so the file stays valid."""
    p = P.open_programme(pid, root)
    if p["status"] != "solo" or len(p["runs"]) != 1 or p["gates"]:
        raise P.Refused("solo-done is for a one-run programme with no gate that /conductor reserved as solo")
    rid = p["runs"][0]["id"]
    for st in ("running", "finished", "landing", "landed"):
        P.transact(pid, "set", {"target": rid, "status": st, "fields": {"landed_sha": sha} if st == "landed" else {}}, root)
    p = P.transact(pid, "event", {"kind": "close-out", "run": None, "detail": "solo"}, root)
    eid = p["events"][-1]["id"]
    P.transact(pid, "set", {"target": f"event:{eid}", "status": "running", "fields": {}}, root)
    P.transact(pid, "decide", {"event": eid, "decision": "close-out-done"}, root)
    print(f"{pid} done")
    return 0


# ---------- /conductor status ----------

def status(pid, root):
    if pid:
        print(P.render(P.open_programme(pid, root)))
        return 0
    base = P.state_root(root)
    rows = []
    for d in sorted(base.glob("*/")) if base.is_dir() else []:
        try:
            p = P.open_programme(d.name, root)
        except P.Refused:
            continue
        n = sum(r["status"] == "landed" for r in p["runs"])
        b = sum(r["status"] == "blocked" for r in p["runs"])
        rows.append(f"{p['id']}  [{p['status']}]  {n}/{len(p['runs'])} landed"
                    + (f", {b} blocked" if b else "") + f"  {p['label']}")
    print("\n".join(rows) or "no programmes")
    return 0


# ---------- close-out ----------

def load_packet(path):
    pk = json.loads(Path(path).read_text())
    return pk, pk["programme"]["id"]


def checked_rows(pk, p):
    """Spec H.1: re-confirm every landed_sha is on the repo's local default branch, now."""
    runs = {r["id"]: r for r in p["runs"]}
    rows = []
    for row in pk["landed"]:
        r = runs[row["run"]]
        branch = local_ref(row.get("default_branch") or default_ref(r))
        on = git_ok(r["repo"], "merge-base", "--is-ancestor", row["landed_sha"] or "", branch)
        rows.append({**row, "on_default": on, "default_branch": branch})
    return rows


def push_plan(pk, rows):
    """Per repo: pushable (the loop allowed it and every landing is still on the default branch),
    migrations, a gate tie, and whether the push may be recommended."""
    plan = []
    for entry in pk["push"]:
        mine = [x for x in rows if x["repo"] == entry["repo"]]
        bad = [x["run"] for x in mine if not x["on_default"]]
        ok = entry["allowed"] and not bad and bool(mine)
        why = entry.get("reason") or (f"not on the default branch: {', '.join(bad)}" if bad else None)
        tie = [x["run"] for x in mine if x.get("gate_tie")]
        branch = local_ref(entry.get("default_branch") or "") or (mine[0]["default_branch"] if mine else "default branch")
        plan.append({"repo": entry["repo"], "name": repo_name(entry["repo"]), "ok": ok, "why": why, "branch": branch,
                     "label": f"{repo_name(entry['repo'])} ({entry['repo']})",
                     "runs": [x["run"] for x in mine], "tie": tie,
                     "migrations": [m for x in mine if x["on_default"] for m in x.get("migrations", [])],
                     "held_migrations": [m for x in mine if not x["on_default"] for m in x.get("migrations", [])],
                     "recommend": ok and not tie})
    return plan


def build_note(pk, p):
    rows = checked_rows(pk, p)
    plan = push_plan(pk, rows)
    ok = [x for x in plan if x["ok"]]
    mig = sum(len(x["migrations"]) for x in ok)
    blocked, waiting = pk["blocked"], pk["waiting_on_blocked"]
    label = p["label"]
    if ok:
        names = ", ".join(x["name"] for x in ok)
        n = sum(len(x["runs"]) for x in ok)
        branches = ", ".join(sorted({x["branch"] for x in ok}))
        lead = (f"Push {len(ok)} repo{'s' if len(ok) != 1 else ''} ({names}): {n} run{'s' if n != 1 else ''} "
                f"landed on local {branches}, and the push applies {mig} migration file{'s' if mig != 1 else ''} to production first")
        held_n = len(rows) - n
        lead += f"; {held_n} landed run{'s' if held_n != 1 else ''} in other repos {'are' if held_n != 1 else 'is'} held back" if held_n else ""
        lead += f"; {len(blocked)} run{'s' if len(blocked) != 1 else ''} blocked and not included." if blocked else "."
    elif rows:
        lead = f"Do not push yet: {len(rows)} run{'s' if len(rows) != 1 else ''} landed, but none is cleared to push (reasons below)."
    else:
        lead = f"Nothing landed, so there is nothing to push: {len(blocked)} run{'s' if len(blocked) != 1 else ''} blocked."
    tied = [x for x in plan if x["ok"] and x["tie"]]
    if tied:
        lead += " A gate passed at a tie in " + ", ".join(x["name"] for x in tied) + "; that is a tie, not a pass with room."
    out = ["---", f"title: {label}: programme closing", f"brief-id: closing-{p['id']}",
           f"eyebrow: Programme closing", f"sub: {lead}", "---", "", "## Answers", "", "Is it finished?",
           f": {'Yes, every run landed.' if not blocked and not waiting else 'No: ' + str(len(blocked) + len(waiting)) + ' run(s) did not land.'}",
           "", "# Closing", "", lead, "", "## What landed", ""]
    out += [f"- **{x['run']}** ({repo_name(x['repo'])}): `{(x['landed_sha'] or '')[:10]}`, "
            f"{'on local ' + x['default_branch'] if x['on_default'] else 'NOT on the default branch'}, "
            f"{'reviewed' if x.get('reviewed') else 'no review record'}"
            + (", gate passed at a tie" if x.get("gate_tie") else "") for x in rows] or ["Nothing landed."]
    if blocked or waiting:
        out += ["", "## What blocked, and why", ""]
        out += [f"- **{b['run']}:** {b.get('reason') or 'no reason recorded'}" for b in blocked]
        out += [f"- **{w}:** waits on a blocked run and did not start." for w in waiting]
    decided = [x for x in pk["leftovers"] if x.get("source") == "decision"]
    rest = [x for x in pk["leftovers"] if x.get("source") != "decision"]
    if decided:
        out += ["", "## Decided without you", "",
                "Calls the runs were confident to make on their own: inside the spec, reversible by a follow-up run, "
                "no money, credentials or publishing. Reverse any of them with a follow-up run.", ""]
        out += [f"- **{x.get('run')}:** {x['text']}" for x in decided]
    asked = [g for g in p.get("gates", []) if g.get("runtime")]
    if asked:
        out += ["", "## What you were asked during the run", ""]
        out += [f"- **{g['before'][0]}, {g.get('ticket')}:** {g['status']}" for g in asked]
    if rest:
        out += ["", "## Leftovers", ""] + [f"- {x['text']}" + (f" (for run {x['to']})" if x.get("to") not in (None, "closing") else "")
                                           for x in rest]
    out += ["", "## Migrations now on the local default branch", ""]
    out += [f"- **{x['name']}:** " + (", ".join(f"`{m}`" for m in x["migrations"]) or "none") for x in plan] or ["None."]
    held = [x for x in plan if not x["ok"]]
    if held:
        out += ["", "## Held back from /push", ""] + [f"- **{x['label']}:** {x['why'] or 'no landed run'}" for x in held]
    hm = [x for x in plan if x["held_migrations"]]
    if hm:
        out += ["", "## Migrations held back (on a branch that is not the local default)", ""]
        out += [f"- **{x['name']}:** " + ", ".join(f"`{m}`" for m in x["held_migrations"]) for x in hm]
    out += ["", "## Next steps for you", ""]
    opts = []
    for x in plan:
        if not x["ok"]:
            continue
        line = (f"**/push in {x['label']}** ({len(x['runs'])} run{'s' if len(x['runs']) != 1 else ''}; "
                f"applies {len(x['migrations'])} migration file{'s' if len(x['migrations']) != 1 else ''} first)")
        if x["tie"]:
            line += f": not recommended, the gate passed at a tie for {', '.join(x['tie'])}. Re-run the gate first."
        opts.append((line, x["recommend"]))
    rec = [o for o in opts if o[1]]
    if len(opts) == 1:
        opts[0] = (opts[0][0] + (" (Recommended)" if opts[0][1] else ""), opts[0][1])
    elif len(rec) == 1:
        opts = [(o[0] + " (Recommended)" if o[1] else o[0], o[1]) for o in opts]
    for i, (line, _) in enumerate(opts, 1):
        out.append(f"{i}. {line}")
    if len(rec) >= 2:
        out.append(f"{len(opts) + 1}. **All the recommended pushes** ({', '.join(x['name'] for x in plan if x['recommend'])}), "
                   "each in its own thread (Recommended)")
    if not opts:
        out.append("1. Nothing to push. Read the blocked and held-back runs above first.")
    out += ["", "Each repo also has its own Agent X done bubble carrying its `/push`.", ""]
    return "\n".join(out), plan


def note(packet, root):
    pk, pid = load_packet(packet)
    text, _ = build_note(pk, P.open_programme(pid, root))
    md = Path(pk["closing"]).with_suffix(".md")
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(text)
    print(md)
    return 0


def finish(packet, root):
    pk, pid = load_packet(packet)
    p = P.open_programme(pid, root)
    plan = push_plan(pk, checked_rows(pk, p))
    tool = os.environ.get("CONDUCTOR_XAGENT") or str(Path.home() / ".claude" / "bin" / "xagent-ask")
    mark = Path(pk["closing"]).with_name("closeout-posted.json")
    try:  # an empty or corrupt marker counts as absent
        posted = json.loads(mark.read_text())
        posted = posted if isinstance(posted, list) else []
    except (OSError, ValueError):
        posted = []
    plabel = p["label"] if len(p["label"]) <= 60 else p["label"][:59] + "\u2026"  # keeps the push line inside the note cap
    for x in plan:
        if x["repo"] in posted:  # a retried close-out never posts a second bubble
            continue
        if x["ok"] and x["recommend"]:
            argv = [tool, "--done", "--note", f"Done. Run in {x['label']}: {plabel} landed on local {x['branch']}. "
                    f"Pushing applies {len(x['migrations'])} migration file(s) first.", "--copy", "/push"]
        elif x["ok"]:  # a gate tie: not recommended, so the bubble carries no command to paste
            argv = [tool, "--done", "--note", f"Done. Run in {x['label']}: {plabel} landed on local {x['branch']}. "
                    f"/push held back: the gate passed at a tie for {', '.join(x['tie'])}. Re-run the gate first."]
        else:
            argv = [tool, "--done", "--note", f"Done. No /push for {x['label']}: {x['why'] or 'nothing landed'}."]
        if len(argv[3]) > 200:  # xagent-ask refuses a note over 200 chars (exit 64); a long programme label did it
            argv[3] = argv[3][:199] + "\u2026"
        rc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True).returncode
        if rc != 0:
            print(f"bubble for {x['name']} failed (exit {rc}); decide nothing, retry", file=sys.stderr)
            return 1
        posted.append(x["repo"])
        tmp = mark.with_name(mark.name + ".tmp")
        tmp.write_text(json.dumps(posted))
        os.replace(tmp, mark)
    ev = next((e for e in p["events"] if e["kind"] == "close-out" and e["status"] == "running"), None)
    if ev is None:
        print("no running close-out event", file=sys.stderr)
        return 1
    P.transact(pid, "decide", {"event": ev["id"], "decision": "close-out-done"}, root)
    print(f"{pid} done, {len(posted)} bubble(s)")
    return 0


def main(argv):
    ap = argparse.ArgumentParser(prog="conduct.py")
    ap.add_argument("--root")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("route", "solo-done", "note", "finish"):
        s = sub.add_parser(c)
        s.add_argument("target")
        if c == "solo-done":
            s.add_argument("--sha", required=True)
    s = sub.add_parser("status")
    s.add_argument("target", nargs="?")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "route":
            return route(a.target, a.root)
        if a.cmd == "solo-done":
            return solo_done(a.target, a.sha, a.root)
        if a.cmd == "status":
            return status(a.target, a.root)
        return (note if a.cmd == "note" else finish)(a.target, a.root)
    except P.Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
