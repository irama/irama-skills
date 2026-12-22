#!/usr/bin/env python3
"""attempt.py: the conductor's supervisor (spec docs/specs/conductor.md, area E).

Every model session the conductor starts is an attempt, and every attempt goes
through this file:

    attempt.py new <programme> --kind run|landing|exception|close-out|command
                   [--run R] [--event N] [--run-dir D] [--cwd D] [--packet F]
                   [--prompt-file F] [--default-branch B] [--cap S] [-- argv ...]
        The default branch is --default-branch, else the run's `default_ref`, else a resolvable
        origin/HEAD; with none of these it refuses (never guessed).
        The loop records the attempt `spawning` and gets its id on stdout.
    attempt.py run <programme> <attempt-id>
        The supervisor. Compare-and-sets `spawning` -> `running` under the
        programme lock (exit 4 if it is no longer `spawning`), records its own
        pid and start time and a fresh session id, starts `claude -p` (or the
        plain argv of a `command` attempt) in its own process group, logs to
        <programme-dir>/attempts/<id>.log, touches <id>.heartbeat every 60 s,
        enforces the hard cap (TERM, then KILL after 30 s, by group), reaps the
        group when the session ends, and writes the exit code and `exited`.
    attempt.py sweep <programme> [--now T]
        Marks `lost`: a `spawning` attempt with no supervisor after 2 min, and a
        `running` attempt whose supervisor pid and start time match no live process.
    attempt.py review <programme> <attempt-id> --reviewer R --verdict V
        A landing session records which reviewer ran and its verdict (spike C8).
    attempt.py deny <kind>
        Print the --disallowedTools list for one attempt kind.

Safety layers every model attempt gets (spike changes C1 to C10 in
docs/specs/conductor-spike.md): a PATH that holds node and rtk (C1); the
landing cwd read from state.json `_run.work` (C2); ALLOW_FOREIGN_BRANCH_COMMIT
stripped from the env, the landing prompt scoping it to the squash command (C3);
a deny list per kind on the command line (C4, C6); the process group reaped at
exit (C5); a `git` shim first on PATH and a forwarding hooks dir set through
GIT_CONFIG_COUNT (C7, C9, C10); below the hooks, every push URL rewritten to an
unreachable sink (each remote's pushurl too), ssh refusing receive-pack and no credential helper
for any kind (the supervisor fetches for a landing attempt first); the child held at a pipe
gate until it is on the record; the run's worktrees locked for the attempt, and released by
`sweep` when it marks the attempt lost. `sweep` kills a lost supervisor's child group before it
marks the attempt lost, or raises a `stall` event and leaves it `running`. Exit codes: 0 ok, 1 refused, 2 usage,
4 the attempt is no longer `spawning`, 5 the attempt could not start.
"""

import argparse
import functools
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import programme as P  # noqa: E402

KINDS = ("run", "landing", "exception", "close-out", "command")
MODEL_KINDS = KINDS[:4]
CAPS = {"run": 8 * 3600, "landing": 45 * 60, "exception": 45 * 60, "close-out": 45 * 60,
        "command": None}  # spec Thresholds; gate listeners have no cap
LOST_AFTER = 120  # a `spawning` attempt with no supervisor after 2 min is lost
ATTEMPT_STATUS = {"spawning": {"running", "lost"}, "running": {"exited", "lost"},
                  "exited": set(), "lost": set()}


def _env_float(name, default):
    return float(os.environ.get(name) or default)


# ---------- the deny list (spec E.4, spike C4, C6, C9) ----------

def _bash(*patterns):
    """Each pattern as a bare rule and with a trailing argument, plain and through rtk.
    The rtk hook rewrites `git ...` to `rtk git ...` before deny rules run (spike C6)."""
    out = []
    for p in patterns:
        for pre in ("", "rtk "):
            out += [f"Bash({pre}{p})", f"Bash({pre}{p} *)"]
    return out


def deny_list(kind):
    if kind not in MODEL_KINDS:
        raise P.Refused(f"no deny list for kind {kind!r}")
    rules = _bash("git push", "git * push",  # the eight proven rules (spike C6)
                  "gh pr merge", "supabase db push", "npx supabase db push",
                  "./scripts/supa db push", "psql", "vercel",
                  "git worktree remove", "git * worktree remove",  # C9; the shim is the hard stop
                  "git worktree prune", "git * worktree prune",
                  "git branch -d", "git branch -D", "git branch --delete")
    rules += ["Bash(node scripts/db/*)", "Bash(rtk node scripts/db/*)"]
    # A deploy script or CLI ships to production without a git push (for example
    # scripts/move/deploy.sh). Any command that names such a script by a path is refused, so `cat`
    # or `git add` of it by path is too: the Read and Edit tools still work on it, and `git add -A`
    # stages it. A bare file name with no folder (a commit message, `shellcheck deploy.sh`) passes.
    rules += [f"Bash({pre}{p})" for pre in ("", "rtk ") for p in (
        "*/*deploy*.sh*", "*/*release*.sh*", "*remote-deploy*",
        "bash *deploy*.sh*", "sh *deploy*.sh*", "zsh *deploy*.sh*", "source *deploy*", ". *deploy*",
        "bash *release*.sh*",
        "*npm run deploy*", "*pnpm run deploy*", "*pnpm deploy*", "*yarn deploy*",
        "*wrangler * deploy*", "*wrangler deploy*", "*vercel --prod*", "*vercel deploy*")]
    rules += [f"Skill({s})" for s in ("push", "flush", "ship", "prune")]
    if kind != "landing":
        rules.append("Skill(merge)")
    if kind in ("exception", "close-out"):
        rules += ["Bash(*driver_state.py land)", "Bash(*driver_state.py land *)"]
    if kind != "close-out":  # a headless ask comes back answered (C4); close-out delivers the closing brief
        rules += ["Bash(*xagent-ask*)", "Bash(*brief-deliver*)"]
    return rules


def allow_list():
    """Every model kind may post a finished file as a link bubble through deliver-link (it runs
    `xagent-ask --link` and passes no other flag). `xagent-ask` and `brief-deliver` stay denied."""
    return ["Bash(*deliver-link *)"]


# ---------- process identity ----------

def lstart(pid):
    """The process start time as `ps` prints it, or None. A pid is only ever compared with it."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))],
                             capture_output=True, text=True).stdout.strip()
    except (ValueError, OSError):
        return None
    return out or None


def pid_alive(pid, start):
    """True only if `pid` is live AND started at `start`: a reused pid is never the attempt."""
    return bool(pid) and bool(start) and lstart(pid) == start


# ---------- operations (registered in programme.OPS: one lock, one rev, one log) ----------

def _attempt(p, aid):
    a = p.get("attempts", {}).get(aid)
    if a is None:
        raise P.Refused(f"unknown attempt {aid!r}")
    return a


def _step(a):
    """What an attempt does. Two live attempts never share a step. A model attempt is its kind,
    run and event; the label only tells two `command` attempts (gate listeners) apart."""
    label = a.get("label") if a["kind"] == "command" else None
    return f"{a['kind']}:{a.get('run') or ''}:{a.get('event') or ''}:{label or ''}"


def op_attempt_new(p, args):
    a = dict(args["attempt"])
    if a["kind"] not in KINDS:
        raise P.Refused(f"unknown attempt kind {a['kind']!r}")
    att = p.setdefault("attempts", {})
    if a["id"] in att:
        raise P.Refused(f"attempt {a['id']} already exists")
    live = [x["id"] for x in att.values()
            if x["status"] in ("spawning", "running") and _step(x) == _step(a)]
    if live:
        raise P.Refused(f"step {_step(a)} already has a live attempt: {', '.join(live)}")
    if a.get("run"):
        r = P._run(p, a["run"])
        a["run_dir"] = a.get("run_dir") or r.get("run_dir")
        if a["kind"] in ("run", "landing"):
            r["attempts"]["run" if a["kind"] == "run" else "land"].append(a["id"])
    if a.get("event") is not None:
        P._event(p, a["event"])["attempt"] = a["id"]
    if a["kind"] == "exception" and not a.get("packet"):
        raise P.Refused("an exception attempt needs a packet")
    if a["kind"] == "landing" and not a.get("run_dir"):
        raise P.Refused("a landing attempt needs the run dir (its cwd comes from state.json)")
    a.update(status="spawning", supervisor=None, session_id=None, child=None,
             exit_code=None, reason=None, ended=None, review=None)
    att[a["id"]] = a
    return p


def op_attempt_start(p, args):
    a = _attempt(p, args["id"])
    if a["status"] != "spawning":  # the compare-and-set: a late supervisor stops here
        raise P.Refused(f"attempt {a['id']} is {a['status']}, not spawning")
    a.update(status="running", supervisor=args["supervisor"], session_id=args["session_id"],
             started=args["ts"])
    return p


def op_attempt_child(p, args):
    a = _attempt(p, args["id"])
    if a["status"] != "running":
        raise P.Refused(f"attempt {a['id']} is {a['status']}, not running")
    a["child"] = args["child"]
    a["locked"] = args.get("locked") or []
    return p


def op_attempt_locked(p, args):
    a = _attempt(p, args["id"])
    a["locked"] = sorted(set(a.get("locked") or []) | set(args["locked"]))
    return p


def op_attempt_exit(p, args):
    a = _attempt(p, args["id"])
    P._move(ATTEMPT_STATUS, f"attempt {a['id']}", a["status"], "exited")
    a.update(status="exited", exit_code=args.get("exit_code"), reason=args["reason"], ended=args["ts"])
    return p


def op_attempt_lost(p, args):
    a = _attempt(p, args["id"])
    P._move(ATTEMPT_STATUS, f"attempt {a['id']}", a["status"], "lost")
    if a["status"] == "spawning" and (a["supervisor"] or args["now"] - a["created"] < LOST_AFTER):
        raise P.Refused(f"attempt {a['id']} is not lost yet")
    a.update(status="lost", reason=args["reason"], ended=args["now"])
    return p


def op_attempt_stall(p, args):
    """The supervisor is gone and its child could not be verified dead: the attempt stays
    `running` (never retryable) and one `stall` event asks for a decision."""
    a = _attempt(p, args["id"])
    if a["status"] != "running" or a.get("stall_event"):
        raise P.Refused(f"attempt {a['id']} is {a['status']} or already has a stall event")
    P.op_event(p, {"kind": "stall", "run": a.get("run"), "detail": args["detail"]})
    a["stall_event"] = p["events"][-1]["id"]
    return p


def op_attempt_review(p, args):
    a = _attempt(p, args["id"])
    if a["kind"] != "landing" or a["status"] != "running":
        raise P.Refused(f"only a running landing attempt records a review ({a['id']} is "
                        f"a {a['status']} {a['kind']} attempt)")
    if not args.get("reviewer") or not args.get("verdict"):
        raise P.Refused("a review needs a reviewer and a verdict")
    a["review"] = {"reviewer": args["reviewer"], "verdict": args["verdict"], "ts": args["ts"]}
    return p


P.OPS.update({"attempt-new": op_attempt_new, "attempt-start": op_attempt_start,
              "attempt-child": op_attempt_child, "attempt-locked": op_attempt_locked, "attempt-exit": op_attempt_exit,
              "attempt-lost": op_attempt_lost, "attempt-stall": op_attempt_stall,
              "attempt-review": op_attempt_review})


# ---------- the git guard (spike C7, C9, C10) ----------

# Every hook githooks(5) documents (git 2.52), client and server side.
ALL_HOOKS = {"applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit", "pre-merge-commit",
             "prepare-commit-msg", "commit-msg", "post-commit", "pre-rebase", "post-checkout",
             "post-merge", "pre-push", "pre-receive", "update", "proc-receive", "post-receive",
             "post-update", "reference-transaction", "push-to-checkout", "pre-auto-gc", "post-rewrite",
             "sendemail-validate", "fsmonitor-watchman", "p4-changelist", "p4-prepare-changelist",
             "p4-post-changelist", "p4-pre-submit", "post-index-change"}


@functools.lru_cache(maxsize=None)
def hook_names(real_git):
    """Every hook name git documents, read from `git help githooks` at build time."""
    try:
        txt = subprocess.run([real_git, "help", "-m", "githooks"], capture_output=True, text=True,
                             env={**os.environ, "MANPAGER": "cat", "PAGER": "cat", "MANWIDTH": "100"},
                             timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        txt = ""
    txt = re.sub(r".\x08", "", txt)  # man's overstrike bold
    names = set(re.findall(r"^ {3}([a-z][a-z-]+)\s*$", txt, re.M))
    return sorted(names | ALL_HOOKS)  # the man page adds any hook a newer git documents


def _q(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


SHIM = r"""#!/bin/sh
# Conductor git guard (generated by attempt.py; spike C7 and C9). Not a security boundary:
# it stops a mistake. The hooks dir catches what this misses (an absolute-path git).
REAL=@REAL@
KIND=@KIND@
DEF=@DEF@
die() { echo "conductor guard ($KIND attempt): refused: $*" >&2; exit 77; }
sub=; skip=0; act=; named=0; del=0; write=0
for a in "$@"; do
  if [ -z "$sub" ]; then
    if [ "$skip" = 1 ]; then skip=0; continue; fi
    case $a in
      -C|-c|--git-dir|--work-tree|--namespace|--config-env|--super-prefix) skip=1 ;;
      -*) ;;
      *) sub=$a ;;
    esac
    continue
  fi
  [ -z "$act" ] && act=$a
  case $a in
    "$DEF"|"refs/heads/$DEF"|"heads/$DEF") named=1 ;;
    -d|-D|--delete) del=1 ;;
    -f|--force|-m|-M|--move|-c|-C|--copy) write=1 ;;
  esac
done
case $sub in
  push) die "git push is never allowed in a conductor attempt" ;;
  worktree) case $act in remove|prune) die "git worktree $act: the loop cleans up worktrees" ;; esac ;;
  branch) [ "$del" = 1 ] && die "deleting a branch: the loop cleans up branches" ;;
esac
if [ "$KIND" != landing ] && [ "$named" = 1 ]; then
  case $sub in
    update-ref|symbolic-ref) die "moving $DEF is only for a landing attempt" ;;
    branch) [ "$write" = 1 ] && die "moving $DEF is only for a landing attempt" ;;
  esac
fi
exec "$REAL" "$@"
"""

HOOK = r"""#!/bin/sh
# Conductor hook forwarder (generated by attempt.py; spike C7 and C10): run the check, then the
# repo's own hook of the same name, with its arguments and stdin.
REAL=@REAL@
KIND=@KIND@
DEF=@DEF@
NAME=@NAME@
@CHECK@
dir=$(GIT_CONFIG_COUNT=0 "$REAL" config --type=path --get core.hooksPath 2>/dev/null)
[ -n "$dir" ] || dir="$("$REAL" rev-parse --git-common-dir)/hooks"
hook="$dir/$NAME"
@FORWARD@
"""

CHECKS = {
    "pre-push": 'echo "conductor guard ($KIND attempt): refused: git push is never allowed" >&2\nexit 1',
    "reference-transaction": r"""tmp=$(mktemp) || exit 1
cat >"$tmp"
if [ "$1" = prepared ]; then
  while read -r old new ref; do
    case $ref in refs/heads/*)
      case $new in *[!0]*) ;; *)
        echo "conductor guard ($KIND attempt): refused: deleting $ref (the loop cleans up branches)" >&2
        rm -f "$tmp"; exit 1 ;;
      esac ;;
    esac
    if [ "$ref" = "refs/heads/$DEF" ] && [ "$KIND" != landing ]; then
      echo "conductor guard ($KIND attempt): refused: moving $DEF is only for a landing attempt" >&2
      rm -f "$tmp"; exit 1
    fi
  done <"$tmp"
fi""",
}
REFUSE = """#!/bin/sh
echo "conductor guard: refused: no credentials and no push transport in a conductor attempt" >&2
exit 1
"""
SSH = r"""#!/bin/sh
# Conductor ssh wrapper: fetch (upload-pack) goes through, push (receive-pack) never does.
for a in "$@"; do
  case $a in *receive-pack*) echo "conductor guard: refused: git push over ssh" >&2; exit 1 ;; esac
done
exec /bin/sh -c "${CONDUCTOR_REAL_SSH:-ssh} \"\$@\"" ssh "$@"
"""
# A push URL that can never be reached: an empty pushInsteadOf prefix matches every URL.
PUSH_SINK = "/nonexistent/conductor-push-refused/"

FORWARD_PLAIN = '[ -x "$hook" ] || exit 0\nexec "$hook" "$@"'
FORWARD_STDIN = ('[ -x "$hook" ] || { rm -f "$tmp"; exit 0; }\n'
                 '"$hook" "$@" <"$tmp"\nrc=$?\nrm -f "$tmp"\nexit $rc')


def real_git(skip_dir=None):
    path = os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep)
                           if d and d != str(skip_dir))
    g = shutil.which("git", path=path) or "/usr/bin/git"
    return str(Path(g).resolve())


def build_guard(d, kind, default_branch):
    """Write <d>/bin/git and <d>/hooks/<every hook>. Returns (bin dir, hooks dir)."""
    d = Path(d)
    b, h = d / "bin", d / "hooks"
    b.mkdir(parents=True, exist_ok=True)
    h.mkdir(parents=True, exist_ok=True)
    git = real_git(b)
    common = {"@REAL@": _q(git), "@KIND@": _q(kind), "@DEF@": _q(default_branch)}

    def fill(text, extra):
        for k, v in {**common, **extra}.items():
            text = text.replace(k, v)
        return text

    for name, text in (("git", fill(SHIM, {})), ("refuse", REFUSE), ("ssh", SSH)):
        (d / name if name != "git" else b / name).write_text(text)
        (d / name if name != "git" else b / name).chmod(0o755)
    for name in hook_names(git):
        f = h / name
        f.write_text(fill(HOOK, {"@NAME@": _q(name), "@CHECK@": CHECKS.get(name, ""),
                                 "@FORWARD@": FORWARD_STDIN if name == "reference-transaction"
                                 else FORWARD_PLAIN}))
        f.chmod(0o755)
    return b, h


def remotes(repo):
    r = subprocess.run(["git", "-C", str(repo), "remote"], capture_output=True, text=True)
    return r.stdout.split() if r.returncode == 0 else []


def guard_env(env, bin_dir, hooks_dir, kind, default_branch, remote_names=()):
    """The hard stop below the hooks: children inherit it, and `--no-verify` or an absolute-path
    git does not skip it. Each named remote's pushurl list is reset to PUSH_SINK alone (so the
    repo's own pushurl or a more specific pushInsteadOf no longer wins), any other push URL is
    rewritten to PUSH_SINK by an empty pushInsteadOf prefix, ssh refuses receive-pack, and no
    kind keeps a credential helper (the supervisor runs a landing attempt's fetch beforehand)."""
    env = dict(env)
    d = Path(hooks_dir).parent
    refuse = str(d / "refuse")
    cfg = [("core.hooksPath", str(hooks_dir)), (f"url.{PUSH_SINK}.pushInsteadOf", "")]
    for r in remote_names:  # an empty value resets the list (git 2.46+), then the sink is the only one
        cfg += [(f"remote.{r}.pushurl", ""), (f"remote.{r}.pushurl", PUSH_SINK)]
    cfg += [("credential.helper", ""), ("core.askPass", refuse)]  # an empty helper resets the list
    env["GIT_ASKPASS"] = refuse
    n = int(env.get("GIT_CONFIG_COUNT") or 0)
    for i, (k, v) in enumerate(cfg, n):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    if env.get("GIT_SSH_COMMAND") and "CONDUCTOR_REAL_SSH" not in env:
        env["CONDUCTOR_REAL_SSH"] = env["GIT_SSH_COMMAND"]
    env.update({"GIT_CONFIG_COUNT": str(n + len(cfg)), "CONDUCTOR_ATTEMPT_KIND": kind,
                "CONDUCTOR_DEFAULT_BRANCH": default_branch, "GIT_TERMINAL_PROMPT": "0",
                "GIT_SSH_COMMAND": _q(d / "ssh"), "GIT_SSH_VARIANT": "ssh",
                "PATH": os.pathsep.join([str(bin_dir), env.get("PATH", "")])})
    return env


def guard_settings(env):
    """The guard's variables as a --settings env block. Claude Code applies the user's settings
    env to every tool call, so a user GIT_CONFIG_COUNT there would cut the guard's config entries
    (core.hooksPath among them) off the end. A --settings block wins over the user's settings.
    The block sits on the argv, which every local user can read, so it carries only the keys
    guard_env writes and the config entries it counts, and refuses one that looks like a secret."""
    n = int(env.get("GIT_CONFIG_COUNT") or 0)
    names = ["GIT_CONFIG_COUNT", "GIT_ASKPASS", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT",
             "GIT_TERMINAL_PROMPT", "PATH", "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"]
    names += [f"GIT_CONFIG_{x}_{i}" for i in range(n) for x in ("KEY", "VALUE")]
    names += [k for k in env if k.startswith("CONDUCTOR_") and k != "CONDUCTOR_REAL_SSH"]
    keep = {k: env[k] for k in names if k in env}
    for i in range(n):
        key = keep.get(f"GIT_CONFIG_KEY_{i}", "").lower()
        if any(w in key for w in ("extraheader", "token", "password", "secret", "auth")):
            raise P.Refused(f"git config entry {key!r} looks like a credential; it would show on the argv")
    return json.dumps({"env": keep})


# ---------- the session's PATH, cwd, prompt and command line ----------

def session_path(path):
    """C1: launchd's PATH has no node, so plugin hooks fail. Put the dirs that hold node, rtk
    and claude ahead of it, plus anything in $CONDUCTOR_EXTRA_PATH."""
    dirs = [d for d in os.environ.get("CONDUCTOR_EXTRA_PATH", "").split(os.pathsep) if d]
    home = Path.home()
    cands = [os.path.dirname(w) for t in ("node", "rtk", "claude") if (w := shutil.which(t, path=path))]
    cands += ["/opt/homebrew/bin", "/usr/local/bin", str(home / ".local" / "bin")]
    cands += sorted((str(x) for x in (home / ".nvm" / "versions" / "node").glob("*/bin")), reverse=True)[:1]
    for c in cands:
        if any(os.access(os.path.join(c, t), os.X_OK) for t in ("node", "rtk", "claude")):
            dirs.append(c)
    seen, out = set(), []
    for d in dirs + path.split(os.pathsep):
        if d and d not in seen:
            seen.add(d)
            out.append(d)
    return os.pathsep.join(out)


def _inside(path, roots):
    rp = os.path.realpath(path)
    return any(r and os.path.commonpath([rp, os.path.realpath(r)]) == os.path.realpath(r) for r in roots)


def check_packet(a, pdir):
    """The packet and every path it names sit inside the programme dir or the run dir."""
    pk = a.get("packet")
    if not pk:
        return
    roots = [str(pdir), a.get("run_dir")]
    if not _inside(pk, [str(pdir)]):
        raise P.Refused(f"packet {pk} is outside the programme dir")
    data = json.loads(Path(pk).read_text())
    paths = data.get("paths") or []
    paths = list(paths.values()) if isinstance(paths, dict) else list(paths)
    for x in paths:
        if not isinstance(x, str) or not _inside(x, roots):
            raise P.Refused(f"packet path {x!r} is outside the programme dir and the run dir")


def session_cwd(a):
    if a["kind"] == "landing":  # C2: the run's work worktree lives outside the repo; read it from state
        st = Path(a["run_dir"]) / "state.json"
        try:
            work = json.loads(st.read_text())["_run"]["work"]
        except (OSError, ValueError, KeyError, TypeError):
            raise P.Refused(f"no _run.work in {st}")
        if not os.path.isdir(work):
            raise P.Refused(f"_run.work {work} is not a directory")
        return work
    return a.get("cwd") or a.get("run_dir") or os.getcwd()


def landing_rules(pid, aid):
    me = Path(__file__).resolve()
    return (
        "You are a headless conductor landing attempt. Rules for this session:\n"
        "1. Run the merge review for every diff, trivial and docs-only diffs included. Never skip it.\n"
        f"2. After the review, record it: python3 {me} review {pid} {aid} --reviewer <reviewer name> "
        "--verdict <verdict>\n"
        "3. Prefix the squash commit command, and only that one command, with "
        "ALLOW_FOREIGN_BRANCH_COMMIT=1. Never export it or set it for any other command.\n"
        "4. Never push, prune, remove a worktree or delete a branch. Post no Agent X ask: take the "
        "recommended default at every question and stop after landing on the local default branch.\n"
        "5. The supervisor already ran `git fetch --all --prune` with the user's credentials before this "
        "session started. This session has no git credentials, so a `git fetch` or `git pull` that needs "
        "the network is expected to fail. A failed fetch is not a reason to stop: carry on with the refs "
        "already fetched, and use `git merge --ff-only @{u}` where /merge says `git pull --ff-only`.")


def default_prompt(a):
    if a["kind"] == "run":
        return f"/driver --background {a['run_dir']}"
    if a["kind"] == "landing":
        return "/merge"
    if a["kind"] == "exception":
        return f"/conductor --event {a['packet']}"
    raise P.Refused(f"a {a['kind']} attempt needs --prompt-file")


def session_argv(a, pid, claude, session_id, env=None):
    if a["kind"] == "command":
        if not a.get("argv"):
            raise P.Refused("a command attempt needs its argv after --")
        return list(a["argv"])
    # a retry after an API error resumes the dead session; --session-id with --resume needs --fork-session
    sess = ["--resume", a["resume_session_id"]] if a.get("resume_session_id") else ["--session-id", session_id]
    argv = [claude, "-p", a.get("prompt") or default_prompt(a), *sess,
            "--output-format", "json", "--permission-mode", "auto", "--permission-prompts", "none"]
    if a["kind"] == "landing":
        argv += ["--append-system-prompt", landing_rules(pid, a["id"])]
    if env is not None:
        argv += ["--settings", guard_settings(env)]
    argv += ["--allowedTools", *allow_list()]  # deliver, never ask: the wrapper posts a link and nothing else
    return argv + ["--disallowedTools", *deny_list(a["kind"])]  # last: the flag takes every word after it


def session_env(a, pid, root, pdir, sup_start, cwd):
    env = {k: v for k, v in os.environ.items() if k != "ALLOW_FOREIGN_BRANCH_COMMIT"}  # C3: never session-wide
    env["PATH"] = session_path(env.get("PATH", ""))
    env.update(CONDUCTOR_PROGRAMME=pid, CONDUCTOR_ATTEMPT_ID=a["id"],
               CONDUCTOR_STATE_DIR=str(P.state_root(root)))
    if a["kind"] == "run":  # ticket 190: the driver lock's owner is this supervisor, its token the attempt id
        env.update(DRIVER_OWNER_PID=str(os.getpid()), DRIVER_OWNER_PID_START=sup_start or "",
                   DRIVER_LOCK_TOKEN=a["id"])
    if a.get("cap_s"):
        env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] = str(int(a["cap_s"] * 1000))
    b, h = build_guard(pdir / "attempts" / f"{a['id']}.guard", a["kind"], a["default_branch"])
    return guard_env(env, b, h, a["kind"], a["default_branch"], remotes(cwd))


def headless(repo, prompt_file, log, branch=None, claude="claude"):
    """Start one ad hoc headless session (claude -p) that cannot ship: the same deny list, allow
    list and git guard as a conductor run attempt, with no programme behind it. The session's git
    refuses every push and every move of the default branch, whatever the command looks like."""
    repo, log = os.path.abspath(repo), os.path.abspath(log)
    prompt = Path(prompt_file).read_text()  # read before chdir: a relative path stays valid
    if not prompt.strip():
        raise P.Refused(f"empty prompt in {prompt_file}")
    branch = branch or default_branch(repo)
    if not branch:
        raise P.Refused(f"no origin/HEAD in {repo}: pass --default-branch so the guard keys on it")
    import tempfile
    guard_dir = Path(tempfile.mkdtemp(prefix="headless-guard-"))
    b, h = build_guard(guard_dir, "run", branch)
    env = {k: v for k, v in os.environ.items() if k != "ALLOW_FOREIGN_BRANCH_COMMIT"}
    env["PATH"] = session_path(env.get("PATH", ""))
    env.setdefault("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "0")  # background subagents outlive the turn
    env = guard_env(env, b, h, "run", branch, remotes(repo))
    argv = [claude, "-p", prompt, "--permission-mode", "auto", "--permission-prompts", "none",
            "--settings", guard_settings(env),
            "--allowedTools", *allow_list(), "--disallowedTools", *deny_list("run")]
    try:
        with open(log, "a") as out:
            return subprocess.run(argv, cwd=repo, env=env, stdout=out, stderr=out).returncode
    finally:
        shutil.rmtree(guard_dir, ignore_errors=True)


# ---------- worktree locks (spike C9: `git worktree remove` has no hook) ----------

def run_worktrees(a):
    """The worktrees the run dir's state.json names: `_run.work` and any ticket `worktree`."""
    try:
        st = json.loads((Path(a["run_dir"]) / "state.json").read_text())
        ws = [st.get("_run", {}).get("work")] + [v.get("worktree") for v in st.values() if isinstance(v, dict)]
    except (OSError, ValueError, TypeError, AttributeError):
        return []
    return sorted({w for w in ws if isinstance(w, str) and os.path.isdir(w)})


def lock_worktrees(paths, aid):
    """Lock each worktree for the attempt. Returns the ones this call locked: one already
    locked (by a person or another attempt) is left as it is, and never unlocked by us."""
    out = []
    for w in paths:
        r = subprocess.run(["git", "-C", w, "worktree", "lock", "--reason", LOCK_PREFIX + aid, w],
                           capture_output=True, text=True)
        if r.returncode == 0:
            out.append(w)
    return out


def unlock_worktrees(paths):
    for w in paths:
        subprocess.run(["git", "-C", w, "worktree", "unlock", w], capture_output=True)


LOCK_PREFIX = "conductor-attempt-"


def lock_owners(paths):
    """{realpath: attempt id} for every worktree, in the repos of `paths`, that a conductor
    attempt holds locked (porcelain `locked conductor-attempt-<id>`). One git call per path."""
    out = {}
    for w in paths:
        if not os.path.isdir(w):
            continue
        r = subprocess.run(["git", "-C", w, "worktree", "list", "--porcelain"], capture_output=True, text=True)
        for block in r.stdout.split("\n\n"):
            lines = block.splitlines()
            if not lines or not lines[0].startswith("worktree "):
                continue
            for ln in lines[1:]:
                if ln.startswith("locked " + LOCK_PREFIX):
                    out[os.path.realpath(lines[0][len("worktree "):])] = ln[len("locked " + LOCK_PREFIX):]
    return out


def _lock_paths(a):
    return set(a.get("locked") or []) | set(run_worktrees(a))


def release_locks(a):
    """Unlock each worktree whose lock reason names this attempt (the ones it recorded, or its run
    names: it may have died before recording them), then check. True only when none is left.
    Every other lock is left alone."""
    paths = _lock_paths(a)
    unlock_worktrees([w for w, o in lock_owners(paths).items() if o == a["id"]])
    return a["id"] not in lock_owners(paths).values()


def release_stale_locks(attempts):
    """Unlock any worktree still locked by an attempt that is already `exited` or `lost` (a
    supervisor that crashed after its terminal commit, or an unlock that failed)."""
    done = {a["id"] for a in attempts if a["status"] in ("exited", "lost")}
    paths = set().union(*(_lock_paths(a) for a in attempts if a["id"] in done)) if done else set()
    # ponytail: re-lists every finished attempt's worktrees each sweep; record "released" if this gets slow
    stale = [w for w, o in lock_owners(paths).items() if o in done]
    unlock_worktrees(stale)
    return stale


# ---------- the supervisor ----------

def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def kill_group(pgid, grace, proc=None):
    """TERM the group, then KILL whatever is left after `grace` seconds. `proc` (the leader)
    is reaped while waiting, or its zombie would keep the group alive."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        end = time.time() + (grace if sig == signal.SIGTERM else 5)
        while time.time() < end and _group_alive(pgid):
            if proc is not None:
                proc.poll()
            time.sleep(0.05)
        if not _group_alive(pgid):
            return


class _Signalled(Exception):
    pass


def supervise(pid, aid, root=None):
    pdir = P._paths(root, pid)[0]
    a = _attempt(P.open_programme(pid, root), aid)
    me, my_start = os.getpid(), lstart(os.getpid())
    session_id = a.get("resume_session_id") or str(uuid.uuid4())
    try:
        P.transact(pid, "attempt-start", {"id": aid, "supervisor": {"pid": me, "pid_start": my_start},
                                          "session_id": session_id, "ts": time.time()}, root)
    except P.Refused as e:
        print(f"attempt.py: not starting: {e}", file=sys.stderr)
        return 4

    def finish(code, reason):
        P.transact(pid, "attempt-exit", {"id": aid, "exit_code": code, "reason": reason,
                                         "ts": time.time()}, root)

    if not my_start:  # sweep could never match this supervisor, so a live attempt would look dead
        print("attempt.py: refused: supervisor start time unknown (ps failed)", file=sys.stderr)
        finish(None, "refused: supervisor start time unknown (ps failed)")
        return 5

    adir = pdir / "attempts"
    adir.mkdir(parents=True, exist_ok=True)
    try:
        check_packet(a, pdir)
        cwd = session_cwd(a)
        env = session_env(a, pid, root, pdir, my_start, cwd)
        claude = os.environ.get("CONDUCTOR_CLAUDE_BIN") or shutil.which("claude", path=env["PATH"]) or "claude"
        argv = session_argv(a, pid, claude, session_id, env)
    except (P.Refused, OSError, ValueError) as e:
        print(f"attempt.py: refused: {e}", file=sys.stderr)
        finish(None, f"refused: {e}")
        return 5

    hb = adir / f"{aid}.heartbeat"
    beat = _env_float("CONDUCTOR_HEARTBEAT_S", 60)
    grace = _env_float("CONDUCTOR_KILL_GRACE_S", 30)
    cap = a.get("cap_s")

    def on_signal(*_):
        raise _Signalled()

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, on_signal)
    locked = lock_worktrees(run_worktrees(a), aid) if a["kind"] in MODEL_KINDS else []
    try:
        return _supervise_child(a, pid, aid, root, adir, argv, cwd, env, hb, beat, grace, cap, locked, finish)
    finally:
        unlock_worktrees(locked)


# The child waits on a pipe until the supervisor has recorded it, so a child that is not on the
# record never runs: if the supervisor dies first, the pipe closes, `read` fails and the wrapper
# exits before it execs. That is why `sweep` may treat `child: None` as "nothing runs".
GATE = 'read -r _ || exit 1; exec "$@" </dev/null'


def start_gated(argv, cwd, env, log):
    """Start argv behind the gate in its own session. Returns (proc, release): release() lets it
    exec, release(go=False) (or the supervisor dying) makes it exit without running argv."""
    r, w = os.pipe()
    try:
        proc = subprocess.Popen(["/bin/sh", "-c", GATE, "conductor-gate", *argv], cwd=cwd, env=env,
                                stdin=r, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    except OSError:
        os.close(w)
        raise
    finally:
        os.close(r)

    def release(go=True):
        try:
            if go:
                os.write(w, b"go\n")
        finally:
            os.close(w)
    return proc, release


def supervisor_fetch(cwd, log):
    """A landing child has no credentials, so the supervisor fetches for it first. A failure is
    logged, not fatal: the child carries on with the refs it has."""
    log.write(b"conductor: git fetch --all --prune (supervisor, user credentials)\n")
    log.flush()
    try:
        r = subprocess.run(["git", "-C", cwd, "fetch", "--all", "--prune"], stdin=subprocess.DEVNULL,
                           stdout=log, stderr=subprocess.STDOUT, timeout=600)
        return r.returncode
    except (OSError, subprocess.TimeoutExpired) as e:
        log.write(f"conductor: fetch failed: {e}\n".encode())
        return None


def _supervise_child(a, pid, aid, root, adir, argv, cwd, env, hb, beat, grace, cap, locked, finish):
    with open(adir / f"{aid}.log", "ab") as log:
        if env.get("CONDUCTOR_ATTEMPT_KIND") == "landing":
            supervisor_fetch(cwd, log)
        try:
            proc, release = start_gated(argv, cwd, env, log)
        except OSError as e:
            finish(None, f"refused: {e}")
            return 5
        reason = "exit"
        child_start = lstart(proc.pid)
        if not child_start:  # an unverifiable child could never be swept: it never runs
            release(go=False)
            proc.wait()
            finish(None, "refused: child start time unknown (ps failed)")
            return 5
        try:
            try:
                P.transact(pid, "attempt-child", {"id": aid, "child": {
                    "pid": proc.pid, "pid_start": child_start, "pgid": proc.pid}, "locked": locked}, root)
            except BaseException:
                release(go=False)  # never recorded, so never run
                proc.wait()
                raise
            release()
            t0 = time.time()
            tried = set(run_worktrees(a)) if a["kind"] in MODEL_KINDS else None
            while True:
                hb.touch()
                if tried is not None:  # ticket worktrees a background run creates mid-attempt
                    fresh = [w for w in run_worktrees(a) if w not in tried]
                    tried.update(fresh)
                    got = lock_worktrees(fresh, aid)
                    if got:
                        locked.extend(got)  # in place: supervise's finally unlocks these too
                        P.transact(pid, "attempt-locked", {"id": aid, "locked": got}, root)
                left = beat if cap is None else min(beat, cap - (time.time() - t0))
                try:
                    proc.wait(timeout=max(left, 0.01))
                    break
                except subprocess.TimeoutExpired:
                    if cap is not None and time.time() - t0 >= cap:
                        reason = "cap"
                        kill_group(proc.pid, grace, proc)
                        proc.wait()
                        break
        except _Signalled:
            reason = "supervisor-signalled"
            kill_group(proc.pid, grace, proc)
            proc.wait()
        kill_group(proc.pid, grace, proc)  # C5: reap whatever the session left in its group
    finish(proc.returncode, reason)
    return 0


def child_gone(c):
    """True only when the recorded child and its group are verifiably gone. A live pid with
    the recorded start time is the child; no process at that pid but a live group is what it
    left. A pid held by a different process means the group is gone (a pid is never reused
    while a group of that id exists)."""
    if not c:
        return True
    if pid_alive(c["pid"], c["pid_start"]):
        return False
    return not (lstart(c["pid"]) is None and _group_alive(c["pgid"]))


def stop_orphan(c, grace):
    """Kill a lost supervisor's child group (TERM, then KILL). True if it is verifiably gone."""
    if child_gone(c):
        return True
    try:
        kill_group(c["pgid"], grace)
    except OSError:  # not ours to signal: cannot verify
        return False
    return child_gone(c)


def sweep(pid, root=None, now=None):
    """Mark lost attempts. Returns the ids marked. A `running` attempt whose supervisor is gone
    is marked lost (retryable) only after its child is killed and verified dead; otherwise it
    stays `running` and gets one `stall` event."""
    now = time.time() if now is None else now
    marked = []
    grace = _env_float("CONDUCTOR_KILL_GRACE_S", 30)
    attempts = list(P.open_programme(pid, root).get("attempts", {}).values())
    for a in attempts:
        if a["status"] == "spawning" and not a["supervisor"] and now - a["created"] >= LOST_AFTER:
            reason = "no supervisor within 2 min"
        elif a["status"] == "running" and not pid_alive(a["supervisor"]["pid"], a["supervisor"]["pid_start"]):
            reason = "supervisor gone"
            if not stop_orphan(a.get("child"), grace):
                if not a.get("stall_event"):
                    try:
                        P.transact(pid, "attempt-stall", {"id": a["id"], "detail": (
                            f"attempt {a['id']}: supervisor gone and child pid {a['child']['pid']} "
                            "could not be verified dead")}, root)
                    except P.Refused:
                        pass
                continue
        else:
            continue
        # Locks go first and are checked, so a crash here leaves a non-terminal attempt that the
        # next sweep retries. Its child is verified dead, or was never released.
        if not release_locks(a):
            continue
        try:
            P.transact(pid, "attempt-lost", {"id": a["id"], "reason": reason, "now": now}, root)
            marked.append(a["id"])
        except P.Refused:  # it moved under us (a supervisor started); leave it
            pass
    release_stale_locks(list(P.open_programme(pid, root).get("attempts", {}).values()))
    return marked


# ---------- recording a new attempt ----------

def default_branch(repo):
    """The repo's origin/HEAD branch, or None. Never guessed: a wrong default branch would let a
    run attempt move the real one."""
    r = subprocess.run(["git", "-C", repo, "rev-parse", "--abbrev-ref", "origin/HEAD"],
                       capture_output=True, text=True)
    out = r.stdout.strip()
    return out[len("origin/"):] if r.returncode == 0 and out.startswith("origin/") else None


def new_attempt(pid, kind, root=None, run=None, event=None, run_dir=None, cwd=None, packet=None,
                prompt=None, argv=None, branch=None, cap=None, label=None, now=None):
    rec = make_record(P.open_programme(pid, root), kind, run, event, run_dir, cwd, packet, prompt,
                      argv, branch, cap, label, now)
    P.transact(pid, "attempt-new", {"attempt": rec}, root)
    return rec["id"]


def make_record(p, kind, run=None, event=None, run_dir=None, cwd=None, packet=None, prompt=None,
                argv=None, branch=None, cap=None, label=None, now=None):
    """The `spawning` record for op attempt-new. loop.py builds one inside its own transaction."""
    r = next((r for r in p["runs"] if r["id"] == run), {})
    repo = r.get("repo") or cwd or os.getcwd()
    branch = branch or r.get("default_ref") or (default_branch(repo) if os.path.isdir(repo) else None)
    if not branch:
        raise P.Refused("no default branch: pass --default-branch, set the run's default_ref, "
                        "or set origin/HEAD (git remote set-head origin -a)")
    aid = f"{kind}-{int(time.time())}-{secrets.token_hex(3)}"
    rec = {"id": aid, "kind": kind, "run": run, "event": event, "run_dir": run_dir, "cwd": cwd,
           "packet": packet, "prompt": prompt, "argv": argv, "label": label,
           "default_branch": branch,
           "cap_s": cap if cap is not None else CAPS.get(kind),
           "created": time.time() if now is None else now}
    return rec


def main(argv):
    rest = []
    if "--" in argv:
        i = argv.index("--")
        argv, rest = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="attempt.py")
    ap.add_argument("--root", help="state root (default $CONDUCTOR_STATE_DIR or ~/.claude/state/programmes)")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("new"); s.add_argument("id"); s.add_argument("--kind", required=True, choices=KINDS)
    for f in ("--run", "--run-dir", "--cwd", "--packet", "--prompt-file", "--default-branch", "--label"):
        s.add_argument(f)
    s.add_argument("--event", type=int); s.add_argument("--cap", type=float)
    s = sub.add_parser("run"); s.add_argument("id"); s.add_argument("attempt")
    s = sub.add_parser("sweep"); s.add_argument("id"); s.add_argument("--now", type=float)
    s = sub.add_parser("review"); s.add_argument("id"); s.add_argument("attempt")
    s.add_argument("--reviewer", required=True); s.add_argument("--verdict", required=True)
    s = sub.add_parser("deny"); s.add_argument("kind", choices=MODEL_KINDS)
    s = sub.add_parser("headless"); s.add_argument("repo"); s.add_argument("prompt_file")
    s.add_argument("log"); s.add_argument("--default-branch")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_usage()
        return 2
    try:
        if a.cmd == "new":
            prompt = Path(a.prompt_file).read_text() if a.prompt_file else None
            print(new_attempt(a.id, a.kind, a.root, a.run, a.event, a.run_dir, a.cwd, a.packet, prompt,
                              rest or None, a.default_branch, a.cap, a.label))
        elif a.cmd == "run":
            return supervise(a.id, a.attempt, a.root)
        elif a.cmd == "sweep":
            for x in sweep(a.id, a.root, a.now):
                print(f"lost {x}")
        elif a.cmd == "review":
            P.transact(a.id, "attempt-review", {"id": a.attempt, "reviewer": a.reviewer,
                                                "verdict": a.verdict, "ts": time.time()}, a.root)
            print(f"recorded review on {a.attempt}")
        elif a.cmd == "deny":
            print("\n".join(deny_list(a.kind)))
        elif a.cmd == "headless":
            return headless(a.repo, a.prompt_file, a.log, a.default_branch)
    except P.Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
