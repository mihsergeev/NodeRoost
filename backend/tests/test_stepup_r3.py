"""Повторное подтверждение (пароль и код 2FA) не должно перебираться с угнанным
токеном: счетчик есть и на учетную запись, блокировка оставляет след в журнале
и алерт. Код из приложения вводят группами («123 456»), а только что
использованный код - не попытка угадать."""

import base64
import time
from types import SimpleNamespace

import pytest

from app import alerts, ratelimit, totp
from app.config import get_settings

from tests import test_step_up
from tests.conftest import ADMIN_PASSWORD
from tests.test_step_up import NAME, _code, _headers

# секрет из примера RFC 6238 (ASCII "12345678901234567890"), не настоящий
SECRET = base64.b32encode(b"1234567890" * 2).decode()


def test_totp_accepts_a_code_typed_in_groups():
    now = time.time()
    code = totp._hotp(SECRET, int(now // 30))
    spaced = f"{code[:3]} {code[3:]}"
    assert totp.verify(SECRET, spaced, now=now)
    assert totp.matched_counter(SECRET, f" {spaced}\t", now=now) == int(now // 30)
    assert not totp.verify(SECRET, "12a 456", now=now)


@pytest.fixture
def _clean_limits():
    yield
    for key in list(ratelimit._failures):
        if key.startswith(("stepup", "stepup-otp")):
            ratelimit.clear(key)


async def test_stepup_password_is_limited_per_account_too(client, monkeypatch, _clean_limits):
    from app.api import auth as auth_api

    h = await _headers(client)
    sent: list[str] = []

    async def fake_alert(session, settings, text):
        sent.append(text)

    monkeypatch.setattr(alerts, "security_alert", fake_alert)
    monkeypatch.setattr(ratelimit, "MAX_FAILURES", 3)
    # каждый запрос - из своей /48: счетчик источника каждый раз новый
    addresses = iter(f"2001:db8:{i:x}::1" for i in range(1, 100))
    monkeypatch.setattr(auth_api, "client_ip", lambda request: next(addresses))
    wrong = {"password": "fixture-wrong-password"}
    for _ in range(3):
        r = await client.post("/api/auth/2fa/setup", json=wrong, headers=h)
        assert r.status_code == 400
    r = await client.post("/api/auth/2fa/setup", json=wrong, headers=h)
    assert r.status_code == 429
    # и верный пароль во время блокировки не проходит: иначе перебор продолжался бы
    r = await client.post("/api/auth/2fa/setup", json={"password": ADMIN_PASSWORD}, headers=h)
    assert r.status_code == 429
    assert len(sent) == 1 and "пароль" in sent[0]
    logs = await client.get("/api/logs/audit", headers=h)
    assert logs.status_code == 200, logs.text
    assert any(e.get("action") == "stepup_lockout" for e in logs.json())


async def test_a_just_used_code_is_not_a_failed_guess(client, tmp_path, monkeypatch, _clean_limits):
    # Время стоит: на границе 30-секундного окна код прошлого шага из «уже
    # использован» становился просто неверным, и тест изредка падал.
    clock = SimpleNamespace(time=lambda now=time.time(): now)
    monkeypatch.setattr(totp, "time", clock)
    monkeypatch.setattr(test_step_up, "time", clock)
    monkeypatch.setenv("NODEROOST_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    (tmp_path / "backups").mkdir()
    (tmp_path / "backups" / NAME).write_bytes(b"archive-bytes")
    h = await _headers(client)
    url = f"/api/backup/file/{NAME}"
    setup = await client.post("/api/auth/2fa/setup", json={"password": ADMIN_PASSWORD}, headers=h)
    secret = setup.json()["secret"]
    used = _code(secret, -1)
    enable = await client.post(
        "/api/auth/2fa/enable", json={"otp": used, "password": ADMIN_PASSWORD}, headers=h
    )
    assert enable.status_code == 200
    h = {"Authorization": f"Bearer {enable.json()['access_token']}"}
    monkeypatch.setattr(ratelimit, "MAX_FAILURES", 2)
    try:
        for _ in range(4):
            r = await client.post(url, json={"password": ADMIN_PASSWORD, "otp": used}, headers=h)
            assert r.status_code == 400
            assert r.json()["detail"] == "Код уже использован — дождитесь следующего"
        code = _code(secret)
        ok = await client.post(
            url, json={"password": ADMIN_PASSWORD, "otp": f"{code[:3]} {code[3:]}"}, headers=h
        )
        assert ok.status_code == 200
    finally:
        monkeypatch.setattr(ratelimit, "MAX_FAILURES", 10)
        off = await client.post(
            "/api/auth/2fa/disable", json={"otp": _code(secret, 1), "password": ADMIN_PASSWORD}, headers=h
        )
        assert off.status_code == 200
        get_settings.cache_clear()


async def test_backup_removed_during_step_up_is_404_and_download_alerts(client, tmp_path, monkeypatch):
    import app.api.backup as backup_api

    monkeypatch.setenv("NODEROOST_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    (tmp_path / "backups").mkdir()
    archive = tmp_path / "backups" / NAME
    archive.write_bytes(b"archive-bytes")
    h = await _headers(client)
    sent: list[str] = []

    async def fake_alert(session, settings, text):
        sent.append(text)

    monkeypatch.setattr(alerts, "security_alert", fake_alert)
    url = f"/api/backup/file/{NAME}"
    try:
        ok = await client.post(url, json={"password": ADMIN_PASSWORD}, headers=h)
        assert ok.status_code == 200
        assert len(sent) == 1 and NAME in sent[0]

        real = backup_api.require_step_up

        async def rotated_meanwhile(*a, **kw):
            await real(*a, **kw)
            archive.unlink()

        monkeypatch.setattr(backup_api, "require_step_up", rotated_meanwhile)
        gone = await client.post(url, json={"password": ADMIN_PASSWORD}, headers=h)
        assert gone.status_code == 404
    finally:
        get_settings.cache_clear()


async def test_admin_from_env_with_a_too_long_password_is_refused():
    from app.bootstrap import _check_env_credentials

    settings = get_settings().model_copy(update={"admin_password": "x" * 129})
    with pytest.raises(RuntimeError):
        _check_env_credentials(settings)
    settings = get_settings().model_copy(update={"admin_user": "u" * 65})
    with pytest.raises(RuntimeError):
        _check_env_credentials(settings)
