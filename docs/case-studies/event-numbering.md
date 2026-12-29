# A number that said too much

[Case studies](README.md) · [Project README](../../README.md)

How hidden activity of the simulator was indirectly visible through event numbers. All data are synthetic.

## Initial design
The simulator knows the true state of a vehicle: whether the download really stopped, whether the installation already runs, whether it has failed. A technician may see only what the vehicle reported. Otherwise a diagnosis proves nothing.

So the database has separate areas for hidden, internal and visible data. The technician role has no rights on the hidden tables and reads through views. All events of a session, hidden and visible ones, lie in one log with one ascending number; a view leaves the hidden events out.

## The assumption that proved incorrect
"If the hidden rows are not shown, nothing about them can be seen."

Every answer for a session also contained the number of its last event. That number came from the common log. When a vehicle sent no reports, no visible event was written, but the number still went up as soon as something hidden happened. The rows were hidden; their existence was not.

## How the problem was discovered
Not by a failing test. While the interface for the event stream was being specified, the number was followed through a silence, in a session without reports. The hidden changes happened at five moments, and the visible number moved at the same moments, within two simulated seconds.

Earlier reviews had missed it. They had compared the visible **rows** of two sessions, found them equal, and had not looked at this one field of the session itself.

## A first correction that was not enough
The answer now gave the number of the last *visible* event. The number stood still in the silence. But visible and hidden events still shared one counter, so the next visible number showed a gap. Whoever caused a visible event regularly could count the hidden ones between.

## Engineering correction
Two numbers. The internal one counts every event and stays for storage, recovery and audit. The public one counts only events that a technician may see: 1, 2, 3, without gaps.

- Public numbering is assigned in the database transaction that stores the event, reducing the risk of inconsistent numbering across application write paths.
- One list decides which kinds of events are public. The same list is used for the number, for a rule of the table and for the view.
- Existing visible events receive public numbers in their original order. The migration preserves session history and internal event identifiers.

There is a second use. A report is checked against the stored visible events before it is delivered, and public numbers make a missing row easy to see. Consecutive numbers alone do not prove completeness; the comparison with the stored events does.

## Independent verification
**Private, independent review experiments.** Two sessions with **equal reports and different hidden histories** are stopped at the same simulated moments, with commands in the silence. Every answer that a technician can get is compared: session, snapshot, lists, export, stream and report.

| Hidden difference | Answers compared | Result |
|---|---|---|
| no loss of connection, or five | 88 | equal |
| three losses early, or three late | 55 | equal |
| one update completes in secret, the other fails in secret | 6 kinds | equal, except for the end time and the length of the silence |

A control is part of the test: with the internal numbers the same comparison must fail, and it does. Two mistakes on the way are worth telling. The first pairs had the *same number* of hidden events, so they would have passed with the old design too. And the first control failed only because error answers contain random request numbers: a control must fail for the right reason.

The numerical results above were obtained using independent review tools on commits [28560c1](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/commit/28560c10063c1b96beb4b545b3c9fcfe744f9198) and [252b48f](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/commit/252b48f3d0d0186789a164f2d5117d53de2a35b5). Those tools are not published, so the figures cannot be reproduced from the repository alone.

**Publicly reproducible.** Related regression tests are in the repository and run by the hosted checks: [`test_public_numbering.py`](../../backend/tests/integration/test_public_numbering.py) and [`test_technician_equivalence.py`](../../backend/tests/integration/test_technician_equivalence.py).

## Remaining limitations
- A technician can still observe when a simulation ends and how long reports have been absent. That is accepted; hiding it would make the simulator hard to use.
- If a session ends at its limit of stored events, the limit minus the last public number is a rough upper bound for the hidden events.
- Timing side channels have not been evaluated. This correction does not establish complete side-channel isolation.

Affected: v0.2.0-beta.1. Corrected in v0.2.0-beta.2.

**What to take along:** filtering rows is not the same as hiding facts. Counters, gaps, sizes and times are answers too. And a test for equality needs a control that would notice the difference.
