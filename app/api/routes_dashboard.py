from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from .auth import require_dashboard_auth
from ..config import settings
from ..dashboard.view_models import (
    build_active_block_view,
    build_pressure_observation_view,
)
from ..ingestion.engine_log_sync import utc_day_bounds
from ..services.owner_snapshot import (
    OwnerSnapshotInvariantFailure,
    OwnerSnapshotService,
    OwnerSnapshotUnavailable,
)
from ..storage.repositories import SignalRepository

logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_dashboard_auth)])
templates = Jinja2Templates(directory="app/dashboard/templates")

DashboardLoader = Callable[[SignalRepository], Awaitable[Any]]
DashboardTransform = Callable[[Any], Any]


def _pressure_observation_views(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [build_pressure_observation_view(row) for row in rows]


SECTION_SPECS: dict[str, dict[str, Any]] = {
    "stats": {
        "loader": lambda repo: repo.get_dashboard_stats(),
        "fallback": {
            "active_blocks": 0,
            "priority_signals": 0,
            "avg_density": "0.0",
            "last_update": "-",
        },
        "context_key": "stats",
        "template": "partials/dashboard_stats.html",
    },
    "active_blocks": {
        "loader": lambda repo: repo.get_active_blocks(),
        "fallback": [],
        "context_key": "active_blocks",
        "template": "partials/active_blocks.html",
        "transform": lambda rows: [build_active_block_view(row) for row in rows],
    },
    "radar_signals": {
        "loader": lambda repo: repo.get_latest_pressure_observations(
            limit=12, bucket="radar"
        ),
        "fallback": [],
        "context_key": "radar_signals",
        "template": "partials/radar_signals.html",
        "transform": _pressure_observation_views,
    },
    "failed_signals": {
        "loader": lambda repo: repo.get_latest_pressure_observations(
            limit=12, bucket="failed"
        ),
        "fallback": [],
        "context_key": "failed_signals",
        "template": "partials/failed_signals.html",
        "transform": _pressure_observation_views,
    },
    "watchlist_signals": {
        "loader": lambda repo: repo.get_latest_pressure_observations(
            limit=12, bucket="priority"
        ),
        "fallback": [],
        "context_key": "watchlist_signals",
        "template": "partials/watchlist_signals.html",
        "transform": _pressure_observation_views,
    },
}

HOME_SECTION_ORDER = [
    "stats",
    "active_blocks",
    "radar_signals",
    "failed_signals",
    "watchlist_signals",
]


def _phase1_mode() -> bool:
    return settings.phase1_observe_only


def _home_section_order() -> list[str]:
    return HOME_SECTION_ORDER


async def _load_section(loader, fallback, section_name: str, section_errors: list[dict[str, str]]):
    try:
        return await loader()
    except Exception as exc:
        logger.warning("Dashboard section %s failed: %s", section_name, exc)
        section_errors.append(
            {
                "section": section_name,
                "message": str(exc),
            }
        )
        return fallback


async def _load_dashboard_fragment_context(
    repo: SignalRepository,
    section_name: str,
) -> tuple[str, dict[str, Any]]:
    spec = SECTION_SPECS.get(section_name)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Unknown dashboard section: {section_name}")

    section_errors: list[dict[str, str]] = []
    loader: DashboardLoader = spec["loader"]
    value = await _load_section(
        lambda: loader(repo),
        spec["fallback"],
        section_name,
        section_errors,
    )
    transform: DashboardTransform | None = spec.get("transform")
    if transform is not None:
        value = transform(value)

    return spec["template"], {
        spec["context_key"]: value,
        "section_error": section_errors[0] if section_errors else None,
        "phase1_mode": _phase1_mode(),
    }


async def _load_dashboard_home_context(repo: SignalRepository) -> dict[str, Any]:
    context: dict[str, Any] = {}
    section_errors: list[dict[str, str]] = []

    for section_name in _home_section_order():
        _, fragment_context = await _load_dashboard_fragment_context(repo, section_name)
        context.update({k: v for k, v in fragment_context.items() if k != "section_error"})
        if fragment_context.get("section_error"):
            section_errors.append(fragment_context["section_error"])

    context["section_errors"] = section_errors
    context["phase1_mode"] = _phase1_mode()
    context["deployment_environment"] = settings.deployment_environment.upper()
    context["observer_mode"] = settings.observer_mode.upper()
    context["observer_authority"] = settings.observer_authority.upper()
    context["containment_profile"] = "PHASE1_OBSERVE_ONLY"
    return context


async def _load_engine_logs_daily_context(date: str | None) -> dict[str, Any]:
    repo = SignalRepository()
    if date:
        day = datetime.fromisoformat(date).date()
    else:
        day = datetime.now(timezone.utc).date()

    start_utc, end_utc = utc_day_bounds(day)
    summary = await repo.get_engine_logs_daily_summary(start_utc=start_utc, end_utc=end_utc)
    return {
        "summary": summary,
        "selected_date": day.isoformat(),
        "window": {
            "start_utc": start_utc.isoformat(),
            "end_utc": end_utc.isoformat(),
            "window_rule": "[start_utc, end_utc)",
            "owner_timezone": settings.owner_timezone,
        },
        "section_error": None,
        "phase1_mode": _phase1_mode(),
    }


@router.get("/owner/cockpit", response_class=HTMLResponse)
async def owner_cockpit(request: Request):
    try:
        cockpit = await OwnerSnapshotService().build_cockpit_bundle()
    except (OwnerSnapshotUnavailable, OwnerSnapshotInvariantFailure) as exc:
        reason_code = (
            "OWNER_READ_MODEL_NOT_ACTIVE"
            if isinstance(exc, OwnerSnapshotUnavailable)
            else "OWNER_SNAPSHOT_INVARIANT_FAILURE"
        )
        raise HTTPException(
            status_code=503,
            detail={"reason_code": reason_code},
        ) from exc

    response = templates.TemplateResponse(
        request,
        "owner_cockpit.html",
        {"cockpit": cockpit},
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.get("/", response_class=HTMLResponse)
async def dashboard_home(request: Request):
    repo = SignalRepository()
    context = await _load_dashboard_home_context(repo)

    return templates.TemplateResponse(
        request,
        "index.html",
        context,
    )


@router.get("/partials/{section_name}", response_class=HTMLResponse)
async def dashboard_section_partial(request: Request, section_name: str):
    repo = SignalRepository()
    template_name, context = await _load_dashboard_fragment_context(repo, section_name)
    return templates.TemplateResponse(request, template_name, context)


@router.get("/series-detail/{symbol}", response_class=HTMLResponse)
async def series_detail_page(request: Request, symbol: str):
    repo = SignalRepository()
    detail = await repo.get_signal_series_detail(symbol)

    return templates.TemplateResponse(
        request,
        "series_detail.html",
        {
            "detail": detail,
            "symbol": symbol,
            "phase1_mode": _phase1_mode(),
        },
    )


@router.get("/engine-logs/daily", response_class=HTMLResponse)
async def engine_logs_daily_page(request: Request, date: str | None = None):
    context = await _load_engine_logs_daily_context(date)

    return templates.TemplateResponse(
        request,
        "engine_logs_daily.html",
        context,
    )


@router.get("/partials/engine-logs/daily", response_class=HTMLResponse)
async def engine_logs_daily_partial(request: Request, date: str | None = None):
    context = await _load_engine_logs_daily_context(date)
    return templates.TemplateResponse(request, "_engine_logs_daily_fragment.html", context)
