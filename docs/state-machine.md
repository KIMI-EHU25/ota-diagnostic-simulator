# Vehicle OTA state machine

The public state vocabulary is the `OtaStage` enum in
`backend/ota_sim/observation/contracts.py`. The private transition guard and edge set are
in `backend/ota_sim/simulation/edges.py`.

## Terminal states

`COMPLETED`, `FAILED` and `CANCELLED` are terminal and have no outgoing edges. A failed run
can never reach a completion state. A `FAILED` transition always carries a known
`FailureReason`; a `CANCELLED` transition requires `EXPLICIT_CANCELLATION`.

`CANCELLED` is the optional private **vehicle-state** cancellation edge. The runner's
administrative cancel action (later milestone) must not be reported as an observed vehicle
failure or use this edge automatically. This keeps the OTA state and runner state distinct.

## Exhaustive edge table

Every allowed edge is listed below. Where a set of reasons is shown, any value in the set
is accepted. The normal reason is `NORMAL` unless another reason is named.

| From | To | Required reason / condition |
|---|---|---|
| IDLE | UPDATE_AVAILABLE | `NORMAL` |
| IDLE | FAILED, CANCELLED | any `FailureReason`; `EXPLICIT_CANCELLATION` |
| UPDATE_AVAILABLE | PRECHECK | `NORMAL` |
| UPDATE_AVAILABLE | FAILED, CANCELLED | any `FailureReason`; `EXPLICIT_CANCELLATION` |
| PRECHECK | CONNECTING | `NORMAL` (only after precheck passes) |
| PRECHECK | FAILED, CANCELLED | any `FailureReason`; `EXPLICIT_CANCELLATION` |
| CONNECTING | DOWNLOADING | `NORMAL` |
| CONNECTING | FAILED, CANCELLED | any `FailureReason`; `EXPLICIT_CANCELLATION` |
| DOWNLOADING | VERIFYING | `NORMAL` (only at exact retained package size) |
| DOWNLOADING | TRANSFER_PAUSED | `NETWORK_INTERRUPTED` |
| DOWNLOADING | RETRY_WAIT | `CHECKPOINT_LOST` |
| DOWNLOADING | FAILED, CANCELLED | any `FailureReason`; `EXPLICIT_CANCELLATION` |
| TRANSFER_PAUSED | CONNECTING | `NETWORK_INTERRUPTED` |
| TRANSFER_PAUSED | FAILED, CANCELLED | any `FailureReason`; `EXPLICIT_CANCELLATION` |
| RETRY_WAIT | CONNECTING | `RETRY_READY` |
| RETRY_WAIT | FAILED, CANCELLED | any `FailureReason`; `EXPLICIT_CANCELLATION` |
| VERIFYING | READY_TO_INSTALL | `NORMAL` (only after verification success) |
| VERIFYING | FAILED, CANCELLED | any `FailureReason`; `EXPLICIT_CANCELLATION` |
| READY_TO_INSTALL | INSTALLING | `NORMAL` (after the ready hold) |
| READY_TO_INSTALL | FAILED, CANCELLED | any `FailureReason`; `EXPLICIT_CANCELLATION` |
| INSTALLING | POST_INSTALL_CHECK | `NORMAL` (after installation success) |
| INSTALLING | FAILED, CANCELLED | any `FailureReason`; `EXPLICIT_CANCELLATION` |
| POST_INSTALL_CHECK | COMPLETED | `NORMAL` (only after the post-install check passes) |
| POST_INSTALL_CHECK | FAILED, CANCELLED | any `FailureReason`; `EXPLICIT_CANCELLATION` |
| COMPLETED, FAILED, CANCELLED | — | no outgoing edges |

The table is 13 named progression/transfer edges plus, from each of the 11 active states,
one failure edge and one explicit-cancellation edge: 35 accepted stage pairs in total.
`validate_transition` returns no value and raises `InvalidTransition` before mutation when
an edge or reason is not allowed. `OtaStateMachine.apply` changes the stage only after the
same guard succeeds, so invalid transitions have no side effect.

The named failure reasons are `PRECHECK_FAILED`, `STORAGE_INSUFFICIENT`,
`TRANSFER_TIMEOUT`, `RETRY_EXHAUSTED`, `VERIFICATION_FAILED`, `INSTALLATION_FAILED`,
`POST_INSTALL_CHECK_FAILED`, and `SIM_TIMEOUT`. Reportable failure codes are the closed set
excluding the simulator-only `SIM_TIMEOUT`: a delivered report can carry `PRECHECK_FAILED`,
`STORAGE_INSUFFICIENT`, `TRANSFER_TIMEOUT`, `RETRY_EXHAUSTED`, `VERIFICATION_FAILED`,
`INSTALLATION_FAILED`, or `POST_INSTALL_CHECK_FAILED`. The simulator's private verification
and post-install-check failure inputs end in a failed state with their named reason; they
never proceed to installation or completion and never change the installed version. A
watchdog stop (`SIM_TIMEOUT`) is private and does not create a vehicle report.

## Normal path

The healthy fixture follows exactly:

```
IDLE → UPDATE_AVAILABLE → PRECHECK → CONNECTING → DOWNLOADING → VERIFYING
     → READY_TO_INSTALL → INSTALLING → POST_INSTALL_CHECK → COMPLETED
```

`backend/tests/test_simulation.py` asserts this exact sequence for the healthy run. It also
exercises every accepted edge in the table and every rejected state pair (all pairs minus
the allowed set), checking that the state and transition list are unchanged on rejection.

## Stage gates

- The healthy path reaches `CONNECTING` only after the precheck hold completes. A storage
  shortfall crosses to `FAILED` with `STORAGE_INSUFFICIENT` at precheck and never transfers or
  verifies a byte.
- `VERIFYING` is entered only when retained bytes equal the package size exactly; a final
  partial tick is capped to that size.
- `INSTALLING` is reached only after the verification hold succeeds.
- `COMPLETED` is reached only after installation and the post-install check succeed. The
  simulated installed version is committed once at that point, never on failure/cancel.

## Transfer pauses and retry waits

`TRANSFER_PAUSED` is reserved for a reported network interruption. `RETRY_WAIT` is used
only for an explicit checkpoint-loss retry. Neither means the virtual clock is paused:
`sim_ms` and stage work continue to advance, and the later runner pause state is separate.

`DOWNLOADING → TRANSFER_PAUSED → CONNECTING → DOWNLOADING` and
`DOWNLOADING → RETRY_WAIT → CONNECTING → DOWNLOADING` are exercised through the engine's
network-outage and checkpoint-loss paths respectively. Failure transitions require a
non-empty known reason; invalid or missing reasons are rejected. The engine's own
transition path also rejects `DOWNLOADING → VERIFYING` unless `downloaded_bytes` equals
`package_size_bytes`.

An outage beginning exactly when download begins is applied before that interval's first
byte: transfer pauses at t=0 with no bytes added for its full duration. An outage beginning
at 100 s pauses at t=100 and returns to `CONNECTING` at t=120 s.

The same pre-work rule applies whenever download re-enters from `CONNECTING`, including
after a checkpoint loss or an earlier outage. If a scheduled outage's whole window elapsed
while `RETRY_WAIT` or a previous pause owned the transfer, it is treated as missed and is
not replayed late.

## Version commit

`SimulationState.installed_version` starts at the initial version. It changes exactly once,
inside the transition to `COMPLETED`. Every report — the initial snapshot and every
subsequent report, including `FAILED` and `CANCELLED` — carries `target_version`, the
configured target, alongside `reported_version`. `reported_version` is the currently
installed version: it equals the configuration's initial version in every non-`COMPLETED`
report, and only the `COMPLETED` report changes it to `target_version`. No other report or
transition changes `reported_version` or the private installed version. The observation
boundary and the headless result keep reported and private installed versions separate.
Replay uses the configuration's initial version, not an already-upgraded vehicle.
