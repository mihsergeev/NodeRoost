"""Регрессии одиннадцатого круга аудита."""
import io
import os
import subprocess
import tarfile

import pytest
from sqlalchemy import text

from tests.conftest import ADMIN_PASSWORD
from tests.test_audit_1221_r3 import OPS, _between
from tests.test_audit_r7 import SH, needs_sh, node  # noqa: F401
from tests.test_audit_r9 import _gnu_tar, _router, hook  # noqa: F401


@needs_sh
@pytest.mark.skipif(not _gnu_tar(), reason="requires GNU tar")
def test_restore_size_limit_with_an_impossible_date(tmp_path):
    """mtime 2^62 tar печатает одним числом: колонки съезжали, и предел не действовал."""
    block = _between((OPS / "restore.sh").read_text(encoding="utf-8"),
                     'if ! tar --numeric-owner -tvzf "$ARCHIVE"', "unset _free_kb\n")
    archive, out = tmp_path / "a.tar.gz", tmp_path / "out"
    out.mkdir()
    size = 65 * 1024 * 1024
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("panel.json")
        info.size, info.mtime = size, 2 ** 62
        tar.addfile(info, io.BytesIO(b"0" * size))
    got = subprocess.run([SH, "-c", f"set -eu\n{block}"], capture_output=True, text=True, encoding="utf-8",
                         env={"PATH": "/usr/bin:/bin", "TMP": str(out), "ARCHIVE": str(archive)})
    assert got.returncode == 1 and "дата" in got.stderr


def test_database_healthcheck_skips_the_first_run_server():
    """Временный сервер initdb слушает только сокет, и проверка по нему обрывала установку."""
    text = (OPS.parent / "compose.yml").read_text(encoding="utf-8")
    assert text.count("pg_isready") == 1 and "pg_isready -h 127.0.0.1 " in text


# --- вход и API ---

@pytest.fixture
async def auth(client):
    r = await client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_database_errors_do_not_show_the_values(session):
    """Настройки лежат в базе целиком: обрыв связи уносил в журнал закрытый ключ CA."""
    with pytest.raises(Exception) as caught:
        await session.execute(text("INSERT INTO no_such_table VALUES (:v)"), {"v": "SECRET-MARK"})
    assert "no_such_table" in str(caught.value) and "SECRET-MARK" not in str(caught.value)


async def test_password_with_nul_is_refused(client, auth):
    r = await client.post("/api/auth/password", headers=auth,
                          json={"current_password": ADMIN_PASSWORD, "new_password": "Abc\0defgh"})
    assert r.status_code == 422, r.text


@pytest.mark.parametrize("method,url,body", [
    ("PUT", "/api/tailscale-version", '{"version": "1.106.\u0663"}'),
    ("DELETE", "/api/auth/devices/2147483648", ""),
    ("POST", "/api/nodes/1/tags", '{"tags": ["\\ud800"], "base": []}'),
    ("PUT", "/api/hs-info/dns", '{"nameservers": ["\\ud800"]}'),
    ("PUT", "/api/policy/rules", '{"rules": [{"src": "*", "dst": "\\ud800", "ports": "*"}]}'),
])
async def test_bad_input_is_an_error_of_the_client(client, auth, method, url, body):
    r = await client.request(method, url, content=body.encode(),
                             headers={**auth, "Content-Type": "application/json"})
    assert r.status_code == 422, r.text


# --- политика и проверка доступа ---

def _pairs(policy: str) -> set[tuple[str, str]]:
    import json
    return {(s, d) for a in json.loads(policy)["acls"] for s in a["src"] for d in a["dst"]}


def test_policy_of_a_large_network_fits_into_headscale():
    """Запись на каждую пару «источник x адрес»: после 4 МБ headscale отвергал любую политику."""
    from app import aclgen, routing
    nodes = [{"id": str(i), "ipAddresses": [f"100.64.{i // 250}.{i % 250 + 1}"], "tags": []} for i in range(210)]
    directions = {str(d): {"via": "900", "src_kind": "devices", "dst": "x", "ports": "443",
                           "ips": [f"45.{d}.0.{k}" for k in range(1, 7)]} for d in range(22)}
    rules = routing.acl_rules(directions, [n["id"] for n in nodes], [])
    assert len(rules) == 210 * 22 * 6
    policy = aclgen.generate_policy(rules, nodes, device_ips=[n["ipAddresses"][0] for n in nodes])
    assert len(policy) < 100_000
    assert _pairs(policy) == {
        (n["ipAddresses"][0], f"45.{d}.0.{k}:443") for n in nodes for d in range(22) for k in range(1, 7)}


def test_merged_policy_gives_nothing_new():
    from app import aclgen
    nodes = [{"id": i, "ipAddresses": [f"100.64.0.{i}"], "tags": []} for i in "1234"]
    pairs = [("1", "3", "22"), ("2", "3", "22"), ("1", "4", "22"), ("2", "4", "443"), ("1", "3", "443")]
    rules = [{"src": {"kind": "node", "value": s}, "dst": {"kind": "node", "value": d}, "ports": p}
             for s, d, p in pairs]
    policy = aclgen.generate_policy(rules, nodes, server_ips=["100.64.0.3", "100.64.0.4"])
    assert _pairs(policy) == {(f"100.64.0.{s}", f"100.64.0.{d}:{p}") for s, d, p in pairs}


async def _check(session, nodes, rules, dst, port):
    from app import accesscheck, policy_apply, settings_store
    from app.config import Settings
    from tests.test_access_terms import _HS
    hs = _HS()
    hs.nodes = [{"id": "3", "givenName": "n3", "ipAddresses": ["100.64.0.3"], "tags": [], "online": True}, *nodes]
    await settings_store.set_acl_rules(session, [
        {"src": {"kind": "node", "value": "3"}, "dst": {"kind": "cidr", "value": d}, "ports": p} for d, p in rules])
    hs.policy = await policy_apply.build_policy(session, hs, Settings())
    return await accesscheck.check(session, hs, Settings(), "3", "", dst, port)


@pytest.mark.parametrize("allowed", [False, True])
async def test_access_check_knows_the_exit_through_the_router(session, allowed):
    """Адрес раздает шлюз выхода, разрешенный источнику: там открыты все порты."""
    from app import exitvia, settings_store
    routes = ["45.5.5.10/32", "0.0.0.0/0", "::/0"]
    gw = {**_router("4", "45.5.5.10/32", subnetRoutes=["45.5.5.10/32"]), "availableRoutes": routes,
          "approvedRoutes": routes, "tags": [exitvia.gateway_tag("4")]}
    await settings_store.set_node_meta(session, "4", kind="server", exit_gateway=True)
    await settings_store.set_node_meta(session, "3", exit_via=["4"] if allowed else [])
    got = await _check(session, [gw], [("45.5.5.10/32", "80")], "45.5.5.10", 8080)
    assert got["verdict"] == ("ok" if allowed else "blocked"), got
    assert ("exit_opens" in [n["code"] for n in got["notes"]]) is allowed


async def test_access_check_takes_the_wider_net_when_the_exact_one_is_not_given(session):
    got = await _check(session, [_router("4", "45.5.0.0/16", subnetRoutes=["45.5.0.0/16"]),
                                 _router("5", "45.5.5.10/32", subnetRoutes=["45.5.5.10/32"])],
                       [("45.5.1.0/24", "443")], "45.5.5.10", 443)
    assert (got["verdict"], got["via"]) == ("blocked", "n4"), got


async def test_certificate_without_an_agent_is_not_promised(session):
    from app import settings_store
    from app.api import settings as api
    rec = {"name": "nas.mesh", "node_id": "1", "ip": "", "enabled": True, "cert": True}
    for agents, want in (({}, "no_agent"), ({"1": {"last_poll": "2026-12-26T00:00:00+00:00"}}, "issuing")):
        await settings_store.set_agent_all(session, agents)
        got = await api._records_out(session, [rec], [], {}, "")
        assert got.records[0].cert_status == want


# --- агент и подключение ---

@needs_sh
@pytest.mark.skipif(not os.access("/run", os.W_OK), reason="нужна запись в /run")
@pytest.mark.parametrize("broken", ["mktemp", "lock"])
def test_full_or_read_only_disk_keeps_the_server_reachable(node, broken):  # noqa: F811
    """С полным диском systemd дает пустой /tmp только для чтения: прогон обрывался до
    правил для входящих, и после перезагрузки сервер с выходом молчал снаружи."""
    assert len(node().rules) == 4
    (node.box / "rules").unlink()
    if broken == "mktemp":
        (node.bin / "mktemp").write_text(
            '#!/bin/sh\ncase "$*" in *"-p /run"*) exec /usr/bin/env -i /bin/sh -c "mkdir /run/nr-test-$$ && echo /run/nr-test-$$";; esac\nexit 1\n',
            encoding="utf-8")
        (node.bin / "mktemp").chmod(0o755)
    else:
        lock = node.box / "agent/.lock"
        lock.unlink()
        lock.mkdir()
    done = node(HTTP="502")
    assert len(done.rules) == 4, done.err


@needs_sh
@pytest.mark.parametrize("state, off", [("NeedsLogin", True), ("Running", False)])
def test_deleted_node_gets_its_internet_back(node, state, off):  # noqa: F811
    """Tailscale держит выход и после удаления ноды; у перевыпущенного токена 404 тот же."""
    assert node().saved
    (node.bin / "tailscale").write_text(
        f'''#!/bin/sh\necho "$*" >> "$BOX/tailscale"\n[ "$1" != status ] || echo \'  "BackendState": "{state}",\'\n''',
        encoding="utf-8")
    done = node(HTTP="404")
    assert ("set --exit-node=" in done.tailscale) is off, done.err
    assert (node.box / "agent/panel-route").exists() is not off
    assert done.saved is not off


@needs_sh
def test_cut_answer_changes_nothing(node):  # noqa: F811
    assert node().saved
    done = node(use_exit="", tail="")
    assert not any(c.startswith("set") for c in done.tailscale)


@needs_sh
@pytest.mark.parametrize("ahead", [False, True])
def test_update_attempt_from_the_future_is_not_a_pause(node, ahead):  # noqa: F811
    import time
    from app import agent
    release = agent.release() + 1
    home = node.box / "agent"
    (home / ".update-rel").write_text(f"{release}\n")
    (home / ".update-try").write_text(f"{int(time.time()) + (864000 if ahead else -60)}\n")
    done = node(extra=f"update={release}\n")
    assert ("обновление агента" in done.err.lower() or "обновления" in done.err.lower()) is ahead, done.err


@needs_sh
@pytest.mark.parametrize("state, key, forced", [
    ("NeedsLogin", "true", True), ("NeedsLogin", "false", False), ("Running", "true", False)])
def test_join_after_the_node_was_deleted(tmp_path, state, key, forced):
    """Клиент удаленной ноды еще работает: up без --force-reauth не завершался."""
    from app import enroll
    from tests.test_enroll import _S
    (tmp_path / "tailscale").write_text(f"""#!/bin/sh
echo "$*" >> "{tmp_path}/calls"
case "$1" in
  status) printf '{{\\n  "BackendState": "{state}",\\n  "HaveNodeKey": {key},\\n  "Self": {{\\n    "Online": true,\\n    "DNSName": "lab.example.test."\\n  }}\\n}}\\n' ;;
  ip) echo 100.64.0.1 ;;
esac
""")
    (tmp_path / "tailscale").chmod(0o755)
    subprocess.run([SH], input=enroll.build_script("linux", _S, "test-key", "lab"), text=True, check=True,
                   capture_output=True, timeout=20, env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    up = [c for c in (tmp_path / "calls").read_text().splitlines() if c.startswith("up ")]
    assert len(up) == 1 and ("--force-reauth" in up[0]) is forced


# --- алерты ---

@pytest.mark.parametrize("what", ["node", "headscale", "agent"])
@pytest.mark.parametrize("slow", [True, False])
async def test_recovery_is_told_when_the_channel_answered_too_late(hook, session, monkeypatch, what, slow):  # noqa: F811
    """Канал принял «офлайн», но ответил позже срока: «снова онлайн» не приходило никогда.
    А если он отказал, о падении никто не знает, и сообщать о возвращении нечего."""
    from datetime import datetime, timedelta, timezone

    from app import alerts, settings_store
    from app.config import Settings

    async def cfg(*a, **k):
        return hook.cfg

    monkeypatch.setattr(settings_store, "get_alert_config", cfg)
    for name, value in (("_hs_up", True), ("_hs_maybe", False), ("_hs_fail_streak", 0), ("_hs_down_since", None),
                        ("_agent_silent", set()), ("_agent_maybe", set()), ("_silent_loaded", False),
                        ("_down_streak", {}), ("_STARTED", datetime(2000, 1, 1, tzinfo=timezone.utc))):
        monkeypatch.setattr(alerts, name, value)
    monkeypatch.setattr(alerts, "_lost_track", lambda *a: False)
    st = Settings(node_down_misses=1, agent_silent_minutes=10)

    async def cycle(ok):
        hook.got.clear()
        if what == "node":
            await alerts.reconcile_nodes(session, st, {"1": ok}, {"1": "srv-1"})
        elif what == "headscale":
            await alerts.reconcile_selfcheck(session, st, ok)
        else:
            poll = (datetime.now(timezone.utc) - timedelta(minutes=0 if ok else 30)).isoformat()
            await alerts.reconcile_agents(
                session, st, {"1": {"last_poll": poll, "last_applied": poll}}, {"1": "srv-1"}, {"1": True})
        return len(hook.got)

    assert await cycle(True) == 0
    hook.error = hook.slow if slow else hook.refused
    assert await cycle(False) == 1
    hook.error = None
    assert await cycle(True) == (1 if slow else 0)
    assert await cycle(True) == 0
