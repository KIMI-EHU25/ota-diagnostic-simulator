"""Add the runner ownership row, and keep checkpoint and finding state inline.

``runner.runner_ownership`` is a one-row table: the ``singleton`` boolean primary key
with a CHECK that it is true allows exactly one row, and the epoch is the fencing token
that the runner reads before a start or resume and raises when it takes ownership. The
migration inserts the row at epoch 0. ``ota_app`` may read it and raise the epoch; it
may not insert or delete it and ``ota_technician`` has no access. The same revision also
moves the four state columns of ``private.session_checkpoints`` and the three collection
columns of ``observed.findings`` to ``MAIN`` storage, and sets fillfactor 25 on both
tables, so a checkpoint update stays on its page and is HOT. No index is added to the
checkpoint table.

Revision ID: 0003_runner_recovery
Revises: 0002_function_defaults
Create Date: 2026-12-23 23:00:00.000000
"""

from __future__ import annotations

from alembic import op

revision = "0003_runner_recovery"
down_revision = "0002_function_defaults"
branch_labels = None
depends_on = None

CHECKPOINT_STATE_COLUMNS = ("sim_state", "rng_state", "delivery_state", "rule_memory")
FINDING_COLLECTION_COLUMNS = ("sample_refs", "compared_values", "evidence_history")


def _set_storage(table: str, columns: tuple[str, ...], storage: str) -> None:
    actions = ", ".join(f"ALTER COLUMN {column} SET STORAGE {storage}" for column in columns)
    op.execute(f"ALTER TABLE {table} {actions}")


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE runner.runner_ownership (
            singleton boolean PRIMARY KEY DEFAULT true,
            epoch bigint NOT NULL DEFAULT 0,
            CONSTRAINT runner_ownership_singleton_check CHECK (singleton),
            CONSTRAINT runner_ownership_epoch_check CHECK (epoch >= 0)
        )
        """
    )
    # The row the runner fences its epoch on. It exists before any runner starts.
    op.execute("INSERT INTO runner.runner_ownership (singleton, epoch) VALUES (true, 0)")
    # The app raises the epoch when it takes ownership and reads it before a start or a
    # resume. Only the migration inserts the row; the app has no INSERT or DELETE.
    op.execute("GRANT SELECT, UPDATE ON TABLE runner.runner_ownership TO ota_app")

    # MAIN keeps the JSONB values compressed and in the row instead of out of line, so
    # an update of the checkpoint or a finding rewrites the row in place.
    _set_storage("private.session_checkpoints", CHECKPOINT_STATE_COLUMNS, "MAIN")
    _set_storage("observed.findings", FINDING_COLLECTION_COLUMNS, "MAIN")

    # The reserved quarter of every page leaves room for a HOT update of the same row.
    op.execute("ALTER TABLE private.session_checkpoints SET (fillfactor = 25)")
    op.execute("ALTER TABLE observed.findings SET (fillfactor = 25)")


def downgrade() -> None:
    op.execute("ALTER TABLE observed.findings RESET (fillfactor)")
    op.execute("ALTER TABLE private.session_checkpoints RESET (fillfactor)")
    _set_storage("observed.findings", FINDING_COLLECTION_COLUMNS, "EXTENDED")
    _set_storage("private.session_checkpoints", CHECKPOINT_STATE_COLUMNS, "EXTENDED")
    op.execute("DROP TABLE IF EXISTS runner.runner_ownership")
