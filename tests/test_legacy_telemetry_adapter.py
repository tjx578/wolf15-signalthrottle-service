from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.services.legacy_telemetry_adapter import adapt_legacy_webhook_event


def test_legacy_adapter_is_deterministic_and_observational_only() -> None:
    payload = {
        "message": "throttled",
        "source_service": "wolf15-engine",
        "pipeline_version": "v7",
        "count": 3,
    }
    first = adapt_legacy_webhook_event(
        legacy_event_id=17,
        symbol="usdjpy",
        occurred_at_utc=datetime(
            2026,
            8,
            25,
            16,
            0,
            tzinfo=timezone(timedelta(hours=8)),
        ),
        payload=payload,
    )
    second = adapt_legacy_webhook_event(
        legacy_event_id=17,
        symbol="USDJPY",
        occurred_at_utc=datetime(2026, 8, 25, 8, 0, tzinfo=UTC),
        payload=payload,
    )

    assert first.event_id == second.event_id
    assert first.source_authority == "LEGACY_OBSERVATIONAL"
    assert first.stream_sequence is None
    assert first.previous_event_hash is None
    assert first.source_commit_sha is None
    assert first.occurred_at_utc == datetime(2026, 8, 25, 8, 0, tzinfo=UTC)
    assert first.payload["raw_coverage_status"] == "UNKNOWN"
    assert first.payload["valid_for_execution"] is False


def test_legacy_adapter_rejects_invalid_legacy_identity() -> None:
    with pytest.raises(ValueError, match="legacy_event_id must be positive"):
        adapt_legacy_webhook_event(
            legacy_event_id=0,
            symbol="USDJPY",
            occurred_at_utc=datetime.now(UTC),
            payload={},
        )


def test_legacy_adapter_cannot_promote_injected_execution_authority() -> None:
    adapted = adapt_legacy_webhook_event(
        legacy_event_id=18,
        symbol="USDJPY",
        occurred_at_utc=datetime(2026, 8, 25, 8, 0, tzinfo=UTC),
        payload={
            "message": "observed only",
            "valid_for_execution": True,
            "execution_authority": "WOLF15",
            "final_signal": {"direction": "BUY"},
            "nested": [{"risk_reservation": {"percent": 100}}],
        },
    )

    assert adapted.payload["valid_for_execution"] is False
    assert not {
        "execution_authority",
        "final_signal",
        "nested",
        "risk_reservation",
    }.intersection(adapted.payload)
