"""stored-session policy: the row's own text and hash win, never the newest."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from ota_sim.diagnostics.policy import load_policy_v1, load_policy_v1_1
from ota_sim.runner.store import StateUnreadable, _load_session_policy


class _Mappings:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def first(self) -> dict[str, Any] | None:
        return self._row


class _Result:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def mappings(self) -> _Mappings:
        return _Mappings(self._row)


class _FakeConnection:
    """Only the one SELECT the loader issues; returns the row it is given."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, statement: Any, parameters: dict[str, Any]) -> _Result:
        self.queries.append((str(statement), dict(parameters)))
        return _Result(self.row)


def _row(policy):
    return {
        "hash": policy.policy_hash,
        "version": policy.version,
        "canonical_json": policy.canonical_json(),
    }


@pytest.mark.parametrize("policy", [load_policy_v1(), load_policy_v1_1()])
def test_assessment_session_policy_is_loaded_from_its_own_stored_row(policy):
    connection = _FakeConnection(_row(policy))
    loaded = asyncio.run(_load_session_policy(connection, policy.policy_hash))  # type: ignore[arg-type]
    assert loaded == policy
    assert loaded.version == policy.version
    assert loaded.rules["DOWNLOAD_STALLED"].uncertainty == (
        policy.rules["DOWNLOAD_STALLED"].uncertainty
    )
    statement, parameters = connection.queries[0]
    assert "observed.diagnostic_policies" in statement
    assert parameters == {"hash": policy.policy_hash}


def test_assessment_old_session_row_keeps_1_0_when_newest_is_1_1():
    old, new = load_policy_v1(), load_policy_v1_1()
    loaded = asyncio.run(
        _load_session_policy(_FakeConnection(_row(old)), old.policy_hash)  # type: ignore[arg-type]
    )
    assert loaded.version == "1.0.0"
    assert loaded.policy_hash == old.policy_hash
    assert loaded.policy_hash != new.policy_hash
    assert loaded != new
    assert loaded.rules["DOWNLOAD_STALLED"].uncertainty != (
        new.rules["DOWNLOAD_STALLED"].uncertainty
    )


def test_assessment_missing_or_damaged_stored_policy_is_refused_not_replaced():
    old, new = load_policy_v1(), load_policy_v1_1()
    with pytest.raises(StateUnreadable):
        asyncio.run(_load_session_policy(_FakeConnection(None), old.policy_hash))  # type: ignore[arg-type]
    damaged = _row(old)
    damaged["canonical_json"] = damaged["canonical_json"].replace("1.0.0", "1.0.1", 1)
    with pytest.raises(StateUnreadable):
        asyncio.run(_load_session_policy(_FakeConnection(damaged), old.policy_hash))  # type: ignore[arg-type]
    # The newest policy text under the old hash is also refused.
    swapped = {
        "hash": old.policy_hash,
        "version": new.version,
        "canonical_json": new.canonical_json(),
    }
    with pytest.raises(StateUnreadable):
        asyncio.run(_load_session_policy(_FakeConnection(swapped), old.policy_hash))  # type: ignore[arg-type]
