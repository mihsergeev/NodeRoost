"""Регрессии аудита 2026-12-20: направления, маршруты зон DNS, роли на устройствах."""

import json
import time
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from app import dnsrecords, routing, settings_store
from app.api import settings as api_settings
from app.config import get_settings
from tests.conftest import ADMIN_PASSWORD


def _stale() -> str:
    return (datetime.now(timezone.utc) - routing.REFRESH_AFTER - timedelta(minutes=1)).isoformat()


async def _age(session, did: str) -> None:
    """Сдвинуть время последнего резолва, чтобы фоновый refresh взял запись снова."""
    cur = await settings_store.get_routing(session)
    cur[did]["resolved_at"] = _stale()
    await settings_store.set_routing(session, cur)


# --- направления: защита от приватного адреса после снятия устаревших ---


async def test_dropped_public_addresses_keep_the_private_switch_guard(session, monkeypatch):
    """Регрессия: через неделю без резолва адреса снимались, и следующий фоновый
    refresh молча принимал приватный адрес угнанного домена - сравнивать было
    не с чем. Теперь смену принимает только кнопка «Обновить»."""
    answer: tuple[list[str], str] = ([], "Name or service not known")

    async def resolve(dst):
        return answer

    monkeypatch.setattr(routing, "resolve_dst", resolve)
    long_ago = (datetime.now(timezone.utc) - routing.STALE_AFTER - timedelta(hours=1)).isoformat()
    await settings_store.set_routing(session, {
        "a": {"src": "1", "dst": "site.example", "via": "21",
              "ips": ["93.184.216.34"], "failing_since": long_ago},
    })
    assert await routing.refresh(session) == ["a"]
    saved = (await settings_store.get_routing(session))["a"]
    assert saved["ips"] == [] and saved["was_public"] is True

    answer = (["10.0.0.5"], "")
    for _ in range(2):  # и повторный фоновый проход не принимает смену
        await _age(session, "a")
        assert await routing.refresh(session) == []
        saved = (await settings_store.get_routing(session))["a"]
        assert saved["ips"] == [] and "внутренний" in saved["error"]

    assert await routing.refresh(session, force=True) == ["a"]
    saved = (await settings_store.get_routing(session))["a"]
    assert saved["ips"] == ["10.0.0.5"] and saved["was_public"] is False


async def test_legacy_dropped_record_without_flag_is_treated_as_public(session, monkeypatch):
    """Запись, у которой адреса сняли до появления флага, узнаем по тексту ошибки."""

    async def internal(dst):
        return ["192.168.1.5"], ""

    monkeypatch.setattr(routing, "resolve_dst", internal)
    await settings_store.set_routing(session, {
        "legacy": {"src": "1", "dst": "old.example", "via": "21", "ips": [],
                   "error": "Name or service not known; адреса сняты: домен не резолвится больше 7 дней",
                   "resolved_at": _stale()},
        "private": {"src": "1", "dst": "nas.example", "via": "21", "ips": [],
                    "was_public": False, "resolved_at": _stale()},
    })
    assert await routing.refresh(session) == ["private"]
    saved = await settings_store.get_routing(session)
    assert saved["legacy"]["ips"] == [] and saved["legacy"]["was_public"] is True
    assert saved["private"]["ips"] == ["192.168.1.5"]
    # текст ошибки сменился, но защита держится на флаге
    await _age(session, "legacy")
    assert await routing.refresh(session) == []


async def test_resolver_timeout_is_an_error_not_an_empty_answer(monkeypatch):
    """Зависший резолвер не должен держать запрос, а пустой текст ошибки refresh
    принял бы за «адресов нет» и снял бы рабочий маршрут."""

    def slow(host, *a, **k):
        time.sleep(0.5)
        return [(2, 1, 6, "", ("203.0.113.7", 0))]

    monkeypatch.setattr(routing, "RESOLVE_TIMEOUT", 0.05)
    monkeypatch.setattr(routing.socket, "getaddrinfo", slow)
    ips, err = await routing.resolve_dst("slow.example")
    assert ips == [] and err


# --- одобрение маршрутов: адреса меша ---


def test_unsafe_route_covers_the_mesh():
    assert routing.unsafe_route("100.64.0.9/32")
    assert routing.unsafe_route("fd7a:115c:a1e0::/64")
    assert routing.unsafe_route("169.254.169.254/32")
    assert not routing.unsafe_route("10.1.0.0/24")


async def test_mesh_route_saved_for_an_agent_is_not_approved(session):
    """Регрессия: сохраненный до проверки маршрут агента на адрес меша одобрялся
    (фильтр отсекал только широкие и машинно-локальные), и нода становилась
    точкой перехвата трафика к соседу. Ранее одобренный панелью - отзывается."""
    nodes = [{
        "id": "1", "tags": ["tag:srv"],
        "availableRoutes": ["100.64.0.9/32", "10.1.0.0/24", "100.64.0.10/32"],
        "approvedRoutes": ["100.64.0.10/32"],
    }]

    class Control:
        async def get_nodes(self):
            return nodes

        async def approve_routes(self, nid, routes):
            nodes[0]["approvedRoutes"] = list(routes)
            return nodes[0]

    await settings_store.set_agent_all(session, {"1": {
        "routes": ["100.64.0.9/32", "10.1.0.0/24", "100.64.0.10/32"],
        "panel_approved": ["100.64.0.10/32"],
    }})
    await routing.reconcile_approvals(session, Control())
    assert nodes[0]["approvedRoutes"] == ["10.1.0.0/24"]


# --- «активно» считается по тем же адресам, что и маршруты ---


def test_direction_is_active_by_normalized_addresses():
    from app.api.routing import _out

    d = {"src": ["1"], "dst": "x", "via": "21", "ips": ["10.0.0.5/24", "100.64.0.9"]}
    nodes = {"21": {"subnetRoutes": ["10.0.0.0/24"]}}
    assert _out("a", d, nodes, {}).active is True


# --- маршруты зон DNS, оставленные без записей ---


class _HS:
    async def get_nodes(self):
        return [{"id": "7", "givenName": "acontrol", "ipAddresses": ["100.100.0.1"]}]


@pytest.fixture
def dns_env(tmp_path, monkeypatch, stepped_up):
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
    monkeypatch.setattr(api_settings, "get_client", lambda _s: _HS())
    monkeypatch.setattr(api_settings, "require_hs", lambda _s: None)
    yield cfg
    get_settings.cache_clear()


async def _login(client):
    r = await client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _split(cfg) -> dict:
    ns = yaml.safe_load(cfg.read_text(encoding="utf-8"))["dns"].get("nameservers") or {}
    return ns.get("split") or {}


async def test_private_zone_route_is_removed_after_its_last_name(client, dns_env):
    """Регрессия: «nas.lan» создавал маршрут lan: [] на всю зону, а после удаления
    имени маршрут оставался навсегда: в следующем вызове он уже не выводился из
    записей и не считался маршрутом панели. Перезапуска удаление по-прежнему не
    стоит, а снимается маршрут при сохранении настроек DNS или вместе с другой
    правкой конфига. Ручные маршруты не трогаются."""
    cfg = dns_env
    flag = cfg.parent.parent / ".restart-request"
    headers = await _login(client)

    async def put(records):
        r = await client.put("/api/hs-info/dns-records", json={"records": records}, headers=headers)
        assert r.status_code == 200, r.text

    await put([{"name": "nas.lan", "node_id": "7"}])
    assert _split(cfg) == {"lan": []}
    flag.unlink()

    await put([])
    assert not flag.exists() and _split(cfg) == {"lan": []}
    await put([])  # и повторная правка не теряет учет
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        assert await dnsrecords.get_kept_routes(s) == ["lan"]

    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    data["dns"]["nameservers"]["split"]["home"] = []  # ручной маршрут админа
    cfg.write_text(yaml.safe_dump(data), encoding="utf-8")
    r = await client.put(
        "/api/hs-info/dns",
        json={"magic_dns": True, "base_domain": "mesh.internal", "nameservers": []},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert _split(cfg) == {"home": []}
    async with factory() as s:
        assert await dnsrecords.get_kept_routes(s) == []

    # Перезапуск нужен и так (новое публичное имя) - оставленная зона уходит заодно.
    await put([{"name": "nas.lan", "node_id": "7"}])
    await put([])
    assert _split(cfg) == {"home": [], "lan": []}
    await put([{"name": "panel.example.com", "node_id": "7"}])
    assert _split(cfg) == {"home": [], "panel.example.com": []}
    async with factory() as s:
        assert await dnsrecords.get_kept_routes(s) == []
    await put([])


def test_kept_private_routes_ignores_manual_and_desired_routes():
    existing = {"lan": [], "home": [], "mesh": [], "legacy": ["100.100.100.100"]}
    previous = {"lan": [], "mesh": []}
    desired = {"mesh": []}
    merged = dnsrecords.merge_split_routes(existing, previous, desired, keep_unused_private=True)
    assert dnsrecords.kept_private_routes(existing, previous, desired, merged) == ["lan", "legacy"]


# --- роль-цель правила на устройстве ---


async def _role_env(client, monkeypatch):
    from app import policy_apply
    from app.api import nodes as api_nodes

    class Control:
        def __init__(self):
            self.nodes = {
                "1220": {"id": "1220", "ipAddresses": ["100.64.12.20"], "tags": ["tag:web1220"]},
                "1221": {"id": "1221", "ipAddresses": ["100.64.12.21"], "tags": []},
                "1222": {"id": "1222", "ipAddresses": ["100.64.12.22"], "tags": ["tag:web1220"]},
            }
            self.policy = {}

        async def get_node(self, nid):
            return self.nodes.get(nid)

        async def get_nodes(self):
            return list(self.nodes.values())

        async def set_node_tags(self, nid, tags):
            assert set(tags) <= self.policy["tagOwners"].keys()
            self.nodes[nid]["tags"] = tags
            return self.nodes[nid]

        async def set_policy(self, policy):
            assert policy_apply._write_lock.locked()
            self.policy = json.loads(policy)

    hs = Control()
    monkeypatch.setattr(api_nodes, "get_client", lambda _: hs)
    monkeypatch.setattr(api_nodes, "require_hs", lambda _: None)
    return hs, await _login(client)


@pytest.mark.usefixtures("stepped_up")
async def test_role_targeted_by_rules_cannot_land_on_a_device(client, monkeypatch):
    """Регрессия: роль-цель правила, выданная устройству (или сервер с ролью,
    переведенный в устройства), выпадала из целей, и правила «-> tag:web»
    молча переставали работать для всех серверов. При сохранении правил это
    ловилось, при правке ролей и типа - нет."""
    hs, headers = await _role_env(client, monkeypatch)
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        saved_rules = await settings_store.get_acl_rules(s)
        await settings_store.set_node_meta(s, "1221", kind="device")
        await settings_store.set_acl_rules(s, [{
            "src": {"kind": "node", "value": "1221"},
            "dst": {"kind": "tag", "value": "web1220"},
            "ports": "443",
        }])
    try:
        given = await client.post("/api/nodes/1221/tags", headers=headers, json={"tags": ["web1220"]})
        assert given.status_code == 409, given.text
        assert "web1220" in given.json()["detail"]
        assert hs.nodes["1221"]["tags"] == []

        demoted = await client.post("/api/nodes/1222/meta", headers=headers, json={"kind": "device"})
        assert demoted.status_code == 409, demoted.text
        async with factory() as s:
            assert (await settings_store.get_node_meta(s)).get("1222", {}).get("kind") != "device"

        # роль, на которую правила не ссылаются, устройству дать можно
        other = await client.post("/api/nodes/1221/tags", headers=headers, json={"tags": ["other1220"]})
        assert other.status_code == 200, other.text
        assert hs.nodes["1221"]["tags"] == ["tag:other1220"]
    finally:
        async with factory() as s:
            await settings_store.set_acl_rules(s, saved_rules)
            for nid in ("1220", "1221", "1222"):
                await settings_store.clear_node_meta(s, nid)
