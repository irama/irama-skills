#!/usr/bin/env python3
"""Drain the worktree removal queue. Run by launchd every 15 minutes.

  drain_removals.py [drain]    process ~/.claude/cleanup/pending-removals.jsonl once
  drain_removals.py install    write the launchd plist (paths built from the home folder now) and load it
  drain_removals.py uninstall  unload and delete it

/prune queues its own Orca worktree because Orca refuses a chat removing its own workspace (ADR 0002).
An entry is removed only when quiet, unchanged, secrets moved out and the tip tagged.
"""
import datetime
import fcntl
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import apply as AP  # noqa: E402
import discover as D  # noqa: E402
import prune_auto as PA  # noqa: E402

QUIET_SECS = 15 * 60
GIVE_UP_SECS = 7 * 86400
LABEL = "dev.cleanup.drain-removals"
IDLE_STATES = {"done", "idle"}  # spike: a finished chat reports "done"; anything else may be mid-turn


def sh(argv):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


class Changed(RuntimeError):
    pass


def parse_ts(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def transcript_age(home, session_id, now):
    """Seconds since the session's transcript changed, or None. One-level glob by id, never a scan."""
    for pat in (f"{session_id}.jsonl", f"{session_id}.jsonl.gz"):
        for f in (home / ".claude" / "projects").glob(f"*/{pat}"):
            return now - f.stat().st_mtime
    return None


def is_quiet(e, home, now):
    rc, out = sh(["orca", "agent", "list", "--worktree", f"path:{e['path']}", "--json"])
    try:
        agents = json.loads(out)["result"]["agents"]
    except (ValueError, KeyError, TypeError):
        return False  # cannot tell, so not quiet
    if rc != 0 or any(a.get("state") not in IDLE_STATES for a in agents):
        return False
    age = transcript_age(home, e.get("session_id", ""), now)
    if age is None:  # transcript not found: fall back to the entry's own age
        age = now - parse_ts(e["queued_at"])
    return age >= QUIET_SECS


def changed(e):
    """True when the tip moved or a tracked change / non-regenerable untracked file remains."""
    rc, tip = D.git(e["path"], "rev-parse", "HEAD")
    if rc != 0 or tip.strip() != e["tip"]:
        return True
    rc, o = D.git(e["path"], "status", "--porcelain", "-z")
    for item in filter(None, o.split("\0")):
        if rc != 0 or item[:2] != "??" or not PA.is_artefact(Path(item[3:].rstrip("/")).parts):
            return True
    return False


def drain_one(e, home, now, today):
    """Return (outcome, detail, keep). keep=True leaves the entry in the queue."""
    path, repo, branch = e["path"], e["repo"], e["branch"]
    if not os.path.isdir(path):
        return "gone", "", False
    if not is_quiet(e, home, now):
        return "not quiet", "", True
    if changed(e):
        return "changed, kept", "", False
    secrets = [str(r) for r in AP.secret_files(path)]
    # ignored files that are neither build output, a copy of main's, nor a secret we move: removal would lose them
    lost = [u for u in PA.unsafe_ignored(repo, path) if not any(r == u.rstrip("/") or r.startswith(u) for r in secrets)]
    if lost:
        return "changed, kept", f"unsafe ignored files: {', '.join(lost[:5])}", False
    tag = f"cleanup/deleted/{branch}-{today:%Y%m%d}"
    if D.git(repo, "show-ref", "--verify", "--quiet", f"refs/tags/{tag}")[0] == 0:
        if D.git(repo, "rev-parse", f"{tag}^{{commit}}")[1].strip() != e["tip"]:
            return "tag clash", tag, True
        made = False
    else:
        rc, o = D.git(repo, "tag", tag, e["tip"])
        if rc != 0:
            return "tag failed", o[:200], True
        made = True
    kept_dir = home / ".claude" / "cleanup" / "drain-kept" / f"{Path(path).name}-{hashlib.sha1(os.path.realpath(path).encode()).hexdigest()[:8]}"
    moved = []
    try:
        for rel in secrets:
            dst = kept_dir / rel
            if os.path.lexists(dst):
                raise RuntimeError(f"kept file {dst} already exists")
            dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.move(str(Path(path, rel)), str(dst))
            moved.append(rel)
            if not os.path.islink(dst):
                os.chmod(dst, 0o600)
        if changed(e):  # re-check right before rm: the chat may have woken during the moves
            raise Changed()
        rc, o = sh(["orca", "worktree", "rm", "--worktree", f"path:{path}", "--delete-branch", "--json"])  # no --force: spike
        if rc != 0 and "selector_not_found" in o:
            rc = 0  # already gone (spike: treat as done)
        if rc != 0:
            raise RuntimeError(f"orca worktree rm failed: {o[:300]}")
        if os.path.exists(path):
            raise RuntimeError("rm reported success but the folder is still there")
    except (RuntimeError, OSError) as err:
        if os.path.isdir(path):  # still there: restore secrets, drop the tag we made
            for rel in moved:
                if os.path.lexists(kept_dir / rel):
                    shutil.move(str(kept_dir / rel), str(Path(path, rel)))
            if made:
                D.git(repo, "tag", "-d", tag)
        if isinstance(err, Changed):
            return "changed, kept", "", False
        if now - parse_ts(e["queued_at"]) > GIVE_UP_SECS:
            return "gave up", str(err), False
        return "failed", str(err), True
    return "removed", (f"moved {len(moved)} secret file(s) to {kept_dir}" if moved else ""), False


def drain(home=None, now=None):
    home = home or Path.home()
    now = now or time.time()
    today = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
    base = home / ".claude" / "cleanup"
    queue, log = base / "pending-removals.jsonl", base / "drain.log"
    base.mkdir(parents=True, exist_ok=True)
    with open(base / "drain.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return []  # another drain is running
        if not queue.exists():
            return []
        lines = queue.read_text().splitlines()
        out, keep = [], []
        for line in lines:
            try:
                e = json.loads(line)
                outcome, detail, k = drain_one(e, home, now, today)
            except Exception as err:  # one bad entry never stops the rest
                out.append({"outcome": "bad entry", "detail": f"{type(err).__name__}: {err}", "line": line[:200]})
                continue
            if k:
                keep.append(line)
            if outcome != "not quiet":
                out.append({"at": datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat(), "path": e["path"], "outcome": outcome, "detail": detail})
        # /prune may append while we run: keep every line that was not in our snapshot
        extra = [x for x in queue.read_text().splitlines() if x not in lines]
        fd, tmp = tempfile.mkstemp(dir=base, prefix=".queue-")
        with os.fdopen(fd, "w") as f:
            f.write("".join(x + "\n" for x in keep + extra))
        os.replace(tmp, queue)
        if out:
            with open(log, "a") as f:
                f.writelines(json.dumps(o) + "\n" for o in out)
        return out


def plist_path():
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def install():
    orca = shutil.which("orca")
    if not orca:
        sys.exit("orca not found on PATH; install it first")
    script = Path.home() / ".claude" / "skills" / "cleanup" / "drain_removals.py"
    if not script.exists():
        script = Path(__file__).resolve()
    dirs = [str(Path(orca).parent), "/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin"]
    data = {"Label": LABEL, "ProgramArguments": [sys.executable, str(script), "drain"], "StartInterval": 900,
            "RunAtLoad": True, "EnvironmentVariables": {"PATH": ":".join(dict.fromkeys(dirs))},
            "StandardErrorPath": str(Path.home() / ".claude" / "cleanup" / "drain.err")}
    p = plist_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    (Path.home() / ".claude" / "cleanup").mkdir(parents=True, exist_ok=True)  # launchd will not create the log folder
    sh(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
    p.write_bytes(plistlib.dumps(data))
    rc, o = sh(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(p)])
    print("installed" if rc == 0 else f"plist written, launchctl said: {o}")


def uninstall():
    sh(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
    plist_path().unlink(missing_ok=True)
    print("uninstalled")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "drain"
    if cmd == "install":
        install()
    elif cmd == "uninstall":
        uninstall()
    else:
        for o in drain():
            print(json.dumps(o))
