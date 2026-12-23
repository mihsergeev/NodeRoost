"""Регрессии пятого круга аудита (0.36.0)."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from app import alerts, autobackup, ca, certs, collector, restore_panel, settings_store
from app.config import Settings
from app.models import Certificate, NodeStatus, User
from tests.test_certs import _csr


@pytest.fixture
def channel(monkeypatch):
    """Канал алертов: пока down, не принимает ничего."""

    class Channel:
        down = True
        got: list[str] = []

    ch = Channel()
    ch.got = []

    async def send(_cfg, text, _link=None):
        if ch.down:
            return ["Telegram: fixture"]
        ch.got.append(text)
        return []

    async def config(_session, _settings):
        return {"telegram_token": "t", "telegram_chat": "1", "webhook": "", "down_delay_minutes": 0}

    monkeypatch.setattr(alerts, "send_alert", send)
    monkeypatch.setattr(settings_store, "get_alert_config", config)
    alerts._down_streak.clear()
    alerts._agent_silent.clear()
    monkeypatch.setattr(alerts, "_STARTED", datetime(2000, 1, 1, tzinfo=timezone.utc))
    return ch


# --- алерт, который не принял ни один канал, повторяется ----------------------


async def test_key_expiry_alert_is_retried(session, channel):
    session.add(NodeStatus(node_id="1", name="db", online=True,
                           changed_at=datetime.now(timezone.utc)))
    await session.commit()
    nodes = [{"id": "1", "name": "db",
              "expiry": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()}]
    st = Settings(key_expiry_warn_days=7)
    await collector._check_key_expiry(session, st, nodes)
    channel.down = False
    for _ in range(2):
        await collector._check_key_expiry(session, st, nodes)
    assert len(channel.got) == 1 and "истекает" in channel.got[0]


async def test_backup_alerts_are_retried(session_factory, channel, monkeypatch):
    monkeypatch.setattr(autobackup, "_last_ok", True)
    st = Settings()
    await autobackup._report(session_factory, st, False, "backup failed")
    channel.down = False
    for _ in range(2):
        await autobackup._report(session_factory, st, False, "backup failed")
    assert channel.got == ["backup failed"]
    channel.down = True
    await autobackup._report(session_factory, st, True)
    channel.down = False
    for _ in range(2):
        await autobackup._report(session_factory, st, True)
    assert len(channel.got) == 2 and "снова проходит" in channel.got[1]


async def test_node_recovery_alert_is_retried(session, channel):
    st = Settings(node_down_misses=1)

    async def tick(online: bool):
        await alerts.reconcile_nodes(session, st, {"1": online}, {"1": "db"}, {"1": "server"})

    channel.down = False
    await tick(True)
    await tick(False)
    channel.down = True
    await tick(True)
    channel.down = False
    for _ in range(2):
        await tick(True)
    assert [("офлайн" in t, "снова онлайн" in t) for t in channel.got] == [
        (True, False), (False, True)
    ]


async def test_node_down_again_before_its_recovery_was_told(session, channel):
    st = Settings(node_down_misses=1)

    async def tick(online: bool):
        await alerts.reconcile_nodes(session, st, {"1": online}, {"1": "db"}, {"1": "server"})

    channel.down = False
    await tick(True)
    await tick(False)
    channel.down = True
    await tick(True)
    await tick(False)
    channel.down = False
    await tick(False)
    assert len(channel.got) == 1  # об «офлайн» уже сказали, второй раз не нужно
    await tick(True)
    assert len(channel.got) == 2 and "снова онлайн" in channel.got[1]


async def _agent_tick(session, minutes_silent: int):
    now = datetime.now(timezone.utc)
    seen = (now - timedelta(minutes=minutes_silent)).isoformat()
    await alerts.reconcile_agents(
        session, Settings(agent_silent_minutes=10),
        {"1": {"last_poll": seen, "last_applied": seen}}, {"1": "db"}, {"1": True},
    )


async def test_agent_is_not_silent_right_after_its_node_returned(session, channel):
    channel.down = False
    status = NodeStatus(node_id="1", name="db", online=True,
                        changed_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    session.add(status)
    await session.commit()
    await _agent_tick(session, 120)
    assert channel.got == []
    status.changed_at = datetime.now(timezone.utc) - timedelta(minutes=20)
    await session.commit()
    await _agent_tick(session, 120)
    assert len(channel.got) == 1 and "молчит уже 20 мин" in channel.got[0]


async def test_agent_recovery_alert_is_retried(session, channel):
    channel.down = False
    await _agent_tick(session, 120)
    channel.down = True
    await _agent_tick(session, 0)
    channel.down = False
    for _ in range(2):
        await _agent_tick(session, 0)
    assert len(channel.got) == 2 and "снова забирает" in channel.got[1]


# --- восстановление ------------------------------------------------------------


async def _restore(tmp_path, session_factory, monkeypatch, data: dict) -> None:
    dump = tmp_path / "panel.json"
    dump.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(restore_panel, "create_engine_and_factory",
                        lambda _: (session_factory.kw["bind"], session_factory))
    await restore_panel.restore_panel(str(dump))


async def _root_and_leaf(session_factory) -> dict:
    """Архив со старым корнем; в базе после этого новый корень и лист от него."""
    async with session_factory() as s:
        await ca.ensure_root(s, "Fixture")
        old = [{"key": k, "value": await settings_store.get_raw(s, k)}
               for k in (ca.CA_KEY, ca.CA_CERT)]
        await ca.rotate(s)
        s.add(Certificate(name="nas.lab", node_id="1", status="ok",
                          cert_pem=await ca.sign_csr(s, "nas.lab", _csr("nas.lab")),
                          not_after=datetime.now(timezone.utc) + timedelta(days=80)))
        await s.commit()
    return {"app_settings": old, "users": []}


async def test_restoring_another_root_drops_its_certificates(tmp_path, session_factory, monkeypatch):
    dump = await _root_and_leaf(session_factory)
    async with session_factory() as s:
        same = [{"key": k, "value": await settings_store.get_raw(s, k)}
                for k in (ca.CA_KEY, ca.CA_CERT)]
    await _restore(tmp_path, session_factory, monkeypatch, {"app_settings": same, "users": []})
    async with session_factory() as s:
        assert len(await certs.all_certs(s)) == 1  # корень тот же - листы годны
    await _restore(tmp_path, session_factory, monkeypatch, dump)
    async with session_factory() as s:
        assert await certs.all_certs(s) == []


async def test_a_leaf_of_another_root_is_never_reused(session_factory):
    from cryptography import x509

    csr = _csr("nas.lab")
    async with session_factory() as s:
        await ca.ensure_root(s, "Fixture")
        first = (await certs.issue(s, Settings(), "nas.lab", "1", csr)).cert_pem
        assert (await certs.issue(s, Settings(), "nas.lab", "1", csr)).cert_pem == first
        await ca.rotate(s)
        leaf = (await certs.issue(s, Settings(), "nas.lab", "1", csr)).cert_pem
        root = await ca.root_cert(s)
    x509.load_pem_x509_certificate(leaf.encode()).verify_directly_issued_by(
        x509.load_pem_x509_certificate(root.encode())
    )


async def test_restore_into_an_empty_database_revives_no_token(tmp_path, session_factory, monkeypatch):
    from sqlalchemy import select

    await _restore(tmp_path, session_factory, monkeypatch, {"users": [
        {"username": "demo", "password_hash": "fixture", "token_version": 3},
    ]})
    async with session_factory() as s:
        assert (await s.scalar(select(User))).token_version > 1000
