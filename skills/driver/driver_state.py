#!/usr/bin/env python3
"""/driver run-state manager — atomic writes, a journal, a single-run lock,
and git-backed reconciliation. Deliberately small: this is a single-user,
single-machine tool, not a distributed job scheduler (see docs/driver-spec.md
§ Codex review — what changed for why the fancier version was cut).

Run layout, all under <run-dir> (caller picks, convention:
.scratch/driver-runs/<run-id>/):

    state.json      current snapshot: {ticket_id: {status, commit, reviewer, ts}}
    journal.ndjson  append-only line per status transition (source of truth on
                     a torn/missing state.json — reconcile replays it)
    handoffs/        one <ticket_id>.md per completed ticket
    .lock/           mkdir-based lock; contains owner.json {pid, started}

Statuses: pending -> in-progress -> merged | blocked | skipped

    python3 driver_state.py init <run-dir> <ticket-id> [<ticket-id> ...]
    python3 driver_state.py lock <run-dir> [--stale-hours N]
    python3 driver_state.py unlock <run-dir> [--token T]
    python3 driver_state.py set-status <run-dir> <ticket-id> <status> [--commit SHA] [--reviewer NAME]
    python3 driver_state.py get-status <run-dir> <ticket-id>
    python3 driver_state.py summary <run-dir>
    python3 driver_state.py reconcile <run-dir> --repo <path> --integration-branch <branch>
    python3 driver_state.py heartbeat <run-dir> --owner TOKEN [--interval S]
    python3 driver_state.py finish <run-dir>
    python3 driver_state.py claim-tickets T [T ...] --run-id ID --run-dir D --branch B [--repo R]
    python3 driver_state.py release-tickets --run-id ID --landed SHA --target REF [--repo R]
    python3 driver_state.py release-tickets --abandon ID [T ...] [--repo R]
    python3 driver_state.py leases [--repo R]
    python3 driver_state.py --selftest

Exit codes: 0 ok, 1 error (e.g. lock held), 2 bad usage.
"""

import argparse
try:
    import fcntl
except ImportError:  # Windows: no flock, so lock one byte past any content with msvcrt
    fcntl = None
    import msvcrt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

VALID_STATUSES = {"pending", "in-progress", "merged", "blocked", "skipped"}


def _state_path(run_dir):
    return os.path.join(run_dir, "state.json")


def _journal_path(run_dir):
    return os.path.join(run_dir, "journal.ndjson")


def _lock_dir(run_dir):
    return os.path.join(run_dir, ".lock")


def atomic_write_json(path, obj):
    """Never edit in place — write to a temp file in the same dir, then rename.
    A crash mid-write leaves the old file intact, never a half-written one."""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def _next_seq(run_dir):
    """Wall clock cannot order two writers, and it moves backwards. Count the
    journal instead: it is append-only, so its length is a sequence number."""
    path = _journal_path(run_dir)
    if not os.path.exists(path):
        return 1
    with open(path) as f:
        return sum(1 for line in f if line.strip()) + 1


def append_journal(run_dir, entry):
    entry = dict(entry)
    entry["ts"] = time.time()
    entry.setdefault("seq", _next_seq(run_dir))
    with open(_journal_path(run_dir), "a") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")


def load_state(run_dir):
    """The journal is the recovery source of truth, the snapshot is a cache.

    A crash between the journal append and the snapshot rename leaves a READABLE
    but older state.json, so trusting it only when it is missing or torn loses
    the last transition. Start from the snapshot (it carries tickets that init
    recorded but never journaled), then apply every journal entry at least as
    new as the snapshot's own entry for that ticket."""
    path = _state_path(run_dir)
    state = {}
    if os.path.exists(path):
        try:
            with open(path) as f:
                state = json.load(f)
        except (json.JSONDecodeError, OSError):
            state = {}
    for tid, entry in replay_journal(run_dir).items():
        current = state.get(tid)
        if current is None:
            state[tid] = entry
            continue
        if entry.get("seq") is not None and current.get("seq") is not None:
            newer = entry["seq"] >= current["seq"]
        else:
            newer = (entry.get("ts") or 0) >= (current.get("ts") or 0)
        if newer:
            state[tid] = entry
    return state


def replay_journal(run_dir):
    state = {}
    path = _journal_path(run_dir)
    if not os.path.exists(path):
        return state
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue  # a torn final line — skip it, journal lines are append-only-whole
            tid = e.get("ticket_id")
            if not tid or not e.get("status"):
                continue  # a landing phase record, not a status transition
            state[tid] = {
                "status": e.get("status"),
                "commit": e.get("commit"),
                "reviewer": e.get("reviewer"),
                "ts": e.get("ts"),
                "seq": e.get("seq"),
            }
    return state


def _win_procs():
    """Windows has no ps. One PowerShell call: {pid: (ppid, start ticks, command line)}."""
    script = ("Get-CimInstance Win32_Process | ForEach-Object { "
              "\"$($_.ProcessId)`t$($_.ParentProcessId)`t$($_.CreationDate.Ticks)`t$($_.CommandLine)\" }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                             capture_output=True, text=True, check=True).stdout
    except (subprocess.CalledProcessError, OSError):
        return None
    table = {}
    for line in out.splitlines():
        parts = line.split("\t", 3)
        if len(parts) == 4 and parts[0].isdigit():
            table[int(parts[0])] = (parts[1], parts[2], parts[3])
    return table


def _exe_name(command):
    """Basename of a command's executable, without quotes or a Windows `.exe`."""
    exe = command.strip()
    if exe.startswith('"'):
        exe = exe[1:].split('"', 1)[0]
    else:
        exe = exe.split(" ", 1)[0]
    name = os.path.basename(exe.replace("\\", "/"))
    return name[:-4] if name.lower().endswith(".exe") else name


def _owner_pid():
    """The long-lived agent process above this short-lived CLI call.

    This process exits as soon as the command returns, so its own pid is
    useless as a liveness signal. Same walk register.py does. A supervisor that
    owns the agent process names it outright with DRIVER_OWNER_PID."""
    explicit = os.environ.get("DRIVER_OWNER_PID", "")
    if explicit.isdigit() and int(explicit) > 1:
        return int(explicit)
    pid = os.getpid()
    table = _win_procs() if os.name == "nt" else None
    for _ in range(12):
        if table is not None:
            if pid not in table:
                return None
            parent, _, command = table[pid]
        else:
            try:
                out = subprocess.run(["ps", "-o", "ppid=,command=", "-p", str(pid)],
                                     capture_output=True, text=True, check=True).stdout.strip()
            except (subprocess.CalledProcessError, OSError):
                return None
            if not out:
                return None
            parent, _, command = out.partition(" ")
        # The desktop build runs `.../native-binary/claude`; the CLI and every
        # `claude -p` run a binary named plain `claude`.
        if "claude" in command and "native-binary" in command or \
                _exe_name(command) == "claude":
            return pid
        try:
            pid = int(parent)
        except ValueError:
            return None
        if pid <= 1:
            return None
    return None


def _pid_start(pid):
    """Start time of a pid, so a recycled pid is not mistaken for the owner."""
    if not pid:
        return None
    if os.name == "nt":
        row = (_win_procs() or {}).get(int(pid))
        return row[1] if row else None
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)],
                             capture_output=True, text=True, check=True).stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        return None
    return out or None


def _owner_record():
    """DRIVER_OWNER_PID_START pins the start time the supervisor saw, so a pid
    recycled before the lock is taken never passes as the owner. DRIVER_LOCK_TOKEN
    is the supervisor's lock token: once recorded, only its holder can unlock."""
    pid = _owner_pid()
    start = (os.environ.get("DRIVER_OWNER_PID_START") if os.environ.get("DRIVER_OWNER_PID")
             else None) or _pid_start(pid)
    record = {"pid": pid, "pid_start": start, "started": time.time()}
    if os.environ.get("DRIVER_LOCK_TOKEN"):
        record["token"] = os.environ["DRIVER_LOCK_TOKEN"]
    return record


def _owner_is_live(owner, stale_hours=None):
    """A dead owner reclaims. An owner we cannot identify does NOT — failing
    open there lets a second run start over a live one. The age backstop applies
    only to an unidentifiable owner, so a wedged lock still recovers, and a long
    but healthy run is never evicted for being long."""
    pid = owner.get("pid")
    if pid:
        start = _pid_start(pid)
        if start is None:
            return False
        recorded = owner.get("pid_start")
        # An owner written before pid_start existed can only be checked by liveness.
        return recorded is None or start == recorded
    if stale_hours is not None:
        age_hours = (time.time() - (owner.get("started") or 0)) / 3600
        if age_hours > stale_hours:
            return False
    return True


def _git_common_dir(repo):
    # No --path-format=absolute: a git older than 2.31 echoes the flag back as a line of
    # output and exits 0, and the lock folder then lands inside the repo as a literal
    # "--path-format=absolute\n.git" directory that leaves the checkout dirty, so ci-gate
    # stops attesting pushes from it. The plain form works on every git; resolve it here.
    res = subprocess.run(["git", "-C", repo, "rev-parse", "--git-common-dir"],
                         capture_output=True, text=True)
    if res.returncode != 0:
        return None
    return os.path.abspath(os.path.join(repo, res.stdout.strip()))


def _flock(repo, name, wait_seconds, path=None):
    """A kernel lock held by THIS process for the whole critical section.

    ponytail: flock, not a lock directory with an owner token. The kernel drops
    it when the process dies, so there is no stale entry to reclaim and no
    acquire/release pair whose acquiring process has already exited. macOS has
    no flock(1), hence Python. Upgrade path if a lock is ever needed across
    machines: a real lease service, not a longer timeout."""
    if path is None:
        common = _git_common_dir(repo)
        if not common:
            print(f"not a git repo: {repo}", file=sys.stderr)
            return None
        d = os.path.join(common, "driver-locks")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{name}.lock")
    handle = open(path, "a+")
    deadline = time.time() + max(0.0, wait_seconds)
    while True:
        try:
            if fcntl:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                # ponytail: lock a byte far past the record, so truncate and write below stay legal
                handle.seek(1 << 20)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            handle.seek(0)
            handle.truncate()
            handle.write(json.dumps(_owner_record()) + "\n")
            handle.flush()
            return handle
        except OSError:
            if time.time() >= deadline:
                handle.close()
                return None
            time.sleep(1.0)


def cmd_with_lock(args):
    """Run a command holding the repo lock <name>. Exit code is the command's."""
    if not args.command:
        print("nothing to run after --", file=sys.stderr)
        return 2
    command = args.command[1:] if args.command[0] == "--" else args.command
    handle = _flock(args.repo, args.name, args.wait)
    if handle is None:
        print(f"lock {args.name!r} is held by another process", file=sys.stderr)
        return 1
    try:
        return subprocess.run(command).returncode
    finally:
        handle.close()


def _claims_paths(repo):
    """Markdown-tracker leases: <git-common-dir>/driver-claims.json and its own lock file,
    driver-claims.lock (never land's lock, so a claim never waits for a gate). Untracked and
    shared by every worktree. DRIVER_CLAIMS_DIR moves both (tests)."""
    d = os.environ.get("DRIVER_CLAIMS_DIR") or _git_common_dir(repo)
    if not d:
        return None, None
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "driver-claims.json"), os.path.join(d, "driver-claims.lock")


def _read_leases(path):
    """{ticket: lease}. A missing file is no leases; a corrupt one raises, because reading it
    as empty would free every claim at once."""
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _run_token(run_dir):
    """The run's lock token: the supervisor's DRIVER_LOCK_TOKEN, else the lock's `started`."""
    if os.environ.get("DRIVER_LOCK_TOKEN"):
        return os.environ["DRIVER_LOCK_TOKEN"]
    try:
        with open(os.path.join(_lock_dir(run_dir), "owner.json")) as f:
            owner = json.load(f)
        return str(owner.get("token") or owner.get("started"))
    except (OSError, json.JSONDecodeError):
        return None


def _with_leases(repo, wait, change):
    """Run change(leases) under the claims lock; write the file back when it returns True."""
    path, lock = _claims_paths(repo)
    if not path:
        print(f"not a git repo: {repo}", file=sys.stderr)
        return 1
    handle = _flock(repo, "driver-claims", wait, path=lock)
    if handle is None:
        print("the claims lock is held by another process", file=sys.stderr)
        return 1
    try:
        leases = _read_leases(path)
        rc, dirty = change(leases)
        if dirty:
            atomic_write_json(path, leases)
        return rc
    finally:
        handle.close()


def cmd_claim_tickets(args):
    """Lease the whole ticket set to one run, all or none. Leases the same run already holds
    count as its own, so a resume can claim again. Exit 1, nothing written, when any ticket is
    leased to another run."""
    def change(leases):
        held = [t for t in args.tickets if t in leases and leases[t].get("run_id") != args.run_id]
        if held:
            for t in held:
                lease = leases[t]
                print(f"{t}: leased to run {lease.get('run_id')} ({lease.get('branch')}, "
                      f"{lease.get('run_dir')})", file=sys.stderr)
            return 1, False
        token = args.token or _run_token(args.run_dir)
        now = time.time()
        for t in args.tickets:
            leases[t] = {"ticket": t, "run_id": args.run_id, "run_dir": args.run_dir,
                         "branch": args.branch, "token": token, "ts": now}
        print(json.dumps(sorted(args.tickets)))
        return 0, True
    return _with_leases(args.repo, args.wait, change)


def cmd_release_tickets(args):
    """Free a run's leases. --landed SHA --target REF frees all of them, only when SHA is on REF
    (the run has landed). --abandon frees the named tickets, or all of the run's when none are
    named, with no check. Prints the freed tickets."""
    if bool(args.landed) == bool(args.abandon) or (args.landed and not args.target):
        print("give --run-id with --landed SHA --target REF, or --abandon RUN_ID", file=sys.stderr)
        return 2
    run_id = args.abandon or args.run_id
    if not run_id:
        print("--landed needs --run-id", file=sys.stderr)
        return 2
    path, _ = _claims_paths(args.repo)
    if path and not os.path.exists(path):  # a GitHub-tracker repo: nothing to free, write nothing
        print("[]")
        return 0
    if args.landed:
        if _git(args.repo, "merge-base", "--is-ancestor", args.landed, args.target).returncode != 0:
            print(f"not releasing: {args.landed} is not on {args.target}", file=sys.stderr)
            return 1

    def change(leases):
        named = set(args.tickets) if args.abandon and args.tickets else None
        freed = sorted(t for t, lease in leases.items()
                       if lease.get("run_id") == run_id and (named is None or t in named))
        for t in freed:
            del leases[t]
        print(json.dumps(freed))
        return 0, bool(freed)
    return _with_leases(args.repo, args.wait, change)


def cmd_leases(args):
    """Print every lease as JSON (advisory read, no lock: the file is replaced atomically)."""
    path, _ = _claims_paths(args.repo)
    if not path:
        print(f"not a git repo: {args.repo}", file=sys.stderr)
        return 1
    print(json.dumps(_read_leases(path), indent=1, sort_keys=True))
    return 0


def _git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)


def _is_clean(worktree, ignore=()):
    """No change in <worktree>, apart from the paths in <ignore> (relative)."""
    res = _git(worktree, "status", "--porcelain", "-z")
    if res.returncode != 0:
        return False
    skip = {p.rstrip("/") for p in ignore}
    return all(entry[3:].rstrip("/") in skip for entry in res.stdout.split("\0") if entry)


def _tracked(repo, rel):
    return bool(_git(repo, "ls-files", "--", rel).stdout.strip())


def _lockfile_dirs(tmp):
    """Every dir in the candidate tree that tracks its own pnpm-lock.yaml ("" is the root)."""
    listed = _git(tmp, "ls-files", "-z", "--", "pnpm-lock.yaml", "*/pnpm-lock.yaml").stdout
    return [os.path.dirname(f) for f in listed.split("\0") if f]


def _pnpm_fresh(work, tmp):
    """Package dirs whose candidate pnpm-lock.yaml is not what --work's node_modules holds.

    pnpm 11 records the absolute project path (and absolute patch paths) of the last install
    in node_modules/.pnpm-workspace-state-v1.json, so a linked node_modules ALWAYS fails
    verifyDepsBeforeRun in another directory ("workspace structure has changed", "the value
    of the patchedDependencies setting has changed"), whatever the lockfile says. Where the
    lockfile matches, the linked deps are the right deps and the gate only needs the check
    off. Where it differs, the dir gets its own install instead of a link.

    The reference is node_modules/.pnpm/lock.yaml, the lockfile pnpm wrote at install, never
    --work's HEAD: land fast-forwards --work without reinstalling, so HEAD can be ahead of
    what is installed. pnpm writes that record as a copy of the lockfile it installed (byte
    for byte on pnpm 11), so bytes are compared. A missing or unreadable record, or one
    that differs only in layout, counts as differs: a needless install costs time, a wrong
    link gates the wrong deps."""
    # Turbopack refuses a node_modules symlink that points outside the project root, so a gate
    # that starts a Next dev server (Playwright webServer) needs a real install. Opt in per run.
    if os.environ.get("DRIVER_LAND_INSTALL"):
        return _lockfile_dirs(tmp)
    fresh = []
    for d in _lockfile_dirs(tmp):
        f = os.path.join(d, "pnpm-lock.yaml") if d else "pnpm-lock.yaml"
        try:
            with open(os.path.join(tmp, f), "rb") as fh:
                theirs = fh.read()
            with open(os.path.join(work, d, "node_modules", ".pnpm", "lock.yaml"), "rb") as fh:
                ours = fh.read()
        except OSError:
            ours, theirs = None, b""
        if theirs != ours:
            fresh.append(d)
    return fresh


def _link_shared(work, tmp, node_modules=True, ignored_only=False):
    """Symlink --work's gitignored dependencies and env files into the gate worktree.

    A fresh checkout has no node_modules or .env.local, so a Node gate would fail
    or reinstall on every landing. Links: node_modules beside the root and every
    tracked package.json, and untracked top-level .env / .env.* files. Call it after
    the merge: a path that already exists in the merged tree (so is tracked there)
    is never shadowed. node_modules=False links no node_modules at any depth: a fresh
    root install would otherwise write through a nested link into --work. Returns the
    relative paths linked, so the clean check and cleanup know them."""
    work = os.path.abspath(work)
    listed = _git(tmp, "ls-files", "-z", "--", "package.json", "*/package.json").stdout
    dirs = {""}
    for f in listed.split("\0"):
        parts = f.split("/")
        # ponytail: depth cap of 4 dirs covers apps/*/packages/*; raise if a monorepo nests deeper.
        if parts[-1] == "package.json" and "node_modules" not in parts and len(parts) <= 5:
            dirs.add("/".join(parts[:-1]))
    wanted = [os.path.join(d, "node_modules") if d else "node_modules"
              for d in sorted(dirs)] if node_modules else []
    wanted += sorted(n for n in os.listdir(work)
                     if (n == ".env" or n.startswith(".env."))
                     and os.path.isfile(os.path.join(work, n)) and not _tracked(work, n))
    if ignored_only:  # a link git does not ignore would be swept into a commit by `git add -A`
        wanted = [n for n in wanted
                  if _git(tmp, "check-ignore", "-q", "--", n).returncode == 0]
    linked = []
    for rel in wanted:
        src, dst = os.path.join(work, rel), os.path.join(tmp, rel)
        if (not os.path.exists(src) or os.path.lexists(dst)
                or not os.path.isdir(os.path.dirname(dst))):
            continue
        os.symlink(src, dst)
        linked.append(rel)
    return linked


def _rev(repo, ref):
    res = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    return res.stdout.strip() if res.returncode == 0 else None


def _checked_out(repo, branch):
    """Every worktree holding <branch>, the one we are landing from included."""
    res = _git(repo, "worktree", "list", "--porcelain")
    out, path = [], None
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            path = line.split(" ", 1)[1]
        elif line.startswith("branch ") and path:
            if line.split(" ", 1)[1] == f"refs/heads/{branch}":
                out.append(path)
    return out


def _overwritten_files(stderr):
    """The file list git prints when a merge refuses to overwrite local changes."""
    return [line.strip() for line in stderr.splitlines() if line.startswith(("\t", "    "))]


LAND_OK, LAND_CONFLICT, LAND_GATE_RED, LAND_MOVED, LAND_BLOCKED = 0, 3, 4, 5, 6
LAND_NO_MUTATION = 7


def _mutation_on_record(work, target, source):
    """False only when <source> is in the Stryker pilot (it has stryker.config.mjs) and the
    mutate-diff pilot log has no run row checked at one of this branch's own commits
    (<target>..<source>). Matching the checked commit, not the branch name or a time, keeps
    a reused branch name from passing on an old row. A failed or empty run writes a row too,
    so only a skipped check is caught; an --outcome row runs nothing, so it never counts."""
    if _git(work, "cat-file", "-e", f"{source}:stryker.config.mjs").returncode != 0:
        return True
    own = set(_git(work, "rev-list", f"{target}..{source}").stdout.split())
    if not own:
        return True
    log = os.environ.get("MUTATE_DIFF_LOG") or os.path.expanduser(
        "~/.local/state/mutate-diff/pilot-log.ndjson")
    try:
        with open(log) as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
    except (OSError, ValueError):
        return False
    return any(r.get("kind") != "outcome" and r.get("head") in own for r in rows)


def cmd_land(args):
    """Gate a candidate, then advance the target only if it has not moved.

    The target branch is NEVER the thing being tested. A merge commit cannot be
    aborted once it exists, so merging into the target first and testing second
    leaves rejected code on the branch, where a later green run carries it in.
    Here the merge happens in a temporary detached worktree, the gate runs
    there, and the target moves from the exact commit that was gated. --work is
    only touched by the final fast-forward, so another thread's unrelated
    uncommitted file in it never blocks a landing."""
    work, target, source = args.work, args.target, args.source
    if not (args.gate or "").strip():
        print("--gate is required: nothing lands untested. Pass --gate true to say "
              "so deliberately.", file=sys.stderr)
        return 2
    if getattr(args, "require_mutation_check", False) and not _mutation_on_record(
            work, target, source):
        print(f"{source} has no mutation check on record: run mutate-diff on it (step 5), "
              "then land again", file=sys.stderr)
        return LAND_NO_MUTATION
    handle = None
    if not getattr(args, "no_lock", False):
        handle = _flock(work, "land", getattr(args, "wait", 0.0) or 0.0)
        if handle is None:
            print("another landing holds this repo — retry, or use --wait", file=sys.stderr)
            return LAND_BLOCKED
    try:
        return _land_locked(args, work, target, source)
    finally:
        if handle is not None:
            handle.close()


def _land_locked(args, work, target, source):
    if len(_checked_out(work, target)) > 1:
        print(f"{target} is checked out in more than one worktree — free one", file=sys.stderr)
        return LAND_BLOCKED
    g = _rev(work, target)
    if not g:
        print(f"no such ref: {target}", file=sys.stderr)
        return LAND_BLOCKED
    if not _rev(work, source):
        print(f"no such ref: {source}", file=sys.stderr)
        return LAND_BLOCKED
    tmp = tempfile.mkdtemp(prefix="driver-land-")
    linked = []
    try:
        added = _git(work, "worktree", "add", "--quiet", "--detach", tmp, g)
        if added.returncode != 0:
            print(f"could not make a temporary worktree at {g[:8]}:\n{added.stderr.strip()}",
                  file=sys.stderr)
            return LAND_BLOCKED
        return _land_in(args, work, tmp, target, source, g, linked)
    finally:
        for rel in linked:  # unlink first, so nothing below can follow a link into --work
            try:
                os.unlink(os.path.join(tmp, rel))
            except OSError:
                pass
        # ponytail: runs on gate failure and Ctrl-C; a SIGKILL leaves the dir,
        # which the next `git worktree prune` sweeps once the OS clears the temp dir.
        _git(work, "worktree", "remove", "--force", tmp)
        _git(work, "worktree", "prune")
        shutil.rmtree(tmp, ignore_errors=True)


def _land_in(args, work, tmp, target, source, g, linked):
    merged = _git(tmp, "merge", "--no-ff", "-m", args.message or
                  f"merge {source} into {target}", source)
    if merged.returncode != 0:
        print(merged.stdout + merged.stderr, file=sys.stderr)
        return LAND_CONFLICT
    # Link after merging, so a link never sits on a path the source starts tracking.
    # <linked> is the caller's list: it unlinks these on the way out.
    fresh = _pnpm_fresh(work, tmp)
    # Any dir fresh means node_modules is linked nowhere (node_modules=not fresh below), so
    # every dir with a lockfile needs its own install, not just the one(s) that triggered it:
    # a root install can write through a nested link into --work, and an uninstalled root
    # with no link is a false gate failure on a monorepo where only a sub-package changed.
    install_dirs = _lockfile_dirs(tmp) if fresh else []
    fresh_nm = [os.path.join(d, "node_modules") if d else "node_modules" for d in install_dirs]
    linked.extend(_link_shared(work, tmp, node_modules=not fresh))
    for d in install_dirs:
        print(f"pnpm-lock.yaml changed somewhere in the tree: installing into ./{d} in the "
              "gate worktree, no node_modules linked", file=sys.stderr)
        inst = subprocess.run(["pnpm", "install", "--frozen-lockfile", "--prefer-offline"],
                              cwd=os.path.join(tmp, d))
        if inst.returncode != 0:
            print(f"pnpm install failed in the gate worktree ({inst.returncode}) — nothing landed",
                  file=sys.stderr)
            return LAND_GATE_RED
    # Whenever the candidate has submodules: a fresh clone or a linked --work keeps no
    # module store in the common dir, and skipping would hand the gate empty folders.
    if os.path.isfile(os.path.join(tmp, ".gitmodules")):
        sub = _git(tmp, "submodule", "update", "--init", "--recursive")
        if sub.returncode != 0:
            print(f"could not populate submodules in the gate worktree:\n{sub.stderr.strip()}",
                  file=sys.stderr)
            return LAND_BLOCKED
    t = _rev(tmp, "HEAD")
    _journal(args, {"phase": "candidate", "target": target, "source": source,
                    "base": g, "candidate": t})

    env = dict(os.environ, CI_GATE_IGNORE_UNTRACKED="\n".join(linked + fresh_nm))
    if any(rel.endswith("node_modules") for rel in linked):
        # pnpm 11 reads pnpm_config_* from the environment, never npm_config_* (checked on
        # 11.18: npm_config_verify_deps_before_run=false still fails, this one passes).
        env["pnpm_config_verify_deps_before_run"] = "false"
    gate, skipped = _run_gate(args.gate, tmp, env)
    if skipped:
        _journal(args, {"phase": "gate-skip", "target": target, "candidate": t,
                        "line": skipped})
    if gate.returncode != 0:
        moved = _rev(work, target)
        if moved != g:
            print(f"gate failed ({gate.returncode}) AND {target} moved to "
                  f"{(moved or '?')[:8]} during it — the gate wrote to the repo. "
                  f"Check {target} by hand.", file=sys.stderr)
        else:
            print(f"gate failed ({gate.returncode}) — {target} unchanged at {g[:8]}",
                  file=sys.stderr)
        return LAND_GATE_RED
    if _rev(tmp, "HEAD") != t or not _is_clean(tmp, linked + fresh_nm):
        print("the gate changed the tree it tested — nothing landed", file=sys.stderr)
        return LAND_GATE_RED
    _journal(args, {"phase": "gated", "target": target, "base": g, "candidate": t})

    if _rev(work, target) != g:
        print(f"{target} moved since the gate — nothing landed. Re-run to gate again.",
              file=sys.stderr)
        return LAND_MOVED
    busy = _checked_out(work, target)
    if len(busy) > 1:
        print(f"{target} was checked out in a second worktree during the gate — "
              "nothing landed", file=sys.stderr)
        return LAND_BLOCKED
    if busy:
        # Fast-forward the worktree holding the branch, so its ref and files move
        # together. Git allows this over unrelated dirty files and refuses only
        # when one of them would be overwritten. --no-overwrite-ignore makes an
        # ignored file (local config, a secret) count as one; the command-scoped
        # merge.autoStash=false stops autostash hiding a dirty edit, on every git
        # version (the --no-autostash flag only exists from 2.27).
        ff = _git(busy[0], "-c", "merge.autoStash=false", "merge", "--ff-only", "--quiet",
                  "--no-overwrite-ignore", t)
        if ff.returncode != 0:
            if _rev(work, target) != g:
                print(f"{target} moved since the gate — nothing landed. Re-run to gate "
                      "again.", file=sys.stderr)
                return LAND_MOVED
            files = _overwritten_files(ff.stderr)
            print(f"{target} is checked out in {busy[0]} with uncommitted or ignored files the "
                  f"landing would overwrite — nothing landed: {', '.join(files) or '?'}\n"
                  f"{ff.stderr.strip()}", file=sys.stderr)
            return LAND_BLOCKED
    else:
        cas = _git(work, "update-ref", f"refs/heads/{target}", t, g)
        if cas.returncode != 0:
            print(f"{target} moved since the gate — nothing landed. Re-run to gate again.",
                  file=sys.stderr)
            return LAND_MOVED
    _journal(args, {"phase": "landed", "target": target, "base": g, "candidate": t})
    _log_overlap(args, work, target, t)
    print(t)
    return LAND_OK


HEAVY_JOB = os.path.expanduser("~/.claude/scripts/heavy-job")
# The whole gate is one ci-gate --gate-only call, optionally after env assignments.
# Anything combined with it (&&, ;, a comment, more flags) holds a slot like any gate.
_CI_GATE_ONLY = re.compile(r"(?:[A-Za-z_]\w*=[\w./:@%+,-]*\s+)*"
                           r"(?:(?:ba)?sh\s+)?[\w./~-]*ci-gate\.sh\s+--gate-only")


def _gate_argv(gate):
    """`ci-gate.sh --gate-only` slots itself after its ledger check, so wrapping it would
    queue behind two suites only to learn it can skip. `true` is no job. Anything else
    holds a heavy-job slot while it runs."""
    sh = ["/bin/sh", "-c", gate]
    if _CI_GATE_ONLY.fullmatch(gate.strip()) or gate.strip() == "true":
        return sh
    if not os.access(HEAVY_JOB, os.X_OK):
        print(f"driver_state: heavy-job not found at {HEAVY_JOB} — gate runs unslotted",
              file=sys.stderr)
        return sh
    return [HEAVY_JOB, "run", "--", *sh]


def _run_gate(gate, cwd, env):
    """Run the gate, echoing its output, and return (result, ci-gate's skip line or None)."""
    proc = subprocess.Popen(_gate_argv(gate), cwd=cwd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace")
    skipped = None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        if skipped is None and line.startswith("ci-gate: skip,"):
            skipped = line.strip()
    proc.wait()
    return proc, skipped


def _changed_paths(work, base, tip):
    """NUL-delimited: a filename can contain a newline."""
    res = _git(work, "diff", "--name-only", "-z", f"{base}...{tip}")
    return {p for p in res.stdout.split("\0") if p}


def _log_overlap(args, work, target, t):
    """How much does this landing touch what another live run has already landed?

    ponytail: recorded, never enforced. Path overlap arrives after the build it
    would have saved, it false-positives on lockfiles, and holding a ticket on it
    deadlocks two runs that each wait on the other's file. The gate on the
    combined tree is the real check. This line exists to answer 'how often does
    it actually happen' with data rather than a guess."""
    if not target.startswith("driver/"):
        return
    # Live means "still has a worktree": a finished run removes its own, and a
    # retained branch from a pruned run is history, not a contender.
    live = set()
    res = _git(work, "worktree", "list", "--porcelain")
    for line in res.stdout.splitlines():
        if line.startswith("branch refs/heads/"):
            live.add(line.split("refs/heads/", 1)[1])
    others = [b for b in live if b.startswith("driver/") and b != target]
    if not others:
        return
    for other in others:
        base = _git(work, "merge-base", target, other).stdout.strip()
        if not base:
            continue
        ours = _changed_paths(work, base, t)
        theirs = _changed_paths(work, base, other)
        shared = sorted(ours & theirs)
        if shared:
            _journal(args, {"phase": "overlap", "target": target, "other": other,
                            "paths": shared[:50], "count": len(shared)})


def _journal(args, entry):
    run_dir = getattr(args, "run_dir", None)
    if not run_dir or not os.path.isdir(run_dir):
        return
    entry = dict(entry)
    entry.setdefault("ticket_id", getattr(args, "ticket_id", None))
    append_journal(run_dir, entry)


RUN_KEY = "_run"  # reserved: run metadata, never a ticket id


def _read_text_file(path):
    """Untrusted text (ticket- or programme-derived) arrives in a file the model wrote, so it
    never passes through a shell. One trailing newline is the editor's, not the text's."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    return text[:-1] if text.endswith("\n") else text


def cmd_note(args):
    text = args.text
    if getattr(args, "text_file", None):
        if text is not None:
            print("note: give the text or --text-file, not both", file=sys.stderr)
            return 2
        text = _read_text_file(args.text_file)
    if text is None:
        print("note: text or --text-file is required", file=sys.stderr)
        return 2
    entry = {"phase": args.phase, "note": text}
    attempt = _current_attempt(args.run_dir)
    if attempt is not None:
        entry["attempt"] = attempt  # finish counts only this attempt's needs/findings
    _journal(args, entry)
    return 0


def _exclude_scratch(run_dir):
    """Keep the run dir out of `git status`. An untracked .scratch/ makes the checkout dirty,
    and ci-gate then refuses to attest any push from it, so main reads "ungated" on the hub.
    The local exclude file is never committed, so this works in any repo whatever its
    .gitignore says. Best effort: a run dir outside a repo is left alone."""
    probe = os.path.join(run_dir, ".probe")
    if subprocess.run(["git", "-C", run_dir, "check-ignore", "-q", probe]).returncode == 0:
        return
    common = _git_common_dir(run_dir)
    if not common:
        return
    os.makedirs(os.path.join(common, "info"), exist_ok=True)
    with open(os.path.join(common, "info", "exclude"), "a") as f:
        f.write("\n.scratch/\n")


def cmd_init(args):
    """Create the run dir's state. Re-running it is safe: tickets already in state keep their
    status, given tickets missing from it are added as pending (a `set-status ... skipped` that ran
    first created state.json with only that ticket), and _run is recorded once."""
    os.makedirs(args.run_dir, exist_ok=True)
    _exclude_scratch(args.run_dir)
    os.makedirs(os.path.join(args.run_dir, "handoffs"), exist_ok=True)
    existed = os.path.exists(_state_path(args.run_dir))
    state = load_state(args.run_dir) if existed else {}
    added = [tid for tid in args.ticket_ids if tid not in state]
    for tid in added:
        state[tid] = {"status": "pending", "commit": None, "reviewer": None, "ts": time.time()}
    recorded = (args.integration_branch or args.work) and RUN_KEY not in state
    if recorded:
        state[RUN_KEY] = {"run_id": os.path.basename(os.path.abspath(args.run_dir)),
                          "run_dir": os.path.abspath(args.run_dir),
                          "work": os.path.abspath(args.work) if args.work else None,
                          "integration_branch": args.integration_branch,
                          "default_ref": args.default_ref,
                          "base": args.base, "ts": time.time()}
    if existed and not added and not recorded:
        print(f"run-dir already initialised: {args.run_dir}", file=sys.stderr)
        return 0
    open(_journal_path(args.run_dir), "a").close()
    for tid in added:
        append_journal(args.run_dir, {"ticket_id": tid, "status": "pending",
                                      "commit": None, "reviewer": None})
    atomic_write_json(_state_path(args.run_dir), state)
    if existed:
        print(f"run-dir already initialised: {args.run_dir}, added {len(added)} ticket(s)"
              + (", recorded its identity" if recorded else ""))
    else:
        print(f"initialised {len(added)} ticket(s) in {args.run_dir}")
    return 0


def cmd_lock(args):
    lock_dir = _lock_dir(args.run_dir)
    owner_path = os.path.join(lock_dir, "owner.json")
    try:
        os.mkdir(lock_dir)
    except FileExistsError:
        owner = {}
        try:
            with open(owner_path) as f:
                owner = json.load(f)
        except (json.JSONDecodeError, OSError):
            owner = {}
        if not owner:
            # mkdir landed but owner.json did not: either a crash, or an owner
            # still writing it. Give the writer a moment, then fall through to
            # reclaim — an unreadable owner file must never wedge the run.
            time.sleep(1.5)
            try:
                with open(owner_path) as f:
                    owner = json.load(f)
            except (json.JSONDecodeError, OSError):
                owner = {}
        if owner and _owner_is_live(owner, args.stale_hours):
            print(f"lock held by pid {owner.get('pid')}: {owner_path} — "
                  "another /driver run is active", file=sys.stderr)
            return 1
        # The owner is gone. Claim the reclaim by renaming the stale directory:
        # two contenders both see it dead, only one rename succeeds.
        stale = f"{lock_dir}.stale-{os.getpid()}-{int(time.time())}"
        try:
            os.rename(lock_dir, stale)
        except OSError:
            print("lost the race to reclaim a dead lock — another run has it",
                  file=sys.stderr)
            return 1
        shutil.rmtree(stale, ignore_errors=True)
        try:
            os.mkdir(lock_dir)
        except FileExistsError:
            print("lost the race to reclaim a dead lock — another run has it",
                  file=sys.stderr)
            return 1
    with open(owner_path, "w") as f:
        json.dump(_owner_record(), f)
    print(f"lock acquired: {lock_dir}")
    return 0


def cmd_unlock(args):
    """Release only a lock this thread owns — never whoever replaced it."""
    lock_dir = _lock_dir(args.run_dir)
    owner_path = os.path.join(lock_dir, "owner.json")
    if not os.path.exists(lock_dir):
        print("lock already released")
        return 0
    owner = {}
    try:
        with open(owner_path) as f:
            owner = json.load(f)
    except (json.JSONDecodeError, OSError):
        owner = {}
    if owner.get("token"):
        given = getattr(args, "token", None) or os.environ.get("DRIVER_LOCK_TOKEN")
        if given != owner["token"]:
            print("not releasing: the lock carries a supervisor token and none matching "
                  "was given (--token or DRIVER_LOCK_TOKEN)", file=sys.stderr)
            return 1
        shutil.rmtree(lock_dir, ignore_errors=True)
        print("lock released")
        return 0
    mine = _owner_pid()
    if owner.get("pid") and owner.get("pid") != mine and _owner_is_live(owner):
        print(f"not releasing: the lock belongs to pid {owner['pid']}, not {mine}",
              file=sys.stderr)
        return 1
    shutil.rmtree(lock_dir, ignore_errors=True)
    print("lock released")
    return 0


def cmd_set_status(args):
    if args.status not in VALID_STATUSES:
        print(f"invalid status {args.status!r}, must be one of {sorted(VALID_STATUSES)}",
              file=sys.stderr)
        return 2
    entry = {"ticket_id": args.ticket_id, "status": args.status,
              "commit": args.commit, "reviewer": args.reviewer}
    append_journal(args.run_dir, entry)  # journal first — it's the recovery source of truth
    state = load_state(args.run_dir)
    state[args.ticket_id] = {"status": args.status, "commit": args.commit,
                              "reviewer": args.reviewer, "ts": time.time(),
                              "seq": _next_seq(args.run_dir) - 1}
    atomic_write_json(_state_path(args.run_dir), state)
    print(f"{args.ticket_id}: {args.status}")
    return 0


def cmd_env(args):
    """Print the run's identity as shell assignments, for a resume to eval."""
    meta = load_state(args.run_dir).get(RUN_KEY)
    if not meta:
        print(f"no run metadata in {args.run_dir} — this run predates it, or init "
              "never recorded it", file=sys.stderr)
        return 1
    for name, key in (("RUN_ID", "run_id"), ("RUN_DIR", "run_dir"), ("WORK", "work"),
                      ("INTEGRATION_BRANCH", "integration_branch"),
                      ("DEFAULT_REF", "default_ref"), ("RUN_BASE", "base")):
        value = meta.get(key)
        if value:
            print(f"{name}={value!r}".replace("'", '"'))
    return 0


def cmd_link_env(args):
    """Symlink the main checkout's untracked top-level .env / .env.* files into a run or ticket
    worktree, so its tests and the land gate (which links env from --work) find them. Links
    only files the worktree's gitignore covers, so no commit picks a link up. Never replaces a
    path that exists. Prints the files linked."""
    source = args.source
    if not source:
        common = _git_common_dir(args.worktree)
        if not common:
            print(f"not a git worktree: {args.worktree}", file=sys.stderr)
            return 1
        source = os.path.dirname(common)
    print(json.dumps(_link_shared(source, args.worktree, node_modules=False, ignored_only=True)))
    return 0


def cmd_get_status(args):
    state = load_state(args.run_dir)
    entry = state.get(args.ticket_id)
    if entry is None:
        print("unknown", file=sys.stderr)
        return 1
    print(json.dumps(entry))
    return 0


def cmd_summary(args):
    state = load_state(args.run_dir)
    for tid, entry in sorted(state.items()):
        if tid == RUN_KEY:
            print(f"{tid}\t{json.dumps(entry)}")
            continue
        print(f"{tid}\t{entry.get('status')}\t{entry.get('commit') or '-'}\t{entry.get('reviewer') or '-'}")
    return 0


def progress_line(state, label, now=None):
    """One phone-sized progress line with an ETA. Pure, so the selftest can pin it."""
    now = now or time.time()
    tickets = {k: v for k, v in state.items() if k != RUN_KEY}
    count = {s: 0 for s in VALID_STATUSES}
    for entry in tickets.values():
        count[entry.get("status", "pending")] = count.get(entry.get("status", "pending"), 0) + 1
    started = (state.get(RUN_KEY) or {}).get("ts") or min(
        (e.get("ts") or now for e in tickets.values()), default=now)
    elapsed = max(0.0, now - started)
    # Skipped tickets cascade instantly, so only worked tickets set the pace.
    # ponytail: mean pace since run start, so a resumed run counts the gap; per-ticket timings if the ETA misleads
    worked = count["merged"] + count["blocked"]
    left = count["pending"] + count["in-progress"]
    done = worked + count["skipped"]

    def dur(s):
        h, m = divmod(int(s // 60), 60)
        return f"{h}h{m:02d}m" if h else f"{m}m"

    if left == 0:
        eta = "ETA: finishing now"
    elif worked == 0:
        eta = "ETA after the first ticket lands"
    else:
        rest = elapsed / worked * left
        eta = f"ETA {time.strftime('%H:%M', time.localtime(now + rest))} (about {dur(rest)})"
    parts = [f"{count['merged']} merged"]
    parts += [f"{count[s]} {s}" for s in ("blocked", "skipped") if count[s]]
    return (f"{label}: {done}/{len(tickets)} done ({', '.join(parts)}), "
            f"{count['in-progress']} in progress. Running {dur(elapsed)}. {eta}")


def _live_owner(run_dir):
    """The lock's owner record while a live run holds it, else None."""
    try:
        with open(os.path.join(_lock_dir(run_dir), "owner.json")) as f:
            owner = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return owner if _owner_is_live(owner) else None


def cmd_progress(args):
    """Print the progress line. Exit 3 when no live run holds the lock, so an
    hourly watcher loop stops by itself when the run ends or its thread dies."""
    owner = _live_owner(args.run_dir)
    if owner is None:
        return 3
    # 'started' is the lock-acquisition timestamp, written fresh by _owner_record()
    # every time the lock is taken — unique per acquisition even when the pid is
    # unidentifiable (pid None). A resumed run relocks with a new 'started', so
    # comparing it (not the pid) is what makes the old thread's watcher stop
    # instead of double-reporting against the new owner. Only a missing owner.json
    # (handled above) fails open; a present-but-unmatched token fails closed.
    token = owner.get("started")
    if args.owner is not None and str(token) != str(args.owner):
        return 3
    if args.owner_only:
        print(token if token is not None else "none")
        return 0
    print(progress_line(load_state(args.run_dir), args.label))
    return 0


def cmd_heartbeat(args):
    """Background mode's stand-in for the Telegram watcher: one journal `note` every
    interval, so a long worker call never reads as a stall. Exits at the first tick
    after the lock is released, its owner dies, or a resumed attempt relocks (the
    acquisition token no longer matches), so it never outlives its run."""
    interval = args.interval or float(os.environ.get("DRIVER_NOTE_INTERVAL") or 900)
    label = _read_text_file(args.label_file).strip() if args.label_file else args.label
    # ponytail: one long-lived loop, not the watcher's self-relaunch; the supervisor reaps the group
    while True:
        time.sleep(interval)
        owner = _live_owner(args.run_dir)
        if owner is None or str(owner.get("started")) != str(args.owner):
            return 0
        append_journal(args.run_dir, {"ticket_id": None, "phase": "note",
                                      "note": progress_line(load_state(args.run_dir), label)})


PROGRAMME_RUN = "programme-run.json"
FINISHED = "finished.json"


def _current_attempt(run_dir):
    """programme-run.json's attempt id, or None outside a background run."""
    try:
        with open(os.path.join(run_dir, PROGRAMME_RUN)) as f:
            return json.load(f)["attempt"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return None


def finish_record(state, attempt, tip, journal_entries, now=None):
    """The finish marker. Pure, so the selftest pins it. Any ticket not merged, or any
    question the run would have asked, makes the run `blocked`; nothing else does.
    Only notes stamped with this attempt count (cmd_note stamps them): a needs note the
    conductor answered before it resumed the same run dir must not block it forever."""
    meta = state.get(RUN_KEY) or {}
    # Findings accumulate across attempts (a crashed attempt's deferred findings must
    # never be dropped); only questions are scoped to this attempt.
    current = [e for e in journal_entries if e.get("attempt", attempt) == attempt]
    blocked = sorted(t for t, e in state.items() if t != RUN_KEY and e.get("status") != "merged")
    findings = [{"ticket": e.get("ticket_id"), "text": e.get("note")}
                for e in journal_entries if e.get("phase") == "finding"]
    asks = [f"{e['ticket_id']}: {e.get('note')}" if e.get("ticket_id") else e.get("note")
            for e in current if e.get("phase") == "needs"]
    return {"attempt": attempt,
            "status": "blocked" if blocked or asks else "ready-to-merge",
            "branch": meta.get("integration_branch"), "tip": tip,
            "blocked_tickets": blocked, "findings": findings,
            "needs": "\n".join(asks) or None, "ts": now or time.time()}


def cmd_finish(args):
    """Write <run-dir>/finished.json, the last step of a background run before unlock.
    `attempt` is read from programme-run.json now, so it is this attempt's id."""
    attempt = _current_attempt(args.run_dir)
    if attempt is None:
        print(f"no attempt in {PROGRAMME_RUN}: finish is for /driver --background runs",
              file=sys.stderr)
        return 1
    state = load_state(args.run_dir)
    meta = state.get(RUN_KEY) or {}
    tip = None
    if meta.get("work") and meta.get("integration_branch"):
        tip = _rev(meta["work"], meta["integration_branch"])
    entries = []
    if os.path.exists(_journal_path(args.run_dir)):
        with open(_journal_path(args.run_dir)) as f:
            for line in f:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # a torn final line
    record = finish_record(state, attempt, tip, entries)
    atomic_write_json(os.path.join(args.run_dir, FINISHED), record)
    print(f"{FINISHED}: {record['status']}, {len(record['blocked_tickets'])} not landed, "
          f"{len(record['findings'])} finding(s) deferred")
    return 0


def cmd_reconcile(args):
    """A ticket marked in-progress/merged with a commit that isn't actually an
    ancestor of the integration branch tip did NOT really land — a crash could
    have died between 'merge succeeded' and 'state says done'. Re-derive truth
    from git, don't trust the state file blindly."""
    state = load_state(args.run_dir)
    changed = False
    for tid, entry in state.items():
        if tid == RUN_KEY:
            continue
        status, commit = entry.get("status"), entry.get("commit")
        if status not in ("in-progress", "merged"):
            continue
        if status == "in-progress":
            # never actually confirmed merged — always demote back to pending
            entry["status"] = "pending"
            changed = True
            print(f"{tid}: in-progress with no confirmed merge -> pending (re-run)")
            append_journal(args.run_dir, {"ticket_id": tid, "status": "pending",
                                          "commit": None, "reviewer": None,
                                          "note": "reconcile: no confirmed merge"})
            continue
        if not commit:
            entry["status"] = "pending"
            changed = True
            print(f"{tid}: merged but no recorded commit -> pending (re-run)")
            append_journal(args.run_dir, {"ticket_id": tid, "status": "pending",
                                          "commit": None, "reviewer": None,
                                          "note": "reconcile: merged without a commit"})
            continue
        res = _git(args.repo, "merge-base", "--is-ancestor", commit, args.integration_branch)
        if res.returncode != 0:
            entry["status"] = "pending"
            changed = True
            print(f"{tid}: commit {commit[:8]} not on {args.integration_branch} -> pending (re-run)")
            append_journal(args.run_dir, {"ticket_id": tid, "status": "pending",
                                          "commit": None, "reviewer": None,
                                          "note": f"reconcile: {commit[:8]} not on {args.integration_branch}"})
    if changed:
        atomic_write_json(_state_path(args.run_dir), state)
    else:
        print("state matches git ancestry, nothing to reconcile")
    return 0


def build_parser():
    p = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--selftest", action="store_true")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("init")
    s.add_argument("run_dir")
    s.add_argument("ticket_ids", nargs="+")
    s.add_argument("--work", help="worktree holding the integration branch")
    s.add_argument("--integration-branch")
    s.add_argument("--default-ref")
    s.add_argument("--base", help="default branch OID when the run started")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("lock")
    s.add_argument("run_dir")
    s.add_argument("--stale-hours", type=float, default=6.0)
    s.set_defaults(func=cmd_lock)

    s = sub.add_parser("unlock")
    s.add_argument("run_dir")
    s.add_argument("--token", help="the supervisor's lock token (default: $DRIVER_LOCK_TOKEN)")
    s.set_defaults(func=cmd_unlock)

    s = sub.add_parser("set-status")
    s.add_argument("run_dir")
    s.add_argument("ticket_id")
    s.add_argument("status")
    s.add_argument("--commit")
    s.add_argument("--reviewer")
    s.set_defaults(func=cmd_set_status)

    s = sub.add_parser("note", help="journal a phase record that is not a status change")
    s.add_argument("run_dir")
    s.add_argument("ticket_id")
    s.add_argument("phase")
    s.add_argument("text", nargs="?")
    s.add_argument("--text-file", help="read the note text from this file (background mode: "
                   "untrusted text never passes through a shell)")
    s.set_defaults(func=cmd_note)

    s = sub.add_parser("env", help="print the run's identity as shell assignments")
    s.add_argument("run_dir")
    s.set_defaults(func=cmd_env)

    s = sub.add_parser("link-env", help="symlink the main checkout's untracked .env files "
                       "into a run or ticket worktree")
    s.add_argument("worktree")
    s.add_argument("--from", dest="source", help="checkout to link from (default: the main one)")
    s.set_defaults(func=cmd_link_env)

    s = sub.add_parser("get-status")
    s.add_argument("run_dir")
    s.add_argument("ticket_id")
    s.set_defaults(func=cmd_get_status)

    s = sub.add_parser("summary")
    s.add_argument("run_dir")
    s.set_defaults(func=cmd_summary)

    s = sub.add_parser("progress", help="one-line progress + ETA; exit 3 when the run is not live")
    s.add_argument("run_dir")
    s.add_argument("--label", default="", help="e.g. '<repo> driver, <run label>'")
    s.add_argument("--owner", help="exit 3 unless this acquisition token still owns the lock "
                   "(value from --owner-only; a stale resumed lock's token never matches)")
    s.add_argument("--owner-only", action="store_true", help="print the lock's acquisition "
                   "token ('started' timestamp), or 'none' if owner.json predates it")
    s.set_defaults(func=cmd_progress)

    s = sub.add_parser("heartbeat", help="background mode: journal a progress note every "
                       "interval until the lock is released or changes owner")
    s.add_argument("run_dir")
    s.add_argument("--owner", required=True, help="acquisition token from progress --owner-only")
    s.add_argument("--label", default="")
    s.add_argument("--label-file", help="read the label from this file (overrides --label)")
    s.add_argument("--interval", type=float, help="seconds (default $DRIVER_NOTE_INTERVAL or 900)")
    s.set_defaults(func=cmd_heartbeat)

    s = sub.add_parser("finish", help="background mode: write finished.json from state, "
                       "the journal's finding/needs notes and programme-run.json's attempt")
    s.add_argument("run_dir")
    s.set_defaults(func=cmd_finish)

    s = sub.add_parser("with-lock", help="run a command holding a repo-wide lock")
    s.add_argument("name")
    s.add_argument("--repo", default=".")
    s.add_argument("--wait", type=float, default=0.0,
                   help="seconds to wait for the lock (default: fail immediately)")
    s.set_defaults(func=cmd_with_lock, command=[])

    s = sub.add_parser("claim-tickets", help="markdown tracker: lease a run's whole ticket "
                       "set, all or none")
    s.add_argument("tickets", nargs="+")
    s.add_argument("--repo", default=".")
    s.add_argument("--run-id", required=True)
    s.add_argument("--run-dir", required=True)
    s.add_argument("--branch", required=True, help="the run's integration branch")
    s.add_argument("--token", help="default: $DRIVER_LOCK_TOKEN, else the run lock's token")
    s.add_argument("--wait", type=float, default=30.0)
    s.set_defaults(func=cmd_claim_tickets)

    s = sub.add_parser("release-tickets", help="markdown tracker: free a landed or abandoned "
                       "run's leases")
    s.add_argument("tickets", nargs="*", help="with --abandon: only these (default: all)")
    s.add_argument("--repo", default=".")
    s.add_argument("--run-id")
    s.add_argument("--landed", metavar="SHA", help="free all of --run-id's leases once SHA is on --target")
    s.add_argument("--target", help="the branch the run landed on")
    s.add_argument("--abandon", metavar="RUN_ID")
    s.add_argument("--wait", type=float, default=30.0)
    s.set_defaults(func=cmd_release_tickets)

    s = sub.add_parser("leases", help="markdown tracker: print every lease")
    s.add_argument("--repo", default=".")
    s.set_defaults(func=cmd_leases)

    s = sub.add_parser("land", help="gate a candidate merge, then advance the target by CAS")
    s.add_argument("--work", required=True, help="worktree to build the candidate in")
    s.add_argument("--target", required=True, help="branch to advance (never tested directly)")
    s.add_argument("--source", required=True, help="branch to merge in")
    s.add_argument("--gate", help="shell command to run on the candidate")
    s.add_argument("--message")
    s.add_argument("--run-dir")
    s.add_argument("--ticket-id")
    s.add_argument("--wait", type=float, default=0.0,
                   help="seconds to wait for the landing lock")
    s.add_argument("--no-lock", action="store_true",
                   help="skip the landing lock (tests only)")
    s.add_argument("--require-mutation-check", action="store_true",
                   help="refuse (exit 7) a Stryker-pilot branch with no mutate-diff log row")
    s.set_defaults(func=cmd_land)

    s = sub.add_parser("reconcile")
    s.add_argument("run_dir")
    s.add_argument("--repo", required=True)
    s.add_argument("--integration-branch", required=True)
    s.set_defaults(func=cmd_reconcile)

    return p


def _fixture_repo(path):
    """A tiny git repo: main with one file, plus a `feature` branch on top."""
    subprocess.run(["git", "init", "-q", "-b", "main", path], check=True)
    for k, v in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        subprocess.run(["git", "-C", path, "config", k, v], check=True)
    with open(os.path.join(path, "a.txt"), "w") as f:
        f.write("base\n")
    subprocess.run(["git", "-C", path, "add", "."], check=True)
    subprocess.run(["git", "-C", path, "commit", "-q", "-m", "init"], check=True)
    subprocess.run(["git", "-C", path, "switch", "-q", "-c", "feature"], check=True)
    with open(os.path.join(path, "b.txt"), "w") as f:
        f.write("feature\n")
    subprocess.run(["git", "-C", path, "add", "."], check=True)
    subprocess.run(["git", "-C", path, "commit", "-q", "-m", "feature"], check=True)
    subprocess.run(["git", "-C", path, "switch", "-q", "main"], check=True)


def _worktrees(repo):
    res = _git(repo, "worktree", "list", "--porcelain")
    return [line for line in res.stdout.splitlines() if line.startswith("worktree ")]


def _land(repo, gate="true", source="feature", target="main", run_dir=None):
    return cmd_land(argparse.Namespace(work=repo, target=target, source=source,
                                       gate=gate, message=None, run_dir=run_dir,
                                       ticket_id="t1"))


def selftest_leases():
    """Area C: markdown-tracker claims are leases outside tracked files."""
    import tempfile as tf
    me = os.path.abspath(__file__)

    def ds(*a, cwd=None):
        return subprocess.run([sys.executable, me, *a], capture_output=True, text=True, cwd=cwd)

    def leases(repo):
        return json.loads(ds("leases", "--repo", repo).stdout)

    # (mt0) DRIVER_CLAIMS_DIR moves the lease file; without it the file is in the common git dir.
    with tf.TemporaryDirectory() as repo, tf.TemporaryDirectory() as alt:
        _fixture_repo(repo)
        assert _claims_paths(repo)[0] == os.path.join(_git_common_dir(repo), "driver-claims.json")
        os.environ["DRIVER_CLAIMS_DIR"] = alt
        try:
            assert _claims_paths(repo) == (os.path.join(alt, "driver-claims.json"),
                                           os.path.join(alt, "driver-claims.lock"))
        finally:
            os.environ.pop("DRIVER_CLAIMS_DIR", None)
    print("ok: (mt0) the lease root is the common git dir, overridable by DRIVER_CLAIMS_DIR")

    # (mt1) two concurrent overlapping claims: exactly one wins, the loser holds nothing.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        _, lock = _claims_paths(repo)
        gate = _flock(repo, "driver-claims", 0, path=lock)  # hold the lock so both start waiting
        a = subprocess.Popen([sys.executable, me, "claim-tickets", "t1", "t2", "--repo", repo,
                              "--run-id", "ra", "--run-dir", "/x/ra", "--branch", "driver/ra",
                              "--token", "ka", "--wait", "20"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        b = subprocess.Popen([sys.executable, me, "claim-tickets", "t2", "t3", "--repo", repo,
                              "--run-id", "rb", "--run-dir", "/x/rb", "--branch", "driver/rb",
                              "--token", "kb", "--wait", "20"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.5)
        gate.close()
        rcs = {"ra": a.wait(timeout=30), "rb": b.wait(timeout=30)}
        assert sorted(rcs.values()) == [0, 1], rcs
        winner = "ra" if rcs["ra"] == 0 else "rb"
        held = leases(repo)
        assert {lease["run_id"] for lease in held.values()} == {winner}, held
        assert set(held) == ({"t1", "t2"} if winner == "ra" else {"t2", "t3"})
        lease = held["t2"]
        assert lease["branch"] == f"driver/{winner}" and lease["run_dir"] == f"/x/{winner}"
        assert lease["token"] == ("ka" if winner == "ra" else "kb") and lease["ts"]
        # the winner claiming again (a resume) is fine; the loser still gets nothing
        assert ds("claim-tickets", *sorted(held), "--repo", repo, "--run-id", winner,
                  "--run-dir", f"/x/{winner}", "--branch", f"driver/{winner}").returncode == 0
    print("ok: (mt1) concurrent overlapping claim-tickets: one winner, the loser holds nothing")

    # (mt2) a lease survives unlock; (mt3) it is released only after the run lands; (mt4) abandon.
    with tf.TemporaryDirectory() as repo, tf.TemporaryDirectory() as run_dir:
        _fixture_repo(repo)
        subprocess.run(["git", "-C", repo, "branch", "driver/ra", "feature"], check=True)
        os.environ["DRIVER_OWNER_PID"] = str(os.getpid())
        try:
            assert cmd_lock(argparse.Namespace(run_dir=run_dir, stale_hours=6.0)) == 0
            assert ds("claim-tickets", "t1", "t2", "--repo", repo, "--run-id", "ra",
                      "--run-dir", run_dir, "--branch", "driver/ra").returncode == 0
            with open(os.path.join(_lock_dir(run_dir), "owner.json")) as f:
                assert leases(repo)["t1"]["token"] == str(json.load(f)["started"])
            assert cmd_unlock(argparse.Namespace(run_dir=run_dir, token=None)) == 0
        finally:
            os.environ.pop("DRIVER_OWNER_PID", None)
        assert set(leases(repo)) == {"t1", "t2"}
        assert ds("claim-tickets", "t2", "--repo", repo, "--run-id", "rb", "--run-dir", "/x",
                  "--branch", "driver/rb").returncode == 1
        print("ok: (mt2) a lease survives unlock and still refuses another run")
        tip = _rev(repo, "driver/ra")
        r = ds("release-tickets", "--repo", repo, "--run-id", "ra", "--landed", tip, "--target", "main")
        assert r.returncode == 1 and set(leases(repo)) == {"t1", "t2"}, r.stderr
        assert ds("release-tickets", "--repo", repo, "--run-id", "ra").returncode == 2
        subprocess.run(["git", "-C", repo, "merge", "-q", "--ff-only", "driver/ra"], check=True)
        subprocess.run(["git", "-C", repo, "branch", "-D", "-q", "driver/ra"], check=True)  # pruned
        r = ds("release-tickets", "--repo", repo, "--run-id", "ra", "--landed", tip, "--target", "main")
        assert r.returncode == 0 and json.loads(r.stdout) == ["t1", "t2"] and leases(repo) == {}
        print("ok: (mt3) released only once the landed sha is on the target, branch pruned or not")
        assert ds("claim-tickets", "t3", "t4", "t5", "--repo", repo, "--run-id", "rc",
                  "--run-dir", "/x", "--branch", "driver/rc").returncode == 0
        assert ds("claim-tickets", "t6", "--repo", repo, "--run-id", "rd",
                  "--run-dir", "/y", "--branch", "driver/rd").returncode == 0
        r = ds("release-tickets", "--repo", repo, "--abandon", "rc", "t4")
        assert json.loads(r.stdout) == ["t4"] and set(leases(repo)) == {"t3", "t5", "t6"}
        r = ds("release-tickets", "--repo", repo, "--abandon", "rc")
        assert json.loads(r.stdout) == ["t3", "t5"] and set(leases(repo)) == {"t6"}
        print("ok: (mt4) --abandon frees the named tickets, or all of the run's, never another run's")

    # (mt5) fixture: two runs in one markdown-tracker repo both complete, and the main checkout
    # stays clean. The status line changes only on each run's branches, in the landing commit.
    with tf.TemporaryDirectory() as base:
        repo = os.path.join(base, "repo")
        _fixture_repo(repo)
        issues = os.path.join(repo, ".scratch", "feat", "issues")
        os.makedirs(issues)
        for n in ("01", "02", "03"):
            with open(os.path.join(issues, f"{n}.md"), "w") as f:
                f.write(f"# Ticket {n}\n\nstatus: ready-for-agent\n")
        with open(os.path.join(repo, ".gitignore"), "w") as f:
            f.write(".scratch/driver-runs/\n")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "tickets"], check=True)
        runs = {"ra": ["01", "02"], "rb": ["03"]}
        works = {}
        for rid, tickets in runs.items():
            run_dir = os.path.join(repo, ".scratch", "driver-runs", rid)
            os.makedirs(run_dir)
            works[rid] = work = os.path.join(base, f"driver-{rid}")
            subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "-b", f"driver/{rid}",
                            work, "main"], check=True)
            assert ds("claim-tickets", *tickets, "--repo", repo, "--run-id", rid, "--run-dir",
                      run_dir, "--branch", f"driver/{rid}").returncode == 0
        # a third run overlapping both gets nothing
        assert ds("claim-tickets", "02", "03", "--repo", repo, "--run-id", "rc", "--run-dir", "/x",
                  "--branch", "driver/rc").returncode == 1
        for rid, tickets in runs.items():  # runs interleave: both build before either lands
            for n in tickets:
                tw = os.path.join(base, f"t-{n}")
                subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "-b", f"t{n}", tw,
                                f"driver/{rid}"], check=True)
                with open(os.path.join(tw, f"code{n}.txt"), "w") as f:
                    f.write(n)
                tf_ = os.path.join(tw, ".scratch", "feat", "issues", f"{n}.md")
                with open(tf_) as f:
                    body = f.read().replace("status: ready-for-agent", "status: done")
                with open(tf_, "w") as f:
                    f.write(body)
                subprocess.run(["git", "-C", tw, "add", "."], check=True)
                subprocess.run(["git", "-C", tw, "commit", "-q", "-m", f"ticket {n}"], check=True)
                r = ds("land", "--work", works[rid], "--target", f"driver/{rid}", "--source", f"t{n}",
                       "--gate", "true", "--wait", "30")
                assert r.returncode == 0, r.stderr
        for rid in runs:  # /merge lands each driver branch, then makes its release call
            r = ds("land", "--work", repo, "--target", "main", "--source", f"driver/{rid}",
                   "--gate", "true", "--wait", "30")
            assert r.returncode == 0, r.stderr
            r = ds("release-tickets", "--repo", repo, "--run-id", rid, "--landed",
                   _rev(repo, "main"), "--target", "main")
            assert r.returncode == 0, r.stderr
        assert leases(repo) == {}
        for n in ("01", "02", "03"):
            with open(os.path.join(issues, f"{n}.md")) as f:
                assert "status: done" in f.read(), n
        porcelain = _git(repo, "status", "--porcelain").stdout
        assert porcelain == "", porcelain
    print("ok: (mt5) fixture: two markdown-tracker runs both land; main checkout porcelain is empty")


def selftest_land():
    import tempfile as tf

    # Every non-ci-gate gate below runs under a stub heavy-job that logs and runs it,
    # so the selftest never queues for a real slot.
    global HEAVY_JOB
    stub_dir = tf.TemporaryDirectory()
    HEAVY_JOB = os.path.join(stub_dir.name, "heavy-job")
    stub_log = os.path.join(stub_dir.name, "calls")
    with open(HEAVY_JOB, "w") as f:
        f.write(f'#!/bin/sh\necho "$*" >> "{stub_log}"\nshift 2\nexec "$@"\n')
    os.chmod(HEAVY_JOB, 0o755)

    # (w) the wrap rule: ci-gate --gate-only and `true` run bare, anything else is slotted.
    assert _gate_argv("bash scripts/ci-gate.sh --gate-only")[0] == "/bin/sh"
    assert _gate_argv("true")[0] == "/bin/sh"
    assert _gate_argv("pnpm test")[:3] == [HEAVY_JOB, "run", "--"]
    assert _gate_argv("FOO=1 BAR=x scripts/ci-gate.sh --gate-only")[0] == "/bin/sh"
    for combined in ("scripts/ci-gate.sh --gate-only && pnpm build",
                     "pnpm build; scripts/ci-gate.sh --gate-only",
                     "echo x # ci-gate.sh --gate-only",
                     "scripts/ci-gate.sh --gate-only --extra"):
        assert _gate_argv(combined)[0] == HEAVY_JOB, combined
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        assert _land(repo, gate="test -f b.txt") == LAND_OK
        assert open(stub_log).read() == "run -- /bin/sh -c test -f b.txt\n"
    print("ok: (w) a plain gate holds a heavy-job slot; ci-gate --gate-only slots itself")

    # (s) ci-gate's skip line is journalled.
    with tf.TemporaryDirectory() as repo, tf.TemporaryDirectory() as run_dir:
        _fixture_repo(repo)
        open(_journal_path(run_dir), "a").close()
        gate = "echo 'ci-gate: skip, matched abc differs only in README.md' # ci-gate.sh --gate-only"
        assert _land(repo, gate=gate, run_dir=run_dir) == LAND_OK
        rows = [json.loads(line) for line in open(_journal_path(run_dir))]
        assert [r["phase"] for r in rows] == ["candidate", "gate-skip", "gated", "landed"], rows
        assert rows[1]["line"].endswith("differs only in README.md"), rows[1]
    print("ok: (s) a gate that ci-gate skipped is journalled as gate-skip")

    # (u) the candidate's pnpm lockfile is compared with the lockfile pnpm recorded at
    # install (node_modules/.pnpm/lock.yaml), never with --work's HEAD: land fast-forwards
    # --work without reinstalling, so HEAD can be ahead of what is installed.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        with open(os.path.join(repo, ".gitignore"), "w") as f:
            f.write("node_modules/\n")
        for branch, text in (("main", "lock: 2\n"), ("feature", "lock: 2\n")):
            subprocess.run(["git", "-C", repo, "switch", "-q", branch], check=True)
            with open(os.path.join(repo, "pnpm-lock.yaml"), "w") as f:
                f.write(text)
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "lock"], check=True)
        subprocess.run(["git", "-C", repo, "switch", "-q", "main"], check=True)
        cand = os.path.join(repo, ".git", "cand")
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "--detach", cand, "feature"],
                       check=True)
        assert _pnpm_fresh(repo, cand) == [""], "no install record: fresh, never equal"
        record = os.path.join(repo, "node_modules", ".pnpm", "lock.yaml")
        os.makedirs(os.path.dirname(record))
        with open(record, "w") as f:
            f.write("lock: 1\n")  # installed from an older lockfile than HEAD's
        assert _pnpm_fresh(repo, cand) == [""], "HEAD matches but the install does not"
        with open(record, "w") as f:
            f.write("lock: 2\n")
        assert _pnpm_fresh(repo, cand) == [], "install record matches: link"
        assert _link_shared(repo, cand, node_modules=False) == []
        assert not os.path.lexists(os.path.join(cand, "node_modules"))
        # (u1) link-env puts the main checkout's untracked .env.local into a worktree and keeps
        # an existing link.
        with open(os.path.join(repo, ".env.local"), "w") as f:
            f.write("K=v\n")
        with open(os.path.join(repo, ".git", "info", "exclude"), "a") as f:
            f.write(".env.local\n")
        envwt = os.path.join(repo, ".git", "envwt")
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "--detach", envwt, "feature"],
                       check=True)
        assert cmd_link_env(argparse.Namespace(worktree=envwt, source=None)) == 0
        assert os.path.islink(os.path.join(envwt, ".env.local"))
        assert os.path.realpath(os.path.join(envwt, ".env.local")) == \
            os.path.realpath(os.path.join(repo, ".env.local"))
        assert _link_shared(repo, envwt, node_modules=False) == [], "an existing link is kept"
        with open(os.path.join(repo, ".env.unignored"), "w") as f:
            f.write("K=v\n")
        assert cmd_link_env(argparse.Namespace(worktree=envwt, source=None)) == 0
        assert not os.path.lexists(os.path.join(envwt, ".env.unignored")), "never link an unignored file"
        os.unlink(os.path.join(repo, ".env.unignored"))
        os.unlink(os.path.join(repo, ".env.local"))
        print("ok: (u1) link-env links the main checkout's untracked env files into a worktree")
    print("ok: (u) the lockfile is compared with what node_modules was installed from")

    # (u2) a fresh install links no node_modules at any depth, so the root install
    # cannot write through a nested link into --work.
    stub_pnpm = os.path.join(stub_dir.name, "pnpm")
    with open(stub_pnpm, "w") as f:
        f.write("#!/bin/sh\nexit 0\n")
    os.chmod(stub_pnpm, 0o755)
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        os.makedirs(os.path.join(repo, "packages", "a"))
        for rel, text in ((".gitignore", "node_modules/\n"), ("package.json", "{}\n"),
                          ("packages/a/package.json", "{}\n"), ("pnpm-lock.yaml", "lock: 1\n")):
            with open(os.path.join(repo, rel), "w") as f:
                f.write(text)
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "pnpm"], check=True)
        os.makedirs(os.path.join(repo, "node_modules", "x"))
        os.makedirs(os.path.join(repo, "packages", "a", "node_modules", "y"))
        old_path = os.environ["PATH"]
        os.environ["PATH"] = stub_dir.name + os.pathsep + old_path
        try:
            gate = "! test -L node_modules && ! test -L packages/a/node_modules"
            assert _land(repo, gate=gate) == LAND_OK, "a nested node_modules was linked"
        finally:
            os.environ["PATH"] = old_path
    print("ok: (u2) a fresh pnpm install links no node_modules at any depth")

    # (u3) only a nested lockfile changed, but the root lockfile is untouched: any dir
    # being fresh must still install the root too, not just the dir that triggered it,
    # or the gate worktree ends up with no root node_modules at all (a false red).
    install_log = os.path.join(stub_dir.name, "u3-installs.log")
    stub_pnpm_log = os.path.join(stub_dir.name, "pnpm")
    with open(stub_pnpm_log, "w") as f:
        f.write(f'#!/bin/sh\necho "$PWD" >> {install_log}\nexit 0\n')
    os.chmod(stub_pnpm_log, 0o755)
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        os.makedirs(os.path.join(repo, "packages", "a"))
        with open(os.path.join(repo, ".gitignore"), "w") as f:
            f.write("node_modules/\n")
        for rel, text in (("package.json", "{}\n"), ("packages/a/package.json", "{}\n"),
                          ("pnpm-lock.yaml", "lock: 1\n"), ("packages/a/pnpm-lock.yaml", "lock: 1\n")):
            with open(os.path.join(repo, rel), "w") as f:
                f.write(text)
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "lockfiles on main"], check=True)
        # Bring the (identical) lockfiles onto feature too, then move only the sub-package's.
        subprocess.run(["git", "-C", repo, "switch", "-q", "feature"], check=True)
        subprocess.run(["git", "-C", repo, "merge", "-q", "--no-edit", "main"], check=True)
        with open(os.path.join(repo, "packages", "a", "pnpm-lock.yaml"), "w") as f:
            f.write("lock: 2\n")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "bump sub lock"], check=True)
        subprocess.run(["git", "-C", repo, "switch", "-q", "main"], check=True)
        # Record the root install as matching HEAD, so the root alone is never "fresh" —
        # only packages/a is, because its lockfile moves between main and feature.
        record = os.path.join(repo, "node_modules", ".pnpm", "lock.yaml")
        os.makedirs(os.path.dirname(record))
        with open(record, "w") as f:
            f.write("lock: 1\n")
        old_path = os.environ["PATH"]
        os.environ["PATH"] = stub_dir.name + os.pathsep + old_path
        try:
            assert _land(repo) == LAND_OK
        finally:
            os.environ["PATH"] = old_path
        # The gate worktree's absolute path varies per run; only the tail after it matters.
        tails = {("packages/a" if line.endswith(os.path.join("packages", "a")) else "root")
                 for line in open(install_log).read().splitlines()}
        assert tails == {"root", "packages/a"}, (
            f"expected pnpm install in both the root and packages/a, got {tails}")
    print("ok: (u3) any fresh lockfile dir installs every dir with a lockfile, root included")

    # (d) a red gate leaves the target exactly where it was.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        before = _rev(repo, "main")
        with open(os.path.join(repo, "note.md"), "w") as f:
            f.write("another thread's note\n")
        assert _land(repo, gate="exit 1") == LAND_GATE_RED
        assert _rev(repo, "main") == before
        assert _rev(repo, "HEAD") == before, "--work is untouched"
        assert _rev(repo, "feature") is not None, "the ticket branch survives for inspection"
        assert open(os.path.join(repo, "note.md")).read() == "another thread's note\n"
        assert _checked_out(repo, "main") and len(_worktrees(repo)) == 1, "temp worktree left"
    print("ok: (d) a ticket that fails its gate never reaches the target branch")

    # (e) a conflicting merge aborts and leaves no half-merged worktree.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        for branch, text in (("main", "mine\n"), ("feature", "theirs\n")):
            subprocess.run(["git", "-C", repo, "switch", "-q", branch], check=True)
            with open(os.path.join(repo, "c.txt"), "w") as f:
                f.write(text)
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-q", "-m", f"c on {branch}"], check=True)
        subprocess.run(["git", "-C", repo, "switch", "-q", "main"], check=True)
        before = _rev(repo, "main")
        assert _land(repo) == LAND_CONFLICT
        assert _rev(repo, "main") == before
        assert _is_clean(repo), "no unresolved merge left behind"
    print("ok: (e) a conflicting ticket aborts cleanly and the target is untouched")

    # (f) the target moving during the gate is caught by compare-and-swap.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        subprocess.run(["git", "-C", repo, "switch", "-q", "-c", "sneak"], check=True)
        with open(os.path.join(repo, "d.txt"), "w") as f:
            f.write("sneak\n")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "sneak"], check=True)
        sneak = _rev(repo, "sneak")
        subprocess.run(["git", "-C", repo, "switch", "-q", "main"], check=True)
        rc = _land(repo, gate=f"git update-ref refs/heads/main {sneak}")
        assert rc == LAND_MOVED, rc
        assert _rev(repo, "main") == sneak, "the other writer's commit stands, ours does not"
    print("ok: (f) a target that moved during the gate refuses the landing")

    # (g) a gate that writes to the tree it tested lands nothing.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        before = _rev(repo, "main")
        assert _land(repo, gate="echo dirty >> a.txt") == LAND_GATE_RED
        assert _rev(repo, "main") == before
    print("ok: (g) a gate that modifies the tree it tested lands nothing")

    # (h) the happy path: the target ends at the exact commit that was gated.
    with tf.TemporaryDirectory() as repo, tf.TemporaryDirectory() as run_dir:
        _fixture_repo(repo)
        os.makedirs(os.path.join(run_dir, "handoffs"))
        open(_journal_path(run_dir), "a").close()
        assert _land(repo, gate="test -f b.txt", run_dir=run_dir) == LAND_OK
        head = _rev(repo, "main")
        assert _rev(repo, "HEAD") == head
        assert subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor",
                               "feature", "main"]).returncode == 0
        phases = [json.loads(line)["phase"] for line in open(_journal_path(run_dir))]
        assert phases == ["candidate", "gated", "landed"], phases
    print("ok: (h) a green ticket lands the exact commit the gate ran on")

    # (l) an unrelated uncommitted file in --work does not block, and survives.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        before = _rev(repo, "main")
        with open(os.path.join(repo, "a.txt"), "a") as f:
            f.write("uncommitted\n")
        with open(os.path.join(repo, "note.md"), "w") as f:
            f.write("untracked\n")
        assert _land(repo, gate="test -f b.txt") == LAND_OK
        assert _rev(repo, "main") != before and _rev(repo, "HEAD") == _rev(repo, "main")
        assert open(os.path.join(repo, "a.txt")).read() == "base\nuncommitted\n"
        assert open(os.path.join(repo, "note.md")).read() == "untracked\n"
        assert os.path.exists(os.path.join(repo, "b.txt")), "--work got the landed files"
        assert len(_worktrees(repo)) == 1, "temp worktree left"
    print("ok: (l) an unrelated uncommitted file in --work neither blocks nor gets touched")

    # (l4) the gate sees --work's gitignored node_modules and .env.local, via links
    # that leave with the temp worktree.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        with open(os.path.join(repo, ".gitignore"), "w") as f:
            f.write("node_modules/\n.env.local\n")
        with open(os.path.join(repo, "package.json"), "w") as f:
            f.write("{}\n")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "node"], check=True)
        os.makedirs(os.path.join(repo, "node_modules", "x"))
        with open(os.path.join(repo, ".env.local"), "w") as f:
            f.write("SECRET=1\n")
        gate = ("test -d node_modules/x && test -f .env.local && pwd > \"$TMPDIR_PROBE\" && "
                "test \"$CI_GATE_IGNORE_UNTRACKED\" = \"$(printf 'node_modules\\n.env.local')\" && "
                "test \"$pnpm_config_verify_deps_before_run\" = false")
        probe = os.path.join(repo, ".git", "probe")
        os.environ["TMPDIR_PROBE"] = probe
        try:
            assert _land(repo, gate=gate) == LAND_OK
        finally:
            del os.environ["TMPDIR_PROBE"]
        gated = open(probe).read().strip()
        assert gated != os.path.realpath(repo) and not os.path.lexists(gated), "temp worktree left"
        assert len(_worktrees(repo)) == 1, "temp worktree left"
        assert os.path.isdir(os.path.join(repo, "node_modules", "x")), "shared deps untouched"
        assert open(os.path.join(repo, ".env.local")).read() == "SECRET=1\n"
    print("ok: (l4) the gate worktree borrows node_modules and .env.local, then drops them,"
          " and is told both links are not dirt")

    # (l2) a dirty file in --work that the merge changes stops the landing.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        before = _rev(repo, "main")
        with open(os.path.join(repo, "b.txt"), "w") as f:
            f.write("mine\n")
        assert _land(repo) == LAND_BLOCKED
        assert _rev(repo, "main") == before
        assert open(os.path.join(repo, "b.txt")).read() == "mine\n"
        assert len(_worktrees(repo)) == 1, "temp worktree left"
    assert _overwritten_files("error: ...overwritten by merge:\n\tb.txt\nPlease move") \
        == ["b.txt"]
    print("ok: (l2) a dirty file the landing would overwrite stops it (exit 6)")

    # (l5) an ignored file in --work at a path the source starts tracking stops it.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        with open(os.path.join(repo, ".gitignore"), "w") as f:
            f.write("config.local\n")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "ignore"], check=True)
        subprocess.run(["git", "-C", repo, "switch", "-q", "feature"], check=True)
        with open(os.path.join(repo, "config.local"), "w") as f:
            f.write("tracked\n")
        subprocess.run(["git", "-C", repo, "add", "-f", "config.local"], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "track"], check=True)
        subprocess.run(["git", "-C", repo, "switch", "-q", "main"], check=True)
        with open(os.path.join(repo, "config.local"), "w") as f:
            f.write("SECRET=mine\n")
        before = _rev(repo, "main")
        assert _land(repo) == LAND_BLOCKED
        assert _rev(repo, "main") == before
        assert open(os.path.join(repo, "config.local")).read() == "SECRET=mine\n"
    print("ok: (l5) an ignored local file the landing would overwrite stops it (exit 6)")

    # (l6) merge.autoStash=true does not stash a dirty overlapping file past the refusal.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        subprocess.run(["git", "-C", repo, "config", "merge.autoStash", "true"], check=True)
        before = _rev(repo, "main")
        with open(os.path.join(repo, "b.txt"), "w") as f:
            f.write("mine\n")
        assert _land(repo) == LAND_BLOCKED
        assert _rev(repo, "main") == before
        assert open(os.path.join(repo, "b.txt")).read() == "mine\n"
        assert not _git(repo, "stash", "list").stdout.strip(), "a stash entry was left"
    print("ok: (l6) merge.autoStash=true still refuses (exit 6) and leaves no stash")

    # (l7) an untracked .env.local the source starts tracking is not linked over:
    # the gate sees the tracked version.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        subprocess.run(["git", "-C", repo, "switch", "-q", "feature"], check=True)
        with open(os.path.join(repo, ".env.local"), "w") as f:
            f.write("TRACKED=1\n")
        subprocess.run(["git", "-C", repo, "add", ".env.local"], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "track env"], check=True)
        subprocess.run(["git", "-C", repo, "switch", "-q", "-c", "side", "main"], check=True)
        with open(os.path.join(repo, ".env.local"), "w") as f:
            f.write("LOCAL=1\n")
        gate = "test ! -L .env.local && grep -q TRACKED=1 .env.local"
        assert _land(repo, gate=gate) == LAND_OK
        assert subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor",
                               "feature", "main"]).returncode == 0
        assert open(os.path.join(repo, ".env.local")).read() == "LOCAL=1\n"
    print("ok: (l7) a path the source starts tracking is never shadowed by a link")

    # (l3) a target checked out nowhere lands by compare-and-swap.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        subprocess.run(["git", "-C", repo, "switch", "-q", "-c", "side"], check=True)
        before = _rev(repo, "main")
        assert not _checked_out(repo, "main")
        assert _land(repo) == LAND_OK
        assert _rev(repo, "main") != before
        assert subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor",
                               "feature", "main"]).returncode == 0
        assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "side"
    print("ok: (l3) a target checked out nowhere lands via update-ref")

    # (m) no gate, no landing.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        before = _rev(repo, "main")
        assert _land(repo, gate=None) == 2
        assert _land(repo, gate="  ") == 2
        assert _rev(repo, "main") == before
    print("ok: (m) a landing with no gate is refused, not waved through")

    # (n) a landing phase record must not overwrite a ticket's status on replay.
    with tf.TemporaryDirectory() as run_dir:
        os.makedirs(os.path.join(run_dir, "handoffs"))
        open(_journal_path(run_dir), "a").close()
        append_journal(run_dir, {"ticket_id": "t1", "status": "in-progress",
                                 "commit": None, "reviewer": None})
        append_journal(run_dir, {"ticket_id": "t1", "phase": "candidate",
                                 "target": "driver/x", "base": "aaa", "candidate": "bbb"})
        state = load_state(run_dir)
        assert state["t1"]["status"] == "in-progress", state
    print("ok: (n) a landing phase record leaves the ticket's status alone")

    # (o) a gate that writes to the target AND fails is called out, not hidden.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        subprocess.run(["git", "-C", repo, "switch", "-q", "-c", "sneak"], check=True)
        with open(os.path.join(repo, "e.txt"), "w") as f:
            f.write("sneak\n")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "sneak"], check=True)
        sneak = _rev(repo, "sneak")
        subprocess.run(["git", "-C", repo, "switch", "-q", "main"], check=True)
        rc = _land(repo, gate=f"git update-ref refs/heads/main {sneak}; false")
        assert rc == LAND_GATE_RED, rc
        assert _rev(repo, "main") == sneak, "our candidate did not land"
    print("ok: (o) a red gate that moved the target lands nothing and says so")

    # (p) run metadata is not a ticket, and reconcile leaves it alone.
    with tf.TemporaryDirectory() as repo, tf.TemporaryDirectory() as run_dir:
        _fixture_repo(repo)
        cmd_init(argparse.Namespace(run_dir=run_dir, ticket_ids=["t1"], work=repo,
                                    integration_branch="driver/x", default_ref="main",
                                    base=_rev(repo, "main")))
        cmd_reconcile(argparse.Namespace(run_dir=run_dir, repo=repo,
                                         integration_branch="main"))
        state = load_state(run_dir)
        assert state[RUN_KEY]["integration_branch"] == "driver/x", state
        assert state["t1"]["status"] == "pending", state
    print("ok: (p) run metadata survives init and reconcile without posing as a ticket")

    # (q) a landing records what it shares with another run, and lands anyway.
    with tf.TemporaryDirectory() as repo, tf.TemporaryDirectory() as run_dir, \
            tf.TemporaryDirectory() as wt_parent:
        _fixture_repo(repo)
        os.makedirs(os.path.join(run_dir, "handoffs"))
        open(_journal_path(run_dir), "a").close()
        for branch in ("driver/other", "driver/mine"):
            subprocess.run(["git", "-C", repo, "switch", "-q", "-c", branch, "main"], check=True)
            with open(os.path.join(repo, "shared.txt"), "w") as f:
                f.write(branch + "\n")
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-q", "-m", f"touch shared on {branch}"],
                           check=True)
        # the other run is live only while it still has a worktree
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q",
                        os.path.join(wt_parent, "other"), "driver/other"], check=True)
        subprocess.run(["git", "-C", repo, "switch", "-q", "-c", "ticket", "driver/mine"],
                       check=True)
        with open(os.path.join(repo, "shared.txt"), "a") as f:
            f.write("ticket\n")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "ticket work"], check=True)
        subprocess.run(["git", "-C", repo, "switch", "-q", "driver/mine"], check=True)
        assert _land(repo, source="ticket", target="driver/mine", run_dir=run_dir) == LAND_OK
        phases = [json.loads(line) for line in open(_journal_path(run_dir))]
        overlaps = [e for e in phases if e.get("phase") == "overlap"]
        assert overlaps and "shared.txt" in overlaps[0]["paths"], phases
        assert overlaps[0]["other"] == "driver/other"
        # a run whose worktree is gone is history, not a contender
        subprocess.run(["git", "-C", repo, "worktree", "remove",
                        os.path.join(wt_parent, "other")], check=True)
        open(_journal_path(run_dir), "w").close()
        subprocess.run(["git", "-C", repo, "switch", "-q", "-c", "ticket2", "driver/mine"],
                       check=True)
        with open(os.path.join(repo, "shared.txt"), "a") as f:
            f.write("more\n")
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "more ticket work"], check=True)
        subprocess.run(["git", "-C", repo, "switch", "-q", "driver/mine"], check=True)
        assert _land(repo, source="ticket2", target="driver/mine", run_dir=run_dir) == LAND_OK
        again = [json.loads(line) for line in open(_journal_path(run_dir))]
        assert not [e for e in again if e.get("phase") == "overlap"], again
    print("ok: (q) an overlapping live run is recorded; a finished one is not")

    # (r) the target checked out in ANOTHER worktree: clean lands there, dirty stops.
    with tf.TemporaryDirectory() as repo, tf.TemporaryDirectory() as wt_parent:
        _fixture_repo(repo)
        other = os.path.join(wt_parent, "main-wt")
        subprocess.run(["git", "-C", repo, "switch", "-q", "-c", "side"], check=True)
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q", other, "main"], check=True)
        before = _rev(repo, "main")
        # a dirty file the landing would overwrite: nothing lands, the file survives
        with open(os.path.join(other, "b.txt"), "w") as f:
            f.write("theirs\n")
        assert _land(repo, source="feature", target="main") == LAND_BLOCKED
        assert _rev(repo, "main") == before
        assert open(os.path.join(other, "b.txt")).read() == "theirs\n"
        # unrelated dirt only: the ref AND that worktree's files move together
        os.remove(os.path.join(other, "b.txt"))
        with open(os.path.join(other, "a.txt"), "a") as f:
            f.write("theirs\n")
        assert _land(repo, source="feature", target="main") == LAND_OK
        assert _rev(repo, "main") != before
        assert os.path.exists(os.path.join(other, "b.txt")), "the other worktree got the files"
        assert open(os.path.join(other, "a.txt")).read() == "base\ntheirs\n"
    print("ok: (r) the target's checkout fast-forwards in place; an overwrite stops it")

    # (i) the repo lock is a mutex: no two holders overlap.
    with tf.TemporaryDirectory() as repo:
        _fixture_repo(repo)
        trace = os.path.join(repo, "trace.log")
        here = os.path.abspath(__file__)
        body = (f"import time;f=open({trace!r},'a');f.write('in\\n');f.flush();"
                "time.sleep(0.05);f.write('out\\n');f.close()")
        procs = [subprocess.Popen([sys.executable, here, "with-lock", "barrier",
                                   "--repo", repo, "--wait", "30", "--",
                                   sys.executable, "-c", body],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                 for _ in range(20)]
        for proc in procs:
            assert proc.wait() == 0
        lines = [line.strip() for line in open(trace)]
        assert len(lines) == 40, len(lines)
        assert lines == ["in", "out"] * 20, "two processes were inside the lock at once"
    print("ok: (i) twenty contenders enter the repo lock strictly one at a time")

    # (j) a lock whose owner is alive is never reclaimed by age.
    with tf.TemporaryDirectory() as run_dir:
        lock_dir = _lock_dir(run_dir)
        os.mkdir(lock_dir)
        with open(os.path.join(lock_dir, "owner.json"), "w") as f:
            json.dump({"pid": os.getpid(), "pid_start": _pid_start(os.getpid()),
                       "started": time.time() - 86400}, f)
        assert cmd_lock(argparse.Namespace(run_dir=run_dir, stale_hours=6.0)) == 1
        # a dead owner IS reclaimed
        with open(os.path.join(lock_dir, "owner.json"), "w") as f:
            json.dump({"pid": 999999, "pid_start": "never", "started": time.time()}, f)
        assert cmd_lock(argparse.Namespace(run_dir=run_dir, stale_hours=6.0)) == 0
    print("ok: (j) a day-old lock with a live owner holds; a dead owner's lock is reclaimed")

    # (k) a readable but stale snapshot does not beat a newer journal entry.
    with tf.TemporaryDirectory() as run_dir:
        os.makedirs(os.path.join(run_dir, "handoffs"))
        open(_journal_path(run_dir), "a").close()
        atomic_write_json(_state_path(run_dir), {
            "t1": {"status": "in-progress", "commit": None, "reviewer": None,
                   "ts": time.time() - 10}})
        append_journal(run_dir, {"ticket_id": "t1", "status": "merged",
                                 "commit": "abc123", "reviewer": "codex"})
        state = load_state(run_dir)
        assert state["t1"]["status"] == "merged", state
        assert state["t1"]["reviewer"] == "codex"
    print("ok: (k) a newer journal entry wins over a readable, older snapshot")


def selftest():
    assert _exe_name('"C:\\Program Files\\Claude\\claude.exe" -p x') == "claude"
    assert _exe_name("/usr/local/bin/claude -p x") == "claude"
    assert _exe_name("claude.EXE") == "claude"
    assert _exe_name("/bin/zsh -c claude") == "zsh"
    """assert-based self-check for the three scenarios called out in
    docs/driver-spec.md § Testing Decisions, seam 2. Run: python3 driver_state.py --selftest"""
    import tempfile as tf
    # The selftest must not inherit a supervisor's owner or token.
    for k in ("DRIVER_OWNER_PID", "DRIVER_OWNER_PID_START", "DRIVER_LOCK_TOKEN", "DRIVER_CLAIMS_DIR"):
        os.environ.pop(k, None)

    # (a) crash after journal-write but before state-file rename -> resume
    #     reconciles from the journal.
    with tf.TemporaryDirectory() as run_dir:
        os.makedirs(os.path.join(run_dir, "handoffs"))
        open(_journal_path(run_dir), "a").close()
        append_journal(run_dir, {"ticket_id": "t1", "status": "merged", "commit": "abc123"})
        # simulate the rename never happening: state.json still absent
        assert not os.path.exists(_state_path(run_dir))
        recovered = load_state(run_dir)
        assert recovered["t1"]["status"] == "merged"
        assert recovered["t1"]["commit"] == "abc123"
    print("ok: (a) journal replay recovers a torn/missing state.json")

    # (b) an in-progress ticket whose commit is NOT on the integration branch
    #     -> reconcile demotes it to pending, not trusted as done.
    with tf.TemporaryDirectory() as repo, tf.TemporaryDirectory() as run_dir:
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        subprocess.run(["git", "-C", repo, "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", repo, "config", "user.name", "t"], check=True)
        open(os.path.join(repo, "f.txt"), "w").close()
        subprocess.run(["git", "-C", repo, "add", "."], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "init"], check=True)
        os.makedirs(os.path.join(run_dir, "handoffs"))
        atomic_write_json(_state_path(run_dir), {
            "t1": {"status": "in-progress", "commit": None, "reviewer": None, "ts": time.time()},
            "t2": {"status": "merged", "commit": "deadbeef" * 5, "reviewer": None, "ts": time.time()},
        })
        open(_journal_path(run_dir), "a").close()
        args = argparse.Namespace(run_dir=run_dir, repo=repo, integration_branch="main")
        cmd_reconcile(args)
        state = load_state(run_dir)
        assert state["t1"]["status"] == "pending", state
        assert state["t2"]["status"] == "pending", state
    print("ok: (b) unconfirmed in-progress/merged tickets demote to pending on reconcile")

    # (c) a second /driver invocation while the lock is held -> refuses to start.
    with tf.TemporaryDirectory() as run_dir:
        os.makedirs(run_dir, exist_ok=True)
        a1 = argparse.Namespace(run_dir=run_dir, stale_hours=6.0)
        rc1 = cmd_lock(a1)
        assert rc1 == 0
        a2 = argparse.Namespace(run_dir=run_dir, stale_hours=6.0)
        rc2 = cmd_lock(a2)
        assert rc2 == 1, "second lock attempt should be refused while first is held"
    print("ok: (c) concurrent /driver runs against the same run-dir are refused")

    # (c2) a `set-status ... skipped` that ran before `init` (a lease conflict on a fresh run)
    #      leaves state.json holding one ticket and no _run; init then adds the rest, keeps the skip.
    with tf.TemporaryDirectory() as run_dir:
        cmd_set_status(argparse.Namespace(run_dir=run_dir, ticket_id="t2", status="skipped",
                                          commit=None, reviewer=None))
        ns = argparse.Namespace(run_dir=run_dir, ticket_ids=["t1", "t2", "t3"], work=run_dir,
                                integration_branch="driver/x", default_ref="main", base=None)
        assert cmd_init(ns) == 0
        st = load_state(run_dir)
        assert {k: v["status"] for k, v in st.items() if k != RUN_KEY} == \
            {"t1": "pending", "t2": "skipped", "t3": "pending"}, st
        assert st[RUN_KEY]["integration_branch"] == "driver/x", st
        assert cmd_init(ns) == 0 and load_state(run_dir) == st, "a second init changes nothing"
    print("ok: (c2) init after an early skip adds the missing tickets and the run identity")

    # (d) the progress line paces the ETA on worked tickets only, never skipped ones.
    t0 = 1_000_000.0
    st = {RUN_KEY: {"ts": t0},
          "a": {"status": "merged"}, "b": {"status": "blocked"}, "c": {"status": "skipped"},
          "d": {"status": "in-progress"}, "e": {"status": "pending"}}
    line = progress_line(st, "x driver", now=t0 + 2 * 3600)
    assert "3/5 done (1 merged, 1 blocked, 1 skipped), 1 in progress" in line, line
    assert "Running 2h00m" in line and "(about 2h00m)" in line, line
    assert "after the first ticket" in progress_line({RUN_KEY: {"ts": t0}, "a": {"status": "pending"}}, "x", now=t0)
    with tf.TemporaryDirectory() as run_dir:
        ns = dict(run_dir=run_dir, label="x", owner=None, owner_only=False)
        assert cmd_progress(argparse.Namespace(**ns)) == 3
        assert cmd_lock(argparse.Namespace(run_dir=run_dir, stale_hours=6.0)) == 0
        assert cmd_progress(argparse.Namespace(**ns)) == 0
        with open(os.path.join(run_dir, ".lock", "owner.json")) as f:
            held = json.load(f)["started"]
        assert cmd_progress(argparse.Namespace(**{**ns, "owner": held + 1})) == 3
    print("ok: (d) progress ETA ignores skipped tickets; no live lock stops the watcher")

    # (e) --owner-only prints the lock's acquisition token ('started'), not the pid — and a
    # resumed run's fresh acquisition never matches a stale watcher's captured token, even when
    # neither acquisition can identify a pid. (Before the fix, an unidentifiable pid round-tripped
    # as the sentinel 'none', which disabled the comparison and let a stale watcher keep sending
    # for whichever run held the lock.)
    with tf.TemporaryDirectory() as run_dir:
        os.makedirs(os.path.join(run_dir, ".lock"))
        owner_path = os.path.join(run_dir, ".lock", "owner.json")
        with open(owner_path, "w") as f:
            json.dump({"pid": None, "started": 111.0}, f)
        no_pid_ns = dict(run_dir=run_dir, label="x", owner=None, owner_only=True)
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cmd_progress(argparse.Namespace(**no_pid_ns))
        assert rc == 0 and buf.getvalue().strip() == "111.0", buf.getvalue()
        stale_token = buf.getvalue().strip()
        # resume: a new acquisition overwrites owner.json with a fresh token, pid still None
        with open(owner_path, "w") as f:
            json.dump({"pid": None, "started": 222.0}, f)
        stale_ns = dict(run_dir=run_dir, label="x", owner=stale_token, owner_only=False)
        assert cmd_progress(argparse.Namespace(**stale_ns)) == 3, \
            "a stale watcher's captured token must not match the resumed acquisition"
        current_ns = dict(run_dir=run_dir, label="x", owner="222.0", owner_only=False)
        assert cmd_progress(argparse.Namespace(**current_ns)) == 0
    print("ok: (e) a resumed lock's fresh acquisition token never matches a stale watcher's "
          "captured token, even with an unidentifiable pid")

    # (f) atomic slot claim: of several contenders racing to claim the same hourly slot
    # directory, exactly one succeeds. This is the mkdir-wins primitive the progress-watch.sh
    # script (SKILL.md) relies on so several boundary-launched / resumed watcher chains waking
    # for the same slot produce exactly one send and one relaunch, not several.
    with tf.TemporaryDirectory() as run_dir:
        slots = os.path.join(run_dir, "progress-slots")
        os.makedirs(slots)
        slot_dir = os.path.join(slots, "12345")
        winners = 0
        for _ in range(5):
            try:
                os.mkdir(slot_dir)
                winners += 1
            except FileExistsError:
                pass
        assert winners == 1, f"exactly one contender should claim the slot, got {winners}"
    print("ok: (f) mkdir-based slot claim lets exactly one contender through per slot")

    # (g) lock ownership: a plain `claude` CLI is found as the owner, an explicit
    # DRIVER_OWNER_PID is honoured, a supervisor token gates unlock, and tokenless locks
    # behave as before.
    if os.name != "nt":
        with tf.TemporaryDirectory() as bindir, tf.TemporaryDirectory() as run_dir:
            fake = os.path.join(bindir, "claude")
            os.symlink("/bin/sh", fake)  # argv[0] is `.../claude`, as the CLI's is
            proc = subprocess.Popen([fake, "-c", '"$0" "$1" lock "$2" >/dev/null; :',
                                     sys.executable, os.path.abspath(__file__), run_dir])
            assert proc.wait() == 0
            with open(os.path.join(run_dir, ".lock", "owner.json")) as f:
                got = json.load(f)["pid"]
            assert got == proc.pid, f"plain claude owner not found: {got} != {proc.pid}"
        print("ok: (g1) a plain `claude` CLI process is found as the lock owner")
    with tf.TemporaryDirectory() as run_dir:
        os.environ["DRIVER_OWNER_PID"] = str(os.getpid())
        try:
            assert _owner_pid() == os.getpid()
            os.environ["DRIVER_OWNER_PID_START"] = "not the real start"
            rec = _owner_record()
            assert rec["pid"] == os.getpid() and rec["pid_start"] == "not the real start"
            assert not _owner_is_live(rec), "a pinned start that differs means a recycled pid"
            del os.environ["DRIVER_OWNER_PID_START"]
            assert _owner_is_live(_owner_record())
            os.environ["DRIVER_LOCK_TOKEN"] = "tok-1"
            assert cmd_lock(argparse.Namespace(run_dir=run_dir, stale_hours=6.0)) == 0
        finally:
            for k in ("DRIVER_OWNER_PID", "DRIVER_OWNER_PID_START", "DRIVER_LOCK_TOKEN"):
                os.environ.pop(k, None)
        # Same pid as the owner, but no token: still refused.
        os.environ["DRIVER_OWNER_PID"] = str(os.getpid())
        try:
            assert cmd_unlock(argparse.Namespace(run_dir=run_dir, token=None)) == 1
            assert cmd_unlock(argparse.Namespace(run_dir=run_dir, token="wrong")) == 1
            assert os.path.isdir(_lock_dir(run_dir))
            assert cmd_unlock(argparse.Namespace(run_dir=run_dir, token="tok-1")) == 0
            assert not os.path.exists(_lock_dir(run_dir))
        finally:
            os.environ.pop("DRIVER_OWNER_PID", None)
    print("ok: (g2) explicit DRIVER_OWNER_PID honoured; unlock refused without the lock token")
    with tf.TemporaryDirectory() as run_dir:
        owner_path = os.path.join(_lock_dir(run_dir), "owner.json")
        os.makedirs(_lock_dir(run_dir))
        with open(owner_path, "w") as f:
            json.dump({"pid": None, "started": time.time()}, f)
        assert cmd_unlock(argparse.Namespace(run_dir=run_dir)) == 0, "null-pid lock: anyone"
        if _pid_start(1):  # pid 1 is always live and never this thread's owner
            os.makedirs(_lock_dir(run_dir))
            with open(owner_path, "w") as f:
                json.dump({"pid": 1, "pid_start": _pid_start(1), "started": time.time()}, f)
            assert cmd_unlock(argparse.Namespace(run_dir=run_dir)) == 1, "live other owner"
            shutil.rmtree(_lock_dir(run_dir))
    print("ok: (g3) tokenless locks unlock exactly as before")

    # (h1) finish: blocked by any unlanded ticket or a needs note; findings carried; the
    #      attempt is programme-run.json's at finish time; no programme-run.json -> refused.
    with tf.TemporaryDirectory() as tmp:
        repo, run_dir = os.path.join(tmp, "repo"), os.path.join(tmp, "run")
        _fixture_repo(repo)
        cmd_init(argparse.Namespace(run_dir=run_dir, ticket_ids=["t1", "t2"], work=repo,
                                    integration_branch="feature", default_ref="main", base=None))
        fin = os.path.join(run_dir, FINISHED)
        assert cmd_finish(argparse.Namespace(run_dir=run_dir)) == 1 and not os.path.exists(fin)
        with open(os.path.join(run_dir, PROGRAMME_RUN), "w") as f:
            json.dump({"attempt": "a1"}, f)
        n = lambda t, ph, text: cmd_note(argparse.Namespace(run_dir=run_dir, ticket_id=t,
                                                            phase=ph, text=text, text_file=None))
        for t in ("t1", "t2"):
            cmd_set_status(argparse.Namespace(run_dir=run_dir, ticket_id=t, status="merged",
                                              commit="c", reviewer="r"))
        n("t1", "finding", "deferred in attempt a1")
        n("t1", "needs", "answered by the conductor before a2")
        with open(os.path.join(run_dir, PROGRAMME_RUN), "w") as f:
            json.dump({"attempt": "a2"}, f)  # the loop rewrote it before this attempt
        n("t1", "finding", "P3 rename later")
        assert cmd_finish(argparse.Namespace(run_dir=run_dir)) == 0
        with open(fin) as f:
            rec = json.load(f)
        assert rec["attempt"] == "a2" and rec["status"] == "ready-to-merge", rec
        assert rec["branch"] == "feature" and rec["tip"] == _rev(repo, "feature")
        assert rec["blocked_tickets"] == [] and rec["needs"] is None
        assert rec["findings"] == [{"ticket": "t1", "text": "deferred in attempt a1"},
                                   {"ticket": "t1", "text": "P3 rename later"}], rec
        assert set(rec) == {"attempt", "status", "branch", "tip", "blocked_tickets",
                            "findings", "needs", "ts"}
        cmd_set_status(argparse.Namespace(run_dir=run_dir, ticket_id="t2", status="blocked",
                                          commit=None, reviewer=None))
        n("t2", "needs", "May the run call a paid API?")
        cmd_finish(argparse.Namespace(run_dir=run_dir))
        with open(fin) as f:
            rec = json.load(f)
        assert rec["status"] == "blocked" and rec["blocked_tickets"] == ["t2"]
        assert rec["needs"] == "t2: May the run call a paid API?"
        # the conductor answers; a new attempt on the same run dir lands t2 -> ready
        with open(os.path.join(run_dir, PROGRAMME_RUN), "w") as f:
            json.dump({"attempt": "a3"}, f)
        cmd_set_status(argparse.Namespace(run_dir=run_dir, ticket_id="t2", status="merged",
                                          commit="c", reviewer="r"))
        cmd_finish(argparse.Namespace(run_dir=run_dir))
        with open(fin) as f:
            rec = json.load(f)
        assert rec["status"] == "ready-to-merge" and rec["needs"] is None, rec
        assert rec["attempt"] == "a3" and len(rec["findings"]) == 2, rec  # carried, never dropped
    assert finish_record({"t": {"status": "merged"}}, "a", None,
                         [{"phase": "needs", "ticket_id": None, "note": "q"}])["status"] == "blocked"
    print("ok: (h1) finish writes finished.json: status, attempt, tip, findings, needs")

    # (h2) heartbeat journals a note every interval while its acquisition owns the lock,
    #      writes nothing for a stale token, and exits once the lock is released.
    with tf.TemporaryDirectory() as run_dir:
        os.environ["DRIVER_OWNER_PID"] = str(os.getpid())
        try:
            assert cmd_lock(argparse.Namespace(run_dir=run_dir, stale_hours=6.0)) == 0
            with open(os.path.join(_lock_dir(run_dir), "owner.json")) as f:
                token = str(json.load(f)["started"])
            me = os.path.abspath(__file__)
            stale = subprocess.run([sys.executable, me, "heartbeat", run_dir, "--owner", "old",
                                    "--interval", "0.1"], timeout=10)
            assert stale.returncode == 0 and not os.path.exists(_journal_path(run_dir))
            hb = subprocess.Popen([sys.executable, me, "heartbeat", run_dir, "--owner", token,
                                   "--label", "x driver"], env={**os.environ,
                                   "DRIVER_NOTE_INTERVAL": "0.2"})
            time.sleep(1.3)
            with open(_journal_path(run_dir)) as f:
                notes = [json.loads(line) for line in f]
            assert len(notes) >= 3 and all(e["phase"] == "note" for e in notes), notes
            assert notes[0]["note"].startswith("x driver: ")
            assert cmd_unlock(argparse.Namespace(run_dir=run_dir, token=None)) == 0
            assert hb.wait(timeout=5) == 0, "heartbeat must exit once the lock is gone"
        finally:
            os.environ.pop("DRIVER_OWNER_PID", None)
    print("ok: (h2) heartbeat notes every interval and stops with its lock")

    # (h3) hostile ticket text reaches state verbatim through --text-file / --label-file,
    #      via the real CLI, so no shell or parser step can rewrite it.
    hostile = ("first line\nNEEDS\nLABEL\nEOF\n$(touch pwned) `touch pwned2` ${HOME}\n"
               "'single' \"double\" \\back -x --text-file")
    with tf.TemporaryDirectory() as run_dir:
        me = os.path.abspath(__file__)
        tfile = os.path.join(run_dir, "needs-t1.txt")
        with open(tfile, "w", encoding="utf-8") as f:
            f.write(hostile + "\n")
        r = subprocess.run([sys.executable, me, "note", run_dir, "t1", "needs",
                            "--text-file", tfile], cwd=run_dir)
        assert r.returncode == 0
        both = subprocess.run([sys.executable, me, "note", run_dir, "t1", "needs", "x",
                               "--text-file", tfile], capture_output=True)
        neither = subprocess.run([sys.executable, me, "note", run_dir, "t1", "needs"],
                                 capture_output=True)
        assert both.returncode == 2 and neither.returncode == 2
        with open(_journal_path(run_dir)) as f:
            notes = [json.loads(line) for line in f]
        assert [e["note"] for e in notes] == [hostile], notes
        assert not any(os.path.exists(os.path.join(run_dir, x)) for x in ("pwned", "pwned2"))
        lfile = os.path.join(run_dir, "label.txt")
        with open(lfile, "w", encoding="utf-8") as f:
            f.write("r driver, $(x) `y` 'q\"\n")
        os.environ["DRIVER_OWNER_PID"] = str(os.getpid())
        try:
            assert cmd_lock(argparse.Namespace(run_dir=run_dir, stale_hours=6.0)) == 0
            with open(os.path.join(_lock_dir(run_dir), "owner.json")) as f:
                token = str(json.load(f)["started"])
            hb = subprocess.Popen([sys.executable, me, "heartbeat", run_dir, "--owner", token,
                                   "--label-file", lfile, "--interval", "0.2"])
            time.sleep(0.7)
            assert cmd_unlock(argparse.Namespace(run_dir=run_dir, token=None)) == 0
            assert hb.wait(timeout=5) == 0
        finally:
            os.environ.pop("DRIVER_OWNER_PID", None)
        with open(_journal_path(run_dir)) as f:
            notes = [json.loads(line) for line in f][1:]
        assert notes and notes[0]["note"].startswith("r driver, $(x) `y` 'q\": "), notes
    print("ok: (h3) hostile needs text and label arrive verbatim through files")

    selftest_leases()
    selftest_land()
    print("ALL SELFTESTS PASSED")


def main():
    # argparse's REMAINDER swallows this command's OWN options, so split the
    # wrapped command off by hand at the first `--`.
    argv = sys.argv[1:]
    wrapped = []
    if argv[:1] == ["with-lock"] and "--" in argv:
        cut = argv.index("--")
        wrapped, argv = argv[cut + 1:], argv[:cut]
    parser = build_parser()
    args = parser.parse_args(argv)
    if wrapped:
        args.command = wrapped
    if args.selftest:
        selftest()
        return 0
    if not args.cmd:
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
