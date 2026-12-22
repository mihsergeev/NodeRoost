"""Регрессии аудита 2026-12-21 (r3): тип ноды, правила, пустой ответ headscale,
имена DNS, регистр ролей, резолвер меша, ссылки на подключение.

База в фикстуре client общая для всех тестов процесса, поэтому здесь свои id
нод (3xx), а правила и DNS-записи возвращаются как были.
"""

import asyncio
import json

import pytest
from pydantic import ValidationError

from app import policy_apply, settings_store
from tests.conftest import ADMIN_PASSWORD


async def _headers(client):
    r = await client.post(
        "/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


class _Control:
    """headscale в памяти: ноды, теги и последняя запушенная политика."""

    def __init__(self, nodes):
        self.nodes = {n["id"]: n for n in nodes}
        self.policy = {}
        self.pushes = 0
        self.lose_push_response = None

    async def get_node(self, nid):
        return self.nodes.get(nid)

    async def get_nodes(self):
        return list(self.nodes.values())

    async def set_node_tags(self, nid, tags):
        assert set(tags) <= self.policy["tagOwners"].keys()
        self.nodes[nid]["tags"] = tags
        return self.nodes[nid]

    async def set_policy(self, policy):
        from app.hs_client import HeadscaleError

        self.policy = json.loads(policy)
        self.pushes += 1
        if self.pushes == self.lose_push_response:
            raise HeadscaleError("ответ Headscale потерян после записи")


async def _control(client, monkeypatch, nodes):
    from app.api import nodes as api_nodes

    hs = _Control(nodes)
    monkeypatch.setattr(api_nodes, "get_client", lambda _: hs)
    monkeypatch.setattr(api_nodes, "require_hs", lambda _: None)
    return hs, await _headers(client)


def _dst_entries(policy: dict) -> list[str]:
    return [d for acl in policy.get("acls", []) for d in acl.get("dst", [])]


# --- 1. роль не делает авто-устройство сервером ------------------------------


@pytest.mark.usefixtures("stepped_up")
async def test_role_keeps_auto_device_a_device(client, monkeypatch):
    hs, headers = await _control(client, monkeypatch, [
        {"id": "301", "ipAddresses": ["100.64.3.1"], "tags": []},
        {"id": "302", "ipAddresses": ["100.64.3.2"], "tags": ["tag:servers"]},
        {"id": "303", "ipAddresses": ["100.64.3.3"], "tags": []},
    ])
    admin = await client.post("/api/nodes/303/meta", headers=headers, json={"admin": True, "password": ADMIN_PASSWORD})
    assert admin.status_code == 200, admin.text

    r = await client.post("/api/nodes/301/tags", headers=headers, json={"tags": ["web"]})
    assert r.status_code == 200, r.text
    assert r.json()["kind"] == "device"
    assert hs.nodes["301"]["tags"] == ["tag:web"]
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        assert (await settings_store.get_node_meta(s))["301"]["kind"] == "device"
    # admin-устройство получает «*» только к серверам: к этой ноде - нет
    assert any(d.startswith("100.64.3.2:") for d in _dst_entries(hs.policy))
    assert not any(d.startswith("100.64.3.1:") for d in _dst_entries(hs.policy))


@pytest.mark.usefixtures("stepped_up")
async def test_pinned_device_kind_rolls_back_with_tags(client, monkeypatch):
    hs, headers = await _control(client, monkeypatch, [
        {"id": "304", "ipAddresses": ["100.64.3.4"], "tags": []},
    ])
    hs.lose_push_response = hs.pushes + 2  # объявление прошло, итоговый ACL потерян
    r = await client.post("/api/nodes/304/tags", headers=headers, json={"tags": ["web"]})
    assert r.status_code == 502, r.text
    # роль снята (остается служебный маркер: последний тег headscale не снимает)
    assert "tag:web" not in hs.nodes["304"]["tags"]
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        assert "kind" not in ((await settings_store.get_node_meta(s)).get("304") or {})


@pytest.mark.usefixtures("stepped_up")
async def test_explicit_server_kind_is_not_pinned(client, monkeypatch):
    hs, headers = await _control(client, monkeypatch, [
        {"id": "305", "ipAddresses": ["100.64.3.5"], "tags": []},
    ])
    srv = await client.post("/api/nodes/305/meta", headers=headers, json={"kind": "server"})
    assert srv.status_code == 200, srv.text
    r = await client.post("/api/nodes/305/tags", headers=headers, json={"tags": ["web"]})
    assert r.status_code == 200 and r.json()["kind"] == "server", r.text


# --- 2. смена типа на «устройство» не выключает правила «-> нода» молча -------


async def test_meta_refuses_device_kind_for_rule_target(client, monkeypatch):
    hs, headers = await _control(client, monkeypatch, [
        {"id": "311", "ipAddresses": ["100.64.3.11"], "tags": ["tag:servers"]},
        {"id": "312", "ipAddresses": ["100.64.3.12"], "tags": []},
    ])
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        before = await settings_store.get_acl_rules(s)
        await settings_store.set_acl_rules(s, [{
            "src": {"kind": "node", "value": "312"},
            "dst": {"kind": "node", "value": "311"},
            "ports": "22",
        }])
    try:
        r = await client.post("/api/nodes/311/meta", headers=headers, json={"kind": "device"})
        assert r.status_code == 400, r.text
        assert "Доступах" in r.json()["detail"]
        # правило на устройство-источник смену типа не блокирует
        ok = await client.post("/api/nodes/312/meta", headers=headers, json={"kind": "device"})
        assert ok.status_code == 200, ok.text
    finally:
        async with factory() as s:
            await settings_store.set_acl_rules(s, before)


# --- 3. пустой список нод при живой конфигурации не пушится -------------------


class _EmptyHs:
    def __init__(self):
        self.pushed = []

    async def get_nodes(self):
        return []

    async def set_policy(self, policy):
        self.pushed.append(policy)


async def test_empty_node_list_does_not_push_a_broken_policy(session):
    from app.config import Settings

    hs = _EmptyHs()
    await settings_store.set_node_meta(session, "7", description="сервер")
    assert await policy_apply.build_policy(session, hs, Settings()) is None
    assert await policy_apply.push_policy(session, hs, Settings())
    assert hs.pushed == []


async def test_empty_network_without_node_refs_still_builds(session):
    from app.config import Settings

    await settings_store.set_acl_rules(session, [{
        "src": {"kind": "tag", "value": "tag:a"},
        "dst": {"kind": "tag", "value": "tag:b"},
        "ports": "*",
    }])
    assert await policy_apply.build_policy(session, _EmptyHs(), Settings()) is not None


# --- 4. переименование не занимает имя DNS-записи панели ---------------------


@pytest.mark.usefixtures("stepped_up")
async def test_rename_refuses_name_of_panel_dns_record(client, monkeypatch, tmp_path):
    from app.api import nodes as api_nodes
    from app.config import get_settings

    cfg = tmp_path / "config.yaml"
    cfg.write_text("dns:\n  magic_dns: true\n  base_domain: mesh.internal\n", encoding="utf-8")
    monkeypatch.setenv("NODEROOST_HEADSCALE_CONFIG_PATH", str(cfg))
    get_settings.cache_clear()
    renamed = []

    class _HS:
        async def get_nodes(self):
            return [{"id": "321", "givenName": "old"}]

        async def rename_node(self, node_id, name):
            renamed.append(name)
            return {"id": node_id, "givenName": name}

    monkeypatch.setattr(api_nodes, "get_client", lambda _s: _HS())
    monkeypatch.setattr(api_nodes, "require_hs", lambda _s: None)
    headers = await _headers(client)
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        before = await settings_store.get_dns_records(s)
        await settings_store.set_dns_records(s, [{
            "name": "nas.mesh.internal", "node_id": "", "ip": "192.168.1.10",
            "enabled": True, "cert": False,
        }])
    try:
        r = await client.post("/api/nodes/321/rename", headers=headers, json={"name": "NAS"})
        assert r.status_code == 409, r.text
        assert "nas.mesh.internal" in r.json()["detail"]
        assert renamed == []
        ok = await client.post("/api/nodes/321/rename", headers=headers, json={"name": "nas2"})
        assert ok.status_code == 200, ok.text
        assert renamed == ["nas2"]
    finally:
        async with factory() as s:
            await settings_store.set_dns_records(s, before)
        get_settings.cache_clear()


# --- 5. роль в правиле приводится к нижнему регистру --------------------------


def test_acl_role_selector_is_lowercased():
    from app.schemas import AclSelector

    assert AclSelector(kind="tag", value="Web").value == "web"
    assert AclSelector(kind="tag", value=" tag:Web-1 ").value == "tag:web-1"
    assert AclSelector(kind="node", value="12").value == "12"  # прочее не трогаем


# --- 6. резолвер меша не годится во внешние DNS-серверы ----------------------


@pytest.mark.parametrize("ns", ["100.100.100.100", "fd7a:115c:a1e0::53"])
def test_dns_refuses_mesh_resolver_as_global_nameserver(ns):
    from app.schemas import DnsUpdateIn

    with pytest.raises(ValidationError):
        DnsUpdateIn(nameservers=["1.1.1.1", ns], override_local_dns=True)
    assert DnsUpdateIn(nameservers=["1.1.1.1"]).nameservers == ["1.1.1.1"]


# --- 7. одновременные ссылки на подключение не теряют друг друга --------------


async def test_concurrent_join_links_are_all_kept(session_factory):
    from datetime import datetime, timedelta, timezone

    exp = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    async def save(token):
        async with session_factory() as s:
            await settings_store.save_join_script(s, token, "echo hi", "linux", exp)

    await asyncio.gather(*(save(f"tok{i}") for i in range(5)))
    async with session_factory() as s:
        data = json.loads(await settings_store.get_raw(s, settings_store.JOIN_KEY))
    assert set(data) == {f"tok{i}" for i in range(5)}
