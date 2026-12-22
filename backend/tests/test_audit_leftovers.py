"""Остатки аудита, закрытые в 0.34.0."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app import aclgen, alerts, ca, certs, settings_store
from app.api import settings as api_settings
from app.api.alerts import mask_userinfo
from app.config import Settings
from app.hs_client import HeadscaleError
from app.hs_util import hs_call
from app.models import Certificate
from tests.test_audit_1220_a import _admin_headers


# --- сертификаты в последний месяц корня ------------------------------------


async def test_leaf_that_ends_with_the_root_is_not_reissued_every_minute(session):
    await ca.ensure_root(session, years=1)
    end = await ca.root_not_after(session)
    now = datetime.now(timezone.utc)
    leaf = Certificate(name="x", status="ok", cert_pem="pem", not_after=now + timedelta(days=5))
    assert certs.needs_renewal(leaf, 30, end) is True  # корень живет дольше - продлеваем
    assert certs.needs_renewal(leaf, 30, leaf.not_after) is False  # дольше корень не даст
    # корень перевыпустили - продлеваем сразу
    assert certs.needs_renewal(leaf, 30, leaf.not_after + timedelta(days=1)) is True
    # корень уже истек: как раньше, попытка и понятная ошибка
    leaf.not_after = now - timedelta(days=1)
    assert certs.needs_renewal(leaf, 30, leaf.not_after) is True


async def test_node_is_not_asked_for_a_csr_when_the_root_is_about_to_end(session, monkeypatch):
    await ca.ensure_root(session, years=1)
    end = datetime.now(timezone.utc) + timedelta(days=10)

    async def soon(_session):
        return end

    monkeypatch.setattr(ca, "root_not_after", soon)
    await settings_store.set_dns_records(
        session, [{"name": "nas.lab", "node_id": "7", "cert": True}]
    )
    session.add(Certificate(name="nas.lab", node_id="7", status="ok", cert_pem="pem", not_after=end))
    await session.commit()
    assert [need for _, _, need in await certs.wanted_for_node(session, Settings(), "7")] == [False]


# --- самоконтроль headscale после перезапуска панели --------------------------


@pytest.fixture
def _restart(monkeypatch):
    def restart():
        monkeypatch.setattr(alerts, "_hs_up", None)
        monkeypatch.setattr(alerts, "_hs_fail_streak", 0)
        monkeypatch.setattr(alerts, "_hs_down_since", None)

    restart()
    return restart


async def test_recovery_is_reported_after_a_panel_restart(session, monkeypatch, _restart):
    sent: list[str] = []
    fail = [False]

    async def cfg(*_a, **_k):
        return {"webhook": "https://hook.example"}

    async def send(_cfg, text, _link=None):
        sent.append(text)
        return ["Webhook: HTTP 502"] if fail[0] else []

    monkeypatch.setattr(settings_store, "get_alert_config", cfg)
    monkeypatch.setattr(alerts, "send_alert", send)
    st = Settings(node_down_misses=1)
    assert "недоступен" in (await alerts.reconcile_selfcheck(session, st, False) or "")
    _restart()
    assert await alerts.reconcile_selfcheck(session, st, False) is None  # второй раз не будим
    _restart()
    fail[0] = True
    assert await alerts.reconcile_selfcheck(session, st, True) is None  # канал не принял
    fail[0] = False
    assert "снова доступен" in (await alerts.reconcile_selfcheck(session, st, True) or "")
    _restart()
    assert await alerts.reconcile_selfcheck(session, st, True) is None
    assert len(sent) == 3


# --- логин прокси в адресе Bot API ---------------------------------------------


@pytest.mark.parametrize("url, shown", [
    ("https://user:p@ss@tg.example.com/bot", "https://***@tg.example.com/bot"),
    ("https://user@tg.example.com", "https://***@tg.example.com"),
    ("https://tg.example.com/a@b", "https://tg.example.com/a@b"),
    ("", ""),
])
def test_userinfo_is_masked(url, shown):
    assert mask_userinfo(url) == shown


@pytest.mark.usefixtures("stepped_up")
async def test_masked_api_address_keeps_the_stored_login(client, monkeypatch):
    from app import urlguard

    async def allowed(_url):
        return None

    monkeypatch.setattr(urlguard, "check_outbound_url", allowed)
    h = await _admin_headers(client)
    body = {"telegram_token": "123456:fixture-token", "telegram_chat": "chat", "webhook": "",
            "telegram_api": "https://user:pass@tg.example.com"}
    try:
        r = await client.put("/api/alerts", headers=h, json=body)
        assert r.status_code == 200, r.text
        shown = (await client.get("/api/alerts", headers=h)).json()
        assert "pass" not in shown["telegram_api"]
        # соседнее поле сохраняется с масками, токен заново не нужен
        r = await client.put("/api/alerts", headers=h, json={
            **body, "telegram_token": shown["telegram_token"],
            "telegram_api": shown["telegram_api"], "telegram_chat": "other",
        })
        assert r.status_code == 200, r.text
        # другой хост с оставшейся маской: логином стали бы звездочки
        r = await client.put("/api/alerts", headers=h, json={
            **body, "telegram_api": shown["telegram_api"].replace("tg.", "tg2."),
        })
        assert r.status_code == 400 and "прокси" in r.json()["detail"], r.text
        async with client._transport.app.state.session_factory() as s:
            cfg = await settings_store.get_alert_config(s, Settings())
        assert cfg["telegram_api"] == "https://user:pass@tg.example.com"
        assert (cfg["telegram_chat"], cfg["telegram_token"]) == ("other", "123456:fixture-token")
    finally:
        await client.put("/api/alerts", headers=h, json={
            "telegram_token": "", "telegram_chat": "", "telegram_api": "", "webhook": "",
        })


# --- ошибки headscale, роли --------------------------------------------------------


# ответы headscale 0.29.8 на удаление и на переименование отсутствующей ноды
@pytest.mark.parametrize(("status_code", "text"), [
    (404, "headscale 404: node not found"),
    (500, "headscale 500: node no longer exists in NodeStore: 999999"),
])
async def test_missing_node_is_404_only_where_asked(status_code, text):
    async def gone():
        raise HeadscaleError(text, status_code=status_code)

    for kwargs, code in (({"not_found": "Нода не найдена"}, 404), ({}, 502)):
        with pytest.raises(HTTPException) as e:
            await hs_call(gone(), **kwargs)
        assert e.value.status_code == code


def test_role_in_old_case_matches_the_tag():
    assert aclgen._tag("Web") == aclgen._tag("tag:Web") == "tag:web"


# --- имя ноды и DNS-запись панели --------------------------------------------------


async def test_enroll_refuses_a_name_taken_by_a_record(client, monkeypatch):
    from app.api import enroll as api_enroll

    monkeypatch.setattr(api_enroll, "require_hs", lambda _s: None)
    monkeypatch.setattr(api_settings, "_read_hs_config",
                        lambda _p: {"dns": {"base_domain": "Mesh.lab"}})
    h = await _admin_headers(client)

    async def records(value):
        async with client._transport.app.state.session_factory() as s:
            await settings_store.set_dns_records(s, value)
            await s.commit()

    await records([{"name": "nas.mesh.lab", "ip": "192.168.1.10"}])
    try:
        r = await client.post("/api/enroll", headers=h, json={"os": "linux", "name": "nas"})
        assert r.status_code == 409 and "nas.mesh.lab" in r.json()["detail"], r.text
        r = await client.post("/api/enroll", headers=h, json={"os": "linux", "name": "web"})
        assert r.json()["detail"] == "stepup_required"  # свободное имя идет дальше
    finally:
        await records([])
