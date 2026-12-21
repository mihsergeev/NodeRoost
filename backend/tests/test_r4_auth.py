"""r4: смена 2FA завершает остальные сессии, а ключ подключения новой машины,
новое правило доступа и флаг «админ» требуют повторного подтверждения
(пароль, при 2FA и код): одного угнанного токена сессии для них мало.

База своя на каждый тест (фикстура session_factory), время TOTP заморожено.
"""

import asyncio
import base64
from collections import OrderedDict
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app import policy_apply, ratelimit, settings_store, totp
from app.api import auth as auth_api
from app.bootstrap import ensure_admin
from app.config import get_settings
from app.main import create_app
from app.models import User
from tests.conftest import ADMIN_PASSWORD

LOGIN = {"username": "admin", "password": ADMIN_PASSWORD}
STEP_UP = {"password": ADMIN_PASSWORD}
NOW = 1_700_000_000
COUNTER = NOW // 30
# синтетический секрет (RFC 6238, ASCII "12345678901234567890"), не настоящий
SECRET = base64.b32encode(b"1234567890" * 2).decode()


@pytest.fixture
async def api(session_factory, monkeypatch):
    monkeypatch.setattr(ratelimit, "_failures", OrderedDict())
    monkeypatch.setattr(totp, "time", SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(totp, "random_secret", lambda: SECRET)
    # свой семафор bcrypt: занятый в цикле одного теста, он ломал бы следующий
    monkeypatch.setattr(auth_api, "_BCRYPT_SLOTS", asyncio.Semaphore(2))
    app = create_app()
    app.state.session_factory = session_factory
    await ensure_admin(session_factory, get_settings())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        client.factory = session_factory
        yield client
    await app.state.engine.dispose()


def _bearer(reply) -> dict:
    return {"Authorization": f"Bearer {reply.json()['access_token']}"}


async def _login(client, otp: str | None = None) -> dict:
    reply = await client.post("/api/auth/login", json={**LOGIN, **({"otp": otp} if otp else {})})
    assert reply.status_code == 200, reply.text
    return _bearer(reply)


async def _me(client, headers) -> int:
    return (await client.get("/api/auth/me", headers=headers)).status_code


async def _enable(client, headers) -> dict:
    setup = await client.post("/api/auth/2fa/setup", json=STEP_UP, headers=headers)
    assert setup.status_code == 200, setup.text
    enabled = await client.post(
        "/api/auth/2fa/enable", headers=headers,
        json={**STEP_UP, "otp": totp._hotp(SECRET, COUNTER - 1)},
    )
    assert enabled.status_code == 200, enabled.text
    return _bearer(enabled)


# --- 1. включение и отключение 2FA завершают остальные сессии -----------------


async def test_enabling_2fa_ends_other_sessions_and_keeps_the_current_one(api):
    current = await _login(api)
    stolen = await _login(api)
    fresh = await _enable(api, current)
    assert await _me(api, stolen) == 401
    assert await _me(api, current) == 401  # старый токен самой сессии тоже
    assert await _me(api, fresh) == 200
    assert (await api.get("/api/auth/2fa", headers=fresh)).json() == {"enabled": True}


async def test_disabling_2fa_ends_other_sessions_and_keeps_the_current_one(api):
    current = await _enable(api, await _login(api))
    other = await _login(api, totp._hotp(SECRET, COUNTER))
    off = await api.post(
        "/api/auth/2fa/disable", headers=current,
        json={**STEP_UP, "otp": totp._hotp(SECRET, COUNTER + 1)},
    )
    assert off.status_code == 200, off.text
    assert off.json()["enabled"] is False
    assert await _me(api, other) == 401
    assert await _me(api, current) == 401
    assert await _me(api, _bearer(off)) == 200


async def test_a_refused_2fa_change_keeps_the_sessions(api):
    current = await _login(api)
    other = await _login(api)
    await api.post("/api/auth/2fa/setup", json=STEP_UP, headers=current)
    wrong = await api.post(
        "/api/auth/2fa/enable", headers=current, json={"password": "fixture-wrong", "otp": "000000"},
    )
    assert wrong.status_code == 400
    assert await _me(api, current) == 200 and await _me(api, other) == 200


def _same_snapshot(monkeypatch):
    """Оба запроса читают пользователя до того, как любой из них что-то запишет."""
    original = AsyncSession.scalar
    ready = asyncio.Event()
    reads = 0

    async def scalar(self, *args, **kwargs):
        nonlocal reads
        result = await original(self, *args, **kwargs)
        if isinstance(result, User):
            reads += 1
            if reads == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=5)
        return result

    monkeypatch.setattr(AsyncSession, "scalar", scalar)


async def test_concurrent_2fa_enable_and_password_change_issue_one_valid_token(api, monkeypatch):
    headers = await _login(api)
    setup = await api.post("/api/auth/2fa/setup", json=STEP_UP, headers=headers)
    assert setup.status_code == 200
    _same_snapshot(monkeypatch)
    enable, change = await asyncio.gather(
        api.post(
            "/api/auth/2fa/enable", headers=headers,
            json={**STEP_UP, "otp": totp._hotp(SECRET, COUNTER - 1)},
        ),
        api.post(
            "/api/auth/password", headers=headers,
            json={"current_password": ADMIN_PASSWORD, "new_password": "fixture-new-password"},
        ),
    )
    codes = sorted([enable.status_code, change.status_code])
    assert codes in ([200, 400], [200, 409]), (enable.text, change.text)
    winner = enable if enable.status_code == 200 else change
    assert await _me(api, _bearer(winner)) == 200
    assert await _me(api, headers) == 401


# --- 2. подключение новой машины -------------------------------------------


class _Headscale:
    def __init__(self):
        self.keys = 0
        self.deleted: list[str] = []

    async def get_node(self, node_id):
        return {"id": node_id, "givenName": "srv-1", "tags": []}

    async def get_nodes(self):
        return [{"id": "7", "givenName": "srv-1"}]

    async def ensure_user(self, name):
        return {"id": "1", "name": name}

    async def create_preauthkey(self, *a, **k):
        self.keys += 1
        return {"id": "5", "key": "hskey-auth-test"}

    async def delete_node(self, node_id):
        self.deleted.append(node_id)
        return {}


@pytest.fixture
def headscale(monkeypatch):
    from app.api import enroll as api_enroll
    from app.api import nodes as api_nodes

    hs = _Headscale()
    for mod in (api_enroll, api_nodes):
        monkeypatch.setattr(mod, "get_client", lambda _s: hs)
        monkeypatch.setattr(mod, "require_hs", lambda _s: None)

    async def _no_policy(*a, **k):
        return None

    monkeypatch.setattr(api_nodes, "apply_policy", _no_policy)
    monkeypatch.setattr(api_nodes, "declare_tags", _no_policy)
    return hs


async def test_enroll_key_needs_the_password_and_the_code(api, headscale):
    h = await _login(api)
    body = {"name": "web-1", "os": "linux"}
    missing = await api.post("/api/enroll", json=body, headers=h)
    assert missing.status_code == 400 and missing.json()["detail"] == "stepup_required"
    wrong = await api.post("/api/enroll", json={**body, "password": "fixture-wrong"}, headers=h)
    assert wrong.status_code == 400 and wrong.json()["detail"] == "Неверный текущий пароль"
    assert headscale.keys == 0  # ключ не выпускается до подтверждения
    ok = await api.post("/api/enroll", json={**body, **STEP_UP}, headers=h)
    assert ok.status_code == 200, ok.text
    assert headscale.keys == 1

    h = await _enable(api, h)
    no_code = await api.post("/api/enroll", json={**body, **STEP_UP}, headers=h)
    assert no_code.status_code == 400 and no_code.json()["detail"] == "otp_required"
    code = totp._hotp(SECRET, COUNTER)
    ok = await api.post("/api/enroll", json={**body, **STEP_UP, "otp": code}, headers=h)
    assert ok.status_code == 200, ok.text
    replay = await api.post("/api/enroll", json={**body, **STEP_UP, "otp": code}, headers=h)
    assert replay.status_code == 400
    assert headscale.keys == 2


async def test_reconnect_key_needs_the_password(api, headscale):
    h = await _login(api)
    missing = await api.post("/api/nodes/7/reconnect", json={"os": "linux"}, headers=h)
    assert missing.status_code == 400 and missing.json()["detail"] == "stepup_required"
    assert headscale.keys == 0 and headscale.deleted == []  # нода на месте
    ok = await api.post("/api/nodes/7/reconnect", json={"os": "linux", **STEP_UP}, headers=h)
    assert ok.status_code == 200, ok.text
    assert headscale.keys == 1 and headscale.deleted == ["7"]


# --- 3. правила доступа --------------------------------------------------------


@pytest.fixture
def acl(monkeypatch):
    from app.api import policy as api_policy

    pushed: list[int] = []

    class _HS:
        async def get_nodes(self):
            return [{"id": "1", "givenName": "a", "ipAddresses": ["100.64.0.1"]},
                    {"id": "2", "givenName": "b", "ipAddresses": ["100.64.0.2"],
                     "forcedTags": ["tag:prod"]}]

    async def fake_push(session, client_, settings):
        pushed.append(len(await settings_store.get_acl_rules(session)))
        return ""

    async def fake_build(*a, **k):
        return ""

    monkeypatch.setattr(api_policy, "get_client", lambda _s: _HS())
    monkeypatch.setattr(api_policy, "require_hs", lambda _s: None)
    monkeypatch.setattr(policy_apply, "push_policy", fake_push)
    monkeypatch.setattr(policy_apply, "build_policy", fake_build)
    return pushed


def _rule(port: str) -> dict:
    return {"src": {"kind": "node", "value": "1"}, "dst": {"kind": "node", "value": "2"}, "ports": port}


async def _put(client, h, rules, **extra):
    loaded = (await client.get("/api/policy/rules", headers=h)).json()
    return await client.put(
        "/api/policy/rules", headers=h,
        json={"revision": loaded["revision"], "rules": rules, **extra},
    )


async def test_new_rule_needs_the_password_removal_does_not(api, acl):
    h = await _login(api)
    missing = await _put(api, h, [_rule("22")])
    assert missing.status_code == 400 and missing.json()["detail"] == "stepup_required"
    assert acl == []  # ничего не записано и не запушено
    assert (await api.get("/api/policy/rules", headers=h)).json()["rules"] == []

    added = await _put(api, h, [_rule("22"), _rule("443")], **STEP_UP)
    assert added.status_code == 200, added.text
    # Измененный порт - это новое правило: снова нужен пароль.
    changed = await _put(api, h, [_rule("22"), _rule("8443")])
    assert changed.status_code == 400 and changed.json()["detail"] == "stepup_required"
    # Удаление доступа только сужает его и проходит без подтверждения.
    removed = await _put(api, h, [_rule("22")])
    assert removed.status_code == 200, removed.text
    assert [r["ports"] for r in removed.json()["rules"]] == ["22"]
    assert acl == [2, 1]


async def test_new_rule_with_2fa_needs_the_code(api, acl):
    h = await _enable(api, await _login(api))
    no_code = await _put(api, h, [_rule("22")], **STEP_UP)
    assert no_code.status_code == 400 and no_code.json()["detail"] == "otp_required"
    ok = await _put(api, h, [_rule("22")], **STEP_UP, otp=totp._hotp(SECRET, COUNTER))
    assert ok.status_code == 200, ok.text


async def test_stale_rules_are_refused_before_asking_the_password(api, acl, monkeypatch):
    from app.api import policy as api_policy

    asked = []

    async def confirm(*a, **k):
        asked.append(a)

    monkeypatch.setattr(api_policy, "confirm_step_up", confirm)
    h = await _login(api)
    stale = await api.put(
        "/api/policy/rules", headers=h,
        json={"revision": "0" * 64, "rules": [_rule("22")], **STEP_UP},
    )
    assert stale.status_code == 409 and asked == []


async def test_rules_changed_after_the_check_are_not_written_without_step_up(api, acl):
    """Решение о подтверждении принято по набору с той же версией, что проверяется
    под блокировкой: удаление «устаревшим» запросом не превращается в добавление."""
    h = await _login(api)
    assert (await _put(api, h, [_rule("22"), _rule("443")], **STEP_UP)).status_code == 200
    loaded = (await api.get("/api/policy/rules", headers=h)).json()
    async with api.factory() as s:
        await settings_store.set_acl_rules(s, [_rule("22")])
        await s.commit()
    # для старого набора это удаление, для нынешнего - возврат 443
    raced = await api.put(
        "/api/policy/rules", headers=h,
        json={"revision": loaded["revision"], "rules": [_rule("22"), _rule("443")]},
    )
    assert raced.status_code == 409
    assert [r["ports"] for r in (await api.get("/api/policy/rules", headers=h)).json()["rules"]] == ["22"]


# --- 4. флаг «админ» ноды ------------------------------------------------------


async def test_admin_flag_needs_the_password_only_when_granted(api, monkeypatch):
    from tests.test_audit_r3_nodes import _Control

    from app.api import nodes as api_nodes

    hs = _Control([
        {"id": "301", "ipAddresses": ["100.64.3.1"], "tags": []},
        {"id": "302", "ipAddresses": ["100.64.3.2"], "tags": ["tag:servers"]},
    ])
    monkeypatch.setattr(api_nodes, "get_client", lambda _: hs)
    monkeypatch.setattr(api_nodes, "require_hs", lambda _: None)
    h = await _login(api)
    url = "/api/nodes/301/meta"

    missing = await api.post(url, headers=h, json={"admin": True})
    assert missing.status_code == 400 and missing.json()["detail"] == "stepup_required"
    async with api.factory() as s:
        assert not ((await settings_store.get_node_meta(s)).get("301") or {}).get("admin")

    # обычная правка без флага подтверждения не требует
    assert (await api.post(url, headers=h, json={"description": "laptop"})).status_code == 200
    granted = await api.post(url, headers=h, json={"admin": True, **STEP_UP})
    assert granted.status_code == 200, granted.text
    assert granted.json()["admin"] is True
    # флаг уже стоит: повторная отправка его вместе с описанием не расширяет доступ
    again = await api.post(url, headers=h, json={"admin": True, "description": "laptop 2"})
    assert again.status_code == 200, again.text
    revoked = await api.post(url, headers=h, json={"admin": False})
    assert revoked.status_code == 200 and revoked.json()["admin"] is False
