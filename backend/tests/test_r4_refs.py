"""Регрессии r4 по ревью: ссылки на ноды и переиспользованные id, широкие
DNS-зоны, ключ API панели в режиме v0.

Ноды здесь со своими id (7xx и выше), данные синтетические.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import hs_client, noderefs, policy_apply, settings_store
from app.config import Settings
from app.hs_client import HeadscaleClient, HeadscaleError
from app.models import AuditLog
from tests.test_r4_auth import api  # noqa: F401 - фикстура API для тестов «Принять машину»

BASE = "http://headscale:8080"
V0 = "/api/headscale/v0"
PREFIX = "0123456789ab"
PANEL_KEY = f"hskey-api-{PREFIX}-" + "s" * 32


# --- ключ API панели ------------------------------------------------------------


@pytest.fixture
def _fresh_detection(monkeypatch):
    monkeypatch.setattr(hs_client, "_v1_gone", set())


def _mock(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    orig = httpx.AsyncClient
    monkeypatch.setattr(
        hs_client.httpx, "AsyncClient", lambda **kw: orig(transport=transport, **kw)
    )


def _apikey(**over):
    key = {
        "id": "4", "prefix": "0123456789ab", "owner": None, "state": "valid",
        "expiry": "2027-03-01T00:00:00Z", "created": "2026-12-01T00:00:00Z",
        "lastSeen": None, "revoked": None, "removal": None,
    }
    key.update(over)
    return key


@pytest.mark.parametrize("prefix", [
    "hskey-api-0123456789ab-***",  # маска из списка
    "0123456789ab",  # голый префикс, как его хранит headscale
    " 0123456789ab***",
])
def test_panel_key_is_recognised_by_mask_and_bare_prefix(prefix):
    from app.api.settings import _is_panel_key

    assert _is_panel_key(prefix, PANEL_KEY)


@pytest.mark.parametrize("prefix", ["hskey-api-0123456789ac-***", "0123456789ac", "***", ""])
def test_other_keys_are_not_the_panel_key(prefix):
    from app.api.settings import _is_panel_key

    assert not _is_panel_key(prefix, PANEL_KEY)


@pytest.mark.parametrize("api", ["v1", "v0"])
@pytest.mark.parametrize("prefix", ["0123456789ab", "hskey-api-0123456789ab-***"])
async def test_expire_endpoint_refuses_the_panel_key(monkeypatch, session, api, prefix):
    from app.api import settings as settings_api
    from app.schemas import ApiKeyExpireIn

    calls = []

    class _Client:
        async def expire_apikey(self, p):
            calls.append(p)

    monkeypatch.setattr(
        settings_api, "get_settings",
        lambda: Settings(headscale_api_key=PANEL_KEY, headscale_api=api),
    )
    monkeypatch.setattr(settings_api, "get_client", lambda _s: _Client())
    with pytest.raises(HTTPException) as e:
        await settings_api.expire_apikey(
            ApiKeyExpireIn(prefix=prefix), None, SimpleNamespace(username="admin"), session
        )
    assert e.value.status_code == 400
    assert calls == []


async def test_v0_client_finds_keys_only_by_mask(monkeypatch, _fresh_detection):
    deleted = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"apiKeys": [_apikey()]})
        deleted.append(request.url.path)
        return httpx.Response(204)

    _mock(monkeypatch, handler)
    client = HeadscaleClient(BASE, "k", api="v0")
    # голый префикс в v0 больше не находит ключ
    with pytest.raises(HeadscaleError) as e:
        await client.expire_apikey("0123456789ab")
    assert e.value.status_code == 404
    assert deleted == []
    await client.expire_apikey("hskey-api-0123456789ab-***")
    assert deleted == [f"{V0}/api-keys/4"]


# --- обратные зоны в split DNS ---------------------------------------------------


def test_reverse_zone_with_resolver_is_an_ordinary_corporate_split():
    from app import dnsrecords
    from app.api.settings import _wide_zones

    split = {
        "10.in-addr.arpa": ["10.0.0.53"],
        "8.b.d.0.1.0.0.2.ip6.arpa": ["2001:db8::53"],
        "168.192.in-addr.arpa": [],  # без резолвера MagicDNS отвечает сам
        "16.172.in-addr.arpa": ["100.100.100.100"],  # петля, а не резолвер
        "in-addr.arpa": ["10.0.0.53"],
        "ip6.arpa": ["2001:db8::53"],
        "arpa": ["10.0.0.53"],
    }
    assert _wide_zones("ts.example.com", split) == [
        "168.192.in-addr.arpa", "16.172.in-addr.arpa", "in-addr.arpa", "ip6.arpa", "arpa",
    ]
    assert dnsrecords.wide_zone("10.in-addr.arpa", "", ["10.0.0.53"]) == ""
    assert dnsrecords.wide_zone("10.in-addr.arpa", "", ["", " "])
    # имя внутри сети по-прежнему не может забрать обратную зону
    assert dnsrecords.wide_zone("10.in-addr.arpa")


# --- сохраненная «широкая» DNS-запись не блокирует правку списка --------------


class _DnsHS:
    async def get_nodes(self):
        return [{"id": "701", "givenName": "web", "ipAddresses": ["100.64.7.1"]}]


@pytest.fixture
def dns_env(tmp_path, monkeypatch):
    from app.api import settings as api_settings
    from app.config import get_settings

    cfg_dir = tmp_path / "headscale" / "config"
    cfg_dir.mkdir(parents=True)
    cfg = cfg_dir / "config.yaml"
    cfg.write_text(
        "server_url: https://hs.example.com\n"
        "dns:\n"
        "  magic_dns: true\n"
        "  base_domain: mesh.internal\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NODEROOST_HEADSCALE_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("NODEROOST_HEADSCALE_EXTRA_RECORDS_PATH", str(cfg_dir / "extra-records.json"))
    monkeypatch.setenv(
        "NODEROOST_HEADSCALE_EXTRA_RECORDS_PATH_IN_HS", "/etc/headscale/extra-records.json"
    )
    get_settings.cache_clear()
    monkeypatch.setattr(api_settings, "get_client", lambda _s: _DnsHS())
    monkeypatch.setattr(api_settings, "require_hs", lambda _s: None)
    yield cfg
    get_settings.cache_clear()


@pytest.mark.usefixtures("stepped_up")
async def test_stored_wide_record_does_not_block_saving_the_list(client, dns_env):
    from app import settings_store
    from tests.conftest import ADMIN_PASSWORD

    r = await client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    wide = {"name": "x.10.in-addr.arpa", "node_id": "", "ip": "192.0.2.10", "enabled": True, "cert": False}
    nas = {"name": "nas.lan", "node_id": "", "ip": "192.0.2.11", "enabled": True, "cert": False}
    # запись сохранена до появления проверки
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        await settings_store.set_dns_records(s, [wide, nas])

    async def put(records):
        return await client.put("/api/hs-info/dns-records", json={"records": records}, headers=headers)

    # правка соседней записи проходит, сохраненная остается
    r = await put([wide, {**nas, "ip": "192.0.2.12"}])
    assert r.status_code == 200, r.text
    async with factory() as s:
        names = [x["name"] for x in await settings_store.get_dns_records(s)]
    assert names == ["x.10.in-addr.arpa", "nas.lan"]

    # новую такую запись не принимаем и называем ее в отказе
    r = await put([wide, nas, {**nas, "name": "y.10.in-addr.arpa"}])
    assert r.status_code == 400
    assert "y.10.in-addr.arpa" in r.json()["detail"]

    # удалить сохраненную можно
    r = await put([nas])
    assert r.status_code == 200, r.text


# --- id, занятые другой машиной: GONE_GRACE, массовое событие ----------------


T0 = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
LATER = T0 + noderefs.GONE_GRACE + timedelta(seconds=1)
OLD = "2026-01-01T00:00:00+00:00"
NEW = "2026-12-22T09:00:00Z"


def _node(nid, ip4, mkey="", created="", key_id=""):
    n = {"id": nid, "givenName": f"n{nid}", "ipAddresses": [ip4], "tags": []}
    if mkey:
        n["machineKey"] = f"mkey:{mkey}"
    if created:
        n["createdAt"] = created
    if key_id:
        n["preAuthKey"] = {"id": key_id}
    return n


async def _actions(session, action):
    return list(await session.scalars(select(AuditLog.target).where(AuditLog.action == action)))


async def _save_fp(session, fps: dict):
    await settings_store.set_raw(session, noderefs.IDENT_KEY, json.dumps(
        {"fp": {nid: {"mkey": mkey, "created": OLD} for nid, mkey in fps.items()}}
    ))


def _rule(src, ports="*"):
    return {"src": {"kind": "node", "value": src}, "dst": {"kind": "servers", "value": ""}, "ports": ports}


async def test_rebuilt_headscale_with_ids_in_other_order_keeps_everything(session):
    """База headscale поднята с нуля: те же id у других машин. Права прежних
    закрыты сразу, но хранимое не снимается ни сразу, ни после GONE_GRACE."""
    ids = ["731", "732", "733", "734"]
    await _save_fp(session, {nid: f"{i}" * 4 for i, nid in enumerate(ids, 1)})
    for nid in ids:
        await settings_store.set_node_meta(session, nid, description=f"нода {nid}", admin=True)
    nodes = [_node(nid, f"100.64.7.{30 + i}", mkey=f"{i + 5}" * 4, created=NEW) for i, nid in enumerate(ids)]

    assert await noderefs.prune(session, nodes, now=T0) == []
    assert await _actions(session, "node_id_reused") == [",".join(ids)]
    assert noderefs.stale_ids(nodes, await noderefs.load(session)) == set(ids)
    assert await noderefs.prune(session, nodes, now=LATER) == []
    assert await noderefs.prune(session, nodes, now=LATER + timedelta(minutes=1)) == []
    meta = await settings_store.get_node_meta(session)
    assert all(meta[nid] == {"description": f"нода {nid}", "admin": True} for nid in ids)
    # права прежних машин в политике по-прежнему закрыты
    assert noderefs.stale_ids(nodes, await noderefs.load(session)) == set(ids)
    # перенос отложенных настроек на такие id ждет решения
    assert await noderefs.claim_blocked(session, nodes) == set(ids)


async def test_reconnect_onto_a_reused_id_waits_and_keeps_the_moved_settings(session):
    # 722 раньше была другой машиной со своими правами
    await _save_fp(session, {"722": "aaaa"})
    await settings_store.set_acl_rules(session, [_rule("722"), _rule("721", "443")])
    await settings_store.set_node_meta(session, "722", admin=True)
    await settings_store.set_node_meta(session, "721", description="переподключаемая")
    await settings_store.stash_node_meta(
        session, "n721", {"description": "переподключаемая"}, old_id="721", key_id="77"
    )
    back = _node("722", "100.64.7.22", mkey="cccc", created=NEW, key_id="77")
    nodes = [back, _node("799", "100.64.7.99")]

    assert await noderefs.prune(session, nodes, now=T0) == []
    # настройки прежней машины еще за id - перенос ждет
    assert await settings_store.claim_pending_meta(session, nodes) == 0
    assert await settings_store.get_acl_rules(session) == [_rule("722"), _rule("721", "443")]

    # сама по времени панель ничего не снимает - ждет «Принять машину»
    assert await noderefs.prune(session, nodes, now=LATER) == []
    assert await settings_store.claim_pending_meta(session, nodes) == 0
    assert (await noderefs.accept(session, nodes, ["722"]))[0] == ["722"]
    assert await settings_store.claim_pending_meta(session, nodes) == 1
    assert await settings_store.get_acl_rules(session) == [_rule("722", "443")]
    assert (await settings_store.get_node_meta(session))["722"] == {"description": "переподключаемая"}
    # следующая чистка перенесенное не трогает
    assert await noderefs.prune(session, nodes, now=LATER + timedelta(minutes=10)) == []
    assert await settings_store.get_acl_rules(session) == [_rule("722", "443")]


async def test_reconnect_onto_a_new_id_is_not_delayed(session):
    await settings_store.set_acl_rules(session, [_rule("741", "443")])
    await settings_store.stash_node_meta(session, "n741", {}, old_id="741", key_id="78")
    nodes = [_node("742", "100.64.7.42", mkey="dddd", created=NEW, key_id="78")]
    assert await noderefs.prune(session, nodes, now=T0) == []
    assert await settings_store.claim_pending_meta(session, nodes) == 1
    assert await settings_store.get_acl_rules(session) == [_rule("742", "443")]


def test_machine_keys_of_different_shape_are_not_compared():
    hexkey = "ab" * 32
    saved = {"fp": {"1": {"mkey": hexkey, "created": OLD}}}
    # тот же ключ в другом виде (base64) - формат API, а не другая машина
    b64 = {"id": "1", "machineKey": "mkey:" + "q" * 43 + "=", "createdAt": NEW}
    assert noderefs.stale_ids([b64], saved) == set()
    other = {"id": "1", "machineKey": "mkey:" + "cd" * 32, "createdAt": NEW}
    assert noderefs.stale_ids([other], saved) == {"1"}
    # без machineKey или времени в ответе сохраненное не теряется
    assert noderefs.fingerprint({"id": "1"}) == {}


def test_v0_node_gives_the_same_fingerprint_as_v1():
    from app.hs_client import _v1_node

    v1 = {"id": "5", "machineKey": "mkey:" + "ab" * 32, "createdAt": "2026-12-01T10:00:00.123456789Z"}
    v0 = _v1_node({"id": 5, "machineKey": "mkey:" + "AB" * 32, "created": "2026-12-01T15:00:00.123+05:00"})
    assert noderefs.fingerprint(v0) == noderefs.fingerprint(v1)


# --- занятый id: 409 на правки, «Принять машину» -------------------------------
#
# 899 - сервер, 801 - своя машина-устройство, 81x - id, которые headscale отдал
# новым машинам; у прежних машин с этими id были свои настройки.


def _hexkey(nid, tail):
    return f"{nid}{tail * 4}"


@pytest.fixture
async def net(api, monkeypatch):
    from app.api import agent as api_agent
    from app.api import enroll as api_enroll
    from app.api import nodes as api_nodes
    from app.api import policy as api_policy
    from app.api import routing as api_routing
    from app.api import settings as api_settings
    from app.config import get_settings
    from tests.test_r4_fin import _Control

    control = _Control([
        _node("899", "100.64.8.99", mkey=_hexkey("899", "a"), created=OLD),
        _node("801", "100.64.8.1", mkey=_hexkey("801", "a"), created=OLD),
    ])
    for module in (api_agent, api_enroll, api_nodes, api_policy, api_routing, api_settings):
        monkeypatch.setattr(module, "get_client", lambda _: control)
        monkeypatch.setattr(module, "require_hs", lambda _: None)
    monkeypatch.setattr(get_settings(), "headscale_api_key", "fake")
    async with api.factory() as s:
        await settings_store.set_node_meta(s, "899", kind="server")
        await settings_store.set_node_meta(s, "801", kind="device")
        await settings_store.set_raw(s, noderefs.IDENT_KEY, json.dumps({"fp": {
            nid: noderefs.fingerprint(n) for nid, n in control.nodes.items()
        }}))
        await s.commit()
    return control


async def _take(api, control, nid, **node_extra):
    """id `nid` был у прежней машины (ее отпечаток сохранен), теперь - у новой."""
    control.nodes[nid] = {
        **_node(nid, f"100.64.8.{int(nid) % 100}", mkey=_hexkey(nid, "b"), created=NEW),
        **node_extra,
    }
    async with api.factory() as s:
        state = await noderefs.load(s)
        state["fp"][nid] = {"mkey": _hexkey(nid, "a"), "created": noderefs._norm_ts(OLD)}
        await settings_store.set_raw(s, noderefs.IDENT_KEY, json.dumps(state))
        await s.commit()


async def _old_machine_settings(api, nid):
    async with api.factory() as s:
        await settings_store.set_acl_rules(s, [_rule(nid)])
        await settings_store.set_node_meta(
            s, nid, description="прежняя", kind="server", admin=True, exit_gateway=True
        )
        agents = await settings_store.get_agent_all(s)
        agents[nid] = {"token": "t" * 32, "routes": ["10.81.0.0/24"]}
        await settings_store.set_agent_all(s, agents)
        await settings_store.set_dns_records(s, [
            {"name": "old.mesh.test", "node_id": nid, "ip": "", "enabled": True, "cert": False},
        ])
        await s.commit()


async def _stored(api) -> str:
    async with api.factory() as s:
        return json.dumps([
            await settings_store.get_acl_rules(s), await settings_store.get_node_meta(s),
            await settings_store.get_routing(s), await settings_store.get_agent_all(s),
            await settings_store.get_dns_records(s),
            await settings_store.get_raw(s, settings_store.PENDING_META_KEY),
        ], sort_keys=True)


def _taken_reply(reply, *ids):
    assert reply.status_code == 409, reply.text
    detail = reply.json()["detail"]
    assert detail["code"] == noderefs.REUSED_CODE and detail["msg"] == noderefs.REUSED_MSG
    assert detail["ids"] == list(ids)


async def _put_rules(api, h, rules):
    loaded = (await api.get("/api/policy/rules", headers=h)).json()
    return await api.put(
        "/api/policy/rules", headers=h, json={"revision": loaded["revision"], "rules": rules}
    )


def _grants(policy, src_ip, dst):
    return any(src_ip in a["src"] and dst in a["dst"] for a in policy.get("acls", []))


async def test_mass_change_refuses_edits_until_accepted_then_the_edit_applies(api, net):
    """Массовая смена машин: правка за занятым id - 409 (а не 200 с правилом,
    которое молча выпадает из политики), «Принять» снимает настройки прежней
    машины, и после этого правка доходит до политики."""
    from tests.test_r4_auth import _login
    from tests.test_r4_elev import _elevated

    ids = ["811", "812", "813", "814"]
    for nid in ids:
        await _take(api, net, nid)
    async with api.factory() as s:
        for nid in ids:
            await settings_store.set_node_meta(s, nid, description=f"прежняя {nid}", admin=True)
        await s.commit()
        nodes = list(net.nodes.values())
        assert await noderefs.prune(s, nodes, now=T0) == []
        assert await noderefs.prune(s, nodes, now=LATER) == []
        assert set((await noderefs.load(s))["reused"]) == set(ids)

    h = await _elevated(api, await _login(api))
    before = await _stored(api)
    _taken_reply(await _put_rules(api, h, [_rule("811", "22")]), "811")
    _taken_reply(await api.post("/api/nodes/811/meta", json={"description": "новая"}, headers=h), "811")
    assert await _stored(api) == before and net.pushes == 0

    listed = {n["id"]: n for n in (await api.get("/api/nodes", headers=h)).json()}
    assert all(listed[nid]["reused"] and not listed[nid]["admin"] for nid in ids)
    assert not listed["801"]["reused"]
    assert listed["811"]["description"] == ""

    accepted = await api.post("/api/nodes/accept", json={"ids": ["811", "812"]}, headers=h)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["accepted"] == ["811", "812"]
    async with api.factory() as s:
        meta = await settings_store.get_node_meta(s)
        state = await noderefs.load(s)
    assert "811" not in meta and "812" not in meta and "813" in meta
    assert state["fp"]["811"]["mkey"] == _hexkey("811", "b")
    assert set(state["reused"]) == {"813", "814"}

    added = await _put_rules(api, h, [_rule("811", "22")])
    assert added.status_code == 200, added.text
    assert _grants(net.policy, "100.64.8.11", "100.64.8.99:22")
    # принятое больше не снимается и не удерживается
    async with api.factory() as s:
        assert await noderefs.prune(s, list(net.nodes.values()), now=LATER + timedelta(minutes=10)) == []
        (kept,) = await settings_store.get_acl_rules(s)
        assert kept.pop("created_at") and kept == _rule("811", "22")
    # остальные ждут своего принятия
    _taken_reply(await api.post("/api/nodes/813/meta", json={"description": "x"}, headers=h), "813")
    assert await _actions_api(api, "node_accept") == ["811", "812"]


async def _actions_api(api, action):
    async with api.factory() as s:
        return await _actions(s, action)


async def test_accept_refuses_ids_that_are_not_taken(api, net):
    from tests.test_r4_auth import _login

    h = await _login(api)
    reply = await api.post("/api/nodes/accept", json={"ids": ["801"]}, headers=h)
    assert reply.status_code == 409
    assert isinstance(reply.json()["detail"], str)


async def test_failed_push_on_accept_restores_the_old_settings(api, net, monkeypatch):
    from app.api import nodes as api_nodes
    from app.hs_client import HeadscaleError
    from tests.test_r4_auth import _login

    await _take(api, net, "815")
    await _old_machine_settings(api, "815")
    before = await _stored(api)
    h = await _login(api)
    async with api.factory() as s:
        agents = await settings_store.get_agent_all(s)
        agents["801"] = {"token": "p" * 32, "last_poll": "было"}
        await settings_store.set_agent_all(s, agents)
        await s.commit()

    # Пока headscale думает, другая нода опрашивает панель и переписывает блок
    # агентов: откат обязан вернуть агента 815 и сохранить этот опрос.
    async def poll_and_refuse(*_):
        async with api.factory() as s:
            agents = await settings_store.get_agent_all(s)
            assert "token" not in agents.get("815", {})
            agents["801"]["last_poll"] = "стало"
            await settings_store.set_agent_all(s, agents)
            await s.commit()
        monkeypatch.setattr(api_nodes, "require_policy", real)
        raise HeadscaleError("отказ", status_code=502)

    real = api_nodes.require_policy
    monkeypatch.setattr(api_nodes, "require_policy", poll_and_refuse)
    reply = await api.post("/api/nodes/accept", json={"ids": ["815"]}, headers=h)
    assert reply.status_code >= 400
    async with api.factory() as s:
        agents = await settings_store.get_agent_all(s)
        assert agents.pop("801")["last_poll"] == "стало"
        await settings_store.set_agent_all(s, agents)
        await s.commit()
    assert await _stored(api) == before
    async with api.factory() as s:
        assert noderefs.stale_ids(list(net.nodes.values()), await noderefs.load(s)) == {"815"}


def _edits(nid):
    direction = {"src_kind": "node", "src": [nid], "dst": "203.0.113.0/24", "via": "899", "ports": "*"}
    return {
        "meta": ("post", f"/api/nodes/{nid}/meta", {"description": "новая"}, [nid]),
        "exit via": ("post", "/api/nodes/801/meta", {"exit_via": [nid]}, [nid]),
        "forced exit": ("post", "/api/nodes/801/meta", {"force_exit": nid}, [nid]),
        "exit clients": ("post", f"/api/nodes/{nid}/exit-clients", {"devices": ["801"]}, [nid]),
        "agent get": ("get", f"/api/agent/{nid}", None, [nid]),
        "agent setup": ("post", f"/api/agent/{nid}/setup", None, [nid]),
        "agent put": ("put", f"/api/agent/{nid}", {"routes": ["10.81.0.0/24"]}, [nid]),
        "agent reissue": ("post", f"/api/agent/{nid}/reissue", None, [nid]),
        "reconnect": ("post", f"/api/nodes/{nid}/reconnect", {"os": "linux"}, [nid]),
        "direction": ("post", "/api/routing", direction, [nid]),
        "role": ("post", f"/api/nodes/{nid}/tags", {"tags": ["db"]}, [nid]),
        "route": ("post", f"/api/nodes/{nid}/routes", {"routes": ["10.81.0.0/24"]}, [nid]),
    }


@pytest.mark.parametrize("name", list(_edits("816")))
async def test_edits_under_a_taken_id_are_refused_with_409(api, net, name):
    """И без подтверждения, и с ним: 409 раньше вопроса о пароле, и ничего не
    записано и не отправлено в headscale."""
    from tests.test_r4_auth import _login
    from tests.test_r4_elev import _elevated

    await _take(api, net, "816", availableRoutes=["10.81.0.0/24"], approvedRoutes=[])
    await _old_machine_settings(api, "816")
    method, path, body, ids = _edits("816")[name]
    h = await _login(api)
    before = await _stored(api)
    for headers in (h, await _elevated(api, h)):
        kwargs = {"headers": headers} if body is None else {"headers": headers, "json": body}
        _taken_reply(await getattr(api, method)(path, **kwargs), *ids)
    assert await _stored(api) == before
    assert net.pushes == 0
    assert not any(c[0] in ("approve_routes", "set_node_tags") for c in net.calls)


async def test_narrowing_and_other_edits_pass_next_to_a_taken_id(api, net):
    from tests.test_r4_auth import _login
    from tests.test_r4_elev import _elevated

    await _take(
        api, net, "817", tags=["tag:db"], availableRoutes=["10.81.0.0/24"],
        approvedRoutes=["10.81.0.0/24"],
    )
    await _old_machine_settings(api, "817")
    h = await _elevated(api, await _login(api))
    # чужое правило с этим id лежит в списке как есть - правка соседних проходит
    other = {"src": {"kind": "node", "value": "801"}, "dst": {"kind": "node", "value": "899"}, "ports": "443"}
    assert (await _put_rules(api, h, [_rule("817"), other])).status_code == 200
    # изменить чужое правило - уже новое правило с этим id
    _taken_reply(await _put_rules(api, h, [_rule("817", "22"), other]), "817")
    # удаление правила, роли, маршрута - сужение, проходит
    assert (await _put_rules(api, h, [other])).status_code == 200
    assert (await api.post("/api/nodes/817/tags", json={"tags": []}, headers=h)).status_code == 200
    assert (await api.post("/api/nodes/817/routes", json={"routes": []}, headers=h)).status_code == 200
    # клиентов чужого шлюза снять можно, добавить нельзя
    async with api.factory() as s:
        await settings_store.set_node_meta(s, "801", exit_via=["817"])
        await s.commit()
    assert (await api.post("/api/nodes/801/meta", json={"exit_via": []}, headers=h)).status_code == 200


async def test_reused_routes_are_not_approved_and_old_approvals_are_revoked_on_accept(api, net):
    """reconcile_approvals до принятия не одобряет новой машине маршруты
    прежней и не пишет учет. При принятии отзываются маршруты, которые панель
    одобряла прежней машине: если headscale держит их на новой, кто их там
    одобрил - не узнать."""
    from app import routing
    from tests.test_r4_auth import _login

    await _take(
        api, net, "818", availableRoutes=["10.81.0.0/24", "10.88.0.0/24"],
        approvedRoutes=["10.88.0.0/24"],
    )
    async with api.factory() as s:
        await settings_store.set_node_meta(s, "818", kind="server")
        await settings_store.set_agent_all(s, {"818": {
            "token": "t" * 32, "routes": ["10.81.0.0/24", "10.88.0.0/24"],
            "panel_approved": ["10.88.0.0/24"],
        }})
        await settings_store.set_routing(s, {"d1": {
            "src_kind": "devices", "src": [], "dst": "10.81.0.0/24", "via": "818",
            "ips": ["10.81.0.0/24"],
        }})
        await s.commit()
        assert await noderefs.prune(s, list(net.nodes.values()), now=T0) == []
        await routing.reconcile_approvals(s, net)
        assert net.nodes["818"]["approvedRoutes"] == ["10.88.0.0/24"]
        assert (await settings_store.get_agent_all(s))["818"]["panel_approved"] == ["10.88.0.0/24"]
    assert not any(c[0] == "approve_routes" for c in net.calls)

    reply = await api.post("/api/nodes/accept", json={"ids": ["818"]}, headers=await _login(api))
    assert reply.status_code == 200, reply.text
    assert net.nodes["818"]["approvedRoutes"] == []
    async with api.factory() as s:
        assert await settings_store.get_routing(s) == {}
        assert not (await settings_store.get_agent_all(s)).get("818", {}).get("routes")
        await routing.reconcile_approvals(s, net)
    assert net.nodes["818"]["approvedRoutes"] == []


async def test_reconnect_of_a_reused_id_moves_nothing(api, net):
    """Переподключение занятого id унесло бы заметку и правила прежней машины
    на новую ноду (через old_id) - отказ до пароля и до ключа подключения."""
    from tests.test_r4_auth import STEP_UP, _login

    await _take(api, net, "819")
    await _old_machine_settings(api, "819")
    before = await _stored(api)
    reply = await api.post(
        "/api/nodes/819/reconnect", json={"os": "linux", **STEP_UP}, headers=await _login(api)
    )
    _taken_reply(reply, "819")
    assert await _stored(api) == before
    assert [c[0] for c in net.calls] == ["get_node"]


@pytest.mark.usefixtures("stepped_up")
async def test_dns_names_and_node_card_skip_a_taken_id(api, net, dns_env, monkeypatch):
    from app import dnsrecords
    from app.api import settings as api_settings
    from app.config import get_settings
    from tests.test_r4_auth import _login

    monkeypatch.setattr(api_settings, "get_client", lambda _: net)
    await _take(api, net, "820")
    await _old_machine_settings(api, "820")
    h = await _login(api)
    old = {"name": "old.mesh.test", "node_id": "820", "ip": "", "enabled": True, "cert": False}
    srv = {"name": "srv.mesh.test", "node_id": "899", "ip": "", "enabled": True, "cert": False}
    # новое имя на занятый id - 409; сохраненное как есть правке не мешает
    _taken_reply(await api.put(
        "/api/hs-info/dns-records", headers=h,
        json={"records": [old, {**old, "name": "new.mesh.test"}]},
    ), "820")
    saved = await api.put("/api/hs-info/dns-records", headers=h, json={"records": [old, srv]})
    assert saved.status_code == 200, saved.text
    # в файл имен идет только имя своей машины
    written = json.loads(open(get_settings().headscale_extra_records_path, encoding="utf-8").read())
    assert {r["name"] for r in written} == {"srv.mesh.test"}
    async with api.factory() as s:
        assert await dnsrecords.sync(s, get_settings(), list(net.nodes.values())) in (True, False)
    written = json.loads(open(get_settings().headscale_extra_records_path, encoding="utf-8").read())
    assert {r["name"] for r in written} == {"srv.mesh.test"}
    rec = {r["name"]: r for r in saved.json()["records"]}
    assert rec["old.mesh.test"]["addresses"] == [] and rec["old.mesh.test"]["note"]

    card = (await api.get("/api/nodes/820", headers=h)).json()
    assert card["reused"] and not card["admin"] and not card["exit_gateway"]
    assert card["kind"] == "device"


async def test_meta_read_failure_after_the_write_rolls_back(session, monkeypatch):
    """Чтение заметок после записи стояло между записью и try: сбой там
    оставлял записанное без пуша."""
    import contextlib

    from app.api import nodes as api_nodes
    from tests.test_r4_fin import _Control, _patch, _set_meta

    hs = _Control([{"id": "6", "ipAddresses": ["100.64.0.6"], "tags": []}])
    _patch(monkeypatch, api_nodes, hs)
    await settings_store.set_node_meta(session, "6", description="было", kind="device")
    real_tracked, real_meta = settings_store.tracked_update, settings_store.get_node_meta
    armed = []

    @contextlib.asynccontextmanager
    async def tracked(s):
        async with real_tracked(s) as written:
            yield written
        armed.append(1)

    async def meta(s):
        if armed and len(armed) == 1:
            armed.append(2)
            raise RuntimeError("сбой чтения")
        return await real_meta(s)

    monkeypatch.setattr(settings_store, "tracked_update", tracked)
    monkeypatch.setattr(settings_store, "get_node_meta", meta)
    with pytest.raises(RuntimeError):
        await _set_meta(session, "6", description="стало")
    assert (await real_meta(session))["6"]["description"] == "было"


# --- массовость: только недавно живые; занятые id по времени не снимаются --------


async def test_old_install_with_dead_refs_is_not_a_mass_event(session):
    """Обновление с 0.31.0: отпечатков нет, в сети 3 ноды, а правила и заметки
    ссылаются еще на 4 давно удаленные. Это не массовое исчезновение: мертвые
    ссылки снимаются, настройки живых нод остаются."""
    from app.models import NodeStatus

    live = [_node(nid, f"100.64.8.{30 + i}", mkey=_hexkey(nid, "c"), created=OLD)
            for i, nid in enumerate(["830", "831", "832"])]
    for n in live:
        session.add(NodeStatus(node_id=n["id"], name=n["givenName"], online=True))
        await settings_store.set_node_meta(session, n["id"], description="живая", admin=True)
    await settings_store.set_acl_rules(session, [_rule(nid) for nid in ("830", "841", "842")])
    for nid in ("841", "842", "843", "844"):
        await settings_store.set_node_meta(session, nid, description="давно удалена")
    await session.commit()

    assert await noderefs.prune(session, live, now=T0) == []
    assert await noderefs.prune(session, live, now=LATER) == ["841", "842", "843", "844"]
    assert await _actions(session, "node_refs_held") == []
    meta = await settings_store.get_node_meta(session)
    assert set(meta) == {"830", "831", "832"}
    assert all(meta[n["id"]] == {"description": "живая", "admin": True} for n in live)
    assert await settings_store.get_acl_rules(session) == [_rule("830")]
    # отпечатки живых запомнены: дальше смена машины на их id будет видна
    assert set((await noderefs.load(session))["fp"]) == {"830", "831", "832"}


async def test_first_upgrade_holds_nodes_that_just_disappeared(session):
    """Истории отпечатков еще нет, но коллектор прошлой версии видел эти ноды
    живыми (таблица статусов): их разом пропавшие ссылки удерживаются."""
    from app.models import NodeStatus

    for nid in ("850", "851", "852", "853", "854"):
        session.add(NodeStatus(node_id=nid, name=f"n{nid}", online=True))
    for nid in ("851", "852", "853", "854"):
        await settings_store.set_node_meta(session, nid, description=f"нода {nid}", admin=True)
    await session.commit()
    nodes = [_node("850", "100.64.8.50", mkey=_hexkey("850", "c"), created=OLD)]
    assert await noderefs.prune(session, nodes, now=T0) == []
    assert await noderefs.prune(session, nodes, now=LATER) == []
    assert set(await settings_store.get_node_meta(session)) == {"851", "852", "853", "854"}
    assert await _actions(session, "node_refs_held") == ["851,852,853,854"]
    # имена запомнены в момент пропажи: статусы коллектор потом стирает
    assert [(x["id"], x["name"]) for x in await noderefs.gone_list(session, nodes)] == [
        (nid, f"n{nid}") for nid in ("851", "852", "853", "854")
    ]


async def test_disappeared_refs_go_but_reused_ids_wait_for_a_decision(session):
    """Занятые другой машиной id снимает только принятие, исчезнувшие - время,
    но не раньше, чем приняты все машины на чужих id."""
    gone = ["861", "862", "863"]
    taken = ["864", "865", "866"]
    await _save_fp(session, {nid: _hexkey(nid, "a") for nid in gone + taken + ["860"]})
    for nid in gone + taken:
        await settings_store.set_node_meta(session, nid, description=f"прежняя {nid}")
    nodes = [_node("860", "100.64.8.60", mkey=_hexkey("860", "a"), created=OLD)] + [
        _node(nid, f"100.64.8.{nid[-2:]}", mkey=_hexkey(nid, "b"), created=NEW) for nid in taken
    ]
    assert await noderefs.prune(session, nodes, now=T0) == []
    # пока есть непринятые машины, недавно живых не снимаем: базу могут вернуть
    assert await noderefs.prune(session, nodes, now=LATER) == []
    assert (await noderefs.accept(session, nodes, taken))[0] == taken
    assert await noderefs.prune(session, nodes, now=LATER + timedelta(minutes=1)) == gone
    assert await _actions(session, "node_refs_held") == []
    assert await settings_store.get_node_meta(session) == {}


async def test_nodes_returning_one_by_one_do_not_erase_the_network(session):
    """База headscale поднята с нуля, машины подключают по одной в минуту: ни
    исчезнувшие, ни занятые настройки не стираются, старую базу можно вернуть."""
    ids = [str(n) for n in range(870, 880)]
    await _save_fp(session, {nid: _hexkey(nid, "a") for nid in ids})
    for nid in ids:
        await settings_store.set_node_meta(session, nid, description=f"нода {nid}", admin=True)
    before = await settings_store.get_node_meta(session)
    nodes: list[dict] = []
    for step in range(40):
        if step < len(ids):
            nid = ids[step]
            nodes.append(_node(nid, f"100.64.8.{nid[-2:]}", mkey=_hexkey(nid, "b"), created=NEW))
        assert await noderefs.prune(session, nodes, now=T0 + timedelta(minutes=step)) == []
    assert await settings_store.get_node_meta(session) == before
    # старая база вернулась - все снова на своих местах, принимать нечего
    old = [_node(nid, f"100.64.8.{nid[-2:]}", mkey=_hexkey(nid, "a"), created=OLD) for nid in ids]
    assert await noderefs.prune(session, old, now=T0 + timedelta(minutes=50)) == []
    assert await noderefs.taken_ids(session, old) == set()
    assert await settings_store.get_node_meta(session) == before
