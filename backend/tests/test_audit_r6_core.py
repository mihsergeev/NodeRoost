"""Регрессии шестого аудита: алерты, чистка ссылок, переподключение (0.38.0)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import select

from app import alerts, collector, exitvia, noderefs, policy_apply, routing, sessions, settings_store
from app.config import Settings
from app.hs_client import HeadscaleError
from app.models import AuditLog, NodeStatus
from tests.test_access_terms import _HS, _rule
from tests.test_access_terms import _node as _net_node
from tests.test_audit_r5 import _machine, _nothing, channel, net  # noqa: F401
from tests.test_r4_auth import STEP_UP, _login, api  # noqa: F401


def _ago(minutes):
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


# --- алерты -------------------------------------------------------------------


async def test_node_blink_is_not_an_agent_recovery(session, channel):  # noqa: F811
    channel.down = False
    st = Settings(agent_silent_minutes=10)
    row = NodeStatus(node_id="1", name="db", online=True, changed_at=_ago(600))
    session.add(row)
    await session.commit()
    dead = _ago(120).isoformat()

    async def tick(online=True, changed=None):
        if changed is not None:
            row.online, row.changed_at = online, _ago(changed)
            await session.commit()
        await alerts.reconcile_agents(
            session, st, {"1": {"last_poll": dead, "last_applied": dead}}, {"1": "db"},
            {"1": online})

    await tick()
    await tick(False, 5)
    await tick(True, 0)
    await tick(True, 11)
    assert len(channel.got) == 1 and "не забирает" in channel.got[0]
    dead = _ago(0).isoformat()
    await tick()
    assert len(channel.got) == 2 and "снова забирает" in channel.got[1]


async def test_expiring_keys_make_one_message(session, channel, monkeypatch):  # noqa: F811
    tries = []
    send = alerts.send_alert

    async def counted(*args, **kw):
        tries.append(args[1])
        return await send(*args, **kw)

    monkeypatch.setattr(alerts, "send_alert", counted)
    nodes = []
    for i in range(6):
        session.add(NodeStatus(node_id=str(i), name=f"n{i}", online=True, changed_at=_ago(5)))
        nodes.append({"id": str(i), "name": f"n{i}",
                      "expiry": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()})
    await session.commit()
    st = Settings(key_expiry_warn_days=7)
    await collector._check_key_expiry(session, st, nodes)
    assert len(tries) == 1  # канал молчит: одна попытка за цикл, а не на каждую ноду
    channel.down = False
    for _ in range(2):
        await collector._check_key_expiry(session, st, nodes)
    assert len(channel.got) == 1 and "n0 (через 2 дн.)" in channel.got[0]


async def test_failed_cut_is_logged_when_connections_come_in_portions(session):
    sessions._asked.clear()
    inp = SimpleNamespace(nodes=[])
    stuck, other = ("7", 22), ("8", 80)
    for minute in range(6):
        now, portion = ({stuck}, {stuck}) if minute % 2 == 0 else (set(), {other})
        await sessions._record(session, inp, "1", now, portion)
    acts = [a.action for a in await session.scalars(select(AuditLog))]
    assert acts == ["session_cut", "session_cut_failed"]
    # соединение пришло в порции и больше не лишнее - счет сначала
    await sessions._record(session, inp, "1", set(), {stuck})
    assert not sessions._asked.get("1")


# --- потеря базы headscale ------------------------------------------------------


async def test_mass_loss_counts_nodes_without_settings(session_factory, monkeypatch, channel):  # noqa: F811
    hs = _HS()
    hs.nodes = [_machine(i) for i in range(11, 21)]
    monkeypatch.setattr(collector, "get_client", lambda _s: hs)
    monkeypatch.setattr(collector.dnsrecords, "sync", _nothing)
    monkeypatch.setattr(policy_apply, "apply_policy", _nothing)
    monkeypatch.setattr(policy_apply, "reconcile_policy", _nothing)
    hs.set_node_tags = None  # тег шлюза в этом сценарии уже на месте
    hs.nodes[4]["tags"] = [exitvia.gateway_tag("15")]
    st = Settings(headscale_api_key="k")
    async with session_factory() as s:
        await settings_store.set_node_meta(s, "15", kind="server", exit_gateway=True)
        await settings_store.set_node_meta(s, "16", kind="device", exit_via=["15"], force_exit="15")
        await settings_store.set_acl_rules(s, [_rule(src="16", dst="18")])
    await collector.collect_once(session_factory, st)
    hs.nodes = [_machine(1, key=777, created="2026-12-20T00:00:00Z")]
    await collector.collect_once(session_factory, st)
    async with session_factory() as s:
        await noderefs.prune(s, hs.nodes, now=datetime.now(timezone.utc) + timedelta(minutes=6))
        meta = await settings_store.get_node_meta(s)
        assert meta["16"]["force_exit"] == "15"
        assert await settings_store.get_acl_rules(s)
        assert (await noderefs.load(s))["held"] == ["15", "16", "18"]


async def test_collector_returns_a_lost_gateway_tag(session_factory, monkeypatch, channel):  # noqa: F811
    hs = _HS()
    hs.nodes = [{**_machine(i), "tags": ["tag:prod"]} for i in range(1, 4)]

    async def set_tags(nid, tags):
        node = next(n for n in hs.nodes if n["id"] == nid)
        node["tags"] = tags
        return node

    hs.set_node_tags = set_tags
    monkeypatch.setattr(collector, "get_client", lambda _s: hs)
    monkeypatch.setattr(collector.dnsrecords, "sync", _nothing)
    monkeypatch.setattr(policy_apply, "declare_tags", _nothing)
    monkeypatch.setattr(policy_apply, "apply_policy", _nothing)
    monkeypatch.setattr(policy_apply, "reconcile_policy", _nothing)
    async with session_factory() as s:
        await settings_store.set_node_meta(s, "2", kind="server", exit_gateway=True)
    await collector.collect_once(session_factory, Settings(headscale_api_key="k"))
    assert [n["tags"] for n in hs.nodes] == [
        ["tag:prod"], ["tag:prod", exitvia.gateway_tag("2")], ["tag:prod"]]


# --- переподключение ------------------------------------------------------------


def _reconnectable(net, monkeypatch):  # noqa: F811
    issued = []

    async def key(*_a, **_k):
        issued.append(f"k{101 + len(issued)}")
        return {"id": issued[-1], "key": issued[-1], "createdAt": "2026-12-24T10:00:00.123Z"}

    async def delete(nid):
        net.nodes[:] = [n for n in net.nodes if n["id"] != nid]

    monkeypatch.setattr(net, "create_preauthkey", key, raising=False)
    monkeypatch.setattr(net, "delete_node", delete, raising=False)
    return issued


async def test_second_reconnect_before_the_transfer_keeps_settings(api, net, monkeypatch):  # noqa: F811
    h = await _login(api)
    _reconnectable(net, monkeypatch)
    async with api.factory() as s:
        await settings_store.set_acl_rules(s, [_rule(src="1", dst="2")])
        await settings_store.set_node_meta(s, "2", description="база", kind="server", admin=True)
        await noderefs.prune(s, net.nodes)
    for old, new, key in (("2", "6", "k101"), ("6", "7", "k102")):
        r = await api.post(f"/api/nodes/{old}/reconnect", headers=h, json={"os": "linux", **STEP_UP})
        assert r.status_code == 200, r.text
        net.nodes.append(_net_node(new, f"100.64.0.{new}", "db", ["tag:prod"], preAuthKey={"id": key}))
    async with api.factory() as s:
        now = datetime.now(timezone.utc)
        for m in (0, 6):
            await noderefs.prune(s, net.nodes, now=now + timedelta(minutes=m))
            await settings_store.claim_pending_meta(s, net.nodes)
        rules = await settings_store.get_acl_rules(s)
        assert rules[0]["dst"]["value"] == "7"
        assert (await settings_store.get_node_meta(s))["7"]["description"] == "база"


async def test_settings_do_not_go_to_a_key_with_the_same_number(session, net):  # noqa: F811
    """База headscale поднята заново: номера ключей снова с единицы."""
    await settings_store.set_node_meta(session, "19", description="ноут", kind="device", admin=True)
    until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    await settings_store.stash_node_meta(
        session, "boss", {"admin": True}, old_id="19", key_id="3", until=until,
        key_created="2026-12-24T10:00:00.5Z")

    def guest(created):
        return [{**_machine(2, key=999), "givenName": "guest", "tags": [],
                 "preAuthKey": {"id": "3", "createdAt": created}}]

    assert await settings_store.claim_pending_meta(session, guest("2026-12-24T18:00:00Z")) == 0
    assert "2" not in await settings_store.get_node_meta(session)
    assert await settings_store.claim_pending_meta(session, guest("2026-12-24T10:00:00.498Z")) == 1


async def test_reconnect_with_unknown_outcome_can_be_repeated(api, net, monkeypatch):  # noqa: F811
    h = await _login(api)
    issued = _reconnectable(net, monkeypatch)
    dead = {"v": False}
    real_get, real_delete = net.get_node, net.delete_node

    async def get_node(nid):
        if dead["v"]:
            raise HeadscaleError("headscale недоступен")
        return await real_get(nid)

    async def delete(nid):
        await real_delete(nid)
        dead["v"] = True
        raise HeadscaleError("headscale недоступен")

    monkeypatch.setattr(net, "get_node", get_node)
    monkeypatch.setattr(net, "delete_node", delete)
    body = {"os": "linux", **STEP_UP}
    r = await api.post("/api/nodes/2/reconnect", headers=h, json=body)
    assert r.status_code == 502, r.text
    dead["v"] = False
    monkeypatch.setattr(net, "delete_node", real_delete)
    r = await api.post("/api/nodes/2/reconnect", headers=h, json=body)
    assert r.status_code == 200 and issued[-1] in r.json()["script"]


async def test_refused_reconnect_leaves_nothing_pending(api, net, monkeypatch):  # noqa: F811
    h = await _login(api)
    _reconnectable(net, monkeypatch)

    async def refuse(_nid):
        raise HeadscaleError("не вышло")

    monkeypatch.setattr(net, "delete_node", refuse)
    r = await api.post("/api/nodes/2/reconnect", headers=h, json={"os": "linux", **STEP_UP})
    assert r.status_code == 502, r.text
    async with api.factory() as s:
        assert not await settings_store.waiting_ids(s)
        # и ключ с ролями ноды, которого никто не видел, не остается рабочим
        assert not await settings_store.list_invites(s) and len(net.deleted_keys) == 1


async def test_reconnect_of_the_only_node_is_not_a_lost_database(api, net, monkeypatch):  # noqa: F811
    from app.models import NodeMetricSample

    h = await _login(api)
    _reconnectable(net, monkeypatch)
    net.nodes[:] = net.nodes[:1]
    async with api.factory() as s:
        s.add(NodeMetricSample(total=1, online=1))
        await s.commit()
    r = await api.post("/api/nodes/1/reconnect", headers=h, json={"os": "linux", **STEP_UP})
    assert r.status_code == 200, r.text
    assert not await collector._had_nodes(api.factory)


# --- маршруты и журнал ------------------------------------------------------------


async def test_ticked_direction_route_goes_with_the_direction(api, net):  # noqa: F811
    h = await _login(api)
    net.nodes[3].update(availableRoutes=["8.8.4.4/32"], approvedRoutes=[])
    async with api.factory() as s:
        await settings_store.set_routing(s, {"d1": {
            "src": ["1"], "src_kind": "node", "via": "4", "dst": "8.8.4.4", "ips": ["8.8.4.4"],
            "ports": "443"}})
    r = await api.post("/api/nodes/4/routes", headers=h, json={"routes": ["8.8.4.4/32"], **STEP_UP})
    assert r.status_code == 200, r.text
    async with api.factory() as s:
        await routing.reconcile_approvals(s, net)
        assert net.nodes[3]["approvedRoutes"] == ["8.8.4.4/32"]
        await settings_store.set_routing(s, {})
        await routing.reconcile_approvals(s, net)
    assert not net.nodes[3]["approvedRoutes"]


async def test_journal_names_what_changed_on_the_card(api, net):  # noqa: F811
    h = await _login(api)
    for body in ({"admin": True}, {"muted": True, "description": "секретный текст"}, {"admin": False}):
        r = await api.post("/api/nodes/1/meta", headers=h, json={**body, **STEP_UP})
        assert r.status_code == 200, r.text
    async with api.factory() as s:
        rows = [a.detail for a in await s.scalars(
            select(AuditLog).where(AuditLog.action == "node_meta").order_by(AuditLog.id))]
    assert rows == ["admin=on", "description, muted=on", "admin=off"]
