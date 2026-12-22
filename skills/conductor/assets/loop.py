#!/usr/bin/env python3
"""loop.py: the conductor's loop (spec docs/specs/conductor.md, area F).

launchd runs one tick every 60 s (install-loop.sh). A tick calls no model and claims nothing in
the warden. It reads programme.json, state.json, finished.json, attempt records, the warden
register and the jobs poller's run records, and for every `running` programme it:

  1. sweeps attempts (attempt.py: lost supervisors, never-started attempts);
  2. settles each ended attempt once: a run attempt with a matching finished.json -> `finished`
     (or a `needs` event), with no marker -> `stall`; a landing attempt is `landed` only when the
     live default branch moved and the branch's current tip is its ancestor, else `land-failed`;
     an exception attempt that decided nothing puts its event back to `pending` (still counted);
  3. lands the first ready run in land_order through a landing attempt (`claude -p "/merge"` from
     the run worktree), one per repo, records `landed_sha` from the live refs, then cleans up every
     ticket worktree and branch, the run worktree and driver/<run-id>, and runs `git worktree prune`;
  4. starts every waiting run whose depends_on have landed (and whose `before` gates are answered),
     within the caps: 3 live /driver runs per machine, 2 per repo, counting warden driver keys
     and jobs-poller runs too;
  5. turns one pending event per programme into an exception (or close-out) attempt;
  6. raises the close-out event once when every run is landed, blocked, or waits on a blocked run;
  7. posts one Agent X link bubble when a run lands or blocks.
  Gates run between steps 3 and 4: deliver, delivered, answered, retried, expired or failed.

Human gates (spec area F, Gates): a gate whose `after` runs have all landed is delivered by a
`command` attempt that runs `brief-deliver <brief>` (no model, no cap). It is `delivered` once the
listener has lived CONDUCTOR_GATE_ALIVE_S (30 s), and `answered` only when `<stem>.responses.json`
beside the brief exists and is newer than that delivery: a notice or a listener's output is never
an answer. A listener that dies sooner is retried, 3 tries in all, then the gate is `failed` and its
`before` runs are blocked. A listener that exits later with no answer file (the 12 h timeout)
raises a `gate-expired` event, decided by the loop itself, and the gate is delivered again; the
third expiry fails the gate the same way. CONDUCTOR_BRIEF_DELIVER overrides the tool's path.
An answer is read before it releases anything: the same write that marks a planned gate `answered`
raises a `gate-answered` event, and the gate's `before` runs wait until an exception attempt has
decided it (`proceed`; `deliver` an artefact the answers ask for, through deliver-link; `hold` a run
the answers defer). A held run starts only after `programme.py release`.

Runtime asks: planning answers every question it can, so a programme plans no gates. A decision
that comes up during a run and that the run is not confident to take is written by the run as a
built brief at `<run-dir>/asks/<ticket-id>.html`; the run blocks that ticket and finishes the
rest. Each tick turns every new ask brief into an attended gate `before` its run, delivered at once
like any gate. A run that finishes blocked while it has an unconsumed ask goes back to `waiting`
(no `needs` event), so it resumes as soon as every ask is answered; the resume attempt consumes
the answers. A run's confident calls come back as findings starting `DECIDED:`, which the closing
brief lists under "Decided without you".

Usage: loop.py [--root DIR]          one tick (the loop lock held -> exit 0 at once)
       loop.py report <programme>    the counter-metric and session counts, as JSON
"""

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent / "threads" / "assets"))
sys.path.insert(0, str(HERE.parent.parent / "driver"))
import programme as P  # noqa: E402
import attempt as A  # noqa: E402
import register as R  # noqa: E402  (read-only: the loop never appends to the warden)
import driver_state as D  # noqa: E402

MAX_MACHINE, MAX_REPO = 3, 2  # spec Thresholds: live /driver runs per machine and per repo
LIVE = ("spawning", "running")
STALE_LOCK_S = 5  # a lock dir with no pid file is another tick mid-creation for this long
_children = []  # supervisors this process started; polled so a long-lived caller (the tests) reaps them


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%S ") + msg, flush=True)


# ---------- git (the loop's own env: no attempt guard applies to it) ----------

def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def rev(repo, ref):
    return git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}") if ref else None


def is_ancestor(repo, a, b):
    return bool(a and b) and subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", a, b],
                                            capture_output=True).returncode == 0


def default_of(run):
    return run.get("default_ref") or (A.default_branch(run["repo"]) if os.path.isdir(run.get("repo") or "") else None)


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError, TypeError):
        return None


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


# ---------- operations (registered in programme.OPS: one lock, one rev, one log) ----------

def _ended(a):
    return a["status"] in ("exited", "lost")


def _still_running(p):
    """A pause or stop committed after step() read the programme must win: no new session."""
    if p["status"] != "running":
        raise P.Refused(f"programme {p['id']} is {p['status']}, not running")


def op_start_run(p, a):
    _still_running(p)
    r = P._run(p, a["run"])
    if r["status"] != "waiting":
        raise P.Refused(f"run {r['id']} is {r['status']}, not waiting")
    live = [x["id"] for x in p.get("attempts", {}).values() if x.get("run") == r["id"] and x["status"] in LIVE
            and x["kind"] in ("run", "landing")]
    if live:
        raise P.Refused(f"run {r['id']} still has a live attempt: {', '.join(live)}")
    P._move(P.RUN_STATUS, f"run {r['id']}", r["status"], "running")
    r.update(status="running", run_dir=a["run_dir"])
    r.pop("leases_released", None)  # a resumed run claims afresh; a later block releases again
    r.pop("leases_abandoned", None)
    if r.get("resume_session_id"):  # an API-error retry: the attempt resumes that session
        a["attempt"]["resume_session_id"] = r.pop("resume_session_id")
    for x in p.get("leftovers", []):  # programme-run.json carries them to this run
        if x.get("to") == r["id"] and not x.get("consumed"):
            x["consumed"] = a["attempt"]["id"]
    for g in open_asks(p, r["id"]):  # this attempt reads the answers beside each ask brief
        if g["status"] == "answered":
            g["consumed"] = a["attempt"]["id"]
    return A.op_attempt_new(p, {"attempt": a["attempt"]})


def op_start_land(p, a):
    _still_running(p)
    r = P._run(p, a["run"])
    P._move(P.RUN_STATUS, f"run {r['id']}", r["status"], "landing")
    if r["status"] != "finished" or r.get("finish") != "ready-to-merge":
        raise P.Refused(f"run {r['id']} is not finished and ready to merge")
    r.update(status="landing", pre_land_sha=a["pre_land_sha"])
    return A.op_attempt_new(p, {"attempt": a["attempt"]})


def op_start_event(p, a):
    """pending -> running and the attempt record, in one write: two ticks can never both start it.
    At the exception cap the event is decided `block` instead, and no attempt is made."""
    _still_running(p)
    p = P.op_set(p, {"target": f"event:{a['event']}", "status": "running"})
    if p.get("_capped"):
        return p
    return A.op_attempt_new(p, {"attempt": a["attempt"]})


API_RETRY_CAP = 2  # API-error resumes per run; EXCEPTION_CAP counts exception sessions, not these
LOG_TAIL = 256 * 1024


def api_error_session(a, log_path):
    """The session id when the attempt's log ends in a Claude API-error result for that session,
    else None. Reads the tail only; any parse failure means "not an API error"."""
    try:
        with open(log_path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - LOG_TAIL))
            lines = f.read().decode("utf-8", "replace").splitlines()
        last = next(ln for ln in reversed(lines) if ln.strip())
        o = json.loads(last)
    except (OSError, StopIteration, ValueError):
        return None
    if isinstance(o, dict) and o.get("terminal_reason") == "api_error" and o.get("session_id") \
            and o["session_id"] == a.get("session_id"):
        return o["session_id"]
    return None


def op_settle(p, a):
    """Settle one ended attempt, exactly once."""
    at = A._attempt(p, a["id"])
    if at.get("settled") or not _ended(at):
        raise P.Refused(f"attempt {at['id']} is {at['status']} or already settled")
    at["settled"] = True
    if a.get("run_status"):
        r = P._run(p, a["run"])
        P._move(P.RUN_STATUS, f"run {r['id']}", r["status"], a["run_status"])
        r["status"] = a["run_status"]
    if a.get("run_fields"):
        P._run(p, a["run"]).update(a["run_fields"])
    if a.get("event_pending") is not None:
        e = P._event(p, a["event_pending"])
        if e["status"] == "running":
            e["status"] = "pending"
    for ev in a.get("events", []):
        P.op_event(p, ev)
    have = {(x.get("run"), x["text"]) for x in p.get("leftovers", [])}
    for x in a.get("leftovers", []):
        if (x.get("run"), x["text"]) not in have:
            p.setdefault("leftovers", []).append(x)
    return p


def op_cleaned(p, a):
    P._run(p, a["run"])["cleanup"] = a["cleanup"]
    have = {(x.get("run"), x["text"]) for x in p.get("leftovers", [])}
    for t in a["cleanup"].get("left", []):  # the close-out brief lists what cleanup kept
        if (a["run"], t) not in have:
            p.setdefault("leftovers", []).append({"text": t, "to": "closing", "run": a["run"], "source": "cleanup"})
    return p


def op_leases_released(p, a):
    P._run(p, a["run"])["leases_released"] = True
    return p


def open_close_out(p):
    """A close-out event that still counts: one superseded by a reopened gate does not."""
    return any(e["kind"] == "close-out" and e.get("decision") != "superseded" for e in p["events"])


def op_close_out(p, a):
    if open_close_out(p):
        raise P.Refused("the close-out event is already raised")
    p = P.op_event(p, {"kind": "close-out", "run": None, "detail": a["packet"]})
    return p


def op_announce(p, a):
    p["announced"] = a["announced"]
    return p


GATE_TRIES = 3  # spec F: a listener that dies at start gets 3 tries, then the gate fails


def _gate(p, gid):
    g = next((x for x in p["gates"] if x["id"] == gid), None)
    if g is None:
        raise P.Refused(f"unknown gate {gid!r}")
    return g


def _fail_gate(p, g, reason):
    P._move(P.GATE_STATUS, f"gate {g['id']}", g["status"], "failed")
    g.update(status="failed", failed_reason=reason)
    for rid in g["before"]:
        r = P._run(p, rid)
        if r["status"] == "waiting":
            r.update(status="blocked", blocked_reason=f"gate {g['id']} failed: {reason}")


def op_gate_deliver(p, a):
    """waiting (or delivered, after an expiry) -> delivering, with the listener's attempt record,
    in one write. A delivering gate whose listener died goes back through waiting, so `tries`
    counts every listener of this round."""
    _still_running(p)
    g = _gate(p, a["gate"])
    if g["status"] == "delivering":
        if g.get("attempt") != a.get("replaces"):
            raise P.Refused(f"gate {g['id']} is delivering through another listener")
        g["status"] = "waiting"
    elif g["status"] == "delivered":
        g["tries"] = 0  # a fresh round after an expiry
    elif g["status"] != "waiting":
        raise P.Refused(f"gate {g['id']} is {g['status']}")
    P.op_set(p, {"target": g["id"], "status": "delivering"})
    g.update(attempt=a["attempt"]["id"], delivered_at=a["now"])
    return A.op_attempt_new(p, {"attempt": a["attempt"]})


def op_gate(p, a):
    """One gate move the loop observed: delivered, answered, expired (re-delivery follows) or failed."""
    g = _gate(p, a["gate"])
    if g.get("attempt") != a["attempt"]:
        raise P.Refused(f"gate {g['id']} moved on from attempt {a['attempt']}")
    to = a["to"]
    if to == "expired":
        if g.get("expired_attempt") == a["attempt"]:
            return p  # already counted: a crash before the re-delivery must not count it twice
        g["expired_attempt"] = a["attempt"]
        if g["status"] == "delivering":
            P.op_set(p, {"target": g["id"], "status": "delivered"})
        g["expired"] = g.get("expired", 0) + 1
        capped = g["expired"] > P.EXCEPTION_CAP
        P.op_event(p, {"kind": "gate-expired", "run": (g["before"] or [None])[0], "detail": a["detail"]})
        p["events"][-1].update(status="decided", decision="block" if capped else "redeliver", gate=g["id"])
        if capped:
            _fail_gate(p, g, f"gate-expired cap reached ({g['expired']} expiries)")
        return p
    if to == "failed":
        _fail_gate(p, g, a["detail"])
        return p
    if to == "answered" and g["status"] == "delivering":
        P.op_set(p, {"target": g["id"], "status": "delivered"})
    P.op_set(p, {"target": g["id"], "status": to})
    if to == "answered":
        g["answer"] = a["detail"]
        if not g.get("runtime"):  # a runtime ask's own run reads its answer when it resumes
            P.op_event(p, {"kind": "gate-answered", "run": None, "detail": a["detail"]})
            p["events"][-1]["gate"] = g["id"]
    return p


def ask_gate_id(run_id, stem):
    return "ask-" + re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{run_id}-{stem}")


def op_ask(p, a):
    """Add one runtime ask as an attended gate before its run. Idempotent by gate id."""
    _still_running(p)
    r = P._run(p, a["run"])
    gid = ask_gate_id(r["id"], a["ticket"])
    if any(g["id"] == gid for g in p["gates"]):
        return p
    if any(x["id"] == gid for x in p["runs"]):
        raise P.Refused(f"ask gate id {gid} clashes with a run id")
    p["gates"].append({"id": gid, "after": [], "before": [r["id"]], "brief": a["brief"], "attended": True,
                       "runtime": True, "ticket": a["ticket"], "raised_at": a["now"],
                       "status": "waiting", "tries": 0})
    return p


def open_asks(p, rid):
    """Runtime asks a run still has to resume on: not yet consumed by a later attempt, not failed."""
    return [g for g in p.get("gates", []) if g.get("runtime") and rid in g["before"]
            and not g.get("consumed") and g["status"] != "failed"]


def failed_asks(p, rid):
    return [g for g in p.get("gates", []) if g.get("runtime") and rid in g["before"]
            and not g.get("consumed") and g["status"] == "failed"]


P.OPS.update({"loop-gate-deliver": op_gate_deliver, "loop-gate": op_gate, "loop-ask": op_ask})
P.OPS.update({"loop-start-run": op_start_run, "loop-start-land": op_start_land,
              "loop-start-event": op_start_event, "loop-settle": op_settle,
              "loop-cleaned": op_cleaned, "loop-leases-released": op_leases_released, "loop-close-out": op_close_out, "loop-announce": op_announce})


# ---------- the loop lock (mkdir + pid file + stale takeover, as poll.sh) ----------

def take_lock(d):
    try:
        os.mkdir(d)
    except FileExistsError:
        held = read_json(d / "pid")
        if held and A.pid_alive(held.get("pid"), held.get("start")):
            return False
        if held is None:
            try:
                if time.time() - d.stat().st_mtime < STALE_LOCK_S:
                    return False  # another tick is still writing its pid
            except FileNotFoundError:
                pass
        log(f"removed stale loop lock (pid {held and held.get('pid')})")
        shutil.rmtree(d, ignore_errors=True)
        try:
            os.mkdir(d)
        except FileExistsError:
            return False
    write_json(d / "pid", {"pid": os.getpid(), "start": A.lstart(os.getpid())})
    return True


# ---------- capacity: warden keys, jobs-poller runs and every programme's live attempts ----------

def repo_name(repo):
    return R.repo_of(cwd=repo) if repo and os.path.isdir(repo) else os.path.basename(repo or "")


def all_programmes(root):
    base = P.state_root(root)
    if not base.is_dir():
        return []
    out = []
    for d in sorted(base.iterdir()):
        if d.name.startswith(".") or not (d / "programme.json").exists():
            continue
        try:
            out.append(P.open_programme(d.name, root))
        except P.Refused as e:
            log(f"{d.name}: unreadable: {e}")
    return out


def live_load(root):
    """(machine count, {repo name: count}) of live /driver runs, and the set of repos with a live
    landing (or a live `<repo>:merge` warden claim)."""
    seen, landing = {}, set()
    for p in all_programmes(root):
        for a in p.get("attempts", {}).values():
            if a["status"] not in LIVE or a["kind"] not in ("run", "landing"):
                continue
            r = next((x for x in p["runs"] if x["id"] == a.get("run")), {})
            name = repo_name(r.get("repo"))
            if a["kind"] == "run":
                seen[f"{name}:driver:{os.path.basename(a.get('run_dir') or a['id'])}"] = name
            else:
                landing.add(name)
    reg = Path.home() / ".claude" / "state" / "work-register.jsonl"
    if reg.is_file():
        recs = []
        for line in reg.read_text(errors="ignore").splitlines():
            try:
                recs.append(json.loads(line))
            except ValueError:
                continue
        sess = R.sessions(recs)
        for key, c in R.claims(recs).items():
            if c.get("state") not in R.OPEN | R.HELD or not R.alive(sess.get(c.get("session"), {}).get("pid")):
                continue
            parts = key.split(":")
            if len(parts) >= 3 and parts[1] == "driver":
                seen.setdefault(key, parts[0])
            elif len(parts) == 2 and parts[1] == "merge":
                landing.add(parts[0])
    per = {}
    for name in seen.values():
        per[name] = per.get(name, 0) + 1
    machine = len(seen)
    runs = Path.home() / ".config" / "jobs" / "runs"
    for f in sorted(runs.glob("*.json")) if runs.is_dir() else []:
        rec = read_json(f) or {}
        if not R.alive(rec.get("pid")):
            continue
        machine += 1
        # ponytail: a jobs lane is `owner/repo`; its basename is the key repo_name() gives a folder
        for lane in rec.get("lanes") or []:
            key = os.path.basename(str(lane).rstrip("/"))
            per[key] = per.get(key, 0) + 1
    return machine, per, landing


# ---------- supervisors ----------

def spawn(pid, aid, root):
    """Start the supervisor detached, in its own session (launchd's AbandonProcessGroup keeps it)."""
    pdir = P._paths(root, pid)[0]
    (pdir / "attempts").mkdir(parents=True, exist_ok=True)
    with open(pdir / "attempts" / f"{aid}.supervisor.log", "ab") as err:
        cmd = [sys.executable, str(HERE / "attempt.py")]
        if root:
            cmd += ["--root", str(root)]
        _children.append(subprocess.Popen(cmd + ["run", pid, aid], stdin=subprocess.DEVNULL,
                                          stdout=subprocess.DEVNULL, stderr=err, start_new_session=True))


def reap():
    _children[:] = [c for c in _children if c.poll() is None]


# ---------- settle ----------

def finding_needs_judgement(text):
    return "needs-judgement" in (text or "")


DECIDED = "DECIDED:"


def is_decision(text):
    return (text or "").lstrip().startswith(DECIDED)


ASK_SETTLE_S = 5  # an ask brief younger than this may still be being written


def discover_asks(pid, p, root, now=None):
    t = time.time() if now is None else now
    for r in p["runs"]:
        if not r.get("run_dir") or r["status"] not in ("running", "waiting"):
            continue
        d = Path(r["run_dir"]) / "asks"
        # once the run's attempt has ended its files are final: register them now, before settle
        ended = not any(a.get("run") == r["id"] and a["kind"] == "run" and not _ended(a)
                        for a in p.get("attempts", {}).values())
        for html in sorted(d.glob("*.html")) if d.is_dir() else []:
            if ask_gate_id(r["id"], html.stem) in {g["id"] for g in p["gates"]}:
                continue
            try:
                if not ended and t - html.stat().st_mtime < ASK_SETTLE_S:
                    continue
                p = P.transact(pid, "loop-ask", {"run": r["id"], "ticket": html.stem, "brief": str(html),
                                                 "now": t}, root)
                log(f"{pid}: {r['id']}: ask {html.stem} raised for the owner")
            except (OSError, P.Refused) as e:
                log(f"{pid}: {r['id']}: ask {html.stem}: {e}")
    return p


def settle(pid, p, root):
    for a in list(p.get("attempts", {}).values()):
        if not _ended(a) or a.get("settled"):
            continue
        r = next((x for x in p["runs"] if x["id"] == a.get("run")), None)
        args = {"id": a["id"], "run": a.get("run")}
        never_started = a["status"] == "lost" and not a.get("supervisor")
        if a["kind"] == "run" and r and r["status"] == "running":
            fin = read_json(Path(a.get("run_dir") or "") / "finished.json") if a.get("run_dir") else None
            if never_started:
                args["run_status"] = "waiting"  # the loop died before the supervisor: start it again
                if a.get("resume_session_id"):  # a retry that never spawned: the next attempt still resumes it
                    args["run_fields"] = {"resume_session_id": a["resume_session_id"]}
            elif fin and fin.get("attempt") == a["id"]:
                decided = [f for f in fin.get("findings") or [] if is_decision(f.get("text"))]
                plain = [f for f in fin.get("findings") or [] if not finding_needs_judgement(f.get("text"))
                         and not is_decision(f.get("text"))]
                judge = [f for f in fin.get("findings") or [] if finding_needs_judgement(f.get("text"))]
                args["leftovers"] = [{"text": f"{f.get('ticket')}: {f.get('text')}", "to": "closing",
                                      "run": r["id"], "source": "finding"} for f in plain]
                args["leftovers"] += [{"text": f"{f.get('ticket')}: {f.get('text')[len(DECIDED):].strip()}",
                                       "to": "closing", "run": r["id"], "source": "decision"} for f in decided]
                args["events"] = [{"kind": "needs-judgement", "run": r["id"],
                                   "detail": f"{f.get('ticket')}: {f.get('text')}"} for f in judge]
                args["run_fields"] = {"branch": fin.get("branch"), "finish": fin.get("status"),
                                      "finished_tip": fin.get("tip")}
                if fin.get("status") == "ready-to-merge":
                    args["run_status"] = "finished"
                elif failed_asks(p, r["id"]):  # the owner could not be reached: block, no exception attempt
                    args["run_status"] = "blocked"
                    args["run_fields"]["blocked_reason"] = "ask " + ", ".join(
                        f"{g['id']} failed: {g.get('failed_reason')}" for g in failed_asks(p, r["id"]))
                elif open_asks(p, r["id"]):  # waits on the owner's answer, then resumes; not an exception
                    args["run_status"] = "waiting"
                else:
                    detail = fin.get("needs") or "blocked tickets: " + ", ".join(fin.get("blocked_tickets") or [])
                    args["events"].append({"kind": "needs", "run": r["id"], "detail": detail})
            elif (sid := api_error_session(a, P._paths(root, pid)[0] / "attempts" / f"{a['id']}.log")) \
                    and r.get("api_retries", 0) < API_RETRY_CAP:
                args["run_status"] = "waiting"  # resume the same session: no stall, no exception session
                args["run_fields"] = {"api_retries": r.get("api_retries", 0) + 1, "resume_session_id": sid}
            else:
                args["events"] = [{"kind": "stall", "run": r["id"], "detail":
                                   f"run attempt {a['id']} {a['status']} ({a.get('reason')}) with no finished.json"}]
        elif a["kind"] == "landing" and r and r["status"] == "landing":
            args.update(settle_landing(p, a, r, never_started, root))
        elif a["kind"] in ("exception", "close-out") and a.get("event") is not None:
            args["event_pending"] = a["event"]  # no decide: back to pending, the attempt still counted
        try:
            P.transact(pid, "loop-settle", args, root)
        except P.Refused as e:
            log(f"{pid}: settle {a['id']}: {e}")


def settle_landing(p, a, r, never_started, root):
    if never_started:
        return {"run_status": "finished"}
    repo, default = r["repo"], a["default_branch"]
    now, tip = rev(repo, default), rev(repo, r.get("branch"))
    moved = now and now != r.get("pre_land_sha")
    if moved and tip and is_ancestor(repo, tip, now):
        out = {"run_status": "landed", "run_fields": {"landed_sha": now, "reviewed": bool(a.get("review")),
                                                      "review": a.get("review")}}
        if not a.get("review"):  # C8: a landing with no review record never counts as reviewed
            out["events"] = [{"kind": "needs-judgement", "run": r["id"], "detail":
                              f"landing attempt {a['id']} moved {default} with no review record; "
                              "/push must not be queued for this repo until it is reviewed"}]
        return out
    log_path = str(P._paths(root, p["id"])[0] / "attempts" / f"{a['id']}.log")
    return {"events": [{"kind": "land-failed", "run": r["id"], "detail":
                        f"landing attempt {a['id']} {a['status']} ({a.get('reason')}, exit {a.get('exit_code')}); "
                        f"{default} {'did not move' if not moved else 'moved without the branch'}; log {log_path}"}]}


# ---------- cleanup after a landing (spike C9: no model attempt removes a worktree or a branch) ----------

def worktrees(repo):
    out, cur = [], None
    for ln in (git(repo, "worktree", "list", "--porcelain") or "").splitlines():
        if ln.startswith("worktree "):
            cur = {"path": ln[9:]}
            out.append(cur)
        elif cur is not None and ln.startswith("branch refs/heads/"):
            cur["branch"] = ln[len("branch refs/heads/"):]
        elif cur is not None and ln.startswith("locked"):
            cur["locked"] = ln[7:]
    return out


def _load_cleanup(name, attr):
    """One name from the cleanup skill, or None when it cannot load. Built from this file's real path,
    because launchd runs the loop with no working folder."""
    cleanup = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "cleanup")
    if cleanup not in sys.path:
        sys.path.insert(0, cleanup)
    try:
        return getattr(__import__(name), attr)
    except Exception:  # noqa: BLE001
        return None


def _load_is_artefact():
    """The cleanup skill's one list of rebuildable files. None when it cannot load: unique_files then fails closed."""
    return _load_cleanup("prune_auto", "is_artefact")


def _unreadable_programme(root):
    """True when any programme file under the state root fails to open (all_programmes skips those)."""
    base = P.state_root(root)
    if not base.is_dir():
        return False
    for d in base.iterdir():
        if d.name.startswith(".") or not (d / "programme.json").exists():
            continue
        try:
            P.open_programme(d.name, root)
        except Exception:  # noqa: BLE001 - any failure to read counts: ownership then fails closed
            return True
    return False


def _name_matched_branches(repo, r, root):
    """Local `ticket/*-<run_id>` branches of this run, found by name because the driver records no
    branch per ticket. Only when run_id has the generated shape (cleanup's run_id_of) and no other run
    for the same repo in any programme has it: a short or reused id would match another run's branches."""
    rid = os.path.basename((r.get("run_dir") or "").rstrip("/"))
    run_id_of = _load_cleanup("discover", "run_id_of")
    if not rid or run_id_of is None or run_id_of(rid) != rid or _unreadable_programme(root):
        return set()
    real = os.path.realpath(repo)
    n = sum(1 for p in all_programmes(root) for x in p.get("runs", [])
            if os.path.realpath(x.get("repo") or "") == real
            and os.path.basename((x.get("run_dir") or "").rstrip("/")) == rid)
    if n != 1:
        return set()
    out = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/ticket/") or ""
    return {b for b in out.splitlines() if b.endswith("-" + rid)}


def unique_files(wt):
    """Untracked and ignored paths a worktree removal would destroy. Symlinks (driver land links
    `.env*` and node_modules in) and rebuildable caches do not count."""
    r = subprocess.run(["git", "-C", str(wt), "status", "--porcelain", "-z", "--ignored=matching", "-uall"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return ["(git status failed)"]
    is_artefact = _load_is_artefact()
    if is_artefact is None:
        return ["(artefact list not loadable)"]
    out = []
    for e in r.stdout.split("\0"):
        if e[:3] not in ("?? ", "!! "):
            continue
        rel = e[3:].rstrip("/")
        cands = [rel]
        full = os.path.join(wt, rel)
        if e.endswith("/") and os.path.isdir(full) and not os.path.islink(full):
            # git lists an all-ignored folder as one entry: judge the files inside it (as prune_auto.folder_is_safe does)
            cands = []
            for dp, dns, fns in os.walk(full):
                here = os.path.relpath(dp, wt).split(os.sep)
                dns[:] = [d for d in dns if not is_artefact(tuple(here + [d]))]
                cands += ["/".join(here + [f]) for f in fns]
        for c in cands:
            parts = c.split("/")
            if is_artefact(tuple(parts)):
                continue
            if any(os.path.islink(os.path.join(wt, *parts[:i + 1])) for i in range(len(parts))):
                continue
            out.append(c)
    return out


def release_leases(r, landed_on=None):
    """Area C: free a markdown-tracker run's ticket leases, keyed by run id (the run dir's name).
    With landed_on (the default branch) only once landed_sha is on it; without, the operator's
    abandon-leases decision. A repo with no lease file is a no-op. True once the leases are freed
    or there were none to free; False (a lock timeout, a corrupt file) means retry next tick."""
    rid = Path(r.get("run_dir") or "").name
    if not rid:
        return True
    ns = argparse.Namespace(repo=r["repo"], run_id=rid, tickets=[], wait=LEASE_WAIT, target=landed_on,
                            landed=r.get("landed_sha") if landed_on else None,
                            abandon=None if landed_on else rid)
    try:
        rc = D.cmd_release_tickets(ns)
    except (OSError, ValueError) as e:  # a corrupt lease file: report, never read it as empty
        rc = str(e)
    if rc != 0:
        log(f"{rid}: leases not released ({rc}), retrying next tick")
    return rc == 0


LEASE_WAIT = 30.0  # seconds release_leases waits for the claims lock (tests shorten it)


def cleanup(pid, r, root):
    """Remove the run's ticket worktrees and branches, the run worktree and driver/<run-id>, then
    `git worktree prune`. Runs only after `landed_sha` is stored. Only branches the run recorded
    (state.json ticket branches, the integration branch) or name-matched `ticket/*-<run_id>` are candidates, and one goes only when its
    tip is on the landed work (pre-squash tip, or the landed sha); a worktree with uncommitted tracked
    changes, untracked or ignored files of its own (unique_files), or a lock that is not a conductor
    attempt's, is left with its branch and reported (op_cleaned copies it into the leftovers)."""
    repo, landed = r["repo"], r.get("landed_sha")
    default = r.get("default_ref") or A.default_branch(repo)
    if not is_ancestor(repo, landed, rev(repo, default)):
        return {"left": [f"landed_sha {landed} is not on {default}: nothing removed"]}
    if not release_leases(r, default):
        return None  # leases still held: record no cleanup, so the next tick retries
    st = read_json(Path(r.get("run_dir") or "") / "state.json") or {}
    meta = st.get("_run") or {}
    tip = r.get("finished_tip") or (read_json(Path(r["run_dir"]) / "finished.json") or {}).get("tip")
    # Candidates: the run's own records (ticket branches in state.json, the integration branch) plus
    # `ticket/*-<run_id>` branches matched by name (_name_matched_branches). Ancestry is the safety
    # check before a delete, never the source of the set.
    recorded = {v.get("branch") for v in st.values() if isinstance(v, dict) and v.get("branch")}
    named = _name_matched_branches(repo, r, root)
    recorded |= {meta.get("integration_branch"), r.get("branch")} | named
    branches = {b for b in recorded if b and b != default and rev(repo, b)
                and (is_ancestor(repo, rev(repo, b), landed) or (tip and is_ancestor(repo, rev(repo, b), tip)))}
    done = {"worktrees": [], "branches": [], "left": [
        f"{b}: commits not on the landed work, branch and worktree kept" for b in sorted(named - branches)]}
    ticket_wts = {v.get("worktree") for v in st.values() if isinstance(v, dict) and v.get("worktree")}
    paths = {os.path.realpath(x) for x in ticket_wts | {meta.get("work")} if x}
    wts = worktrees(repo)
    main_wt = os.path.realpath(wts[0]["path"]) if wts else None
    for w in wts[1:]:
        rp = os.path.realpath(w["path"])
        if rp == main_wt or not (rp in paths or w.get("branch") in branches):
            continue
        if "locked" in w:
            if not w["locked"].startswith(A.LOCK_PREFIX):
                done["left"].append(f"{w['path']}: locked ({w['locked']})")
                branches.discard(w.get("branch"))
                continue
            git(repo, "worktree", "unlock", w["path"])  # a SIGKILLed supervisor leaves its locks
        if os.path.isdir(w["path"]) and git(w["path"], "status", "--porcelain", "--untracked-files=no"):
            done["left"].append(f"{w['path']}: uncommitted tracked changes")
            branches.discard(w.get("branch"))
            continue
        keep = unique_files(w["path"]) if os.path.isdir(w["path"]) else []
        if keep:
            done["left"].append(f"{w['path']}: untracked or ignored files kept: {', '.join(keep[:10])}"
                                + (f" (+{len(keep) - 10} more)" if len(keep) > 10 else ""))
            branches.discard(w.get("branch"))
            continue
        if git(repo, "worktree", "remove", "--force", w["path"]) is None:
            done["left"].append(f"{w['path']}: git worktree remove failed")
            branches.discard(w.get("branch"))
            continue
        done["worktrees"].append(w["path"])
    git(repo, "worktree", "prune")
    for b in sorted(branches):
        # -d where git agrees it is merged; -D only after the ancestry check above (a squash landing)
        ok = git(repo, "branch", "-d", b) is not None or git(repo, "branch", "-D", b) is not None
        (done["branches"] if ok else done["left"]).append(b)
    return done


# ---------- start, land, exceptions, close-out ----------

def deps_landed(p, r):
    return all(P._run(p, d)["status"] == "landed" for d in r.get("depends_on", []))


def gates_open(p, r):
    """Every gate before the run is answered, and its gate-answered event (if any) is decided."""
    unread = {e.get("gate") for e in p.get("events", []) if e["kind"] == "gate-answered" and e["status"] != "decided"}
    return all(g["status"] == "answered" and g["id"] not in unread
               for g in p.get("gates", []) if r["id"] in g.get("before", []))


def stuck(p, r, seen=None):
    """A waiting run that can never start: a gate guarding it failed, or a dependency is blocked,
    directly or further up."""
    if any(g["status"] == "failed" and r["id"] in g.get("before", []) for g in p.get("gates", [])):
        return True
    seen = seen or set()
    for d in r.get("depends_on", []):
        dr = P._run(p, d)
        if d in seen:
            continue
        seen.add(d)
        if dr["status"] == "blocked" or (dr["status"] == "waiting" and stuck(p, dr, seen)):
            return True
    return False


def run_dir_for(r):
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", r["id"]).strip("-")[:40] or "run"
    rid = f"{time.strftime('%Y%m%dT%H%M%S')}-{slug}-{secrets.token_hex(2)}"
    return str(Path(r["repo"]) / ".scratch" / "driver-runs" / rid)


def _repo_rel(f, repo):
    """The driver reads a local ticket as a path inside the repo (it checks it with `git show
    <default>:<path>` and edits it in the run's own worktree), so a file under the repo is given
    relative to it. A file outside the repo keeps its absolute path."""
    try:
        return str(Path(f).resolve().relative_to(Path(repo).resolve()))
    except ValueError:
        return str(f)


def resolve_tickets(r):
    """A ticket entry that names a folder (absolute, or relative to the run's repo) becomes the
    folder's `*.md` files, sorted and relative to the repo, read when the run starts. A local path not ending `.md` is a
    folder even when missing (then empty). An earlier run in the programme (a plan
    run) can then write the tickets a later run builds. Returns (tickets, empty folders)."""
    out, empty = [], []
    for t in r.get("tickets", []):
        t_ = str(t)
        cand = Path(t_) if os.path.isabs(t_) else Path(r["repo"]) / t_
        local = "://" not in t_ and not t_.startswith("#") and "/" in t_
        # a local path that is not a .md file names a folder, even when it is missing: git keeps no
        # empty folder, so a plan run that wrote no tickets leaves no folder behind
        if local and (cand.is_dir() or not t_.endswith(".md")):
            files = sorted(_repo_rel(f, r["repo"]) for f in cand.glob("*.md") if f.is_file()) if cand.is_dir() else []
            if not files:
                empty.append(str(cand))
            out += files
        else:
            out.append(t)
    return out, empty


def start_runs(pid, p, root):
    machine, per, _ = live_load(root)
    for r in p["runs"]:
        if r["status"] != "waiting" or r.get("held") or not deps_landed(p, r) or not gates_open(p, r):
            continue
        name = repo_name(r["repo"])
        if machine >= MAX_MACHINE or per.get(name, 0) >= MAX_REPO:
            log(f"{pid}: {r['id']} waits for capacity ({machine} live on the machine, {per.get(name, 0)} in {name})")
            continue
        prior = [a for a in p.get("attempts", {}).values() if a.get("run") == r["id"] and a["kind"] == "run"]
        if any(a["status"] in LIVE or not A.child_gone(a.get("child")) for a in prior):
            log(f"{pid}: {r['id']}: an earlier attempt's process still lives; no resume yet")
            continue
        if any(e.get("run") == r["id"] and e["status"] != "decided" for e in p.get("events", [])):
            continue  # an open event owns this run until it is decided: never start beside it
        tickets, empty = resolve_tickets(r)
        if empty:  # the folder a plan run was to fill is empty: one needs event, never a silent start
            if not any(e.get("run") == r["id"] and e["kind"] == "needs" and e["status"] != "decided"
                       for e in p.get("events", [])):
                try:
                    p = P.transact(pid, "event", {"kind": "needs", "run": r["id"],
                                                  "detail": "ticket folder has no .md tickets: " + ", ".join(empty)}, root)
                    log(f"{pid}: {r['id']}: ticket folder empty: {', '.join(empty)}")
                except P.Refused as e:
                    log(f"{pid}: {r['id']}: {e}")
            continue
        run_dir = r.get("run_dir") or run_dir_for(r)
        try:
            rec = A.make_record(p, "run", run=r["id"], run_dir=run_dir, cwd=r["repo"], branch=default_of(r))
        except P.Refused as e:
            log(f"{pid}: {r['id']}: {e}")
            continue
        Path(run_dir).mkdir(parents=True, exist_ok=True)
        D._exclude_scratch(run_dir)  # as driver_state init does: the main checkout stays clean
        try:
            p = P.transact(pid, "loop-start-run", {"run": r["id"], "run_dir": run_dir, "attempt": rec}, root)
        except P.Refused as e:
            log(f"{pid}: start {r['id']}: {e}")
            continue
        # leftovers sent `--to` this run: extra work the run must do, or report back as findings
        extra = [x["text"] for x in p.get("leftovers", []) if x.get("to") == r["id"]]
        write_json(Path(run_dir) / "programme-run.json", {
            "programme": pid, "attempt": rec["id"], "run": r["id"], "repo": r["repo"],
            "tickets": tickets, "gate": r.get("gate"), "label": p.get("label"),
            "leftovers": extra})
        spawn(pid, rec["id"], root)
        machine, per[name] = machine + 1, per.get(name, 0) + 1
        log(f"{pid}: started {r['id']} ({rec['id']}) in {run_dir}")
    return p


def answer_file(brief):
    b = Path(brief)
    return b.with_name(b.stem + ".responses.json")


def answered_since(brief, ts):
    """Only the answer file counts, and only one written after this delivery."""
    try:
        return answer_file(brief).stat().st_mtime > ts
    except OSError:
        return False


def deliver(pid, p, root, g, replaces=None):
    tool = os.environ.get("CONDUCTOR_BRIEF_DELIVER") or str(Path.home() / ".claude" / "bin" / "brief-deliver")
    near = [r for r in p["runs"] if r["id"] in g["before"] + g["after"]] or p["runs"]
    try:
        rec = A.make_record(p, "command", cwd=str(Path(g["brief"]).parent), argv=[tool, g["brief"]],
                            label=f"gate:{g['id']}", branch=default_of(near[0]) if near else None)
        p = P.transact(pid, "loop-gate-deliver", {"gate": g["id"], "attempt": rec, "now": time.time(),
                                                  "replaces": replaces}, root)
    except P.Refused as e:
        log(f"{pid}: gate {g['id']}: {e}")
        return p
    spawn(pid, rec["id"], root)
    log(f"{pid}: gate {g['id']} delivering ({rec['id']}, try {_gate(p, g['id'])['tries']})")
    return p


def stop_listener(a):
    sup = a.get("supervisor") or {}
    if a.get("status") == "running" and A.pid_alive(sup.get("pid"), sup.get("pid_start")):
        try:
            os.kill(sup["pid"], signal.SIGTERM)  # the supervisor reaps the listener's group
        except OSError:
            pass


def gates(pid, p, root, now=None):
    alive_s = A._env_float("CONDUCTOR_GATE_ALIVE_S", 30)
    for gid in [x["id"] for x in p.get("gates", [])]:
        g = _gate(p, gid)
        st = g["status"]
        if st in ("answered", "failed"):
            continue
        if st == "waiting":
            dead = [r for r in g["after"] if P._run(p, r)["status"] == "blocked"
                    or (P._run(p, r)["status"] == "waiting" and stuck(p, P._run(p, r)))]
            if dead:  # an `after` run can never land: no brief, the guarded runs block
                try:
                    p = P.transact(pid, "loop-gate", {"gate": gid, "attempt": g.get("attempt"), "to": "failed",
                                                      "detail": f"after run {dead[0]} is blocked"}, root)
                    log(f"{pid}: gate {gid} failed: after run {dead[0]} is blocked")
                except P.Refused as e:
                    log(f"{pid}: gate {gid}: {e}")
                continue
            if all(P._run(p, r)["status"] == "landed" for r in g["after"]):
                if not g.get("brief") or not os.path.isabs(g["brief"]):  # validate refuses this; old state
                    try:
                        p = P.transact(pid, "loop-gate", {"gate": gid, "attempt": g.get("attempt"), "to": "failed",
                                                          "detail": "the gate has no absolute brief path"}, root)
                        log(f"{pid}: gate {gid} failed: no absolute brief path")
                    except P.Refused as e:
                        log(f"{pid}: gate {gid}: {e}")
                    continue
                p = deliver(pid, p, root, g)
            continue
        a = p.get("attempts", {}).get(g.get("attempt")) or {}
        t = time.time() if now is None else now
        move = None
        if answered_since(g["brief"], g["delivered_at"]):
            move = ("answered", str(answer_file(g["brief"])))
        elif a and _ended(a):
            lived = (a.get("ended") or t) - (a.get("started") or a.get("created") or t)
            if st == "delivering" and (not a.get("child") or lived < alive_s):
                if g["tries"] < GATE_TRIES:
                    log(f"{pid}: gate {gid}: listener died at start ({a.get('reason')}); retrying")
                    p = deliver(pid, p, root, g, replaces=g["attempt"])
                    continue
                move = ("failed", f"the listener died at start {g['tries']} times (last: {a.get('reason')}, "
                                  f"exit {a.get('exit_code')})")
            else:
                move = ("expired", f"listener {a['id']} exited (exit {a.get('exit_code')}) with no answer file")
        elif st == "delivering" and a.get("status") == "running" and a.get("child") \
                and t - (a.get("started") or t) >= alive_s:
            move = ("delivered", None)
        if not move:
            continue
        try:
            p = P.transact(pid, "loop-gate", {"gate": gid, "attempt": g["attempt"], "to": move[0],
                                              "detail": move[1]}, root)
        except P.Refused as e:
            log(f"{pid}: gate {gid}: {e}")
            continue
        log(f"{pid}: gate {gid} {move[0]}" + (f": {move[1]}" if move[1] else ""))
        if move[0] == "answered":
            stop_listener(a)
        elif move[0] == "expired" and _gate(p, gid)["status"] == "delivered":
            p = deliver(pid, p, root, _gate(p, gid))  # one fresh bubble per expiry
    return p


def land_next(pid, p, root):
    live_land = [a for a in p.get("attempts", {}).values() if a["kind"] == "landing" and a["status"] in LIVE]
    for rid in p["land_order"]:
        r = P._run(p, rid)
        if r["status"] != "finished" or r.get("finish") != "ready-to-merge" or not deps_landed(p, r):
            continue
        if any(a.get("run") == rid for a in live_land):
            return p
        if any(e.get("run") == rid and e["status"] in ("pending", "running") for e in p["events"]):
            log(f"{pid}: {rid} waits: an unresolved event must be decided before it lands")
            continue
        _, _, landing = live_load(root)
        if repo_name(r["repo"]) in landing:
            log(f"{pid}: {rid} waits: another landing holds {repo_name(r['repo'])}")
            return p
        default = default_of(r)
        try:
            rec = A.make_record(p, "landing", run=rid, run_dir=r["run_dir"], branch=default)
            p = P.transact(pid, "loop-start-land", {"run": rid, "pre_land_sha": rev(r["repo"], default),
                                                    "attempt": rec}, root)
        except P.Refused as e:
            log(f"{pid}: land {rid}: {e}")
            return p
        spawn(pid, rec["id"], root)
        log(f"{pid}: landing {rid} ({rec['id']})")
        return p  # the first ready run in land_order only
    return p


SHOW = {"resume": "resume", "retry-land": "retry-land", "block": "block <reason>",
        "leftover": "leftover <text> --to <run-id|closing>", "reorder": "reorder",
        "abandon-leases": "abandon-leases <run-id>", "close-out-done": "close-out-done",
        "proceed": "proceed", "deliver": "deliver <abs path> --note <line>", "hold": "hold <run-id> <reason>"}


def read_answers(g):
    """The gate's saved responses as a JSON object, or None while they cannot be read."""
    try:
        answers = json.loads(Path(g.get("answer") or "").read_text())
    except (OSError, ValueError):
        return None
    return answers if isinstance(answers, dict) else None


def unreadable_answers(pid, p, e):
    """A gate-answered event whose answers do not parse stays pending: no attempt decides it
    blind, so the gate's runs keep waiting. Logged every tick until the file reads."""
    if e["kind"] != "gate-answered":
        return False
    g = next((x for x in p["gates"] if x["id"] == e.get("gate")), None)
    if g is not None and read_answers(g) is not None:
        return False
    log(f"{pid}: event {e['id']} waits: gate {e.get('gate')} answers unreadable at {g and g.get('answer')}")
    return True


def packet_for(p, e, pdir):
    r = next((x for x in p["runs"] if x["id"] == e.get("run")), None)
    paths = {}
    if r and r.get("run_dir"):
        paths["run_dir"] = r["run_dir"]
        lands = r["attempts"]["land"]
        if lands:
            paths["land_log"] = str(pdir / "attempts" / f"{lands[-1]}.log")
    extra = {}
    if e["kind"] == "gate-answered":  # the answers ride in the packet: the brief sits outside the allowed paths
        g = next(x for x in p["gates"] if x["id"] == e.get("gate"))
        out = pdir / P.DELIVERIES
        out.mkdir(parents=True, exist_ok=True)
        paths["deliveries"] = str(out)
        answers = read_answers(g)
        if answers is None:  # the file changed after unreadable_answers checked it: wait, never start blind
            raise P.Refused(f"gate {g['id']} answers unreadable; event waits")
        extra ={"gate": {"id": g["id"], "brief": g.get("brief"), "before": g["before"], "after": g["after"]},
                 "answers": answers, "deliver_link": str(HERE / "deliver-link")}
    return {**extra, "programme": {"id": p["id"], "label": p["label"], "status": p["status"],
                          "land_order": p["land_order"],
                          "runs": [{"id": x["id"], "status": x["status"], "depends_on": x["depends_on"]}
                                   for x in p["runs"]]},
            "event": e, "paths": paths,
            "decisions": [SHOW[d] for d in P.allowed_decisions(p, e)]}


def start_event(pid, p, root):
    if any(e["status"] == "running" for e in p["events"]):
        return p
    pending = [e for e in p["events"] if e["status"] == "pending" and e["kind"] != "gate-expired"
               and not unreadable_answers(pid, p, e)]
    if not pending:
        return p
    e = min(pending, key=lambda x: x["id"])
    pdir = P._paths(root, pid)[0]
    r = next((x for x in p["runs"] if x["id"] == e.get("run")), None)
    anyrun = r or (p["runs"][0] if p["runs"] else {})
    try:
        if e["kind"] == "close-out":
            packet = e["detail"]
            rec = A.make_record(p, "close-out", event=e["id"], packet=packet, cwd=anyrun.get("repo"),
                                prompt=f"/conductor --close-out {packet}", branch=default_of(anyrun))
        else:
            packet = str(pdir / "events" / f"{e['id']}.json")
            write_json(packet, packet_for(p, e, pdir))
            rec = A.make_record(p, "exception", run=e.get("run"), event=e["id"], packet=packet,
                                run_dir=r.get("run_dir") if r else None, cwd=anyrun.get("repo"),
                                branch=default_of(anyrun))
        p = P.transact(pid, "loop-start-event", {"event": e["id"], "attempt": rec}, root)
    except P.Refused as e2:
        log(f"{pid}: event {e['id']}: {e2}")
        return p
    if rec["id"] in p.get("attempts", {}):
        spawn(pid, rec["id"], root)
        log(f"{pid}: event {e['id']} ({e['kind']}) -> {rec['kind']} attempt {rec['id']}")
    else:
        log(f"{pid}: event {e['id']} ({e['kind']}): exception cap reached, decided {_event_decision(p, e['id'])}")
    return p


def _event_decision(p, eid):
    return next((x.get("decision") for x in p["events"] if x["id"] == eid), None)


def local_branch(ref):
    """`origin/main` -> `main`: landings are checked against the LOCAL default branch."""
    return ref[len("origin/"):] if ref and ref.startswith("origin/") else ref


def close_out_packet(p, pdir):
    landed, by_repo, default_of = [], {}, {}
    for r in p["runs"]:  # every repo in the programme gets a push entry, landed or not
        by_repo.setdefault(r["repo"], [])
        default_of.setdefault(r["repo"], local_branch(r.get("default_ref") or A.default_branch(r["repo"])))
        if r["status"] != "landed":
            continue
        default = default_of[r["repo"]]
        on = is_ancestor(r["repo"], r.get("landed_sha"), rev(r["repo"], default))  # spec H.1
        changed = git(r["repo"], "diff", "--name-only", r.get("pre_land_sha") or "", r.get("landed_sha") or "") or ""
        migrations = [f for f in changed.splitlines() if "migrations/" in f]
        review = r.get("review") or {}
        verdict = review.get("verdict") if isinstance(review, dict) else None
        landed.append({"run": r["id"], "repo": r["repo"], "landed_sha": r.get("landed_sha"),
                       "on_default": on, "reviewed": bool(r.get("reviewed")), "migrations": migrations,
                       "default_branch": default, "review_verdict": verdict,
                       "gate_tie": "tie" in str(verdict or "").lower()})
        by_repo[r["repo"]].append(landed[-1])
    push = []
    for repo, rows in by_repo.items():  # C8: /push only for a repo whose every landing has a review record
        bad = [x["run"] for x in rows if not (x["reviewed"] and x["on_default"])]
        if not rows:
            others = ", ".join(f"{r['id']} {r['status']}" for r in p["runs"] if r["repo"] == repo)
            reason = f"nothing landed ({others})"
        else:
            reason = f"no review record or not on the default branch: {', '.join(bad)}" if bad else None
        push.append({"repo": repo, "allowed": bool(rows) and not bad, "reason": reason,
                     "default_branch": default_of[repo]})
    return {"programme": {"id": p["id"], "label": p["label"]}, "landed": landed,
            "blocked": [{"run": r["id"], "reason": r.get("blocked_reason")} for r in p["runs"] if r["status"] == "blocked"],
            "waiting_on_blocked": [r["id"] for r in p["runs"] if r["status"] == "waiting" and stuck(p, r)],
            # a leftover sent to a run that never started after it was sent would vanish: list it too
            "leftovers": [x for x in p.get("leftovers", []) if x.get("to") == "closing" or not x.get("consumed")],
            "push": push, "paths": [], "closing": str(pdir / "closing.html")}


def maybe_close_out(pid, p, root):
    if open_close_out(p):
        return p
    if any(a["status"] in LIVE for a in p.get("attempts", {}).values()):
        return p
    if any(e["status"] != "decided" for e in p["events"]):
        return p
    if not all(r["status"] in ("landed", "blocked") or (r["status"] == "waiting" and stuck(p, r))
               for r in p["runs"]):
        return p
    if any(r["status"] == "landed" and r.get("cleanup") is None for r in p["runs"]):
        return p  # a landed run whose leases could not be released yet: cleanup retries first
    if any(r["status"] == "blocked" and not r.get("leases_released") for r in p["runs"]):
        return p  # a blocked run's leases go first, or they leak past the close-out
    pdir = P._paths(root, pid)[0]
    packet = str(pdir / "events" / "close-out.json")
    write_json(packet, close_out_packet(p, pdir))
    try:
        p = P.transact(pid, "loop-close-out", {"packet": packet}, root)
        log(f"{pid}: close-out raised")
    except P.Refused as e:
        log(f"{pid}: close-out: {e}")
    return p


def wave_note(p, n):
    """The bubble line. A blocked run is split into the ones that need a person and the knock-ons
    (blocked only because a gate before them failed), and the ones that need a person are named,
    so the bubble says what to act on rather than a bare count."""
    note = f"{p['label']}: {n['landed']}/{len(p['runs'])} landed"
    blocked = [r for r in p["runs"] if r["status"] == "blocked"]
    if not blocked:
        return note
    knock = [r for r in blocked if str(r.get("blocked_reason", "")).startswith("gate ")]
    needs = [r["id"] for r in blocked if r not in knock]
    if needs:
        note += f". Needs you: {', '.join(needs)}"
    if knock:
        note += f". {len(knock)} more {'waits' if len(knock) == 1 else 'wait'} on {'them' if len(needs) > 1 else 'it' if needs else 'failed gates'}"
    return note + ". Run /conductor status for the reasons"


BOARD_ROOT = Path.home() / ".claude" / "state" / "programmes"  # the only root the /wip board reads


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # a 3xx (e.g. a sign-in redirect) raises, so it counts as board down


def bubble_link(pid, root):
    """The programme's card on the /wip board; the programme file when the board is down or
    the programme lives under a root the board does not read."""
    if P.state_root(root).resolve() != BOARD_ROOT.resolve():
        return str(P._paths(root, pid)[0])
    board = urllib.parse.urldefrag(os.environ.get("CONDUCTOR_BOARD_URL") or "http://localhost:3999/wip")[0]
    try:
        urllib.request.build_opener(_NoRedirect).open(board, timeout=2).close()
        return f"{board}#programme/{urllib.parse.quote(pid, safe='')}"
    except Exception:  # any failure: the probe never blocks the tick
        return str(P._paths(root, pid)[0])


def announce(pid, p, root):
    """One Agent X link bubble per wave boundary (a run lands or blocks)."""
    blocked = sorted(r["id"] for r in p["runs"] if r["status"] == "blocked")
    n = {"landed": sum(r["status"] == "landed" for r in p["runs"]), "blocked": len(blocked)}
    seen = p.get("announced", {"landed": 0, "blocked": 0, "blocked_ids": []})
    if n == {k: seen.get(k) for k in n} and blocked == seen.get("blocked_ids"):
        return p  # the same runs as last time; a record with no ids (older) posts once
    tool = os.environ.get("CONDUCTOR_XAGENT") or str(Path.home() / ".claude" / "bin" / "xagent-ask")
    note = wave_note(p, n)
    try:
        rc = subprocess.run([tool, "--link", bubble_link(pid, root), "--note", note],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=60).returncode
    except (OSError, subprocess.SubprocessError) as e:
        rc = type(e).__name__
    if rc != 0:  # not announced: the next tick tries again
        log(f"{pid}: wave bubble not posted ({tool}: {rc})")
        return p
    return P.transact(pid, "loop-announce", {"announced": dict(n, blocked_ids=blocked)}, root)


def step(pid, root=None, now=None):
    p = P.open_programme(pid, root)
    if p["status"] != "running":
        return
    A.sweep(pid, root, now)
    discover_asks(pid, P.open_programme(pid, root), root)  # before settle: an ask written just before finish counts
    settle(pid, P.open_programme(pid, root), root)
    p = P.open_programme(pid, root)
    for r in p["runs"]:  # cleanup after the landed_sha write; a crash before it is redone here
        if r["status"] == "landed" and r.get("cleanup") is None:
            done = cleanup(pid, r, root)
            if done is not None:
                p = P.transact(pid, "loop-cleaned", {"run": r["id"], "cleanup": done}, root)
        live = any(x.get("run") == r["id"] and x["status"] in LIVE for x in p.get("attempts", {}).values())
        if r["status"] == "blocked" and not r.get("leases_released") and not live:
            if release_leases(r):  # blocked worktrees stay for inspection; only the leases go
                p = P.transact(pid, "loop-leases-released", {"run": r["id"]}, root)
        elif r.get("leases_abandoned"):  # ponytail: re-released every tick (idempotent, one file read)
            release_leases(r)
    p = land_next(pid, p, root)
    p = gates(pid, p, root, now)
    p = start_runs(pid, p, root)
    p = start_event(pid, p, root)
    p = maybe_close_out(pid, p, root)
    p = start_event(pid, p, root)  # the close-out raised just now starts in the same tick
    announce(pid, p, root)


def tick(root=None, now=None):
    """One tick. Returns False when another tick holds the loop lock."""
    reap()
    base = P.state_root(root)
    base.mkdir(parents=True, exist_ok=True)
    lock = base / ".loop.lock"
    if not take_lock(lock):
        return False
    try:
        for p in all_programmes(root):
            try:
                step(p["id"], root, now)
            except (P.Refused, OSError, subprocess.SubprocessError) as e:
                log(f"{p['id']}: tick stopped: {e}")
    finally:
        shutil.rmtree(lock, ignore_errors=True)
    return True


def report(p):
    """Session counts by kind and the counter-metric: runs blocked with no exception attempt."""
    kinds = {}
    for a in p.get("attempts", {}).values():
        kinds[a["kind"]] = kinds.get(a["kind"], 0) + 1
    tried = {a.get("run") for a in p.get("attempts", {}).values() if a["kind"] == "exception"}
    tried |= {r for g in p.get("gates", []) if g["status"] == "failed" for r in g["before"]}  # its listeners tried
    blocked_untried = [r["id"] for r in p["runs"] if r["status"] == "blocked" and r["id"] not in tried]
    return {"sessions": kinds, "blocked_without_exception_attempt": blocked_untried}


def main(argv):
    ap = argparse.ArgumentParser(prog="loop.py")
    ap.add_argument("--root")
    ap.add_argument("cmd", nargs="?", choices=["tick", "report"], default="tick")
    ap.add_argument("id", nargs="?")
    a = ap.parse_args(argv)
    if a.cmd == "report":
        if not a.id:
            ap.error("report needs a programme id")
        print(json.dumps(report(P.open_programme(a.id, a.root)), indent=2))
        return 0
    tick(a.root)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
