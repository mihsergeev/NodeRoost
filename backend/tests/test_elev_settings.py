"""Пароль на то, чем угнанная сессия могла увести сеть, не меняя правил доступа:
DNS, имена внутри сети, корень CA, алерты и токен агента. И снятие настроек нод,
которые пропали разом. Данные синтетические.
"""

import json

import pytest

from app import ca, noderefs, settings_store
from tests.test_r4_auth import STEP_UP, _login, api  # noqa: F401
from tests.test_r4_elev import _elevated, _refused, hs  # noqa: F401
from tests.test_r4_refs import _hexkey, _node, _rule, dns_env, net  # noqa: F401

DNS = "/api/hs-info/dns"
NAMES = "/api/hs-info/dns-records"


# --- DNS ------------------------------------------------------------------------


async def test_dns_change_needs_the_password_and_a_repeat_does_not(api, dns_env):  # noqa: F811
    h = await _login(api)
    same = {"magic_dns": True, "base_domain": "mesh.internal", "nameservers": []}
    before = dns_env.read_text(encoding="utf-8")
    for change in (
        {"nameservers": ["192.0.2.53"]},
        {"nameservers": ["192.0.2.53"], "override_local_dns": True},
        {"base_domain": "other.internal"},
        {"magic_dns": False},
    ):
        _refused(await api.put(DNS, json={**same, **change}, headers=h))
    assert dns_env.read_text(encoding="utf-8") == before
    assert not (dns_env.parent.parent / ".restart-request").exists()

    new = {**same, "nameservers": ["192.0.2.53"], "override_local_dns": True}
    ok = await api.put(DNS, json=new, headers=await _elevated(api, h))
    assert ok.status_code == 200, ok.text
    # то же самое еще раз - не изменение
    ok = await api.put(DNS, json=new, headers=h)
    assert ok.status_code == 200, ok.text
    # снять подмену резолвера или чужой сервер - тоже смена DNS
    _refused(await api.put(DNS, json={**new, "override_local_dns": False}, headers=h))
    _refused(await api.put(DNS, json={**new, "nameservers": []}, headers=h))


async def test_dns_takes_the_password_in_the_body(api, dns_env):  # noqa: F811
    body = {"magic_dns": True, "base_domain": "mesh.internal", "nameservers": ["192.0.2.53"]}
    ok = await api.put(DNS, json={**body, **STEP_UP}, headers=await _login(api))
    assert ok.status_code == 200, ok.text
    assert "fixture" not in dns_env.read_text(encoding="utf-8")


def _name(name, **over):
    return {"name": name, "node_id": "", "ip": "192.0.2.11", "enabled": True, "cert": False, **over}


async def test_only_a_new_or_moved_name_needs_the_password(api, dns_env):  # noqa: F811
    h = await _login(api)
    nas, git = _name("nas.lan"), _name("git.lan", ip="192.0.2.12")
    off = _name("old.lan", ip="192.0.2.13", enabled=False)

    async def put(headers, *records):
        return await api.put(NAMES, json={"records": list(records)}, headers=headers)

    _refused(await put(h, nas))
    async with api.factory() as s:
        assert await settings_store.get_dns_records(s) == []
    up = await _elevated(api, h)
    assert (await put(up, nas, git, off)).status_code == 200

    for records in (
        (nas, git, off, _name("new.lan")),
        ({**nas, "ip": "192.0.2.99"}, git, off),
        # сертификат нода получает и у выключенного имени
        ({**nas, "ip": "", "node_id": "701", "enabled": False, "cert": True}, git, off),
        (nas, git, off, _name("new.lan", ip="", node_id="701", enabled=False, cert=True)),
        (nas, git, {**off, "enabled": True}),
    ):
        _refused(await put(h, *records))
    # выключенное имя нодам не раздается; порядок, выключение и удаление доступ не меняют
    for records in (
        (git, nas, off, _name("later.lan", enabled=False)),
        ({**nas, "enabled": False}, git),
        (git,),
        (),
    ):
        reply = await put(h, *records)
        assert reply.status_code == 200, reply.text


async def test_certificate_already_issued_is_kept_without_the_password(api, dns_env):  # noqa: F811
    h = await _login(api)
    web = _name("web.lan", ip="", node_id="701", cert=True)

    async def put(headers, *records):
        return await api.put(NAMES, json={"records": list(records)}, headers=headers)

    assert (await put(await _elevated(api, h), web)).status_code == 200
    for record in (web, {**web, "enabled": False}, {**web, "enabled": False, "cert": False}):
        reply = await put(h, record)
        assert reply.status_code == 200, reply.text
    _refused(await put(h, {**web, "enabled": False}))


def test_missing_dns_flags_mean_what_headscale_reads():
    from app.api.settings import _dns_flags

    assert _dns_flags({}) == (False, False)  # конфиг не прочитан
    assert _dns_flags({"dns": {"base_domain": "mesh.internal"}}) == (True, False)
    servers = {"nameservers": {"global": ["192.0.2.53"]}}
    assert _dns_flags({"dns": servers}) == (True, True)
    assert _dns_flags({"dns": {**servers, "magic_dns": False, "override_local_dns": False}}) == (
        False, False,
    )


async def test_ca_root_needs_the_password_unless_trust_is_removed(api):  # noqa: F811
    h = await _login(api)
    async with api.factory() as s:
        await ca.set_auto_install(s, False)
        await s.commit()
        root = await ca.root_cert(s)
    _refused(await api.put("/api/ca", json={"auto": True}, headers=h))
    _refused(await api.put("/api/ca", json={"auto": False, "reissue": True}, headers=h))
    async with api.factory() as s:
        assert await ca.auto_install(s) is False
        assert await ca.root_cert(s) == root
    up = await _elevated(api, h)
    assert (await api.put("/api/ca", json={"auto": True}, headers=up)).status_code == 200
    for auto in (True, False):
        assert (await api.put("/api/ca", json={"auto": auto}, headers=h)).status_code == 200


# --- алерты ---------------------------------------------------------------------


async def test_alerts_cannot_be_silenced_or_moved_without_the_password(api):  # noqa: F811
    h = await _login(api)
    cfg = {"telegram_token": "123456:fixture-bot", "telegram_chat": "fixture-chat",
           "telegram_api": "", "webhook": "", "down_delay_minutes": 5}
    _refused(await api.put("/api/alerts", json=cfg, headers=h))
    saved = await api.put("/api/alerts", json=cfg, headers=await _elevated(api, h))
    assert saved.status_code == 200, saved.text
    form = {k: v for k, v in saved.json().items() if k != "enabled"}
    for change in (
        {"telegram_token": ""}, {"telegram_chat": "other"}, {"down_delay_minutes": 1440},
        {"telegram_token": "654321:other-bot"}, {"webhook": "https://example.com/hook"},
    ):
        _refused(await api.put("/api/alerts", json={**form, **change}, headers=h))
    assert (await api.get("/api/alerts", headers=h)).json() == saved.json()
    # «Проверить» сохраняет форму как есть - с маской вместо токена и без пароля
    same = await api.put("/api/alerts", json=form, headers=h)
    assert same.status_code == 200, same.text
    async with api.factory() as s:
        from app.config import get_settings

        kept = await settings_store.get_alert_config(s, get_settings())
    assert kept["telegram_token"] == cfg["telegram_token"]


async def test_a_node_name_is_moved_only_with_the_password(api, net):  # noqa: F811
    h = await _login(api)
    renamed = []

    async def rename(nid, name):
        renamed.append((nid, name))
        net.nodes[nid] = {**net.nodes[nid], "givenName": name}
        return net.nodes[nid]

    net.rename_node = rename
    now = net.nodes["801"]["givenName"]
    _refused(await api.post("/api/nodes/801/rename", json={"name": "db"}, headers=h))
    assert renamed == []
    same = await api.post("/api/nodes/801/rename", json={"name": now}, headers=h)
    assert same.status_code == 200, same.text
    ok = await api.post("/api/nodes/801/rename", json={"name": "db", **STEP_UP}, headers=h)
    assert ok.status_code == 200, ok.text
    assert renamed[-1] == ("801", "db")


# --- токен агента ---------------------------------------------------------------


async def test_agent_token_is_shown_only_after_the_password(api, hs):  # noqa: F811
    h = await _login(api)

    async def tokens():
        async with api.factory() as s:
            return {k: v.get("token") for k, v in (await settings_store.get_agent_all(s)).items()}

    # чтение карточки токен не выдает и новой записи не заводит
    seen = await api.get("/api/agent/7", headers=h)
    assert seen.status_code == 200 and seen.json()["routes"] == ["10.7.1.0/24"]
    fresh = await api.get("/api/agent/6", headers=h)
    assert fresh.status_code == 200, fresh.text
    narrowed = await api.put("/api/agent/7", json={"routes": []}, headers=h)
    assert narrowed.status_code == 200, narrowed.text
    for reply in (seen, fresh, narrowed):
        assert "t7" not in reply.text and "/agent/" not in reply.text
        assert reply.json()["token"] == reply.json()["setup_oneline"] == ""
    assert await tokens() == {"7": "t7"}

    _refused(await api.post("/api/agent/7/setup", headers=h))
    _refused(await api.post("/api/agent/6/setup", headers=h))
    _refused(await api.post("/api/agent/7/reissue", headers=h))
    assert await tokens() == {"7": "t7"}

    up = await _elevated(api, h)
    shown = (await api.post("/api/agent/7/setup", headers=up)).json()
    assert shown["token"] == "t7"
    assert "/agent/t7/setup" in shown["setup_oneline"]
    assert "/agent/t7/remove" in shown["remove_oneline"]
    # скрипт может прислать пароль в теле, новой ноде токен заводится здесь
    created = await api.post("/api/agent/6/setup", json=STEP_UP, headers=h)
    assert created.status_code == 200, created.text
    assert (await tokens())["6"] == created.json()["token"] != ""
    again = await api.post("/api/agent/7/reissue", headers=up)
    assert again.status_code == 200 and again.json()["token"] not in ("", "t7")

    log = await api.get("/api/logs/audit?limit=20", headers=h)
    assert [e["target"] for e in log.json() if e["action"] == "agent_setup_show"] == ["6", "7"]
    assert created.json()["token"] not in log.text and again.json()["token"] not in log.text


# --- ноды, пропавшие разом ------------------------------------------------------

LOST = ("851", "852", "853", "854")


async def _hold(api, **state):  # noqa: F811
    since = "2026-12-22T10:00:00+00:00"
    async with api.factory() as s:
        await settings_store.set_acl_rules(s, [_rule("851"), _rule("801")])
        for nid in LOST:
            await settings_store.set_node_meta(s, nid, description=f"нода {nid}", kind="server")
        await settings_store.set_node_meta(s, "801", force_exit="852")
        ident = await noderefs.load(s)
        ident["held"] = list(LOST)
        ident["gone"] = {nid: {"since": since, "seen": True, "mass": True} for nid in LOST}
        ident["gone"]["851"]["name"] = "db-1"
        ident["fp"].update({nid: {"mkey": _hexkey(nid, "a")} for nid in LOST})
        ident.update(state)
        await settings_store.set_raw(s, noderefs.IDENT_KEY, json.dumps(ident))
        await s.commit()


async def test_held_settings_are_listed_and_removed_on_request(api, net):  # noqa: F811
    h = await _login(api)
    assert (await api.get("/api/nodes/gone", headers=h)).json() == []
    await _hold(api)
    gone = (await api.get("/api/nodes/gone", headers=h)).json()
    assert [(n["id"], n["name"]) for n in gone] == [
        ("851", "db-1"), ("852", "нода 852"), ("853", "нода 853"), ("854", "нода 854"),
    ]
    reply = await api.post("/api/nodes/gone/forget", json={"ids": ["851", "852"]}, headers=h)
    assert reply.status_code == 200, reply.text
    assert reply.json() == {"forgotten": ["851", "852"]}
    async with api.factory() as s:
        assert await settings_store.get_acl_rules(s) == [_rule("801")]
        meta = await settings_store.get_node_meta(s)
        assert {"853", "854", "801", "899"} == set(meta)
        assert not meta["801"].get("force_exit")  # шлюза больше нет
        ident = await noderefs.load(s)
        assert ident["held"] == ["853", "854"] and "851" not in ident["fp"]
    assert net.pushes >= 1
    left = (await api.get("/api/nodes/gone", headers=h)).json()
    assert [n["id"] for n in left] == ["853", "854"]
    log = (await api.get("/api/logs/audit?limit=20", headers=h)).json()
    assert sorted(e["target"] for e in log if e["action"] == "node_refs_forget") == ["851", "852"]


async def test_live_and_returned_nodes_are_never_forgotten(api, net):  # noqa: F811
    h = await _login(api)
    await _hold(api)
    net.nodes["853"] = _node("853", "100.64.8.53", mkey=_hexkey("853", "a"))
    before = await _dump(api)
    reply = await api.post("/api/nodes/gone/forget", json={"ids": ["801", "853", "899"]}, headers=h)
    assert reply.status_code == 409
    assert await _dump(api) == before and net.pushes == 0
    listed = (await api.get("/api/nodes/gone", headers=h)).json()
    assert [n["id"] for n in listed] == ["851", "852", "854"]
    assert (await api.post("/api/nodes/gone/forget", json={"ids": ["851"]})).status_code == 401


async def _dump(api) -> str:  # noqa: F811
    async with api.factory() as s:
        return json.dumps([
            await settings_store.get_acl_rules(s), await settings_store.get_node_meta(s),
            await noderefs.load(s),
        ], sort_keys=True)


async def test_refused_policy_returns_the_removed_settings(api, net, monkeypatch):  # noqa: F811
    from app.api import nodes as api_nodes
    from app.hs_client import HeadscaleError

    # Пока headscale думает, коллектор обновляет отметки другой ноды: откат
    # обязан вернуть удержание снятых и не стереть чужую правку.
    async def refuse(*_):
        async with api.factory() as s:
            ident = await noderefs.load(s)
            assert not ident["held"]
            ident["gone"]["777"] = {"since": "2026-12-22T11:00:00+00:00", "seen": True}
            await settings_store.set_raw(s, noderefs.IDENT_KEY, json.dumps(ident))
            await s.commit()
        raise HeadscaleError("отказ", status_code=502)

    h = await _login(api)
    await _hold(api)
    before = await _dump(api)
    monkeypatch.setattr(api_nodes, "require_policy", refuse)
    reply = await api.post("/api/nodes/gone/forget", json={"ids": list(LOST)}, headers=h)
    assert reply.status_code >= 400
    async with api.factory() as s:
        ident = await noderefs.load(s)
        assert ident["gone"].pop("777")
        await settings_store.set_raw(s, noderefs.IDENT_KEY, json.dumps(ident))
        await s.commit()
    assert await _dump(api) == before


async def test_nodes_waiting_for_a_decision_next_to_reused_ids_are_listed(api, net):  # noqa: F811
    """Пока есть непринятые машины на чужих id, исчезнувших панель сама не снимает -
    значит, их тоже должно быть видно и можно снять."""
    h = await _login(api)
    await _hold(api, held=[], reused={"899": {"since": "2026-12-22T10:00:00+00:00"}})
    listed = (await api.get("/api/nodes/gone", headers=h)).json()
    assert [n["id"] for n in listed] == list(LOST)
