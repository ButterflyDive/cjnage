import pytest
from fastapi.testclient import TestClient

from app import security
from app.config import settings
from app.main import create_app
from app.routers import cycle
from app.security import RateLimiter, validate_settings

API = "a" * 40
CYCLE = "c" * 40
PG = "postgresql+psycopg://u:p@h/d?sslmode=require"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "api_token", API)
    monkeypatch.setattr(settings, "cycle_token", CYCLE)
    monkeypatch.setattr(settings, "cors_origins", "https://app.example.test")
    monkeypatch.setattr(settings, "database_url", PG)
    monkeypatch.setattr(security, "auth_failures", RateLimiter(100, 60))
    monkeypatch.setattr(security, "requests", RateLimiter(1000, 60))
    monkeypatch.setattr(cycle, "is_market_hours", lambda now: True)
    runs = []
    monkeypatch.setattr(cycle, "run_cycle_cli", lambda argv: runs.append(argv))
    c = TestClient(create_app())
    c.runs = runs
    return c


def post(c, token):
    return c.post("/v1/cycle", headers={"Authorization": f"Bearer {token}"})


def test_the_scheduler_token_starts_a_cycle_after_answering(client):
    r = post(client, CYCLE)
    assert (r.status_code, r.json()) == (202, {"status": "started"})
    assert client.runs == [[]]
    assert post(client, CYCLE).status_code == 202, "the lock is released once the cycle ends"


def test_only_the_scheduler_token_works_not_the_api_token(client):
    assert post(client, API).status_code == 401
    assert post(client, "wrong").status_code == 401
    assert client.runs == []


def test_the_endpoint_does_not_exist_without_a_scheduler_token(client, monkeypatch):
    monkeypatch.setattr(settings, "cycle_token", "")
    assert post(client, "").status_code == 404


def test_outside_market_hours_and_mid_cycle_nothing_starts(client, monkeypatch):
    monkeypatch.setattr(cycle, "is_market_hours", lambda now: False)
    assert post(client, CYCLE).json() == {"status": "skipped", "reason": "market closed"}
    monkeypatch.setattr(cycle, "is_market_hours", lambda now: True)
    assert cycle._running.acquire(blocking=False)
    try:
        assert post(client, CYCLE).json() == {"status": "busy"}
    finally:
        cycle._running.release()
    assert client.runs == []


@pytest.mark.parametrize("token", ["short", API])
def test_production_refuses_a_weak_or_reused_scheduler_token(monkeypatch, token):
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "api_token", API)
    monkeypatch.setattr(settings, "cycle_token", token)
    monkeypatch.setattr(settings, "cors_origins", "https://app.example.test")
    monkeypatch.setattr(settings, "database_url", PG)
    with pytest.raises(RuntimeError, match="CYCLE_TOKEN"):
        validate_settings(settings)
