"""Клиент headscale на двух API (/api/v1 и v0) и вызовы headscale вне замка настроек."""

import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from app import hs_client
from app.hs_client import HeadscaleClient, HeadscaleError
from app.hs_util import hs_call

BASE = "http://headscale:8080"
V0 = "/api/headscale/v0"


@pytest.fixture(autouse=True)
def _fresh_detection(monkeypatch):
    # знание «у этого сервера /api/v1 уже нет» живёт на уровне модуля
    monkeypatch.setattr(hs_client, "_v1_gone", set())


def _mock(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    orig = httpx.AsyncClient
    monkeypatch.setattr(
        hs_client.httpx, "AsyncClient", lambda **kw: orig(transport=transport, **kw)
    )


def _v0_node(**over):
    node = {
        "id": "7",
        "name": "web-1",
        "hostname": "ip-10-0-0-7",
        "fqdn": "web-1.mesh.example",
        "owner": {"user": None, "tags": ["tag:web"]},
        "addresses": ["100.64.0.7", "fd7a:115c:a1e0::7"],
        "connectedToControl": True,
        "lastSeen": "2026-12-20T10:00:00Z",
        "expiry": None,
        "expired": False,
        "created": "2026-12-01T10:00:00Z",
        "clientVersion": "1.106.6",
        "updateAvailable": False,
        "os": "linux",
        "enabledRoutes": ["10.0.0.0/24"],
        "advertisedRoutes": ["10.0.0.0/24", "10.1.0.0/24"],
        "servingRoutes": ["10.0.0.0/24"],
        "ephemeral": False,
        "approved": True,
        "registerMethod": "authKey",
        "authKeyId": "12",
        "createdBy": None,
        "machineKey": "mkey:1",
        "nodeKey": "nodekey:1",
        "discoKey": "discokey:1",
        "attributes": {},
        "revision": "r1",
        "problems": [],
    }
    node.update(over)
    return node


def _problem(status, code, detail, errors=None):
    return httpx.Response(
        status,
        headers={"Content-Type": "application/problem+json"},
        json={
            "type": f"https://headscale.net/problems/{code}",
            "title": code,
            "status": status,
            "code": code,
            "detail": detail,
            "requestId": "req-1",
            "object": None,
            "errors": errors or [],
            "details": {},
        },
    )


# --- выбор API --------------------------------------------------------------


async def test_v1_server_is_used_without_probing_v0(monkeypatch):
    """0.29: обычный 404 «нода не найдена» в формате /api/v1 о пропаже API не
    говорит, и лишних запросов к v0 нет."""
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/api/v1/node":
            return httpx.Response(200, json={"nodes": [{"id": "1", "givenName": "a"}]})
        return httpx.Response(404, json={"code": 5, "message": "node not found", "details": []})

    _mock(monkeypatch, handler)
    client = HeadscaleClient(BASE, "k")
    assert await client.get_nodes() == [{"id": "1", "givenName": "a"}]
    with pytest.raises(HeadscaleError) as e:
        await client.get_node("9")
    assert e.value.status_code == 404
    assert seen == ["/api/v1/node", "/api/v1/node/9"]
    assert client.api == "v1"


async def test_auto_switches_to_v0_when_v1_is_gone(monkeypatch):
    """0.33: /api/v1 отвечает 404 не в своём формате, а v0 есть - операция
    повторяется в v0, и дальше клиент сразу ходит в v0."""
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path.startswith("/api/v1/"):
            return _problem(404, "not_found", "No operation has this path.")
        if request.url.path == f"{V0}/version":
            return httpx.Response(200, json={"version": "0.33.0", "commit": "x"})
        if request.url.path == f"{V0}/nodes":
            return httpx.Response(200, json={"nodes": [_v0_node()]})
        raise AssertionError(request.url.path)

    _mock(monkeypatch, handler)
    nodes = await HeadscaleClient(BASE, "k").get_nodes()
    assert [n["givenName"] for n in nodes] == ["web-1"]
    assert seen == ["/api/v1/node", f"{V0}/version", f"{V0}/nodes"]

    seen.clear()
    client = HeadscaleClient(BASE, "k")
    assert client.api == "v0"
    await client.get_nodes()
    assert seen == [f"{V0}/nodes"]


async def test_auto_keeps_v1_404_when_server_has_no_v0(monkeypatch):
    def handler(request):
        if request.url.path == f"{V0}/version":
            return httpx.Response(404, text="404 page not found")
        return httpx.Response(404, text="404 page not found")

    _mock(monkeypatch, handler)
    client = HeadscaleClient(BASE, "k")
    with pytest.raises(HeadscaleError) as e:
        await client.delete_node("3")
    assert e.value.status_code == 404
    assert client.api == "v1"


async def test_explicit_v1_never_switches(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return _problem(404, "not_found", "No operation has this path.")

    _mock(monkeypatch, handler)
    with pytest.raises(HeadscaleError):
        await HeadscaleClient(BASE, "k", api="v1").get_nodes()
    assert seen == ["/api/v1/node"]


def test_get_client_reads_api_mode():
    from types import SimpleNamespace

    st = SimpleNamespace(
        headscale_url=BASE, headscale_api_key="k", headscale_timeout=5, headscale_api="V0"
    )
    assert hs_client.get_client(st).api == "v0"
    st.headscale_api = "bogus"
    assert hs_client.get_client(st).api == "v1"


# --- v0: ноды ---------------------------------------------------------------


async def test_v0_node_is_shaped_like_v1(monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(200, json=_v0_node()))
    n = await HeadscaleClient(BASE, "k", api="v0").get_node("7")
    # В v1 name - hostname, givenName - имя в сети; в v0 наоборот.
    assert n["givenName"] == "web-1" and n["name"] == "ip-10-0-0-7"
    assert n["ipAddresses"] == ["100.64.0.7", "fd7a:115c:a1e0::7"]
    assert n["tags"] == ["tag:web"] and n["user"] is None
    assert n["approvedRoutes"] == ["10.0.0.0/24"]
    assert n["availableRoutes"] == ["10.0.0.0/24", "10.1.0.0/24"]
    assert n["subnetRoutes"] == ["10.0.0.0/24"]
    assert n["online"] is True
    assert n["preAuthKey"] == {"id": "12"}
    assert n["registerMethod"] == "REGISTER_METHOD_AUTH_KEY"
    assert n["createdAt"] == "2026-12-01T10:00:00Z"


async def test_v0_user_owned_node(monkeypatch):
    user = {"id": "3", "name": "panel", "loginName": "panel", "displayName": "", "email": ""}
    node = _v0_node(owner={"user": user, "tags": []}, authKeyId=None, registerMethod="")
    _mock(monkeypatch, lambda r: httpx.Response(200, json=node))
    n = await HeadscaleClient(BASE, "k", api="v0").get_node("7")
    assert n["user"]["id"] == "3" and n["user"]["name"] == "panel"
    assert n["tags"] == [] and n["preAuthKey"] is None
    assert n["registerMethod"] == "REGISTER_METHOD_UNSPECIFIED"


async def test_v0_node_lists_follow_pages(monkeypatch):
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        if request.url.params.get("pageToken") == "p2":
            return httpx.Response(200, json={"nodes": [_v0_node(id="2")]})
        return httpx.Response(200, json={"nodes": [_v0_node(id="1")], "nextPageToken": "p2"})

    _mock(monkeypatch, handler)
    nodes = await HeadscaleClient(BASE, "k", api="v0").get_nodes()
    assert [n["id"] for n in nodes] == ["1", "2"]
    assert seen[0]["pageSize"] == "1000" and "pageToken" not in seen[0]
    assert seen[1]["pageToken"] == "p2"


async def test_v0_list_without_field_is_an_error(monkeypatch):
    """Пустой список нод панель читает как «все ноды исчезли» - 200 без поля
    списка должен быть ошибкой, а не пустотой."""
    _mock(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(HeadscaleError):
        await HeadscaleClient(BASE, "k", api="v0").get_nodes()


async def test_v0_repeated_page_token_stops(monkeypatch):
    _mock(
        monkeypatch,
        lambda r: httpx.Response(200, json={"nodes": [], "nextPageToken": "same"}),
    )
    with pytest.raises(HeadscaleError):
        await HeadscaleClient(BASE, "k", api="v0").get_nodes()


@pytest.mark.parametrize(
    ("call", "method", "path", "body"),
    [
        (lambda c: c.rename_node("7", "web-2"), "PATCH", f"{V0}/nodes/7", {"name": "web-2"}),
        (lambda c: c.set_node_tags("7", ["tag:a"]), "PUT", f"{V0}/nodes/7/tags", {"tags": ["tag:a"]}),
        (
            lambda c: c.approve_routes("7", ["0.0.0.0/0", "::/0"]),
            "PUT", f"{V0}/nodes/7/routes", {"routes": ["0.0.0.0/0", "::/0"]},
        ),
        (lambda c: c.expire_node("7"), "POST", f"{V0}/nodes/7/expire", None),
    ],
)
async def test_v0_node_writes(monkeypatch, call, method, path, body):
    def handler(request):
        assert request.method == method and request.url.path == path
        if body is not None:
            assert json.loads(request.content) == body
        return httpx.Response(200, json=_v0_node())

    _mock(monkeypatch, handler)
    node = await call(HeadscaleClient(BASE, "k", api="v0"))
    assert node["givenName"] == "web-1"


async def test_v0_node_id_is_escaped(monkeypatch):
    def handler(request):
        assert request.url.raw_path == f"{V0}/nodes/1%2F..%3Fx".encode()
        return httpx.Response(204)

    _mock(monkeypatch, handler)
    assert await HeadscaleClient(BASE, "k", api="v0").delete_node("1/..?x") is None


# --- v0: ключи --------------------------------------------------------------


def _authkey(**over):
    key = {
        "id": "12",
        "prefix": "abcdefabcdef",
        "description": "",
        "owner": {"user": {"id": "3", "name": "panel", "loginName": "panel",
                           "displayName": "", "email": ""}, "tags": []},
        "createdBy": None,
        "state": "valid",
        "used": False,
        "firstUsed": None,
        "reusable": False,
        "preapproved": False,
        "ephemeral": False,
        "expiry": "2026-12-23T10:00:00Z",
        "created": "2026-12-22T10:00:00Z",
        "revoked": None,
        "removal": None,
    }
    key.update(over)
    return key


async def test_v0_tagged_preauthkey_has_tags_and_no_user(monkeypatch):
    """В v0 у ключа ровно один владелец: пользователь ИЛИ теги."""
    bodies = []

    def handler(request):
        assert request.method == "POST" and request.url.path == f"{V0}/auth-keys"
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={**_authkey(), "key": "hskey-auth-abcdefabcdef-secret"})

    _mock(monkeypatch, handler)
    client = HeadscaleClient(BASE, "k", api="v0")
    key = await client.create_preauthkey(
        "3", expiration="2026-12-23T10:00:00Z", acl_tags=["tag:web"]
    )
    assert key["key"] == "hskey-auth-abcdefabcdef-secret" and key["id"] == "12"
    assert bodies[0] == {
        "reusable": False, "ephemeral": False,
        "expiry": "2026-12-23T10:00:00Z", "tags": ["tag:web"],
    }
    await client.create_preauthkey("3")
    assert bodies[1]["userId"] == "3" and "tags" not in bodies[1]
    assert bodies[1]["expiry"]  # v0 без срока ключ не выпускает


async def test_v0_revoked_preauthkeys_are_not_listed(monkeypatch):
    """Удалённый в v0 ключ остаётся в списке отозванным; панель иначе удаляла
    бы его снова каждый цикл."""
    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"authKeys": [
                _authkey(id="1", used=True),
                _authkey(id="2", state="revoked", revoked="2026-12-22T11:00:00Z"),
            ]})
        assert request.method == "DELETE" and request.url.path == f"{V0}/auth-keys/1"
        return httpx.Response(204)

    _mock(monkeypatch, handler)
    client = HeadscaleClient(BASE, "k", api="v0")
    keys = await client.list_preauthkeys()
    assert [k["id"] for k in keys] == ["1"]
    k = keys[0]
    assert k["used"] is True and k["reusable"] is False
    assert k["createdAt"] == "2026-12-22T10:00:00Z"
    assert k["expiration"] == "2026-12-23T10:00:00Z"
    assert "secret" not in k["key"]
    await client.delete_preauthkey("1")


def _apikey(**over):
    key = {
        "id": "4", "prefix": "0123456789ab", "owner": None, "state": "valid",
        "expiry": "2027-03-01T00:00:00Z", "created": "2026-12-01T00:00:00Z",
        "lastSeen": None, "revoked": None, "removal": None,
    }
    key.update(over)
    return key


async def test_v0_apikeys_keep_v1_masks_and_expire_by_id(monkeypatch):
    deleted = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"apiKeys": [
                _apikey(),
                _apikey(id="5", prefix="oldpfx1", state="revoked",
                        revoked="2026-12-10T00:00:00Z", removal="2026-12-17T00:00:00Z"),
            ]})
        if request.method == "POST":
            assert json.loads(request.content) == {"expiry": "2027-01-01T00:00:00Z"}
            return httpx.Response(201, json={**_apikey(id="6"), "key": "hskey-api-xyz-secret"})
        deleted.append(request.url.path)
        return httpx.Response(204)

    _mock(monkeypatch, handler)
    client = HeadscaleClient(BASE, "k", api="v0")
    keys = await client.list_apikeys()
    # маска та же, что у /api/v1: по ней панель узнаёт свой ключ
    assert keys[0]["prefix"] == "hskey-api-0123456789ab-***"
    assert keys[1]["prefix"] == "oldpfx1***"
    # отозванный ключ для панели - истёкший в момент отзыва
    assert keys[1]["expiration"] == "2026-12-10T00:00:00Z"
    assert await client.create_apikey("2027-01-01T00:00:00Z") == "hskey-api-xyz-secret"
    await client.expire_apikey("hskey-api-0123456789ab-***")
    assert deleted == [f"{V0}/api-keys/4"]
    with pytest.raises(HeadscaleError) as e:
        await client.expire_apikey("nosuchkey***")
    assert e.value.status_code == 404


async def test_panel_recognises_its_own_key_in_v0_list(monkeypatch):
    from app.api.settings import _is_panel_key

    _mock(monkeypatch, lambda r: httpx.Response(200, json={"apiKeys": [_apikey()]}))
    keys = await HeadscaleClient(BASE, "k", api="v0").list_apikeys()
    assert _is_panel_key(keys[0]["prefix"], "hskey-api-0123456789ab-topsecret")
    assert not _is_panel_key(keys[0]["prefix"], "hskey-api-ffffffffffff-topsecret")


# --- v0: политика, пользователи, ping -----------------------------------------


async def test_v0_policy(monkeypatch):
    stored = {"policy": "", "updated": None, "mode": "database", "path": ""}

    def handler(request):
        assert request.url.path == f"{V0}/policy"
        if request.method == "PUT":
            stored["policy"] = json.loads(request.content)["policy"]
            stored["updated"] = "2026-12-22T12:00:00Z"
        return httpx.Response(200, json=stored)

    _mock(monkeypatch, handler)
    client = HeadscaleClient(BASE, "k", api="v0")
    # пустая политика в v0 - то же, что 500 «acl policy not found» в v1
    with pytest.raises(HeadscaleError) as e:
        await client.get_policy()
    assert "not found" in str(e.value).lower()
    out = await client.set_policy('{"acls": []}')
    assert out == {"policy": '{"acls": []}', "updatedAt": "2026-12-22T12:00:00Z"}
    assert (await client.get_policy())["policy"] == '{"acls": []}'


async def test_v0_users_and_ping(monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        if request.url.path == f"{V0}/me":
            return httpx.Response(200, json={"principal": {}})
        if request.method == "GET":
            return httpx.Response(200, json={"users": [
                {"id": "1", "name": "other", "loginName": "other", "displayName": "",
                 "email": "", "profilePicUrl": "", "provider": "", "providerId": "",
                 "nodeCount": 0, "nodes": [], "created": "2026-12-01T00:00:00Z"},
            ]})
        assert json.loads(request.content) == {"name": "panel"}
        return httpx.Response(201, json={"id": "2", "name": "panel", "created": "2026-12-22T00:00:00Z"})

    _mock(monkeypatch, handler)
    client = HeadscaleClient(BASE, "k", api="v0")
    assert await client.ping() is True
    user = await client.ensure_user("panel")
    assert user["id"] == "2" and user["name"] == "panel"
    assert seen == [("GET", f"{V0}/me"), ("GET", f"{V0}/users"), ("POST", f"{V0}/users")]


# --- ошибки v0 ----------------------------------------------------------------


async def test_v0_name_taken_is_a_conflict(monkeypatch):
    _mock(monkeypatch, lambda r: _problem(409, "name_taken", "Another node has this name; object names it."))
    with pytest.raises(HTTPException) as e:
        await hs_call(HeadscaleClient(BASE, "k", api="v0").rename_node("7", "db"))
    assert e.value.status_code == 409


async def test_v0_invalid_name_is_a_bad_request(monkeypatch):
    _mock(monkeypatch, lambda r: _problem(
        422, "invalid_field", "A field is not valid.",
        [{"location": "body.name", "message": "is not a DNS label"}],
    ))
    with pytest.raises(HeadscaleError) as caught:
        await HeadscaleClient(BASE, "k", api="v0").rename_node("7", "a.b")
    assert caught.value.code == "invalid_field" and caught.value.fields == ["body.name"]
    assert "body.name is not a DNS label" in str(caught.value)
    with pytest.raises(HTTPException) as e:
        await hs_call(HeadscaleClient(BASE, "k", api="v0").rename_node("7", "a.b"))
    assert e.value.status_code == 400


async def test_rate_limit_is_waited_out_once(monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, text="slow down")
        return httpx.Response(200, json={"nodes": []})

    _mock(monkeypatch, handler)
    assert await HeadscaleClient(BASE, "k").get_nodes() == []
    assert len(calls) == 2


async def test_long_rate_limit_is_not_waited(monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(429, headers={"Retry-After": "60"}, text="x"))
    with pytest.raises(HeadscaleError) as e:
        await HeadscaleClient(BASE, "k").get_nodes()
    assert e.value.status_code == 429


async def test_whole_request_has_a_deadline(monkeypatch):
    """Таймаут httpx - на каждую фазу; ответ по капле держал бы замок политики
    сколь угодно долго. Срок теперь на весь запрос."""

    class _Slow:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, *a, **k):
            await asyncio.sleep(30)

    monkeypatch.setattr(httpx, "AsyncClient", _Slow)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(HeadscaleError) as e:
        await HeadscaleClient(BASE, "k", timeout=0.2).get_nodes()
    assert loop.time() - started < 5
    assert "не ответил за 0.2 с" in str(e.value)


# --- вызовы headscale вне замка настроек ----------------------------------------


async def test_route_sync_calls_headscale_outside_the_settings_lock(session):
    """Сверка одобрений ходит в headscale по каждой ноде. Под замком настроек
    медленный headscale останавливал опросы агентов и все правки панели.
    Учет panel_approved при этом не затирает то, что агент или админ записали
    в блок агентов, пока шла сверка."""
    from app import routing, settings_store

    held = []
    nodes = [{"id": "1", "availableRoutes": ["10.1.0.0/24"], "approvedRoutes": []}]

    class Control:
        async def get_nodes(self):
            held.append(settings_store._held.get())
            return nodes

        async def approve_routes(self, nid, routes):
            held.append(settings_store._held.get())
            # пока headscale отвечает, агент другой ноды отчитался об опросе
            async with settings_store.write_lock():
                agents = await settings_store.get_agent_all(session)
                agents["2"] = {"token": "t2", "last_poll": "2026-12-22T10:00:00Z"}
                agents["1"]["last_poll"] = "2026-12-22T10:00:01Z"
                await settings_store.set_agent_all(session, agents)
            nodes[0]["approvedRoutes"] = routes
            return nodes[0]

    await settings_store.set_agent_all(session, {"1": {"routes": ["10.1.0.0/24"]}})
    await routing.reconcile_approvals(session, Control())
    assert held == [False, False]
    agents = await settings_store.get_agent_all(session)
    assert agents["1"]["panel_approved"] == ["10.1.0.0/24"]
    assert agents["1"]["last_poll"] == "2026-12-22T10:00:01Z"
    assert agents["2"]["last_poll"] == "2026-12-22T10:00:00Z"


async def test_gateway_is_prepared_outside_the_settings_lock(session):
    """Подготовка шлюза при переподключении - несколько запросов к headscale и
    пуш политики. Делается до замка настроек, а перенос - под ним."""
    from app import settings_store

    await settings_store.set_node_meta(session, "9", kind="server", exit_gateway=True)
    entry = (await settings_store.get_node_meta(session))["9"]
    await settings_store.stash_node_meta(session, "gw", entry, old_id="9", key_id="100")
    node = {
        "id": "42", "givenName": "gw", "preAuthKey": {"id": "100"},
        "ipAddresses": ["100.64.0.42"], "tags": ["tag:servers"],
    }
    held = []

    async def prepare(n):
        held.append(settings_store._held.get())
        return True

    assert await settings_store.claim_pending_meta(session, [node], prepare) == 1
    assert held == [False]
    meta = await settings_store.get_node_meta(session)
    assert meta["42"]["exit_gateway"] is True and "9" not in meta


async def test_unprepared_gateway_waits_for_the_next_cycle(session):
    from app import settings_store

    await settings_store.set_node_meta(session, "9", kind="server", exit_gateway=True)
    entry = (await settings_store.get_node_meta(session))["9"]
    await settings_store.stash_node_meta(session, "gw", entry, old_id="9", key_id="100")
    node = {
        "id": "42", "givenName": "gw", "preAuthKey": {"id": "100"},
        "ipAddresses": ["100.64.0.42"], "tags": ["tag:servers"],
    }

    async def refuse(n):
        return False

    assert await settings_store.claim_pending_meta(session, [node], refuse) == 0
    meta = await settings_store.get_node_meta(session)
    assert "42" not in meta and meta["9"]["exit_gateway"] is True

    async def ok(n):
        return True

    assert await settings_store.claim_pending_meta(session, [node], ok) == 1


@pytest.mark.usefixtures("stepped_up")
async def test_agent_config_checks_the_node_outside_the_settings_lock(client, monkeypatch):
    from app.api import agent as api_agent
    from app import settings_store
    from tests.conftest import ADMIN_PASSWORD

    held = []

    async def existing_node(node_id):
        held.append(settings_store._held.get())

    async def fake_routes(session, node_id, cfg):
        return list(cfg.get("routes") or [])

    monkeypatch.setattr(api_agent, "_require_node", existing_node)
    monkeypatch.setattr(api_agent, "_wanted_routes", fake_routes)
    r = await client.post("/api/auth/login",
                          json={"username": "admin", "password": ADMIN_PASSWORD})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}

    assert (await client.get("/api/agent/7", headers=h)).status_code == 200
    resp = await client.put("/api/agent/7", headers=h,
                            json={"routes": ["10.9.0.0/24"], "exit_node": False})
    assert resp.status_code == 200, resp.text
    assert (await client.post("/api/agent/7/reissue", headers=h)).status_code == 200
    # GET и перевыпуск проверяют ноду, только пока записи агента у нее нет
    # PUT с новым маршрутом идет дважды: до подтверждения паролем и после
    assert len(held) == 3 and not any(held)


async def test_direction_push_runs_outside_the_settings_lock(session, monkeypatch):
    from app import policy_apply, settings_store
    from app.api import routing as api_routing
    from app.hs_client import HeadscaleError

    held = []
    refuse = {"on": False}

    async def require_policy(s, client, settings):
        held.append(settings_store._held.get())
        if refuse["on"]:
            raise HeadscaleError("headscale 400: bad policy", status_code=400)

    applied = []

    async def apply_policy(s, client, settings):
        applied.append(await settings_store.get_routing(s))

    async def no_sync(*a):
        return None

    monkeypatch.setattr(policy_apply, "require_policy", require_policy)
    monkeypatch.setattr(policy_apply, "apply_policy", apply_policy)
    monkeypatch.setattr(api_routing, "_sync_approvals", no_sync)

    first = {"d1": {"dst": "203.0.113.1", "via": "5", "src": ["6"]}}
    async with policy_apply.write_lock():
        await api_routing._save_directions(session, first, None, None)
    assert held == [False]
    assert await settings_store.get_routing(session) == first

    refuse["on"] = True
    second = {**first, "d2": {"dst": "203.0.113.2", "via": "5", "src": ["6"]}}
    with pytest.raises(HTTPException):
        async with policy_apply.write_lock():
            await api_routing._save_directions(session, second, None, None)
    # отказ headscale откатывает сохранение и сверяет политику с прежним
    assert await settings_store.get_routing(session) == first
    assert applied == [first]
