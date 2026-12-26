"""Срок хранения журнала действий."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import collector, settings_store
from app.config import get_settings
from app.models import AuditLog
from tests.conftest import ADMIN_PASSWORD


async def _login(client):
    r = await client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    client.headers["Authorization"] = f"Bearer {r.json()['access_token']}"


async def test_old_records_are_deleted_and_zero_keeps_them_all(session_factory):
    now = datetime.now(timezone.utc)
    async with session_factory() as s:
        for age in (1, 89, 91, 800):
            s.add(AuditLog(ts=now - timedelta(days=age), username="a", action=f"d{age}"))
        await s.commit()

    async def left():
        async with session_factory() as s:
            return set(await s.scalars(select(AuditLog.action)))

    async def prune(days):
        async with session_factory() as s:
            await settings_store.set_audit_days(s, days)
        await collector._prune(session_factory, get_settings())
        return await left()

    assert await prune(0) == {"d1", "d89", "d91", "d800"}
    assert await prune(365) == {"d1", "d89", "d91"}
    assert await prune(90) == {"d1", "d89"}
    # испорченное значение журнал не стирает: меньше месяца не бывает
    assert await prune(1) == {"d1"} and await prune(-5) == {"d1"}


async def test_shorter_retention_needs_a_password(client):
    await _login(client)

    async def put(days, **creds):
        return (await client.put("/api/logs/audit/days", json={"days": days, **creds})).status_code

    assert (await client.get("/api/logs/audit/days")).json() == {"days": 365}
    assert await put(29, password=ADMIN_PASSWORD) == 422
    assert await put(90) == 400
    assert await put(90, password=ADMIN_PASSWORD) == 200
    assert await put(180) == 200  # дольше - ничего не удаляет
    assert await put(0) == 200
    assert await put(1095) == 400  # после «всегда» любой срок - сокращение
    assert (await client.get("/api/logs/audit/days")).json() == {"days": 0}
    log = (await client.get("/api/logs/audit")).json()
    assert [e["detail"] for e in log if e["action"] == "audit_days"] == ["всегда", "180 дней", "90 дней"]


@pytest.fixture
def clock(monkeypatch):
    state = {"now": datetime(2026, 1, 1, tzinfo=timezone.utc), "mono": 50.0}

    class Fake(datetime):
        @classmethod
        def now(cls, tz=None):
            return state["now"]

    monkeypatch.setattr(collector, "datetime", Fake)
    monkeypatch.setattr(collector.time, "monotonic", lambda: state["mono"])
    monkeypatch.setattr(collector, "_steady", None)

    def tick(seconds, jump=0):
        state["mono"] += seconds
        state["now"] += timedelta(seconds=seconds + jump)
        return collector._prune_due()

    return tick


def test_history_is_not_pruned_until_the_clock_has_been_steady_for_an_hour(clock):
    assert [clock(60) for _ in range(61)] == [False] * 60 + [True]
    assert [clock(60) for _ in range(60)] == [False] * 59 + [True]
    # часы ушли на год вперед и вернулись: чистки нет, отсчет начат заново
    year = 365 * 86400
    assert clock(60, jump=year) is False
    assert clock(1800) is False
    assert clock(60, jump=-year) is False
    assert clock(3000) is False and clock(600) is True
