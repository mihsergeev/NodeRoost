"""Пуш в headscale после записи, а не под замком настроек; гонка с флагом admin.

Правки ноды и правил доступа держали замок настроек и открытую транзакцию на
всё время запросов к headscale. Теперь запись идет короткой транзакцией, пуш -
после нее, а отказ, потерянный ответ или отмена возвращают записанное.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from anyio import CancelScope
from anyio.lowlevel import checkpoint
from fastapi import HTTPException

from app import policy_apply, settings_store
from app.hs_client import HeadscaleError

USER = SimpleNamespace(username="admin")


class _Control:
    """headscale в памяти. Каждый вызов отмечает, держит ли запрос замки."""

    def __init__(self, nodes):
        self.nodes = {n["id"]: n for n in nodes}
        self.policy = {}
        self.pushes = 0
        self.refuse_push = None  # номер пуша, на который headscale ответит отказом
        self.calls = []  # (вызов, замок настроек, замок политики)
        self.during = {}  # вызов -> корутина, которая выполнится внутри него

    async def _seen(self, name):
        self.calls.append((name, settings_store._held.get(), policy_apply._held.get()))
        hook = self.during.pop(name, None)
        if hook is not None:
            await hook()

    async def get_node(self, nid):
        await self._seen("get_node")
        return self.nodes.get(nid)

    async def get_nodes(self):
        await self._seen("get_nodes")
        return list(self.nodes.values())

    async def set_node_tags(self, nid, tags):
        await self._seen("set_node_tags")
        self.nodes[nid]["tags"] = tags
        return self.nodes[nid]

    async def approve_routes(self, nid, routes):
        await self._seen("approve_routes")
        self.nodes[nid]["approvedRoutes"] = routes
        return self.nodes[nid]

    async def set_policy(self, policy):
        await self._seen("set_policy")
        self.pushes += 1
        if self.pushes == self.refuse_push:
            raise HeadscaleError("headscale 400: policy refused", status_code=400)
        self.policy = json.loads(policy)


def _patch(monkeypatch, module, hs):
    monkeypatch.setattr(module, "get_client", lambda _: hs)
    monkeypatch.setattr(module, "require_hs", lambda _: None)


def _servers(*ids):
    return [{"id": i, "ipAddresses": [f"100.64.0.{i}"], "tags": ["tag:servers"]} for i in ids]


def _assert_outside_settings_lock(hs):
    assert hs.calls
    assert all(not settings_held for _, settings_held, _ in hs.calls), hs.calls
    assert all(policy_held for _, _, policy_held in hs.calls), hs.calls


# --- правила доступа ------------------------------------------------------------


def _rule(port):
    return {"src": {"kind": "node", "value": "6"}, "dst": {"kind": "node", "value": "5"},
            "ports": port}


async def _put_rules(session, rules, revision):
    from app.api.policy import put_rules
    from app.schemas import AclRulesIn

    return await put_rules(
        AclRulesIn(rules=rules, revision=revision, password="x"), None, USER, session
    )


@pytest.fixture
def _no_step_up(monkeypatch):
    from app.api import policy as api_policy

    async def confirmed(*a):
        return None

    monkeypatch.setattr(api_policy, "confirm_step_up", confirmed)


def _ports(policy):
    return {d.rsplit(":", 1)[1] for acl in policy.get("acls", []) for d in acl.get("dst", [])
            if d.startswith("100.64.0.5:")}


async def _saved_rules(session) -> list[dict]:
    """Правила в хранилище без даты выдачи: ее ставит сервер."""
    return [
        {k: v for k, v in r.items() if k != "created_at"}
        for r in await settings_store.get_acl_rules(session)
    ]


async def test_rules_push_runs_outside_the_settings_lock(session, monkeypatch, _no_step_up):
    from app.api import policy as api_policy
    from app.api.policy import _rules_revision

    hs = _Control(_servers("5", "6"))
    _patch(monkeypatch, api_policy, hs)
    out = await _put_rules(session, [_rule("22")], _rules_revision([]))
    assert [r.ports for r in out.rules] == ["22"]
    assert "22" in ",".join(_ports(hs.policy))
    _assert_outside_settings_lock(hs)
    # устаревшая версия по-прежнему 409, без записи и без пуша
    pushes = hs.pushes
    with pytest.raises(HTTPException) as e:
        await _put_rules(session, [_rule("80")], _rules_revision([]))
    assert e.value.status_code == 409
    assert hs.pushes == pushes
    assert await _saved_rules(session) == [_rule("22")]


async def test_refused_rules_push_restores_previous_rules(session, monkeypatch, _no_step_up):
    from app.api import policy as api_policy
    from app.api.policy import _rules_revision

    hs = _Control(_servers("5", "6"))
    _patch(monkeypatch, api_policy, hs)
    await _put_rules(session, [_rule("22")], _rules_revision([]))
    hs.refuse_push = hs.pushes + 1
    with pytest.raises(HTTPException) as e:
        await _put_rules(session, [_rule("22"), _rule("443")], _rules_revision(await settings_store.get_acl_rules(session)))
    assert e.value.status_code == 400 and "policy refused" in e.value.detail
    assert await _saved_rules(session) == [_rule("22")]
    # политика сверена с прежними правилами повторным пушем
    assert hs.pushes == hs.refuse_push + 1
    assert "22" in ",".join(_ports(hs.policy))
    assert "443" not in ",".join(_ports(hs.policy))
    _assert_outside_settings_lock(hs)


async def test_cancelled_rules_push_is_rolled_back(session, monkeypatch, _no_step_up):
    """Отмена запроса на пуше: прежние правила и политика возвращаются, откат
    не прерывается той же отменой."""
    from app.api import policy as api_policy
    from app.api.policy import _rules_revision

    hs = _Control(_servers("5", "6"))
    _patch(monkeypatch, api_policy, hs)
    await _put_rules(session, [_rule("22")], _rules_revision([]))
    scope = CancelScope()
    push = hs.set_policy

    async def cancel_first(policy):
        monkeypatch.setattr(hs, "set_policy", push)
        await push(policy)  # headscale принял, ответ потерян из-за отмены
        scope.cancel()
        await checkpoint()

    monkeypatch.setattr(hs, "set_policy", cancel_first)
    with scope:
        await _put_rules(session, [_rule("22"), _rule("443")], _rules_revision(await settings_store.get_acl_rules(session)))
    assert scope.cancelled_caught
    assert await _saved_rules(session) == [_rule("22")]
    assert "22" in ",".join(_ports(hs.policy))
    assert "443" not in ",".join(_ports(hs.policy))


# --- карточка ноды --------------------------------------------------------------


async def _set_meta(session, node_id, **body):
    from app.api.nodes import set_meta
    from app.schemas import NodeMetaIn

    return await set_meta(node_id, NodeMetaIn(**body), None, USER, session)


@pytest.mark.usefixtures("stepped_up")
async def test_refused_gateway_push_reverts_only_its_own_fields(session, monkeypatch):
    """Шлюз включен, теги навешены, итоговый пуш отвергнут: заметка, exit агента
    и теги возвращаются, а то, что агент записал, пока шёл пуш, остается."""
    from app.api import nodes as api_nodes

    hs = _Control(_servers("5"))
    _patch(monkeypatch, api_nodes, hs)
    await settings_store.set_agent_all(session, {"5": {"token": "t5"}})

    async def agent_polls():
        # опрос агента во время запроса к headscale: замок настроек свободен
        async with settings_store.write_lock():
            agents = await settings_store.get_agent_all(session)
            agents["5"]["last_poll"] = "2026-12-22T10:00:00Z"
            await settings_store.set_agent_all(session, agents)

    hs.during["set_node_tags"] = agent_polls
    hs.refuse_push = 2  # объявление тега прошло, итоговая политика отвергнута
    with pytest.raises(HTTPException) as e:
        await _set_meta(session, "5", kind="server", exit_gateway=True, description="edge")
    assert e.value.status_code == 502
    _assert_outside_settings_lock(hs)
    assert "5" not in await settings_store.get_node_meta(session)
    assert (await settings_store.get_agent_all(session))["5"] == {
        "token": "t5", "last_poll": "2026-12-22T10:00:00Z",
    }
    assert hs.nodes["5"]["tags"] == ["tag:servers"]
    assert "tag:xgw-5" not in hs.policy.get("tagOwners", {})

    # повтор проходит и сохраняет всё
    hs.refuse_push = None
    out = await _set_meta(session, "5", kind="server", exit_gateway=True, description="edge")
    assert out.exit_gateway and out.description == "edge"
    assert (await settings_store.get_agent_all(session))["5"]["exit"] is True
    assert "tag:xgw-5" in hs.nodes["5"]["tags"]


async def test_cancelled_meta_push_is_rolled_back(session, monkeypatch):
    from app.api import nodes as api_nodes

    hs = _Control([*_servers("5"), {"id": "6", "ipAddresses": ["100.64.0.6"], "tags": []}])
    _patch(monkeypatch, api_nodes, hs)
    scope = CancelScope()
    push = hs.set_policy

    async def cancel_first(policy):
        monkeypatch.setattr(hs, "set_policy", push)
        await push(policy)
        scope.cancel()
        await checkpoint()

    monkeypatch.setattr(hs, "set_policy", cancel_first)
    with scope:
        await _set_meta(session, "6", kind="device", admin=False, description="laptop")
    assert scope.cancelled_caught
    assert "6" not in await settings_store.get_node_meta(session)
    assert hs.pushes == 2  # отмененный пуш и сверка с прежним состоянием


@pytest.mark.usefixtures("stepped_up")
async def test_refused_exit_clients_push_restores_devices(session, monkeypatch):
    from app.api import nodes as api_nodes
    from app.api.nodes import set_exit_clients
    from app.schemas import ExitClientsIn

    gw = {"id": "5", "ipAddresses": ["100.64.0.5"], "tags": ["tag:servers", "tag:xgw-5"]}
    hs = _Control([gw, {"id": "6", "ipAddresses": ["100.64.0.6"], "tags": []}])
    _patch(monkeypatch, api_nodes, hs)
    await settings_store.set_node_meta(session, "5", kind="server", exit_gateway=True)
    await settings_store.set_node_meta(session, "6", kind="device", description="laptop")
    hs.refuse_push = 1
    with pytest.raises(HTTPException) as e:
        await set_exit_clients("5", ExitClientsIn(devices=["6"]), None, USER, session)
    assert e.value.status_code == 502
    _assert_outside_settings_lock(hs)
    assert (await settings_store.get_node_meta(session))["6"] == {
        "kind": "device", "description": "laptop",
    }
    assert hs.pushes == 2

    out = await set_exit_clients("5", ExitClientsIn(devices=["6"]), None, USER, session)
    assert out.id == "5"
    assert (await settings_store.get_node_meta(session))["6"]["exit_via"] == ["5"]


@pytest.mark.usefixtures("stepped_up")
async def test_tags_and_routes_call_headscale_outside_the_settings_lock(session, monkeypatch):
    from app.api import nodes as api_nodes
    from app.api.nodes import set_routes, set_tags
    from app.schemas import NodeRoutesIn, NodeTagsIn

    hs = _Control(_servers("5"))
    _patch(monkeypatch, api_nodes, hs)
    hs.nodes["5"]["approvedRoutes"] = ["10.5.0.0/24"]
    await settings_store.set_agent_all(session, {"5": {"routes": ["10.5.0.0/24"]}})
    await set_tags("5", NodeTagsIn(tags=["servers", "web"]), None, USER, session)
    await set_routes("5", NodeRoutesIn(routes=["10.5.0.0/24"]), None, USER, session)
    assert hs.nodes["5"]["approvedRoutes"] == ["10.5.0.0/24"]
    _assert_outside_settings_lock(hs)

    # отказ на одобрении возвращает и одобрения, и конфиг агента
    async def refuse(nid, routes):
        raise HeadscaleError("headscale 500: boom", status_code=500)

    monkeypatch.setattr(hs, "approve_routes", refuse)
    with pytest.raises(HTTPException):
        await set_routes("5", NodeRoutesIn(routes=[]), None, USER, session)
    assert (await settings_store.get_agent_all(session))["5"]["routes"] == ["10.5.0.0/24"]


# --- флаг admin: решение под замком -----------------------------------------------


async def _race_admin_flag(session, monkeypatch, **body):
    """Запрос с admin: true видит ноду админской на входе, а флаг снимают,
    пока он ждет замка политики."""
    from app.api import nodes as api_nodes

    hs = _Control([{"id": "6", "ipAddresses": ["100.64.0.6"], "tags": []}])
    _patch(monkeypatch, api_nodes, hs)
    await settings_store.set_node_meta(session, "6", kind="device", admin=True)
    await policy_apply._write_lock.acquire()
    try:
        task = asyncio.create_task(_set_meta(session, "6", admin=True, **body))
        for _ in range(50):
            await asyncio.sleep(0)
            if hs.calls or policy_apply._write_lock._waiters:
                break
        assert not hs.calls  # запрос ждет замка
        await settings_store.set_node_meta(session, "6", admin=False)
    finally:
        policy_apply._write_lock.release()
    return hs, task


async def test_admin_flag_dropped_while_waiting_needs_step_up(session, monkeypatch):
    hs, task = await _race_admin_flag(session, monkeypatch)
    with pytest.raises(HTTPException) as e:
        await task
    assert e.value.status_code == 400 and e.value.detail == "stepup_required"
    assert not (await settings_store.get_node_meta(session))["6"].get("admin")
    assert hs.pushes == 0


async def test_admin_flag_dropped_while_waiting_checks_the_password(session, monkeypatch):
    from app.api import auth as api_auth

    checked = []

    async def confirm(session, request, user, password, otp):
        checked.append((password, settings_store._held.get(), policy_apply._held.get()))

    monkeypatch.setattr(api_auth, "confirm_step_up", confirm)
    hs, task = await _race_admin_flag(session, monkeypatch, password="secret")
    out = await task
    assert out.admin
    # решение принято по свежему состоянию, а пароль проверен уже вне замков
    assert checked == [("secret", False, False)]


async def test_admin_flag_password_is_checked_once(session, monkeypatch):
    from app.api import auth as api_auth
    from app.api import nodes as api_nodes

    checked = []

    async def confirm(session, request, user, password, otp):
        checked.append(password)

    monkeypatch.setattr(api_auth, "confirm_step_up", confirm)
    hs = _Control([{"id": "6", "ipAddresses": ["100.64.0.6"], "tags": []}])
    _patch(monkeypatch, api_nodes, hs)
    out = await _set_meta(session, "6", kind="device", admin=True, password="secret")
    assert out.admin and checked == ["secret"]
    # уже админская нода: подтверждение не нужно
    await _set_meta(session, "6", admin=True)
    assert checked == ["secret"]


async def test_admin_flag_of_a_reused_node_id_waits_for_acceptance(session, monkeypatch):
    """headscale отдал id другой машине: флаг admin прежней машины новая не
    оставит себе ни без пароля, ни с ним - сначала машину надо принять."""
    from app import noderefs
    from app.api import nodes as api_nodes

    hs = _Control([{"id": "6", "ipAddresses": ["100.64.0.6"], "tags": [],
                    "machineKey": "mkey:new"}])
    _patch(monkeypatch, api_nodes, hs)
    await settings_store.set_node_meta(session, "6", kind="device", admin=True)
    await settings_store.set_raw(
        session, noderefs.IDENT_KEY, json.dumps({"fp": {"6": {"mkey": "old"}}})
    )
    with pytest.raises(HTTPException) as e:
        await _set_meta(session, "6", admin=True)
    assert e.value.status_code == 409 and e.value.detail["code"] == noderefs.REUSED_CODE
    assert hs.pushes == 0

    # та же машина (отпечаток совпадает) - флаг уже ее, пароль не нужен
    await settings_store.set_raw(
        session, noderefs.IDENT_KEY, json.dumps({"fp": {"6": {"mkey": "new"}}})
    )
    out = await _set_meta(session, "6", admin=True)
    assert out.admin


@pytest.mark.usefixtures("_no_step_up")
async def test_new_rule_for_a_gone_node_is_refused(session, monkeypatch):
    from app.api import policy as api_policy
    from app.api.policy import _rules_revision

    hs = _Control(_servers("5", "6"))
    _patch(monkeypatch, api_policy, hs)
    gone = {**_rule("22"), "dst": {"kind": "node", "value": "99"}}
    with pytest.raises(HTTPException) as e:
        await _put_rules(session, [gone], _rules_revision([]))
    assert e.value.status_code == 400 and "99" in e.value.detail
    assert await settings_store.get_acl_rules(session) == []


# --- подтверждение правил: сохраненные правила в виде схемы ------------------------


def test_stored_rule_in_old_case_is_not_a_new_grant():
    from app.api.policy import grants_more
    from app.schemas import AclRule

    web = {"src": {"kind": "tag", "value": "Web"}, "dst": {"kind": "servers", "value": ""},
           "ports": "22"}
    db = {"src": {"kind": "tag", "value": "db"}, "dst": {"kind": "servers", "value": ""},
          "ports": "5432"}
    broken = {"src": {"kind": "tag", "value": "a b"}, "dst": {"kind": "any"}, "ports": "*"}
    stored = [web, db, broken]
    # клиент прислал набор без db: «Web» пришел через схему уже как «web»
    sent = [AclRule.model_validate(web).model_dump()]
    assert sent[0]["src"]["value"] == "web"
    assert not grants_more(sent, stored)
    # новое правило по-прежнему требует пароля
    sent.append({"src": {"kind": "tag", "value": "ops"}, "dst": {"kind": "servers", "value": ""},
                 "ports": "*"})
    assert grants_more(sent, stored)


async def test_removing_a_rule_next_to_an_old_case_rule_needs_no_password(
    session, monkeypatch
):
    from app.api import policy as api_policy
    from app.api.policy import _rules_revision

    hs = _Control(_servers("5", "6"))
    _patch(monkeypatch, api_policy, hs)
    stored = [
        {"src": {"kind": "tag", "value": "Servers"}, "dst": {"kind": "node", "value": "5"},
         "ports": "22"},
        _rule("443"),
    ]
    await settings_store.set_acl_rules(session, stored)
    from app.api.policy import put_rules
    from app.schemas import AclRulesIn

    body = AclRulesIn(rules=[stored[0]], revision=_rules_revision(stored))
    out = await put_rules(body, None, USER, session)  # без пароля
    assert [r.src.value for r in out.rules] == ["servers"]
