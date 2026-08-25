from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import LiteralString, cast

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from app.config import settings
from app.main import create_app
from app.services.owner_read_models import OwnerReadModelRebuildService
from app.storage.migrations import run_migrations
from app.storage.postgres import close_db


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


def _bootstrap_schema(database_url: str) -> None:
    schema_sql = cast(
        LiteralString,
        Path("app/storage/schema.sql").read_text(encoding="utf-8"),
    )
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(schema_sql)


def _schema_checksum(database_url: str, schema_name: str) -> tuple:
    with psycopg.connect(database_url, autocommit=True) as conn:
        table_rows = conn.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = %s AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """,
            (schema_name,),
        ).fetchall()
        checksum: list[tuple[str, int, str]] = []
        for (table_name,) in table_rows:
            query = sql.SQL(
                """
                SELECT
                    COUNT(*)::BIGINT,
                    MD5(COALESCE(STRING_AGG(row_hash, '' ORDER BY row_hash), ''))
                FROM (
                    SELECT MD5(TO_JSONB(t)::TEXT) AS row_hash
                    FROM {}.{} AS t
                ) AS rows
                """
            ).format(sql.Identifier(schema_name), sql.Identifier(table_name))
            row = conn.execute(query).fetchone()
            assert row is not None
            count, digest = row
            checksum.append((table_name, count, digest))
    return tuple(checksum)


@pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="OPTIONAL_EXTERNAL_INTEGRATION: TEST_DATABASE_URL is not configured",
)
def test_owner_get_routes_and_replay_attempt_leave_postgres_state_unchanged(
    monkeypatch,
) -> None:
    assert TEST_DATABASE_URL is not None
    _bootstrap_schema(TEST_DATABASE_URL)
    monkeypatch.setattr(settings, "database_url", TEST_DATABASE_URL)

    async def prepare_active_owner_generation() -> None:
        results = await run_migrations()
        assert all(result["status"] == "ok" for result in results), results
        await OwnerReadModelRebuildService().rebuild(promote=True)
        await close_db()

    asyncio.run(prepare_active_owner_generation())

    paths = (
        "/",
        "/partials/stats",
        "/partials/active_blocks",
        "/partials/radar_signals",
        "/partials/failed_signals",
        "/partials/watchlist_signals",
        "/series-detail/USDJPY",
        "/engine-logs/daily?date=2026-05-01",
        "/partials/engine-logs/daily?date=2026-05-01",
        "/signals/latest",
        "/signals/history",
        "/signals/series",
        "/signals/engine-logs/daily?date=2026-05-01",
        "/blocks/active",
        "/blocks/history",
        "/owner/cockpit",
        "/api/v1/owner/snapshot",
        "/api/v1/owner/stream-health",
        "/api/v1/owner/pairs",
        "/api/v1/owner/incidents",
        "/health/live",
        "/health/ready",
    )
    with TestClient(
        create_app(),
        headers={"Authorization": "Basic b3duZXI6c2VjcmV0"},
    ) as client:
        before = (
            _schema_checksum(TEST_DATABASE_URL, settings.db_schema),
            _schema_checksum(TEST_DATABASE_URL, "observer_plane"),
        )
        responses = [client.get(path) for path in paths]
        replay_attempt = client.post(
            "/replay/logs",
            json={"logs": "must not reach legacy replay"},
        )
        after = (
            _schema_checksum(TEST_DATABASE_URL, settings.db_schema),
            _schema_checksum(TEST_DATABASE_URL, "observer_plane"),
        )
    expected_statuses = {path: 200 for path in paths}
    expected_statuses["/health/ready"] = 503
    assert all(
        response.status_code == expected_statuses[path]
        for path, response in zip(paths, responses, strict=True)
    ), [
        (path, response.status_code, response.text[:200])
        for path, response in zip(paths, responses, strict=True)
        if response.status_code != expected_statuses[path]
    ]
    readiness = responses[paths.index("/health/ready")].json()
    cockpit = responses[paths.index("/owner/cockpit")]
    owner_snapshot = responses[paths.index("/api/v1/owner/snapshot")].json()
    assert str(owner_snapshot["snapshot_id"]) in cockpit.text
    assert str(owner_snapshot["read_models"]["generation_id"]) in cockpit.text
    assert owner_snapshot["source"]["source_watermark"] in cockpit.text
    assert cockpit.headers["cache-control"] == "no-store"
    assert "UNKNOWN" in cockpit.text
    assert "No stream evidence exists at this source watermark." in cockpit.text
    assert readiness["checks"]["owner_read_models"]["status"] == "UNKNOWN"
    assert (
        readiness["checks"]["owner_read_models"]["reason_code"]
        == "CONTAINMENT_EVIDENCE_NOT_MEASURED"
    )
    assert replay_attempt.status_code == 404
    assert after == before
