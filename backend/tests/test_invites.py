"""Выданные приглашения: список и отзыв."""

from types import SimpleNamespace

import pytest

from app.hs_client import HeadscaleError
from tests.conftest import ADMIN_PASSWORD


class _Hs:
    def __init__(self):
        self.keys, self.nodes, self.deleted, self.down = {}, [], [], False
        self.on_delete = None

    async def ensure_user(self, name):
        return {"id": "1", "name": name}

    async def create_preauthkey(self, user_id, **kw):
        kid = str(len(self.keys) + 1)
        self.keys[kid] = {"id": kid, "key": f"fake-key-{kid}", "used": False}
        return self.keys[kid]

    async def list_preauthkeys(self):
        if self.down:
            raise HeadscaleError("headscale недоступен")
        return list(self.keys.values())

    async def delete_preauthkey(self, key_id):
        self.deleted.append(key_id)
        self.keys.pop(key_id)
        if self.on_delete:
            self.on_delete()

    async def get_nodes(self):
        return self.nodes


@pytest.fixture
async def panel(client, monkeypatch):
    from app.api import enroll as api

    hs = _Hs()
    settings = api.get_settings()
    monkeypatch.setattr(api, "get_client", lambda _s: hs)
    monkeypatch.setattr(api, "require_hs", lambda _s: None)
    monkeypatch.setattr(settings, "headscale_server_url", "https://hs.example.test", raising=False)

    async def free(*a, **k):
        return None

    monkeypatch.setattr(api, "refuse_record_name", free)
    r = await client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    client.headers["Authorization"] = f"Bearer {r.json()['access_token']}"

    async def issue(name):
        r = await client.post(
            "/api/enroll", json={"name": name, "os": "linux", "password": ADMIN_PASSWORD})
        assert r.status_code == 200, r.text
        return r.json()

    async def listed():
        return (await client.get("/api/enroll/invites")).json()

    return SimpleNamespace(client=client, hs=hs, issue=issue, listed=listed)


async def test_revoked_invitation_no_longer_works(panel):
    one, two = await panel.issue("web-1"), await panel.issue("web-2")
    assert {i["name"]: i["opened"] for i in await panel.listed()} == {"web-1": False, "web-2": False}
    path = one["join_url"].removeprefix("https://hs.example.test")
    assert (await panel.client.get(path)).status_code == 200
    shown = next(i for i in await panel.listed() if i["name"] == "web-1")
    assert shown["opened"] and shown["by"] == "admin"
    # ссылка и ключ показаны один раз, под паролем: в списке их нет
    assert path.rsplit("/", 1)[1] not in str(shown) and "fake-key" not in str(shown)

    assert (await panel.client.delete(f"/api/enroll/invites/{one['key_id']}")).status_code == 204
    assert panel.hs.deleted == [one["key_id"]]
    assert (await panel.client.get(path)).status_code == 404
    assert [i["name"] for i in await panel.listed()] == ["web-2"]
    log = (await panel.client.get("/api/logs/audit")).json()
    assert ("invite_revoke", "web-1") in [(e["action"], e["target"]) for e in log]
    # второй раз отзывать нечего, а чужой ключ этой ручкой не удалить
    assert (await panel.client.delete(f"/api/enroll/invites/{one['key_id']}")).status_code == 404
    panel.hs.keys["77"] = {"id": "77", "used": False}
    assert (await panel.client.delete("/api/enroll/invites/77")).status_code == 404
    assert "77" in panel.hs.keys and two["key_id"] in panel.hs.keys


async def test_used_or_deleted_key_is_not_a_pending_invitation(panel):
    one, two = await panel.issue("web-1"), await panel.issue("web-2")
    panel.hs.keys[one["key_id"]]["used"] = True
    del panel.hs.keys[two["key_id"]]
    assert await panel.listed() == []


async def test_revoking_says_that_the_machine_has_already_joined(panel):
    one, two = await panel.issue("web-1"), await panel.issue("web-2")
    node = {"id": "5", "preAuthKey": {"id": one["key_id"]}}
    panel.hs.nodes = [node]
    r = await panel.client.delete(f"/api/enroll/invites/{one['key_id']}")
    assert r.status_code == 409 and not panel.hs.deleted
    # машина успела подключиться, пока ключ удаляли
    panel.hs.on_delete = lambda: panel.hs.nodes.append({"id": "6", "preAuthKey": {"id": two["key_id"]}})
    r = await panel.client.delete(f"/api/enroll/invites/{two['key_id']}")
    assert r.status_code == 409 and panel.hs.deleted == [two["key_id"]]


async def test_revoking_can_be_repeated_when_headscale_was_down(panel):
    one = await panel.issue("web-1")
    panel.hs.down = True
    assert (await panel.client.delete(f"/api/enroll/invites/{one['key_id']}")).status_code == 502
    panel.hs.down = False
    assert [i["name"] for i in await panel.listed()] == ["web-1"]
    assert (await panel.client.delete(f"/api/enroll/invites/{one['key_id']}")).status_code == 204


async def test_links_issued_before_the_update_still_open(client, session_factory):
    import json
    from datetime import datetime, timedelta, timezone

    from app import settings_store

    later = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    async with session_factory() as s:
        await settings_store.set_raw(s, settings_store.JOIN_KEY, json.dumps(
            {"old": {"script": "echo hi", "os": "linux", "expires_at": later}}))
        assert await settings_store.list_invites(s) == []
        await settings_store.drop_invite(s, "1")
        assert await settings_store.take_join_script(s, "old") == "echo hi"
