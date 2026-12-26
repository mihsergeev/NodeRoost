"""Регрессии седьмого аудита."""

import os
import re
import shutil
import subprocess
import textwrap
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import agent, enroll, settings_store
from tests.test_audit_1220_b import dns_env  # noqa: F401 - фикстура
from tests.test_r4_fin import USER, _Control, _patch, _servers


async def test_direction_route_that_is_not_announced_yet_does_not_block_the_window(session, monkeypatch):
    """Маршрут направления одобрен, но нода его еще не раздает: окно маршрутов его
    не показывает, и любое сохранение получало отказ «снимите их там»."""
    from app.api import nodes as api_nodes
    from app.schemas import NodeRoutesIn

    hs = _Control(_servers("5"))
    _patch(monkeypatch, api_nodes, hs)
    hs.nodes["5"].update(availableRoutes=["192.168.7.0/24", "10.9.0.0/16"],
                         approvedRoutes=["192.168.7.0/24", "203.0.113.7/32"])
    await settings_store.set_routing(session, {"d1": {
        "src_kind": "devices", "src": [], "dst": "203.0.113.7", "via": "5",
        "ips": ["203.0.113.7/32"]}})

    async def save(*routes):
        await api_nodes._set_routes("5", NodeRoutesIn(routes=list(routes)), USER, session, True)
        return set(hs.nodes["5"]["approvedRoutes"])

    assert await save("192.168.7.0/24", "10.9.0.0/16") == {
        "192.168.7.0/24", "10.9.0.0/16", "203.0.113.7/32"}
    assert await save() == {"203.0.113.7/32"}
    # раздается и виден в окне: снять галку здесь по-прежнему нельзя
    hs.nodes["5"]["availableRoutes"].append("203.0.113.7/32")
    with pytest.raises(HTTPException) as refused:
        await save()
    assert refused.value.status_code == 400


def test_rule_address_is_stored_in_one_form():
    from app import ruleterm
    from app.schemas import AclRule

    def rule(value):
        return {"src": {"kind": "node", "value": "1"}, "dst": {"kind": "cidr", "value": value},
                "ports": "443"}

    for raw, want in (("10.9.0.0/255.255.255.0", "10.9.0.0/24"), ("10.9.0.5/24", "10.9.0.0/24"),
                      ("8.8.8.8/32", "8.8.8.8"), ("8.8.8.8", "8.8.8.8")):
        new = AclRule(**rule(raw))
        assert new.dst.value == want
        # правило, записанное раньше как ввели, - тот же доступ: пароль не нужен
        assert not ruleterm.widening([new.model_dump()], [rule(raw)])
        assert not ruleterm.changes([new.model_dump()], [rule(raw)], {})


# --- агент целиком: настоящий apply.sh, вокруг подмененные команды ---

SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(os.name == "nt" or not SH, reason="нужен POSIX sh")
STATE_URL = "https://panel.example.test/agent/fake-token"

FAKES = {
    "systemctl": "exit 0",
    # timeout из busybox живет до секунды после команды и держит замок прогона
    "sysctl": "exit 0",
    "sleep": "exec /bin/sleep 0.1",
    "tailscale": 'echo "$*" >> "$BOX/tailscale"',
    "getent": 'echo "203.0.113.10 STREAM panel"',
    "ip": """
        echo "$*" >> "$BOX/ip"
        case "$*" in
          "-4 route show table main default") echo "default via 192.0.2.1 dev eth0";;
          *"rule del"*) exit 1;;
        esac""",
    "iptables": """
        [ "$2" = mangle ] && shift 2
        op=$1; shift; touch "$BOX/rules"
        case "$op" in
          -C) grep -qxF -- "$*" "$BOX/rules";;
          -A) echo "$*" >> "$BOX/rules";;
          -D) exit 1;;
        esac""",
    "curl": """
        cat > /dev/null
        out=/dev/null; fmt=
        while [ $# -gt 0 ]; do
          case "$1" in -o) out=$2; shift;; -w) fmt=$2; shift;; http*) url=$1;; esac
          shift
        done
        case "$url" in
          */applied*) echo "$url" >> "$BOX/reports"; exit "${REPORT_RC:-0}";;
          *) cat "$BOX/answer" > "$out"; echo "${HTTP:-200} 0.1";;
        esac""",
}


@pytest.fixture
def node(tmp_path):
    bindir, home = tmp_path / "bin", tmp_path / "agent"
    bindir.mkdir()
    home.mkdir()
    for name, text in FAKES.items():
        (bindir / name).write_text("#!/bin/sh\n" + textwrap.dedent(text).strip() + "\n", encoding="utf-8")
        (bindir / name).chmod(0o755)
    body = agent.build_setup(STATE_URL).split('cat > "$DIR/apply.sh.new" <<EOF\n', 1)[1]
    build = (f'DIR="{home}"\nSTATE_URL="{STATE_URL}"\nAPI_URL="https://panel.example.test/agent/-"\n'
             f'AGENT_TOKEN=fake-token\ncat > "$DIR/apply.sh" <<EOF\n' + body.split("\nEOF\n", 1)[0] + "\nEOF\n")
    subprocess.run([SH], input=build.encode(), check=True)
    # закрепление форвардинга - тоже в свой каталог, а не в систему
    script = home / "apply.sh"
    script.write_text(script.read_text(encoding="utf-8").replace("/etc/sysctl.d/", f"{tmp_path}/"), encoding="utf-8")

    def run(use_exit="100.64.0.9", extra="", want_exit=False, args=(),
            tail=f"script={agent.SCRIPT_VERSION}\n", **env):
        (tmp_path / "answer").write_text(agent.state_body([], want_exit, use_exit) + tail + extra, encoding="utf-8")
        for name in ("tailscale", "reports", "ip"):
            (tmp_path / name).unlink(missing_ok=True)
        done = subprocess.run(
            [SH, str(home / "apply.sh"), *args], capture_output=True, text=True, timeout=30,
            env={"PATH": f"{bindir}:/usr/sbin:/usr/bin:/sbin:/bin", "BOX": str(tmp_path), **env})

        def lines(name):
            path = tmp_path / name
            return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

        sent = lines("reports")
        return SimpleNamespace(rc=done.returncode, err=done.stderr, rules=lines("rules"),
                               tailscale=lines("tailscale"),
                               reports=[r for r in sent if "h=&" not in r],
                               releases=[r for r in sent if "h=&" in r],
                               saved=(home / "state").exists())

    run.box, run.bin = tmp_path, bindir
    return run


@needs_sh
def test_exit_is_not_enabled_when_the_server_would_stop_answering(node):
    # iptables на машине может и быть, поэтому отказывает он сам, а не его отсутствие
    (node.bin / "iptables").write_text("#!/bin/sh\nexit 4\n", encoding="utf-8")
    done = node()
    assert done.rc == 1 and "не встали правила" in done.err
    assert not any("--exit-node=1" in c for c in done.tailscale)
    # «применено» панели не говорим и повторим в следующий раз
    assert not done.saved and not done.reports
    # без выхода правила не нужны
    assert node(use_exit="").rc == 0


@needs_sh
def test_reboot_while_panel_is_down_keeps_the_server_reachable(node):
    first = node()
    assert first.rc == 0 and any("--exit-node=100.64.0.9" in c for c in first.tailscale), first.err
    assert len(first.rules) == 4
    for http in ("502", "404"):
        (node.box / "rules").unlink()  # перезагрузка: правил ядра больше нет
        assert len(node(HTTP=http).rules) == 4


@needs_sh
def test_lost_report_is_sent_again(node):
    assert len(node(REPORT_RC="22").reports) == 1
    again = node()
    assert len(again.reports) == 1 and not any(c.startswith("set") for c in again.tailscale)
    assert not node().reports


def test_units_are_started_through_sh():
    """SELinux не дает systemd запускать файлы из /lib65."""
    from tests.test_audit_r6 import ROOT

    texts = [agent.TEMPLATE] + [p.read_text(encoding="utf-8") for p in (ROOT / "ops").glob("*.service")]
    starts = [s for t in texts for s in re.findall(r"^ExecStart=(.*)$", t, re.M)]
    assert len(starts) == 3 and all(s.startswith("/bin/sh ") for s in starts)


# --- скрипты подключения ---

_JOIN = SimpleNamespace(headscale_server_url="https://hs.example.test", tailscale_version="1.2.3")


@needs_sh
@pytest.mark.parametrize("machine, arch", [
    ("x86_64", "amd64"), ("aarch64", "arm64"), ("armv7l", "arm"), ("armv6l", "arm"),
    ("i686", "386"), ("riscv64", "riscv64"), ("s390x", ""),
])
def test_client_archive_matches_the_processor(machine, arch):
    text = enroll.build_script("linux", _JOIN, "k", "web-1")
    part = text.split('case "$ARCH" in', 1)[1].split("esac", 1)[0]
    done = subprocess.run([SH, "-c", f'ARCH={machine}; case "$ARCH" in{part}esac; printf %s "$A"'],
                          capture_output=True, text=True, check=True)
    assert done.stdout == arch


@needs_sh
def test_failed_ca_install_is_not_reported_as_done(tmp_path):
    block = enroll._CA_LINUX.replace("@@CAPEM@@", "pem\n").replace(
        "/usr/local/share/ca-certificates", str(tmp_path))
    script = enroll._CA_INSTALL_SH.replace("@@CABLOCK@@", block).replace("@@FP@@", "AA:BB")
    script = script.replace('"$(id -u)"', '"0"')
    for rc in (0, 1):
        tool = tmp_path / "update-ca-certificates"
        tool.write_text(f"#!/bin/sh\nexit {rc}\n", encoding="utf-8")
        tool.chmod(0o755)
        done = subprocess.run([SH], input=script, capture_output=True, text=True,
                              env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
        assert done.returncode == rc
        assert ("AA:BB" in done.stdout) == (rc == 0)
        assert ("НЕ добавлен" in done.stderr) == (rc == 1)


# --- удаление ноды, у которой были имена ---


async def test_names_of_a_deleted_node_do_not_leave_routes_behind(client, dns_env):
    from app import dnsrecords
    from app.api import settings as api_settings
    from tests.test_audit_1220_b import _login, _split

    headers = await _login(client)
    factory = client._transport.app.state.session_factory

    async def put(*names):
        r = await client.put("/api/hs-info/dns-records", headers=headers,
                             json={"records": [{"name": n, "node_id": "7"} for n in names]})
        assert r.status_code == 200, r.text

    async def forget():
        async with factory() as s:
            async with settings_store.atomic_update(s):
                await settings_store.forget_node_refs(s, "7")
            await api_settings.release_dns_routes(s)
            return await dnsrecords.get_kept_routes(s)

    await put("nas.lan", "grafana.example.com")
    assert _split(dns_env) == {"lan": [], "grafana.example.com": []}
    # публичное имя возвращаем обычному DNS сразу, зона уходит той же правкой
    assert await forget() == []
    assert _split(dns_env) == {}
    # одна зона внутри сети перезапуска не стоит, но панель о ней помнит
    await put("nas.lan")
    assert await forget() == ["lan"]
    assert _split(dns_env) == {"lan": []}
    await put("grafana.example.com")
    assert _split(dns_env) == {"grafana.example.com": []}


def test_kept_public_zone_is_recognized_with_resolvers():
    from app import dnsrecords

    assert dnsrecords.kept_previous(["lan", "a.example.com"], ["9.9.9.9"]) == {
        "lan": [], "a.example.com": ["9.9.9.9"]}


async def test_new_root_and_forgotten_certificates_are_one_commit(session, monkeypatch):
    """Сбой между ними оставлял сертификаты прежнего корня «действующими»."""
    from app import ca, certs
    from app.api import settings as api_settings
    from app.schemas import CaSettingsIn

    async def nothing(*a, **k):
        return None

    monkeypatch.setattr(api_settings, "confirm_step_up", nothing)
    old = await ca.ensure_root(session)
    execute = type(session).execute

    async def broken(self, statement, *a, **k):
        if str(statement).startswith("DELETE FROM certificates"):
            raise RuntimeError("база пропала")
        return await execute(self, statement, *a, **k)

    body = CaSettingsIn(auto=False, reissue=True, years=5, password="x")
    monkeypatch.setattr(type(session), "execute", broken)
    with pytest.raises(RuntimeError):
        await api_settings.update_ca(body, None, USER, session)
    assert await ca.root_cert(session) == old
    monkeypatch.setattr(type(session), "execute", execute)
    await api_settings.update_ca(body, None, USER, session)
    assert await ca.root_cert(session) != old and not await certs.all_certs(session)


async def test_last_node_deleted_while_headscale_does_not_answer(session):
    """Пустая сеть после удаления последней ноды - не потеря базы headscale."""
    from sqlalchemy import select

    from app.api.nodes import _note_empty_network
    from app.hs_client import HeadscaleError
    from app.models import NodeMetricSample

    class Down:
        async def get_nodes(self):
            raise HeadscaleError("502")

    async def totals(before, minutes):
        ts = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        session.add(NodeMetricSample(total=before, online=0, ts=ts))
        await session.commit()
        await _note_empty_network(session, Down())
        return await session.scalar(
            select(NodeMetricSample.total).order_by(NodeMetricSample.id.desc()).limit(1))

    assert await totals(2, 3) == 2
    assert await totals(1, 2) == 0


# --- выгрузка бэкапов наружу ---

RESTIC = """#!/bin/sh
echo "$*" >> "$BOX/calls"
case "$1 $2" in
  "backup --help") echo "--retry-lock duration";;
  snapshots*) [ -f "$BOX/repo" ] || { echo "Fatal: repository does not exist"; exit 10; };;
  init*) [ -z "$INIT_FAILS" ] || { echo "config file already exists"; exit 1; }; touch "$BOX/repo";;
esac
"""


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "getuid") or os.getuid() != 0,
                    reason="offsite.env обязан принадлежать root")
def test_missing_offsite_repository_is_not_replaced_with_an_empty_one(tmp_path):
    from tests.test_audit_r6 import ROOT

    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "restic").write_text(RESTIC, encoding="utf-8")
    (bindir / "restic").chmod(0o755)
    (tmp_path / "ops").mkdir()
    script = tmp_path / "ops" / "backup-offsite.sh"
    text = (ROOT / "ops" / "backup-offsite.sh").read_text(encoding="utf-8")
    # свой PATH скрипта ищет настоящий restic раньше подмененного
    script.write_text(re.sub(r"(?m)^PATH=.*$", f"PATH={bindir}:$PATH", text), encoding="utf-8")
    (script.parent / "send-host-alert.py").write_text("", encoding="utf-8")
    (tmp_path / "compose.yml").write_text("", encoding="utf-8")
    (tmp_path / "data" / "backups").mkdir(parents=True)

    def run(repo="noderoost", **env):
        conf = tmp_path / "offsite.env"
        conf.write_text(f"RESTIC_REPOSITORY='rest:https://u:secret@b.example.test/{repo}/'\n"
                        "RESTIC_PASSWORD='a$$b'\n", encoding="utf-8")
        conf.chmod(0o600)
        (tmp_path / "calls").write_text("", encoding="utf-8")
        done = subprocess.run(
            [SH, str(script)], capture_output=True, text=True, timeout=30,
            env={"PATH": os.environ["PATH"], "BOX": str(tmp_path), "NODEROOST_APP": str(tmp_path),
                 "NODEROOST_OFFSITE_ENV": str(conf), "NODEROOST_OFFSITE_STATE": str(tmp_path / "state"), **env})
        return done, (tmp_path / "calls").read_text(encoding="utf-8")

    # первая попытка: причина отказа видна, а не только «не создается»
    done, _ = run(INIT_FAILS="1")
    assert done.returncode == 1 and "repository does not exist" in done.stderr
    done, calls = run()
    assert done.returncode == 0 and "init" in calls and "--retry-lock 30m" in calls, done.stderr
    assert "secret" not in (tmp_path / "state.repo").read_text(encoding="utf-8")
    # том хранилища не примонтирован
    (tmp_path / "repo").unlink()
    done, calls = run()
    assert done.returncode == 1 and "init" not in calls and "уже были" in done.stderr
    # другой репозиторий - новый
    done, calls = run(repo="other")
    assert done.returncode == 0 and "init" in calls


# --- политика и API ---


def test_anyone_as_a_source_is_the_network_and_not_every_subnet():
    """«*» в источнике включает чужие подсети: цели правила получали к ним маршрут
    и теряли свою локальную сеть."""
    import json

    from app import aclgen

    nodes = [{"id": "1", "ipAddresses": ["100.64.0.1", "fd7a:115c:a1e0::1"]}]
    rule = {"src": {"kind": "any"}, "dst": {"kind": "servers"}, "ports": "22"}
    text = aclgen.generate_policy([rule], nodes, server_ips=nodes[0]["ipAddresses"])
    acl = json.loads(text)["acls"]
    assert [a["src"] for a in acl] == [["100.64.0.0/10", "fd7a:115c:a1e0::/48"]]
    src, _ = aclgen.RuleResolver(nodes, ["100.64.0.1"], []).resolve(rule)
    for ip in ("100.127.0.9", "fd7a:115c:a1e0::9"):
        assert any(aclgen.selector_matches(s, ip, []) for s in src)
    # сохраненное раньше негодное правило политику не останавливает
    rule["src"] = {"kind": "internet"}
    assert "autogroup:internet" not in aclgen.generate_policy([rule], nodes, server_ips=["100.64.0.1"])


@pytest.mark.parametrize("src, ports", [
    ({"kind": "internet"}, "22"), ({"kind": "tag", "value": "1c"}, "22"), ({"kind": "any"}, "２２"),
])
def test_rule_headscale_would_refuse_later_is_refused_now(src, ports):
    from pydantic import ValidationError

    from app.schemas import AclRulesIn

    rule = {"src": src, "dst": {"kind": "servers"}, "ports": ports}
    with pytest.raises(ValidationError):
        AclRulesIn(rules=[rule])
    AclRulesIn(rules=[{**rule, "src": {"kind": "tag", "value": "c1"}, "ports": "22"}])


@pytest.mark.parametrize("body", [
    '{"username": Infinity, "password": "x"}',
    '{"username": "\\ud800", "password": "x"}',
    '{"username": "a", "password": "\\ud800"}',
    '{"username": "a\\u0000", "password": "x"}',
    '{"username": "a", "password": "x", "\\ud800": 1}',
])
async def test_broken_login_body_is_a_client_error(client, body):
    r = await client.post("/api/auth/login", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and "input" not in r.json()["detail"][0]


# --- сбои посреди операции ---


async def test_offline_alert_survives_a_stop_during_sending(session, monkeypatch):
    """Отметка «сообщили» писалась до отправки: остановка панели теряла алерт."""
    from app import alerts
    from app.config import Settings

    async def cfg(*a, **k):
        return {"webhook": "https://hook.example"}

    sent, stop = [], [True]

    async def send(_cfg, text, link=None):
        if stop[0]:
            raise KeyboardInterrupt  # процесс остановлен
        sent.append(text)
        return []

    monkeypatch.setattr(settings_store, "get_alert_config", cfg)
    monkeypatch.setattr(alerts, "send_alert", send)
    alerts._down_streak.clear()
    st = Settings(node_down_misses=1)

    async def seen(online):
        await alerts.reconcile_nodes(session, st, {"1": online}, {"1": "srv"}, {"1": "server"})

    await seen(True)
    for online, word in ((False, "офлайн"), (True, "снова онлайн")):
        stop[0] = True
        with pytest.raises(KeyboardInterrupt):
            await seen(online)
        stop[0] = False
        await seen(online)
        assert len(sent) == 1 and word in sent.pop()
        await seen(online)
        assert not sent


async def test_name_of_an_absent_node_does_not_block_the_list(client, dns_env):
    from tests.test_audit_1220_b import _login

    headers = await _login(client)
    factory = client._transport.app.state.session_factory

    async def put(*records):
        return await client.put("/api/hs-info/dns-records", headers=headers, json={
            "records": [{"name": n, "node_id": i} for n, i in records]})

    async with factory() as s:
        await settings_store.set_dns_records(s, [
            {"name": "nas.lan", "node_id": "99", "ip": "", "enabled": True, "cert": False}])
    assert (await put(("nas.lan", "99"), ("web.lan", "7"))).status_code == 200
    # новое имя на такую ноду по-прежнему отказ
    assert (await put(("nas.lan", "99"), ("db.lan", "99"))).status_code == 400


async def test_route_of_names_that_were_not_saved_is_withdrawn(client, dns_env, monkeypatch):
    from tests.test_audit_1220_b import _login, _split

    headers = await _login(client)

    async def put(*names):
        return await client.put("/api/hs-info/dns-records", headers=headers, json={
            "records": [{"name": n, "node_id": "7"} for n in names]})

    real = settings_store.set_dns_records

    async def lost(*a, **k):
        raise HTTPException(500, "fixture db down")

    monkeypatch.setattr(settings_store, "set_dns_records", lost)
    assert (await put("lost.example.com")).status_code == 500
    assert _split(dns_env) == {"lost.example.com": []}
    monkeypatch.setattr(settings_store, "set_dns_records", real)
    assert (await put()).status_code == 200
    assert _split(dns_env) == {}


async def test_delete_with_a_lost_answer_is_finished(session, monkeypatch):
    from sqlalchemy import select

    from app.api import nodes as api_nodes
    from app.hs_client import HeadscaleError
    from app.models import NodeMetricSample

    hs = _Control(_servers("5"))
    _patch(monkeypatch, api_nodes, hs)

    async def nothing(*a, **k):
        return None

    async def get_node(nid):
        if nid not in hs.nodes:
            raise HeadscaleError("not found", status_code=404)
        return hs.nodes[nid]

    async def refused(nid):
        raise HeadscaleError("bad gateway", status_code=502)

    async def gone(nid):
        hs.nodes.pop(nid)
        raise HeadscaleError("bad gateway", status_code=502)

    monkeypatch.setattr(api_nodes, "apply_policy", nothing)
    released = []

    async def release(_session):
        released.append(1)

    monkeypatch.setattr(api_nodes, "_release_dns_routes", release)
    hs.get_node = get_node
    request = SimpleNamespace(client=None, headers={})
    hs.delete_node = refused
    with pytest.raises(HTTPException):
        await api_nodes.delete_node("5", request, USER, session)
    hs.delete_node = gone
    await api_nodes.delete_node("5", request, USER, session)
    assert (await session.scalars(select(NodeMetricSample.total))).all() == [0]
    assert released == [1]
