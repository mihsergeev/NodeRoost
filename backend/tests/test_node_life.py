"""Жизнь ноды целиком - через API и коллектор: закрытое окно, повторное приглашение,
первая минута после подключения, брошенное переподключение, снятый агент."""
import copy
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import access_expiry, alerts, collector, enrollkind, noderefs, policy_apply, settings_store
from app.hs_client import HeadscaleClient, HeadscaleError
from tests.conftest import ADMIN_PASSWORD

PW = {"password": ADMIN_PASSWORD}


class Hs:
    def __init__(self):
        self.nodes, self.keys, self.policy, self.seq, self.down = {}, {}, "", 0, False
        self.kseq = 0

    def _up(self):
        if self.down:
            raise HeadscaleError("headscale недоступен")

    async def ensure_user(self, name):
        self._up()
        return {"id": "1", "name": name}

    async def create_preauthkey(self, user_id, acl_tags=None, **kw):
        self._up()
        self.kseq += 1
        kid = str(self.kseq)
        self.keys[kid] = {"id": kid, "key": f"k-{kid}", "used": False, "tags": list(acl_tags or []),
                          "createdAt": datetime.now(timezone.utc).isoformat()}
        return dict(self.keys[kid])

    async def list_preauthkeys(self):
        self._up()
        return copy.deepcopy(list(self.keys.values()))

    async def delete_preauthkey(self, kid):
        self._up()
        self.keys.pop(kid, None)

    async def get_nodes(self):
        self._up()
        return copy.deepcopy(list(self.nodes.values()))

    async def get_node(self, nid):
        self._up()
        if str(nid) not in self.nodes:
            raise HeadscaleError("node not found", status_code=404)
        return copy.deepcopy(self.nodes[str(nid)])

    async def delete_node(self, nid):
        self._up()
        if str(nid) not in self.nodes:
            raise HeadscaleError("node not found", status_code=404)
        self.nodes.pop(str(nid))

    async def expire_node(self, nid):
        self._up()
        self.nodes[nid]["expiry"] = datetime.now(timezone.utc).isoformat()
        return copy.deepcopy(self.nodes[nid])

    async def rename_node(self, nid, name):
        self._up()
        self.nodes[nid]["givenName"] = name
        return copy.deepcopy(self.nodes[nid])

    async def set_node_tags(self, nid, tags):
        self._up()
        owners = json.loads(self.policy or "{}").get("tagOwners") or {}
        for t in tags:
            if t not in owners:
                raise HeadscaleError(f"tag {t} not permitted")
        self.nodes[nid]["tags"] = list(tags)
        return copy.deepcopy(self.nodes[nid])

    async def approve_routes(self, nid, routes):
        self._up()
        self.nodes[nid]["approvedRoutes"] = list(routes)
        return copy.deepcopy(self.nodes[nid])

    async def get_policy(self):
        self._up()
        return {"policy": self.policy}

    async def set_policy(self, policy):
        self._up()
        self.policy = policy
        return {"policy": policy}

    # --- что делает человек на машине
    def join(self, kid, name, mkey):
        """Машина выполнила скрипт. Уже знакомая - прилипает к своей записи."""
        key = self.keys.get(kid)
        if not key or key["used"]:
            return None
        key["used"] = True
        pak = {"id": kid, "createdAt": key["createdAt"]}
        for n in self.nodes.values():
            if n["machineKey"] == mkey:
                # как headscale 0.29: роли новый вход берет из ключа
                n.update(preAuthKey=pak, name=name, online=True, expiry=None, tags=list(key["tags"]))
                return n["id"]
        self.seq += 1
        nid = str(self.seq)
        given = name
        while given in {n["givenName"] for n in self.nodes.values()}:
            given = f"{given}-1"
        self.nodes[nid] = {
            "id": nid, "name": name, "givenName": given, "online": True, "machineKey": mkey,
            "createdAt": datetime.now(timezone.utc).isoformat(), "preAuthKey": pak,
            "ipAddresses": [f"100.64.0.{self.seq}"], "tags": list(key["tags"]),
            "availableRoutes": [], "approvedRoutes": [],
        }
        return nid


@pytest.fixture
async def world(client, monkeypatch):
    from types import SimpleNamespace

    from app.api import agent, enroll, nodes, policy, routing
    from app.api import settings as aset

    hs = Hs()
    st = enroll.get_settings()
    monkeypatch.setattr(st, "headscale_api_key", "k", raising=False)
    monkeypatch.setattr(st, "headscale_server_url", "https://hs.example.test", raising=False)
    monkeypatch.setattr(st, "node_down_misses", 1, raising=False)
    for m in (agent, enroll, nodes, policy, routing, aset, collector, access_expiry):
        monkeypatch.setattr(m, "get_client", lambda _s: hs)
    monkeypatch.setattr(collector, "_last_key_prune", None)
    monkeypatch.setattr(alerts, "_down_streak", {})
    monkeypatch.setattr(alerts, "_hs_up", None)
    monkeypatch.setattr(alerts, "_hs_fail_streak", 0)
    monkeypatch.setattr(alerts, "_agent_silent", set())
    monkeypatch.setattr(alerts, "_agent_maybe", set())
    monkeypatch.setattr(alerts, "_silent_loaded", False)

    async def nosync(*a, **k):
        return False

    monkeypatch.setattr(collector.dnsrecords, "sync", nosync)
    sent = []

    async def send(cfg, text, link=None, **k):
        sent.append(text)
        return []

    monkeypatch.setattr(alerts, "send_alert", send)
    r = await client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    client.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
    factory = client._transport.app.state.session_factory

    async def tick():
        await collector.collect_once(factory, st)
        await access_expiry.expire_due(factory, st)

    async def invite(name, kind):
        r = await client.post("/api/enroll", json={"name": name, "os": "linux", "kind": kind, **PW})
        assert r.status_code == 200, r.text
        return r.json()["key_id"]

    async def kinds():
        return {n["name"]: n["kind"] for n in (await client.get("/api/nodes")).json()}

    async def rules():
        return (await client.get("/api/policy/rules")).json()

    async def put(rs):
        rev = (await rules())["revision"]
        return await client.put("/api/policy/rules", json={"revision": rev, "rules": rs, **PW})

    return SimpleNamespace(c=client, hs=hs, st=st, tick=tick, invite=invite, kinds=kinds, sent=sent,
                           factory=factory, rules=rules, put=put)


def rule(src, dst, ports="22", **kw):
    return {"src": {"kind": "node", "value": src}, "dst": {"kind": "node", "value": dst}, "ports": ports, **kw}



async def _past(w, *, hours=1):
    """Срок выданных ссылок прошел."""
    past = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    async with w.factory() as s:
        for key in (settings_store.JOIN_KEY, settings_store.PENDING_META_KEY, settings_store.ENROLL_NAMES_KEY):
            data = json.loads(await settings_store.get_raw(s, key) or "{}")
            for v in data.values():
                v.update({f: past for f in ("until", "expires_at") if f in v})
            await settings_store.set_raw(s, key, json.dumps(data))


async def _log(w):
    return [(e["action"], e["target"], e["detail"]) for e in (await w.c.get("/api/logs/audit")).json()]


async def test_added_again_as_a_server_with_the_window_closed(world):
    """Ошиблись разделом, добавили заново: выбор подтвержден паролем и действует."""
    w = world
    w.hs.join(await w.invite("web-1", "device"), "web-1", "m1")
    await w.tick()
    assert (await w.kinds()) == {"web-1": "device"}
    w.hs.join(await w.invite("web-1", "server"), "web-1", "m1")
    await w.tick()
    assert (await w.kinds()) == {"web-1": "server"}
    # обратно приглашение не переводит: сервер потерял бы доступы к себе. Но не молча
    w.hs.join(await w.invite("web-1", "device"), "web-1", "m1")
    await w.tick()
    assert (await w.kinds()) == {"web-1": "server"}
    assert any("не применен" in d for _a, _t, d in await _log(w))


async def test_refused_policy_returns_the_previous_kind(world, monkeypatch):
    w = world
    w.hs.join(await w.invite("web-1", "device"), "web-1", "m1")
    await w.tick()
    w.hs.join(await w.invite("web-1", "server"), "web-1", "m1")

    async def refuse(*_a, **_k):
        return "нет"

    with monkeypatch.context() as m:
        m.setattr(policy_apply, "push_policy", refuse)
        async with w.factory() as s:
            await enrollkind.apply(s, w.hs, w.st, await w.hs.get_nodes())
            assert (await settings_store.get_node_meta(s))["1"]["kind"] == "device"
    await w.tick()
    assert (await w.kinds()) == {"web-1": "server"}


async def test_role_in_the_first_minute_keeps_a_server(world):
    w = world
    nid = w.hs.join(await w.invite("web-1", "server"), "web-1", "m1")
    r = await w.c.post(f"/api/nodes/{nid}/tags", json={"tags": ["web"], "base": [], **PW})
    assert r.status_code == 200, r.text
    await w.tick()
    assert (await w.kinds()) == {"web-1": "server"}


async def test_rule_in_the_first_minute_is_accepted(world):
    w = world
    a = w.hs.join(await w.invite("laptop", "device"), "laptop", "m0")
    await w.tick()
    nid = w.hs.join(await w.invite("web-1", "server"), "web-1", "m1")
    r = await w.put([rule(a, nid)])
    assert r.status_code == 200, r.text


async def test_name_is_given_with_the_window_closed(world):
    w = world
    nid = w.hs.join(await w.invite("ubuntu", "server"), "ubuntu", "m1")
    w.hs.join(await w.invite("db-1", "server"), "db-1", "m2")
    await w.tick()
    key = await w.invite("web-1", "server")
    w.hs.join(key, "web-1", "m1")
    await w.tick()
    assert set(await w.kinds()) == {"web-1", "db-1"}
    assert ("node_rename", nid, "web-1") in await _log(w)
    # окно открыли позже: оно узнает, чем кончилось
    st = (await w.c.get("/api/enroll/status", params={"key_id": key})).json()
    assert (st["connected"], st["reused_from"], st["name_busy"]) == (True, "ubuntu", False)
    # переименовали руками: обратно не возвращаем
    await w.hs.rename_node(nid, "mine")
    await w.tick()
    st = (await w.c.get("/api/enroll/status", params={"key_id": key})).json()
    assert set(await w.kinds()) == {"mine", "db-1"} and st["reused_from"] is None
    # занятое имя - не отказ
    key = await w.invite("db-1", "server")
    w.hs.join(key, "db-1", "m1")
    await w.tick()
    st = (await w.c.get("/api/enroll/status", params={"key_id": key})).json()
    assert set(await w.kinds()) == {"mine", "db-1"} and st["name_busy"] is True


async def _with_role(w):
    a = w.hs.join(await w.invite("laptop", "device"), "laptop", "m0")
    nid = w.hs.join(await w.invite("db-1", "server"), "db-1", "m1")
    await w.tick()
    r = await w.c.post(f"/api/nodes/{nid}/tags", json={"tags": ["db"], "base": [], **PW})
    assert r.status_code == 200, r.text
    to_role = {"src": {"kind": "node", "value": a}, "dst": {"kind": "tag", "value": "tag:db"}, "ports": "22"}
    assert (await w.put([to_role])).status_code == 200
    await w.tick()
    return nid


@pytest.mark.parametrize("window", [True, False])
async def test_roles_survive_a_new_invitation(world, window):
    """Машина вышла из сети, ее добавили заново: headscale снимает роли записи."""
    w = world
    nid = await _with_role(w)
    policy = w.hs.policy
    key = await w.invite("db-1", "server")
    w.hs.join(key, "db-1", "m1")
    assert w.hs.nodes[nid]["tags"] == []
    if window:
        st = (await w.c.get("/api/enroll/status", params={"key_id": key})).json()
        assert st["node"]["tags"] == ["tag:db"]
    else:
        await w.tick()
    assert w.hs.nodes[nid]["tags"] == ["tag:db"]
    await w.tick()
    assert w.hs.policy == policy
    assert any("роли возвращены" in d for _a, _t, d in await _log(w))


async def test_roles_are_not_returned_when_they_should_not_be(world):
    w = world
    nid = await _with_role(w)
    # роль сняли после выдачи приглашения - вход по нему ее не воскрешает
    key = await w.invite("db-1", "server")
    r = await w.c.post(f"/api/nodes/{nid}/tags", json={"tags": [], "base": ["tag:db"], **PW})
    assert r.status_code == 200, r.text
    w.hs.join(key, "db-1", "m1")
    await w.tick()
    assert "tag:db" not in w.hs.nodes[nid]["tags"]
    # другая машина на том же id - чужая
    await w.hs.set_node_tags(nid, ["tag:db"])
    await w.tick()
    key = await w.invite("db-1", "server")
    w.hs.nodes[nid].update(machineKey="other", tags=[], preAuthKey={"id": key})
    await w.tick()
    assert "tag:db" not in w.hs.nodes[nid]["tags"]


async def test_abandoned_reconnect_stays_visible(world):
    """«Переподключить» нажали, окно закрыли, ссылка истекла: сервер был нигде не
    виден, а через сутки его правила молча снимались."""
    w = world
    a = w.hs.join(await w.invite("laptop", "device"), "laptop", "m0")
    b = w.hs.join(await w.invite("web-1", "server"), "web-1", "m1")
    await w.tick()
    assert (await w.put([rule(a, b)])).status_code == 200
    assert (await w.c.get("/api/nodes/reconnecting")).json() == []
    assert (await w.c.post(f"/api/nodes/{b}/reconnect", json={"os": "linux", **PW})).status_code == 200
    await _past(w)
    await w.tick()
    shown = (await w.c.get("/api/nodes/reconnecting")).json()
    assert [(x["id"], x["name"]) for x in shown] == [(b, "web-1")]
    # «Добавить сервер» под тем же именем настроек не вернет: говорим сразу
    r = await w.c.post("/api/enroll", json={"name": "web-1", "os": "linux", "kind": "server", **PW})
    assert r.status_code == 409 and "Новый скрипт" in r.json()["detail"]
    # новый скрипт из плашки возвращает все
    r = await w.c.post(f"/api/nodes/{b}/reconnect", json={"os": "linux", **PW})
    assert r.status_code == 200, r.text
    new = w.hs.join(r.json()["key_id"], "web-1", "m1")
    await w.tick()
    assert (await w.rules())["rules"][0]["dst"]["value"] == new
    assert (await w.c.get("/api/nodes/reconnecting")).json() == []


async def test_reconnected_server_is_complete_when_the_window_says_so(world):
    """До прохода коллектора сервер показывали среди устройств и без правил."""
    w = world
    a = w.hs.join(await w.invite("laptop", "device"), "laptop", "m0")
    b = w.hs.join(await w.invite("web-1", "server"), "web-1", "m1")
    await w.tick()
    assert (await w.put([rule(a, b)])).status_code == 200
    key = (await w.c.post(f"/api/nodes/{b}/reconnect", json={"os": "linux", **PW})).json()["key_id"]
    new = w.hs.join(key, "web-1", "m1")
    st = (await w.c.get("/api/enroll/status", params={"key_id": key})).json()
    assert st["connected"] and (st["node"]["id"], st["node"]["kind"]) == (new, "server") and new != b
    assert (await w.rules())["rules"][0]["dst"]["value"] == new


async def test_windows_server_is_reconnected_as_a_server(world):
    """Скрипт должен знать тип ноды и в первый раз, и когда она уже удалена."""
    w = world
    r = await w.c.post("/api/enroll", json={"name": "win-1", "os": "windows", "kind": "server", **PW})
    always = "$stay = @('--unattended')\nif ("
    assert always in r.json()["script"]
    nid = w.hs.join(r.json()["key_id"], "win-1", "m1")
    await w.tick()
    for _ in range(2):
        r = await w.c.post(f"/api/nodes/{nid}/reconnect", json={"os": "windows", **PW})
        assert r.status_code == 200 and always in r.json()["script"], r.text


async def test_dropped_reconnect_frees_the_name(world):
    w = world
    a = w.hs.join(await w.invite("laptop", "device"), "laptop", "m0")
    b = w.hs.join(await w.invite("web-1", "server"), "web-1", "m1")
    await w.tick()
    assert (await w.put([rule(a, b)])).status_code == 200
    key = (await w.c.post(f"/api/nodes/{b}/reconnect", json={"os": "linux", **PW})).json()["key_id"]
    # живую ноду эта ручка не трогает
    assert (await w.c.delete(f"/api/nodes/reconnecting/{a}")).status_code == 404
    assert (await w.c.delete(f"/api/nodes/reconnecting/{b}")).status_code == 204
    assert key not in w.hs.keys and (await w.rules())["rules"] == []
    assert ("node_delete", b, "web-1") in await _log(w)
    await w.invite("web-1", "server")


async def test_expired_reconnect_is_named_in_the_log(world):
    w = world
    a = w.hs.join(await w.invite("laptop", "device"), "laptop", "m0")
    b = w.hs.join(await w.invite("web-1", "server"), "web-1", "m1")
    await w.tick()
    assert (await w.put([rule(a, b)])).status_code == 200
    await w.c.post(f"/api/nodes/{b}/reconnect", json={"os": "linux", **PW})
    now = datetime.now(timezone.utc)
    async with w.factory() as s:
        for shift in (timedelta(hours=26), timedelta(hours=26, minutes=6)):
            await noderefs.prune(s, await w.hs.get_nodes(), now + shift)
        assert await settings_store.get_acl_rules(s) == []
    done = [d for act, t, d in await _log(w) if act == "node_refs_cleanup" and t == b]
    assert done and done[0].startswith("web-1: переподключение не завершили")


async def test_deleted_node_is_named_in_the_log(world):
    w = world
    nid = w.hs.join(await w.invite("web-1", "server"), "web-1", "m1")
    await w.tick()
    assert (await w.c.delete(f"/api/nodes/{nid}")).status_code == 204
    assert [d.split()[0] for act, t, d in await _log(w) if act == "node_delete"] == ["web-1"]


async def test_last_role_does_not_turn_a_server_into_a_device(world):
    w = world
    nid = w.hs.join(await w.invite("old", "server"), "old", "m1")
    w.hs.nodes[nid]["tags"] = ["tag:web"]
    async with w.factory() as s:
        await settings_store.drop_enroll_kinds(s, ["1"])
    await w.tick()
    assert (await w.kinds())["old"] == "server"
    r = await w.c.post(f"/api/nodes/{nid}/tags", json={"tags": [], "base": ["tag:web"], **PW})
    assert r.status_code == 200, r.text
    assert (await w.kinds())["old"] == "server"


async def test_removed_agent_is_not_reported_as_silent(world, monkeypatch):
    w = world
    nid = w.hs.join(await w.invite("web-1", "server"), "web-1", "m1")
    await w.tick()
    async with w.factory() as s:
        await settings_store.set_alert_config(s, "", "", "https://hook.example/x")
    token = (await w.c.post(f"/api/agent/{nid}/setup", json=PW)).json()["token"]
    script = (await w.c.get(f"/agent/{token}/remove")).text
    assert f"/agent/{token}/removed" in script and "@@" not in script
    old = datetime.now(timezone.utc) - timedelta(hours=3)
    async with w.factory() as s:
        data = await settings_store.get_agent_all(s)
        data[nid].update(last_poll=old.isoformat(), last_applied=old.isoformat())
        await settings_store.set_agent_all(s, data)
        for x in await s.scalars(select(alerts.NodeStatus)):
            x.changed_at = old
        await s.commit()
    monkeypatch.setattr(alerts, "_STARTED", old)
    assert (await w.c.post(f"/agent/{token}/removed")).status_code == 204
    await w.tick()
    assert w.sent == []
    assert (await w.c.get(f"/api/agent/{nid}")).json()["installed"] is False


async def test_channel_set_up_while_headscale_is_down(session, monkeypatch):
    """Приходило только «снова доступен», о самом падении не сообщали."""
    from app.config import Settings

    for name, value in (("_hs_up", None), ("_hs_fail_streak", 0), ("_hs_down_since", None), ("_hs_maybe", False)):
        monkeypatch.setattr(alerts, name, value)
    st, sent = Settings(node_down_misses=1), []

    async def send(cfg, text, link=None, **k):
        sent.append(text)
        return []

    monkeypatch.setattr(alerts, "send_alert", send)
    await alerts.reconcile_selfcheck(session, st, False)
    # канала нет, падение прошло - потом писать не о чем
    await alerts.reconcile_selfcheck(session, st, True)
    await alerts.reconcile_selfcheck(session, st, False)
    await settings_store.set_alert_config(session, "", "", "https://hook.example/x")
    for ok in (False, False, True, True):
        await alerts.reconcile_selfcheck(session, st, ok)
    assert [t[0] for t in sent] == ["🔥", "🟢"]


async def test_two_first_invitations_at_once(monkeypatch):
    """Новая панель: пользователя headscale заводят обе выдачи, вторая получала 502."""
    hs, users = HeadscaleClient("http://hs", "k"), []

    async def get_users():
        return list(users)

    async def create_user(name):
        users.append({"id": "1", "name": name})
        raise HeadscaleError("UNIQUE constraint failed: users.name")

    monkeypatch.setattr(hs, "get_users", get_users)
    monkeypatch.setattr(hs, "create_user", create_user)
    assert (await hs.ensure_user("default"))["id"] == "1"
    users.clear()
    monkeypatch.setattr(hs, "create_user", lambda _n: get_down())

    async def get_down():
        raise HeadscaleError("headscale недоступен")

    with pytest.raises(HeadscaleError, match="недоступен"):
        await hs.ensure_user("default")
