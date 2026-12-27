"""The comparison bundle of three sessions.

A bundle is one row of ``runner.comparisons`` (idempotency key, request hash, barrier
time) and exactly three rows of ``runner.comparison_sessions``, one per position. The
session id is unique across bundles, so a session belongs to at most one bundle and a
comparison can tell whether all requested sessions are in the same bundle. The runner
store only; which session is which case stays in ``private.simulation_configs``.

``technician.comparison_sessions`` is the one view a technician may read: comparison id,
position, session id, barrier time and creation time. Nothing in it names a case.

Revision ID: 0005_comparisons
Revises: 0004_diagnosis_events
Create Date: 2026-12-25 13:20:00.000000
"""

from __future__ import annotations

from alembic import op

revision = "0005_comparisons"
down_revision = "0004_diagnosis_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE runner.comparisons (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            idempotency_key text NOT NULL UNIQUE
                CHECK (idempotency_key ~ '^[A-Za-z0-9._:-]{8,128}$'),
            request_sha256 text NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
            barrier_sim_ms bigint NOT NULL
                CHECK (barrier_sim_ms > 0 AND barrier_sim_ms % 1000 = 0),
            created_at timestamptz NOT NULL DEFAULT now()
        );
        """
    )
    op.execute(
        """
        CREATE TABLE runner.comparison_sessions (
            comparison_id uuid NOT NULL REFERENCES runner.comparisons (id),
            position smallint NOT NULL CHECK (position BETWEEN 1 AND 3),
            session_id uuid NOT NULL UNIQUE REFERENCES runner.update_sessions (id),
            PRIMARY KEY (comparison_id, position)
        );
        """
    )
    op.execute(
        """
        CREATE VIEW technician.comparison_sessions WITH (security_barrier = true) AS
        SELECT cs.comparison_id, cs.position, cs.session_id, c.barrier_sim_ms, c.created_at
        FROM runner.comparison_sessions AS cs
        JOIN runner.comparisons AS c ON c.id = cs.comparison_id;
        """
    )
    # The app writes the two runner tables once and never changes them; the technician
    # role sees only the view.
    op.execute(
        "GRANT SELECT, INSERT ON TABLE runner.comparisons, runner.comparison_sessions TO ota_app"
    )
    op.execute("GRANT SELECT ON TABLE technician.comparison_sessions TO ota_app, ota_technician")


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS technician.comparison_sessions")
    op.execute("DROP TABLE IF EXISTS runner.comparison_sessions")
    op.execute("DROP TABLE IF EXISTS runner.comparisons")
