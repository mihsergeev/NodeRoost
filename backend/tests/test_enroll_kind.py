"""Нода появляется в том разделе, из которого ее добавили, и подключается, даже
если служба Tailscale на машине была выключена."""
import os
import subprocess

import pytest

from app import collector, enroll, enrollkind, policy_apply, settings_store
from app.config import Settings
from tests.conftest import ADMIN_PASSWORD
from tests.test_audit_r7 import SH, needs_sh
from tests.test_invites import panel  # noqa: F401

LATER = "2999-01-01T00:00:00+00:00"
CREATED = "2026-12-27T12:00:00Z"


def _node(nid="5", key="1", **extra):
    return {"id": nid, "name": "web-1", "givenName": "web-1", "online": True, "ipAddresses": ["100.64.0.5"],
            "preAuthKey": {"id": key, "createdAt": CREATED}, **extra}


@pytest.fixture
def pushed(monkeypatch):
    """Ответ headscale на политику: пусто - принял."""
    state = {"err": "", "count": 0}

    async def push(*_a, **_k):
        state["count"] += 1
        return state["err"]

    monkeypatch.setattr(policy_apply, "push_policy", push)
    return state


def _factory(panel):  # noqa: F811
    """База самой панели из заготовки: фикстура session_factory - другая база."""
    return panel.client._transport.app.state.session_factory


async def _wait(session, kind="server", key="1"):
    await settings_store.save_enroll_kind(session, key, kind, until=LATER, by="admin", key_created=CREATED)


async def _apply(session, *nodes):
    return await enrollkind.apply(session, None, Settings(), list(nodes))


async def _kind(session, nid="5"):
    return ((await settings_store.get_node_meta(session)).get(nid) or {}).get("kind")


async def test_server_stays_a_server_when_the_window_was_closed(panel, monkeypatch, pushed):  # noqa: F811
    """Окно закрыли сразу: опроса нет, ноду видит только коллектор."""
    r = await panel.client.post(
        "/api/enroll", json={"name": "web-1", "os": "linux", "kind": "server", "password": ADMIN_PASSWORD})
    assert r.status_code == 200, r.text
    assert [i["kind"] for i in await panel.listed()] == ["server"]
    panel.hs.nodes = [_node(key=r.json()["key_id"]), _node("6", key="other")]

    async def nothing(*_a, **_k):
        return False

    monkeypatch.setattr(collector, "get_client", lambda _s: panel.hs)
    monkeypatch.setattr(collector.dnsrecords, "sync", nothing)
    monkeypatch.setattr(policy_apply, "reconcile_policy", nothing)
    await collector.collect_once(_factory(panel), Settings(headscale_api_key="k"))
    async with _factory(panel)() as s:
        assert (await _kind(s), await _kind(s, "6")) == ("server", None)
        assert await settings_store.get_enroll_kinds(s) == {}
    assert pushed["count"] == 1
    log = (await panel.client.get("/api/logs/audit")).json()
    assert ("admin", "node_meta", "5", "kind=server") in [
        (e["username"], e["action"], e["target"], e["detail"]) for e in log]


async def test_open_window_gets_the_kind_at_once(panel, pushed):  # noqa: F811
    r = await panel.client.post(
        "/api/enroll", json={"name": "web-1", "os": "linux", "kind": "server", "password": ADMIN_PASSWORD})
    panel.hs.nodes = [_node(key=r.json()["key_id"])]
    got = (await panel.client.get("/api/enroll/status", params={"key_id": r.json()["key_id"]})).json()
    assert got["connected"] and got["node"]["kind"] == "server"


async def test_revoked_invitation_forgets_the_kind(panel):  # noqa: F811
    r = await panel.client.post(
        "/api/enroll", json={"name": "web-1", "os": "linux", "kind": "server", "password": ADMIN_PASSWORD})
    async with _factory(panel)() as s:
        assert list(await settings_store.get_enroll_kinds(s)) == [r.json()["key_id"]]
    assert (await panel.client.delete(f"/api/enroll/invites/{r.json()['key_id']}")).status_code == 204
    async with _factory(panel)() as s:
        assert await settings_store.get_enroll_kinds(s) == {}


async def test_kind_waits_until_headscale_takes_the_policy(session, pushed):
    await _wait(session)
    pushed["err"] = "headscale недоступен"
    assert await _apply(session, _node()) == set()
    assert await _kind(session) is None
    pushed["err"] = ""
    assert await _apply(session, _node()) == {"5"}
    assert await _kind(session) == "server"


@pytest.mark.parametrize("known", [{"admin": True}, {"kind": "device", "admin": True}])
async def test_a_choice_made_for_the_machine_is_kept(session, pushed, known):
    """Машина уже была в сети: ее тип и права меняет только человек."""
    await settings_store.set_node_meta(session, "5", **known)
    await _wait(session)
    assert await _apply(session, _node()) == set()
    assert (await settings_store.get_node_meta(session))["5"] == known
    assert await settings_store.get_enroll_kinds(session) == {}


async def test_device_invitation_does_not_demote_a_server(session, pushed):
    await _wait(session, "device")
    assert await _apply(session, _node(approvedRoutes=["10.0.0.0/24"])) == set()
    assert await _kind(session) is None


async def test_kind_goes_only_to_the_node_with_this_key(session, pushed, monkeypatch):
    await _wait(session)
    # тот же номер у другого ключа: базу headscale завели заново
    other = _node(preAuthKey={"id": "1", "createdAt": "2026-01-01T00:00:00Z"})
    assert await _apply(session, other, _node("6", key="")) == set()

    async def blocked(*_a):
        return {"5"}

    # id прежней машины: сначала «Принять машину»
    with monkeypatch.context() as m:
        m.setattr(enrollkind.noderefs, "claim_blocked", blocked)
        assert await _apply(session, _node()) == set()
    assert await _apply(session, _node()) == {"5"}
    # давно истекшее приглашение не ждет вечно
    await settings_store.save_enroll_kind(session, "9", "server", until="2026-01-01T00:00:00+00:00")
    assert await settings_store.get_enroll_kinds(session) == {}


@needs_sh
@pytest.mark.parametrize("unit, active, starts", [
    (True, False, True), (True, True, False), (False, False, False), (True, False, False)])
def test_join_starts_a_stopped_client(tmp_path, unit, active, starts):
    """Клиент стоит, служба выключена: скрипт падал, и повтор не помогал."""
    from tests.test_enroll import _S
    broken = unit and not active and not starts
    if active:
        (tmp_path / "on").touch()
    (tmp_path / "systemctl").write_text(f"""#!/bin/sh
echo "$*" >> "{tmp_path}/systemctl.log"
case "$*" in
  "cat tailscaled.service") exit {0 if unit else 1} ;;
  "is-active --quiet tailscaled") [ -e "{tmp_path}/on" ] ;;
  "start tailscaled") {"exit 1" if broken else f'touch "{tmp_path}/on"'} ;;
  *noderoost-agent*) exit 1 ;;
esac
""")
    (tmp_path / "tailscale").write_text(f"""#!/bin/sh
[ -e "{tmp_path}/on" ] || {{ echo "failed to connect to local tailscaled; it doesn't appear to be running" >&2; exit 1; }}
case "$1" in
  up) touch "{tmp_path}/joined" ;;
  status) printf '{{\\n  "BackendState": "Running",\\n  "Self": {{\\n    "Online": true,\\n    "DNSName": "lab.example.test."\\n  }}\\n}}\\n' ;;
  ip) echo 100.64.0.1 ;;
esac
""")
    for name in ("systemctl", "tailscale"):
        (tmp_path / name).chmod(0o755)
    done = subprocess.run(
        [SH], input=enroll.build_script("linux", _S, "test-key", "lab").replace("/dev/net/tun", "/dev/null"),
        text=True, capture_output=True,
        timeout=30, env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    calls = (tmp_path / "systemctl.log").read_text().splitlines()
    joined = active or starts
    assert (tmp_path / "joined").exists() is joined and (done.returncode == 0) is joined, done.stderr
    assert ("start tailscaled" in calls) is (starts or broken)
    assert ("enable tailscaled" in calls) is unit
    if broken:
        assert "служба tailscaled не запустилась" in done.stderr
    if not unit:
        assert "служба tailscaled на машине не запущена" in done.stderr
