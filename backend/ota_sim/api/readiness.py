"""Readiness: both pools usable and the database at the Alembic head revision.

Liveness never touches this module. Readiness calls both pools on every request,
so a database restart, a repaired login or a restored revision needs no restart.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from ota_sim.persistence.errors import SchemaMismatch, is_schema_mismatch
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


async def check_ready(app_pool: ApplicationPool, technician_pool: TechnicianPool) -> None:
    """Raise DatabaseUnavailable or SchemaMismatch when the service is not ready.

    Connection-level failures propagate and are classified by the API boundary as
    503 DATABASE_UNAVAILABLE. A missing or different ``runner.alembic_version``
    becomes 503 SCHEMA_MISMATCH. Both pools are exercised on every call.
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
