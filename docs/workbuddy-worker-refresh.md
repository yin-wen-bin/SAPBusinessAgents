# Same-version WorkBuddy worker maintenance

This private maintenance path applies reviewed platform worker changes without
upgrading the SDK, CLI, dependencies or default model. It is not the SDK update
REST action, and ordinary startup/GET never invokes it.

`scripts/refresh-workbuddy-worker.py --plan <reviewed-plan.json> <phase>` uses
the existing immutable API releases, WorkBuddy candidate builder, target
admission auditor, startup locks and rollback transaction. The plan explicitly
binds the old API/site records, frozen target source, operation/request IDs and
unchanged SDK/CLI versions. Run target phases using the target archive's script
and the API's bound interpreter with `-I -B`.

- `capture`: under the old frozen source, preserve current source/account,
  model provenance, operation certificates, configuration and historical
  acceptance digests. This does not authenticate or change a live binding.
- `verify`: require a source-bound passing offline report; use only the exact
  verified wheel cache to build a separate immutable environment. Preserve the
  complete dependency lock, CLI and SDK wheel hashes. After activity/writer
  checks, use a maintenance barrier for exactly one official read-only account
  check and one 90-second model compatibility probe (existing 10-second cleanup).
  Each allowance is recorded before dispatch; failure/unknown outcome consumes
  it. No SAP tool is available in the probe. The original account/site must match.
- `activate`: recheck the saved audit and pending cleanup; preview the real
  candidate auditor before stopping the old owned API. The startup transaction
  commits the worker/account only after the old API exits, checks live admission,
  then starts and GET-verifies the new API. The frontend is unchanged.
- `restore`: private owned child of the same switch only. If target activation
  fails, restore the old worker/model/account facts before launching the old API.
  Keep all history and observations: changed external authentication remains
  check-required. There is no second authentication or model probe on rollback.

Records live under the existing `sdk-update-jobs/workbuddy` directory. Interrupted
or already consumed operations require explicit review, not automatic replay.
Uncertain cleanup or rollback retains the startup maintenance barrier and
pending-switch record. Never rewrite historical PASS, digest, identity or model
check records to certify the new worker.
