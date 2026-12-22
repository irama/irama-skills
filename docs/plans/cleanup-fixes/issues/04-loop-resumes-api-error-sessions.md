# 04: The conductor resumes a run session that died on an API error

**Spec:** [docs/specs/cleanup-fixes.md, section 3](../../../specs/cleanup-fixes.md). ADR 0004, decision 4.

**What to build:** a run attempt that ends with no `finished.json` because Claude hit an API error (timeout, overload) is resumed in the same session, up to twice per run, with no stall event and no exception session.

**Blocked by:** 03 (same file, loop.py).

**Status:** ready-for-agent

## What to do

- In `skills/conductor/assets/loop.py` `settle()`, on the no-`finished.json` branch for a `run` attempt: read the attempt log (`<programme-dir>/attempts/<attempt-id>.log`), take the last JSON object, and check `terminal_reason == "api_error"` and `session_id == attempt["session_id"]`.
- If both hold and `run.api_retries < API_RETRY_CAP` (2): apply one new atomic op through `P.transact` that settles the attempt, increments `api_retries`, stores `resume_session_id`, and moves the run to `waiting`, in one write. Otherwise raise the `stall` exactly as today.
- In `op_start_run()` (and `attempt.py` `session_argv`/`supervise`): when the run holds `resume_session_id`, the new attempt consumes and clears it in the same write, its argv omits `--session-id` and adds `--resume <id>`, and the attempt records that id as its `session_id`.
- Add the new run fields to whatever schema check `programme.py validate` uses, with defaults for old programmes.
- Document in `docs/specs/conductor.md` and `skills/conductor/SKILL.md` (event table area).

## Traps

- Codex verified: Claude refuses `--session-id` together with `--resume` unless `--fork-session` is given, and a fork is a different session. Omit `--session-id`; do not add `--fork-session`.
- `EXCEPTION_CAP` counts exception sessions; do not reuse it for API retries.
- The log is the whole stdout of `claude -p --output-format json`; the result object is the last line but other text may precede it. Parse from the end, tolerate garbage, and treat any parse failure as "not an API error".
- The log can be large (the real one is tens of KB per line). Read the tail only (for example the last 256 KB).
- A crash between settle and start must never start two attempts or lose the resume id: that is why it is one write each side.
- Real example for shape (do not copy paths into the repo): `~/.claude/state/programmes/nav-part-two-20261217/attempts/run-1797525497-58d801.log`, last line.

## Acceptance

- [ ] `test_loop.py`: an ended run attempt whose log ends with `{"type":"result","terminal_reason":"api_error","session_id":"<the attempt's id>",...}` leaves no stall event, the run `waiting`, `api_retries == 1`, `resume_session_id` set.
- [ ] `test_attempt.py`: the next run attempt's argv contains `--resume <id>` and no `--session-id`; the run's `resume_session_id` is cleared; the attempt's `session_id` equals the id.
- [ ] The third API error on one run raises a `stall`. A log ending with `terminal_reason: "completed"`, a mismatched session id, an empty log, or a non-JSON tail each raises a `stall`.
- [ ] `programme.py validate` passes on an old programme file with no `api_retries` field.
- [ ] Gate (the programme's land gate, run from the repo root): `bash scripts/test.sh skills/conductor/assets -q && for f in skills/cleanup/test_*.py skills/jobs/assets/test_sweep_done.py; do python3 "$f" >/dev/null || { echo "FAIL $f"; exit 1; }; done` passes. The cleanup and jobs tests are plain self-check scripts (run one as `python3 skills/cleanup/test_discover.py`); pytest cannot collect `skills/cleanup` because those scripts call `sys.exit` on import. New cleanup tests follow the same script style.
