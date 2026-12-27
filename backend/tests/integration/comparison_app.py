"""ASGI entry point used by the comparison/report integration tests.

It is the production ``ota_sim.api.app:app``: ``create_app`` mounts the comparison
routers through ``comparison_report_routes.register_comparison_report_routes``. The
tests start this target only so that the server can run with a small stored-session
limit, a three-session live limit and an evaluator token. It is never imported by
production code.
"""

from __future__ import annotations

from ota_sim.api.app import app

__all__ = ["app"]
