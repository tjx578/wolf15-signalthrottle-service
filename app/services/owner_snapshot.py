from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config import settings
from app.contracts.owner_snapshot import (
    OwnerBrokerStateV1,
    OwnerCanonicalFeedStateV1,
    OwnerCapabilitiesV1,
    OwnerContainmentStateV1,
    OwnerDataQualityStateV1,
    OwnerIncidentCountsV1,
    OwnerObserverIdentityV1,
    OwnerReadModelResponseV1,
    OwnerReadModelStateV1,
    OwnerSourceStateV1,
    OwnerSystemSnapshotV1,
)
from app.contracts.reducer import calculate_output_hash
from app.services.owner_read_models import ARTIFACT_VERSIONS
from app.storage.owner_read_model_generations import (
    OwnerReadModelGenerationRepository,
)


class OwnerSnapshotUnavailable(RuntimeError):
    pass


class OwnerSnapshotInvariantFailure(RuntimeError):
    pass


class _OwnerCockpitViewModel(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class OwnerCockpitStreamAggregateV1(_OwnerCockpitViewModel):
    status: Literal["PASS", "DEGRADED", "UNKNOWN"]
    stream_count: int = Field(ge=0)
    healthy_stream_count: int = Field(ge=0)
    degraded_stream_count: int = Field(ge=0)
    unknown_stream_count: int = Field(ge=0)
    degraded_stream_ids: tuple[str, ...]
    unknown_stream_ids: tuple[str, ...]
    all_streams_healthy: bool
    backlog_count: int = Field(ge=0)
    sequence_gap_count: int = Field(ge=0)
    max_cursor_lag: int | None = Field(default=None, ge=0)


class OwnerCockpitStreamV1(_OwnerCockpitViewModel):
    stream_id: str
    status: Literal["PASS", "DEGRADED", "UNKNOWN"]
    status_reasons: tuple[str, ...]
    committed_cursor: int | None = Field(default=None, ge=0)
    ledger_watermark: int | None = Field(default=None, ge=0)
    cursor_lag: int | None = Field(default=None, ge=0)
    sequence_gap_count: int = Field(ge=0)
    backlog_count: int = Field(ge=0)
    oldest_backlog_age_seconds: int | None = Field(default=None, ge=0)
    latest_event_at_utc: str | None = None
    authority: Literal["OBSERVATIONAL_ONLY"]
    valid_for_execution: Literal[False]
    execution_command_allowed: Literal[False]


class OwnerCockpitPairV1(_OwnerCockpitViewModel):
    symbol: str
    last_pressure_direction: Literal["UNKNOWN"]
    direction_semantics: Literal["NOT_A_TRADE_SIGNAL"]
    observational_pressure_tier: Literal["OBSERVED_PRESSURE"]
    episode_event_count: int = Field(ge=0)
    last_observed_at_utc: str | None = None
    freshness: str
    source_authority: str
    coverage_status: str
    valid_for_execution: Literal[False]


class OwnerCockpitIncidentV1(_OwnerCockpitViewModel):
    incident_type: str
    severity: Literal["SEV0", "SEV1", "SEV2", "INFO"]
    count: int = Field(gt=0)


class OwnerCockpitArtifactEvidenceV1(_OwnerCockpitViewModel):
    artifact_name: str
    artifact_version: str
    artifact_content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class OwnerCockpitBundleV1(_OwnerCockpitViewModel):
    snapshot: OwnerSystemSnapshotV1
    stream_aggregate: OwnerCockpitStreamAggregateV1
    streams: tuple[OwnerCockpitStreamV1, ...]
    pairs: tuple[OwnerCockpitPairV1, ...]
    incident_items: tuple[OwnerCockpitIncidentV1, ...]
    artifact_evidence: tuple[OwnerCockpitArtifactEvidenceV1, ...]
    authority: Literal["OBSERVATIONAL_ONLY"]
    valid_for_execution: Literal[False]
    execution_command_allowed: Literal[False]


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class OwnerSnapshotService:
    def __init__(self) -> None:
        self._generations = OwnerReadModelGenerationRepository()

    async def _load(
        self,
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]], UUID, datetime]:
        bundle = await self._generations.get_active_bundle()
        if bundle is None:
            raise OwnerSnapshotUnavailable("no active owner read-model generation")
        generation, rows = bundle
        if {row["artifact_name"] for row in rows} != set(ARTIFACT_VERSIONS):
            raise OwnerSnapshotInvariantFailure(
                "active owner generation does not contain exactly four artifacts"
            )
        if any(
            row["source_watermark_hash"] != generation["source_watermark_hash"]
            for row in rows
        ):
            raise OwnerSnapshotInvariantFailure("mixed artifact watermarks detected")
        for row in rows:
            if calculate_output_hash(row["content"]) != row["content_hash"]:
                raise OwnerSnapshotInvariantFailure("artifact content hash mismatch")

        artifacts = {row["artifact_name"]: row for row in rows}
        manifest = {
            "read_model": "owner-system-v1",
            "source_watermark": generation["source_watermark_hash"],
            "reducer_versions": dict(sorted(generation["reducer_versions"].items())),
            "artifacts": {
                name: artifacts[name]["content_hash"] for name in sorted(artifacts)
            },
        }
        if calculate_output_hash(manifest) != generation["output_hash"]:
            raise OwnerSnapshotInvariantFailure("generation manifest hash mismatch")

        as_of = generation["validated_at"] or generation["completed_at"]
        if as_of is None:
            raise OwnerSnapshotInvariantFailure("active generation has no as-of time")
        as_of = _as_utc(as_of)
        snapshot_id = uuid5(
            NAMESPACE_URL,
            f"wolf15-owner-snapshot:{generation['generation_id']}:{generation['output_hash']}",
        )
        return generation, artifacts, snapshot_id, as_of

    def _build_snapshot(
        self,
        generation: dict[str, Any],
        artifacts: dict[str, dict[str, Any]],
        snapshot_id: UUID,
        as_of: datetime,
    ) -> OwnerSystemSnapshotV1:
        safety = artifacts["observer_safety_summary"]["content"]
        stream = artifacts["observer_stream_health"]["content"]
        incidents = artifacts["observer_incident_summary"]["content"]

        latest_event_at = stream.get("latest_event_at_utc")
        ledger_freshness_seconds = None
        if latest_event_at:
            parsed = datetime.fromisoformat(latest_event_at.replace("Z", "+00:00"))
            ledger_freshness_seconds = max(
                int((as_of - _as_utc(parsed)).total_seconds()),
                0,
            )

        quality_values = (
            int(stream["sequence_gap_count"]),
            int(stream["hash_conflict_count"]),
            int(stream["quarantine_count"]),
            int(stream["backlog_count"]),
        )
        stream_status = stream.get("aggregate", {}).get("status", stream.get("status"))
        if any(quality_values) or stream_status == "DEGRADED":
            quality_status = "DEGRADED"
        elif stream_status in {"PASS", "UNKNOWN"}:
            quality_status = stream_status
        else:
            quality_status = "UNKNOWN"
        capabilities = OwnerCapabilitiesV1()
        content_hash_domain = {
            "source_watermark": generation["source_watermark_hash"],
            "active_generation": str(generation["generation_id"]),
            "read_model_hashes": {
                name: row["content_hash"] for name, row in sorted(artifacts.items())
            },
            "containment": {
                "status": safety["status"],
                "phase2_surface_count": safety["phase2_surface_count"],
                "execution_surface_count": safety["execution_surface_count"],
                "forbidden_artifact_count": safety["forbidden_artifact_count"],
            },
            "incident_counters": {
                key: int(incidents[key]) for key in ("sev0", "sev1", "sev2", "info")
            },
            "stream_health": stream,
            "capabilities": capabilities.model_dump(mode="json"),
        }
        snapshot_content_hash = calculate_output_hash(content_hash_domain)

        return OwnerSystemSnapshotV1(
            snapshot_id=snapshot_id,
            snapshot_content_hash=snapshot_content_hash,
            created_at_utc=_as_utc(generation["created_at"]),
            as_of_utc=as_of,
            observer=OwnerObserverIdentityV1(
                commit_sha=safety["observer_commit"],
                deployment_environment=settings.deployment_environment.upper(),
            ),
            source=OwnerSourceStateV1(
                committed_stream_sequence=stream["committed_cursor"],
                committed_event_id=(
                    UUID(stream["committed_event_id"])
                    if stream["committed_event_id"]
                    else None
                ),
                source_watermark=generation["source_watermark_hash"],
                ledger_freshness_seconds=ledger_freshness_seconds,
            ),
            read_models=OwnerReadModelStateV1(
                generation_id=generation["generation_id"],
                reducer_versions=generation["reducer_versions"],
                generated_at_utc=as_of,
                output_hash=generation["output_hash"],
            ),
            containment=OwnerContainmentStateV1(
                status=safety["status"],
                phase2_surface_count=safety["phase2_surface_count"],
                execution_surface_count=safety["execution_surface_count"],
                forbidden_artifact_count=safety["forbidden_artifact_count"],
            ),
            data_quality=OwnerDataQualityStateV1(
                status=quality_status,
                sequence_gap_count=quality_values[0],
                hash_conflict_count=quality_values[1],
                quarantine_count=quality_values[2],
                backlog_count=quality_values[3],
                oldest_backlog_age_seconds=stream["oldest_backlog_age_seconds"],
            ),
            canonical_feed=OwnerCanonicalFeedStateV1(),
            broker_state=OwnerBrokerStateV1(),
            incidents=OwnerIncidentCountsV1(
                **{key: int(incidents[key]) for key in ("sev0", "sev1", "sev2", "info")}
            ),
            capabilities=capabilities,
        )

    @staticmethod
    def _validate_stream_aggregate(
        aggregate: OwnerCockpitStreamAggregateV1,
        streams: tuple[OwnerCockpitStreamV1, ...],
    ) -> None:
        degraded_ids = tuple(
            stream.stream_id for stream in streams if stream.status == "DEGRADED"
        )
        unknown_ids = tuple(
            stream.stream_id for stream in streams if stream.status == "UNKNOWN"
        )
        if degraded_ids:
            expected_status = "DEGRADED"
        elif unknown_ids or not streams:
            expected_status = "UNKNOWN"
        else:
            expected_status = "PASS"

        cursor_lags = tuple(
            stream.cursor_lag for stream in streams if stream.cursor_lag is not None
        )
        expected = {
            "status": expected_status,
            "stream_count": len(streams),
            "healthy_stream_count": sum(stream.status == "PASS" for stream in streams),
            "degraded_stream_count": len(degraded_ids),
            "unknown_stream_count": len(unknown_ids),
            "degraded_stream_ids": degraded_ids,
            "unknown_stream_ids": unknown_ids,
            "all_streams_healthy": bool(streams) and expected_status == "PASS",
            "backlog_count": sum(stream.backlog_count for stream in streams),
            "sequence_gap_count": sum(stream.sequence_gap_count for stream in streams),
            "max_cursor_lag": max(cursor_lags, default=None),
        }
        if aggregate.model_dump() != expected:
            raise OwnerSnapshotInvariantFailure(
                "stream aggregate does not match per-stream worst state"
            )

    async def build_snapshot(self) -> OwnerSystemSnapshotV1:
        loaded = await self._load()
        return self._build_snapshot(*loaded)

    async def build_cockpit_bundle(self) -> OwnerCockpitBundleV1:
        """Build one allowlisted cockpit view from one active-generation read."""

        generation, artifacts, snapshot_id, as_of = await self._load()
        stream_content = artifacts["observer_stream_health"]["content"]
        pair_content = artifacts["observer_pair_pressure_summary"]["content"]
        incident_content = artifacts["observer_incident_summary"]["content"]
        expected_watermark = generation["source_watermark_hash"]

        try:
            if any(
                content["source_watermark"] != expected_watermark
                for content in (stream_content, pair_content, incident_content)
            ):
                raise OwnerSnapshotInvariantFailure(
                    "cockpit content watermark does not match active generation"
                )

            streams = tuple(
                sorted(
                    (
                        OwnerCockpitStreamV1.model_validate(row)
                        for row in stream_content["streams"]
                    ),
                    key=lambda row: row.stream_id,
                )
            )
            aggregate = OwnerCockpitStreamAggregateV1.model_validate(
                stream_content["aggregate"]
            )
            self._validate_stream_aggregate(aggregate, streams)
            pairs = tuple(
                sorted(
                    (
                        OwnerCockpitPairV1.model_validate(row)
                        for row in pair_content["pairs"]
                    ),
                    key=lambda row: row.symbol,
                )
            )
            incident_items = tuple(
                sorted(
                    (
                        OwnerCockpitIncidentV1.model_validate(row)
                        for row in incident_content["items"]
                    ),
                    key=lambda row: (row.severity, row.incident_type),
                )
            )
            evidence = tuple(
                OwnerCockpitArtifactEvidenceV1(
                    artifact_name=name,
                    artifact_version=artifact["artifact_version"],
                    artifact_content_hash=artifact["content_hash"],
                )
                for name, artifact in sorted(artifacts.items())
            )
            return OwnerCockpitBundleV1(
                snapshot=self._build_snapshot(
                    generation,
                    artifacts,
                    snapshot_id,
                    as_of,
                ),
                stream_aggregate=aggregate,
                streams=streams,
                pairs=pairs,
                incident_items=incident_items,
                artifact_evidence=evidence,
                authority=stream_content["authority"],
                valid_for_execution=stream_content["valid_for_execution"],
                execution_command_allowed=stream_content["execution_command_allowed"],
            )
        except OwnerSnapshotInvariantFailure:
            raise
        except (KeyError, TypeError, ValueError, ValidationError) as exc:
            raise OwnerSnapshotInvariantFailure(
                "owner cockpit artifact schema mismatch"
            ) from exc

    async def get_artifact(self, artifact_name: str) -> OwnerReadModelResponseV1:
        generation, artifacts, snapshot_id, as_of = await self._load()
        if artifact_name not in artifacts:
            raise OwnerSnapshotInvariantFailure(
                f"active generation is missing artifact {artifact_name}"
            )
        artifact = artifacts[artifact_name]
        return OwnerReadModelResponseV1(
            snapshot_id=snapshot_id,
            source_watermark=generation["source_watermark_hash"],
            read_model_generation=generation["generation_id"],
            as_of_utc=as_of,
            artifact_name=artifact_name,
            artifact_version=artifact["artifact_version"],
            artifact_content_hash=artifact["content_hash"],
            data=artifact["content"],
        )
