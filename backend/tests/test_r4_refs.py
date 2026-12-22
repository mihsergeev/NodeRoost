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


# --- id, занятые другой машиной: GONE_GRACE, массовое событие, снимок ---------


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
    assert await _actions(session, "node_refs_held") == [",".join(ids)]
    # права прежних машин в политике по-прежнему закрыты
    assert noderefs.stale_ids(nodes, await noderefs.load(session)) == set(ids)
    # перенос отложенных настроек на такие id ждет решения
    assert await noderefs.claim_blocked(session, nodes) == set(ids)


async def test_settings_given_to_the_new_machine_after_detection_survive(session):
    await _save_fp(session, {"711": "aaaa"})
    await settings_store.set_acl_rules(session, [_rule("711")])
    await settings_store.set_node_meta(session, "711", description="старая", admin=True)
    await settings_store.set_node_meta(session, "799", kind="server")
    await settings_store.set_agent_all(session, {"711": {"token": "t" * 32, "routes": ["10.7.0.0/24"]}})
    await settings_store.set_dns_records(session, [{"name": "old.mesh.test", "node_id": "711"}])
    server = _node("799", "100.64.7.99")
    stranger = _node("711", "100.64.7.11", mkey="bbbb", created=NEW)

    assert await noderefs.prune(session, [stranger, server], now=T0) == []
    # администратор настраивает новую машину, пока старое еще не снято
    await settings_store.set_acl_rules(session, [_rule("711"), _rule("711", "22")])
    await settings_store.set_node_meta(session, "711", description="новая")
    await settings_store.set_dns_records(session, [
        {"name": "old.mesh.test", "node_id": "711"}, {"name": "new.mesh.test", "node_id": "711"},
    ])
    # до снятия политика не выдает за этим id ничего
    pol = json.loads(await policy_apply.build_policy(
        session, None, Settings(headscale_api_key="k"), nodes=[stranger, server]
    ))
    assert not any("100.64.7.11" in a["src"] for a in pol["acls"])

    assert await noderefs.prune(session, [stranger, server], now=LATER) == ["711"]
    assert await settings_store.get_acl_rules(session) == [_rule("711", "22")]
    assert (await settings_store.get_node_meta(session))["711"] == {"description": "новая"}
    assert "711" not in await settings_store.get_agent_all(session)
    assert [r["name"] for r in await settings_store.get_dns_records(session)] == ["new.mesh.test"]
    assert await _actions(session, "node_refs_cleanup") == ["711"]
    pol = json.loads(await policy_apply.build_policy(
        session, None, Settings(headscale_api_key="k"), nodes=[stranger, server]
    ))
    assert any("100.64.7.11" in a["src"] and "100.64.7.99:22" in a["dst"] for a in pol["acls"])
    assert not any("100.64.7.11" in a["src"] and "100.64.7.99:*" in a["dst"] for a in pol["acls"])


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

    assert await noderefs.prune(session, nodes, now=LATER) == ["722"]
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
