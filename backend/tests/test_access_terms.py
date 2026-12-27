"""Доступ со сроком, заметка у правила и проверка «кто куда дойдет»."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import access_expiry, alerts, policy_apply, ruleterm, settings_store
from app.models import AuditLog
from tests.test_r4_auth import STEP_UP, _login, api  # noqa: F401 - фикстура

NOW = ruleterm.now_utc()
SETTINGS = SimpleNamespace(
    default_user="default", headscale_api_key="fixture-key", panel_url="",
    alert_telegram_token="", alert_telegram_chat="", alert_webhook="https://hook.example.com/x",
    alert_down_delay_minutes=0,
)


def _at(**delta) -> str:
    return ruleterm.to_iso(NOW + timedelta(**delta))


def _rule(src="1", dst="2", ports="22", **extra) -> dict:
    return {
        "src": {"kind": "node", "value": src}, "dst": {"kind": "node", "value": dst},
        "ports": ports, **extra,
    }


def _node(nid, ip, name, tags=(), online=True, **extra) -> dict:
    return {"id": nid, "givenName": name, "ipAddresses": [ip], "tags": list(tags),
            "online": online, **extra}


class _HS:
    """headscale в памяти: ноды и действующая политика."""

    def __init__(self):
        self.nodes = [
            _node("1", "100.64.0.1", "laptop"),
            _node("2", "100.64.0.2", "db", ["tag:prod"]),
            _node("3", "100.64.0.3", "phone"),
            _node("4", "100.64.0.4", "router", ["tag:lan"],
                  availableRoutes=["192.168.7.0/24", "10.9.0.0/16"],
                  approvedRoutes=["192.168.7.0/24"]),
            _node("5", "100.64.0.5", "spare", ["tag:lan"], online=False),
        ]
        self.policy = ""
        self.fail = ""

    async def get_nodes(self):
        return self.nodes

    async def get_node(self, nid):
        return next((n for n in self.nodes if n["id"] == str(nid)), None)

    async def get_policy(self):
        return {"policy": self.policy}

    async def set_policy(self, policy):
        from app.hs_client import HeadscaleError

        if self.fail:
            raise HeadscaleError(self.fail)
        self.policy = policy

    def opens(self, dst: str) -> bool:
        return any(dst in acl["dst"] for acl in json.loads(self.policy)["acls"])


@pytest.fixture
def hs(monkeypatch):
    from app.api import policy as api_policy

    fake = _HS()
    monkeypatch.setattr(api_policy, "get_client", lambda _s: fake)
    monkeypatch.setattr(api_policy, "require_hs", lambda _s: None)
    monkeypatch.setattr(access_expiry, "get_client", lambda _s: fake)
    monkeypatch.setattr(access_expiry, "_failing_since", None)
    return fake


async def _put(client, h, rules, **extra):
    loaded = (await client.get("/api/policy/rules", headers=h)).json()
    return await client.put(
        "/api/policy/rules", headers=h,
        json={"revision": loaded["revision"], "rules": rules, **extra},
    )


async def _seed(factory, rules):
    async with factory() as s:
        await settings_store.set_acl_rules(s, rules)


async def _stored(factory) -> list[dict]:
    async with factory() as s:
        return await settings_store.get_acl_rules(s)


# --- что считается расширением доступа ---------------------------------------


def test_only_a_wider_access_counts_as_widening():
    old = [_rule(ports="22,443", expires_at=_at(days=3))]
    assert not ruleterm.widening([_rule(ports="443", expires_at=_at(days=3))], old)
    assert not ruleterm.widening([_rule(ports="22", expires_at=_at(days=1), note="n")], old)
    assert ruleterm.widening([_rule(ports="22", expires_at=_at(days=4))], old)
    assert ruleterm.widening([_rule(ports="22")], old)  # срок снят
    assert ruleterm.widening([_rule(ports="80", expires_at=_at(hours=1))], old)
    # временный доступ поверх бессрочного ничего не добавляет
    assert not ruleterm.widening([_rule(expires_at=_at(days=1))], [_rule()])


def test_a_broken_term_is_treated_as_expired():
    assert ruleterm.is_expired(_rule(expires_at="soon"))
    assert not ruleterm.is_expired(_rule())


# --- сохранение ---------------------------------------------------------------


async def test_term_and_note_are_kept_and_only_extension_asks_the_password(api, hs):  # noqa: F811
    h = await _login(api)
    until = _at(days=3)
    no_password = await _put(api, h, [_rule(expires_at=until)])
    assert no_password.json()["detail"] == "stepup_required"
    saved = await _put(api, h, [_rule(expires_at=until, note="  audit\n team ")], **STEP_UP)
    assert saved.status_code == 200, saved.text
    rule = saved.json()["rules"][0]
    assert rule["expires_at"] == until and rule["note"] == "audit team" and rule["created_at"]
    assert (await api.get("/api/policy/rules", headers=h)).json()["rules"] == [rule]

    # заметка и более ранний срок - без пароля, дата выдачи прежняя
    forged = {**rule, "note": "ticket 7", "expires_at": _at(days=2), "created_at": "2001-01-01T00:00:00+00:00"}
    shorter = await _put(api, h, [forged])
    assert shorter.status_code == 200, shorter.text
    assert shorter.json()["rules"][0]["created_at"] == rule["created_at"]
    for wider in (_at(days=9), ""):
        longer = await _put(api, h, [{**rule, "expires_at": wider}])
        assert longer.status_code == 400 and longer.json()["detail"] == "stepup_required"

    async with api.factory() as s:
        details = list(await s.scalars(
            select(AuditLog.detail).where(AuditLog.action == "acl_rules_set").order_by(AuditLog.id)
        ))
    assert "+ laptop → db : 22 до " in details[0] and "(audit team)" in details[0]
    assert "~ laptop → db : 22" in details[1] and "(ticket 7)" in details[1]


async def test_a_client_that_knows_nothing_about_terms_does_not_make_access_permanent(api, hs):  # noqa: F811
    h = await _login(api)
    until = _at(days=3)
    await _seed(api.factory, [_rule(ports="22,443", expires_at=until, note="n")])
    # прежняя вкладка: удаляет один порт и про срок не пишет
    old_tab = await _put(api, h, [_rule(ports="443")])
    assert old_tab.status_code == 200, old_tab.text
    assert await _stored(api.factory) == [_rule(ports="443", expires_at=until, note="n")]


async def test_bad_terms_are_refused(api, hs):  # noqa: F811
    h = await _login(api)
    past = await _put(api, h, [_rule(expires_at=_at(hours=-1))], **STEP_UP)
    assert past.status_code == 400 and "прошел" in past.json()["detail"]
    for bad in ({"expires_at": "2099-01-01T10:00"}, {"expires_at": "tomorrow"}, {"note": "x" * 201}):
        assert (await _put(api, h, [_rule(**bad)], **STEP_UP)).status_code == 422
    assert await _stored(api.factory) == []


async def test_rules_without_terms_are_stored_as_before(api, hs):  # noqa: F811
    """Обновление панели не меняет записи прежних правил: ни ревизии, ни полей."""
    h = await _login(api)
    await _seed(api.factory, [_rule(), _rule(ports="443")])
    kept = await _put(api, h, [_rule(expires_at="", note="", created_at="")])
    assert kept.status_code == 200, kept.text
    assert await _stored(api.factory) == [_rule()]


# --- истечение ----------------------------------------------------------------


async def test_expired_access_leaves_the_network_the_list_and_stays_in_the_log(session_factory, hs):
    await _seed(session_factory, [_rule(expires_at=_at(seconds=-1), note="audit"), _rule(ports="443")])
    assert await access_expiry.expire_due(session_factory, SETTINGS) == 1
    assert hs.opens("100.64.0.2:443") and not hs.opens("100.64.0.2:22")
    assert await _stored(session_factory) == [_rule(ports="443")]
    async with session_factory() as s:
        logged = (await s.scalars(select(AuditLog))).all()
    assert [a.action for a in logged] == ["acl_rule_expired"]
    assert "laptop → db : 22" in logged[0].detail and "audit" in logged[0].detail
    assert await access_expiry.expire_due(session_factory, SETTINGS) == 0


async def test_expired_access_stays_in_the_list_until_headscale_takes_the_policy(session_factory, hs):
    rule = _rule(expires_at=_at(seconds=-1))
    await _seed(session_factory, [rule])
    hs.fail = "headscale недоступен"
    assert await access_expiry.expire_due(session_factory, SETTINGS) == 0
    assert await _stored(session_factory) == [rule]
    hs.fail = ""
    assert await access_expiry.expire_due(session_factory, SETTINGS) == 1
    assert await _stored(session_factory) == []


async def test_any_policy_build_skips_expired_access(session, hs):
    """Например, список правил приехал из старого бэкапа."""
    await settings_store.set_acl_rules(session, [_rule(expires_at=_at(days=-30)), _rule(ports="443")])
    hs.policy = await policy_apply.build_policy(session, hs, SETTINGS)
    assert hs.opens("100.64.0.2:443") and not hs.opens("100.64.0.2:22")


async def test_warning_comes_once_a_day_before_and_not_for_short_access(session_factory, hs, monkeypatch):
    sent: list[str] = []
    refused = True

    async def send(cfg, text, link=None):
        sent.append(text)
        return ["Webhook: HTTP 500"] if refused else []

    monkeypatch.setattr(alerts, "send_alert", send)
    clock = [NOW]
    monkeypatch.setattr(ruleterm, "now_utc", lambda: clock[0])
    await _seed(session_factory, [
        _rule(expires_at=_at(days=3), note="audit"), _rule(ports="80", expires_at=_at(hours=5)), _rule(ports="443"),
    ])
    assert await access_expiry.warn_expiring(session_factory, SETTINGS) == 0
    clock[0] = NOW + timedelta(days=2, minutes=1)
    # канал не принял - повторяем, принял - больше не пишем
    assert await access_expiry.warn_expiring(session_factory, SETTINGS) == 1
    refused = False
    assert await access_expiry.warn_expiring(session_factory, SETTINGS) == 1
    assert await access_expiry.warn_expiring(session_factory, SETTINGS) == 0
    assert len(sent) == 2 and "laptop → db : 22" in sent[1] and "(audit)" in sent[1]


async def test_the_loop_wakes_up_at_the_term(session_factory):
    await _seed(session_factory, [_rule(), _rule(expires_at=ruleterm.to_iso(ruleterm.now_utc() + timedelta(seconds=9)))])
    assert 1 <= await access_expiry._pause(session_factory) <= 9
    await _seed(session_factory, [_rule()])
    assert await access_expiry._pause(session_factory) == access_expiry.TICK


async def test_a_stuck_expiry_is_reported_once(session_factory, hs, monkeypatch):
    sent: list[str] = []

    async def send(cfg, text, link=None):
        sent.append(text)
        return []

    monkeypatch.setattr(alerts, "send_alert", send)
    monkeypatch.setattr(access_expiry, "_stuck_alerted", False)
    clock = [NOW]
    monkeypatch.setattr(ruleterm, "now_utc", lambda: clock[0])
    # срок вышел давно (панель лежала), но не принял headscale снятие впервые
    await _seed(session_factory, [_rule(expires_at=_at(hours=-5))])
    hs.fail = "headscale недоступен"
    await access_expiry.expire_due(session_factory, SETTINGS)
    assert sent == []
    clock[0] = NOW + timedelta(minutes=11)
    for _ in range(2):
        assert await access_expiry.expire_due(session_factory, SETTINGS) == 0
    assert len(sent) == 1 and "headscale недоступен" in sent[0]


async def test_warnings_wait_for_a_channel(session_factory, hs, monkeypatch):
    """Канал настроили, когда время предупредить уже подошло: сообщение не приходило."""
    sent: list[str] = []

    async def send(cfg, text, link=None):
        sent.append(text)
        return []

    monkeypatch.setattr(alerts, "send_alert", send)
    monkeypatch.setattr(access_expiry, "_stuck_alerted", False)
    clock = [NOW]
    monkeypatch.setattr(ruleterm, "now_utc", lambda: clock[0])
    await _seed(session_factory, [_rule(expires_at=_at(days=3))])
    await access_expiry.warn_expiring(session_factory, SETTINGS)
    with monkeypatch.context() as m:
        m.setattr(alerts, "alerts_enabled", lambda _cfg: False)
        clock[0] = NOW + timedelta(days=2, hours=1)
        await access_expiry.warn_expiring(session_factory, SETTINGS)
    assert sent == []
    for _ in range(2):
        await access_expiry.warn_expiring(session_factory, SETTINGS)
    assert len(sent) == 1

    hs.fail = "headscale недоступен"
    clock[0] = NOW + timedelta(days=3, minutes=1)
    await access_expiry.expire_due(session_factory, SETTINGS)
    clock[0] += timedelta(minutes=11)
    with monkeypatch.context() as m:
        m.setattr(alerts, "alerts_enabled", lambda _cfg: False)
        await access_expiry.expire_due(session_factory, SETTINGS)
    assert len(sent) == 1
    for _ in range(2):
        await access_expiry.expire_due(session_factory, SETTINGS)
    assert len(sent) == 2 and "headscale недоступен" in sent[1]


async def test_a_day_long_access_from_a_fast_clock_does_not_warn(session_factory, hs, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(ruleterm, "now_utc", lambda: clock[0])
    await _seed(session_factory, [_rule(expires_at=_at(days=1, minutes=4))])
    assert await access_expiry.warn_expiring(session_factory, SETTINGS) == 0
    clock[0] = NOW + timedelta(minutes=30)
    assert await access_expiry.warn_expiring(session_factory, SETTINGS) == 0


def test_a_long_list_of_changes_says_how_many_are_left():
    text = ruleterm.changes([_rule(ports=str(p), note="n" * 200) for p in range(1, 16)], [], {})
    assert len(text) < 2000 and text.endswith(f"и еще {15 - text.count('+ ')}")


# --- проверка доступа ---------------------------------------------------------


async def _check(client, h, **body) -> dict:
    r = await client.post("/api/policy/check", headers=h, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _codes(items) -> list[str]:
    return [i["code"] for i in items]


@pytest.fixture
async def checker(api, hs):  # noqa: F811
    await _seed(api.factory, [
        _rule(ports="22"), _rule(ports="8000-8010", expires_at=_at(days=1), note="audit"),
        _rule(dst="5"),
        {"src": {"kind": "node", "value": "1"}, "dst": {"kind": "cidr", "value": "192.168.7.0/24"}, "ports": "*"},
    ])
    async with api.factory() as s:
        hs.policy = await policy_apply.build_policy(s, hs, SETTINGS)
    return SimpleNamespace(client=api, h=await _login(api))


async def test_check_names_the_rule_or_the_reason(checker):
    c, h = checker.client, checker.h
    ok = await _check(c, h, src="1", dst_node="2", port=8005)
    assert ok["verdict"] == "ok" and ok["problems"] == [] and ok["notes"] == []
    assert [(r["ports"], r["covers"], r["note"]) for r in ok["rules"]] == [("8000-8010", True, "audit"), ("22", False, "")]
    # адрес ноды - это сама нода
    assert (await _check(c, h, src="1", dst_ip="100.64.0.2", port=22))["dst_name"] == "db"

    assert _codes((await _check(c, h, src="1", dst_node="2", port=3389))["problems"]) == ["port_closed"]
    none = await _check(c, h, src="3", dst_node="2", port=22)
    assert none["verdict"] == "blocked" and _codes(none["problems"]) == ["no_rule"]
    device = await _check(c, h, src="1", dst_node="3", port=3389)
    assert device["problems"] == [{"code": "dst_device", "name": "phone"}]
    offline = await _check(c, h, src="1", dst_node="5", port=22)
    assert offline["verdict"] == "blocked" and offline["problems"] == [{"code": "dst_offline", "name": "spare"}]


async def test_check_of_an_address_behind_a_node(checker, hs):
    c, h = checker.client, checker.h
    lan = await _check(c, h, src="1", dst_ip="192.168.7.9", port=80)
    assert lan["verdict"] == "ok" and lan["via"] == "router" and _codes(lan["notes"]) == ["accept_routes"]
    pending = await _check(c, h, src="1", dst_ip="10.9.1.1")
    assert pending["problems"][0] == {"code": "route_pending", "name": "router"}
    assert "no_route" in _codes((await _check(c, h, src="1", dst_ip="172.16.0.1"))["problems"])
    assert _codes((await _check(c, h, src="1", dst_ip="100.64.0.77"))["problems"]) == ["mesh_ip_unknown"]
    assert (await _check(c, h, src="1", dst_ip="8.8.8.8", port=53))["verdict"] == "direct"
    assert (await _check(c, h, src="4", dst_ip="192.168.7.9"))["verdict"] == "direct"
    hs.nodes[3]["online"] = False
    down = await _check(c, h, src="1", dst_ip="192.168.7.9", port=80)
    assert down["verdict"] == "blocked" and _codes(down["problems"]) == ["router_offline"]


async def test_only_a_route_both_offered_and_approved_counts(checker, hs):
    """headscale раздает сеть при точном совпадении анонса и одобрения."""
    c, h = checker.client, checker.h
    router = hs.nodes[3]
    router["availableRoutes"] = ["192.168.0.0/16"]
    got = await _check(c, h, src="1", dst_ip="192.168.7.9", port=80)
    assert got["verdict"] == "blocked" and _codes(got["problems"]) == ["route_pending"]
    # точная сеть не на связи - работает более широкая
    router.update(availableRoutes=["192.168.7.0/24"], online=False)
    hs.nodes[4].update(availableRoutes=["192.168.0.0/16"], approvedRoutes=["192.168.0.0/16"], online=True)
    got = await _check(c, h, src="1", dst_ip="192.168.7.9", port=80)
    assert got["verdict"] == "ok" and got["via"] == "spare"
    # своя сеть, еще не одобренная: нода ходит туда напрямую
    hs.nodes[4].update(availableRoutes=["10.9.0.0/16"], approvedRoutes=[])
    own = await _check(c, h, src="5", dst_ip="10.9.1.1")
    assert own["verdict"] == "direct" and _codes(own["notes"]) == ["own_network"]
    # сеть раздает другая нода: пока она на связи, идем через нее, иначе напрямую
    router.update(availableRoutes=["10.9.0.0/16"], approvedRoutes=["10.9.0.0/16"], online=True)
    assert (await _check(c, h, src="5", dst_ip="10.9.1.1"))["verdict"] == "blocked"
    router["online"] = False
    assert (await _check(c, h, src="5", dst_ip="10.9.1.1"))["verdict"] == "direct"


async def test_check_knows_the_exit_gateway(checker, hs, api):  # noqa: F811
    c, h = checker.client, checker.h
    async with api.factory() as s:
        await settings_store.set_node_meta(s, "4", kind="server", exit_gateway=True)
        await settings_store.set_node_meta(s, "1", exit_via=["4"])
    free = await _check(c, h, src="1", dst_ip="8.8.8.8", port=443)
    assert free["verdict"] == "direct"
    assert free["notes"][1] == {"code": "exit_choice", "name": "router"}
    async with api.factory() as s:
        await settings_store.set_node_meta(s, "1", force_exit="4")
    closed = await _check(c, h, src="1", dst_ip="8.8.8.8", port=443)
    assert closed["verdict"] == "blocked" and closed["problems"] == [{"code": "exit_closed", "name": "router"}]
    for field in ("availableRoutes", "approvedRoutes"):
        hs.nodes[3][field] = ["0.0.0.0/0", "::/0"]
    through = await _check(c, h, src="1", dst_ip="8.8.8.8", port=443)
    assert through["verdict"] == "ok" and through["via"] == "router"


async def test_a_reused_id_keeps_role_rules_in_the_answer(checker, hs, api, monkeypatch):  # noqa: F811
    from app import noderefs

    c, h = checker.client, checker.h
    await _seed(api.factory, [
        {"src": {"kind": "node", "value": "1"}, "dst": {"kind": "tag", "value": "prod"}, "ports": "22"},
        _rule(ports="443"),
    ])
    monkeypatch.setattr(noderefs, "stale_ids", lambda *_a: {"2"})
    by_role = await _check(c, h, src="1", dst_node="2", port=22)
    assert by_role["verdict"] == "ok" and "reused" in _codes(by_role["notes"])
    assert _codes((await _check(c, h, src="1", dst_node="2", port=443))["problems"]) == ["port_closed"]


async def test_check_agrees_with_the_policy_for_every_pair(checker, hs):
    """Ответ проверки и собранная политика - одно и то же для всех пар и портов."""
    from app import aclgen

    c, h = checker.client, checker.h
    for n in hs.nodes:
        n["online"] = True
    acls = json.loads(hs.policy)["acls"]

    def allowed(src, dst, port):
        for acl in acls:
            if not any(aclgen.selector_matches(s, src["ipAddresses"][0], src["tags"]) for s in acl["src"]):
                continue
            for host, ports in map(aclgen.split_dst, acl["dst"]):
                low, _, high = ports.partition("-")
                if aclgen.selector_matches(host, dst["ipAddresses"][0], dst["tags"]) and (
                    ports == "*" or int(low) <= port <= int(high or low)
                ):
                    return True
        return False

    for src in hs.nodes:
        for dst in hs.nodes:
            if src is dst:
                continue
            for port in (22, 8005, 3389):
                got = await _check(c, h, src=src["id"], dst_node=dst["id"], port=port)
                assert (got["verdict"] == "ok") == allowed(src, dst, port), (src["id"], dst["id"], port)


async def test_check_reports_a_stale_policy_and_refuses_bad_input(checker, hs):
    c, h = checker.client, checker.h
    hs.policy = '{"acls": []}'
    assert "policy_pending" in _codes((await _check(c, h, src="1", dst_node="2", port=22))["notes"])
    url = "/api/policy/check"
    assert (await c.post(url, headers=h, json={"src": "99", "dst_node": "2"})).status_code == 404
    for bad in ({"src": "1"}, {"src": "1", "dst_node": "2", "dst_ip": "10.0.0.1"},
                {"src": "1", "dst_ip": "10.0.0.0/8"}, {"src": "1", "dst_node": "2", "port": 0}):
        assert (await c.post(url, headers=h, json=bad)).status_code == 422
    assert (await c.post(url, json={"src": "1", "dst_node": "2"})).status_code == 401
