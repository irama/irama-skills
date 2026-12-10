#!/usr/bin/env python3
"""Monthly tidy. Run by launchd on the 1st of each month. Spec: docs/specs/dev-hygiene.md, section G2.

  monthly_tidy.py [run]      prune the pnpm store and uv cache, then gzip old session transcripts
  monthly_tidy.py --dry-run  list the transcripts it would compress and their total size; change nothing
  monthly_tidy.py install    refuse unless kb reads .jsonl.gz, then write the launchd plist and load it
  monthly_tidy.py uninstall  unload and delete the plist

Warning: a compressed session cannot be resumed with /resume until it is unzipped (gzip -d <file>.gz).
A transcript is compressed only when it is older than 30 days and nothing holds it: no open file handle,
no open conductor claim, no live session (ps or register), no parked worktree, no open job card. Each .gz is written to a temp name,
verified to decompress to identical bytes, given the source's mtime, renamed, and only then is the
original deleted. Never an in-place write.
"""
import datetime
import gzip
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import discover as D  # noqa: E402

AGE_SECS = 30 * 86400
LABEL = "dev.cleanup.monthly-tidy"
CHUNK = 1 << 20
JOB_COLUMNS = ("backlog", "in_progress", "in_review")


def sh(argv, timeout=600):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def slug(path):
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(path))


def sid_of(home, f):
    """Session id of a transcript: `<proj>/<sid>.jsonl[.gz]`, or the `<sid>` folder above a nested file."""
    rel = f.relative_to(home / ".claude" / "projects").parts
    return re.sub(r"\.jsonl(\.gz)?$", "", rel[1]) if len(rel) > 1 else ""


# ---- what holds a session -------------------------------------------------

def open_paths():
    """Every .jsonl path any process holds open, from one lsof run. None when lsof fails (then compress nothing)."""
    try:
        r = subprocess.run(["lsof", "-nP", "-Fn"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None  # a timeout must never read as "nothing is open"
    out = r.stdout
    if r.returncode != 0 and not out:
        return None
    return {l[1:] for l in out.splitlines() if l.startswith("n") and l.endswith(".jsonl")}


def live_text():
    """Command lines of every running process, from one ps run. None when ps fails (then compress nothing).

    A running `claude --resume <sid>` holds its session in its arguments, with no open handle between writes."""
    try:
        r = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 and r.stdout else None


def live_register_sessions(home):
    """Session ids the conductor register lists with a live pid."""
    sys.path.insert(0, str(HERE.parent / "threads" / "assets"))
    import register as R
    R.STATE = home / ".claude" / "state"
    R.REGISTER = R.STATE / "work-register.jsonl"
    return {sid for sid, s in R.sessions(R.read()).items() if R.alive(s.get("pid"))}


def claimed_sessions(home):
    """Sessions owning an open or held conductor claim. Dead or alive: the claim is the reason to keep it."""
    sys.path.insert(0, str(HERE.parent / "threads" / "assets"))
    import register as R
    R.STATE = home / ".claude" / "state"
    R.REGISTER = R.STATE / "work-register.jsonl"
    return {c["session"] for c in R.claims(R.read()).values()
            if c.get("state") in R.OPEN | R.HELD and c.get("session")}


def parked_paths(home):
    return [p["path"] for p in D.load_parked(home) if p.get("path")]


def job_sessions(home):
    """Sessions named on a job card that is still open. None when the hub cannot be asked (then compress nothing).

    The session id comes from `jobs.py list` (the claim sends body["session"]["id"]). claims.json holds claim tokens, not
    session ids, so it is not read. No jobs app installed: no job sessions."""
    jobs_py = home / ".claude" / "skills" / "jobs" / "assets" / "jobs.py"
    if not jobs_py.is_file():
        return set()
    out_ids = set()
    try:
        for col in JOB_COLUMNS:
            rc, out = sh([sys.executable, str(jobs_py), "list", "--column", col, "--all-pages"], timeout=120)
            if rc != 0:
                return None
            for j in json.loads(out).get("jobs", []):
                sid = j.get("session_id") or (j.get("session") or {}).get("id")
                if isinstance(sid, str) and sid:
                    out_ids.add(sid)
    except (OSError, ValueError, AttributeError):
        return None
    return out_ids


# ---- selection ------------------------------------------------------------

def candidates(home, now, holders):
    """(file, size) to compress and [(file, reason)] skipped. holders: dict of open, claimed, parked, jobs."""
    todo, skipped = [], []
    parked = [os.path.realpath(p) for p in holders["parked"]]
    parked_slugs = {slug(p) for p in parked}
    for f in sorted((home / ".claude" / "projects").glob("**/*.jsonl")):
        try:
            st = f.stat()
        except OSError:
            continue
        if now - st.st_mtime < AGE_SECS or f.with_name(f.name + ".gz").exists():
            continue
        sid = sid_of(home, f)
        why = None
        if str(f) in holders["open"] or os.path.realpath(f) in holders["open"]:
            why = "held open"
        elif sid and (sid in holders.get("live", ()) or sid in (holders.get("ps") or "")):
            why = "live session"
        elif sid in holders["claimed"]:
            why = "conductor claim"
        elif sid in holders["jobs"]:
            why = "open job card"
        elif f.relative_to(home / ".claude" / "projects").parts[0] in parked_slugs:
            why = "parked worktree"
        else:
            cwd = D.latest_cwd(f)
            if cwd and any(os.path.realpath(cwd) == p or os.path.realpath(cwd).startswith(p + os.sep) for p in parked):
                why = "parked worktree"
        (skipped.append((f, why)) if why else todo.append((f, st.st_size)))
    return todo, skipped


# ---- the writer -----------------------------------------------------------

def compress(src, opener=gzip.open):
    """Write src.gz safely. Returns bytes saved, or raises and leaves src untouched."""
    src = Path(src)
    dst = src.with_name(src.name + ".gz")
    tmp = src.with_name(src.name + ".gz.tmp")
    side = src.with_name(src.name + ".tidy-old")  # not *.jsonl, so no reader sees it as a session
    st = src.stat()
    h = hashlib.sha256()
    tmp.unlink(missing_ok=True)  # never write through a leftover or planted name
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with open(src, "rb") as fin, os.fdopen(fd, "wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
                while b := fin.read(CHUNK):
                    h.update(b)
                    gz.write(b)
            raw.flush()
            os.fsync(raw.fileno())
        v, n = hashlib.sha256(), 0
        with opener(tmp, "rb") as fh:  # verify: decompresses to the same bytes
            while b := fh.read(CHUNK):
                v.update(b)
                n += len(b)
        if v.digest() != h.digest() or n != st.st_size:
            raise ValueError("verify failed: .gz does not decompress to the source bytes")
        shutil.copymode(src, tmp)
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))  # liveness checks read the .gz mtime
        # Move the source aside first: a writer's open handle follows the inode, so an append after the
        # verify shows in the side file's size or mtime. Only then is the .gz put in place.
        os.rename(src, side)
        now_st = side.stat()
        if (now_st.st_size, now_st.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
            try:
                os.link(side, src)  # never overwrite a file a writer made at the old name
                side.unlink()
            except FileExistsError:
                raise ValueError(f"source changed while compressing; original kept at {side.name}")
            raise ValueError("source changed while compressing")
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    saved = st.st_size - dst.stat().st_size
    side.unlink()  # only now
    return saved


def cache_prunes():
    out = []
    for name, argv in (("pnpm store prune", ["pnpm", "store", "prune"]), ("uv cache prune", ["uv", "cache", "prune"])):
        rc, o = sh(argv) if shutil.which(argv[0]) else (127, "not installed")
        out.append({"step": name, "rc": rc, "out": o[-300:]})
    return out


def kb_ingest(home):
    """Ingest once before compressing, so kb has rows and watermarks to move to the .gz paths."""
    kb = home / "LOCAL-DEV" / "xagent" / "kb" / "kb.py"
    if not kb.is_file():
        return True  # no kb on this machine, nothing to keep in step
    return sh(["/usr/bin/python3", str(kb), "ingest"], timeout=3600)[0] == 0


def tidy(home=None, now=None, dry_run=False, holders=None, opener=gzip.open):
    home = home or Path.home()
    now = now or time.time()
    res = {"dry_run": dry_run, "compressed": [], "failed": [], "skipped": [], "bytes_saved": 0, "would_compress_bytes": 0}
    if holders is None:
        holders = {"open": open_paths(), "claimed": claimed_sessions(home), "parked": parked_paths(home), "jobs": job_sessions(home),
                   "ps": live_text(), "live": live_register_sessions(home)}
    if holders["open"] is None or holders["jobs"] is None or holders.get("ps", "") is None:
        res["aborted"] = "could not tell what holds sessions (lsof, ps or the jobs hub failed); compressed nothing"
        todo, skipped = [], []
    else:
        todo, skipped = candidates(home, now, holders)
    res["skipped"] = [(str(f), why) for f, why in skipped]
    if dry_run:
        res["would_compress"] = [str(f) for f, _ in todo]
        res["would_compress_bytes"] = sum(s for _, s in todo)
        return res
    res["caches"] = cache_prunes()
    if todo and not kb_ingest(home):
        res["aborted"] = "kb ingest failed; compressed nothing"
        todo = []
    for f, _ in todo:
        try:
            res["bytes_saved"] += compress(f, opener)
            res["compressed"].append(str(f))
        except (OSError, ValueError, EOFError) as e:
            res["failed"].append({"file": str(f), "error": f"{type(e).__name__}: {e}"})
    log = home / ".claude" / "cleanup" / "monthly-tidy.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a") as fh:
        fh.write(json.dumps({"at": datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat(),
                             "compressed": len(res["compressed"]), "failed": len(res["failed"]),
                             "skipped": len(res["skipped"]), "bytes_saved": res["bytes_saved"],
                             "caches": res["caches"], "aborted": res.get("aborted")}) + "\n")
    return res


# ---- launchd --------------------------------------------------------------

def plist_path():
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def reader_files(home):
    """The G1 readers that must understand .jsonl.gz before anything is compressed."""
    skills = HERE.parent
    return {"kb (xagent/kb/sessions.py)": home / "LOCAL-DEV" / "xagent" / "kb" / "sessions.py",
            "conductor (threads/assets/register.py)": skills / "threads" / "assets" / "register.py",
            "cleanup (discover.py)": HERE / "discover.py",
            "jobs poller (jobs/assets/poll.sh)": skills / "jobs" / "assets" / "poll.sh",
            "jobs (jobs/assets/jobs.py)": skills / "jobs" / "assets" / "jobs.py",
            "cleanup (make_brief.py)": HERE / "make_brief.py"}


def readers_ready(home=None):
    """Names of the readers that cannot yet read .jsonl.gz. Empty list means safe to install."""
    out = []
    for name, p in reader_files(home or Path.home()).items():
        try:
            # discover.py reads the suffix generically (endswith(".gz")), so its needle is ".gz"
            ok = (".gz" if p.name == "discover.py" else ".jsonl.gz") in p.read_text(errors="ignore")
        except OSError:
            ok = False
        if not ok:
            out.append(name)
    return out


def install():
    missing = readers_ready()
    if missing:
        sys.exit("refusing to install: these cannot read .jsonl.gz yet, so compressing would make kb forget sessions: "
                 + ", ".join(missing) + ". Land the reader tickets, run one kb ingest, then install again.")
    script = Path.home() / ".claude" / "skills" / "cleanup" / "monthly_tidy.py"
    if not script.exists():
        script = Path(__file__).resolve()
    dirs = [str(Path(p).parent) for p in (shutil.which("pnpm"), shutil.which("uv")) if p]
    dirs += ["/usr/sbin", "/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin"]
    data = {"Label": LABEL, "ProgramArguments": [sys.executable, str(script), "run"],
            "StartCalendarInterval": {"Day": 1, "Hour": 3, "Minute": 17},
            "EnvironmentVariables": {"PATH": ":".join(dict.fromkeys(dirs))},
            "StandardErrorPath": str(Path.home() / ".claude" / "cleanup" / "monthly-tidy.err")}
    p = plist_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    (Path.home() / ".claude" / "cleanup").mkdir(parents=True, exist_ok=True)
    sh(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
    p.write_bytes(plistlib.dumps(data))
    rc, o = sh(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(p)])
    print("installed (unload: monthly_tidy.py uninstall)" if rc == 0 else f"plist written, launchctl said: {o}")


def uninstall():
    sh(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
    plist_path().unlink(missing_ok=True)
    print("uninstalled")


def report(res):
    mb = lambda n: f"{n / 1e6:.1f} MB"
    if res["dry_run"]:
        for f in res.get("would_compress", []):
            print(f)
        print(f"would compress {len(res.get('would_compress', []))} file(s), {mb(res['would_compress_bytes'])} before compression; "
              f"skipped {len(res['skipped'])} held or claimed")
    else:
        print(f"compressed {len(res['compressed'])}, failed {len(res['failed'])}, saved {mb(res['bytes_saved'])}")
    if res.get("aborted"):
        print(res["aborted"])


if __name__ == "__main__":
    args = sys.argv[1:]
    cmd = args[0] if args else "run"
    if cmd == "install":
        install()
    elif cmd == "uninstall":
        uninstall()
    else:
        report(tidy(dry_run="--dry-run" in args))
