from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

from app.contracts.reducer import calculate_output_hash
from app.services.owner_read_models import (
    ARTIFACT_VERSIONS,
    OwnerReadModelSource,
    build_owner_artifact_contents,
)
from app.storage.owner_read_model_schema import (
    OWNER_READ_MODEL_DOWN_SQL,
    OWNER_READ_MODEL_NAME,
    OWNER_READ_MODEL_REVISION,
    OWNER_READ_MODEL_UP_SQL,
)


def _source() -> OwnerReadModelSource:
    return OwnerReadModelSource(
        events=(
            {
                "event_id": UUID("00000000-0000-0000-0000-000000000001"),
                "stream_id": "legacy:USDJPY",
                "stream_sequence": 1,
                "event_type": "SIGNAL_THROTTLE",
                "source_authority": "LEGACY_OBSERVATIONAL",
                "source_commit_sha": None,
                "occurred_at_utc": datetime(2026, 8, 22, 8, 0, tzinfo=UTC),
                "received_at_utc": datetime(2026, 8, 22, 8, 0, 1, tzinfo=UTC),
                "payload_hash": "a" * 64,
                "payload": {"symbol": "USDJPY", "direction": "BUY"},
            },
            {
                "event_id": UUID("00000000-0000-0000-0000-000000000003"),
                "stream_id": "legacy:USDJPY",
                "stream_sequence": 3,
                "event_type": "SIGNAL_THROTTLE",
                "source_authority": "LEGACY_OBSERVATIONAL",
                "source_commit_sha": None,
                "occurred_at_utc": datetime(2026, 8, 22, 8, 1, tzinfo=UTC),
                "received_at_utc": datetime(2026, 8, 22, 8, 1, 1, tzinfo=UTC),
                "payload_hash": "b" * 64,
                "payload": {"symbol": "USDJPY", "direction": "SELL"},
            },
        ),
        cursors=(
            {
                "consumer_name": "owner-test",
                "stream_id": "legacy:USDJPY",
                "committed_sequence": 1,
                "committed_event_id": UUID("00000000-0000-0000-0000-000000000001"),
                "committed_payload_hash": "a" * 64,
            },
        ),
        jobs=(
            {
                "reducer_job_id": UUID("10000000-0000-0000-0000-000000000001"),
                "event_id": UUID("00000000-0000-0000-0000-000000000003"),
                "status": "PENDING",
                "created_at": datetime(2026, 8, 22, 8, 0, 30, tzinfo=UTC),
                "updated_at": datetime(2026, 8, 22, 8, 0, 30, tzinfo=UTC),
                "last_error_code": None,
            },
        ),
        quarantines=(),
        rejected_generations=0,
        latest_containment_verification=datetime(2026, 8, 22, 7, 59, tzinfo=UTC),
    )


def test_owner_artifacts_are_deterministic_and_share_one_watermark() -> None:
    source = _source()
    first = build_owner_artifact_contents(source)
    second = build_owner_artifact_contents(source)

    assert set(first) == set(ARTIFACT_VERSIONS)
    assert calculate_output_hash(first) == calculate_output_hash(second)
    assert {
        artifact.get("source_watermark")
        for artifact in first.values()
        if "source_watermark" in artifact
    } == {source.source_watermark_hash}


def test_pair_pressure_never_promotes_payload_direction_to_trade_signal() -> None:
    pairs = build_owner_artifact_contents(_source())["observer_pair_pressure_summary"][
        "pairs"
    ]

    assert pairs == [
        {
            "symbol": "USDJPY",
            "last_pressure_direction": "UNKNOWN",
            "direction_semantics": "NOT_A_TRADE_SIGNAL",
            "observational_pressure_tier": "OBSERVED_PRESSURE",
            "episode_event_count": 2,
            "last_observed_at_utc": "2026-08-22T08:01:00Z",
            "freshness": "MEASURED_AT_SOURCE_WATERMARK",
            "source_authority": "LEGACY_OBSERVATIONAL",
            "coverage_status": "RAW_COVERAGE_UNKNOWN",
            "valid_for_execution": False,
        }
    ]


def test_stream_and_incident_models_preserve_gap_and_backlog_degradation() -> None:
    artifacts = build_owner_artifact_contents(_source())
    stream = artifacts["observer_stream_health"]
    incidents = artifacts["observer_incident_summary"]

    assert stream["committed_cursor"] == 1
    assert stream["latest_ledger_sequence"] == 3
    assert stream["sequence_gap_count"] == 1
    assert stream["backlog_count"] == 1
    assert incidents["sev1"] == 1
    assert incidents["sev2"] == 1


def test_multi_stream_health_is_deterministic_and_cannot_hide_degradation() -> None:
    base = _source()
    healthy_events = (
        {
            "event_id": UUID("00000000-0000-0000-0000-000000000101"),
            "stream_id": "legacy:EURUSD",
            "stream_sequence": 100,
            "event_type": "SIGNAL_THROTTLE",
            "source_authority": "LEGACY_OBSERVATIONAL",
            "source_commit_sha": None,
            "occurred_at_utc": datetime(2026, 8, 22, 7, 58, tzinfo=UTC),
            "received_at_utc": datetime(2026, 8, 22, 7, 58, 1, tzinfo=UTC),
            "payload_hash": "c" * 64,
            "payload": {"symbol": "EURUSD"},
        },
        {
            "event_id": UUID("00000000-0000-0000-0000-000000000102"),
            "stream_id": "legacy:EURUSD",
            "stream_sequence": 101,
            "event_type": "SIGNAL_THROTTLE",
            "source_authority": "LEGACY_OBSERVATIONAL",
            "source_commit_sha": None,
            "occurred_at_utc": datetime(2026, 8, 22, 7, 59, tzinfo=UTC),
            "received_at_utc": datetime(2026, 8, 22, 7, 59, 1, tzinfo=UTC),
            "payload_hash": "d" * 64,
            "payload": {"symbol": "EURUSD"},
        },
    )
    healthy_cursor = {
        "consumer_name": "owner-test",
        "stream_id": "legacy:EURUSD",
        "committed_sequence": 101,
        "committed_event_id": healthy_events[1]["event_id"],
        "committed_payload_hash": "d" * 64,
    }
    source = replace(
        base,
        events=(healthy_events[1], *base.events, healthy_events[0]),
        cursors=(healthy_cursor, *base.cursors),
    )
    reordered = replace(
        source,
        events=tuple(reversed(source.events)),
        cursors=tuple(reversed(source.cursors)),
        jobs=tuple(reversed(source.jobs)),
    )

    first = build_owner_artifact_contents(source)
    second = build_owner_artifact_contents(reordered)
    assert calculate_output_hash(first) == calculate_output_hash(second)

    health = first["observer_stream_health"]
    streams = {stream["stream_id"]: stream for stream in health["streams"]}
    assert list(streams) == ["legacy:EURUSD", "legacy:USDJPY"]
    assert streams["legacy:EURUSD"]["status"] == "PASS"
    assert streams["legacy:EURUSD"]["cursor"] == 101
    assert streams["legacy:EURUSD"]["ledger_watermark"] == 101
    assert streams["legacy:USDJPY"]["status"] == "DEGRADED"
    assert streams["legacy:USDJPY"]["cursor"] == 1
    assert streams["legacy:USDJPY"]["ledger_watermark"] == 3
    assert streams["legacy:USDJPY"]["sequence_gaps"] == [
        {"missing_from": 2, "missing_to": 2, "missing_count": 1}
    ]
    assert streams["legacy:USDJPY"]["backlog_count"] == 1

    assert health["status"] == "DEGRADED"
    assert health["aggregate"] == {
        "status": "DEGRADED",
        "stream_count": 2,
        "healthy_stream_count": 1,
        "degraded_stream_count": 1,
        "unknown_stream_count": 0,
        "degraded_stream_ids": ["legacy:USDJPY"],
        "unknown_stream_ids": [],
        "all_streams_healthy": False,
        "backlog_count": 1,
        "sequence_gap_count": 1,
        "max_cursor_lag": 2,
    }
    assert health["committed_cursor"] is None
    assert health["latest_ledger_sequence"] is None
    assert health["scalar_sequence_scope"] == "NOT_COMPARABLE_ACROSS_STREAMS"
    assert health["authority"] == "OBSERVATIONAL_ONLY"
    assert health["valid_for_execution"] is False
    assert health["execution_command_allowed"] is False
    assert all(
        stream["authority"] == "OBSERVATIONAL_ONLY"
        and stream["valid_for_execution"] is False
        and stream["execution_command_allowed"] is False
        for stream in health["streams"]
    )


def test_containment_is_unknown_without_runtime_verification() -> None:
    safety = build_owner_artifact_contents(_source())["observer_safety_summary"]

    assert safety["status"] == "UNKNOWN"
    assert safety["phase2_surface_count"] is None
    assert safety["execution_surface_count"] is None
    assert safety["forbidden_artifact_count"] is None
    assert safety["last_successful_containment_verification"] is None


def test_source_watermark_covers_job_and_quarantine_state() -> None:
    source = _source()
    second_job = dict(
        source.jobs[0],
        reducer_job_id=UUID("10000000-0000-0000-0000-000000000002"),
        event_id=UUID("00000000-0000-0000-0000-000000000001"),
        created_at=datetime(2026, 8, 22, 8, 0, 15, tzinfo=UTC),
        updated_at=datetime(2026, 8, 22, 8, 0, 15, tzinfo=UTC),
    )
    quarantines = (
        {
            "quarantine_id": UUID("30000000-0000-0000-0000-000000000001"),
            "event_id": UUID("00000000-0000-0000-0000-000000000001"),
            "conflict_type": "PAYLOAD_HASH_CONFLICT",
            "reason_code": "PAYLOAD_HASH_CONFLICT",
            "detected_at": datetime(2026, 8, 22, 8, 0, 20, tzinfo=UTC),
            "resolved_at": None,
        },
        {
            "quarantine_id": UUID("30000000-0000-0000-0000-000000000002"),
            "event_id": UUID("00000000-0000-0000-0000-000000000003"),
            "conflict_type": "SEQUENCE_CONFLICT",
            "reason_code": "SEQUENCE_CONFLICT",
            "detected_at": datetime(2026, 8, 22, 8, 0, 10, tzinfo=UTC),
            "resolved_at": None,
        },
    )
    ordered = replace(
        source,
        jobs=(*source.jobs, second_job),
        quarantines=quarantines,
    )
    reordered = replace(
        ordered,
        jobs=tuple(reversed(ordered.jobs)),
        quarantines=tuple(reversed(ordered.quarantines)),
    )

    assert reordered.source_watermark_hash == ordered.source_watermark_hash

    changed_job = dict(ordered.jobs[0], status="DONE")
    changed = replace(ordered, jobs=(changed_job, *ordered.jobs[1:]))
    assert changed.source_watermark_hash != ordered.source_watermark_hash

    changed_quarantine = dict(
        ordered.quarantines[0],
        resolved_at=datetime(2026, 8, 22, 8, 2, tzinfo=UTC),
    )
    changed = replace(
        ordered,
        quarantines=(changed_quarantine, *ordered.quarantines[1:]),
    )
    assert changed.source_watermark_hash != ordered.source_watermark_hash


def test_owner_generation_schema_enforces_atomic_active_generation() -> None:
    assert OWNER_READ_MODEL_REVISION in OWNER_READ_MODEL_UP_SQL
    assert OWNER_READ_MODEL_NAME in OWNER_READ_MODEL_UP_SQL
    assert "WHERE status = 'ACTIVE'" in OWNER_READ_MODEL_UP_SQL
    assert "read_model_artifacts" in OWNER_READ_MODEL_UP_SQL
    assert "observer_incidents" in OWNER_READ_MODEL_UP_SQL
    assert "DROP TABLE IF EXISTS observer_plane.read_model_artifacts" in (
        OWNER_READ_MODEL_DOWN_SQL
    )
