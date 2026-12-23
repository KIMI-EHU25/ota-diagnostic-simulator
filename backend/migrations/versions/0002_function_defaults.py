"""Revoke PUBLIC execute on functions created later by ota_owner, in every schema.

``0001_initial`` revoked function rights with ``IN SCHEMA private, runner, observed,
technician``. PostgreSQL ignores a per-schema revoke of the built-in default: the
EXECUTE privilege that PUBLIC holds on functions comes from the global default
privileges of the database, not from a schema. A function created after the migration
was therefore still executable by ``ota_technician`` (and by ``ota_app``).

This revision changes the global default, without an ``IN SCHEMA`` clause, so every
function that ``ota_owner`` creates from now on, in any schema (including a schema
added later), starts without PUBLIC EXECUTE. ``0001_initial`` stays untouched.

Revision ID: 0002_function_defaults
Revises: 0001_initial
Create Date: 2026-12-23 20:00:00.000000
"""

from __future__ import annotations

from alembic import op

revision = "0002_function_defaults"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # No IN SCHEMA clause: this is the database-wide default for every schema, which
    # is the only form that PostgreSQL applies to the default PUBLIC function right.
    op.execute(
        "ALTER DEFAULT PRIVILEGES FOR ROLE ota_owner REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"
    )


def downgrade() -> None:
    op.execute("ALTER DEFAULT PRIVILEGES FOR ROLE ota_owner GRANT EXECUTE ON FUNCTIONS TO PUBLIC")
