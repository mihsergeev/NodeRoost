"""Архив бэкапа и API-ключ headscale выдаются только после повторной проверки:
текущий пароль, а при включенной 2FA и одноразовый код. Одного токена сессии
(его можно угнать) для них мало."""

import base64
import hashlib
import hmac
import struct
import time
from types import SimpleNamespace

from app import totp
from app.config import get_settings

from tests.conftest import ADMIN_PASSWORD

NAME = "noderoost-backup-20261221-120000-000000-0123456789abcdef.tar.gz"


def _code(secret: str, step: int = 0) -> str:
    key = base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", int(time.time()) // 30 + step), hashlib.sha1).digest()
    off = digest[19] & 15
    return "%06d" % ((struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF) % 10**6)


async def _headers(client):
    r = await client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_backup_download_needs_the_password_and_the_2fa_code(client, tmp_path, monkeypatch):
    # Время стоит: если 30-секундное окно сменится по ходу теста, код прошлого
    # шага выйдет из допуска, и включение 2FA изредка отвечало 400.
    clock = SimpleNamespace(time=lambda now=time.time(): now)
    monkeypatch.setattr(totp, "time", clock)
    monkeypatch.setitem(globals(), "time", clock)
    monkeypatch.setenv("NODEROOST_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    (tmp_path / "backups").mkdir()
    (tmp_path / "backups" / NAME).write_bytes(b"archive-bytes")
    h = await _headers(client)
    url = f"/api/backup/file/{NAME}"

    # По одному токену архив больше не отдается: ни старым GET, ни POST без пароля.
    assert (await client.get(url, headers=h)).status_code == 405
    assert (await client.post(url, json={}, headers=h)).status_code == 422
    assert (await client.post(url, json={"password": ADMIN_PASSWORD})).status_code == 401
    wrong = await client.post(url, json={"password": "not-the-password"}, headers=h)
    assert wrong.status_code == 400  # не 401: неверный пароль не выкидывает из сессии
    ok = await client.post(url, json={"password": ADMIN_PASSWORD}, headers=h)
    assert ok.status_code == 200 and ok.content == b"archive-bytes"

    setup = await client.post("/api/auth/2fa/setup", json={"password": ADMIN_PASSWORD}, headers=h)
    secret = setup.json()["secret"]
    enable = await client.post(
        "/api/auth/2fa/enable", json={"otp": _code(secret, -1), "password": ADMIN_PASSWORD}, headers=h
    )
    assert enable.status_code == 200
    h = {"Authorization": f"Bearer {enable.json()['access_token']}"}
    try:
        no_code = await client.post(url, json={"password": ADMIN_PASSWORD}, headers=h)
        assert no_code.status_code == 400 and no_code.json()["detail"] == "otp_required"
        code = _code(secret)
        with_code = await client.post(url, json={"password": ADMIN_PASSWORD, "otp": code}, headers=h)
        assert with_code.status_code == 200 and with_code.content == b"archive-bytes"
        # Код одноразовый: подсмотренный не годится для второго скачивания.
        again = await client.post(url, json={"password": ADMIN_PASSWORD, "otp": code}, headers=h)
        assert again.status_code == 400
    finally:
        # База у тестов общая - возвращаем учетку без 2FA. Коды -1, 0, +1 шаг:
        # сервер принимает окно в один шаг, а каждый код годится один раз.
        off = await client.post(
            "/api/auth/2fa/disable", json={"otp": _code(secret, 1), "password": ADMIN_PASSWORD}, headers=h
        )
        assert off.status_code == 200
        get_settings.cache_clear()


async def test_api_key_is_created_only_after_the_password(client, monkeypatch):
    import app.api.settings as settings_api

    created = []

    class FakeClient:
        async def create_apikey(self, expiration=None):
            created.append(expiration)
            return "hskey-api-fake.1234567890"

    monkeypatch.setenv("NODEROOST_HEADSCALE_API_KEY", "fake-key")
    get_settings.cache_clear()
    monkeypatch.setattr(settings_api, "get_client", lambda settings: FakeClient())
    try:
        h = await _headers(client)
        assert (await client.post("/api/apikeys", json={"expiration_days": 30}, headers=h)).status_code == 422
        wrong = await client.post(
            "/api/apikeys", json={"expiration_days": 30, "password": "not-the-password"}, headers=h
        )
        assert wrong.status_code == 400
        assert created == []
        ok = await client.post(
            "/api/apikeys", json={"expiration_days": 30, "password": ADMIN_PASSWORD}, headers=h
        )
        assert ok.status_code == 200
        assert ok.json()["api_key"] == "hskey-api-fake.1234567890"
        assert len(created) == 1
    finally:
        get_settings.cache_clear()
