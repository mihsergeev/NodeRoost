"""Регрессии r4 по ревью: ссылки на ноды и переиспользованные id, широкие
DNS-зоны, ключ API панели в режиме v0.

Ноды здесь со своими id (7xx и выше), данные синтетические.
"""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from app import hs_client
from app.config import Settings
from app.hs_client import HeadscaleClient, HeadscaleError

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
