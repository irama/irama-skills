# 06: Investigate a run, and Resume a conductor run, from the cleanup brief

**Spec:** [docs/specs/cleanup-fixes.md, section 6](../../../specs/cleanup-fixes.md).

**What to build:** ticking Investigate on a run question starts one read-only thread that reports what the run finished and what it recommends; ticking Resume on a conductor run starts one thread that resumes the run through the conductor and then flushes.

**Blocked by:** 05 (run rows and the Investigate option).

**Status:** ready-for-agent

## What to do

- `skills/cleanup/resume.py`: add a run launch, one per run row, targeted at the run's work worktree, or the repo's main checkout when that worktree is gone. Keep `MAX_LAUNCH`, the active-card check and the done-bubble fallback.
- Investigate prompt: read the run's programme record (if any), its `state.json`, journal and attempt logs, and its member worktrees; change no file; write a closing note (the prune skill's closing template) saying what finished, what did not, and the recommended road with its reason.
- Resume for a conductor run: the command is `/conductor <programme-id>` with the instruction to resume the named run and then run `/flush`. Add `/conductor` to `ALLOWED_VERBS`. No handoff needed. Resume for a stand-alone driver run keeps today's handoff path.
- `apply.py`: route `Investigate` and the conductor `Resume` through the new launch; remove `Investigate` from `UNSUPPORTED`.
- Update `skills/cleanup/SKILL.md` and `docs/specs/cleanup.md` section 6.

## Traps

- Every launch is counted against `MAX_LAUNCH` per cleanup run; a run with 16 members counts once.
- The launcher is injected as `tools["orca_launch"]`; tests must never start a real thread.
- The flush instruction is only for the conductor Resume road the owner ticked. Investigate must never merge, push or flush.
- No absolute `/Users/...` path in prompts or code.

## Acceptance

- [ ] `test_resume.py`: a conductor run row answered Resume produces one launch whose prompt starts with `/conductor <programme-id>` and contains the run id and `/flush`.
- [ ] An Investigate answer produces one launch whose prompt says read-only and names the run; with the cap reached, it falls back to a done bubble.
- [ ] A conductor run whose work worktree is gone launches in the repo's main checkout.
- [ ] Gate (the programme's land gate, run from the repo root): `bash scripts/test.sh skills/conductor/assets -q && for f in skills/cleanup/test_*.py skills/jobs/assets/test_sweep_done.py; do python3 "$f" >/dev/null || { echo "FAIL $f"; exit 1; }; done` passes. The cleanup and jobs tests are plain self-check scripts (run one as `python3 skills/cleanup/test_discover.py`); pytest cannot collect `skills/cleanup` because those scripts call `sys.exit` on import. New cleanup tests follow the same script style.
