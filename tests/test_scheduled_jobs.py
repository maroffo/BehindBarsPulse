# ABOUTME: Regression tests for Scheduler acknowledgement and liveness.
# ABOUTME: Use a local ASGI app, no external identity, SMTP or Gemini requests.

import asyncio
import json
from datetime import date
from threading import Event, get_ident
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI

from behind_bars_pulse.newsletter.weekly import NoBulletinsError, WeeklyDeliveryUncertain
from behind_bars_pulse.services.dossier_service import FacilityDossierService
from behind_bars_pulse.web.middleware.oidc import verify_oidc_token
from behind_bars_pulse.web.routes import api

HEADERS = {"X-CloudScheduler-ScheduleTime": "2026-03-08T07:00:00Z"}


@pytest.fixture
async def client():
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[verify_oidc_token] = lambda: "scheduler"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as c:
        yield c


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (NoBulletinsError(), "no_bulletins"),
        (ValueError("private@example.invalid"), "failed"),
        (RuntimeError("private@example.invalid"), "failed"),
        (WeeklyDeliveryUncertain(), "failed"),
    ],
)
async def test_weekly_errors_reach_scheduler(client, exc, reason, capsys):
    with patch.object(api, "deliver_weekly", side_effect=exc) as deliver:
        response = await client.post("/api/weekly", headers=HEADERS)
    deliver.assert_called_once_with(date(2026, 3, 8))
    assert response.status_code == 503
    assert response.json() == {"detail": reason}
    output = capsys.readouterr().out
    assert "private@" not in output + response.text
    assert ("api_weekly_no_bulletins" in output) == (reason == "no_bulletins")
    event = json.loads(output.splitlines()[-1])
    assert event["outcome"] == reason
    assert event["scheduled_at"] == "2026-03-08T07:00:00+00:00"


@pytest.mark.parametrize(
    ("path", "worker"),
    [
        ("collect", "_run_collect"),
        ("generate-batch", "_run_batch_job_sync"),
        ("bulletin", "_run_bulletin"),
    ],
)
async def test_job_failure_is_not_acknowledged(client, path, worker, capsys):
    with patch.object(api, worker, side_effect=RuntimeError("sensitive")):
        response = await client.post(f"/api/{path}", headers=HEADERS)
    assert response.status_code == 503
    assert "sensitive" not in response.text + capsys.readouterr().out


async def test_weekly_waits_without_blocking_health(client):
    started, release = Event(), Event()

    def send(_day):
        started.set()
        if not release.wait(3):
            raise TimeoutError
        return "sent"

    with patch.object(api, "deliver_weekly", side_effect=send):
        request = asyncio.create_task(client.post("/api/weekly", headers=HEADERS))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert (await asyncio.wait_for(client.get("/api/health"), 1)).status_code == 200
            assert not request.done()
        finally:
            release.set()
        assert (await request).json()["status"] == "sent"


async def test_dossier_generation_off_event_loop(client):
    service = object.__new__(FacilityDossierService)
    service.rag_service = AsyncMock()
    service.ai_service = MagicMock()
    session = AsyncMock()
    session.execute.return_value = MagicMock()
    loop_thread = get_ident()
    started, release = Event(), Event()

    def generate(**_kwargs):
        assert get_ident() != loop_thread
        started.set()
        assert release.wait(3)
        return "ok"

    service.ai_service.generate_facility_dossier.side_effect = generate
    with patch.object(service, "_save_to_cache"):
        task = asyncio.create_task(
            service.get_or_generate_dossier(session, "Example", force_refresh=True)
        )
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert (await asyncio.wait_for(client.get("/api/health"), 1)).status_code == 200
            assert not task.done()
        finally:
            release.set()
        assert await task == "ok"


async def test_oidc_verification_runs_off_event_loop(mock_settings):
    mock_settings.scheduler_audience = "test"
    app = FastAPI()
    app.include_router(api.router)
    loop_thread = get_ident()

    def verify(*_args, **_kwargs):
        assert get_ident() != loop_thread
        return {"iss": "accounts.google.com", "sub": "test"}

    with (
        patch("behind_bars_pulse.web.middleware.oidc.get_settings", return_value=mock_settings),
        patch("google.oauth2.id_token.verify_oauth2_token", side_effect=verify),
        patch.object(api, "deliver_weekly", return_value="already_sent"),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as c:
            assert (await c.post("/api/weekly")).status_code == 401
            response = await c.post("/api/weekly", headers={"Authorization": "Bearer test"})
            assert response.json()["status"] == "already_sent"
