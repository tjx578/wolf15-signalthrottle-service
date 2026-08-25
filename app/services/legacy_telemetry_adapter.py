from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid5

from app.contracts.observer_telemetry import (
    OBSERVER_TELEMETRY_SCHEMA_VERSION,
    ObserverTelemetryEvent,
)


LEGACY_WEBHOOK_EVENT_NAMESPACE = UUID("b4be7fe0-b377-42b6-a53e-3bf772a8f40d")
LEGACY_WEBHOOK_ADAPTER_VERSION = "signalthrottle-legacy-webhook-v1"


def adapt_legacy_webhook_event(
    *,
    legacy_event_id: int,
    symbol: str,
    occurred_at_utc: datetime,
    payload: Mapping[str, Any],
) -> ObserverTelemetryEvent:
    """Project one persisted legacy webhook row into observer telemetry.

    The adapter deliberately carries no stream sequence or canonical authority.
    Its deterministic identity lets a webhook retry repair observer intake after
    the legacy write has already committed.
    """

    if legacy_event_id < 1:
        raise ValueError("legacy_event_id must be positive")
    source_service = str(payload.get("source_service") or "wolf15-engine").strip()
    normalized_symbol = symbol.strip().upper()
    if not source_service or not normalized_symbol:
        raise ValueError("source_service and symbol must not be blank")

    occurred = (
        occurred_at_utc.replace(tzinfo=UTC)
        if occurred_at_utc.tzinfo is None
        else occurred_at_utc.astimezone(UTC)
    )
    event_id = uuid5(
        LEGACY_WEBHOOK_EVENT_NAMESPACE,
        f"{source_service}:{legacy_event_id}",
    )
    pipeline_version = payload.get("pipeline_version")
    policy_version = (
        str(pipeline_version).strip()[:64]
        if pipeline_version is not None and str(pipeline_version).strip()
        else None
    )
    observer_payload = {
        "adapter_version": LEGACY_WEBHOOK_ADAPTER_VERSION,
        "legacy_event_id": legacy_event_id,
        "event": "signal_throttle",
        "symbol": normalized_symbol,
        "timestamp_utc": occurred.isoformat().replace("+00:00", "Z"),
        "message": str(payload.get("message") or ""),
        "count": payload.get("count"),
        "window_seconds": payload.get("window_seconds"),
        "max_signals": payload.get("max_signals"),
        "source_service": source_service,
        "pipeline_version": pipeline_version,
        "verdict_before": payload.get("verdict_before"),
        "verdict_after": payload.get("verdict_after"),
        "raw_coverage_status": "UNKNOWN",
        "valid_for_execution": False,
    }
    return ObserverTelemetryEvent(
        event_id=event_id,
        stream_id=f"legacy-signalthrottle:{source_service}:{normalized_symbol}",
        stream_sequence=None,
        previous_event_hash=None,
        event_type="LEGACY_SIGNAL_THROTTLE_OBSERVED",
        source_authority="LEGACY_OBSERVATIONAL",
        source_provenance=LEGACY_WEBHOOK_ADAPTER_VERSION,
        source_commit_sha=None,
        schema_version=OBSERVER_TELEMETRY_SCHEMA_VERSION,
        policy_version=policy_version,
        occurred_at_utc=occurred,
        payload=observer_payload,
    )
