"""Mount the comparison routers on an application.

The root of the application calls :func:`register_comparison_report_routes` once inside
``create_app``::

    from ota_sim.api.comparison_report_routes import register_comparison_report_routes

    register_comparison_report_routes(
        app,
        app_pool=app_pool,
        technician_pool=technician_pool,
        settings=settings,
    )

The routers carry the full ``/api/v1`` prefix themselves, so this helper includes
them without another prefix.

``GET /api/v1/sessions/compare`` is a static route and must match before the
dynamic ``GET /api/v1/sessions/{session_id}``. The installed FastAPI keeps an
included router as one object in ``app.router.routes``; a plain
``include_router`` at the end of ``create_app`` would therefore come after the
dynamic route and "compare" would be parsed as a UUID. This helper puts the comparison
routes directly into the route table in front of the dynamic session route, no
matter where it is called, and leaves the other routes untouched.
"""

from __future__ import annotations

from fastapi import FastAPI

from ota_sim.api.comparison_routes import build_router as build_comparison_router
from ota_sim.api.report_routes import build_router as build_report_router
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
from ota_sim.persistence.settings import Settings

COMPARE_PATH = "/api/v1/sessions/compare"
SESSION_PATH = "/api/v1/sessions/{session_id}"


def _dynamic_session_index(app: FastAPI) -> int:
    routes = app.router.routes
    for index, route in enumerate(routes):
        if getattr(route, "path", None) == SESSION_PATH and "GET" in (
            getattr(route, "methods", None) or ()
        ):
            return index
    return len(routes)


def register_comparison_report_routes(
    app: FastAPI,
    *,
    app_pool: ApplicationPool,
    technician_pool: TechnicianPool,
    settings: Settings | None = None,
) -> None:
    """Read the comparison routers into the route table before the dynamic session route."""

    router = build_comparison_router(technician_pool, app_pool, settings)
    router.routes.extend(
        build_report_router(
            technician_pool,
            app_pool,
            evaluator_token=settings.evaluator_token if settings is not None else None,
        ).routes
    )
    position = _dynamic_session_index(app)
    for route in reversed(router.routes):
        app.router.routes.insert(position, route)
    # The static compare route is now before the dynamic session route; assert the
    # invariant so a changed route table cannot silently answer "compare" as an id.
    routes = app.router.routes
    compare = next(
        (i for i, route in enumerate(routes) if getattr(route, "path", None) == COMPARE_PATH),
        None,
    )
    dynamic = next(
        (i for i, route in enumerate(routes) if getattr(route, "path", None) == SESSION_PATH),
        None,
    )
    if compare is None or (dynamic is not None and compare > dynamic):
        raise RuntimeError("the static comparison route is not before /sessions/{session_id}")


__all__ = ["COMPARE_PATH", "register_comparison_report_routes"]
