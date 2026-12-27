"""r4: подтверждение паролем на 5 минут и закрытые им обходы.

Угнанного токена сессии мало не только для правила в «Доступах», но и для других
путей к тому же: направление, роль, тип, шлюз, маршрут ноды. Подтверждение
выдается отдельным токеном, привязанным к сессии, и не годится для бэкапа,
API-ключа, смены пароля и 2FA.
"""

import json

import pytest

from app import noderefs, policy_apply, ratelimit, routing, security, settings_store, totp
from app.api import auth as auth_api
from app.config import get_settings
from tests.conftest import ADMIN_PASSWORD
from tests.test_r4_auth import (  # noqa: F401
    COUNTER,
    SECRET,
    STEP_UP,
    _enable,
    _login,
    _put,
    _rule,
    acl,
    api,
    headscale,
)
from tests.test_r4_fin import _Control

HEADER = auth_api.ELEVATION_HEADER


async def _elevate(client, h, **extra):
    return await client.post("/api/auth/step-up", json={**STEP_UP, **extra}, headers=h)


async def _elevated(client, h, **extra) -> dict:
    reply = await _elevate(client, h, **extra)
    assert reply.status_code == 200, reply.text
    assert reply.json()["expires_in"] == 300
    return {**h, HEADER: reply.json()["elevation_token"]}


def _refused(reply):
    assert reply.status_code == 400, reply.text
    assert reply.json()["detail"] == "stepup_required"


# --- токен подтверждения -------------------------------------------------------


def test_the_two_token_types_do_not_replace_each_other():
    secret = "s" * 40
    session_token = security.create_access_token("admin", secret, 60, 3)
    elevation = security.create_elevation_token("admin", secret, 3, session_token)
    assert security.decode_access_token(session_token, secret)["ver"] == 3
    assert security.decode_elevation_token(elevation, secret)["ver"] == 3
    assert security.decode_access_token(elevation, secret) is None
    assert security.decode_elevation_token(session_token, secret) is None
    assert security.decode_elevation_token(elevation, "o" * 40) is None
    # два входа в одну секунду - разные сессии
    assert session_token != security.create_access_token("admin", secret, 60, 3)


async def test_elevation_is_not_a_session_and_a_session_is_not_elevation(api, hs):
    h = await _login(api)
    up = await _elevated(api, h)
    as_session = {"Authorization": f"Bearer {up[HEADER]}"}
    assert (await api.get("/api/auth/me", headers=as_session)).status_code == 401
    as_elevation = {**h, HEADER: h["Authorization"].split()[1]}
    _refused(await api.post("/api/nodes/7/tags", json={"tags": ["db"]}, headers=as_elevation))


async def test_elevation_expires(api, hs, monkeypatch):
    h = await _login(api)
    monkeypatch.setattr(security, "ELEVATION_TTL_SECONDS", -1)
    token = (await _elevate(api, h)).json()["elevation_token"]
    _refused(await api.post(
        "/api/nodes/7/tags", json={"tags": ["db"]}, headers={**h, HEADER: token}
    ))


async def test_elevation_belongs_to_one_session(api, hs):
    mine, stolen = await _login(api), await _login(api)
    up = await _elevated(api, mine)
    body = {"tags": ["db"]}
    _refused(await api.post(
        "/api/nodes/7/tags", json=body, headers={**stolen, HEADER: up[HEADER]}
    ))
    ok = await api.post("/api/nodes/7/tags", json=body, headers=up)
    assert ok.status_code == 200, ok.text


@pytest.mark.parametrize("event", ["logout", "password", "2fa"])
async def test_elevation_dies_with_the_session(api, hs, event):
    h = await _login(api)
    up = await _elevated(api, h)
    if event == "logout":
        assert (await api.post("/api/auth/logout", headers=h)).status_code == 204
        fresh = await _login(api)
    elif event == "2fa":
        fresh = await _enable(api, h)
    else:
        changed = await api.post("/api/auth/password", headers=h, json={
            "current_password": ADMIN_PASSWORD, "new_password": "fixture-next-password",
        })
        assert changed.status_code == 200, changed.text
        fresh = {"Authorization": f"Bearer {changed.json()['access_token']}"}
    body = {"tags": ["db"]}
    assert (await api.post("/api/nodes/7/tags", json=body, headers=up)).status_code == 401
    _refused(await api.post(
        "/api/nodes/7/tags", json=body, headers={**fresh, HEADER: up[HEADER]}
    ))


async def test_elevation_needs_the_2fa_code_and_spends_it(api, hs):
    h = await _enable(api, await _login(api))
    no_code = await _elevate(api, h)
    assert no_code.status_code == 400 and no_code.json()["detail"] == "otp_required"
    code = totp._hotp(SECRET, COUNTER)
    up = await _elevated(api, h, otp=code)
    assert (await _elevate(api, h, otp=code)).status_code == 400  # код одноразовый
    # одно подтверждение - несколько запросов окна «Изменить ноду»
    meta = await api.post("/api/nodes/6/meta", json={"admin": True}, headers=up)
    tags = await api.post("/api/nodes/7/tags", json={"tags": ["db"]}, headers=up)
    assert meta.status_code == 200 and tags.status_code == 200, (meta.text, tags.text)


async def test_elevation_guesses_hit_the_same_limits(api, monkeypatch):
    monkeypatch.setattr(ratelimit, "MAX_FAILURES", 3)
    h = await _login(api)
    wrong = {"password": "fixture-wrong"}
    # счетчик общий с остальными подтверждениями
    assert (await api.post("/api/auth/2fa/setup", json=wrong, headers=h)).status_code == 400
    for _ in range(2):
        assert (await api.post("/api/auth/step-up", json=wrong, headers=h)).status_code == 400
    assert (await _elevate(api, h)).status_code == 429
    assert (await api.post("/api/auth/2fa/setup", json=STEP_UP, headers=h)).status_code == 429


async def test_elevation_does_not_replace_the_password_where_it_is_always_asked(
    api, hs, tmp_path, monkeypatch
):
    up = await _elevated(api, await _login(api))
    # пароля в теле нет - запрос не проходит, хотя подтверждение действует
    for method, path, body in (
        ("post", "/api/backup/file/x.tar.gz", {}),
        ("post", "/api/apikeys", {"expiration_days": 30}),
        ("post", "/api/auth/password", {"new_password": "fixture-next-password"}),
        ("post", "/api/auth/2fa/setup", {}),
        ("post", "/api/auth/step-up", {}),
    ):
        reply = await getattr(api, method)(path, json=body, headers=up)
        assert reply.status_code == 422, (path, reply.text)
    # и неверный пароль подтверждением не перекрывается
    for path, body in (
        ("/api/apikeys", {"expiration_days": 30, "password": "fixture-wrong"}),
        ("/api/auth/2fa/setup", {"password": "fixture-wrong"}),
        ("/api/auth/step-up", {"password": "fixture-wrong"}),
    ):
        reply = await api.post(path, json=body, headers=up)
        assert reply.status_code == 400 and reply.json()["detail"] == "Неверный текущий пароль"


async def test_elevation_is_not_written_to_the_audit_log(api, hs):
    h = await _login(api)
    up = await _elevated(api, h)
    assert (await api.post("/api/nodes/7/tags", json={"tags": ["db"]}, headers=up)).status_code == 200
    log = await api.get("/api/logs/audit", headers=h)
    assert any(e["action"] == "stepup_ok" for e in log.json())
    assert up[HEADER] not in log.text and ADMIN_PASSWORD not in log.text


# --- операции, расширяющие доступ -----------------------------------------------


NODES = [
    {"id": "5", "givenName": "gw", "ipAddresses": ["100.64.0.5"], "tags": ["tag:srv", "tag:xgw-5"],
     "approvedRoutes": [], "availableRoutes": ["10.9.0.0/24"]},
    {"id": "6", "givenName": "laptop", "ipAddresses": ["100.64.0.6"], "tags": []},
    {"id": "7", "givenName": "web", "ipAddresses": ["100.64.0.7"], "tags": ["tag:web"],
     "approvedRoutes": [], "availableRoutes": ["10.7.0.0/24"]},
    {"id": "8", "givenName": "phone", "ipAddresses": ["100.64.0.8"], "tags": []},
]


@pytest.fixture
async def hs(api, monkeypatch):  # noqa: F811
    from app.api import agent as api_agent
    from app.api import nodes as api_nodes
    from app.api import routing as api_routing

    control = _Control(json.loads(json.dumps(NODES)))
    for module in (api_agent, api_nodes, api_routing):
        monkeypatch.setattr(module, "get_client", lambda _: control)
        monkeypatch.setattr(module, "require_hs", lambda _: None)
    monkeypatch.setattr(get_settings(), "headscale_api_key", "fake")
    async with api.factory() as s:
        await settings_store.set_node_meta(s, "5", kind="server", exit_gateway=True)
        await settings_store.set_agent_all(s, {"7": {"token": "t7", "routes": ["10.7.1.0/24"]}})
        await s.commit()
    return control


async def _state(client, control) -> str:
    async with client.factory() as s:
        return json.dumps([
            await settings_store.get_node_meta(s), await settings_store.get_routing(s),
            await settings_store.get_agent_all(s), control.nodes,
        ], sort_keys=True, default=str)


DIRECTION = {"src_kind": "node", "src": ["6"], "dst": "10.0.0.0/8", "via": "5", "ports": "*"}
WIDENING = {
    "direction": ("post", "/api/routing", DIRECTION),
    "role": ("post", "/api/nodes/7/tags", {"tags": ["web", "db"]}),
    "device to server": ("post", "/api/nodes/6/meta", {"kind": "server"}),
    "admin": ("post", "/api/nodes/6/meta", {"admin": True}),
    "mute": ("post", "/api/nodes/7/meta", {"muted": True}),
    "hide": ("post", "/api/nodes/7/meta", {"hidden": True}),
    "gateway": ("post", "/api/nodes/7/meta", {"exit_gateway": True}),
    "exit via": ("post", "/api/nodes/6/meta", {"exit_via": ["5"]}),
    "forced exit": ("post", "/api/nodes/6/meta", {"force_exit": "5"}),
    "exit clients": ("post", "/api/nodes/5/exit-clients", {"devices": ["6"]}),
    "approved route": ("post", "/api/nodes/7/routes", {"routes": ["10.7.0.0/24"]}),
    "agent route": ("put", "/api/agent/7", {"routes": ["10.7.1.0/24", "10.8.0.0/24"]}),
    "agent exit": ("put", "/api/agent/7", {"routes": ["10.7.1.0/24"], "exit_node": True}),
}


@pytest.mark.parametrize("name", WIDENING)
async def test_widening_needs_confirmation(api, hs, name):
    method, path, body = WIDENING[name]
    send = getattr(api, method)
    h = await _login(api)
    before = await _state(api, hs)
    _refused(await send(path, json=body, headers=h))
    wrong = await send(path, json={**body, "password": "fixture-wrong"}, headers=h)
    assert wrong.status_code == 400 and wrong.json()["detail"] == "Неверный текущий пароль"
    # отказ ничего не записал и ничего не отправил в headscale
    assert await _state(api, hs) == before
    assert hs.pushes == 0
    ok = await send(path, json=body, headers=await _elevated(api, h))
    assert ok.status_code == 200, ok.text
    assert await _state(api, hs) != before


@pytest.mark.parametrize("name", WIDENING)
async def test_scripts_may_send_the_password_in_the_body(api, hs, name):
    method, path, body = WIDENING[name]
    ok = await getattr(api, method)(path, json={**body, **STEP_UP}, headers=await _login(api))
    assert ok.status_code == 200, ok.text


async def test_narrowing_and_neutral_edits_need_no_password(api, hs):
    h = await _login(api)
    up = await _elevated(api, h)
    for name in ("direction", "role", "exit via", "forced exit", "approved route", "agent route"):
        method, path, body = WIDENING[name]
        reply = await getattr(api, method)(path, json=body, headers=up)
        assert reply.status_code == 200, (name, reply.text)
    async with api.factory() as s:
        (did,) = await settings_store.get_routing(s)
    for method, path, body in (
        ("post", "/api/nodes/6/meta", {
            "description": "note", "group": "org", "muted": False, "hidden": False,
            # поля как есть: повтор уже выданного - не выдача
            "exit_via": ["5"], "force_exit": "5",
        }),
        ("post", "/api/nodes/7/tags", {"tags": ["db", "web"]}),  # тот же набор
        ("post", "/api/nodes/7/tags", {"tags": ["web"]}),
        ("post", "/api/nodes/6/meta", {"force_exit": ""}),
        ("post", "/api/nodes/5/exit-clients", {"devices": ["6"]}),
        ("post", "/api/nodes/5/exit-clients", {"devices": []}),
        ("put", "/api/agent/7", {"routes": ["10.8.0.0/24"]}),
        ("put", "/api/agent/7", {"routes": []}),
        ("post", "/api/nodes/5/meta", {"exit_gateway": False}),
    ):
        reply = await getattr(api, method)(path, json=body, headers=h)
        assert reply.status_code == 200, (path, body, reply.text)
    assert (await api.delete(f"/api/routing/{did}", headers=h)).status_code == 204
    dropped = await api.post("/api/nodes/7/routes", json={"routes": []}, headers=h)
    assert dropped.status_code == 200, dropped.text


async def test_auto_kind_and_group_directions_count_as_widening(api, hs):
    """Тип «Авто» у ноды с ролью - сервер; устройством нода получает направления
    «все устройства»."""
    h = await _login(api)
    async with api.factory() as s:
        await settings_store.set_agent_all(s, {})  # с маршрутами устройством не сделать
        await settings_store.set_node_meta(s, "7", kind="device")
        await s.commit()
    _refused(await api.post("/api/nodes/7/meta", json={"kind": ""}, headers=h))
    async with api.factory() as s:
        await settings_store.set_node_meta(s, "7", kind="")
        await s.commit()
    # направлений «все устройства» нет: сервер -> устройство доступа не дает
    ok = await api.post("/api/nodes/7/meta", json={"kind": "device"}, headers=h)
    assert ok.status_code == 200, ok.text
    async with api.factory() as s:
        await settings_store.set_node_meta(s, "7", kind="")
        await settings_store.set_routing(s, {"d": {
            "src_kind": "devices", "src": [], "dst": "10.0.0.5", "via": "5", "ips": ["10.0.0.5"],
        }})
        await s.commit()
    _refused(await api.post("/api/nodes/7/meta", json={"kind": "device"}, headers=h))
    # снятие последней роли типа не меняет: сервер остается сервером
    ok = await api.post("/api/nodes/7/tags", json={"tags": []}, headers=h)
    assert ok.status_code == 200 and ok.json()["kind"] == "server", ok.text


async def test_rights_of_another_machine_with_the_same_id_are_not_kept_silently(api, hs):
    h = await _login(api)
    hs.nodes["6"]["machineKey"] = "mkey:new"
    async with api.factory() as s:
        await settings_store.set_node_meta(s, "6", kind="server", exit_via=["5"])
        await settings_store.set_raw(
            s, noderefs.IDENT_KEY, json.dumps({"fp": {"6": {"mkey": "old"}}})
        )
        await s.commit()
    # id занят другой машиной: любая правка ждет принятия машины, а не пароля
    for body in ({"kind": "server"}, {"exit_via": ["5"]}, {"description": "x"}):
        reply = await api.post("/api/nodes/6/meta", json=body, headers=h)
        assert reply.status_code == 409, reply.text
        assert reply.json()["detail"]["code"] == noderefs.REUSED_CODE


async def test_public_domain_moving_inside_needs_confirmation(api, hs, monkeypatch):
    """Кнопка «Проверить адреса» принимала смену публичного адреса на внутренний
    без пароля - направление открывало хосты в сети ноды-выхода."""
    answers = {"moved.example": ["10.0.0.5"], "site.example": ["9.9.9.9"]}

    async def resolve(dst):
        return answers[dst], ""

    monkeypatch.setattr(routing, "resolve_dst", resolve)
    async with api.factory() as s:
        await settings_store.set_routing(s, {
            did: {"src_kind": "node", "src": ["6"], "dst": dst, "via": "7", "ips": ["1.1.1.1"]}
            for did, dst in (("a", "moved.example"), ("b", "site.example"))
        })
        await s.commit()

    async def ips():
        async with api.factory() as s:
            return {k: d["ips"] for k, d in (await settings_store.get_routing(s)).items()}

    h = await _login(api)
    _refused(await api.post("/api/routing/refresh", headers=h))
    # обычная смена адреса прошла, внутренний адрес не принят
    assert await ips() == {"a": ["1.1.1.1"], "b": ["9.9.9.9"]}
    ok = await api.post("/api/routing/refresh", headers=await _elevated(api, h))
    assert ok.status_code == 200, ok.text
    assert await ips() == {"a": ["10.0.0.5"], "b": ["9.9.9.9"]}
    # внутренний адрес уже подтвержден - дальше кнопка пароль не спрашивает
    assert (await api.post("/api/routing/refresh", headers=h)).status_code == 200


async def test_password_is_checked_outside_the_locks(api, hs, monkeypatch):
    real = auth_api._verify_password
    held = []

    async def verify(password, password_hash):
        held.append((settings_store._held.get(), policy_apply._held.get()))
        return await real(password, password_hash)

    h = await _login(api)
    monkeypatch.setattr(auth_api, "_verify_password", verify)
    # шлюз - последним: пока он включен, exit в настройках агента снять нельзя
    for name in sorted(WIDENING, key=lambda n: n == "gateway"):
        method, path, body = WIDENING[name]
        reply = await getattr(api, method)(path, json={**body, **STEP_UP}, headers=h)
        assert reply.status_code == 200, (name, reply.text)
    assert held and set(held) == {(False, False)}


async def test_one_confirmation_covers_enroll_reconnect_and_rules(api, headscale, acl):
    """Прежние защищенные операции принимают то же подтверждение."""
    up = await _elevated(api, await _login(api))
    enrolled = await api.post("/api/enroll", json={"name": "web-1", "os": "linux"}, headers=up)
    assert enrolled.status_code == 200, enrolled.text
    again = await api.post("/api/nodes/7/reconnect", json={"os": "linux"}, headers=up)
    assert again.status_code == 200, again.text
    rules = await _put(api, up, [_rule("22")])
    assert rules.status_code == 200, rules.text
    assert headscale.keys == 2 and acl == [1]
