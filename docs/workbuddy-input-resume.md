# WorkBuddy input-resume ownership

The business `run_id` remains the owner of cancellation, scope, authentication,
and the remaining execution budget. A user answer does not restart that budget
or resume a cancelled SDK invocation.

## Resuming an input pause

The driver passes an internal continuation reference only for a consumed input
request whose run ownership and cleanup confirmation match. The indexed job
claim accepts the next attempt only when the previous record:

- is interrupted specifically by `runtime_input_requested` / `waiting_input`;
- has confirmed cleanup and the exact input request ID;
- retains the same operation, runtime, and environment binding;
- has not already consumed that continuation reference.

Under the existing index-then-job lock order, the old record is preserved as
exact bytes in `job-attempts/<task-digest>/<attempt-id>.json`. The new attempt
references its parent and hash. A dirty transaction remains blocked for the
existing explicit recovery process; it is not guessed successful.

Active jobs, incomplete cleanup, repeated answers, conflicting bindings,
unknown legacy index protocols, substituted paths, and altered archives remain
blocked. Old failed records are not backfilled or automatically retried.

## Ownership and cancellation

An unsuccessful claim cannot overwrite the existing job. Subsequent record
writes, including spawn/ownership updates, must match the current attempt.
Cancellation during process creation is checked before writing the SDK request;
the owned child is cleaned up using the existing lifecycle.

## Diagnostics

Codex and WorkBuddy use the shared safe runtime-failure projection. The result
retains an approved error code, phase, and provider without exposing raw SDK
logs, SAP response HTML, connection addresses, or credentials. A SAP HTTP 401
remains a separate connection-authentication blocker, not an empty business
result. If no business evidence was obtained, the summary says that tool calls
and failure diagnostics were retained instead of claiming query evidence.

No execution failure grants business PASS, publication eligibility, or broader
SAP access. Existing historical reports are not rewritten by this change.

## Offline regression

Targeted coverage lives in `tests/test_workbuddy_input_resume.py` and
`tests/test_runtime_harness_interrupt_diagnostics.py`: real driver/supervisor/
journal control flow with a synthetic local worker, repeated and concurrent
input, successive clarification, restart, cancellation, archive integrity,
crash boundaries, late writers, safe diagnostics, and shared provider behavior.
No production model or SAP query is part of these tests.
