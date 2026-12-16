"""Run the conductor suite clean inside a conductor attempt.

An attempt puts a git guard in front of everything it starts: a shim directory on PATH, CONDUCTOR_*
and DRIVER_* variables, an ssh and askpass wrapper, and GIT_CONFIG_COUNT/KEY_n/VALUE_n overrides
(pushurl, pushInsteadOf, hooksPath). The suite's fixtures build their own guards and push to
throwaway local origins, so the outer guard turned 23 tests red whenever the land gate ran inside an
attempt. Strip it for this test process only; the attempt's own processes keep their guard.
"""
import os
import re

GUARD_VAR = re.compile(r"CONDUCTOR_|DRIVER_|GIT_CONFIG_(COUNT$|KEY_\d+$|VALUE_\d+$)"
                       r"|GIT_SSH_COMMAND$|GIT_SSH_VARIANT$|GIT_ASKPASS$")

if os.environ.get("CONDUCTOR_ATTEMPT_ID"):
    for k in [k for k in os.environ if GUARD_VAR.match(k)]:
        del os.environ[k]
    os.environ["PATH"] = os.pathsep.join(
        p for p in os.environ.get("PATH", "").split(os.pathsep) if not p.rstrip("/").endswith(".guard/bin"))
