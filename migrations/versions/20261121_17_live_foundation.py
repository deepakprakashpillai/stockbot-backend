"""Add isolated live-trial foundation.

Revision ID: 20261121_17
Revises: 20261117_16

Downgrade refuses when trial evidence exists. No automatic retention or cleanup.
"""

from alembic import op

revision = "20261121_17"
down_revision = "20261117_16"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE live_instrument_snapshots (\n\tid UUID NOT NULL, \n\tprovider_key VARCHAR(250) NOT NULL, \n\tsnapshot_date DATE NOT NULL, \n\traw_metadata JSONB NOT NULL, \n\tcontent_hash VARCHAR(64) NOT NULL, \n\tsegment VARCHAR(80) NOT NULL, \n\tinstrument_type VARCHAR(80) NOT NULL, \n\texpiry DATE, \n\ttick_size NUMERIC(28, 10) NOT NULL, \n\tlot_size INTEGER NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tCONSTRAINT uq_live_instrument_snapshot UNIQUE (provider_key, snapshot_date, content_hash), \n\tCONSTRAINT ck_live_instrument_tick CHECK (tick_size > 0 AND tick_size <> CAST('NaN' AS NUMERIC)), \n\tCONSTRAINT ck_live_instrument_lot CHECK (lot_size > 0)\n)"
    )
    op.execute(
        "CREATE TABLE live_policies (\n\tid UUID NOT NULL, \n\tkind VARCHAR(32) NOT NULL, \n\tversion VARCHAR(100) NOT NULL, \n\tbody JSONB NOT NULL, \n\tbody_hash VARCHAR(64) NOT NULL, \n\tfixture_only BOOLEAN NOT NULL, \n\tapproval_identity VARCHAR(250), \n\tapproval_at TIMESTAMP WITH TIME ZONE, \n\tapproval_source TEXT, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tCONSTRAINT ck_live_policy_kind CHECK (kind IN ('PAPER', 'FEATURE', 'INSTRUMENT_MANIFEST', 'CALENDAR')), \n\tCONSTRAINT uq_live_policy_hash UNIQUE (body_hash)\n)"
    )
    op.execute(
        "CREATE TABLE live_runtime_control (\n\tid VARCHAR(20) NOT NULL, \n\tfence BIGINT DEFAULT '0' NOT NULL, \n\trevision BIGINT DEFAULT '0' NOT NULL, \n\towner_uuid UUID, \n\tlease_expires_at TIMESTAMP WITH TIME ZONE, \n\theartbeat_at TIMESTAMP WITH TIME ZONE, \n\tstatus VARCHAR(32) NOT NULL, \n\tstop_reason TEXT, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tCONSTRAINT ck_live_control_singleton CHECK (id = 'primary'), \n\tCONSTRAINT ck_live_control_fence CHECK (fence >= 0), \n\tCONSTRAINT ck_live_control_revision CHECK (revision >= 0)\n)"
    )
    op.execute(
        "CREATE TABLE live_streams (\n\tid UUID NOT NULL, \n\tprovider VARCHAR(30) NOT NULL, \n\truntime_epoch UUID NOT NULL, \n\tstarted_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tended_at TIMESTAMP WITH TIME ZONE, \n\tdecoder_digest VARCHAR(64) NOT NULL, \n\tconfig_hash VARCHAR(64) NOT NULL, \n\tmetadata_hash VARCHAR(64) NOT NULL, \n\tgap_summary JSONB NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tCONSTRAINT ck_live_stream_provider CHECK (provider = 'upstox'), \n\tCONSTRAINT uq_live_stream_epoch UNIQUE (id, runtime_epoch)\n)"
    )
    op.execute(
        "CREATE TABLE live_input_events (\n\tsequence BIGSERIAL NOT NULL, \n\tstream_id UUID NOT NULL, \n\truntime_epoch UUID NOT NULL, \n\tschema_version VARCHAR(40) NOT NULL, \n\tkind VARCHAR(40) NOT NULL, \n\tinstrument_key VARCHAR(250), \n\tsource_at TIMESTAMP WITH TIME ZONE, \n\treceived_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tavailable_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tingress_monotonic_ns BIGINT NOT NULL, \n\tconnection_generation INTEGER NOT NULL, \n\torigin VARCHAR(40) NOT NULL, \n\tpayload JSONB NOT NULL, \n\tquality JSONB NOT NULL, \n\tcontent_hash VARCHAR(64) NOT NULL, \n\tsystem_event_key VARCHAR(250), \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (sequence), \n\tCONSTRAINT ck_live_input_counters CHECK (sequence > 0 AND connection_generation >= 0 AND ingress_monotonic_ns >= 0), \n\tCONSTRAINT ck_live_input_availability CHECK (available_at >= received_at), \n\tCONSTRAINT ck_live_input_system_key CHECK (system_event_key IS NULL OR origin IN ('SYSTEM', 'OPERATOR')), \n\tCONSTRAINT ck_live_input_schema CHECK (schema_version = 'stockbot.live-input.v1'), \n\tCONSTRAINT ck_live_input_kind CHECK (kind IN ('QUOTE_PATCH', 'MARKET_STATUS', 'TIMER', 'BAR_FINAL', 'WARMUP', 'GAP', 'METADATA', 'COMMAND_BARRIER', 'INTENT_ACTIVATION')), \n\tCONSTRAINT ck_live_input_origin CHECK (origin IN ('WS_UPDATE', 'WS_INITIAL_SNAPSHOT', 'REST_SNAPSHOT', 'REST_HISTORY', 'SYSTEM', 'OPERATOR')), \n\tCONSTRAINT uq_live_input_system_event_key UNIQUE (system_event_key), \n\tCONSTRAINT uq_live_input_stream_sequence UNIQUE (stream_id, sequence), \n\tCONSTRAINT fk_live_input_stream_epoch FOREIGN KEY(stream_id, runtime_epoch) REFERENCES live_streams (id, runtime_epoch) ON DELETE RESTRICT\n)"
    )
    op.execute(
        "CREATE TABLE live_policy_instruments (\n\tpolicy_id UUID NOT NULL, \n\tinstrument_snapshot_id UUID NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (policy_id, instrument_snapshot_id), \n\tFOREIGN KEY(policy_id) REFERENCES live_policies (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(instrument_snapshot_id) REFERENCES live_instrument_snapshots (id) ON DELETE RESTRICT\n)"
    )
    op.execute(
        "CREATE TABLE live_trial_sessions (\n\tid UUID NOT NULL, \n\tmode VARCHAR(20) NOT NULL, \n\tstate VARCHAR(20) NOT NULL, \n\trevision BIGINT DEFAULT '0' NOT NULL, \n\talgorithm_version_id UUID NOT NULL, \n\tdefinition JSONB NOT NULL, \n\tdefinition_hash VARCHAR(64) NOT NULL, \n\tcurrent_stream_id UUID, \n\tpaper_policy_id UUID, \n\tstarting_capital NUMERIC(28, 10), \n\tcursor BIGINT DEFAULT '0' NOT NULL, \n\tcheckpoint JSONB NOT NULL, \n\tcheckpoint_version VARCHAR(80) NOT NULL, \n\tcheckpoint_hash VARCHAR(64) NOT NULL, \n\treason TEXT, \n\tstarted_at TIMESTAMP WITH TIME ZONE, \n\tended_at TIMESTAMP WITH TIME ZONE, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tCONSTRAINT ck_live_session_mode CHECK (mode IN ('SHADOW', 'PAPER')), \n\tCONSTRAINT ck_live_session_paper_policy CHECK (mode != 'PAPER' OR paper_policy_id IS NOT NULL), \n\tCONSTRAINT ck_live_session_state CHECK (state IN ('CREATED', 'STARTING', 'WARMING', 'RUNNING', 'PAUSED', 'STOPPING', 'STOPPED', 'FAILED')), \n\tCONSTRAINT ck_live_session_counters CHECK (revision >= 0 AND cursor >= 0), \n\tFOREIGN KEY(algorithm_version_id) REFERENCES algorithm_versions (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(current_stream_id) REFERENCES live_streams (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(paper_policy_id) REFERENCES live_policies (id) ON DELETE RESTRICT\n)"
    )
    op.execute(
        "CREATE INDEX ix_live_session_state_created ON live_trial_sessions (state, created_at)"
    )
    op.execute(
        "CREATE TABLE live_session_streams (\n\tsession_id UUID NOT NULL, \n\tstream_id UUID NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (session_id, stream_id), \n\tFOREIGN KEY(session_id) REFERENCES live_trial_sessions (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(stream_id) REFERENCES live_streams (id) ON DELETE RESTRICT\n)"
    )
    op.execute(
        "CREATE TABLE live_trial_commands (\n\tid UUID NOT NULL, \n\tsession_id UUID NOT NULL, \n\tcommand VARCHAR(40) NOT NULL, \n\tidempotency_key VARCHAR(250) NOT NULL, \n\trequest_hash VARCHAR(64) NOT NULL, \n\trequest_body JSONB NOT NULL, \n\texpected_revision BIGINT NOT NULL, \n\tprincipal VARCHAR(250) NOT NULL, \n\tstatus VARCHAR(20) NOT NULL, \n\tresult JSONB, \n\taccepted_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tapplied_at TIMESTAMP WITH TIME ZONE, \n\tbarrier_sequence BIGINT, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tCONSTRAINT uq_live_command_principal_key UNIQUE (principal, idempotency_key), \n\tCONSTRAINT uq_live_command_session_id UNIQUE (session_id, id), \n\tCONSTRAINT ck_live_command_status CHECK (status IN ('PENDING', 'APPLIED', 'REJECTED')), \n\tCONSTRAINT ck_live_command_revision CHECK (expected_revision >= 0), \n\tFOREIGN KEY(session_id) REFERENCES live_trial_sessions (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(barrier_sequence) REFERENCES live_input_events (sequence) ON DELETE RESTRICT\n)"
    )
    op.execute(
        "CREATE INDEX ix_live_command_status_accepted ON live_trial_commands (status, accepted_at)"
    )
    op.execute(
        "CREATE TABLE live_decisions (\n\tid UUID NOT NULL, \n\tsession_id UUID NOT NULL, \n\tstream_id UUID NOT NULL, \n\tsource_sequence BIGINT NOT NULL, \n\tordinal INTEGER NOT NULL, \n\tdecision_type VARCHAR(80) NOT NULL, \n\treason_codes JSONB NOT NULL, \n\tinput_references JSONB NOT NULL, \n\tfeature_references JSONB NOT NULL, \n\toutputs JSONB NOT NULL, \n\tcode_digest VARCHAR(64) NOT NULL, \n\tpolicy_digest VARCHAR(64), \n\torigin VARCHAR(20) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tCONSTRAINT fk_live_decision_input FOREIGN KEY(stream_id, source_sequence) REFERENCES live_input_events (stream_id, sequence) ON DELETE RESTRICT, \n\tCONSTRAINT fk_live_decision_session_stream FOREIGN KEY(session_id, stream_id) REFERENCES live_session_streams (session_id, stream_id) ON DELETE RESTRICT, \n\tCONSTRAINT uq_live_decision_source_ordinal UNIQUE (session_id, source_sequence, ordinal), \n\tCONSTRAINT ck_live_decision_origin_ordinal CHECK (ordinal >= 0 AND origin = 'FORWARD'), \n\tCONSTRAINT uq_live_decision_session_id UNIQUE (session_id, id)\n)"
    )
    op.execute(
        "CREATE TABLE live_quality_intervals (\n\tid UUID NOT NULL, \n\tstream_id UUID NOT NULL, \n\tsession_id UUID, \n\tinstrument_key VARCHAR(250), \n\tstart_sequence BIGINT NOT NULL, \n\tend_sequence BIGINT, \n\tstarted_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tended_at TIMESTAMP WITH TIME ZONE, \n\tcause VARCHAR(100) NOT NULL, \n\tcontinuity_impact TEXT NOT NULL, \n\tresolution JSONB, \n\tacknowledgement JSONB, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tCONSTRAINT fk_live_quality_session_stream FOREIGN KEY(session_id, stream_id) REFERENCES live_session_streams (session_id, stream_id) ON DELETE RESTRICT, \n\tCONSTRAINT fk_live_quality_start FOREIGN KEY(stream_id, start_sequence) REFERENCES live_input_events (stream_id, sequence) ON DELETE RESTRICT, \n\tCONSTRAINT fk_live_quality_end FOREIGN KEY(stream_id, end_sequence) REFERENCES live_input_events (stream_id, sequence) ON DELETE RESTRICT, \n\tCONSTRAINT ck_live_quality_sequence_order CHECK (end_sequence IS NULL OR end_sequence >= start_sequence), \n\tCONSTRAINT ck_live_quality_time_order CHECK (ended_at IS NULL OR ended_at >= started_at), \n\tFOREIGN KEY(stream_id) REFERENCES live_streams (id) ON DELETE RESTRICT\n)"
    )
    op.execute(
        "CREATE TABLE live_trial_events (\n\tid UUID NOT NULL, \n\tsession_id UUID NOT NULL, \n\tsequence BIGINT NOT NULL, \n\tevent_type VARCHAR(80) NOT NULL, \n\tpayload JSONB NOT NULL, \n\tversion VARCHAR(80) NOT NULL, \n\tdecision_id UUID, \n\tcommand_id UUID, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tCONSTRAINT uq_live_trial_event_sequence UNIQUE (session_id, sequence), \n\tCONSTRAINT fk_live_trial_event_decision FOREIGN KEY(session_id, decision_id) REFERENCES live_decisions (session_id, id) ON DELETE RESTRICT, \n\tCONSTRAINT fk_live_trial_event_command FOREIGN KEY(session_id, command_id) REFERENCES live_trial_commands (session_id, id) ON DELETE RESTRICT, \n\tCONSTRAINT ck_live_trial_event_sequence CHECK (sequence > 0), \n\tFOREIGN KEY(session_id) REFERENCES live_trial_sessions (id) ON DELETE RESTRICT\n)"
    )
    op.execute(
        "INSERT INTO live_runtime_control (id, fence, revision, status) VALUES ('primary', 0, 0, 'DISABLED')"
    )
    op.execute("""
        CREATE FUNCTION live_reject_evidence_change() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'Live trial evidence is immutable' USING ERRCODE = '23514';
        END;
        $$ LANGUAGE plpgsql
    """)
    for table in (
        "live_instrument_snapshots",
        "live_policies",
        "live_policy_instruments",
        "live_input_events",
        "live_session_streams",
        "live_decisions",
        "live_trial_events",
    ):
        op.execute(
            f"CREATE TRIGGER protect_{table} BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION live_reject_evidence_change()"
        )
    op.execute("""
        CREATE FUNCTION live_guard_manifest_member() RETURNS trigger AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM live_policies
                WHERE id = NEW.policy_id AND kind = 'INSTRUMENT_MANIFEST'
                  AND jsonb_typeof(body->'instrument_snapshot_ids') = 'array'
                  AND (body->'instrument_snapshot_ids') ? CAST(NEW.instrument_snapshot_id AS text)
            ) THEN
                RAISE EXCEPTION 'Instrument is outside its immutable manifest' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""CREATE TRIGGER guard_live_manifest_member BEFORE INSERT ON live_policy_instruments
        FOR EACH ROW EXECUTE FUNCTION live_guard_manifest_member()""")
    op.execute("""
        CREATE FUNCTION live_guard_new_session() RETURNS trigger AS $$
        DECLARE
            policy_kind text;
            policy_snapshot jsonb;
            manifest_id uuid;
            manifest_members jsonb;
            instrument_snapshot jsonb;
        BEGIN
            IF NEW.state <> 'CREATED' OR NEW.current_stream_id IS NOT NULL OR
               NEW.cursor <> 0 OR NEW.revision <> 0 THEN
                RAISE EXCEPTION 'A new trial must be unbound and CREATED' USING ERRCODE = '23514';
            END IF;
            IF (NEW.mode = 'PAPER' AND (NEW.starting_capital IS NULL OR
                NEW.starting_capital <= 0 OR NEW.starting_capital = CAST('NaN' AS NUMERIC))) OR
               (NEW.mode = 'SHADOW' AND (NEW.starting_capital IS NOT NULL OR
                NEW.paper_policy_id IS NOT NULL)) THEN
                RAISE EXCEPTION 'Capital and policy must match the trial mode' USING ERRCODE = '23514';
            END IF;
            FOREACH policy_kind IN ARRAY ARRAY['FEATURE', 'INSTRUMENT_MANIFEST', 'CALENDAR', 'PAPER']
            LOOP
                IF policy_kind = 'PAPER' AND NEW.mode = 'SHADOW' THEN
                    CONTINUE;
                END IF;
                policy_snapshot := NEW.definition->'policies'->policy_kind;
                IF NOT EXISTS (
                    SELECT 1 FROM live_policies
                    WHERE CAST(id AS text) = policy_snapshot->>'id' AND kind = policy_kind
                      AND body_hash = policy_snapshot->>'hash' AND body = policy_snapshot->'body'
                      AND version = policy_snapshot->>'version'
                      AND to_jsonb(fixture_only) = policy_snapshot->'fixture_only'
                      AND (policy_kind <> 'PAPER' OR id = NEW.paper_policy_id)
                ) THEN
                    RAISE EXCEPTION 'Trial policy snapshot is missing or invalid' USING ERRCODE = '23514';
                END IF;
            END LOOP;
            manifest_id := CAST(NEW.definition->'policies'->'INSTRUMENT_MANIFEST'->>'id' AS uuid);
            SELECT jsonb_agg(CAST(instrument_snapshot_id AS text) ORDER BY instrument_snapshot_id)
            INTO manifest_members FROM live_policy_instruments WHERE policy_id = manifest_id;
            IF manifest_members IS NULL OR manifest_members IS DISTINCT FROM
                NEW.definition->'policies'->'INSTRUMENT_MANIFEST'->'body'->'instrument_snapshot_ids' THEN
                RAISE EXCEPTION 'Trial manifest is incomplete' USING ERRCODE = '23514';
            END IF;
            SELECT jsonb_agg(
                jsonb_build_object('id', snapshot.id, 'provider_key', snapshot.provider_key,
                                   'hash', snapshot.content_hash)
                ORDER BY snapshot.id
            )
            INTO instrument_snapshot
            FROM live_policy_instruments AS member
            JOIN live_instrument_snapshots AS snapshot ON snapshot.id = member.instrument_snapshot_id
            WHERE member.policy_id = manifest_id;
            IF instrument_snapshot IS DISTINCT FROM NEW.definition->'instruments' THEN
                RAISE EXCEPTION 'Trial instrument references do not match the manifest' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""CREATE TRIGGER guard_live_new_session BEFORE INSERT ON live_trial_sessions
        FOR EACH ROW EXECUTE FUNCTION live_guard_new_session()""")
    op.execute("""
        CREATE FUNCTION live_guard_command() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF OLD.status <> 'PENDING' OR NEW.status NOT IN ('APPLIED', 'REJECTED') OR
                   ROW(NEW.id, NEW.session_id, NEW.command, NEW.principal, NEW.idempotency_key,
                       NEW.request_hash, NEW.request_body, NEW.expected_revision, NEW.accepted_at,
                       NEW.created_at)
                   IS DISTINCT FROM
                   ROW(OLD.id, OLD.session_id, OLD.command, OLD.principal, OLD.idempotency_key,
                       OLD.request_hash, OLD.request_body, OLD.expected_revision, OLD.accepted_at,
                       OLD.created_at) THEN
                    RAISE EXCEPTION 'Live command request or outcome is immutable' USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.status <> 'PENDING' THEN
                RAISE EXCEPTION 'Live command must start pending' USING ERRCODE = '23514';
            END IF;
            IF NEW.command NOT IN ('START', 'PAUSE', 'RESUME', 'STOP') OR
               (NEW.status = 'PENDING' AND
                (NEW.barrier_sequence IS NOT NULL OR NEW.applied_at IS NOT NULL OR
                 COALESCE(jsonb_typeof(NEW.result), 'null') <> 'null')) OR
               (NEW.status <> 'PENDING' AND
                (NEW.applied_at IS NULL OR jsonb_typeof(NEW.result) IS DISTINCT FROM 'object'
                 OR NOT EXISTS (
                    SELECT 1 FROM live_input_events AS barrier
                    WHERE barrier.sequence = NEW.barrier_sequence
                      AND barrier.kind = 'COMMAND_BARRIER' AND barrier.origin = 'OPERATOR'
                      AND barrier.payload->>'command_id' = CAST(NEW.id AS text)
                 ))) THEN
                RAISE EXCEPTION 'Live command has invalid barrier or result' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""CREATE TRIGGER guard_live_command BEFORE INSERT OR UPDATE ON live_trial_commands
        FOR EACH ROW EXECUTE FUNCTION live_guard_command()""")
    op.execute("""CREATE TRIGGER no_delete_live_trial_command BEFORE DELETE ON live_trial_commands
        FOR EACH ROW EXECUTE FUNCTION live_reject_evidence_change()""")
    op.execute("""
        CREATE FUNCTION live_guard_session() RETURNS trigger AS $$
        BEGIN
            IF ROW(NEW.mode, NEW.algorithm_version_id, NEW.definition, NEW.definition_hash,
                   NEW.paper_policy_id, NEW.starting_capital, NEW.created_at)
               IS DISTINCT FROM
               ROW(OLD.mode, OLD.algorithm_version_id, OLD.definition, OLD.definition_hash,
                   OLD.paper_policy_id, OLD.starting_capital, OLD.created_at) THEN
                RAISE EXCEPTION 'Live session definition is immutable' USING ERRCODE = '23514';
            END IF;
            IF NEW.state IS DISTINCT FROM OLD.state AND NOT (
                (OLD.state = 'CREATED' AND NEW.state = 'STARTING') OR
                (OLD.state = 'STARTING' AND NEW.state IN ('WARMING', 'PAUSED', 'STOPPING', 'FAILED')) OR
                (OLD.state = 'WARMING' AND NEW.state IN ('RUNNING', 'PAUSED', 'STOPPING', 'FAILED')) OR
                (OLD.state = 'RUNNING' AND NEW.state IN ('PAUSED', 'STOPPING', 'FAILED')) OR
                (OLD.state = 'PAUSED' AND NEW.state IN ('WARMING', 'STOPPING')) OR
                (OLD.state = 'STOPPING' AND NEW.state = 'STOPPED')
            ) THEN
                RAISE EXCEPTION 'Invalid live session transition' USING ERRCODE = '23514';
            END IF;
            IF NEW.cursor < OLD.cursor OR NEW.revision < OLD.revision THEN
                RAISE EXCEPTION 'Live trial cursor and revision cannot move backwards' USING ERRCODE = '23514';
            END IF;
            IF NEW.state IS DISTINCT FROM OLD.state OR NEW.current_stream_id IS DISTINCT FROM OLD.current_stream_id
                OR ROW(NEW.cursor, NEW.checkpoint, NEW.checkpoint_version, NEW.checkpoint_hash)
                   IS DISTINCT FROM ROW(OLD.cursor, OLD.checkpoint, OLD.checkpoint_version, OLD.checkpoint_hash)
            THEN
                IF NEW.revision <> OLD.revision + 1 THEN
                    RAISE EXCEPTION 'Live trial update requires a new revision' USING ERRCODE = '23514';
                END IF;
            END IF;
            IF NEW.cursor <> OLD.cursor AND NOT EXISTS (
                SELECT 1 FROM live_input_events
                WHERE sequence = NEW.cursor AND stream_id = NEW.current_stream_id
            ) THEN
                RAISE EXCEPTION 'Trial cursor must reference its stream' USING ERRCODE = '23514';
            END IF;
            IF NEW.current_stream_id IS DISTINCT FROM OLD.current_stream_id
                OR (OLD.state = 'PAUSED' AND NEW.state = 'WARMING')
                OR (OLD.state = 'CREATED' AND NEW.state = 'STARTING')
            THEN
                IF NOT EXISTS (
                    SELECT 1 FROM live_trial_commands AS command
                    JOIN live_trial_events AS event ON event.session_id = command.session_id
                        AND event.command_id = command.id AND event.event_type = 'COMMAND_APPLIED'
                    JOIN live_input_events AS barrier ON barrier.sequence = command.barrier_sequence
                    JOIN live_session_streams AS binding ON binding.session_id = NEW.id
                        AND binding.stream_id = barrier.stream_id
                    WHERE command.session_id = NEW.id AND command.status = 'APPLIED'
                      AND command.expected_revision = OLD.revision
                      AND barrier.stream_id = NEW.current_stream_id AND barrier.sequence = NEW.cursor
                      AND barrier.kind = 'COMMAND_BARRIER' AND barrier.origin = 'OPERATOR'
                      AND barrier.payload->>'command_id' = CAST(command.id AS text)
                      AND ((OLD.state = 'CREATED' AND NEW.state = 'STARTING' AND command.command = 'START')
                           OR (OLD.state = 'PAUSED' AND NEW.state = 'WARMING' AND command.command = 'RESUME'))
                ) THEN
                    RAISE EXCEPTION 'Trial stream requires an applied START or RESUME' USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""CREATE TRIGGER protect_live_trial_session BEFORE UPDATE ON live_trial_sessions
        FOR EACH ROW EXECUTE FUNCTION live_guard_session()""")
    op.execute("""CREATE TRIGGER no_delete_live_trial_session BEFORE DELETE ON live_trial_sessions
        FOR EACH ROW EXECUTE FUNCTION live_reject_evidence_change()""")


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM live_trial_sessions LIMIT 1)
               OR EXISTS (SELECT 1 FROM live_input_events LIMIT 1)
               OR EXISTS (SELECT 1 FROM live_streams LIMIT 1)
               OR EXISTS (SELECT 1 FROM live_policies LIMIT 1)
               OR EXISTS (SELECT 1 FROM live_instrument_snapshots LIMIT 1) THEN
                RAISE EXCEPTION 'Cannot downgrade while live evidence exists';
            END IF;
        END $$
    """)
    op.execute("DROP FUNCTION live_guard_session() CASCADE")
    op.execute("DROP FUNCTION live_guard_new_session() CASCADE")
    op.execute("DROP FUNCTION live_guard_manifest_member() CASCADE")
    op.execute("DROP FUNCTION live_guard_command() CASCADE")
    op.execute("DROP FUNCTION live_reject_evidence_change() CASCADE")
    op.execute("DROP TABLE live_trial_events")
    op.execute("DROP TABLE live_quality_intervals")
    op.execute("DROP TABLE live_decisions")
    op.execute("DROP TABLE live_trial_commands")
    op.execute("DROP TABLE live_session_streams")
    op.execute("DROP TABLE live_trial_sessions")
    op.execute("DROP TABLE live_policy_instruments")
    op.execute("DROP TABLE live_input_events")
    op.execute("DROP TABLE live_streams")
    op.execute("DROP TABLE live_runtime_control")
    op.execute("DROP TABLE live_policies")
    op.execute("DROP TABLE live_instrument_snapshots")
