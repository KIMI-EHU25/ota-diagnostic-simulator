"""Readiness: both pools usable, the schema at the Alembic head, the default policy there.

Liveness never touches this module. Readiness calls both pools on every request,
so a database restart, a repaired login, a restored revision or a late ``seed`` needs no
restart.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from ota_sim.diagnostics.policy import load_default_policy
from ota_sim.persistence.errors import DefaultPolicyMissing, SchemaMismatch, is_schema_mismatch
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool


def _alembic_ini_path() -> Path:
    here = Path(__file__).resolve()
    candidates = (here.parents[3] / "alembic.ini", Path.cwd() / "alembic.ini")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise RuntimeError("alembic.ini is not available")


@lru_cache(maxsize=1)
def head_revisions() -> frozenset[str]:
    """The revision IDs Alembic considers heads for this checkout."""

    config = Config(str(_alembic_ini_path()))
    directory = ScriptDirectory.from_config(config)
    return frozenset(directory.get_heads())


async def require_default_policy(conn: AsyncConnection) -> None:
    """Raise DefaultPolicyMissing while ``seed`` has not added the default policy.

    ``migrate`` alone does not add it, and a new session cannot be stored without it.
    A stored session names its own policy and does not need this row.
    """

    found = await conn.scalar(
        text("SELECT 1 FROM observed.diagnostic_policies WHERE hash = :hash"),
        {"hash": load_default_policy().policy_hash},
    )
    if found is None:
        raise DefaultPolicyMissing("the default policy is not stored")


async def check_ready(app_pool: ApplicationPool, technician_pool: TechnicianPool) -> None:
    """Raise DatabaseUnavailable, SchemaMismatch or DefaultPolicyMissing if not ready.

    Connection-level failures propagate and are classified by the API boundary as
    503 DATABASE_UNAVAILABLE. A missing or different ``runner.alembic_version``
    becomes 503 SCHEMA_MISMATCH, a missing default policy 503 DEFAULT_POLICY_MISSING.
    Both pools are exercised on every call.
    """

    async with app_pool.connect() as conn:
        await conn.execute(text("SELECT 1"))
    async with technician_pool.connect() as conn:
        # Proves the technician login and its only granted view are usable.
        await conn.execute(text("SELECT 1 FROM technician.vehicles LIMIT 1"))

    async with app_pool.connect() as conn:
        try:
            result = await conn.execute(text("SELECT version_num FROM runner.alembic_version"))
            revisions = {str(row[0]) for row in result if row[0] is not None}
        except DBAPIError as exc:
            if is_schema_mismatch(exc):
                raise SchemaMismatch("runner.alembic_version is not readable") from None
            raise

    expected = head_revisions()
    if not expected or revisions != expected:
        raise SchemaMismatch("database revision does not match the expected head")
    async with app_pool.connect() as conn:
        await require_default_policy(conn)
