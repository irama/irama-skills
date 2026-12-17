#!/usr/bin/env python3
"""programme.py: the conductor's programme file (spec docs/specs/conductor.md, area D).

One programme lives at <root>/<programme-id>/programme.json, where <root> is
$CONDUCTOR_STATE_DIR, else --root, else ~/.claude/state/programmes. Every write
goes through transact(): flock on <dir>/.lock, replay any torn write, apply one
operation, bump `rev`, append the operation to events.ndjson, then write the
file temp-then-rename.

Write order is journal line first, file second. A crash between the two leaves
a line whose `rev` is above the file's `rev`; the next open replays it, so the
operation is never lost and never applied twice. A crash part-way through the
journal line leaves a torn last line: the next open truncates it (that write
never happened). A bad line anywhere else is refused.

Usage:
    programme.py init <id> --from <plan.json>
    programme.py validate (<id> | --file <programme.json>)
    programme.py show <id>
    programme.py set <id> <target> [<status>] [--field key=value ...]
        target: `programme`, a run id, a gate id, or `event:<n>`
    programme.py event <id> <kind> [--run <run-id>] [--detail <text>]
    programme.py decide <id> <event-id> <decision> [args]
        resume | retry-land | block <reason> | leftover <text> --to <run-id|closing>
        reorder [--depends-on run=a,b ...] [--land-order a,b,c] | abandon-leases <run-id>
        close-out-done   (close-out events only: the event is decided, the programme `done`)
        gate-answered events only: deliver <abs path> --note <line> | hold <run-id> <reason>
        (both leave the event running, so they combine) | proceed (decides it)
    programme.py release <id> <run-id> [--gate <gate-id>]   (drop every hold on the run, or only that
        gate's; a run held by gate-answered `hold`s starts once no hold is left)
    programme.py --selftest

Other conductor scripts (attempt.py, loop.py) import transact() and add their
own operations to OPS, so every writer shares one lock, one rev and one log.
Each journal line carries the resulting programme (`state`), so replay needs no
handler: any reader replays an op that only attempt.py or loop.py knows.

A programme id is one plain path segment: no separator, no `..`, no leading `.`.

Exit codes: 0 ok, 1 refused (invalid, bad transition), 2 bad usage,
3 the exception cap was reached and the run is now blocked.
"""

import argparse
import copy
import fcntl
import json
import os
import sys
import tempfile
import time
from pathlib import Path

EXCEPTION_KINDS = ("stall", "land-failed", "needs", "needs-judgement", "gate-expired")
EVENT_KINDS = EXCEPTION_KINDS + ("close-out", "gate-answered")
EXCEPTION_CAP = 2  # spec Thresholds: at most 2 per run per kind; the third blocks the run

# planned: made by `init`, dormant (the loop ignores it) until `/conductor <id>` activates it.
# solo: reserved for the thread that runs the one run in-thread; the loop never starts or lands it.
PROGRAMME_STATUS = {"planned": {"running", "solo", "stopped"},
                    "solo": {"done", "stopped"},
                    "running": {"paused", "done", "stopped"},
                    "paused": {"running", "stopped"},
                    "done": set(), "stopped": set()}
RUN_STATUS = {"waiting": {"running", "blocked"},
              "running": {"finished", "blocked", "waiting"},
              "finished": {"landing", "blocked"},
              "landing": {"landed", "finished", "blocked"},
              "blocked": {"waiting"},
              "landed": set()}
GATE_STATUS = {"waiting": {"delivering", "failed"},  # failed: an `after` run can never land
               "delivering": {"delivered", "waiting", "failed"},
               "delivered": {"answered", "delivering", "failed"},  # failed: the gate-expired cap
               "answered": set(), "failed": set()}
EVENT_STATUS = {"pending": {"running"}, "running": {"pending", "decided"}, "decided": set()}
RUN_FIELDS = {"run_dir", "branch", "landed_sha"}
DELIVERIES = "deliveries"  # <programme-dir>/deliveries/: what a gate-answered attempt builds and posts
POSTED = "posted.json"  # deliver-link's ledger in that folder: {abs path: {"note", "at"}}
GATE_FIELDS = {"brief"}


class Refused(Exception):
    """A write the programme rules forbid. Nothing is written."""


def state_root(override=None):
    return Path(override or os.environ.get("CONDUCTOR_STATE_DIR")
                or Path.home() / ".claude" / "state" / "programmes")


# ---------- validation ----------

def validate(p):
    """Return a list of problems; empty means valid."""
    errs = []
    runs = p.get("runs", [])
    ids = [r.get("id") for r in runs]
    known = set(ids)
    if len(known) != len(ids):
        errs.append("duplicate run id")
    for r in runs:
        if r.get("status") not in RUN_STATUS:
            errs.append(f"run {r.get('id')}: unknown status {r.get('status')!r}")
        if not (isinstance(r.get("repo"), str) and os.path.isabs(r["repo"])):  # the launchd loop has no cwd
            errs.append(f"run {r.get('id')}: repo must be an absolute path, got {r.get('repo')!r}")
        for d in r.get("depends_on", []):
            if d not in known:
                errs.append(f"run {r.get('id')}: depends_on unknown run {d!r}")
    # cycle: Kahn's algorithm over known edges
    deps = {r["id"]: {d for d in r.get("depends_on", []) if d in known} for r in runs if "id" in r}
    for g in p.get("gates", []):  # a gate is an edge too: each guarded run waits on each `after` run
        for b in g.get("before", []):
            if b in deps:
                deps[b] |= {x for x in g.get("after", []) if x in known}
    done, frontier = set(), [i for i, ds in deps.items() if not ds]
    while frontier:
        done.add(frontier.pop())
        frontier += [i for i, ds in deps.items() if i not in done and i not in frontier and ds <= done]
    if len(done) != len(deps):
        errs.append("depends_on or gate cycle among: " + ", ".join(sorted(set(deps) - done)))
    order = p.get("land_order", [])
    for i in order:
        if i not in known:
            errs.append(f"land_order: unknown run {i!r}")
    if sorted(order) != sorted(ids):
        errs.append("land_order must list every run exactly once")
    pos = {i: n for n, i in enumerate(order)}
    for r in runs:
        for d in r.get("depends_on", []):
            if r.get("id") in pos and d in pos and pos[d] > pos[r["id"]]:
                errs.append(f"land_order puts {r['id']} before its dependency {d}")
    gids = [g.get("id") for g in p.get("gates", [])]
    if len(set(gids)) != len(gids) or set(gids) & known:
        errs.append("gate ids must be unique and differ from run ids")
    for g in p.get("gates", []):
        if g.get("status") not in GATE_STATUS:
            errs.append(f"gate {g.get('id')}: unknown status {g.get('status')!r}")
        if g.get("status") != "failed" and not (isinstance(g.get("brief"), str) and os.path.isabs(g["brief"])):
            errs.append(f"gate {g.get('id')}: brief must be an absolute path, got {g.get('brief')!r}")
        elif g.get("status") != "failed" and not g["brief"].endswith(".html"):
            errs.append(f"gate {g.get('id')}: brief must be a built .html file, got {g.get('brief')!r}")
        for side in ("after", "before"):
            for i in g.get(side, []):
                if i not in known:
                    errs.append(f"gate {g.get('id')}: {side} names unknown run {i!r}")
    running = 0
    for e in p.get("events", []):
        if e.get("kind") not in EVENT_KINDS:
            errs.append(f"event {e.get('id')}: unknown kind {e.get('kind')!r}")
        if e.get("status") not in EVENT_STATUS:
            errs.append(f"event {e.get('id')}: unknown status {e.get('status')!r}")
        if e.get("run") is not None and e["run"] not in known:
            errs.append(f"event {e.get('id')}: unknown run {e['run']!r}")
        running += e.get("status") == "running"
    if running > 1:
        errs.append("more than one event is running")
    if p.get("status") not in PROGRAMME_STATUS:
        errs.append(f"programme: unknown status {p.get('status')!r}")
    return errs


def normalise(pid, plan, status="running"):
    """Fill the defaults of spec area D onto a plan from /to-conductor."""
    p = {"id": pid, "rev": 0, "label": plan.get("label", pid), "status": status,
         "runs": [], "gates": [], "events": [], "leftovers": [],
         "land_order": list(plan.get("land_order", []))}
    for r in plan.get("runs", []):
        p["runs"].append({
            "id": r["id"], "repo": r.get("repo"), "default_ref": r.get("default_ref"), "tickets": list(r.get("tickets", [])),
            "depends_on": list(r.get("depends_on", [])), "touches": list(r.get("touches", [])),
            "gate": r.get("gate"), "status": "waiting",
            "run_dir": None, "branch": None, "landed_sha": None,
            "attempts": {"run": [], "land": [], "exception": {k: 0 for k in EXCEPTION_KINDS}}})
    for g in plan.get("gates", []):
        p["gates"].append({"id": g["id"], "after": list(g.get("after", [])),
                           "before": list(g.get("before", [])), "brief": g.get("brief"),
                           "status": "waiting", "tries": 0})
    return p


# ---------- operations (pure: same programme + same args = same result, so replay is safe) ----------

def _run(p, rid):
    for r in p["runs"]:
        if r["id"] == rid:
            return r
    raise Refused(f"unknown run {rid!r}")


def _event(p, eid):
    for e in p["events"]:
        if e["id"] == int(eid):
            return e
    raise Refused(f"unknown event {eid!r}")


def _move(table, what, cur, new):
    if new not in table:
        raise Refused(f"{what}: unknown status {new!r}")
    if new != cur and new not in table[cur]:
        raise Refused(f"{what}: {cur} -> {new} is not allowed")


GATE_RUN_BLOCKED = "after run "  # loop.py's failed_reason when an `after` run blocked


def reopen_gates(p):
    """A gate that failed only because an `after` run blocked reopens once no `after` run is
    blocked, and the runs it blocked go back to waiting. Repeats, so a chain of gates reopens in
    one write. Called only when a person or a decision resets a blocked run, never every tick: a
    gate the loop would fail again at once must not flip on each pass."""
    changed, reopened = True, False
    while changed:
        changed = False
        for g in p.get("gates", []):
            if g["status"] != "failed" or not str(g.get("failed_reason", "")).startswith(GATE_RUN_BLOCKED):
                continue
            if any(_run(p, rid)["status"] == "blocked" for rid in g["after"]):
                continue
            g["status"], g["tries"] = "waiting", 0
            g.pop("failed_reason", None)
            for rid in g["before"]:
                r = _run(p, rid)
                if r["status"] == "blocked" and str(r.get("blocked_reason", "")).startswith(f"gate {g['id']} failed"):
                    r["status"] = "waiting"
                    r.pop("blocked_reason", None)
            changed = reopened = True
    if reopened:  # work is open again, so a close-out raised for the stuck programme no longer holds
        for e in p.get("events", []):
            if e["kind"] != "close-out" or e["status"] == "decided":
                continue
            if e["status"] == "running":  # its attempt may already be posting the closing brief
                raise Refused("a close-out is running; reset the run after it finishes, in a new programme")
            e.update(status="decided", decision="superseded", reason="a gate reopened before the close-out started")
    return p


def op_init(p, a):
    return a["programme"]


def op_activate(p, a):
    """planned -> running (loop) or solo (this thread), chosen and written in one transaction."""
    if p["status"] != "planned":
        raise Refused(f"programme {p['id']} is {p['status']}, not planned")
    solo = len(p["runs"]) == 1 and not p["gates"] and p["runs"][0]["status"] == "waiting"
    p["status"] = "solo" if solo else "running"
    return p


def op_set(p, a):
    target, status, fields = a["target"], a.get("status"), a.get("fields", {})
    if target == "programme":
        if fields:
            raise Refused("programme takes no fields")
        if status == "done":
            raise Refused("programme is set done only by the close-out-done decision")
        _move(PROGRAMME_STATUS, "programme", p["status"], status)
        p["status"] = status
        return p
    if target.startswith("event:"):
        e = _event(p, target[6:])
        _move(EVENT_STATUS, f"event {e['id']}", e["status"], status)
        if status == "decided":
            raise Refused("an event is decided only through `decide`")
        if status == "running" and e["status"] == "pending":
            if any(x["status"] == "running" for x in p["events"]):
                raise Refused("another event is already running")
            if e["kind"] == "gate-answered":  # no run to count against: the event counts its own tries
                e["tries"] = e.get("tries", 0) + 1
                if e["tries"] > EXCEPTION_CAP:  # unread answers must not release work: hold it for a person
                    why = f"gate {e.get('gate')} answered, but {EXCEPTION_CAP} attempts left it undecided"
                    for rid in _gate_of(p, e)["before"]:
                        if _run(p, rid)["status"] == "waiting":
                            _run(p, rid).setdefault("held", {})[e.get("gate")] = why
                    e.update(status="decided", decision="hold", reason=why)
                    p["_capped"] = True
                    return p
            if e["kind"] in EXCEPTION_KINDS and e.get("run"):
                r = _run(p, e["run"])
                counts = r["attempts"]["exception"]
                if counts.get(e["kind"], 0) >= EXCEPTION_CAP:
                    e.update(status="decided", decision="block", reason=f"{e['kind']} cap reached")
                    r["status"], r["blocked_reason"] = "blocked", f"{e['kind']} cap reached"
                    p["_capped"] = True
                    return p
                counts[e["kind"]] = counts.get(e["kind"], 0) + 1
        if "attempt" in fields:
            e["attempt"] = fields.pop("attempt")
        if fields:
            raise Refused(f"event fields not settable: {sorted(fields)}")
        e["status"] = status
        return p
    gate = next((g for g in p["gates"] if g["id"] == target), None)
    if gate is not None:
        if status:
            _move(GATE_STATUS, f"gate {target}", gate["status"], status)
            if status == "delivering" and gate["status"] != "delivering":
                gate["tries"] += 1
            gate["status"] = status
        bad = set(fields) - GATE_FIELDS
        if bad:
            raise Refused(f"gate fields not settable: {sorted(bad)}")
        gate.update(fields)
        return p
    r = _run(p, target)
    if status:
        _move(RUN_STATUS, f"run {target}", r["status"], status)
        was, r["status"] = r["status"], status
        if was == "blocked" and status == "waiting":
            r.pop("blocked_reason", None)
            reopen_gates(p)
    bad = set(fields) - RUN_FIELDS
    if bad:
        raise Refused(f"run fields not settable: {sorted(bad)}")
    r.update(fields)
    return p


def op_event(p, a):
    kind, rid = a["kind"], a.get("run")
    if kind not in EVENT_KINDS:
        raise Refused(f"unknown event kind {kind!r}")
    if rid is not None:
        _run(p, rid)
    eid = max([e["id"] for e in p["events"]], default=0) + 1
    p["events"].append({"id": eid, "rev": p["rev"] + 1, "kind": kind, "run": rid,
                        "status": "pending", "attempt": None, "detail": a.get("detail")})
    return p


def _gate_of(p, e):
    g = next((x for x in p.get("gates", []) if x["id"] == e.get("gate")), None)
    if g is None:
        raise Refused(f"event {e['id']} names unknown gate {e.get('gate')!r}")
    return g


def allowed_decisions(p, e):
    """The decisions valid for this event kind and its run's current state (spec G)."""
    if e["kind"] == "close-out":
        return ["close-out-done"]
    if e["kind"] == "gate-answered":
        return ["proceed", "deliver", "hold"]
    r = next((x for x in p["runs"] if x["id"] == e.get("run")), None)
    if r is None:
        return ["leftover", "reorder", "abandon-leases"]
    st = r["status"]
    if st == "landed":  # landed code must reach close-out: only a leftover can be recorded against it
        return ["leftover"]
    out = []
    if e["kind"] in ("stall", "needs") and st in ("running", "blocked", "waiting"):
        out.append("resume")
    if e["kind"] == "land-failed" and st in ("landing", "finished", "blocked"):
        out.append("retry-land")
    return out + ["block", "leftover", "reorder", "abandon-leases"]


def op_decide(p, a):
    e = _event(p, a["event"])
    if e["status"] != "running":
        raise Refused(f"event {e['id']} is {e['status']}; only a running event is decided")
    d = a["decision"]
    if d not in allowed_decisions(p, e):
        raise Refused(f"{d!r} is not offered for event {e['id']} ({e['kind']}); "
                      f"allowed: {', '.join(allowed_decisions(p, e))}")
    need_run = d in ("resume", "retry-land", "block")
    r = _run(p, e["run"]) if need_run and e.get("run") else None
    if need_run and r is None:
        raise Refused(f"{d} needs an event with a run")
    if d != "close-out-done" and e["kind"] == "close-out":
        raise Refused("a close-out event takes only close-out-done")
    if d == "deliver":  # recorded, the event stays running: deliver and hold combine, proceed ends it
        if not (isinstance(a.get("path"), str) and os.path.isabs(a["path"]) and a.get("note")):
            raise Refused("deliver needs an absolute path and --note")
        if a["path"] not in [x["path"] for x in e.get("deliveries", [])]:
            e.setdefault("deliveries", []).append({"path": a["path"], "note": a["note"]})
        return p
    if d == "hold":
        t = _run(p, a.get("target"))
        if t["status"] != "waiting":
            raise Refused(f"hold: run {t['id']} is {t['status']}, not waiting")
        if not a.get("reason"):
            raise Refused("hold needs a reason")
        t.setdefault("held", {})[e.get("gate")] = a["reason"]  # one hold per gate: a release of one leaves the rest
        return p
    if d == "resume":
        if r["status"] not in ("running", "blocked", "waiting"):
            raise Refused(f"resume: run {r['id']} is {r['status']}")
        was, r["status"] = r["status"], "waiting"  # run_dir kept, so the loop's start step takes the resume path
        if was == "blocked":
            r.pop("blocked_reason", None)
            reopen_gates(p)
    elif d == "retry-land":
        if r["status"] not in ("landing", "finished", "blocked"):
            raise Refused(f"retry-land: run {r['id']} is {r['status']}")
        was, r["status"] = r["status"], "finished"
        if was == "blocked":
            r.pop("blocked_reason", None)
            reopen_gates(p)
    elif d == "block":
        _move(RUN_STATUS, f"run {r['id']}", r["status"], "blocked")
        r["status"], r["blocked_reason"] = "blocked", a.get("reason") or "blocked by decision"
    elif d == "leftover":
        to = a.get("to")
        if to != "closing":
            _run(p, to)
        if not a.get("text"):
            raise Refused("leftover needs text")
        row = {"text": a["text"], "to": to, "event": e["id"]}
        if row not in p["leftovers"]:  # a retried attempt re-reads the same packet
            p["leftovers"].append(row)
        r_ev = _run(p, e["run"]) if e.get("run") and any(x["id"] == e["run"] for x in p["runs"]) else None
        if e["kind"] in ("stall", "needs") and r_ev is not None and r_ev["status"] == "running":
            # A run still `running` has no live attempt by the time its event is decided. A leftover
            # alone would close the event and leave the run running with nothing to resume or block
            # it, so the programme stalls unseen. Keep the event open: the attempt must still choose
            # resume, block, reorder or abandon-leases, or exit and count towards the cap.
            return p
    elif d == "reorder":
        for rid, ds in a.get("depends_on", {}).items():
            _run(p, rid)["depends_on"] = ds
        if a.get("land_order") is not None:
            p["land_order"] = a["land_order"]
    elif d == "abandon-leases":
        t = _run(p, a.get("target"))
        t["leases_abandoned"] = True  # area C acts on this flag
        if t["status"] == "running":  # a dead run would stay running forever: block it, so close-out fires
            _move(RUN_STATUS, f"run {t['id']}", t["status"], "blocked")
            t["status"], t["blocked_reason"] = "blocked", "abandoned, leases released"
    elif d == "proceed":
        pass  # the gate's runs start as today, except any run a `hold` on this event kept back
    elif d == "close-out-done":
        if e["kind"] != "close-out":
            raise Refused(f"close-out-done: event {e['id']} is {e['kind']}, not close-out")
        _move(PROGRAMME_STATUS, "programme", p["status"], "done")  # spec H.2: close-out sets `done`
        p["status"] = "done"
    else:
        raise Refused(f"unknown decision {d!r}")
    e.update(status="decided", decision=d)
    return p


def op_release(p, a):
    """Release every hold on the run, or only the named gate's. The run starts once none is left."""
    r = _run(p, a["run"])
    held, gate = r.get("held") or {}, a.get("gate")
    if gate is not None and gate not in held:
        raise Refused(f"run {r['id']} has no hold from gate {gate}")
    if not held:
        raise Refused(f"run {r['id']} is not held")
    for g in [gate] if gate is not None else list(held):
        del held[g]
    if not held:
        r.pop("held")
    return p


OPS = {"init": op_init, "activate": op_activate, "set": op_set, "event": op_event, "decide": op_decide,
       "release": op_release}


# ---------- storage ----------

def _paths(root, pid):
    """Every entry point (open_programme, transact) routes through here, so this is the one id check."""
    base = state_root(root)
    if (not isinstance(pid, str) or not pid or pid.startswith(".") or ".." in pid
            or "/" in pid or "\\" in pid or os.sep in pid or "\0" in pid or Path(pid).is_absolute()):
        raise Refused(f"bad programme id {pid!r}")
    d = base / pid
    if d.resolve().parent != base.resolve():
        raise Refused(f"programme id {pid!r} resolves outside {base}")
    return d, d / "programme.json", d / "events.ndjson"


def _write_json(path, obj):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def _load(f, log):
    """Read the file and replay any journal line above its rev. Returns (programme, replayed)."""
    p = json.loads(f.read_text()) if f.exists() else {"rev": 0}
    replayed = 0
    if not log.exists():
        return p, 0
    raw = log.read_bytes()
    lines = raw.split(b"\n")
    if lines[-1]:  # no trailing newline: the last write may have been cut off
        try:
            tail = json.loads(lines[-1])
            whole = isinstance(tail, dict) and "rev" in tail and "state" in tail
        except ValueError:
            whole = False
        # Repair in place under the caller's lock; never rewrite the durable prefix.
        with open(log, "r+b") as h:
            if whole:  # only the newline is missing: keep the line and replay it below
                h.seek(0, os.SEEK_END)
                h.write(b"\n")
            else:  # torn: that write never happened
                h.truncate(len(raw) - len(lines[-1]))
                lines.pop()
            h.flush()
            os.fsync(h.fileno())
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            raise Refused(f"events.ndjson line {n} is not valid JSON (not the last line, so not torn)")
        if entry["rev"] <= p["rev"]:
            continue
        if entry["rev"] != p["rev"] + 1:
            raise Refused(f"events.ndjson skips from rev {p['rev']} to {entry['rev']}")
        p = copy.deepcopy(entry["state"])  # no handler needed: any reader replays any op
        replayed += 1
    return p, replayed


class _Locked:
    def __init__(self, d):
        self.d = d

    def __enter__(self):
        self.d.mkdir(parents=True, exist_ok=True)
        self.h = open(self.d / ".lock", "a")
        fcntl.flock(self.h.fileno(), fcntl.LOCK_EX)  # ponytail: blocking flock; writes are milliseconds
        return self

    def __exit__(self, *exc):
        self.h.close()


def open_programme(pid, root=None):
    """Read under the lock; a torn write found here is replayed and written back."""
    d, f, log = _paths(root, pid)
    if not f.exists() and not log.exists():
        raise Refused(f"no programme {pid!r} under {state_root(root)}")
    with _Locked(d):
        p, replayed = _load(f, log)
        if p.get("rev", 0) == 0:  # only a torn first init line was on disk
            raise Refused(f"no programme {pid!r} under {state_root(root)}")
        if replayed:
            _write_json(f, p)
        return p


def transact(pid, op, args, root=None, _crash_after_log=False):
    """Apply one operation. Returns the new programme. Raises Refused and writes nothing
    if the operation or the resulting file is invalid."""
    d, f, log = _paths(root, pid)
    with _Locked(d):
        p, _ = _load(f, log)
        if op == "init" and p["rev"] != 0:
            raise Refused(f"programme {pid!r} already exists")
        if op != "init" and p["rev"] == 0:
            raise Refused(f"no programme {pid!r}")
        new = OPS[op](copy.deepcopy(p), copy.deepcopy(args))
        capped = new.pop("_capped", False)
        errs = validate(new)
        if errs:
            raise Refused("; ".join(errs))
        new["rev"] = p["rev"] + 1
        with open(log, "a") as h:
            # ponytail: full state per line, so the log grows rev x file size; compact old lines if it matters
            h.write(json.dumps({"rev": new["rev"], "op": op, "args": args, "ts": int(time.time()),
                                "state": new}) + "\n")
            h.flush()
            os.fsync(h.fileno())
        if _crash_after_log:
            return new
        _write_json(f, new)
        if capped:
            new["_capped"] = True
        return new


# ---------- show ----------

def render(p):
    out = [f"{p['id']}  rev {p['rev']}  [{p['status']}]  {p['label']}", ""]
    rows = [("RUN", "STATUS", "DEPENDS ON", "BRANCH / LANDED", "EXCEPTIONS")]
    for i in p["land_order"]:
        r = next(x for x in p["runs"] if x["id"] == i)
        exc = ", ".join(f"{k} {v}" for k, v in r["attempts"]["exception"].items() if v) or "-"
        where = (r["landed_sha"] or "")[:10] or r["branch"] or "-"
        rows.append((r["id"], r["status"], ", ".join(r["depends_on"]) or "-", where, exc))
    w = [max(len(row[c]) for row in rows) for c in range(5)]
    out += ["  ".join(cell.ljust(w[c]) for c, cell in enumerate(row)).rstrip() for row in rows]
    for r in p["runs"]:
        if r.get("blocked_reason") and r["status"] == "blocked":
            out.append(f"  {r['id']} blocked: {r['blocked_reason']}")
        for gid, why in (r.get("held") or {}).items():
            out.append(f"  {r['id']} held by gate {gid}: {why}"
                       f" (release: programme.py release {p['id']} {r['id']} --gate {gid})")
    if p["gates"]:
        out += ["", "GATES"]
        out += [f"  {g['id']}: {g['status']} (tries {g['tries']}), after {', '.join(g['after']) or '-'},"
                f" before {', '.join(g['before']) or '-'}" for g in p["gates"]]
    open_events = [e for e in p["events"] if e["status"] != "decided"]
    out += ["", f"EVENTS  {len(open_events)} open, {len(p['events']) - len(open_events)} decided"]
    out += [f"  #{e['id']} {e['kind']} {e.get('run') or ''} [{e['status']}]" for e in open_events]
    if p.get("leftovers"):
        out += ["", "LEFTOVERS"] + [f"  -> {x['to']}: {x['text']}" for x in p["leftovers"]]
    return "\n".join(out)


# ---------- CLI ----------

def _fields(pairs):
    out = {}
    for kv in pairs or []:
        k, sep, v = kv.partition("=")
        if not sep:
            raise SystemExit(f"--field wants key=value, got {kv!r}")
        out[k] = None if v in ("", "null") else v
    return out


def main(argv):
    ap = argparse.ArgumentParser(prog="programme.py")
    ap.add_argument("--root", help="state root (default $CONDUCTOR_STATE_DIR or ~/.claude/state/programmes)")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("init"); s.add_argument("id"); s.add_argument("--from", dest="plan", required=True)
    s = sub.add_parser("validate"); s.add_argument("id", nargs="?"); s.add_argument("--file")
    s = sub.add_parser("show"); s.add_argument("id")
    s = sub.add_parser("set"); s.add_argument("id"); s.add_argument("target")
    s.add_argument("status", nargs="?"); s.add_argument("--field", action="append")
    s = sub.add_parser("event"); s.add_argument("id"); s.add_argument("kind")
    s.add_argument("--run"); s.add_argument("--detail")
    s = sub.add_parser("decide"); s.add_argument("id"); s.add_argument("event"); s.add_argument("decision")
    s.add_argument("arg", nargs="?"); s.add_argument("arg2", nargs="?"); s.add_argument("--to")
    s.add_argument("--note")
    s.add_argument("--depends-on", action="append"); s.add_argument("--land-order")
    s = sub.add_parser("release"); s.add_argument("id"); s.add_argument("run"); s.add_argument("--gate")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if not a.cmd:
        ap.print_usage()
        return 2
    try:
        if a.cmd == "init":
            plan = json.loads(Path(a.plan).read_text())
            p = transact(a.id, "init", {"programme": normalise(a.id, plan, "planned")}, a.root)
            print(f"created {a.id} rev {p['rev']}")
        elif a.cmd == "validate":
            p = json.loads(Path(a.file).read_text()) if a.file else open_programme(a.id, a.root)
            errs = validate(p)
            print("\n".join(errs) if errs else "valid")
            return 1 if errs else 0
        elif a.cmd == "show":
            print(render(open_programme(a.id, a.root)))
        elif a.cmd == "set":
            if a.status is None and not a.field:
                raise SystemExit("set needs a status or --field")
            p = transact(a.id, "set", {"target": a.target, "status": a.status,
                                       "fields": _fields(a.field)}, a.root)
            if p.pop("_capped", False):
                print(f"exception cap reached: run blocked, rev {p['rev']}")
                return 3
            print(f"rev {p['rev']}")
        elif a.cmd == "event":
            p = transact(a.id, "event", {"kind": a.kind, "run": a.run, "detail": a.detail}, a.root)
            print(f"event {p['events'][-1]['id']} rev {p['rev']}")
        elif a.cmd == "decide":
            args = {"event": int(a.event), "decision": a.decision}
            if a.decision == "block":
                args["reason"] = a.arg
            elif a.decision == "leftover":
                args.update(text=a.arg, to=a.to)
            elif a.decision == "abandon-leases":
                args["target"] = a.arg
            elif a.decision == "hold":
                args.update(target=a.arg, reason=a.arg2)
            elif a.decision == "deliver":  # only a path deliver-link has posted counts as delivered
                path = os.path.abspath(a.arg or "")
                posted = _paths(a.root, a.id)[0] / DELIVERIES / POSTED
                if path not in (json.loads(posted.read_text()) if posted.exists() else {}):
                    raise Refused(f"deliver: {path} was not posted; run deliver-link on it first")
                args.update(path=path, note=a.note)
            elif a.decision == "reorder":
                deps = {}
                for spec in a.depends_on or []:
                    rid, _, ds = spec.partition("=")
                    deps[rid] = [x for x in ds.split(",") if x]
                args["depends_on"] = deps
                args["land_order"] = a.land_order.split(",") if a.land_order else None
            p = transact(a.id, "decide", args, a.root)
            print(f"decided {a.event}: {a.decision}, rev {p['rev']}")
        elif a.cmd == "release":
            p = transact(a.id, "release", {"run": a.run, "gate": a.gate}, a.root)
            left = ", ".join(_run(p, a.run).get("held") or {})
            print(f"released {a.run}" + (f", still held by gate {left}" if left else "") + f", rev {p['rev']}")
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    return 0


# ---------- selftest ----------

def selftest():
    import subprocess
    import threading

    tmp = tempfile.mkdtemp(prefix="programme-selftest-")
    os.environ["CONDUCTOR_STATE_DIR"] = tmp  # never the real state dir
    me = os.path.abspath(__file__)
    plan = {"label": "fixture", "land_order": ["a", "b", "c"],
            "runs": [{"id": "a", "repo": "/r"}, {"id": "b", "repo": "/r", "depends_on": ["a"]},
                     {"id": "c", "repo": "/r"}],
            "gates": [{"id": "g", "after": ["a"], "before": ["b"], "brief": "/r/g.html"}]}

    def refused(fn):
        try:
            fn()
        except Refused:
            return True
        return False

    def fresh(pid):
        return transact(pid, "init", {"programme": normalise(pid, plan)})

    def start(pid, eid):  # an event is decided only while running
        return transact(pid, "set", {"target": f"event:{eid}", "status": "running"})

    # (a) each validate rejection
    base = normalise("v", plan)
    assert validate(base) == [], validate(base)
    bad = copy.deepcopy(base); bad["runs"][0]["depends_on"] = ["b"]
    assert any("cycle" in e for e in validate(bad)), "cycle"
    bad = copy.deepcopy(base); bad["runs"][2]["depends_on"] = ["zz"]
    assert any("unknown run 'zz'" in e for e in validate(bad)), "unknown dep"
    bad = copy.deepcopy(base); bad["land_order"] = ["a", "b", "zz"]
    assert any("land_order: unknown" in e for e in validate(bad)), "unknown land_order id"
    bad = copy.deepcopy(base); bad["land_order"] = ["b", "a", "c"]
    assert any("before its dependency" in e for e in validate(bad)), "land_order breaks depends_on"
    bad = copy.deepcopy(base); bad["gates"][0]["before"] = ["nope"]
    assert any("gate g: before names unknown run" in e for e in validate(bad)), "gate unknown run"
    bad = copy.deepcopy(base); bad["gates"][0]["after"] = ["nope"]
    assert any("gate g: after names unknown run" in e for e in validate(bad)), "gate after unknown"
    bad = copy.deepcopy(base); bad["runs"][0]["depends_on"] = ["c"]; bad["gates"][0]["before"] = ["c"]
    bad["land_order"] = ["c", "a", "b"]
    assert any("cycle" in e for e in validate(bad)), "cycle through a gate edge"
    for brief in (None, "", "rel/g.html"):
        bad = copy.deepcopy(base); bad["gates"][0]["brief"] = brief
        assert any("brief must be an absolute path" in e for e in validate(bad)), f"gate brief {brief!r}"
    # init refuses an invalid plan and writes nothing
    badplan = dict(plan, land_order=["b", "a", "c"])
    assert refused(lambda: transact("bad", "init", {"programme": normalise("bad", badplan)}))
    assert not (Path(tmp) / "bad" / "programme.json").exists()

    # (b) transitions and rev
    p = fresh("t")
    assert p["rev"] == 1 and p["runs"][0]["attempts"]["exception"] == {k: 0 for k in EXCEPTION_KINDS}
    assert refused(lambda: transact("t", "init", {"programme": normalise("t", plan)})), "double init"
    assert refused(lambda: transact("t", "set", {"target": "a", "status": "landed"})), "waiting->landed"
    p = transact("t", "set", {"target": "a", "status": "running", "fields": {"run_dir": "/x", "branch": "driver/x"}})
    assert p["rev"] == 2 and p["runs"][0]["run_dir"] == "/x"
    assert refused(lambda: transact("t", "set", {"target": "a", "fields": {"repo": "/evil"}})), "repo not settable"
    p = transact("t", "set", {"target": "g", "status": "delivering"})
    assert p["gates"][0]["tries"] == 1
    lines = (Path(tmp) / "t" / "events.ndjson").read_text().splitlines()
    assert [json.loads(x)["rev"] for x in lines] == [1, 2, 3], "one journal line per rev"

    # (c) events: pending -> running -> decided, one running per programme
    p = transact("t", "event", {"kind": "stall", "run": "a"})
    assert p["events"][-1] == {"id": 1, "rev": 4, "kind": "stall", "run": "a", "status": "pending",
                               "attempt": None, "detail": None}
    transact("t", "event", {"kind": "needs", "run": "c"})
    assert refused(lambda: transact("t", "event", {"kind": "red-ish", "run": "a"})), "unknown kind"
    assert refused(lambda: transact("t", "set", {"target": "event:1", "status": "decided"})), "pending->decided"
    p = transact("t", "set", {"target": "event:1", "status": "running", "fields": {"attempt": "at-1"}})
    assert p["events"][0]["attempt"] == "at-1" and p["runs"][0]["attempts"]["exception"]["stall"] == 1
    assert refused(lambda: transact("t", "set", {"target": "event:2", "status": "running"})), "two running"

    # (d) every decision kind
    p = transact("t", "decide", {"event": 1, "decision": "resume"})
    assert p["runs"][0]["status"] == "waiting" and p["runs"][0]["run_dir"] == "/x"
    assert p["events"][0]["status"] == "decided"
    assert refused(lambda: transact("t", "decide", {"event": 1, "decision": "resume"})), "decided twice"
    start("t", 2)
    p = transact("t", "decide", {"event": 2, "decision": "block", "reason": "needs a key"})
    assert p["runs"][2]["status"] == "blocked" and p["runs"][2]["blocked_reason"] == "needs a key"
    for st in ("running", "finished", "landing"):
        transact("t", "set", {"target": "a", "status": st})
    transact("t", "event", {"kind": "land-failed", "run": "a"})
    assert refused(lambda: transact("t", "decide", {"event": 3, "decision": "retry-land"})), "pending decided"
    start("t", 3)
    p = transact("t", "decide", {"event": 3, "decision": "retry-land"})
    assert p["runs"][0]["status"] == "finished"
    transact("t", "event", {"kind": "needs-judgement", "run": "b"})
    start("t", 4)
    p = transact("t", "decide", {"event": 4, "decision": "leftover", "text": "tidy X", "to": "c"})
    assert p["leftovers"] == [{"text": "tidy X", "to": "c", "event": 4}]
    transact("t", "event", {"kind": "needs-judgement", "run": "b"})
    start("t", 5)
    assert refused(lambda: transact("t", "decide", {"event": 5, "decision": "leftover", "text": "y", "to": "zz"}))
    p = transact("t", "decide", {"event": 5, "decision": "leftover", "text": "note", "to": "closing"})
    transact("t", "event", {"kind": "needs", "run": "b"})
    start("t", 6)
    assert refused(lambda: transact("t", "decide", {"event": 6, "decision": "reorder",
                                                    "depends_on": {"a": ["b"]}})), "reorder into a cycle"
    p = transact("t", "decide", {"event": 6, "decision": "reorder", "depends_on": {"c": ["a"]},
                                 "land_order": ["a", "c", "b"]})
    assert p["land_order"] == ["a", "c", "b"] and p["runs"][2]["depends_on"] == ["a"]
    transact("t", "event", {"kind": "needs", "run": "b"})
    start("t", 7)
    p = transact("t", "decide", {"event": 7, "decision": "abandon-leases", "target": "b"})
    assert p["runs"][1]["leases_abandoned"] is True
    transact("t", "event", {"kind": "stall", "run": "b"})
    start("t", 8)
    assert refused(lambda: transact("t", "decide", {"event": 8, "decision": "launch"})), "unknown decision"

    # (d1) a leftover on a run still `running` records the note but keeps the event open,
    # so the run cannot be stranded; a terminal decision then closes it
    fresh("strand")
    transact("strand", "set", {"target": "a", "status": "running"})
    transact("strand", "event", {"kind": "needs", "run": "a"})
    start("strand", 1)
    p = transact("strand", "decide", {"event": 1, "decision": "leftover", "text": "n", "to": "closing"})
    assert p["events"][0]["status"] == "running" and len(p["leftovers"]) == 1, p["events"]
    p = transact("strand", "decide", {"event": 1, "decision": "leftover", "text": "n", "to": "closing"})
    assert len(p["leftovers"]) == 1, "a retried leftover is recorded once"
    p = transact("strand", "decide", {"event": 1, "decision": "resume"})
    assert p["events"][0]["status"] == "decided" and p["runs"][0]["status"] == "waiting"
    # a needs-judgement event has no resume: its leftover still closes it, and the sibling needs event resumes
    transact("strand", "set", {"target": "a", "status": "running"})
    transact("strand", "event", {"kind": "needs-judgement", "run": "a"})
    start("strand", 2)
    p = transact("strand", "decide", {"event": 2, "decision": "leftover", "text": "j", "to": "closing"})
    assert p["events"][1]["status"] == "decided", p["events"]

    # (d2) decisions follow the event kind and run state; a landed run takes only a leftover
    fresh("land1")
    for st in ("running", "finished", "landing", "landed"):
        transact("land1", "set", {"target": "a", "status": st})
    transact("land1", "event", {"kind": "needs-judgement", "run": "a"})
    start("land1", 1)
    p = open_programme("land1")
    assert allowed_decisions(p, p["events"][0]) == ["leftover"]
    for d in ("block", "resume", "retry-land", "reorder", "abandon-leases"):
        assert refused(lambda: transact("land1", "decide", {"event": 1, "decision": d, "target": "a"})), d
    p = transact("land1", "decide", {"event": 1, "decision": "leftover", "text": "n", "to": "closing"})
    assert p["runs"][0]["status"] == "landed" and p["events"][0]["status"] == "decided"
    ev = {"kind": "stall", "run": "b"}
    p = open_programme("land1")
    assert "resume" in allowed_decisions(p, ev) and "retry-land" not in allowed_decisions(p, ev)
    assert "resume" not in allowed_decisions(p, {"kind": "land-failed", "run": "b"})
    assert allowed_decisions(p, {"kind": "close-out"}) == ["close-out-done"]

    # (e) exception cap for every kind: the third attempt blocks the run
    for n, kind in enumerate(EXCEPTION_KINDS):
        pid = f"cap{n}"
        fresh(pid)
        for i in (1, 2):
            transact(pid, "event", {"kind": kind, "run": "c"})
            start(pid, i)
            transact(pid, "decide", {"event": i, "decision": "leftover", "text": "x", "to": "closing"})
        transact(pid, "event", {"kind": kind, "run": "c"})
        r = subprocess.run([sys.executable, me, "set", pid, "event:3", "running"], capture_output=True, text=True)
        assert r.returncode == 3, (kind, r.stdout, r.stderr)
        p = open_programme(pid)
        assert p["runs"][2]["status"] == "blocked" and p["runs"][2]["attempts"]["exception"][kind] == 2
        assert p["events"][2]["status"] == "decided"

    # (f) torn write: the journal line lands, the file write does not; the next open replays it
    fresh("torn")
    transact("torn", "set", {"target": "a", "status": "running"}, _crash_after_log=True)
    f = Path(tmp) / "torn" / "programme.json"
    assert json.loads(f.read_text())["rev"] == 1, "file not yet written"
    p = open_programme("torn")
    assert p["rev"] == 2 and p["runs"][0]["status"] == "running", "replayed on open"
    assert json.loads(f.read_text())["rev"] == 2, "replay written back"
    p = transact("torn", "set", {"target": "c", "status": "running"})
    assert p["rev"] == 3 and len((Path(tmp) / "torn" / "events.ndjson").read_text().splitlines()) == 3

    # (g) concurrent `set` from separate processes: one rev each, none lost
    fresh("race")
    targets = ["a", "c", "g"] * 3
    sts = {"a": ["running", "finished", "landing"], "c": ["running", "finished", "landing"],
           "g": ["delivering", "delivered", "answered"]}

    def go(t, status):
        subprocess.run([sys.executable, me, "set", "race", t, status], check=True, capture_output=True)

    for step in range(3):  # each step: three processes at once, one per target
        ths = [threading.Thread(target=go, args=(t, sts[t][step])) for t in ("a", "c", "g")]
        [t.start() for t in ths]
        [t.join() for t in ths]
    p = open_programme("race")
    assert p["rev"] == 1 + len(targets), p["rev"]
    assert [p["runs"][0]["status"], p["runs"][2]["status"], p["gates"][0]["status"]] == ["landing", "landing", "answered"]
    revs = [json.loads(x)["rev"] for x in (Path(tmp) / "race" / "events.ndjson").read_text().splitlines()]
    assert revs == list(range(1, 11)), revs

    # (h) the CLI end to end, including show
    planfile = Path(tmp) / "plan.json"
    planfile.write_text(json.dumps(plan))
    r = subprocess.run([sys.executable, me, "init", "cli", "--from", str(planfile)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    r = subprocess.run([sys.executable, me, "set", "cli", "a", "landed"], capture_output=True, text=True)
    assert r.returncode == 1 and "not allowed" in r.stderr
    r = subprocess.run([sys.executable, me, "show", "cli"], capture_output=True, text=True)
    assert r.returncode == 0 and "RUN" in r.stdout and "rev 1" in r.stdout, r.stdout
    assert len(r.stdout.splitlines()) < 40
    r = subprocess.run([sys.executable, me, "validate", "cli"], capture_output=True, text=True)
    assert r.stdout.strip() == "valid"
    assert state_root(None) == Path(tmp)

    # (i) close-out: running -> decided through close-out-done, which sets the programme done
    fresh("co")
    transact("co", "event", {"kind": "stall", "run": "a"})
    start("co", 1)
    assert refused(lambda: transact("co", "decide", {"event": 1, "decision": "close-out-done"})), "not close-out"
    transact("co", "decide", {"event": 1, "decision": "resume"})
    transact("co", "event", {"kind": "close-out"})
    assert refused(lambda: transact("co", "set", {"target": "programme", "status": "done"})), "set done"
    start("co", 2)
    assert refused(lambda: transact("co", "decide", {"event": 2, "decision": "block"})), "close-out takes only done"
    r = subprocess.run([sys.executable, me, "decide", "co", "2", "close-out-done"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    p = open_programme("co")
    assert p["events"][1]["status"] == "decided" and p["status"] == "done"

    # (j) torn LAST journal line is truncated; a bad line in the middle is refused
    fresh("tl")
    transact("tl", "set", {"target": "a", "status": "running"})
    log = Path(tmp) / "tl" / "events.ndjson"
    with open(log, "a") as h:
        h.write('{"rev": 3, "op": "se')
    p = open_programme("tl")
    assert p["rev"] == 2 and p["runs"][0]["status"] == "running"
    p = transact("tl", "set", {"target": "c", "status": "running"})
    assert p["rev"] == 3 and [json.loads(x)["rev"] for x in log.read_text().splitlines()] == [1, 2, 3]
    good = log.read_text().splitlines()
    log.write_text("\n".join([good[0], "{garbage", *good[1:]]) + "\n")
    assert refused(lambda: open_programme("tl")), "middle corruption fails loudly"

    # (m) repair never rewrites the durable prefix; a whole last line missing its newline replays
    fresh("rp")
    transact("rp", "set", {"target": "a", "status": "running"})
    log = Path(tmp) / "rp" / "events.ndjson"
    prefix = log.read_bytes()
    with open(log, "ab") as h:
        h.write(b'{"rev": 3, "op": "se')
    real_open = open

    def no_rewrite(path, mode="r", *a, **k):  # a truncating open would lose the prefix on a crash
        assert not (str(path) == str(log) and "w" in mode), f"journal opened with {mode!r}"
        return real_open(path, mode, *a, **k)

    globals()["open"] = no_rewrite
    try:
        p = open_programme("rp")
    finally:
        del globals()["open"]
    assert p["rev"] == 2 and log.read_bytes() == prefix, "torn tail cut, prefix kept"
    transact("rp", "set", {"target": "c", "status": "running"}, _crash_after_log=True)
    log.write_bytes(log.read_bytes().rstrip(b"\n"))  # crash after the line, before its newline
    globals()["open"] = no_rewrite
    try:
        p = open_programme("rp")
    finally:
        del globals()["open"]
    assert p["rev"] == 3 and p["runs"][2]["status"] == "running", "whole tail line replayed"
    assert [json.loads(x)["rev"] for x in log.read_text().splitlines()] == [1, 2, 3]
    assert log.read_bytes().endswith(b"\n")

    # (j2) a gate failed by a blocked `after` run reopens, with its chain, when that run is reset
    gplan = {"label": "g", "runs": [{"id": x, "repo": "/r", "tickets": ["t.md"], "depends_on": d}
                                    for x, d in (("r1", []), ("r2", ["r1"]), ("r3", ["r2"]))],
             "gates": [{"id": "g1", "after": ["r1"], "before": ["r2"], "brief": "/b1.html"},
                       {"id": "g2", "after": ["r2"], "before": ["r3"], "brief": "/b2.html"}],
             "land_order": ["r1", "r2", "r3"]}
    transact("gr", "init", {"programme": normalise("gr", gplan)})
    def chain_block(p, a):
        _run(p, "r1").update(status="blocked", blocked_reason="needs data")
        for gid, after, before in (("g1", "r1", "r2"), ("g2", "r2", "r3")):
            g = next(x for x in p["gates"] if x["id"] == gid)
            g.update(status="failed", failed_reason=f"after run {after} is blocked")
            _run(p, before).update(status="blocked", blocked_reason=f"gate {gid} failed: after run {after} is blocked")
        return p
    OPS["chain-block"] = chain_block
    transact("gr", "chain-block", {})
    transact("gr", "event", {"kind": "close-out"})
    p = transact("gr", "set", {"target": "r1", "status": "waiting"})
    assert [g["status"] for g in p["gates"]] == ["waiting", "waiting"], p["gates"]
    assert [r["status"] for r in p["runs"]] == ["waiting"] * 3 and not any("blocked_reason" in r for r in p["runs"])
    assert p["events"][-1]["status"] == "decided" and p["events"][-1]["decision"] == "superseded", p["events"]
    # retry-land on a blocked after-run reopens its gate too
    transact("gr", "chain-block", {})
    del OPS["chain-block"]
    transact("gr", "event", {"kind": "land-failed", "run": "r1"})
    transact("gr", "set", {"target": f"event:{p['events'][-1]['id'] + 1}", "status": "running"})
    p = transact("gr", "decide", {"event": p["events"][-1]["id"] + 1, "decision": "retry-land"})
    assert p["runs"][0]["status"] == "finished" and p["gates"][0]["status"] == "waiting", (p["runs"], p["gates"])
    # a running close-out refuses the reset, and nothing is written
    OPS["chain-block"] = chain_block
    transact("gr2", "init", {"programme": normalise("gr2", gplan)})
    transact("gr2", "chain-block", {})
    del OPS["chain-block"]
    q = transact("gr2", "event", {"kind": "close-out"})
    transact("gr2", "set", {"target": f"event:{q['events'][-1]['id']}", "status": "running"})
    assert refused(lambda: transact("gr2", "set", {"target": "r1", "status": "waiting"})), "running close-out"
    assert open_programme("gr2")["runs"][0]["status"] == "blocked"

    # (k) an op only another script registers replays in a reader that never imported it
    fresh("fo")
    OPS["foreign"] = lambda p, a: (_run(p, "a").update(branch=a["b"]), p)[1]
    transact("fo", "foreign", {"b": "x/y"}, _crash_after_log=True)
    del OPS["foreign"]
    p = open_programme("fo")
    assert p["rev"] == 2 and p["runs"][0]["branch"] == "x/y"

    # (l) programme ids: one plain segment under the state root, at every entry point
    outside = Path(tmp).parent / "programme-escape-probe"
    for bad_id in ("/abs", "../programme-escape-probe", "a/b", "..", ".", "", ".loop.lock", "a\\b"):
        assert refused(lambda: transact(bad_id, "init", {"programme": normalise("x", plan)})), bad_id
        assert refused(lambda: open_programme(bad_id)), bad_id
    assert not outside.exists()
    r = subprocess.run([sys.executable, me, "init", "../programme-escape-probe", "--from", str(planfile)],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "bad programme id" in r.stderr and not outside.exists(), r.stderr

    import shutil
    shutil.rmtree(tmp)
    print("programme.py selftest: all passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
