"""ISO-01 pool boundary: technician reads accept only the technician pool by type.

The route wiring is proved behaviourally in ``test_readiness`` (breaking one role's
login fails exactly the routes that use its pool); these checks prove the boundary at
import and type level so a technician-response function cannot accept the application
pool by accident.
"""

from __future__ import annotations

import asyncio
import inspect
import typing

import pytest

pytestmark = pytest.mark.integration


def test_pool_classes_are_unrelated_and_created_as_two_distinct_engines() -> None:
    from ota_sim.persistence.pools import ApplicationPool, TechnicianPool, create_pools
    from ota_sim.persistence.settings import load_settings

    assert not issubclass(TechnicianPool, ApplicationPool)
    assert not issubclass(ApplicationPool, TechnicianPool)
    assert ApplicationPool.kind == "application"
    assert TechnicianPool.kind == "technician"

    app_pool, technician_pool = create_pools(load_settings())
    try:
        assert type(app_pool) is ApplicationPool
        assert type(technician_pool) is TechnicianPool
        assert app_pool is not technician_pool
        assert app_pool.engine is not technician_pool.engine
        assert app_pool.username == "ota_app"
        assert technician_pool.username == "ota_technician"
    finally:

        async def dispose() -> None:
            await app_pool.dispose()
            await technician_pool.dispose()

        asyncio.run(dispose())


def test_technician_reads_only_accept_the_technician_pool() -> None:
    from ota_sim.api import lab_reads, technician_reads, writes
    from ota_sim.persistence.pools import ApplicationPool, TechnicianPool

    technician_functions = ("get_vehicle", "list_vehicles", "get_session", "list_sessions")
    for name in technician_functions:
        function = getattr(technician_reads, name)
        hints = typing.get_type_hints(function)
        assert hints["pool"] is TechnicianPool, (name, hints.get("pool"))
        assert technician_reads.TechnicianPool is TechnicianPool
    assert not hasattr(technician_reads, "ApplicationPool")

    source = inspect.getsource(technician_reads)
    assert "TechnicianPool" in source
    assert "ApplicationPool" not in source
    assert "app_pool" not in source
    # It reads only the technician views, never a base table in another schema.
    assert "technician." in source
    for schema in ("observed.", "private.", "runner."):
        assert schema not in source, schema

    for module in (lab_reads, writes):
        assert not hasattr(module, "TechnicianPool")
        assert "TechnicianPool" not in inspect.getsource(module)

    for name in ("get_scenario", "list_scenarios"):
        hints = typing.get_type_hints(getattr(lab_reads, name))
        assert hints["pool"] is ApplicationPool, (name, hints.get("pool"))
    for name in ("create_vehicle", "create_session"):
        hints = typing.get_type_hints(getattr(writes, name))
        assert hints["pool"] is ApplicationPool, (name, hints.get("pool"))


def test_technician_reads_refuse_an_application_pool_at_runtime() -> None:
    from uuid import uuid4

    from ota_sim.api import technician_reads
    from ota_sim.persistence.pools import ApplicationPool
    from ota_sim.persistence.settings import load_settings

    app_pool = ApplicationPool(load_settings().app_database_url)

    async def probe() -> None:
        try:
            for call in (
                lambda: technician_reads.get_vehicle(app_pool, uuid4()),
                lambda: technician_reads.list_vehicles(app_pool, limit=1),
                lambda: technician_reads.get_session(app_pool, uuid4()),
                lambda: technician_reads.list_sessions(app_pool, limit=1),
            ):
                with pytest.raises(TypeError, match="TechnicianPool"):
                    await call()
        finally:
            await app_pool.dispose()

    asyncio.run(probe())
