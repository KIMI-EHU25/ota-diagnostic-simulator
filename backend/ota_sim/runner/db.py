"""Runner database helpers: connection-layer errors and safe operator log lines."""

from __future__ import annotations

import contextlib
import sys
from collections.abc import AsyncIterator
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ota_sim.persistence.pools import ApplicationPool


class ConnectionLayerError(RuntimeError):
    """No usable database connection was obtained for this runner operation.

    This is deliberately about *where* the failure happened (opening the
    transaction), not the exception class. The lock watcher decides when a run
    of such failures means ownership is lost; a session must never count them.
    """


@contextlib.asynccontextmanager
async def app_transaction(pool: ApplicationPool) -> AsyncIterator[AsyncConnection]:
    """Open an application transaction; acquisition failures are connection-layer."""

    manager = pool.begin()
    try:
        connection = await manager.__aenter__()
    except Exception as error:
        # CancelledError, KeyboardInterrupt and SystemExit are BaseException but not
        # Exception: they must pass through unchanged, never become a lost connection.
        raise ConnectionLayerError() from error
    try:
        yield connection
    except BaseException as error:
        # Roll back for any failure, including cancellation, and re-raise that same
        # item. Suppress only an ordinary cleanup error so it cannot replace it;
        # CancelledError, KeyboardInterrupt and SystemExit from cleanup must pass.
        with contextlib.suppress(Exception):
            await manager.__aexit__(type(error), error, error.__traceback__)
        raise
    else:
        await manager.__aexit__(None, None, None)


async def event_log_fits(conn: AsyncConnection, session_id: UUID, last_event_id: int) -> bool:
    """True only when the runner cursors name the exact contiguous event log.

    The internal cursor must equal both the count and the highest ``event_id``.
    The public numbering cursor ``last_public_id`` must equal the count and the
    highest ``public_id`` of the public rows: a gap or a stale cursor is refused.
    """

    row = (
        (
            await conn.execute(
                text(
                    "SELECT COALESCE(MAX(event_id), 0) AS max_id, COUNT(*) AS count, "
                    "COUNT(*) FILTER (WHERE public_id IS NOT NULL) AS public_count, "
                    "COALESCE(MAX(public_id), 0) AS max_public_id "
                    "FROM runner.session_events WHERE session_id = :session_id"
                ),
                {"session_id": session_id},
            )
        )
        .mappings()
        .one()
    )
    last_public_id = (
        await conn.execute(
            text("SELECT last_public_id FROM runner.runner_states WHERE session_id = :session_id"),
            {"session_id": session_id},
        )
    ).scalar_one_or_none()
    if last_public_id is None:
        return False
    maximum = int(row["max_id"])
    count = int(row["count"])
    public = int(last_public_id)
    return (
        maximum == last_event_id
        and count == maximum
        and int(row["public_count"]) == public
        and int(row["max_public_id"]) == public
    )


def _exception_chain(error: BaseException) -> list[BaseException]:
    """The error followed by its driver/original/cause links, without messages."""

    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        chain.append(current)
        seen.add(id(current))
        following: BaseException | None = None
        original = getattr(current, "orig", None)
        if isinstance(original, BaseException) and id(original) not in seen:
            following = original
        elif isinstance(current.__cause__, BaseException) and id(current.__cause__) not in seen:
            following = current.__cause__
        elif isinstance(current.__context__, BaseException) and id(current.__context__) not in seen:
            following = current.__context__
        current = following
    return chain


def error_kind_and_sqlstate(error: BaseException | None) -> tuple[str, str]:
    """Return (exception kind, SQLSTATE), never a driver message or statement."""

    if error is None:
        return "none", "none"
    chain = _exception_chain(error)
    kind = type(chain[-1]).__name__
    sqlstate = "none"
    for item in chain:
        for attribute in ("sqlstate", "pgcode"):
            value = getattr(item, attribute, None)
            if isinstance(value, str) and len(value) == 5 and value.isalnum():
                sqlstate = value
                break
        if sqlstate != "none":
            break
    return kind, sqlstate


def emit_runner_log(
    event: str,
    *,
    session_id: UUID | str | None,
    sim_ms: int | str | None,
    reason: str,
    error: BaseException | None = None,
) -> None:
    """One safe line with identity, second, reason, error kind and SQLSTATE only.

    It never contains a driver message, SQL, bind parameter, URL or seed/state.
    """

    kind, sqlstate = error_kind_and_sqlstate(error)
    sid = str(session_id) if session_id is not None else "none"
    second = str(sim_ms) if sim_ms is not None else "none"
    print(
        f"runner: {event} session_id={sid} sim_ms={second} reason={reason} "
        f"error={kind} sqlstate={sqlstate}",
        file=sys.stderr,
        flush=True,
    )


class TakeoverFailure(RuntimeError):
    """A takeover failed while handling one known session."""

    def __init__(self, session_id: UUID, sim_ms: int, cause: BaseException) -> None:
        super().__init__("takeover failed for one session")
        self.session_id = session_id
        self.sim_ms = sim_ms
        self.cause = cause
