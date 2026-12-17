"""Admin API routes for context compression and budget configuration.

Follows the same GET/PUT /v1/routing-style pattern as routing.py:
  - GET  /v1/context-compression — current settings
  - PUT  /v1/context-compression — update settings
  - GET  /v1/context-budget     — current budget config
  - PUT  /v1/context-budget     — update budget config
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import cache_invalidation_bus
from app.deps import get_db, get_key_context
from app.seed import DEFAULT_WORKSPACE_ID
from packages.auth.guards import require_unrestricted
from packages.auth.types import KeyContext
from packages.db.models.routing_config import RoutingConfig

router = APIRouter(prefix="/v1/context", tags=["context management"])


# ── Compression settings models ─────────────────────────────────────────


class ContextCompressionSettings(BaseModel):
    enabled: bool = False
    auto_trigger_threshold_pct: float = Field(default=85.0, ge=0.0, le=100.0)
    reserve_headroom_tokens: int = Field(default=1024, ge=0)
    stage_session_dedup: bool = True
    stage_tool_output_compress: bool = True
    stage_turn_condense: bool = True
    preserve_system_prompt: bool = True
    preserve_last_n_turns: int = Field(default=4, ge=0)
    tool_output_max_chars: int = Field(default=2000, ge=100)
    tool_output_min_chars: int = Field(default=50, ge=0)
    dedup_window_size: int = Field(default=10, ge=1)
    dedup_min_repeats: int = Field(default=3, ge=2)


class UpdateContextCompression(BaseModel):
    enabled: bool | None = None
    auto_trigger_threshold_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    reserve_headroom_tokens: int | None = Field(default=None, ge=0)
    stage_session_dedup: bool | None = None
    stage_tool_output_compress: bool | None = None
    stage_turn_condense: bool | None = None
    preserve_system_prompt: bool | None = None
    preserve_last_n_turns: int | None = Field(default=None, ge=0)
    tool_output_max_chars: int | None = Field(default=None, ge=100)
    tool_output_min_chars: int | None = Field(default=None, ge=0)
    dedup_window_size: int | None = Field(default=None, ge=1)
    dedup_min_repeats: int | None = Field(default=None, ge=2)


# ── Budget settings models ──────────────────────────────────────────────


class ContextBudgetSettings(BaseModel):
    enabled: bool = False
    mode: str = Field(default="off", pattern="^(off|reject|compress)$")
    cap_tokens: int = Field(default=0, ge=0)
    action: str = Field(default="reject", pattern="^(reject|compress)$")


class UpdateContextBudget(BaseModel):
    enabled: bool | None = None
    mode: str | None = Field(default=None, pattern="^(off|reject|compress)$")
    cap_tokens: int | None = Field(default=None, ge=0)
    action: str | None = Field(default=None, pattern="^(reject|compress)$")


async def get_compression_settings_from_row(row) -> dict:
    extra = row.extra_settings or {}
    comp = extra.get("context_compression") or {}
    return {
        "enabled": comp.get("enabled", False),
        "auto_trigger_threshold_pct": comp.get("auto_trigger_threshold_pct", 85.0),
        "reserve_headroom_tokens": comp.get("reserve_headroom_tokens", 1024),
        "stage_session_dedup": comp.get("stage_session_dedup", True),
        "stage_tool_output_compress": comp.get("stage_tool_output_compress", True),
        "stage_turn_condense": comp.get("stage_turn_condense", True),
        "preserve_system_prompt": comp.get("preserve_system_prompt", True),
        "preserve_last_n_turns": comp.get("preserve_last_n_turns", 4),
        "tool_output_max_chars": comp.get("tool_output_max_chars", 2000),
        "tool_output_min_chars": comp.get("tool_output_min_chars", 50),
        "dedup_window_size": comp.get("dedup_window_size", 10),
        "dedup_min_repeats": comp.get("dedup_min_repeats", 3),
    }


async def get_budget_settings_from_row(row) -> dict:
    extra = row.extra_settings or {}
    budget = extra.get("context_budget") or {}
    return {
        "enabled": budget.get("enabled", False),
        "mode": budget.get("mode", "off"),
        "cap_tokens": budget.get("cap_tokens", 0),
        "action": budget.get("action", "reject"),
    }


async def _routing_row(db: AsyncSession):
    row = (
        await db.execute(
            select(RoutingConfig).where(
                RoutingConfig.workspace_id == DEFAULT_WORKSPACE_ID,
                RoutingConfig.is_deleted == 0,
            )
        )
    ).scalar_one_or_none()
    return row


@router.get("/compression")
async def get_compression_settings(
    _kc: KeyContext = Depends(get_key_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    row = await _routing_row(db)
    if row is None:
        raise HTTPException(status_code=404, detail="Routing config not found")
    return await get_compression_settings_from_row(row)


@router.put("/compression")
async def update_compression_settings(
    body: UpdateContextCompression,
    _kc: KeyContext = Depends(get_key_context),
    _restricted: None = Depends(require_unrestricted),
    db: AsyncSession = Depends(get_db),
) -> dict:
    row = await _routing_row(db)
    if row is None:
        raise HTTPException(status_code=404, detail="Routing config not found")

    extra = row.extra_settings or {}
    comp = extra.get("context_compression") or {}

    for key in ("enabled", "auto_trigger_threshold_pct", "reserve_headroom_tokens",
                "stage_session_dedup", "stage_tool_output_compress", "stage_turn_condense",
                "preserve_system_prompt", "preserve_last_n_turns", "tool_output_max_chars",
                "tool_output_min_chars", "dedup_window_size", "dedup_min_repeats"):
        val = getattr(body, key, None)
        if val is not None:
            comp[key] = val

    extra["context_compression"] = comp
    row.extra_settings = extra
    await db.commit()
    await cache_invalidation_bus.broadcast_router_cache_invalidation()

    return await get_compression_settings_from_row(row)


@router.get("/budget")
async def get_budget_settings(
    _kc: KeyContext = Depends(get_key_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    row = await _routing_row(db)
    if row is None:
        raise HTTPException(status_code=404, detail="Routing config not found")
    return await get_budget_settings_from_row(row)


@router.put("/budget")
async def update_budget_settings(
    body: UpdateContextBudget,
    _kc: KeyContext = Depends(get_key_context),
    _restricted: None = Depends(require_unrestricted),
    db: AsyncSession = Depends(get_db),
) -> dict:
    row = await _routing_row(db)
    if row is None:
        raise HTTPException(status_code=404, detail="Routing config not found")

    extra = row.extra_settings or {}
    budget = extra.get("context_budget") or {}

    for key in ("enabled", "mode", "cap_tokens", "action"):
        val = getattr(body, key, None)
        if val is not None:
            budget[key] = val

    extra["context_budget"] = budget
    row.extra_settings = extra
    await db.commit()
    await cache_invalidation_bus.broadcast_router_cache_invalidation()

    return await get_budget_settings_from_row(row)
