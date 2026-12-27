"""Public event numbers, the assessment event, and the corrected technician views.

``runner.session_events`` keeps its internal ``event_id`` (storage, recovery, audit,
ground truth) and gains ``public_id``: 1, 2, 3 ... without gaps over the events a
technician may see. A BEFORE INSERT trigger numbers public rows from
``runner.runner_states.last_public_id`` while the writer already holds that row lock.
``runner.is_public_event`` is the one allowlist: STAGE_CHANGED and OWNER_CHANGED are
never public, whatever their visibility says. ``runner.public_payload`` keeps only the
listed top-level fields of a public payload; the typed API models check the rest.

The event type ``ASSESSMENT_CHANGED`` joins the closed vocabulary. Old event rows keep
their content and internal number; the backfill numbers public rows in internal order.
``technician.session_events`` shows ``public_id AS event_id``; ``technician.sessions``
shows ``last_public_id AS last_event_id`` and appends the vehicle's ``synthetic_code``
and ``vehicle_profile`` to every session row.

Going back from this revision is not supported: the public numbers are the only stable
reference a technician has, and a downgrade cannot renumber the stored history back
without changing rows. Restore a backup instead.

Revision ID: 0004_diagnosis_events
Revises: 0003_runner_recovery
Create Date: 2026-12-25 13:20:00.000000
"""

from __future__ import annotations

from alembic import op

revision = "0004_diagnosis_events"
down_revision = "0003_runner_recovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. One allowlist. It decides the public number, the CHECK and through the public id
    # the technician view. STAGE_CHANGED and OWNER_CHANGED never count as public.
    op.execute(
        """
        CREATE FUNCTION runner.is_public_event(event_type text, visibility text)
        RETURNS boolean
        LANGUAGE sql
        IMMUTABLE
        PARALLEL SAFE
        AS $$
            SELECT (
                visibility = 'OBSERVED'
                AND event_type IN (
                    'TELEMETRY_RECEIVED',
                    'FINDING_OPENED', 'FINDING_SUSPENDED', 'FINDING_RESUMED',
                    'FINDING_RECOVERED', 'FINDING_ENDED_UNRESOLVED',
                    'ASSESSMENT_CHANGED'
                )
            ) OR (
                visibility = 'ADMIN'
                AND event_type IN (
                    'SESSION_CREATED', 'SESSION_STARTED', 'SESSION_PAUSED',
                    'SESSION_RESUMED', 'SPEED_CHANGED', 'RESTART_PAUSED',
                    'SESSION_FINISHED', 'SESSION_CANCELLED', 'RESOURCE_LIMIT'
                )
            )
        $$;
        """
    )
    # 2. Top-level fields a public payload may carry, by event type. The typed API models
    # refuse anything else inside a payload and any unknown field in an answer.
    op.execute(
        """
        CREATE FUNCTION runner.public_payload(event_type text, payload jsonb)
        RETURNS jsonb
        LANGUAGE sql
        IMMUTABLE
        PARALLEL SAFE
        AS $$
            SELECT COALESCE(jsonb_object_agg(k, v), '{}'::jsonb)
            FROM jsonb_each(payload) AS x(k, v)
            WHERE k = ANY (
                CASE event_type
                    WHEN 'SESSION_CREATED' THEN
                        ARRAY['vehicle_id', 'starting_version', 'target_version']
                    WHEN 'SESSION_STARTED' THEN ARRAY['speed', 'engine_version']
                    WHEN 'SESSION_RESUMED' THEN ARRAY['speed', 'engine_version']
                    WHEN 'SESSION_PAUSED' THEN ARRAY['reason']
                    WHEN 'SPEED_CHANGED' THEN ARRAY['old_speed', 'new_speed']
                    WHEN 'RESTART_PAUSED' THEN ARRAY['reason', 'previous_state']
                    WHEN 'SESSION_FINISHED' THEN ARRAY['observed_outcome']
                    WHEN 'SESSION_CANCELLED' THEN ARRAY[]::text[]
                    WHEN 'RESOURCE_LIMIT' THEN
                        ARRAY['resource', 'limit', 'observed_outcome']
                    WHEN 'TELEMETRY_RECEIVED' THEN
                        ARRAY['source_sequence', 'source_sim_ms', 'delivered_sim_ms',
                              'reported_stage', 'heartbeat', 'terminal_report']
                    WHEN 'ASSESSMENT_CHANGED' THEN
                        ARRAY['summary', 'summary_detail', 'summary_evidence_grade',
                              'assessment', 'checks', 'suspended']
                    ELSE
                        ARRAY['code', 'occurrence_id', 'status_after', 'evidence']
                END
            )
        $$;
        """
    )
    # 3. The new event type joins the closed vocabulary.
    op.execute("ALTER TABLE runner.session_events DROP CONSTRAINT session_events_event_type_check")
    op.execute(
        """
        ALTER TABLE runner.session_events ADD CONSTRAINT session_events_event_type_check CHECK (
            event_type IN (
                'SESSION_CREATED', 'SESSION_STARTED', 'SESSION_PAUSED', 'SESSION_RESUMED',
                'SPEED_CHANGED', 'RESTART_PAUSED', 'SESSION_FINISHED', 'SESSION_CANCELLED',
                'RESOURCE_LIMIT', 'OWNER_CHANGED', 'TELEMETRY_RECEIVED', 'STAGE_CHANGED',
                'FINDING_OPENED', 'FINDING_SUSPENDED', 'FINDING_RESUMED',
                'FINDING_RECOVERED', 'FINDING_ENDED_UNRESOLVED', 'ASSESSMENT_CHANGED'
            )
        );
        """
    )
    # 4. Public numbers: old rows are numbered in the order of their internal event_id.
    op.execute("ALTER TABLE runner.session_events ADD COLUMN public_id bigint")
    op.execute(
        "ALTER TABLE runner.runner_states ADD COLUMN last_public_id bigint NOT NULL DEFAULT 0"
    )
    op.execute(
        """
        UPDATE runner.session_events AS e
        SET public_id = n.p
        FROM (
            SELECT session_id, event_id,
                   row_number() OVER (PARTITION BY session_id ORDER BY event_id) AS p
            FROM runner.session_events
            WHERE runner.is_public_event(event_type, visibility)
        ) AS n
        WHERE n.session_id = e.session_id AND n.event_id = e.event_id;
        """
    )
    op.execute(
        """
        UPDATE runner.runner_states AS r
        SET last_public_id = m.p
        FROM (
            SELECT session_id, max(public_id) AS p
            FROM runner.session_events
            WHERE public_id IS NOT NULL
            GROUP BY session_id
        ) AS m
        WHERE m.session_id = r.session_id;
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM runner.runner_states AS r
                LEFT JOIN (
                    SELECT session_id, count(*) AS n
                    FROM runner.session_events
                    WHERE public_id IS NOT NULL
                    GROUP BY session_id
                ) AS m ON m.session_id = r.session_id
                WHERE r.last_public_id <> COALESCE(m.n, 0)
            ) THEN
                RAISE EXCEPTION 'public event numbering backfill is not consistent';
            END IF;
        END
        $$;
        """
    )
    op.execute(
        """
        ALTER TABLE runner.session_events ADD CONSTRAINT session_events_public_id_check
        CHECK ((public_id IS NOT NULL) = runner.is_public_event(event_type, visibility));
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_session_events_public
            ON runner.session_events (session_id, public_id)
            WHERE public_id IS NOT NULL;
        """
    )
    op.execute(
        """
        CREATE INDEX ix_session_events_assessment
            ON runner.session_events (session_id, public_id DESC)
            WHERE event_type = 'ASSESSMENT_CHANGED';
        """
    )
    # 5. The database gives the number, so no writer can forget it. The writer already
    # holds the session's runner_states row lock (the same one the tick reserves under).
    op.execute(
        """
        CREATE FUNCTION runner.assign_public_id()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF runner.is_public_event(NEW.event_type, NEW.visibility) THEN
                UPDATE runner.runner_states
                SET last_public_id = last_public_id + 1
                WHERE session_id = NEW.session_id
                RETURNING last_public_id INTO NEW.public_id;
            ELSE
                NEW.public_id := NULL;
            END IF;
            RETURN NEW;
        END
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER session_events_public_id
        BEFORE INSERT ON runner.session_events
        FOR EACH ROW
        EXECUTE FUNCTION runner.assign_public_id();
        """
    )
    # The CHECK is evaluated as the inserting role, the trigger runs as that role too.
    op.execute(
        "GRANT EXECUTE ON FUNCTION runner.is_public_event(text, text), "
        "runner.assign_public_id() TO ota_app"
    )
    # A view's function call is checked against the reader: both roles read the view.
    op.execute(
        "GRANT EXECUTE ON FUNCTION runner.public_payload(text, jsonb) TO ota_app, ota_technician"
    )
    # 6. What a technician sees is called event_id and is the public number: same columns
    # and types as before, from the rows the allowlist numbered.
    op.execute(
        """
        CREATE OR REPLACE VIEW technician.session_events WITH (security_barrier = true) AS
        SELECT session_id, public_id AS event_id, sim_ms, recorded_at, event_type,
               schema_version, runner.public_payload(event_type, payload) AS payload
        FROM runner.session_events
        WHERE public_id IS NOT NULL;
        """
    )
    # The session row keeps its columns in order; last_event_id becomes the public number
    # and the vehicle's code and profile are appended for every session answer.
    op.execute(
        """
        CREATE OR REPLACE VIEW technician.sessions WITH (security_barrier = true) AS
        SELECT s.id, s.vehicle_id, s.starting_version, s.target_version, rs.runner_state,
               rs.pause_reason, rs.speed, rs.sim_ms,
               rs.last_public_id AS last_event_id,
               ss.observed_outcome, ss.duplicate_count, ss.late_count, s.policy_hash,
               s.engine_version, s.created_at, rs.started_at, rs.finished_at,
               v.synthetic_code, v.profile AS vehicle_profile
        FROM runner.update_sessions AS s
        JOIN runner.runner_states AS rs ON rs.session_id = s.id
        JOIN observed.session_summaries AS ss ON ss.session_id = s.id
        JOIN observed.vehicles AS v ON v.id = s.vehicle_id;
        """
    )
    op.execute(
        "GRANT SELECT ON TABLE technician.sessions, technician.session_events "
        "TO ota_app, ota_technician"
    )


def downgrade() -> None:
    raise RuntimeError(
        "going back from 0004_diagnosis_events is not supported: public event numbers "
        "are a technician-visible reference; restore a backup instead"
    )
