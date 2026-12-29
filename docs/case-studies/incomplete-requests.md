# Refused, and carried out all the same

[Case studies](README.md) · [Project README](../../README.md)

How an incomplete HTTP request could store a command although the client heard "400". All data are synthetic.

## Initial design
A session of the simulator can be started, paused, resumed and cancelled. These commands need no request body. Creating a session and changing the speed need one. A layer in front of all routes limits the size of a body and the time in which it must arrive.

## The assumption that proved incorrect
"A command without a body is complete as soon as it arrives."

A client may announce a body even for a command that needs none. The web server hands a request to the program when its headers have been read; the body follows in parts. A route that needs the body notices when it breaks off. A route that needs none never looks. And the layer in front treated "the connection has ended" like "the body has ended".

| Request for a command without a body | What the client heard | What the database had |
|---|---|---|
| fewer bytes than announced, then closed | nothing | the command, stored |
| body in chunks, without its end, then closed | nothing | the command, stored |
| **body in chunks, then a broken chunk** | **400, refused** | **the command, stored** |

The last line is the serious one. The refusal came from the server below, which knew nothing about the command above it.

Three questions had been treated as one:
1. Has the request arrived completely?
2. Is the command allowed?
3. Will the client hear the answer?

A command must wait for the first two. It must not depend on the third.

## How the problem was discovered
While another defect was being corrected, a review noted that a request broken off half way still starts a session. It was put aside as "not blocking", without a measurement. Later, precise questions before a publication asked whether an incomplete request can change stored data. The measurement for the answer showed the broken chunk: refused and stored. The publication waited.

The project's tests had not covered this case. Most tests of the commands used an HTTP client that sent complete requests. One test did use raw connections, left the body unfinished and read the stored rows. But it kept the connection open, so the time limit refused the request, as intended. No test closed the connection early or sent a broken chunk.

## Engineering correction
If a request announces a body and the connection ends before its last part, the route does not run. A request that announces no body is complete with its headers.

A simpler correction was rejected: "if the client is gone, do nothing" would throw away valid commands of clients that leave right after a complete request.

## Independent verification
**Private, independent review experiments.** These figures come from tools that are not published: a real server and raw connections, eleven kinds of requests against each command and against creating a session. After each one the stored rows were read, not only the answer.

| Check | Before | After |
|---|---|---|
| incomplete or broken body, 4 commands, 6 kinds | 24 of 24 carried out | 0 of 24 |
| complete request, client leaves at once, 15 kinds, 50 each | 750 of 750 carried out, none twice | 750 of 750, none twice |

The second line matters as much as the first. The figures were measured on the commits of the correction ([7ba8613](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/commit/7ba86131fc944a56497bd7717451a565a4b11c9e) before, [d72a6d4](https://github.com/KIMI-EHU25/ota-diagnostic-simulator/commit/d72a6d49bb84b49ced542a02f06b605cbacac2a4) after) and cannot be reproduced from the repository alone.

**Publicly reproducible.** The regression test for the rule is `test_a_command_with_an_announced_but_incomplete_body_never_runs` in [`test_http_limits_and_answers.py`](../../backend/tests/integration/test_http_limits_and_answers.py). It fails when the correction is removed, and the hosted checks run it.

## Remaining limitations
- If a client sends a complete command and loses the connection before the answer, it does not know the result. That is unavoidable; the documentation says: read the session first, then decide.
- The behaviour of proxies between client and server was not examined; the simulator is meant for local use.

Affected: `start` and `resume` in v0.2.0-beta.1. Corrected in v0.2.0-beta.2. Normal clients send no body with these commands. The observed failure affected command execution and request integrity. The investigation found no evidence of an authorization bypass.

**What to take along:** look at what was stored, not only at what was answered. And "not blocking" is a claim that needs a measurement too.
