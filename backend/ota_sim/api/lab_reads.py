"""Lab-only scenario reads through the application pool.

Scenario configuration is private simulator data: these reads never use the
technician pool and their results are never part of a technician response.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from sqlalchemy import text

from ota_sim.api.pagination import ScenarioCursor
from ota_sim.persistence.pools import ApplicationPool

_SCENARIO_COLUMNS = "id, slug, version, title, config"


def _scenario_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    config = data.get("config")
    if isinstance(config, str):
        # SQLAlchemy normally decodes jsonb; tolerate a raw text payload too.
        data["config"] = json.loads(config)
    if not isinstance(data.get("config"), dict):
        raise ValueError("stored scenario configuration is not a JSON object")
    return data


async def get_scenario(pool: ApplicationPool, scenario_id: UUID) -> dict[str, Any] | None:
    """Return one scenario preset row, or None."""

    query = text(
        f"SELECT {_SCENARIO_COLUMNS} FROM private.scenario_presets WHERE id = :scenario_id"
    )
    async with pool.connect() as conn:
        row = (await conn.execute(query, {"scenario_id": scenario_id})).mappings().first()
    return _scenario_row(row) if row is not None else None


async def list_scenarios(
    pool: ApplicationPool,
    *,
    limit: int,
    after: ScenarioCursor | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Return up to ``limit`` presets in (slug, version) order and whether more follow."""

    sql = f"SELECT {_SCENARIO_COLUMNS} FROM private.scenario_presets"
    params: dict[str, Any] = {"limit": limit + 1}
    if after is not None:
        sql += " WHERE (slug, version) > (:after_slug, :after_version)"
        params["after_slug"] = after.slug
        params["after_version"] = after.version
    sql += " ORDER BY slug ASC, version ASC LIMIT :limit"
    async with pool.connect() as conn:
        rows = (await conn.execute(text(sql), params)).mappings().all()
    items = [_scenario_row(row) for row in rows[:limit]]
    return items, len(rows) > limit
