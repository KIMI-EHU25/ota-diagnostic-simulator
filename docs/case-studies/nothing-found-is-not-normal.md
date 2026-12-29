# "Nothing found" is not "normal"

[Case studies](README.md) · [Project README](../../README.md)

Why the absence of a diagnostic finding does not establish normal operation. All data are synthetic.

## Initial design
The diagnostic engine has rules. Each one looks for something wrong: no new bytes for two minutes, a display that lags behind, reports that stop, a rate that is too low, too many retries. If a rule fires, there is a finding. If no rule fires, the summary said that the update looks normal.

## The assumption that proved incorrect
"If no rule fires, everything is fine."

A rule can be silent for four different reasons:

| Reason | What it means |
|---|---|
| the condition was checked and is false | evidence for normal |
| the time window is not complete yet | too early to say |
| there are no current reports | nothing can be seen |
| no rule applies to this stage | nobody has looked |

Only the first one supports "normal". The summary treated all four alike. A doctor who has not examined a patient cannot say that the patient is healthy.

## How the problem was discovered
By reading the summary second by second after a gap in the reports. As soon as reports came back, the summary said "normal", although the rules for a stall and for a low rate had only just begun to collect evidence again. The page of the demo had already avoided the word and said "No abnormality confirmed"; that was a hint that the engine itself could not express the difference.

## Engineering correction
Each check now says what it did: passed, failed, still running, not possible, or not applicable, with a reason. From these, one overall assessment follows. The lines are tried in this order, and the first one that fits decides:

| | Condition | Overall assessment |
|---|---|---|
| 1 | the final report says that the update failed | ABNORMAL |
| 2 | telemetry is stale or unavailable | UNKNOWN |
| 3 | another check has failed | ABNORMAL |
| 4 | a check is unavailable, no rule watches this stage (`NO_MONITOR`), or there is a final report while a finding was suspended | UNKNOWN |
| 5 | a check is pending or not completed, or a finding is suspended | OBSERVING |
| 6 | the final report passed, or all three download checks passed | NORMAL_SUPPORTED |
| 7 | anything else | UNKNOWN |

The order matters. A stall that was found before the reports stopped is not shown as a present abnormality (line 2 before 3), and one open question is enough to withhold "normal" (line 5 before 6).

The assessment was added alongside the existing summary. Existing numerical thresholds were preserved. Policy 1.1.0 also introduced a verification-failure finding and revised the wording of the transfer-stall finding.

The revised text for a stalled download says what it cannot know: the reports do not show whether the transfer has stopped or the vehicle is busy with local work that it does not report.

## Independent verification
**Publicly reproducible,** in the repository and run by the hosted checks:
- 56 moments whose expected results were derived by hand from the policy, not copied from a run of the engine ([`test_assessment_table.py`](../../backend/tests/test_assessment_table.py)).
- Tests for each line of the decision table ([`test_assessment_rules.py`](../../backend/tests/test_assessment_rules.py)).

**Private, independent review experiments,** on the commits of that change ([d340e2a](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/commit/d340e2a4d447bc9c727fc5a679f00d894ba2810a) to [d1370f1](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/commit/d1370f14a3688c0f73a83d3fe415021b11d5b8f6)), not reproducible from the repository alone:
- A table of 65 moments with the expected result was written **before** the code; all 65 agree.
- 2,372 random moments were compared with a second, separate implementation of the rules: no difference.
- 42 random configurations, 55,639 simulated seconds: every conclusion of the older summary is unchanged.
- Nine rules of the new code were removed one at a time; a test noticed each one.

## Remaining limitations
- "Observing" appears more often than "normal" did. One lost report costs a new window of 30 seconds. That is the price.
- The thresholds are design choices for synthetic data. How accurate the diagnosis would be on real vehicles has not been measured.
- A vehicle that works without saying so is still reported as stalled. The text says so; the rule cannot tell the difference.

Before: v0.2.0-beta.1. Since: v0.2.0-beta.2, policy 1.1.0.

**What to take along:** a system should say "I have checked and found nothing" and "I have not checked" with different words. And the honest answer is sometimes "unknown".
