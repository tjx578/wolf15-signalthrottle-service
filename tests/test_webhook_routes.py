from __future__ import annotations

from uuid import UUID

from fastapi.testclient import TestClient

import app.api.routes_webhook as routes_webhook
import app.lifecycle as lifecycle
from app.contracts.observer_telemetry import (
    TelemetryIntakeResult,
    TelemetryIntakeStatus,
)
from app.main import create_app


async def _noop() -> None:
    return None


async def _idle_finalizer(stop_event) -> None:
    await stop_event.wait()


class FakeSignalRepository:
    duplicate = False

    async def insert_signal_event(self, **kwargs) -> dict:
        if self.__class__.duplicate:
            return {"id": 1, "duplicate": True}
        return {"id": 1, "duplicate": False}

    async def upsert_live_block_from_event(
        self, event, *, max_event_gap_seconds: int, chart_offset_hours: int
    ) -> dict:
        return {
            "id": 42,
            "action": "created",
            "pressure_status": "ACTIVE",
            "pressure_grade": "B+",
        }


class FakeTelemetryIntake:
    status = TelemetryIntakeStatus.ACCEPTED
    events = []

    async def ingest(self, event) -> TelemetryIntakeResult:
        self.__class__.events.append(event)
        return TelemetryIntakeResult(
            status=self.__class__.status,
            event_id=UUID(str(event.event_id)),
            payload_hash=event.calculate_payload_hash(),
        )


def _make_client(monkeypatch) -> TestClient:
    monkeypatch.setattr(lifecycle, "init_db", _noop)
    monkeypatch.setattr(lifecycle, "run_migrations", _noop)
    monkeypatch.setattr(lifecycle, "close_db", _noop)
    monkeypatch.setattr(lifecycle, "finalizer_loop", _idle_finalizer)
    monkeypatch.setattr(routes_webhook, "SignalRepository", FakeSignalRepository)
    monkeypatch.setattr(routes_webhook.settings, "observer_pipeline_enabled", False)
    monkeypatch.setattr(
        routes_webhook,
        "get_telemetry_intake_service",
        lambda: FakeTelemetryIntake(),
    )

    app = create_app()
    return TestClient(app)


def test_webhook_log_accepts_and_updates_live_block(monkeypatch) -> None:
    FakeSignalRepository.duplicate = False
    monkeypatch.setattr(routes_webhook.settings, "webhook_secret", "secret")
    client = _make_client(monkeypatch)

    response = client.post(
        "/webhook/log",
        headers={"X-Wolf15-Secret": "secret"},
        json={
            "event": "signal_throttle",
            "symbol": "USDJPY",
            "timestamp_utc": "2026-04-27T02:00:05Z",
            "message": "[SignalThrottle] USDJPY THROTTLED — 3 signals in last 300s (max 3)",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "accepted"
    assert payload["block_id"] == 42
    assert payload["block_action"] == "created"
    assert payload["pressure_status"] == "ACTIVE"


def test_webhook_log_is_fail_closed_when_secret_is_missing(monkeypatch) -> None:
    FakeSignalRepository.duplicate = True
    monkeypatch.setattr(routes_webhook.settings, "webhook_secret", None)
    client = _make_client(monkeypatch)

    response = client.post(
        "/webhook/log",
        json={
            "event": "signal_throttle",
            "symbol": "USDJPY",
            "timestamp_utc": "2026-04-27T02:00:05Z",
            "message": "[SignalThrottle] USDJPY THROTTLED — 3 signals in last 300s (max 3)",
        },
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "webhook authentication is not configured"


def test_webhook_log_duplicate_is_ignored_with_valid_secret(monkeypatch) -> None:
    FakeSignalRepository.duplicate = True
    monkeypatch.setattr(routes_webhook.settings, "webhook_secret", "secret")
    client = _make_client(monkeypatch)

    response = client.post(
        "/webhook/log",
        headers={"X-Wolf15-Secret": "secret"},
        json={
            "event": "signal_throttle",
            "symbol": "USDJPY",
            "timestamp_utc": "2026-04-27T02:00:05Z",
            "message": "[SignalThrottle] USDJPY THROTTLED — 3 signals in last 300s (max 3)",
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == "duplicate_ignored"


def test_enabled_observer_pipeline_ingests_legacy_event(monkeypatch) -> None:
    FakeSignalRepository.duplicate = False
    FakeTelemetryIntake.status = TelemetryIntakeStatus.ACCEPTED
    FakeTelemetryIntake.events = []
    monkeypatch.setattr(routes_webhook.settings, "webhook_secret", "secret")
    client = _make_client(monkeypatch)
    monkeypatch.setattr(routes_webhook.settings, "observer_pipeline_enabled", True)

    response = client.post(
        "/webhook/log",
        headers={"X-Wolf15-Secret": "secret"},
        json={
            "event": "signal_throttle",
            "symbol": "USDJPY",
            "timestamp_utc": "2026-04-27T02:00:05Z",
            "message": "[SignalThrottle] USDJPY THROTTLED",
        },
    )

    assert response.status_code == 200
    assert len(FakeTelemetryIntake.events) == 1
    assert FakeTelemetryIntake.events[0].source_authority == "LEGACY_OBSERVATIONAL"


def test_duplicate_webhook_repairs_observer_intake(monkeypatch) -> None:
    FakeSignalRepository.duplicate = True
    FakeTelemetryIntake.status = TelemetryIntakeStatus.IDEMPOTENT_DUPLICATE
    FakeTelemetryIntake.events = []
    monkeypatch.setattr(routes_webhook.settings, "webhook_secret", "secret")
    client = _make_client(monkeypatch)
    monkeypatch.setattr(routes_webhook.settings, "observer_pipeline_enabled", True)

    response = client.post(
        "/webhook/log",
        headers={"X-Wolf15-Secret": "secret"},
        json={
            "event": "signal_throttle",
            "symbol": "USDJPY",
            "timestamp_utc": "2026-04-27T02:00:05Z",
            "message": "[SignalThrottle] USDJPY THROTTLED",
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == "duplicate_ignored"
    assert len(FakeTelemetryIntake.events) == 1


def test_observer_intake_rejection_fails_closed(monkeypatch) -> None:
    FakeSignalRepository.duplicate = False
    FakeTelemetryIntake.status = TelemetryIntakeStatus.EVENT_ID_HASH_CONFLICT
    FakeTelemetryIntake.events = []
    monkeypatch.setattr(routes_webhook.settings, "webhook_secret", "secret")
    client = _make_client(monkeypatch)
    monkeypatch.setattr(routes_webhook.settings, "observer_pipeline_enabled", True)

    response = client.post(
        "/webhook/log",
        headers={"X-Wolf15-Secret": "secret"},
        json={
            "event": "signal_throttle",
            "symbol": "USDJPY",
            "timestamp_utc": "2026-04-27T02:00:05Z",
            "message": "[SignalThrottle] USDJPY THROTTLED",
        },
    )

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "reason_code": "OBSERVER_INTAKE_REJECTED",
        "intake_status": "EVENT_ID_HASH_CONFLICT",
    }
