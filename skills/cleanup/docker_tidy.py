#!/usr/bin/env python3
"""Docker step of the weekly cleanup. Spec: docs/specs/dev-hygiene.md, section F.

    docker_tidy.py <run-dir> [discover.json]

Removes stopped containers (never a running one), removes unused non-Supabase images built over 30 days ago,
runs `supabase stop` (data kept, never --no-backup) for a local stack whose repo was idle 3 days, and lists each
unused volume. It writes <run-dir>/docker.json; make_brief.py turns the volumes into brief rows and apply.py
removes one only when the owner ticks it. NEVER pass --volumes (or `volume prune`, or `rm -v`) anywhere here.
Every outside effect is injected (tools), so tests use a fake docker and supabase.
"""
import glob
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

IDLE_DAYS = 3
SKIP_LINE = "Docker is not running, so the Docker step was skipped."
SUPA_IMG = ("supabase/", "public.ecr.aws/supabase/")  # a stack needs these to restart
VOL_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")  # a name that cannot read as an option


def sh(argv, timeout=300):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def docker(*args):
    assert "--volumes" not in args and args[:2] != ("volume", "prune"), "volumes are removed only on the owner's tick"
    return sh(["docker", *args])


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def repo_idle_days(repo, home, now):
    """Days since the newest commit, transcript write or dev server in the repo. A running process with its cwd inside counts as now."""
    _, w = sh(["git", "-C", repo, "worktree", "list", "--porcelain"], 30)
    roots = [repo] + [x[9:] for x in w.splitlines() if x.startswith("worktree ") and x[9:] != repo]  # worktrees may live outside the repo folder
    _, o = sh(["lsof", "-d", "cwd", "-Fn"], 30)
    if any(x[1:] == r or x[1:].startswith(r + "/") for x in o.splitlines() if x.startswith("n/") for r in roots):
        return 0.0
    newest = 0.0
    rc, o = sh(["git", "-C", repo, "log", "-1", "--all", "--format=%ct"], 30)
    if rc == 0 and o.isdigit():
        newest = float(o)
    for r in roots:
        enc = re.sub(r"[^A-Za-z0-9]", "-", r)
        for f in glob.glob(str(home / ".claude" / "projects" / (enc + "*") / "*.jsonl*")):
            try:
                newest = max(newest, os.path.getmtime(f))
            except OSError:
                pass
    return (now - newest) / 86400 if newest else 1e9


def real_tools(home):
    return {"docker": docker, "supabase": lambda *a: sh(["supabase", *a], 120), "pid_alive": pid_alive,
            "idle_days": lambda repo, now: repo_idle_days(repo, home, now)}


def project_ids(d):
    """project_id -> repo path, from each repo's supabase/config.toml."""
    out = {}
    for r in (d or {}).get("repos", []):
        try:
            m = re.search(r'(?m)^project_id\s*=\s*"([^"]+)"', Path(r["path"], "supabase", "config.toml").read_text())
        except OSError:
            continue
        if m:
            out[m.group(1)] = r["path"]
    return out


DATA_HINT = re.compile(r"(db|pg|postgres|mysql|mongo|redis|data|storage)", re.I)
ANON = re.compile(r"^[0-9a-f]{64}$")
DB_FILES = {"PG_VERSION", "ibdata1", "mysql", "dump.rdb", "appendonly.aof", "appendonlydir", "WiredTiger", "mongod.lock"}  # top-level markers of a database folder
PEEK_IMAGE = "alpine"  # ponytail: pulled on first peek; the 30-day image tidy may remove it, and the next run pulls it again


def what_it_holds(items):
    """A plain summary of a volume's top-level entries (None: the peek failed)."""
    if items is None:
        return "contents not read"
    if not items:
        return "nothing (it is empty)"
    if "PG_VERSION" in items:
        return "a Postgres database folder"
    names = [i[:40] for i in items[:6]]
    return "files " + ", ".join(names) + (f" and {len(items) - 6} more" if len(items) > 6 else "")


def owner_repo(project, repos):
    """The repo on this machine a compose project belongs to: same name, or the same first word (app-local -> app.example.org)."""
    first = lambda n: re.split(r"[-_.]", n.lower())[0]
    names = [Path(r["path"]).name for r in repos]
    return next((n for n in names if n.lower() == project.lower()), None) or next((n for n in names if first(n) == first(project)), None)


def describe(name, tools, repos):
    """Inspect one unused volume: labels, created date, top-level contents. Returns holds, recommendation and why."""
    rc, o = tools["docker"]("volume", "inspect", name)
    try:
        info = (json.loads(o) if rc == 0 else [{}])[0] or {}
    except (ValueError, IndexError, TypeError, KeyError):
        info = {}
    labels = info.get("Labels") or {}
    created = (info.get("CreatedAt") or "")[:10]
    rc, o = tools["docker"]("run", "--rm", "-q", "--network", "none", "-v", f"{name}:/v:ro", PEEK_IMAGE, "sh", "-c", "echo __LS__ && ls -A /v && echo __END__")
    # Output mixes stdout and stderr (pull progress, warnings): only the lines after the marker are the listing.
    m = re.search(r"__LS__\n(.*?)__END__", o, re.S) if rc == 0 else None
    items = m.group(1).split() if m else None
    holds = what_it_holds(items)
    is_db = bool(items) and bool(DB_FILES & set(items))
    project = labels.get("com.docker.compose.project")
    repo = owner_repo(project, repos) if project else None
    made = f" Created {created}." if created else ""
    if items is None:
        rec, why = "keep", "Cleanup could not look inside it, so it cannot prove there is no database in it."
    elif is_db:
        rec, why = "keep", (f"It holds a database{f' of the {project} stack' if project else ''}. Removing it loses that data for good; "
                            "remove it only if you know the data lives somewhere else.")
    elif project and repo and items and DATA_HINT.search(labels.get("com.docker.compose.volume") or name):
        rec, why = "keep", f"It is the local data of the {project} stack, and that stack's repo ({repo}) is still on this machine. Removing it loses that local data for good."
    elif project and repo and items:
        # ponytail: database markers are a list and always miss some engines, so a live repo's non-empty volume is never pre-ticked
        rec, why = "keep", f"It belongs to the {project} stack, and that stack's repo ({repo}) is still on this machine. Cleanup cannot prove its files can be rebuilt."
    elif project and repo:
        rec, why = "remove", f"It belongs to the {project} stack ({repo}) and is empty, so nothing is lost."
    elif project:
        rec, why = "remove", f"Its stack, {project}, has no repo on this machine any more, so nothing will start it again."
    elif ANON.match(name):
        rec, why = "remove", "It is an anonymous volume left by a container that no longer exists. Nothing refers to it by name, so nothing will mount it again."
    else:
        rec, why = "keep", "It is a named volume with no stack label, so cleanup cannot tell what owns it."
    return {"holds": holds, "recommendation": rec, "why": why + made}


def tidy(d, tools, now=None):
    """Returns {"skipped": bool, "lines": [...], "volumes": [{"name", "size", "holds", "recommendation", "why"}]}."""
    now = now or time.time()
    rc, _ = tools["docker"]("info", "--format", "{{.ServerVersion}}")
    if rc != 0:
        return {"skipped": True, "lines": [SKIP_LINE], "volumes": []}
    lines, removed = [], 0
    rc, o = tools["docker"]("ps", "-a", "--format", "{{.ID}}\t{{.Names}}\t{{.State}}")
    rows = [x.split("\t") for x in o.splitlines() if x.count("\t") == 2] if rc == 0 else []
    for cid, name, state in rows:
        # ponytail: the harness that makes `*-test-<pid>` containers is unknown, so a running container is never removed
        if state in ("exited", "created", "dead"):
            r, _ = tools["docker"]("rm", cid)  # no -v: a container's anonymous volumes stay and show up as volume rows
            removed += r == 0
    lines.append(f"Removed {removed} stopped container(s).")
    # `until` is the image's build age, not its last use; `rmi` without -f skips any image a container uses
    rc, o = tools["docker"]("image", "ls", "-a", "--filter", "until=720h", "--format", "{{.ID}}\t{{.Repository}}")
    imgs = {x.split("\t")[0] for x in o.splitlines() if x.count("\t") == 1 and not x.split("\t")[1].startswith(SUPA_IMG)} if rc == 0 else set()
    gone = sum(tools["docker"]("rmi", i)[0] == 0 for i in sorted(imgs))
    lines.append(f"Removed {gone} unused image(s) built over 30 days ago (Supabase images are kept)." if rc == 0 else f"Image list failed: {o[:120]}.")
    ids = project_ids(d)
    rc, o = tools["docker"]("ps", "--format", "{{.Names}}")
    for pid in sorted({n[len("supabase_db_"):] for n in o.splitlines() if n.startswith("supabase_db_")} if rc == 0 else ()):
        repo = ids.get(pid)
        if not repo or tools["idle_days"](repo, now) < IDLE_DAYS:
            continue
        r, out = tools["supabase"]("stop", "--project-id", pid)  # keeps the data volumes; never --no-backup
        lines.append(f"Stopped the idle local Supabase stack {pid} (data kept)." if r == 0 else f"Could not stop Supabase stack {pid}: {out[:120]}.")
    vols = []
    rc, o = tools["docker"]("system", "df", "-v", "--format", "{{json .Volumes}}")
    try:
        for v in (json.loads(o) if rc == 0 else None) or []:
            # a Supabase stack's volume is the data of a stack just stopped, never "unused"
            if int(v.get("Links") or 0) == 0 and VOL_OK.match(v.get("Name", "")) and "com.supabase.cli.project" not in (v.get("Labels") or ""):
                vols.append({"name": v["Name"], "size": v.get("Size") or "unknown size",
                             **describe(v["Name"], tools, (d or {}).get("repos", []))})
    except (ValueError, TypeError, AttributeError):
        lines.append("Could not read the volume list.")
    lines.append(f"{len(vols)} unused volume(s) inspected and listed below. None is removed unless you tick it.")
    return {"skipped": False, "lines": lines, "volumes": vols}


def main(argv=None):
    a = sys.argv[1:] if argv is None else argv
    run_dir = Path(a[0])
    d = json.loads(Path(a[1]).read_text()) if len(a) > 1 else {}
    out = tidy(d, real_tools(Path.home()))
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "docker.json").write_text(json.dumps(out, indent=1))
    print("\n".join(out["lines"]))
    return 0  # a failed step never fails the run


if __name__ == "__main__":
    sys.exit(main())
