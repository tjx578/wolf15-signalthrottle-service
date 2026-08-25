from __future__ import annotations

import asyncio
import inspect
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

import app.api.routes_dashboard as routes_dashboard
from app.api.routes_owner import get_owner_snapshot_service
from app.contracts.reducer import calculate_output_hash
from app.main import create_app
from app.services.owner_read_models import (
    ARTIFACT_VERSIONS,
    OwnerReadModelSource,
    build_owner_artifact_contents,
)
from app.services.owner_snapshot import (
    OwnerSnapshotInvariantFailure,
    OwnerSnapshotService,
)


GENERATION_ID = UUID("20000000-0000-0000-0000-000000000001")


def _empty_source() -> OwnerReadModelSource:
    return OwnerReadModelSource(
        events=(),
        cursors=(),
        jobs=(),
        quarantines=(),
        rejected_generations=0,
        latest_containment_verification=datetime(2026, 8, 22, 8, 0, tzinfo=UTC),
    )


def _multi_stream_source(*, unsafe_symbol: str = "USDJPY") -> OwnerReadModelSource:
    events = (
        {
            "event_id": UUID("00000000-0000-0000-0000-000000000001"),
            "stream_id": "stream:alpha",
            "stream_sequence": 1,
            "event_type": "SIGNAL_THROTTLE",
            "source_authority": "LEGACY_OBSERVATIONAL",
            "source_commit_sha": None,
            "occurred_at_utc": datetime(2026, 8, 22, 8, 0, tzinfo=UTC),
            "received_at_utc": datetime(2026, 8, 22, 8, 0, 1, tzinfo=UTC),
            "payload_hash": "a" * 64,
            "payload": {"symbol": "EURUSD"},
        },
        {
            "event_id": UUID("00000000-0000-0000-0000-000000000002"),
            "stream_id": "stream:alpha",
            "stream_sequence": 2,
            "event_type": "SIGNAL_THROTTLE",
            "source_authority": "LEGACY_OBSERVATIONAL",
            "source_commit_sha": None,
            "occurred_at_utc": datetime(2026, 8, 22, 8, 1, tzinfo=UTC),
            "received_at_utc": datetime(2026, 8, 22, 8, 1, 1, tzinfo=UTC),
            "payload_hash": "b" * 64,
            "payload": {"symbol": "EURUSD"},
        },
        {
            "event_id": UUID("00000000-0000-0000-0000-000000000003"),
            "stream_id": "stream:zulu",
            "stream_sequence": 1,
            "event_type": "SIGNAL_THROTTLE",
            "source_authority": "LEGACY_OBSERVATIONAL",
            "source_commit_sha": None,
            "occurred_at_utc": datetime(2026, 8, 22, 8, 2, tzinfo=UTC),
            "received_at_utc": datetime(2026, 8, 22, 8, 2, 1, tzinfo=UTC),
            "payload_hash": "c" * 64,
            "payload": {"symbol": unsafe_symbol},
        },
        {
            "event_id": UUID("00000000-0000-0000-0000-000000000004"),
            "stream_id": "stream:zulu",
            "stream_sequence": 3,
            "event_type": "SIGNAL_THROTTLE",
            "source_authority": "LEGACY_OBSERVATIONAL",
            "source_commit_sha": None,
            "occurred_at_utc": datetime(2026, 8, 22, 8, 3, tzinfo=UTC),
            "received_at_utc": datetime(2026, 8, 22, 8, 3, 1, tzinfo=UTC),
            "payload_hash": "d" * 64,
            "payload": {"symbol": unsafe_symbol},
        },
    )
    return OwnerReadModelSource(
        events=events,
        cursors=(
            {
                "consumer_name": "owner-test",
                "stream_id": "stream:alpha",
                "committed_sequence": 2,
                "committed_event_id": events[1]["event_id"],
                "committed_payload_hash": "b" * 64,
            },
            {
                "consumer_name": "owner-test",
                "stream_id": "stream:zulu",
                "committed_sequence": 1,
                "committed_event_id": events[2]["event_id"],
                "committed_payload_hash": "c" * 64,
            },
        ),
        jobs=(
            {
                "reducer_job_id": UUID("10000000-0000-0000-0000-000000000001"),
                "event_id": events[3]["event_id"],
                "status": "PENDING",
                "created_at": datetime(2026, 8, 22, 8, 2, 30, tzinfo=UTC),
                "updated_at": datetime(2026, 8, 22, 8, 2, 30, tzinfo=UTC),
                "last_error_code": None,
            },
        ),
        quarantines=(),
        rejected_generations=0,
        latest_containment_verification=datetime(2026, 8, 22, 8, 0, tzinfo=UTC),
    )


ActiveBundle = tuple[dict[str, Any], tuple[dict[str, Any], ...]]


def _active_bundle(source: OwnerReadModelSource | None = None) -> ActiveBundle:
    source = source or _empty_source()
    contents = build_owner_artifact_contents(source)
    artifact_rows = tuple(
        {
            "generation_id": GENERATION_ID,
            "artifact_name": name,
            "artifact_version": ARTIFACT_VERSIONS[name],
            "source_watermark_hash": source.source_watermark_hash,
            "content_hash": calculate_output_hash(contents[name]),
            "content": contents[name],
        }
        for name in sorted(contents)
    )
    manifest = {
        "read_model": "owner-system-v1",
        "source_watermark": source.source_watermark_hash,
        "reducer_versions": dict(sorted(ARTIFACT_VERSIONS.items())),
        "artifacts": {
            row["artifact_name"]: row["content_hash"] for row in artifact_rows
        },
    }
    generation = {
        "generation_id": GENERATION_ID,
        "source_watermark_hash": source.source_watermark_hash,
        "source_event_id": None,
        "source_end_sequence": None,
        "reducer_versions": ARTIFACT_VERSIONS,
        "output_hash": calculate_output_hash(manifest),
        "created_at": datetime(2026, 8, 22, 8, 0, tzinfo=UTC),
        "completed_at": datetime(2026, 8, 22, 8, 1, tzinfo=UTC),
        "validated_at": datetime(2026, 8, 22, 8, 1, tzinfo=UTC),
    }
    return generation, artifact_rows


def _rehash_bundle(bundle: ActiveBundle) -> ActiveBundle:
    generation, rows = deepcopy(bundle)
    for row in rows:
        row["content_hash"] = calculate_output_hash(row["content"])
    manifest = {
        "read_model": "owner-system-v1",
        "source_watermark": generation["source_watermark_hash"],
        "reducer_versions": dict(sorted(generation["reducer_versions"].items())),
        "artifacts": {row["artifact_name"]: row["content_hash"] for row in rows},
    }
    generation["output_hash"] = calculate_output_hash(manifest)
    return generation, rows


class _FakeGenerations:
    def __init__(self, bundle=None) -> None:
        self.bundle = bundle
        self.calls = 0

    async def get_active_bundle(self):
        self.calls += 1
        return self.bundle


def _service(bundle=None) -> OwnerSnapshotService:
    service = OwnerSnapshotService()
    setattr(service, "_generations", _FakeGenerations(bundle))
    return service


def test_owner_snapshot_contract_is_deterministic_and_keeps_unknowns_explicit() -> None:
    service = _service(_active_bundle())
    first = asyncio.run(service.build_snapshot())
    second = asyncio.run(service.build_snapshot())

    assert first.snapshot_id == second.snapshot_id
    assert first.snapshot_content_hash == second.snapshot_content_hash
    assert first.source.source_watermark == _active_bundle()[0]["source_watermark_hash"]
    assert first.canonical_feed.status == "HOLD_UPSTREAM_TYPED_EXPORT"
    assert first.canonical_feed.freshness == "UNKNOWN"
    assert first.broker_state.status == "NOT_MEASURED"
    assert first.observer.authority == "OBSERVATIONAL_ONLY"
    assert first.data_quality.status == "UNKNOWN"
    assert first.containment.status == "UNKNOWN"
    assert first.containment.execution_surface_count is None


def test_cockpit_bundle_uses_one_load_and_preserves_worst_stream_state() -> None:
    generations = _FakeGenerations(_active_bundle(_multi_stream_source()))
    service = OwnerSnapshotService()
    setattr(service, "_generations", generations)

    cockpit = asyncio.run(service.build_cockpit_bundle())

    assert generations.calls == 1
    assert cockpit.snapshot.read_models.generation_id == GENERATION_ID
    assert cockpit.stream_aggregate.status == "DEGRADED"
    assert cockpit.stream_aggregate.degraded_stream_ids == ("stream:zulu",)
    assert [stream.stream_id for stream in cockpit.streams] == [
        "stream:alpha",
        "stream:zulu",
    ]
    assert cockpit.streams[0].status == "PASS"
    assert cockpit.streams[1].committed_cursor == 1
    assert cockpit.streams[1].ledger_watermark == 3
    assert cockpit.streams[1].sequence_gap_count == 1
    assert cockpit.streams[1].backlog_count == 1
    assert cockpit.authority == "OBSERVATIONAL_ONLY"
    assert cockpit.valid_for_execution is False
    assert cockpit.execution_command_allowed is False


def test_cockpit_bundle_rejects_aggregate_that_hides_degraded_stream() -> None:
    generation, rows = deepcopy(_active_bundle(_multi_stream_source()))
    stream = next(
        row for row in rows if row["artifact_name"] == "observer_stream_health"
    )
    stream["content"]["aggregate"]["status"] = "PASS"
    stream["content"]["aggregate"]["degraded_stream_count"] = 0
    stream["content"]["aggregate"]["degraded_stream_ids"] = []
    stream["content"]["aggregate"]["all_streams_healthy"] = True
    service = _service(_rehash_bundle((generation, rows)))

    with pytest.raises(
        OwnerSnapshotInvariantFailure,
        match="worst state",
    ):
        asyncio.run(service.build_cockpit_bundle())


def test_cockpit_bundle_ignores_unknown_execution_fields_but_rejects_authority_flip() -> (
    None
):
    generation, rows = deepcopy(_active_bundle(_multi_stream_source()))
    stream = next(
        row for row in rows if row["artifact_name"] == "observer_stream_health"
    )
    pairs = next(
        row for row in rows if row["artifact_name"] == "observer_pair_pressure_summary"
    )
    stream["content"]["streams"][0]["ExecutionCommand"] = {"action": "BUY"}
    pairs["content"]["pairs"][0]["FinalSignal"] = {"side": "SELL"}
    cockpit = asyncio.run(
        _service(_rehash_bundle((generation, rows))).build_cockpit_bundle()
    )
    assert not hasattr(cockpit.streams[0], "ExecutionCommand")
    assert not hasattr(cockpit.pairs[0], "FinalSignal")

    generation, rows = deepcopy(_active_bundle(_multi_stream_source()))
    stream = next(
        row for row in rows if row["artifact_name"] == "observer_stream_health"
    )
    stream["content"]["valid_for_execution"] = True
    with pytest.raises(OwnerSnapshotInvariantFailure):
        asyncio.run(_service(_rehash_bundle((generation, rows))).build_cockpit_bundle())


def test_owner_cockpit_is_authenticated_escaped_and_fail_closed(monkeypatch) -> None:
    service = _service(
        _active_bundle(_multi_stream_source(unsafe_symbol="<script>alert(1)</script>"))
    )
    monkeypatch.setattr(routes_dashboard, "OwnerSnapshotService", lambda: service)
    client = TestClient(create_app())

    unauthorized = client.get("/owner/cockpit")
    response = client.get("/owner/cockpit", auth=("owner", "secret"))

    assert unauthorized.status_code == 401
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "OBSERVATIONAL_ONLY" in response.text
    assert "valid_for_execution=false" in response.text
    assert "DEGRADED" in response.text
    assert "NOT_A_TRADE_SIGNAL" in response.text
    assert "&lt;SCRIPT&gt;ALERT(1)&lt;/SCRIPT&gt;" in response.text
    assert "<SCRIPT>ALERT(1)</SCRIPT>" not in response.text
    assert "ExecutionCommand" not in response.text
    assert "FinalSignal" not in response.text
    assert "<form" not in response.text.lower()

    monkeypatch.setattr(
        routes_dashboard,
        "OwnerSnapshotService",
        lambda: _service(None),
    )
    missing = client.get("/owner/cockpit", auth=("owner", "secret"))
    assert missing.status_code == 503
    assert missing.json()["detail"]["reason_code"] == "OWNER_READ_MODEL_NOT_ACTIVE"


def test_owner_cockpit_empty_generation_is_unknown_and_get_only(monkeypatch) -> None:
    monkeypatch.setattr(
        routes_dashboard,
        "OwnerSnapshotService",
        lambda: _service(_active_bundle()),
    )
    app = create_app()
    client = TestClient(app)

    response = client.get("/owner/cockpit", auth=("owner", "secret"))

    assert response.status_code == 200
    assert "Stream aggregate</span><strong>UNKNOWN" in response.text
    assert "UNKNOWN" in response.text
    assert "No stream evidence exists at this source watermark." in response.text
    route = next(
        route
        for route in app.routes
        if getattr(route, "path", None) == "/owner/cockpit"
    )
    assert getattr(route, "methods", None) == {"GET"}
    for method in (client.post, client.put, client.patch, client.delete):
        assert method("/owner/cockpit", auth=("owner", "secret")).status_code == 405

    route_source = inspect.getsource(routes_dashboard.owner_cockpit)
    assert "build_cockpit_bundle" in route_source
    assert "_load(" not in route_source


def test_owner_get_routes_share_generation_watermark_and_are_authenticated() -> None:
    app = create_app()
    app.dependency_overrides[get_owner_snapshot_service] = lambda: _service(
        _active_bundle()
    )
    client = TestClient(app)
    paths = (
        "/api/v1/owner/snapshot",
        "/api/v1/owner/stream-health",
        "/api/v1/owner/pairs",
        "/api/v1/owner/incidents",
    )

    assert all(client.get(path).status_code == 401 for path in paths)
    responses = [client.get(path, auth=("owner", "secret")) for path in paths]
    assert all(response.status_code == 200 for response in responses)
    snapshot = responses[0].json()
    artifacts = [response.json() for response in responses[1:]]
    assert {artifact["read_model_generation"] for artifact in artifacts} == {
        snapshot["read_models"]["generation_id"]
    }
    assert {artifact["source_watermark"] for artifact in artifacts} == {
        snapshot["source"]["source_watermark"]
    }


def test_owner_routes_fail_closed_without_active_generation_and_expose_no_mutation() -> (
    None
):
    app = create_app()
    app.dependency_overrides[get_owner_snapshot_service] = lambda: _service(None)
    client = TestClient(app)

    response = client.get("/api/v1/owner/snapshot", auth=("owner", "secret"))
    assert response.status_code == 503
    assert response.json()["detail"]["reason_code"] == "OWNER_READ_MODEL_NOT_ACTIVE"
    assert (
        client.post("/api/v1/owner/snapshot", auth=("owner", "secret")).status_code
        == 405
    )
    for path in (
        "/api/v1/owner/replay",
        "/api/v1/owner/rebuild",
        "/api/v1/owner/maintenance",
    ):
        assert client.post(path, auth=("owner", "secret")).status_code == 404
