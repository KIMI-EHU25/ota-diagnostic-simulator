"""Durable runner constants shared by the supervisor and store."""

from __future__ import annotations

OWNERSHIP_LOCK_KEY = 0x4F54415F524E4E52  # "OTA_RNNR"
OWNERSHIP_BUSY_TIMEOUT_SECONDS = 20.0
LOCK_CHECK_INTERVAL_SECONDS = 0.5
LOCK_RETRY_INTERVAL_SECONDS = 1.0
TASK_SWEEP_INTERVAL_SECONDS = 1.0
# How long a command may wait for a cancelled session task before the rest of
# that cleanup continues in the background.  The answer must not wait for a
# database that stopped answering.
TASK_CLEANUP_GRACE_SECONDS = 0.25
CHECKPOINT_SCHEMA_VERSION = 1
CONFIG_SCHEMA_VERSION = 1
MAX_TIME_MS = 2_147_483_647
# Serializes limit counting and creating/starting; acquired inside the transaction.
LIMIT_LOCK_KEY = 0x4F54415F4C494D49  # "OTA_LIMI"
# Every control command is bounded: a pool wait or a stuck task cannot hold an API answer.
# So are POST /vehicles and POST /sessions as a whole.  They have no key against repetition:
# a client that lost the answer waits until the request must have ended, looks, and only then
# sends again.  SETTLE_MS in frontend/src/lab/make.ts is that wait and rests on this number.
COMMAND_TIMEOUT_SECONDS = 5.0
# The HTTP answer also reads the session through the technician pool after the commit;
# the whole command, with that read, answers within 10 s.
COMMAND_ANSWER_TIMEOUT_SECONDS = 9.0
