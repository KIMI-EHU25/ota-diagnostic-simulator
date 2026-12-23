"""Create the OTA simulator tables, technician views and role grants.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-23 00:00:00.000000
"""

from __future__ import annotations

from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

OTA_STAGES = """
    'IDLE', 'UPDATE_AVAILABLE', 'PRECHECK', 'CONNECTING', 'DOWNLOADING',
    'TRANSFER_PAUSED', 'RETRY_WAIT', 'VERIFYING', 'READY_TO_INSTALL', 'INSTALLING',
    'POST_INSTALL_CHECK', 'COMPLETED', 'FAILED', 'CANCELLED'
"""

FAILURE_CODES = """
    'PRECHECK_FAILED', 'STORAGE_INSUFFICIENT', 'TRANSFER_TIMEOUT', 'RETRY_EXHAUSTED',
    'VERIFICATION_FAILED', 'INSTALLATION_FAILED', 'POST_INSTALL_CHECK_FAILED'
"""

EVENT_TYPES = """
    'SESSION_CREATED', 'SESSION_STARTED', 'SESSION_PAUSED', 'SESSION_RESUMED',
    'SESSION_FINISHED', 'SESSION_CANCELLED', 'RESTART_PAUSED', 'SPEED_CHANGED',
    'RESOURCE_LIMIT', 'OWNER_CHANGED', 'TELEMETRY_RECEIVED', 'STAGE_CHANGED',
    'FINDING_OPENED', 'FINDING_SUSPENDED', 'FINDING_RESUMED', 'FINDING_RECOVERED',
    'FINDING_ENDED_UNRESOLVED'
"""

FINDING_CODES = """
    'TELEMETRY_STALE', 'DOWNLOAD_STALLED', 'NETWORK_THROUGHPUT_LOW',
    'PROGRESS_REPORTING_MISMATCH', 'EXCESSIVE_RETRIES', 'NETWORK_INTERRUPTION',
    'VERIFICATION_FAILED', 'STORAGE_INSUFFICIENT', 'VERIFICATION_DELAYED',
    'INSTALLATION_DELAYED', 'POSSIBLE_SHARED_INFRASTRUCTURE_ISSUE'
"""

# The public allowlist for session events. ADMIN events of other types and every PRIVATE
# event stay outside the technician view.
VISIBLE_ADMIN_EVENT_TYPES = """
    'SESSION_CREATED', 'SESSION_STARTED', 'SESSION_PAUSED', 'SESSION_RESUMED',
    'SPEED_CHANGED', 'RESTART_PAUSED', 'SESSION_FINISHED', 'SESSION_CANCELLED',
    'RESOURCE_LIMIT'
"""

TABLES = (
    "observed.vehicles, observed.diagnostic_policies, runner.update_sessions, "
    "runner.runner_states, runner.session_events, observed.session_summaries, "
    "observed.telemetry_samples, observed.findings, private.scenario_presets, "
    "private.simulation_configs, private.session_checkpoints, "
    "private.state_transitions, private.session_truth"
)

VIEWS = (
    "technician.vehicles, technician.diagnostic_policies, technician.sessions, "
    "technician.telemetry_samples, technician.session_events, technician.findings"
)

# The app may write simulator data but never the seeded policy or scenario presets.
INSERT_TABLES = (
    "observed.vehicles, runner.update_sessions, runner.runner_states, "
    "runner.session_events, observed.session_summaries, observed.telemetry_samples, "
    "observed.findings, private.simulation_configs, private.session_checkpoints, "
    "private.state_transitions, private.session_truth"
)


def _execute(*statements: str) -> None:
    for statement in statements:
        op.execute(statement.strip())


def upgrade() -> None:
    _execute(
        """
        DO $$
        BEGIN
            IF current_user <> 'ota_owner' THEN
                RAISE EXCEPTION 'migrations must run as ota_owner, not %', current_user;
            END IF;
        END
        $$;
        """,
        "CREATE SCHEMA IF NOT EXISTS private",
        "CREATE SCHEMA IF NOT EXISTS runner",
        "CREATE SCHEMA IF NOT EXISTS observed",
        "CREATE SCHEMA IF NOT EXISTS technician",
        # The version table lives in runner so the app role can read it there. Alembic
        # normally creates it before the first revision runs; create it here when the
        # upgrade is executed by another Alembic entry point.
        """
        CREATE TABLE IF NOT EXISTS runner.alembic_version (
            version_num varchar(32) NOT NULL,
            CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
        );
        """,
    )

    _execute(
        """
        CREATE TABLE observed.vehicles (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            synthetic_code text NOT NULL,
            profile text NOT NULL,
            last_confirmed_version text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT vehicles_synthetic_code_key UNIQUE (synthetic_code),
            CONSTRAINT vehicles_synthetic_code_check CHECK (synthetic_code LIKE 'SYN-%')
        );
        """,
        """
        CREATE TABLE observed.diagnostic_policies (
            hash text PRIMARY KEY,
            version text NOT NULL,
            canonical_json text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        );
        """,
        """
        CREATE TABLE runner.update_sessions (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            vehicle_id uuid NOT NULL REFERENCES observed.vehicles (id),
            starting_version text NOT NULL,
            target_version text NOT NULL,
            policy_hash text NOT NULL REFERENCES observed.diagnostic_policies (hash),
            engine_version text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT update_sessions_versions_differ CHECK (starting_version <> target_version)
        );
        """,
        """
        CREATE INDEX ix_update_sessions_created_at_id
            ON runner.update_sessions (created_at DESC, id DESC);
        """,
        """
        CREATE TABLE runner.runner_states (
            session_id uuid PRIMARY KEY REFERENCES runner.update_sessions (id),
            runner_state text NOT NULL DEFAULT 'CREATED',
            pause_reason text,
            stop_reason text,
            speed text NOT NULL DEFAULT '1',
            sim_ms bigint NOT NULL DEFAULT 0,
            last_event_id bigint NOT NULL DEFAULT 0,
            owner_epoch bigint NOT NULL DEFAULT 0,
            started_at timestamptz,
            finished_at timestamptz,
            CONSTRAINT runner_states_state_check CHECK (
                runner_state IN (
                    'CREATED', 'RUNNING', 'OPERATOR_PAUSED', 'RESTART_PAUSED',
                    'FINISHED', 'CANCELLED'
                )
            ),
            CONSTRAINT runner_states_speed_check CHECK (
                speed IN ('1', '5', '10', '30', '60', '120', 'instant')
            ),
            CONSTRAINT runner_states_finished_at_check CHECK (
                (runner_state IN ('FINISHED', 'CANCELLED')) = (finished_at IS NOT NULL)
            ),
            CONSTRAINT runner_states_sim_ms_check CHECK (sim_ms >= 0),
            CONSTRAINT runner_states_last_event_id_check CHECK (last_event_id >= 0),
            CONSTRAINT runner_states_owner_epoch_check CHECK (owner_epoch >= 0)
        );
        """,
        f"""
        CREATE TABLE runner.session_events (
            session_id uuid NOT NULL REFERENCES runner.update_sessions (id),
            event_id bigint NOT NULL,
            sim_ms bigint NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT now(),
            event_type text NOT NULL,
            visibility text NOT NULL,
            schema_version integer NOT NULL,
            payload jsonb NOT NULL,
            PRIMARY KEY (session_id, event_id),
            CONSTRAINT session_events_event_id_check CHECK (event_id > 0),
            CONSTRAINT session_events_sim_ms_check CHECK (sim_ms >= 0),
            CONSTRAINT session_events_visibility_check CHECK (
                visibility IN ('OBSERVED', 'ADMIN', 'PRIVATE')
            ),
            CONSTRAINT session_events_schema_version_check CHECK (schema_version >= 1),
            CONSTRAINT session_events_payload_object_check CHECK (
                jsonb_typeof(payload) = 'object'
            ),
            CONSTRAINT session_events_payload_size_check CHECK (
                octet_length(payload::text) <= 16384
            ),
            CONSTRAINT session_events_event_type_check CHECK (
                event_type IN ({EVENT_TYPES})
            )
        );
        """,
        """
        CREATE TABLE observed.session_summaries (
            session_id uuid PRIMARY KEY REFERENCES runner.update_sessions (id),
            observed_outcome text NOT NULL DEFAULT 'PENDING',
            duplicate_count integer NOT NULL DEFAULT 0,
            late_count integer NOT NULL DEFAULT 0,
            CONSTRAINT session_summaries_outcome_check CHECK (
                observed_outcome IN (
                    'PENDING', 'COMPLETED', 'FAILED', 'CANCELLED', 'UNCONFIRMED'
                )
            ),
            CONSTRAINT session_summaries_counts_check CHECK (
                duplicate_count >= 0 AND late_count >= 0
            )
        );
        """,
        f"""
        CREATE TABLE observed.telemetry_samples (
            session_id uuid NOT NULL REFERENCES runner.update_sessions (id),
            source_sequence bigint NOT NULL,
            source_sim_ms bigint NOT NULL,
            delivered_sim_ms bigint NOT NULL,
            heartbeat boolean NOT NULL,
            terminal_report boolean NOT NULL,
            reported_stage text NOT NULL,
            retained_bytes bigint NOT NULL,
            package_size_bytes bigint NOT NULL,
            displayed_progress_pct numeric NOT NULL,
            throughput_mbps numeric NOT NULL,
            connected boolean NOT NULL,
            retries integer NOT NULL,
            latency_ms bigint,
            storage_available_bytes bigint NOT NULL,
            reported_version text NOT NULL,
            target_version text NOT NULL,
            failure_code text,
            PRIMARY KEY (session_id, source_sequence),
            CONSTRAINT telemetry_source_sequence_check CHECK (source_sequence >= 1),
            CONSTRAINT telemetry_source_sim_ms_check CHECK (source_sim_ms >= 0),
            CONSTRAINT telemetry_delivery_order_check CHECK (
                delivered_sim_ms >= source_sim_ms
            ),
            CONSTRAINT telemetry_retained_check CHECK (
                retained_bytes >= 0
                AND package_size_bytes > 0
                AND retained_bytes <= package_size_bytes
            ),
            CONSTRAINT telemetry_percent_check CHECK (
                displayed_progress_pct >= 0 AND displayed_progress_pct <= 100
            ),
            CONSTRAINT telemetry_throughput_check CHECK (throughput_mbps >= 0),
            CONSTRAINT telemetry_retries_check CHECK (retries >= 0),
            CONSTRAINT telemetry_latency_check CHECK (latency_ms IS NULL OR latency_ms >= 0),
            CONSTRAINT telemetry_storage_check CHECK (storage_available_bytes >= 0),
            CONSTRAINT telemetry_reported_stage_check CHECK (
                reported_stage IN ({OTA_STAGES})
            ),
            CONSTRAINT telemetry_failure_code_check CHECK (
                failure_code IS NULL OR failure_code IN ({FAILURE_CODES})
            ),
            CONSTRAINT telemetry_terminal_report_check CHECK (
                terminal_report = (reported_stage IN ('COMPLETED', 'FAILED', 'CANCELLED'))
            ),
            CONSTRAINT telemetry_failure_stage_check CHECK (
                (reported_stage = 'FAILED') = (failure_code IS NOT NULL)
            )
        );
        """,
        """
        CREATE INDEX ix_telemetry_samples_session_source_sim_ms
            ON observed.telemetry_samples (session_id, source_sim_ms);
        """,
        f"""
        CREATE TABLE observed.findings (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            session_id uuid NOT NULL REFERENCES runner.update_sessions (id),
            occurrence_id text NOT NULL,
            code text NOT NULL,
            scope text NOT NULL,
            classification text NOT NULL,
            severity text NOT NULL,
            evidence_grade text NOT NULL,
            status text NOT NULL,
            status_reason text,
            first_seen_sim_ms bigint NOT NULL,
            detected_sim_ms bigint NOT NULL,
            last_seen_sim_ms bigint NOT NULL,
            resolved_sim_ms bigint,
            resolution text,
            sample_refs jsonb NOT NULL,
            compared_values jsonb NOT NULL,
            threshold text NOT NULL,
            suggested_next_check text NOT NULL,
            uncertainty text NOT NULL,
            evidence_history jsonb NOT NULL,
            CONSTRAINT findings_session_occurrence_key UNIQUE (session_id, occurrence_id),
            CONSTRAINT findings_code_check CHECK (code IN ({FINDING_CODES})),
            CONSTRAINT findings_classification_check CHECK (
                classification IN (
                    'OBSERVED_SYMPTOM', 'POSSIBLE_CONTRIBUTOR', 'OBSERVABILITY_GAP'
                )
            ),
            CONSTRAINT findings_severity_check CHECK (
                severity IN ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO')
            ),
            CONSTRAINT findings_evidence_grade_check CHECK (
                evidence_grade IN ('STRONG', 'MODERATE', 'LIMITED', 'INSUFFICIENT')
            ),
            CONSTRAINT findings_status_check CHECK (
                status IN ('OPEN', 'SUSPENDED', 'RESOLVED', 'ENDED_UNRESOLVED')
            ),
            CONSTRAINT findings_resolution_check CHECK (
                resolution IS NULL OR resolution IN ('RECOVERED', 'ENDED_UNRESOLVED')
            ),
            CONSTRAINT findings_status_resolution_check CHECK (
                (status IN ('RESOLVED', 'ENDED_UNRESOLVED'))
                = (resolved_sim_ms IS NOT NULL AND resolution IS NOT NULL)
            ),
            CONSTRAINT findings_recovered_resolution_check CHECK (
                status <> 'RESOLVED' OR resolution = 'RECOVERED'
            ),
            CONSTRAINT findings_unresolved_resolution_check CHECK (
                status <> 'ENDED_UNRESOLVED' OR resolution = 'ENDED_UNRESOLVED'
            ),
            CONSTRAINT findings_first_seen_check CHECK (first_seen_sim_ms >= 0),
            CONSTRAINT findings_detected_check CHECK (
                detected_sim_ms >= first_seen_sim_ms AND last_seen_sim_ms >= detected_sim_ms
            ),
            CONSTRAINT findings_resolved_sim_ms_check CHECK (
                resolved_sim_ms IS NULL OR resolved_sim_ms >= 0
            ),
            CONSTRAINT findings_sample_refs_check CHECK (jsonb_typeof(sample_refs) = 'array'),
            CONSTRAINT findings_compared_values_check CHECK (
                jsonb_typeof(compared_values) = 'object'
            ),
            CONSTRAINT findings_evidence_history_check CHECK (
                jsonb_typeof(evidence_history) = 'array'
            )
        );
        """,
        """
        CREATE UNIQUE INDEX uq_findings_active_code_scope
            ON observed.findings (session_id, code, scope)
            WHERE status IN ('OPEN', 'SUSPENDED');
        """,
        """
        CREATE TABLE private.scenario_presets (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            slug text NOT NULL,
            version integer NOT NULL,
            title text NOT NULL,
            config jsonb NOT NULL,
            CONSTRAINT scenario_presets_slug_version_key UNIQUE (slug, version),
            CONSTRAINT scenario_presets_version_check CHECK (version >= 1),
            CONSTRAINT scenario_presets_config_check CHECK (jsonb_typeof(config) = 'object')
        );
        """,
        """
        CREATE TABLE private.simulation_configs (
            session_id uuid PRIMARY KEY REFERENCES runner.update_sessions (id),
            scenario_preset_id uuid NOT NULL REFERENCES private.scenario_presets (id),
            seed bigint NOT NULL,
            config jsonb NOT NULL,
            config_schema_version integer NOT NULL,
            CONSTRAINT simulation_configs_seed_check CHECK (seed >= 0),
            CONSTRAINT simulation_configs_schema_version_check CHECK (
                config_schema_version >= 1
            ),
            CONSTRAINT simulation_configs_config_check CHECK (jsonb_typeof(config) = 'object')
        );
        """,
        """
        CREATE TABLE private.session_checkpoints (
            session_id uuid PRIMARY KEY REFERENCES runner.update_sessions (id),
            sim_ms bigint NOT NULL DEFAULT 0,
            last_event_id bigint NOT NULL DEFAULT 0,
            last_source_sequence bigint NOT NULL DEFAULT 0,
            state_schema_version integer NOT NULL DEFAULT 1,
            sim_state jsonb NOT NULL,
            rng_state jsonb NOT NULL,
            delivery_state jsonb NOT NULL,
            rule_memory jsonb NOT NULL,
            CONSTRAINT session_checkpoints_sim_ms_check CHECK (sim_ms >= 0),
            CONSTRAINT session_checkpoints_last_event_id_check CHECK (last_event_id >= 0),
            CONSTRAINT session_checkpoints_last_source_sequence_check CHECK (
                last_source_sequence >= 0
            ),
            CONSTRAINT session_checkpoints_schema_version_check CHECK (
                state_schema_version >= 1
            )
        );
        """,
        f"""
        CREATE TABLE private.state_transitions (
            session_id uuid NOT NULL REFERENCES runner.update_sessions (id),
            event_id bigint NOT NULL,
            sim_ms bigint NOT NULL,
            from_stage text NOT NULL,
            to_stage text NOT NULL,
            reason text NOT NULL,
            PRIMARY KEY (session_id, event_id),
            CONSTRAINT state_transitions_event_id_check CHECK (event_id > 0),
            CONSTRAINT state_transitions_sim_ms_check CHECK (sim_ms >= 0),
            CONSTRAINT state_transitions_from_stage_check CHECK (from_stage IN ({OTA_STAGES})),
            CONSTRAINT state_transitions_to_stage_check CHECK (to_stage IN ({OTA_STAGES}))
        );
        """,
        """
        CREATE TABLE private.session_truth (
            session_id uuid PRIMARY KEY REFERENCES runner.update_sessions (id),
            internal_outcome text,
            failure_reason text,
            installed_version text NOT NULL,
            CONSTRAINT session_truth_internal_outcome_check CHECK (
                internal_outcome IS NULL OR internal_outcome IN (
                    'PENDING', 'COMPLETED', 'FAILED', 'CANCELLED', 'UNCONFIRMED'
                )
            )
        );
        """,
    )

    _execute(
        """
        CREATE VIEW technician.vehicles WITH (security_barrier = true) AS
        SELECT id, synthetic_code, profile, last_confirmed_version, created_at
        FROM observed.vehicles;
        """,
        """
        CREATE VIEW technician.diagnostic_policies WITH (security_barrier = true) AS
        SELECT hash, version, canonical_json, created_at
        FROM observed.diagnostic_policies;
        """,
        """
        CREATE VIEW technician.sessions WITH (security_barrier = true) AS
        SELECT
            s.id,
            s.vehicle_id,
            s.starting_version,
            s.target_version,
            rs.runner_state,
            rs.pause_reason,
            rs.speed,
            rs.sim_ms,
            rs.last_event_id,
            ss.observed_outcome,
            ss.duplicate_count,
            ss.late_count,
            s.policy_hash,
            s.engine_version,
            s.created_at,
            rs.started_at,
            rs.finished_at
        FROM runner.update_sessions AS s
        JOIN runner.runner_states AS rs ON rs.session_id = s.id
        JOIN observed.session_summaries AS ss ON ss.session_id = s.id;
        """,
        """
        CREATE VIEW technician.telemetry_samples WITH (security_barrier = true) AS
        SELECT
            session_id,
            source_sequence,
            source_sim_ms,
            delivered_sim_ms,
            heartbeat,
            terminal_report,
            reported_stage,
            retained_bytes,
            package_size_bytes,
            displayed_progress_pct,
            throughput_mbps,
            connected,
            retries,
            latency_ms,
            storage_available_bytes,
            reported_version,
            target_version,
            failure_code
        FROM observed.telemetry_samples;
        """,
        f"""
        CREATE VIEW technician.session_events WITH (security_barrier = true) AS
        SELECT session_id, event_id, sim_ms, recorded_at, event_type, schema_version, payload
        FROM runner.session_events
        WHERE visibility = 'OBSERVED'
            OR (
                visibility = 'ADMIN'
                AND event_type IN ({VISIBLE_ADMIN_EVENT_TYPES})
            );
        """,
        """
        CREATE VIEW technician.findings WITH (security_barrier = true) AS
        SELECT
            id,
            session_id,
            occurrence_id,
            code,
            scope,
            classification,
            severity,
            evidence_grade,
            status,
            status_reason,
            first_seen_sim_ms,
            detected_sim_ms,
            last_seen_sim_ms,
            resolved_sim_ms,
            resolution,
            sample_refs,
            compared_values,
            threshold,
            suggested_next_check,
            uncertainty,
            evidence_history
        FROM observed.findings;
        """,
    )

    _execute(
        # PUBLIC holds no privilege in these schemas or in the default public schema.
        "REVOKE ALL ON SCHEMA private, runner, observed, technician FROM PUBLIC",
        "REVOKE ALL ON SCHEMA public FROM PUBLIC",
        "REVOKE ALL ON ALL TABLES IN SCHEMA private, runner, observed, technician FROM PUBLIC",
        "REVOKE ALL ON ALL SEQUENCES IN SCHEMA private, runner, observed, technician FROM PUBLIC",
        "REVOKE ALL ON ALL FUNCTIONS IN SCHEMA private, runner, observed, technician FROM PUBLIC",
        """
        ALTER DEFAULT PRIVILEGES FOR ROLE ota_owner
            IN SCHEMA private, runner, observed, technician
            REVOKE ALL ON TABLES FROM PUBLIC;
        """,
        """
        ALTER DEFAULT PRIVILEGES FOR ROLE ota_owner
            IN SCHEMA private, runner, observed, technician
            REVOKE ALL ON SEQUENCES FROM PUBLIC;
        """,
        """
        ALTER DEFAULT PRIVILEGES FOR ROLE ota_owner
            IN SCHEMA private, runner, observed, technician
            REVOKE ALL ON FUNCTIONS FROM PUBLIC;
        """,
        # Application role: SELECT everywhere, INSERT where data is written, UPDATE on the
        # six mutable tables, and never DELETE, TRUNCATE, REFERENCES or TRIGGER.
        "GRANT USAGE ON SCHEMA observed, runner, private, technician TO ota_app",
        f"GRANT SELECT ON TABLE {TABLES}, runner.alembic_version TO ota_app",
        f"GRANT SELECT ON TABLE {VIEWS} TO ota_app",
        f"""
        GRANT INSERT ON TABLE {INSERT_TABLES} TO ota_app;
        """,
        """
        GRANT UPDATE ON TABLE
            observed.vehicles,
            observed.findings,
            observed.session_summaries,
            runner.runner_states,
            private.session_checkpoints,
            private.session_truth
        TO ota_app;
        """,
        # Technician role: the six views are its entire world.
        "GRANT USAGE ON SCHEMA technician TO ota_technician",
        f"GRANT SELECT ON TABLE {VIEWS} TO ota_technician",
    )


def downgrade() -> None:
    _execute(
        "DROP VIEW IF EXISTS technician.findings",
        "DROP VIEW IF EXISTS technician.session_events",
        "DROP VIEW IF EXISTS technician.telemetry_samples",
        "DROP VIEW IF EXISTS technician.sessions",
        "DROP VIEW IF EXISTS technician.diagnostic_policies",
        "DROP VIEW IF EXISTS technician.vehicles",
        "DROP TABLE IF EXISTS observed.findings",
        "DROP TABLE IF EXISTS observed.telemetry_samples",
        "DROP TABLE IF EXISTS observed.session_summaries",
        "DROP TABLE IF EXISTS runner.session_events",
        "DROP TABLE IF EXISTS runner.runner_states",
        "DROP TABLE IF EXISTS private.state_transitions",
        "DROP TABLE IF EXISTS private.session_checkpoints",
        "DROP TABLE IF EXISTS private.session_truth",
        "DROP TABLE IF EXISTS private.simulation_configs",
        "DROP TABLE IF EXISTS runner.update_sessions",
        "DROP TABLE IF EXISTS private.scenario_presets",
        "DROP TABLE IF EXISTS observed.vehicles",
        "DROP TABLE IF EXISTS observed.diagnostic_policies",
        "DROP SCHEMA IF EXISTS technician",
        "DROP SCHEMA IF EXISTS observed",
        "DROP SCHEMA IF EXISTS private",
    )
