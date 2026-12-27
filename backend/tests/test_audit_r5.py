"""Регрессии пятого круга аудита (0.36.0)."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sqlalchemy import select

from app import (
    access_expiry, alerts, autobackup, ca, certs, collector, noderefs, policy_apply, restore_panel,
    routing, ruleterm, settings_store,
)
from app.config import Settings
from app.models import AuditLog, Certificate, NodeMetricSample, NodeStatus, User
from tests.test_access_terms import SETTINGS, _HS, _at, _check, _codes, _put, _rule, _seed, _stored
from tests.test_access_terms import _node as _net_node
from tests.test_certs import _csr
from tests.test_r4_agent import _apply_sh, _between
from tests.test_r4_auth import STEP_UP, _login, api  # noqa: F401
from tests.test_r4_refs import dns_env  # noqa: F401

SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(not SH, reason="нужен POSIX sh")


@pytest.fixture
def channel(monkeypatch):
    """Канал алертов: пока down, не принимает ничего."""

    class Channel:
        down = True
        got: list[str] = []

    ch = Channel()
    ch.got = []

    async def send(_cfg, text, _link=None):
        if ch.down:
            return ["Telegram: fixture"]
        ch.got.append(text)
        return []

    async def config(_session, _settings):
        return {"telegram_token": "t", "telegram_chat": "1", "webhook": "", "down_delay_minutes": 0}

    monkeypatch.setattr(alerts, "send_alert", send)
    monkeypatch.setattr(settings_store, "get_alert_config", config)
    alerts._down_streak.clear()
    alerts._agent_silent.clear()
    monkeypatch.setattr(alerts, "_STARTED", datetime(2000, 1, 1, tzinfo=timezone.utc))
    return ch


# --- алерт, который не принял ни один канал, повторяется ----------------------


async def test_key_expiry_alert_is_retried(session, channel):
    session.add(NodeStatus(node_id="1", name="db", online=True,
                           changed_at=datetime.now(timezone.utc)))
    await session.commit()
    nodes = [{"id": "1", "name": "db",
              "expiry": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()}]
    st = Settings(key_expiry_warn_days=7)
    await collector._check_key_expiry(session, st, nodes)
    channel.down = False
    for _ in range(2):
        await collector._check_key_expiry(session, st, nodes)
    assert len(channel.got) == 1 and "истекает" in channel.got[0]


async def test_backup_alerts_are_retried(session_factory, channel, monkeypatch):
    monkeypatch.setattr(autobackup, "_last_ok", True)
    st = Settings()
    await autobackup._report(session_factory, st, False, "backup failed")
    channel.down = False
    for _ in range(2):
        await autobackup._report(session_factory, st, False, "backup failed")
    assert channel.got == ["backup failed"]
    channel.down = True
    await autobackup._report(session_factory, st, True)
    channel.down = False
    for _ in range(2):
        await autobackup._report(session_factory, st, True)
    assert len(channel.got) == 2 and "снова проходит" in channel.got[1]


async def test_node_recovery_alert_is_retried(session, channel):
    st = Settings(node_down_misses=1)

    async def tick(online: bool):
        await alerts.reconcile_nodes(session, st, {"1": online}, {"1": "db"}, {"1": "server"})

    channel.down = False
    await tick(True)
    await tick(False)
    channel.down = True
    await tick(True)
    channel.down = False
    for _ in range(2):
        await tick(True)
    assert [("офлайн" in t, "снова онлайн" in t) for t in channel.got] == [
        (True, False), (False, True)
    ]


async def test_node_down_again_before_its_recovery_was_told(session, channel):
    st = Settings(node_down_misses=1)

    async def tick(online: bool):
        await alerts.reconcile_nodes(session, st, {"1": online}, {"1": "db"}, {"1": "server"})

    channel.down = False
    await tick(True)
    await tick(False)
    channel.down = True
    await tick(True)
    await tick(False)
    channel.down = False
    await tick(False)
    assert len(channel.got) == 1  # об «офлайн» уже сказали, второй раз не нужно
    await tick(True)
    assert len(channel.got) == 2 and "снова онлайн" in channel.got[1]


async def _agent_tick(session, minutes_silent: int):
    now = datetime.now(timezone.utc)
    seen = (now - timedelta(minutes=minutes_silent)).isoformat()
    await alerts.reconcile_agents(
        session, Settings(agent_silent_minutes=10),
        {"1": {"last_poll": seen, "last_applied": seen}}, {"1": "db"}, {"1": True},
    )


async def test_agent_is_not_silent_right_after_its_node_returned(session, channel):
    channel.down = False
    status = NodeStatus(node_id="1", name="db", online=True,
                        changed_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    session.add(status)
    await session.commit()
    await _agent_tick(session, 120)
    assert channel.got == []
    status.changed_at = datetime.now(timezone.utc) - timedelta(minutes=20)
    await session.commit()
    await _agent_tick(session, 120)
    assert len(channel.got) == 1 and "молчит уже 20 мин" in channel.got[0]


async def test_agent_recovery_alert_is_retried(session, channel):
    channel.down = False
    await _agent_tick(session, 120)
    channel.down = True
    await _agent_tick(session, 0)
    channel.down = False
    for _ in range(2):
        await _agent_tick(session, 0)
    assert len(channel.got) == 2 and "снова забирает" in channel.got[1]


# --- восстановление ------------------------------------------------------------


async def _restore(tmp_path, session_factory, monkeypatch, data: dict) -> None:
    dump = tmp_path / "panel.json"
    dump.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(restore_panel, "create_engine_and_factory",
                        lambda _: (session_factory.kw["bind"], session_factory))
    await restore_panel.restore_panel(str(dump))


async def _root_and_leaf(session_factory) -> dict:
    """Архив со старым корнем; в базе после этого новый корень и лист от него."""
    async with session_factory() as s:
        await ca.ensure_root(s, "Fixture")
        old = [{"key": k, "value": await settings_store.get_raw(s, k)}
               for k in (ca.CA_KEY, ca.CA_CERT)]
        await ca.rotate(s)
        s.add(Certificate(name="nas.lab", node_id="1", status="ok",
                          cert_pem=await ca.sign_csr(s, "nas.lab", _csr("nas.lab")),
                          not_after=datetime.now(timezone.utc) + timedelta(days=80)))
        await s.commit()
    return {"app_settings": old, "users": []}


async def test_restoring_another_root_drops_its_certificates(tmp_path, session_factory, monkeypatch):
    dump = await _root_and_leaf(session_factory)
    async with session_factory() as s:
        same = [{"key": k, "value": await settings_store.get_raw(s, k)}
                for k in (ca.CA_KEY, ca.CA_CERT)]
    await _restore(tmp_path, session_factory, monkeypatch, {"app_settings": same, "users": []})
    async with session_factory() as s:
        assert len(await certs.all_certs(s)) == 1  # корень тот же - листы годны
    await _restore(tmp_path, session_factory, monkeypatch, dump)
    async with session_factory() as s:
        assert await certs.all_certs(s) == []


async def test_a_leaf_of_another_root_is_never_reused(session_factory):
    from cryptography import x509

    csr = _csr("nas.lab")
    async with session_factory() as s:
        await ca.ensure_root(s, "Fixture")
        first = (await certs.issue(s, Settings(), "nas.lab", "1", csr)).cert_pem
        assert (await certs.issue(s, Settings(), "nas.lab", "1", csr)).cert_pem == first
        await ca.rotate(s)
        leaf = (await certs.issue(s, Settings(), "nas.lab", "1", csr)).cert_pem
        root = await ca.root_cert(s)
    x509.load_pem_x509_certificate(leaf.encode()).verify_directly_issued_by(
        x509.load_pem_x509_certificate(root.encode())
    )


async def test_restore_into_an_empty_database_revives_no_token(tmp_path, session_factory, monkeypatch):
    from sqlalchemy import select

    await _restore(tmp_path, session_factory, monkeypatch, {"users": [
        {"username": "demo", "password_hash": "fixture", "token_version": 3},
    ]})
    async with session_factory() as s:
        assert (await s.scalar(select(User))).token_version > 1000


# --- агент ---------------------------------------------------------------------

TOOLS = """
log() { echo "$*" >> "$W/calls"; }
systemctl() { log "systemctl $*"; return 0; }
sysctl() { return 0; }
ss() { return 1; }
ip() { return 1; }
iptables() { return 1; }
ip6tables() { return 1; }
openssl() { return 1; }
timeout() { shift; "$@"; }
tailscale() {
  log "tailscale $*"
  case "$*" in *--exit-node=$BROKEN_EXIT*) return 1;; esac
}
curl() {
  cat > /dev/null
  while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift;; x|x/*) url=$1;; esac; shift; done
  case "$url" in
    x) cat "$W/want" > "$out"; printf '200 0.1';;
    */manifest) if [ -n "$TERM_ON_MANIFEST" ]; then kill -TERM $$; fi; return 22;;
  esac
}
"""


@pytest.fixture
def agent_run(tmp_path):
    """Полный прогон apply.sh с подмененными командами: (вызовы, stderr, код)."""
    text = _apply_sh(tmp_path).replace("/etc/sysctl.d", tmp_path.as_posix())
    body = tmp_path / "run.sh"
    body.write_text(TOOLS + text, encoding="utf-8", newline="\n")

    def run(want: str, **env):
        (tmp_path / "want").write_text(want, encoding="utf-8", newline="\n")
        (tmp_path / "calls").write_text("", encoding="utf-8")
        r = subprocess.run(
            [SH, str(body)], capture_output=True, text=True, encoding="utf-8", timeout=30,
            env={**os.environ, "W": tmp_path.as_posix(), "BROKEN_EXIT": "none",
                 "TERM_ON_MANIFEST": "", **env},
        )
        calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
        return [c for c in calls if c.startswith("tailscale set")], r.stderr, r.returncode

    run.state = tmp_path / "state"
    return run


def _want(routes="", use_exit="", update="") -> str:
    return f"routes={routes}\nexit=false\nuse_exit={use_exit}\nmesh_dns=\nupdate={update}\nscript=x\n"


@needs_sh
def test_a_half_applied_change_is_undone(agent_run):
    first = _want("10.20.0.0/24")
    assert agent_run(first)[2] == 0 and agent_run.state.exists()
    assert agent_run(first)[0] == []  # без перемен ничего не трогаем
    calls, _, rc = agent_run(_want("10.99.0.0/16", "100.64.0.77"), BROKEN_EXIT="100.64.0.77")
    assert rc != 0 and any("10.99.0.0/16" in c for c in calls)
    calls, _, rc = agent_run(first)
    assert rc == 0 and any("--advertise-routes=10.20.0.0/24" in c for c in calls)


@needs_sh
def test_a_stopped_run_does_not_apply_an_empty_state(agent_run):
    want = _want("10.20.0.0/24", "100.64.0.4")
    assert agent_run(want)[2] == 0
    calls, _, rc = agent_run(_want("10.20.0.0/24", "100.64.0.4", "99999"), TERM_ON_MANIFEST="1")
    assert calls == [] and rc == 143


@needs_sh
def test_a_failed_download_is_not_called_a_forgery(agent_run):
    if not shutil.which("openssl"):
        pytest.skip("нужен openssl")
    err = agent_run(_want(update="99999"))[1]
    assert "не скачалось" in err and "ПОДПИСЬ" not in err


@needs_sh
def test_every_connection_is_shown_to_the_panel_in_turn(tmp_path):
    text = _between(_apply_sh(tmp_path), '    cut -d\' \' -f1-3', '  } > "$TMPD/ask"')
    conns = [f"100.64.0.1 {n} 1 a b" for n in range(1, 4501)]
    (tmp_path / "conns").write_text("\n".join(conns) + "\n", encoding="utf-8", newline="\n")
    script = tmp_path / "s.sh"
    script.write_text('date() { echo "$T"; }\n' + text, encoding="utf-8", newline="\n")
    seen: set[str] = set()
    for minute in range(3):
        r = subprocess.run(
            [SH, str(script)], capture_output=True, text=True, timeout=30,
            env={**os.environ, "TMPD": tmp_path.as_posix(), "T": str(1_800_000_000 + minute * 60)},
        )
        part = r.stdout.splitlines()
        assert len(part) == 2000, r.stderr
        seen.update(part)
    assert len(seen) == 4500


@needs_sh
def test_removal_lifts_the_forced_exit_first(tmp_path):
    from app import agent

    home = tmp_path / "home"
    home.mkdir()
    (home / "state").write_text("routes=\nuse_exit=100.64.0.4\n", encoding="utf-8")
    script = tmp_path / "remove.sh"
    text = agent.build_remove()
    head = text[: text.index("rm -f /etc/systemd/system")]
    head += "\n}\n"  # скрипт - один блок (0.38)
    script.write_text(TOOLS + "id() { echo 0; }\n" + head.replace("/lib65/noderoost-agent", home.as_posix()),
                      encoding="utf-8", newline="\n")
    (tmp_path / "calls").write_text("", encoding="utf-8")
    subprocess.run([SH, str(script)], check=True, timeout=30,
                   env={**os.environ, "W": tmp_path.as_posix(), "BROKEN_EXIT": "none"})
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert calls == [
        "systemctl disable --now noderoost-agent.timer",
        "systemctl kill -s KILL noderoost-agent.service",
        "systemctl stop noderoost-agent.service",
        "tailscale set --exit-node=",
    ]


def test_reconnecting_makes_the_agent_apply_its_state_again():
    from app import enroll

    text = enroll.build_script("linux", Settings(), "key", "db")
    up = text.index("tailscale up --reset --login-server")
    assert text.index('rm -f "$AGENT_STATE"') < up < text.rindex('"$AGENT_STATE"')


# --- обрыв соединений ----------------------------------------------------------


def test_a_long_journal_line_counts_what_did_not_fit():
    from app import sessions

    rows = [f"client-{n} → db : {n}" for n in range(900)]
    text = sessions._joined(rows)
    shown = text.count("; ") + 1
    assert len(text) < 2000 and text.endswith(f" и еще {900 - shown}")
    assert sessions._joined(rows[:2]) == "; ".join(rows[:2])


def test_many_connections_are_judged_quickly():
    from types import SimpleNamespace

    from app import sessions

    nodes = [{"id": str(n), "givenName": f"n{n}", "tags": [],
              "ipAddresses": [f"100.64.{n // 250}.{n % 250 + 1}"]} for n in range(300)]
    rules = [{"src": {"kind": "cidr", "value": f"100.64.{n % 250}.0/24"},
              "dst": {"kind": "node", "value": "0"}, "ports": "443"} for n in range(300)]
    inp = SimpleNamespace(nodes=nodes, server_ips=[], device_ips=[], rules=rules,
                          admin_rules=[], route_rules=[], reused=set())
    conns = {n + 2: ("100.64.1.9", 22, 10000 + n) for n in range(2000)}
    began = time.monotonic()
    assert len(sessions.denied(inp, "0", {"100.64.0.1"}, conns)) == 2000
    assert time.monotonic() - began < 2


# --- подключение, правила, маршруты -------------------------------------------------


class _Net(_HS):
    async def get_node(self, nid):
        return next((n for n in self.nodes if n["id"] == str(nid)), None)

    async def rename_node(self, nid, name):
        node = await self.get_node(nid)
        node["givenName"] = name
        return {"node": node}

    async def set_node_tags(self, nid, tags):
        node = await self.get_node(nid)
        node["tags"] = tags
        return node

    async def approve_routes(self, nid, routes):
        node = await self.get_node(nid)
        node["approvedRoutes"] = list(routes)
        return node

    async def ensure_user(self, *_a):
        return {"id": "1"}

    async def create_preauthkey(self, *_a, **_k):
        return {"id": "9", "key": "k"}

    async def list_preauthkeys(self):
        return []

    async def delete_preauthkey(self, key_id):
        self.deleted_keys = [*getattr(self, "deleted_keys", []), key_id]


@pytest.fixture
def net(monkeypatch):
    from app.api import enroll, nodes, policy

    fake = _Net()
    for module in (enroll, nodes, policy):
        monkeypatch.setattr(module, "get_client", lambda _s: fake)
        monkeypatch.setattr(module, "require_hs", lambda _s: None)
    monkeypatch.setattr(access_expiry, "get_client", lambda _s: fake)
    monkeypatch.setattr(access_expiry, "_failing_since", None)
    monkeypatch.setattr(access_expiry, "_stuck_alerted", False)
    return fake


async def _pushed(factory, net) -> None:
    async with factory() as s:
        net.policy = await policy_apply.build_policy(s, net, SETTINGS)


async def test_enroll_status_renames_only_what_was_enrolled(api, net):  # noqa: F811
    """Имя в адресе запроса не переименовывает ноду, подключенную когда-то раньше."""
    h = await _login(api)
    net.nodes[1]["preAuthKey"] = {"id": "2"}
    before = net.nodes[1]["givenName"]
    r = await api.get("/api/enroll/status?key_id=2&hostname=other", headers=h)
    assert r.json()["connected"] is True
    assert net.nodes[1]["givenName"] == before

    r = await api.post("/api/enroll", headers=h, json={"name": "new-net", "os": "linux", **STEP_UP})
    assert r.status_code == 200, r.text
    net.nodes[1]["preAuthKey"] = {"id": "9"}
    r = await api.get("/api/enroll/status?key_id=9", headers=h)
    assert (r.json()["reused_from"], r.json()["node"]["name"]) == (before, "new-net")
    async with api.factory() as s:
        assert "node_rename" in {a.action for a in await s.scalars(select(AuditLog))}
    # второй опрос не отменяет имя, данное потом вручную
    net.nodes[1]["givenName"] = "by-hand"
    await api.get("/api/enroll/status?key_id=9", headers=h)
    assert net.nodes[1]["givenName"] == "by-hand"


async def test_a_taken_name_does_not_hang_the_enrollment(api, net):  # noqa: F811
    h = await _login(api)
    taken = net.nodes[1]["givenName"]
    await api.post("/api/enroll", headers=h, json={"name": taken, "os": "linux", **STEP_UP})
    net.nodes.append(_net_node("6", "100.64.0.6", "db-x1y2z3", preAuthKey={"id": "9"}))
    r = await api.get("/api/enroll/status?key_id=9", headers=h)
    assert r.status_code == 200, r.text
    assert (r.json()["connected"], r.json()["name_busy"]) == (True, True)
    assert r.json()["node"]["name"] == "db-x1y2z3"


@pytest.mark.parametrize("how", ["tags", "routes"])
async def test_losing_the_server_kind_does_not_mute_rules(api, net, how):  # noqa: F811
    """Сервером ноду делала последняя роль или подсеть: правила на нее не гаснут молча."""
    h = await _login(api)
    target = "2" if how == "tags" else "4"
    if how == "routes":
        net.nodes[3]["tags"] = []
    await _seed(api.factory, [_rule(dst=target)])
    await _pushed(api.factory, net)
    r = await api.post(f"/api/nodes/{target}/{how}", headers=h, json={how: []})
    if how == "tags":  # последняя роль снята, а нода осталась сервером
        assert r.status_code == 200 and r.json()["kind"] == "server", r.text
        return
    assert r.status_code == 400 and "цель правил доступа" in r.json()["detail"], r.text
    await _seed(api.factory, [])
    r = await api.post(f"/api/nodes/{target}/{how}", headers=h, json={how: [], **STEP_UP})
    assert r.status_code == 200, r.text


async def test_a_dead_rule_does_not_block_revoking_another(api, net):  # noqa: F811
    h = await _login(api)
    net.nodes[1]["tags"] = []  # цель первого правила уже устройство
    dead = _rule(dst="2")
    await _seed(api.factory, [dead, _rule(src="3", dst="5", ports="443")])
    r = await _put(api, h, [dead])
    assert r.status_code == 200, r.text
    assert len(await _stored(api.factory)) == 1
    r = await _put(api, h, [dead, _rule(src="3", dst="2", ports="443")])
    assert r.status_code == 400, r.text


async def test_agent_revocation_keeps_a_ruled_node_a_server(session, net):
    node = net.nodes[3]
    node.update(tags=[], availableRoutes=[], approvedRoutes=["10.9.0.0/24"])
    await settings_store.set_acl_rules(session, [_rule(dst="4")])
    await settings_store.set_agent_all(session, {"4": {"routes": [], "panel_approved": ["10.9.0.0/24"]}})
    await routing.reconcile_approvals(session, net)
    assert node["approvedRoutes"] == []
    assert (await settings_store.get_node_meta(session))["4"]["kind"] == "server"


async def test_saving_approvals_keeps_a_pending_agent_route(api, net):  # noqa: F811
    """Маршрут агенту только что задали, нода его еще не раздала: сохранение галок
    его не стирает и ручным одобрением не делает."""
    h = await _login(api)
    net.nodes[3].update(availableRoutes=["10.9.0.0/24"], approvedRoutes=["10.9.0.0/24"])
    async with api.factory() as s:
        await settings_store.set_agent_all(s, {"4": {"token": "t", "routes": ["10.8.0.0/24"]}})
        await s.commit()
    for sent in (["10.9.0.0/24"], ["10.9.0.0/24", "10.8.0.0/24"]):
        r = await api.post("/api/nodes/4/routes", headers=h, json={"routes": sent})
        assert r.status_code == 200, r.text
        assert net.nodes[3]["approvedRoutes"] == ["10.9.0.0/24"]
        async with api.factory() as s:
            assert (await settings_store.get_agent_all(s))["4"]["routes"] == ["10.8.0.0/24"]


async def test_public_address_behind_a_node_is_direct_without_a_rule(api, net):  # noqa: F811
    h = await _login(api)
    net.nodes[3].update(availableRoutes=["8.8.4.4/32"], approvedRoutes=["8.8.4.4/32"])
    async with api.factory() as s:
        await settings_store.set_routing(s, {"d1": {
            "src": ["1"], "src_kind": "node", "via": "4", "dst": "8.8.4.4", "ips": ["8.8.4.4"],
            "ports": "443",
        }})
        await s.commit()
    await _pushed(api.factory, net)
    r = await _check(api, h, src="1", dst_ip="8.8.4.4", port=443)
    assert (r["verdict"], r["problems"]) == ("ok", [])
    r = await _check(api, h, src="1", dst_ip="8.8.4.4", port=22)
    assert _codes(r["problems"]) == ["port_closed"]
    r = await _check(api, h, src="2", dst_ip="8.8.4.4", port=443)
    assert r["verdict"] == "direct"


async def test_an_abandoned_reconnect_stops_holding_settings(session, net):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    await settings_store.set_acl_rules(session, [_rule(src="1", dst="77")])
    await settings_store.stash_node_meta(
        session, "srv", {"kind": "server"}, old_id="77", key_id="9",
        until=(start + timedelta(hours=1)).isoformat(),
    )
    for hours in (0, 1, 2):
        await noderefs.prune(session, net.nodes, now=start + timedelta(hours=hours))
    assert await settings_store.get_acl_rules(session)
    for hours in (30, 31):
        await noderefs.prune(session, net.nodes, now=start + timedelta(hours=hours))
    assert await settings_store.get_acl_rules(session) == [] or await noderefs.gone_list(
        session, net.nodes
    )


async def test_stuck_expiry_is_told_again_after_a_manual_removal(session_factory, net, monkeypatch):
    sent = []

    async def send(_cfg, text, _link=None):
        sent.append(text)
        return []

    monkeypatch.setattr(alerts, "send_alert", send)
    monkeypatch.setattr(alerts, "alerts_enabled", lambda _cfg: True)
    for _ in range(2):
        net.fail = "down"
        await _seed(session_factory, [_rule(expires_at=_at(minutes=-60))])
        await access_expiry.expire_due(session_factory, SETTINGS)
        access_expiry._failing_since -= timedelta(minutes=11)
        await access_expiry.expire_due(session_factory, SETTINGS)
        net.fail = ""
        await _seed(session_factory, [])  # правило убрали руками
        await access_expiry.expire_due(session_factory, SETTINGS)
    assert len(sent) == 2


def test_journal_sees_the_longer_of_two_copies():
    forever, temporary = _rule(), _rule(expires_at=_at(days=1))
    for old in ([forever, temporary], [temporary, forever]):
        assert ruleterm.changes([temporary], old, {}).startswith("~ ")
        assert ruleterm.changes([forever], old, {}) == ""


def _machine(i, key=None, created="2026-01-01T00:00:00Z"):
    return {
        "id": str(i), "name": f"n{i}", "givenName": f"n{i}", "online": True,
        "machineKey": f"mkey:{key or i:064x}", "createdAt": created,
        "ipAddresses": [f"100.64.0.{i}"], "tags": ["tag:web"],
        "approvedRoutes": [], "availableRoutes": [], "expiry": None,
    }


async def _nothing(*_a, **_k):
    return False


async def test_gateway_choice_survives_a_mass_disappearance(session_factory, monkeypatch, channel):
    """База headscale поднята заново: настройки самих нод ждут решения, а выбор
    шлюза у устройств стирался в первом же цикле."""
    hs = _HS()
    hs.nodes = [_machine(i) for i in range(1, 11)]
    hs.nodes[4]["tags"] = ["tag:web", "tag:xgw-5"]
    monkeypatch.setattr(collector, "get_client", lambda _s: hs)
    monkeypatch.setattr(collector.dnsrecords, "sync", _nothing)
    monkeypatch.setattr(policy_apply, "apply_policy", _nothing)
    monkeypatch.setattr(policy_apply, "reconcile_policy", _nothing)
    st = Settings(headscale_api_key="k")
    async with session_factory() as s:
        await settings_store.set_node_meta(s, "5", kind="server", exit_gateway=True)
        await settings_store.set_node_meta(s, "6", kind="device", exit_via=["5"], force_exit="5")
        await settings_store.set_agent_use_exit(s, "6", "100.64.0.5")
        for i in range(1, 11):
            await settings_store.set_node_meta(s, str(i), description=f"d{i}")
    await collector.collect_once(session_factory, st)
    hs.nodes = [_machine(1, key=777, created="2026-12-20T00:00:00Z")]
    await collector.collect_once(session_factory, st)
    async with session_factory() as s:
        meta = await settings_store.get_node_meta(s)
        agents = await settings_store.get_agent_all(s)
    assert (meta["6"]["exit_via"], meta["6"]["force_exit"]) == (["5"], "5")
    assert agents["6"]["use_exit"] == "100.64.0.5"


async def test_an_empty_node_list_is_told(session, channel, monkeypatch):
    for name, value in (("_hs_up", None), ("_hs_fail_streak", 0), ("_hs_down_since", None)):
        monkeypatch.setattr(alerts, name, value)
    channel.down = False
    st = Settings(node_down_misses=2)
    for _ in range(3):
        await alerts.reconcile_selfcheck(session, st, False, empty=True)
    assert len(channel.got) == 1 and "список нод пуст" in channel.got[0]


async def test_deleting_the_last_node_is_not_a_lost_database(api, net):  # noqa: F811
    h = await _login(api)
    async with api.factory() as s:
        s.add(NodeMetricSample(total=1, online=1))
        await s.commit()
    net.nodes[:] = net.nodes[:1]

    async def delete(nid):
        net.nodes[:] = [n for n in net.nodes if n["id"] != nid]

    net.delete_node = delete
    r = await api.delete(f"/api/nodes/{net.nodes[0]['id']}", headers=h)
    assert r.status_code < 300, r.text
    assert not await collector._had_nodes(api.factory)


async def test_a_poll_mark_from_the_future_is_renewed(session):
    ahead = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
    await settings_store.set_agent_all(session, {"1": {"token": "t" * 22, "last_poll": ahead}})
    await settings_store.touch_agent_poll(session, "t" * 22)
    assert (await settings_store.get_agent_all(session))["1"]["last_poll"] < ahead


async def test_an_agent_request_waits_without_a_connection(session):
    """С занятым соединением полсотни опросов ждали замок, а его держателю
    соединения уже не хватало."""
    from types import SimpleNamespace

    from app.api import agent as agent_api

    await settings_store.set_agent_all(session, {"1": {"token": "t" * 22}})
    request = SimpleNamespace(state=SimpleNamespace())
    assert (await agent_api._known(request, session, "t" * 22))[0] == "1"
    assert not session.in_transaction()


async def test_a_stale_window_does_not_drop_dns_names(api, dns_env):  # noqa: F811
    h = await _login(api)
    url = "/api/hs-info/dns-records"
    seen = (await api.get(url, headers=h)).json()["revision"]
    one = {"name": "one.lab", "ip": "192.0.2.10", "node_id": "", "enabled": True, "cert": False}
    two = {**one, "name": "two.lab"}
    r = await api.put(url, headers=h, json={"records": [one], "revision": seen, **STEP_UP})
    assert r.status_code == 200, r.text
    r2 = await api.put(url, headers=h, json={"records": [two], "revision": seen, **STEP_UP})
    assert r2.status_code == 409
    fresh = r.json()["revision"]
    assert fresh == (await api.get(url, headers=h)).json()["revision"] != seen
    r = await api.put(url, headers=h, json={"records": [one, two], "revision": fresh, **STEP_UP})
    assert r.status_code == 200, r.text


# --- установка и восстановление -------------------------------------------------------

OPS = Path(__file__).resolve().parents[2] / "ops"
LINUX = sys.platform == "linux" and shutil.which("bash") is not None


@pytest.mark.skipif(not LINUX, reason="scripts run on a Linux host")
def test_the_docker_installer_really_runs(tmp_path):
    """В «curl | sh </dev/null» sh читал пустоту: установщик не запускался никогда."""
    text = (OPS / "install.sh").read_text(encoding="utf-8")
    start = text.index('    if ! { curl -fsSL https://get.docker.com')
    block = text[start:text.index("    systemctl enable --now docker", start)]
    (tmp_path / "curl").write_text('#!/bin/sh\n[ "$3" = -o ] && echo "echo installer ran" > "$4"\n')
    (tmp_path / "apt-get").write_text("#!/bin/sh\necho apt-get called\n")
    for name in ("curl", "apt-get"):
        (tmp_path / name).chmod(0o755)
    script = (
        f'set -e\nNRTMP={tmp_path}; NRLOG={tmp_path}/log\nwarn() {{ echo "$*"; }}; die() {{ exit 9; }}\n'
        f'{block}cat "$NRLOG"\n'
    )
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                         env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}, timeout=30)
    assert out.stdout == "installer ran\n", out.stdout + out.stderr


@pytest.mark.skipif(not LINUX, reason="scripts run on a Linux host")
@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("name", ["HUP", "INT"])
def test_an_interrupted_restore_starts_the_services_again(tmp_path, name, inline):
    source = tmp_path / "source" / "headscale"
    source.mkdir(parents=True)
    for path in (source / "db.sqlite", tmp_path / "current.sqlite"):
        db = sqlite3.connect(path)
        db.execute(f"create table {path.stem} (id integer)")
        db.commit()
        db.close()
    (source / "config.yaml").write_text("dns: {}\n")
    (source.parent / "panel.json").write_text("{}")
    archive = tmp_path / "a.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(source.parent / "panel.json", "panel.json")
        for item in source.iterdir():
            tar.add(item, f"headscale/{item.name}")
    app = tmp_path / "app"
    lib = app / "data" / "headscale" / "lib"
    lib.mkdir(parents=True)
    (app / "data" / "headscale" / "config").mkdir()
    (app / "compose.yml").write_text("services: {}\n")
    (app / ".env").write_text("NODEROOST_VERSION=0.36.0\n")
    (app / "ops").mkdir()
    (app / "ops" / "data-owner.sh").write_text("#!/bin/sh\n")
    (app / "ops" / "data-owner.sh").chmod(0o755)
    shutil.copy(tmp_path / "current.sqlite", lib / "db.sqlite")
    before = (lib / "db.sqlite").read_bytes()
    log = tmp_path / "docker.log"
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    # сигнал - на первом шаге после подмены файлов headscale
    docker.write_text(
        f'#!/bin/sh\necho "$*" >> {log}\ncase "$*" in\n'
        f'  "compose stop"*) : > {tmp_path}/stopped ;;\n'
        f'  *) [ ! -e {tmp_path}/stopped ] || [ -e {tmp_path}/sent ] || {{ : > {tmp_path}/sent; '
        f'kill -{name} "$(cat {tmp_path}/pid)"; sleep 1; }} ;;\nesac\nexit 0\n'
    )
    docker.chmod(0o755)
    chown = docker.parent / "chown"  # тест идет и не от root
    chown.write_text("#!/bin/sh\n")
    chown.chmod(0o755)
    text = (OPS / "restore.sh").read_text(encoding="utf-8")
    text = text.replace("/run/", f"{tmp_path}/").replace("/var/log/", f"{tmp_path}/")
    if inline:  # запасной путь: на машине нет setsid
        text = text.replace("command -v setsid", "false")
    (tmp_path / "restore.sh").write_text(text)
    out = subprocess.run(
        ["env", "--default-signal=HUP,INT", "sh", "-c",
         f'echo $$ > {tmp_path}/pid; exec sh {tmp_path}/restore.sh "$@"', "x", str(archive), str(app)],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, "PATH": f"{docker.parent}:{os.environ['PATH']}"},
    )
    calls = log.read_text().splitlines()
    assert (tmp_path / "sent").exists(), out.stderr
    if name == "HUP" and not inline:
        # обрыв SSH: работает отдельный процесс, он доводит дело до конца
        assert any(c.startswith("compose up -d") for c in calls), out.stdout + out.stderr
        assert (lib / "db.sqlite").read_bytes() == (source / "db.sqlite").read_bytes()
        return
    assert out.returncode == {"HUP": 129, "INT": 130}[name], out.stdout + out.stderr
    assert calls[-1] == "compose start headscale backend", calls
    assert (lib / "db.sqlite").read_bytes() == before


def test_the_import_of_settings_is_not_interrupted():
    """Контейнер импорта доводит запись до конца, и откат файлов headscale в этот
    момент оставлял новые настройки со старой базой."""
    text = (OPS / "restore.sh").read_text(encoding="utf-8")
    block = _between(text, "trap '' HUP INT TERM PIPE\ndocker compose run", "\necho \">> ГОТОВО")
    assert "app.restore_panel - <" in block and "\nREPLACED=0" in block
    # и дальше: без нового ключа headscale панель после прерывания не работала
    assert "catch_signals" not in block and "apikeys create" in block
