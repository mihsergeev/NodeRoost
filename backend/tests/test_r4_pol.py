"""Регрессии r4: ссылки на ноды, удаленные мимо панели, и id, занятые другой
машиной; ширина зон split DNS; IPv6 тайлнета в правилах доступа.

Ноды здесь со своими id (6xx и выше), данные синтетические.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app import aclgen, collector, dnsrecords, exitvia, noderefs, policy_apply, settings_store
from app.config import Settings
from app.models import AuditLog

T0 = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
LATER = T0 + noderefs.GONE_GRACE + timedelta(seconds=1)


def _node(nid, ip4, ip6="", mkey="", created="", tags=()):
    n = {"id": nid, "givenName": f"n{nid}", "ipAddresses": [a for a in (ip4, ip6) if a], "tags": list(tags)}
    if mkey:
        n["machineKey"] = f"mkey:{mkey}"
    if created:
        n["createdAt"] = created
    return n


async def _actions(session, action):
    return list(await session.scalars(select(AuditLog.target).where(AuditLog.action == action)))


async def _refs_to(session, nid):
    """Ссылки на ноду, которые оставила бы панель."""
    return nid in noderefs.referenced_ids(
        await settings_store.get_acl_rules(session),
        await settings_store.get_node_meta(session),
        await settings_store.get_routing(session),
        await settings_store.get_agent_all(session),
        await settings_store.get_dns_records(session),
    )


async def _hang_refs(session, nid, via=""):
    await settings_store.set_acl_rules(session, [
        {"src": {"kind": "node", "value": nid}, "dst": {"kind": "servers", "value": ""}, "ports": "*"},
    ])
    await settings_store.set_node_meta(session, nid, description="старая", kind="server", admin=True)
    await settings_store.set_routing(session, {"d1": {"src": [nid], "via": via, "dst": "203.0.113.5", "ips": ["203.0.113.5"]}})
    await settings_store.set_agent_all(session, {nid: {"token": "t" * 32, "routes": ["10.0.0.0/24"]}})
    await settings_store.set_dns_records(session, [{"name": "app.mesh.test", "node_id": nid}])


# --- 1. ссылки на ноды, удаленные мимо панели ---------------------------------


async def test_refs_to_node_deleted_outside_panel_are_cleared_after_grace(session):
    await _hang_refs(session, "609")
    nodes = [_node("601", "100.64.6.1")]

    # первый раз ноды нет - это еще может быть сбой, ничего не снимаем
    assert await noderefs.prune(session, nodes, now=T0) == []
    assert await _refs_to(session, "609")

    assert await noderefs.prune(session, nodes, now=LATER) == ["609"]
    assert not await _refs_to(session, "609")
    assert await settings_store.get_acl_rules(session) == []
    assert "609" not in await settings_store.get_node_meta(session)
    assert await _actions(session, "node_refs_cleanup") == ["609"]

    # повторный проход ничего не снимает и не пишет в журнал заново
    assert await noderefs.prune(session, nodes, now=LATER + timedelta(minutes=10)) == []
    assert await _actions(session, "node_refs_cleanup") == ["609"]


async def test_node_back_in_list_resets_grace(session):
    await _hang_refs(session, "611")
    assert await noderefs.prune(session, [_node("612", "100.64.6.12")], now=T0) == []
    # нода вернулась в ответ - отсчет сброшен
    both = [_node("611", "100.64.6.11"), _node("612", "100.64.6.12")]
    assert await noderefs.prune(session, both, now=T0 + timedelta(minutes=1)) == []
    assert await noderefs.prune(session, [_node("612", "100.64.6.12")], now=LATER) == []
    assert await _refs_to(session, "611")


@pytest.mark.parametrize("nodes", [[], [{"givenName": "без id", "ipAddresses": ["100.64.6.30"]}]])
async def test_empty_or_broken_list_never_clears(session, nodes):
    await _hang_refs(session, "621")
    assert await noderefs.prune(session, nodes, now=T0) == []
    assert await noderefs.prune(session, nodes, now=LATER) == []
    assert await _refs_to(session, "621")
    assert await settings_store.get_raw(session, noderefs.IDENT_KEY) is None


async def test_mass_disappearance_is_held_and_logged_once(session):
    for nid in ("631", "632", "633", "634"):
        await settings_store.set_node_meta(session, nid, description=f"нода {nid}")
    # панель видела эти ноды живыми (отпечатки есть) - исчезли они недавно
    await settings_store.set_raw(session, noderefs.IDENT_KEY, json.dumps({"fp": {
        nid: {"mkey": nid * 2, "created": "2026-01-01T00:00:00+00:00"}
        for nid in ("630", "631", "632", "633", "634")
    }}))
    nodes = [_node("630", "100.64.6.30")]
    assert await noderefs.prune(session, nodes, now=T0) == []
    assert await noderefs.prune(session, nodes, now=LATER) == []
    assert await noderefs.prune(session, nodes, now=LATER + timedelta(minutes=1)) == []
    assert set(await settings_store.get_node_meta(session)) == {"631", "632", "633", "634"}
    assert await _actions(session, "node_refs_held") == ["631,632,633,634"]


async def test_node_waiting_for_reconnect_is_not_cleared(session):
    await settings_store.set_node_meta(session, "641", description="ждет")
    await settings_store.stash_node_meta(session, "n641", {"description": "ждет"}, old_id="641", key_id="9")
    nodes = [_node("640", "100.64.6.40")]
    await noderefs.prune(session, nodes, now=T0)
    assert await noderefs.prune(session, nodes, now=LATER) == []
    assert "641" in await settings_store.get_node_meta(session)


async def test_collector_clears_refs_and_repushes(session_factory, monkeypatch):
    applied = []

    class _Client:
        async def get_nodes(self):
            return [_node("651", "100.64.6.51")]

        async def list_preauthkeys(self):
            return []

    async def _apply(*a, **k):
        applied.append(1)

    async def _false(*a, **k):
        return False

    monkeypatch.setattr(collector, "get_client", lambda _s: _Client())
    monkeypatch.setattr(collector.dnsrecords, "sync", _false)
    monkeypatch.setattr(collector.policy_apply, "reconcile_policy", _false)
    monkeypatch.setattr(collector.policy_apply, "apply_policy", _apply)
    monkeypatch.setattr(noderefs, "GONE_GRACE", timedelta(0))
    async with session_factory() as s:
        await _hang_refs(s, "659")

    settings = Settings(headscale_api_key="k")
    await collector.collect_once(session_factory, settings)
    async with session_factory() as s:
        assert await _refs_to(s, "659")  # первый раз только замечена
    await collector.collect_once(session_factory, settings)
    async with session_factory() as s:
        assert not await _refs_to(s, "659")
    assert applied


# --- 1b. id, который headscale отдал другой машине --------------------------


async def _admin_setup(session, nid, mkey, created):
    await settings_store.set_raw(session, noderefs.IDENT_KEY, json.dumps(
        {"fp": {nid: {"mkey": mkey, "created": created}}}
    ))
    await settings_store.set_node_meta(session, nid, admin=True)
    await settings_store.set_node_meta(session, "699", kind="server")


async def _policy(session, nodes):
    out = await policy_apply.build_policy(session, None, Settings(headscale_api_key="k"), nodes=nodes)
    return json.loads(out)


async def test_reused_id_gets_no_rights_of_the_old_node(session):
    await _admin_setup(session, "661", "aaaa", "2026-01-01T00:00:00+00:00")
    server = _node("699", "100.64.6.99")
    stranger = _node("661", "100.64.6.61", mkey="bbbb", created="2026-12-22T09:00:00Z")
    pol = await _policy(session, [stranger, server])
    assert not any("100.64.6.61" in a["src"] for a in pol["acls"])

    # та же машина (тот же machineKey) - права на месте
    same = _node("661", "100.64.6.61", mkey="AAAA", created="2026-01-01T00:00:00.5Z")
    pol = await _policy(session, [same, server])
    assert any("100.64.6.61" in a["src"] and "100.64.6.99:*" in a["dst"] for a in pol["acls"])


async def test_reused_id_refs_cleared_on_accept_and_fingerprint_updated(session):
    await _admin_setup(session, "662", "aaaa", "2026-01-01T00:00:00+00:00")
    stranger = _node("662", "100.64.6.62", mkey="bbbb", created="2026-12-22T09:00:00Z")
    nodes = [stranger, _node("699", "100.64.6.99")]
    # замечено: права закрыты политикой, хранимое пока на месте
    assert await noderefs.prune(session, nodes, now=T0) == []
    assert (await settings_store.get_node_meta(session))["662"] == {"admin": True}
    assert await _actions(session, "node_id_reused") == ["662"]
    assert (await noderefs.load(session))["fp"]["662"]["mkey"] == "aaaa"
    # по времени ничего не снимается, только «Принять машину»
    assert await noderefs.prune(session, nodes, now=LATER) == []
    assert (await settings_store.get_node_meta(session))["662"] == {"admin": True}
    assert (await noderefs.accept(session, nodes, ["662"]))[0] == ["662"]
    assert "662" not in await settings_store.get_node_meta(session)
    assert (await noderefs.load(session))["fp"]["662"]["mkey"] == "bbbb"
    # новая машина теперь «своя»: ее собственные настройки больше не снимаются
    await settings_store.set_node_meta(session, "662", description="новая")
    assert await noderefs.prune(session, nodes, now=LATER + timedelta(minutes=10)) == []
    assert "662" in await settings_store.get_node_meta(session)


def test_fingerprint_needs_machine_key_and_tolerates_format():
    assert noderefs.stale_ids([_node("1", "100.64.0.1")], {"fp": {"1": {"mkey": "a"}}}) == set()
    saved = {"fp": {"1": {"mkey": "a", "created": "2026-01-01T00:00:00+00:00"}}}
    # тот же ключ в другом регистре и с префиксом - та же машина
    assert noderefs.stale_ids([_node("1", "100.64.0.1", mkey="A")], saved) == set()
    # другой ключ, но то же время регистрации - не считаем чужой машиной
    same_time = _node("1", "100.64.0.1", mkey="b", created="2026-01-01T00:00:00Z")
    assert noderefs.stale_ids([same_time], saved) == set()
    other = _node("1", "100.64.0.1", mkey="b", created="2026-06-01T00:00:00Z")
    assert noderefs.stale_ids([other], saved) == {"1"}


# --- 2. ширина зон split DNS ---------------------------------------------------


@pytest.mark.parametrize("name", ["co.uk", "com.kz", "10.in-addr.arpa", "1.0.0.0.ip6.arpa", "in-addr.arpa"])
def test_record_name_that_takes_over_a_wide_zone_is_rejected(name):
    from app.schemas import DnsRecordIn

    with pytest.raises(ValidationError, match="целиком"):
        DnsRecordIn(name=name, ip="192.0.2.10")


@pytest.mark.parametrize("name", ["nas.lan", "nas.home.arpa", "app.example.com", "nas.office.co.uk"])
def test_ordinary_record_names_still_pass(name):
    from app.schemas import DnsRecordIn

    assert DnsRecordIn(name=name, ip="192.0.2.10").name == name


@pytest.mark.parametrize("base", ["co.uk", "in-addr.arpa", "ip6.arpa"])
def test_too_wide_base_domain_is_rejected(base):
    from app.schemas import DnsUpdateIn

    with pytest.raises(ValidationError, match="слишком широкий"):
        DnsUpdateIn(magic_dns=True, base_domain=base)


def test_ordinary_base_domain_passes():
    from app.schemas import DnsUpdateIn

    assert DnsUpdateIn(magic_dns=True, base_domain="ts.example.com").base_domain == "ts.example.com"


def test_stored_wide_record_gives_no_route_and_old_route_is_removed():
    stored = [{"name": "co.uk", "ip": "192.0.2.10"}, {"name": "nas.lan", "ip": "192.0.2.11"}]
    assert dnsrecords.routes_for_split(stored) == {"lan": []}
    previous = dnsrecords.routes_for_split(stored, include_wide=True)
    assert previous == {"co.uk": [], "lan": []}
    merged = dnsrecords.merge_split_routes(
        {"co.uk": [], "lan": [], "corp.example": ["192.0.2.53"]},
        previous,
        dnsrecords.routes_for_split(stored),
    )
    # маршрут панели на «co.uk» снят, ручной маршрут администратора сохранен
    assert merged == {"lan": [], "corp.example": ["192.0.2.53"]}


def test_wide_zones_in_config_are_reported_not_fatal():
    from app.api.settings import _wide_zones

    split = {".": ["192.0.2.53"], "com": [], "lan": [], "x.ts.lan": [], "corp.example": []}
    assert _wide_zones("ts.lan", split) == [".", "com", "x.ts.lan"]
    assert _wide_zones("co.uk", {}) == ["co.uk"]


# --- 3. IPv6 тайлнета в правилах ------------------------------------------------

V4A, V6A = "100.64.7.1", "fd7a:115c:a1e0::7:1"
V4B, V6B = "100.64.7.2", "fd7a:115c:a1e0::7:2"


def test_node_rule_covers_both_address_families():
    nodes = [_node("701", V4A, V6A), _node("702", V4B, V6B)]
    rules = [{"src": {"kind": "node", "value": "701"}, "dst": {"kind": "node", "value": "702"}, "ports": "22"}]
    pol = json.loads(aclgen.generate_policy(rules, nodes, server_ips=[V4B, V6B]))
    assert pol["acls"] == [
        {"action": "accept", "src": [V4A, V6A], "dst": [f"{V4B}:22", f"{V6B}:22"]}
    ]


def test_mesh_checks_cover_ipv6():
    assert aclgen.touches_mesh("fd7a:115c:a1e0::5")
    assert aclgen.touches_mesh("fd7a:115c:a1e0::/64")
    assert not aclgen.touches_mesh("2001:db8::1")
    assert aclgen.covers_mesh("fd7a:115c:a1e0::/64")
    assert aclgen.covers_mesh(f"{V6A}/128", {V6A})
    assert not aclgen.covers_mesh(f"{V6B}/128", {V6A})


async def test_policy_isolates_devices_and_opens_servers_over_ipv6(session):
    await settings_store.set_node_meta(session, "711", kind="server", exit_gateway=True)
    await settings_store.set_node_meta(session, "712", exit_via=["711"])
    srv = _node("711", V4A, V6A, tags=[exitvia.gateway_tag("711")])
    dev = _node("712", V4B, V6B)
    other = _node("713", "100.64.7.3", "fd7a:115c:a1e0::7:3")
    rules = [
        {"src": {"kind": "node", "value": "712"}, "dst": {"kind": "servers", "value": ""}, "ports": "443"},
        # устройство не бывает назначением - ни по IPv4, ни по IPv6
        {"src": {"kind": "node", "value": "713"}, "dst": {"kind": "node", "value": "712"}, "ports": "*"},
        {"src": {"kind": "any"}, "dst": {"kind": "any"}, "ports": "22"},
    ]
    await settings_store.set_acl_rules(session, rules)
    pol = await _policy(session, [srv, dev, other])
    dsts = [d for a in pol["acls"] for d in a["dst"]]
    assert f"{V4A}:443" in dsts and f"{V6A}:443" in dsts
    assert not any(d.startswith((V4B, V6B, "100.64.7.3", "fd7a:115c:a1e0::7:3")) for d in dsts)
    grant = pol["grants"][0]
    assert grant["src"] == [V4B, V6B] and grant["via"] == [exitvia.gateway_tag("711")]
