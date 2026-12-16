"""Fixture harness for the conductor loop: a throwaway repo, a temp HOME and state root, and the
stub `claude` beside this file. Used by skills/conductor/assets/test_loop.py."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
STUB_CLAUDE = HERE / "claude"


class Fixture:
    """Everything under one temp dir. Time is compressed: a 60 s heartbeat is `beat` seconds."""

    def __init__(self, beat=0.05):
        self.tmp = Path(tempfile.mkdtemp(prefix="loop-fixture-"))
        self.home, self.root, self.stub = self.tmp / "home", self.tmp / "state", self.tmp / "stub"
        for d in (self.home, self.root, self.stub, self.stub / "nohooks"):
            d.mkdir()
        self.repo = self.tmp / "repo"
        gitdir = os.path.dirname(shutil.which("git") or "/usr/bin/git")
        self.env = {
            "PATH": os.pathsep.join([gitdir, os.path.dirname(sys.executable), "/usr/bin", "/bin"]),
            "HOME": str(self.home), "TMPDIR": str(self.tmp), "CONDUCTOR_STATE_DIR": str(self.root),
            "CONDUCTOR_CLAUDE_BIN": str(STUB_CLAUDE), "CONDUCTOR_HEARTBEAT_S": str(beat),
            "CONDUCTOR_KILL_GRACE_S": "1", "CONDUCTOR_XAGENT": str(self.tmp / "xagent-ask"),
            "CONDUCTOR_BOARD_URL": "http://127.0.0.1:9/wip",  # a dead port: tests never probe a real board
            "STUB_DIR": str(self.stub), "STUB_SCENARIO": str(self.tmp / "scenario.json"),
            "GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}
        xa = self.tmp / "xagent-ask"
        xa.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{self.stub}/xagent.log"\n')
        xa.chmod(0o755)
        self.old = dict(os.environ)
        os.environ.update(self.env)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        (self.repo / "README").write_text("fixture\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")
        self.scenario({})

    def git(self, *a, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.repo), *a], check=True, capture_output=True,
                              text=True).stdout.strip()

    def scenario(self, s):
        (self.tmp / "scenario.json").write_text(json.dumps(s))

    def plan(self, runs, land_order=None):
        """runs: [(id, tickets, depends_on)]"""
        return {"label": "fixture", "land_order": land_order or [r[0] for r in runs],
                "runs": [{"id": i, "repo": str(self.repo), "default_ref": "main", "tickets": t,
                          "depends_on": d, "gate": "true"} for i, t, d in runs]}

    def lines(self, name):
        f = self.stub / name
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def close(self):
        """Kill every supervisor and session group still alive, then remove the temp dir."""
        for d in self.root.iterdir() if self.root.exists() else []:
            f = d / "programme.json"
            if not f.exists():
                continue
            for a in json.loads(f.read_text()).get("attempts", {}).values():
                for who in (a.get("child") or {}).get("pgid"), (a.get("supervisor") or {}).get("pid"):
                    if who:
                        try:
                            os.killpg(who, signal.SIGKILL)
                        except OSError:
                            pass
        time.sleep(0.1)
        os.environ.clear()
        os.environ.update(self.old)
        shutil.rmtree(self.tmp, ignore_errors=True)
