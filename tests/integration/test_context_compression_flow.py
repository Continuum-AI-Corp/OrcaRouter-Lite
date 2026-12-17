"""Integration tests for context compression + budget on /v1/chat/completions.

Verifies:
  * Default-off: no compression applied unless enabled.
  * Budget reject mode: 4xx with a clear message when over the cap.
  * Budget compress mode: request still served with compressed messages.
  * Compression enabled + auto trigger: large prompts get compressed before
    hitting LiteLLM; small prompts pass through verbatim.
  * System prompt and recent turns preserved verbatim through the pipeline.
  * Admin API: GET/PUT /v1/context/compression and /v1/context/budget.
"""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
async def ctx_client(tmp_sqlite_url, monkeypatch):
    """App with compression/budget settings wired via env, router mocked."""
    monkeypatch.setenv("DATABASE_URL", tmp_sqlite_url)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai")

    from app import config as cfg
    cfg.get_settings.cache_clear()

    from packages.db.engine import build_engine
    from packages.db.models.base import Base

    engine = build_engine(tmp_sqlite_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from packages.db import session as session_mod
    factory = async_sessionmaker(engine, expire_on_commit=False)
    session_mod._session_factory = factory

    from app.seed import seed_initial_state
    async with factory() as s:
        seed = await seed_initial_state(s)

    from app import router_cache
    router_cache.invalidate_router()

    captured: dict = {}

    fake_client = AsyncMock()

    def _capture(**kwargs):
        captured["kwargs"] = kwargs
        return {
            "id": "chatcmpl-test-1",
            "model": kwargs.get("model", "gpt-4o-mini"),
            "object": "chat.completion",
            "created": int(time.time()),
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "Hello!"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            "_orca_meta": {"provider": "openai", "latency_ms": 5},
        }

    fake_client.acompletion = AsyncMock(side_effect=_capture)

    async def _fake_get_router(_session):
        return fake_client

    monkeypatch.setattr(router_cache, "get_router", _fake_get_router)

    from app.main import create_app
    app = create_app()

    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://t",
        headers={"Authorization": f"Bearer {seed.api_key}"},
    ) as c:
        yield c, fake_client, captured

    await engine.dispose()
    session_mod._session_factory = None
    cfg.get_settings.cache_clear()


def _big_body(n_chars: int = 100000) -> dict:
    """A request big enough to trip any sane threshold."""
    return {
        "model": "gpt-4o-mini",
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            *[
                {"role": "user" if i % 2 == 0 else "assistant",
                 "content": f"turn {i}: " + "x" * 2000}
                for i in range(30)
            ],
            {"role": "user", "content": "z" * n_chars},
        ],
    }


async def test_compression_default_off_passthrough(ctx_client):
    """Without CONTEXT_COMPRESSION_ENABLED the request is untouched."""
    client, fake, captured = ctx_client
    r = await client.post("/v1/chat/completions", json=_big_body())
    assert r.status_code == 200, r.text
    msgs = captured["kwargs"]["messages"]
    assert len(msgs) == 32
    assert msgs[0]["content"] == "You are a helpful assistant."
    assert "x-orca-context-compressed" not in r.headers


async def test_budget_reject_mode_422(ctx_client, monkeypatch):
    """context_budget_mode=reject refuses a request over the cap with 422."""
    monkeypatch.setenv("CONTEXT_BUDGET_ENABLED", "1")
    monkeypatch.setenv("CONTEXT_BUDGET_MODE", "reject")
    monkeypatch.setenv("CONTEXT_BUDGET_CAP_TOKENS", "1000")

    from app import config as cfg
    cfg.get_settings.cache_clear()

    client, fake, _captured = ctx_client
    r = await client.post("/v1/chat/completions", json=_big_body())
    assert r.status_code == 422, r.text
    assert "context budget" in r.json()["error"]["message"].lower()
    fake.acompletion.assert_not_called()


async def test_budget_compress_mode_serves_compressed(ctx_client, monkeypatch):
    """context_budget_mode=compress compresses and still serves the request."""
    monkeypatch.setenv("CONTEXT_BUDGET_ENABLED", "1")
    monkeypatch.setenv("CONTEXT_BUDGET_MODE", "compress")
    monkeypatch.setenv("CONTEXT_BUDGET_ACTION", "compress")
    monkeypatch.setenv("CONTEXT_BUDGET_CAP_TOKENS", "5000")

    from app import config as cfg
    cfg.get_settings.cache_clear()

    client, fake, captured = ctx_client
    r = await client.post("/v1/chat/completions", json=_big_body())
    assert r.status_code == 200, r.text
    msgs = captured["kwargs"]["messages"]
    # Old turns condensed to placeholders.
    condensed = [m for m in msgs if "condensed" in str(m.get("content", ""))]
    assert condensed
    # System prompt and last turn survive verbatim.
    assert msgs[0]["content"] == "You are a helpful assistant."
    assert msgs[-1]["content"].startswith("z")
    fake.acompletion.assert_called_once()


async def test_compression_auto_trigger_compresses_large_prompt(ctx_client, monkeypatch):
    """compression_enabled + a small model window triggers on big prompts."""
    monkeypatch.setenv("CONTEXT_COMPRESSION_ENABLED", "1")
    monkeypatch.setenv("CONTEXT_WINDOW_OVERRIDES", json.dumps({"gpt-4o-mini": 20000}))
    monkeypatch.setenv("CONTEXT_COMPRESSION_AUTO_TRIGGER_THRESHOLD_PCT", "50")

    from app import config as cfg
    cfg.get_settings.cache_clear()

    client, fake, captured = ctx_client
    r = await client.post("/v1/chat/completions", json=_big_body())
    assert r.status_code == 200, r.text
    msgs = captured["kwargs"]["messages"]
    assert any("condensed" in str(m.get("content", "")) for m in msgs)
    assert msgs[0]["content"] == "You are a helpful assistant."


async def test_compression_small_prompt_untouched(ctx_client, monkeypatch):
    """A small prompt under the threshold passes through byte-identical."""
    monkeypatch.setenv("CONTEXT_COMPRESSION_ENABLED", "1")
    monkeypatch.setenv("CONTEXT_WINDOW_OVERRIDES", json.dumps({"gpt-4o-mini": 2000000}))

    from app import config as cfg
    cfg.get_settings.cache_clear()

    client, fake, captured = ctx_client
    body = {
        "model": "gpt-4o-mini",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
        ],
    }
    r = await client.post("/v1/chat/completions", json=body)
    assert r.status_code == 200
    msgs = captured["kwargs"]["messages"]
    assert msgs == body["messages"]


async def test_admin_api_compression_roundtrip(ctx_client):
    client, _fake, _captured = ctx_client
    r = await client.get("/v1/context/compression")
    assert r.status_code == 200
    assert r.json()["enabled"] is False

    r = await client.put("/v1/context/compression", json={"enabled": True})
    assert r.status_code == 200
    assert r.json()["enabled"] is True

    r = await client.get("/v1/context/compression")
    assert r.json()["enabled"] is True


async def test_admin_api_budget_roundtrip(ctx_client):
    client, _fake, _captured = ctx_client
    r = await client.get("/v1/context/budget")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is False
    assert body["mode"] == "off"
    assert body["cap_tokens"] == 0

    r = await client.put(
        "/v1/context/budget",
        json={"enabled": True, "mode": "reject", "cap_tokens": 262144, "action": "reject"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body == {
        "enabled": True, "mode": "reject", "cap_tokens": 262144, "action": "reject",
    }
