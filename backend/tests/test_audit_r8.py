"""Регрессии восьмого аудита."""

import io
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from tests.test_audit_r7 import SH, needs_sh, node  # noqa: F401 - node это фикстура

OPS = Path(__file__).resolve().parents[2] / "ops"
API = "hskey" + "-api-"


@pytest.mark.parametrize("prefix", [
    API + "0123456789abx", API + "0123456789ab-x", API + "0123456789ab.x",
    "0123456789abx", API + "0123456789ab", API + "0123456789ab-***",
])
def test_panel_key_with_a_tail_is_still_the_panel_key(prefix):
    """headscale отбрасывает все после 12 символов префикса, а проверка нет:
    ключ, которым работает панель, отзывался."""
    from app.api.settings import _is_panel_key

    assert _is_panel_key(prefix, API + "0123456789ab-topsecret")
    assert not _is_panel_key(prefix, API + "ba9876543210-topsecret")


def test_panel_key_prefix_may_contain_a_dash():
    from app.api.settings import _is_panel_key

    key = API + "ab-3456789cd-topsecret"
    assert _is_panel_key(API + "ab-3456789cd-***", key)
    assert not _is_panel_key(API + "ab-3456789ce-***", key)


def _gnu_tar() -> bool:
    """restore.sh работает на хосте; в Alpine-образе backend tar из busybox."""
    return os.name != "nt" and bool(shutil.which("tar")) and "GNU tar" in subprocess.run(
        ["tar", "--version"], capture_output=True, text=True).stdout


@pytest.mark.skipif(not _gnu_tar(), reason="requires GNU tar")
def test_archive_owner_name_does_not_hide_the_size(tmp_path):
    """Имя владельца с пробелом сдвигало колонки оглавления, и предел размера
    не применялся."""
    archive = tmp_path / "a.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, data in {"panel.json": b"{}", "headscale/config.yaml": b"x" * (3 << 20)}.items():
            info = tarfile.TarInfo(name)
            info.size, info.uname, info.gname = len(data), "a b", "c d"
            tar.addfile(info, io.BytesIO(data))
    text = (OPS / "restore.sh").read_text(encoding="utf-8")
    block = re.search(r'if ! tar [^\n]*-tvzf "\$ARCHIVE".*?unset _free_kb\n', text, re.S).group(0)
    out = tmp_path / "out"
    out.mkdir()
    result = subprocess.run(["sh", "-c", f"set -eu\n{block}"], capture_output=True, text=True,
                            env=dict(os.environ, TMP=str(out), ARCHIVE=str(archive)), timeout=30)
    assert result.returncode == 1
    assert "headscale/config.yaml" in result.stderr


async def test_trailing_slash_does_not_redirect(client):
    """Редирект FastAPI собирал адрес с http://: о TLS знает только прокси."""
    assert (await client.get("/api/health")).status_code == 200
    assert (await client.get("/api/health/")).status_code == 404


# --- скрипты хоста ---


def _hs_functions():
    text = (OPS / "install.sh").read_text(encoding="utf-8")
    body = text[text.index("HS_RESTART=.git/"):text.index("\nenv_get()")]
    return 'die() { echo "Error: $*" >&2; exit 1; }\nDIR=.\nHS_CONF=data/headscale/config/config.yaml\n' + body


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="requires bash and GNU tools")
def test_installer_rerun_does_not_follow_links_of_the_backend(tmp_path):
    """Каталог data/ доступен бэкенду на запись. Повторный install.sh от root шел
    по его ссылкам: читал и обрезал файлы хоста."""
    conf = tmp_path / "data/headscale/config/config.yaml"
    conf.parent.mkdir(parents=True)
    (tmp_path / ".git").mkdir()
    secret = tmp_path / "secret"
    secret.write_text("root-only\n", encoding="utf-8")

    def run(script):
        return subprocess.run(["bash", "-c", f"set -euo pipefail\n{_hs_functions()}\n{script}"],
                              cwd=tmp_path, capture_output=True, text=True, timeout=30)

    conf.symlink_to(secret)
    done = run('hs_take; echo x >> "$HS_WORK"; hs_put')
    assert done.returncode == 1 and "symlink" in done.stderr
    # подмена между чтением и записью: заменяется сама ссылка, а не ее цель
    conf.unlink()
    conf.write_text("server_url: a\n", encoding="utf-8")
    done = run('hs_take; ln -sfn "$PWD/secret" "$HS_CONF"; echo new > "$HS_WORK"; hs_put')
    assert done.returncode == 0, done.stderr
    assert conf.read_text(encoding="utf-8") == "new\n" and not conf.is_symlink()
    # обычная правка и запуск без правки
    done = run('hs_take; cat "$HS_WORK"; hs_put')
    assert done.returncode == 0 and done.stdout == "new\n"
    assert secret.read_text(encoding="utf-8") == "root-only\n"
    text = (OPS / "install.sh").read_text(encoding="utf-8")
    assert not re.search(r'(>|sed -i[^\n]*) *"\$HS_CONF', text)


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "getuid") or os.getuid() != 0,
                    reason="offsite.env обязан принадлежать root")
@pytest.mark.parametrize("content, mode, why", [
    ("export RESTIC_PASSWORD='a((\n", 0o600, "не читается"),
    ("export RESTIC_PASSWORD=$NO_SUCH_NAME\n", 0o600, "не читается"),
    ("export RESTIC_PASSWORD=x\n", 0o600, "не задан RESTIC_REPOSITORY"),
    ("export RESTIC_PASSWORD=x\n", 0o666, "доступен на запись"),
])
def test_broken_offsite_env_raises_an_alarm(tmp_path, content, mode, why):
    """Опечатка в offsite.env обрывала выгрузку до того, как скрипт научился
    сообщать об отказе."""
    (tmp_path / "ops").mkdir()
    shutil.copy(OPS / "backup-offsite.sh", tmp_path / "ops")
    (tmp_path / "ops/send-host-alert.py").write_text(
        f"import sys\nopen({str(tmp_path / 'sent')!r}, 'a').write(sys.stdin.read() + '\\n')\n",
        encoding="utf-8")
    (tmp_path / "compose.yml").write_text("", encoding="utf-8")
    (tmp_path / "data/backups").mkdir(parents=True)
    conf = tmp_path / "offsite.env"
    conf.write_text(content, encoding="utf-8")
    conf.chmod(mode)
    for _ in range(2):  # повтор той же беды молчит
        done = subprocess.run(
            ["sh", str(tmp_path / "ops/backup-offsite.sh")], capture_output=True, text=True, timeout=30,
            env={"PATH": os.environ["PATH"], "NODEROOST_OFFSITE_ENV": str(conf),
                 "NODEROOST_OFFSITE_STATE": str(tmp_path / "state")})
        assert done.returncode == 1 and why in done.stderr
    sent = (tmp_path / "sent").read_text(encoding="utf-8").splitlines()
    assert len(sent) == 1 and "offsite.env" in sent[0]


# --- правка из окна, открытого раньше ---


async def test_stale_window_does_not_bring_back_revoked_access(session, monkeypatch):
    """Списки сохранялись целиком: окно, открытое до отзыва в другой вкладке,
    возвращало отозванный выход и отозванную подсеть."""
    from app import settings_store
    from app.api import nodes as api_nodes
    from app.schemas import ExitClientsIn, NodeMetaIn, NodeRoutesIn
    from tests.test_r4_fin import USER, _Control, _patch, _servers

    async def via():
        meta = await settings_store.get_node_meta(session)
        return {i: (meta.get(i) or {}).get("exit_via") or [] for i in ("6", "7", "8")}

    devices = [{"id": i, "ipAddresses": [f"100.64.0.{i}"]} for i in ("6", "7", "8")]
    hs = _Control([*_servers("4", "5"), *devices])
    _patch(monkeypatch, api_nodes, hs)
    for gateway in ("4", "5"):
        await settings_store.set_node_meta(session, gateway, kind="server", exit_gateway=True)
    # окно открыли с 6, в другой вкладке 6 сняли и дали 7, здесь добавили 8
    await settings_store.set_node_meta(session, "7", exit_via=["5"])
    await api_nodes._set_exit_clients(
        "5", ExitClientsIn(devices=["6", "8"], base=["6"]), USER, session, True)
    assert await via() == {"6": [], "7": ["5"], "8": ["5"]}
    # то же со стороны устройства: шлюз 5 отозвали, добавляют 4
    await api_nodes._set_meta(
        "6", NodeMetaIn(exit_via=["4", "5"], exit_via_base=["5"]), USER, session, True)
    assert (await via())["6"] == ["4"]
    # снятие и прежний вызов без base
    await api_nodes._set_exit_clients("5", ExitClientsIn(devices=["7"], base=["7", "8"]), USER, session, True)
    assert await via() == {"6": ["4"], "7": ["5"], "8": []}
    await api_nodes._set_exit_clients("5", ExitClientsIn(devices=["8"]), USER, session, True)
    assert await via() == {"6": ["4"], "7": [], "8": ["5"]}

    hs.nodes["5"].update(availableRoutes=["10.55.0.0/24", "10.56.0.0/24", "10.57.0.0/24"],
                         approvedRoutes=["10.57.0.0/24"])
    await api_nodes._set_routes(
        "5", NodeRoutesIn(routes=["10.55.0.0/24", "10.56.0.0/24"], base=["10.55.0.0/24"]),
        USER, session, True)
    assert set(hs.nodes["5"]["approvedRoutes"]) == {"10.56.0.0/24", "10.57.0.0/24"}


async def test_only_what_was_added_here_asks_for_the_password(session, monkeypatch):
    """Чужое добавление в другом окне не требует пароля от того, кто снимает."""
    from app import settings_store
    from app.api import nodes as api_nodes
    from app.schemas import ExitClientsIn
    from tests.test_r4_fin import USER, _Control, _patch, _servers

    hs = _Control([*_servers("5"), {"id": "6", "ipAddresses": ["100.64.0.6"]}])
    _patch(monkeypatch, api_nodes, hs)
    await settings_store.set_node_meta(session, "5", kind="server", exit_gateway=True)
    # 6 отозвали в другом окне, здесь его галка просто осталась
    await api_nodes._set_exit_clients("5", ExitClientsIn(devices=["6"], base=["6"]), USER, session, False)
    assert not ((await settings_store.get_node_meta(session)).get("6") or {}).get("exit_via")


# --- агент 21 ---


@needs_sh
def test_agent_tells_its_release_even_when_the_task_cannot_be_applied(node):
    """Нода с несовместимым iptables вечно числилась устаревшей."""
    (node.bin / "iptables").write_text("#!/bin/sh\nexit 4\n", encoding="utf-8")
    first = node()
    assert first.rc == 1 and len(first.releases) == 1 and not first.reports
    assert "перезагрузите сервер" in first.err
    assert not node().releases  # один раз, а не каждую минуту


@needs_sh
def test_iptables_that_cannot_set_output_leaves_nothing_behind(node):
    tool = node.bin / "iptables"
    tool.write_text(tool.read_text(encoding="utf-8").replace(
        "case \"$op\" in", "case \"$op $*\" in *OUTPUT*) exit 4;; esac\ncase \"$op\" in", 1), encoding="utf-8")
    for _ in range(3):
        assert node().rules == []


@needs_sh
def test_release_the_panel_forgot_is_reported_again(node):
    from app import agent

    assert len(node().reports) == 1
    assert not node().reports
    again = node(extra=f"update={agent.release()}\n")
    assert len(again.reports) == 1


async def test_report_without_a_task_changes_only_the_release(session):
    from app import settings_store

    await settings_store.set_agent_all(session, {"1": {"token": "t" * 32, "update": 21}})
    await settings_store.mark_agent_applied(session, "t" * 32, "", "abc", 21, True)
    cfg = (await settings_store.get_agent_all(session))["1"]
    assert cfg["release"] == 21 and "update" not in cfg
    assert not cfg.get("last_applied") and not cfg.get("applied_hash")
    await settings_store.mark_agent_applied(session, "t" * 32, "f" * 64, "abc", 21, True)
    cfg = (await settings_store.get_agent_all(session))["1"]
    assert cfg["last_applied"] and cfg["applied_hash"] == "f" * 64
    await settings_store.mark_agent_applied(session, "t" * 32, "", "abc", 21, True)
    assert (await settings_store.get_agent_all(session))["1"]["applied_hash"] == "f" * 64


@needs_sh
@pytest.mark.parametrize("path, text, busy", [
    ("sysctl.d/50-wg.conf", "net.ipv4.ip_forward = 1\n", True),
    ("sysctl.conf", "net/ipv6/conf/all/forwarding=1\n", True),
    ("sysctl.conf", "#net.ipv4.ip_forward=1\nnet.ipv4.ip_forward=0\n", False),
    ("net/wg0/uevent", "DEVTYPE=wireguard\nINTERFACE=wg0\n", True),
    ("net/eth0/uevent", "INTERFACE=eth0\n", False),
])
def test_forwarding_someone_else_needs_is_kept(tmp_path, path, text, busy):
    from tests.test_audit_round2 import _run_restore

    file = tmp_path / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")
    assert (_run_restore(tmp_path, "0 0") == []) == busy


async def test_one_node_cannot_fill_the_memory(session):
    from types import SimpleNamespace

    from app import sessions

    sessions._asked.clear()
    inp = SimpleNamespace(nodes=[])
    for i in range(8):
        now = {("7", port) for port in range(1 + i * 2000, 2001 + i * 2000)}
        await sessions._record(session, inp, "1", now, now)
    assert len(sessions._asked["1"]) == sessions.MAX_ASKED
    sessions._asked.clear()


@needs_sh
@pytest.mark.parametrize("api, stopped", [
    ("https://hs.example.test/agent/-", False), ("https://old.example.test/agent/-", True)])
def test_agent_of_another_panel_is_stopped(tmp_path, api, stopped):
    from types import SimpleNamespace

    from app import enroll

    text = enroll.build_script(
        "linux", SimpleNamespace(headscale_server_url="https://hs.example.test/", tailscale_version="1.2.3"),
        "k", "web-1")
    part = text.split("AGENT_SH=/lib65", 1)[1].split("\nfi\n", 1)[0]
    (tmp_path / "noderoost-agent").mkdir()
    (tmp_path / "noderoost-agent" / "apply.sh").write_text(f'API="{api}"\n', encoding="utf-8")
    done = subprocess.run(
        [SH, "-c", f'systemctl() {{ echo "CALL $*" >&2; }}\nLOGIN=https://hs.example.test/\n'
                   f'AGENT_SH={tmp_path}{part}\nfi\n'.replace(">/dev/null 2>&1", "")],
        capture_output=True, text=True, check=True)
    assert ("disable --now noderoost-agent.timer" in done.stderr) == stopped


# --- код ---


async def test_names_of_a_node_deleted_past_the_panel_are_released(session_factory, monkeypatch):
    """Маршрут публичного имени снимался, только если ноду удаляли в панели."""
    from app import collector
    from app.api import settings as api_settings
    from app.config import Settings

    released = []

    class _Client:
        async def get_nodes(self):
            return [{"id": "7", "name": "srv", "givenName": "srv", "online": True}]

        async def list_preauthkeys(self):
            return []

    async def release(_session):
        released.append(1)

    async def no(*a, **k):
        return False

    monkeypatch.setattr(collector, "get_client", lambda _s: _Client())
    monkeypatch.setattr(collector.dnsrecords, "sync", no)
    monkeypatch.setattr(collector.policy_apply, "reconcile_policy", no)
    monkeypatch.setattr(api_settings, "release_dns_routes", release)
    await collector.collect_once(session_factory, Settings(headscale_api_key="k"))
    assert released == [1]


async def test_former_server_and_untagged_gateway_give_nothing(session):
    """Направление через ноду, ставшую устройством, и шлюз без своего тега."""
    from app import exitvia, policy_apply, settings_store
    from tests.test_r4_fin import _Control, _servers

    hs = _Control([*_servers("4", "5"), {"id": "6", "ipAddresses": ["100.64.0.6"]}])
    direction = {"src_kind": "node", "src": ["6"], "dst": "192.0.2.0/24", "ports": "*",
                 "ips": ["192.0.2.0/24"], "full": False, "error": "", "resolved_at": None}
    await settings_store.set_routing(
        session, {"a": {**direction, "via": "4"}, "b": {**direction, "via": "5"}})
    await settings_store.set_node_meta(session, "4", kind="device")
    await settings_store.set_node_meta(session, "5", kind="server", exit_gateway=True)
    await settings_store.set_node_meta(session, "6", exit_via=["5"])
    inp = await policy_apply.policy_inputs(session, hs)
    assert len(inp.route_rules) == 1 and not inp.exit_via
    hs.nodes["5"]["tags"].append(exitvia.gateway_tag("5"))
    assert (await policy_apply.policy_inputs(session, hs)).exit_via


def test_postgres_connections_are_checked_before_use():
    from app.db import create_engine_and_factory

    engine, _ = create_engine_and_factory("postgresql+asyncpg://u:p@db.example.test/x")
    assert engine.pool._pre_ping


# --- долгая работа ---


async def test_slow_channel_gets_a_message_a_few_times_not_forever(monkeypatch):
    """Канал принимал сообщение, а отвечал позже таймаута: «офлайн» шел каждую
    минуту, «снова онлайн» не приходил."""
    import httpx

    from app import alerts

    monkeypatch.setattr(alerts, "_silent", {})
    cfg = {"webhook": "https://hook.example.test/x"}
    error = httpx.ReadTimeout("slow")

    async def request(*a, **k):
        raise error

    monkeypatch.setattr(alerts, "alert_request", request)

    async def failed():
        errors = await alerts.send_alert(cfg, "x")
        assert len(errors) == 1  # проверка канала в настройках ошибку показывает
        return alerts.all_failed(cfg, errors)

    assert [await failed() for _ in range(4)] == [True, True, False, False]
    # отказ - не молчание: повторяем, пока не примут
    error = httpx.ConnectError("refused")
    assert [await failed() for _ in range(4)] == [True] * 4


async def test_clock_change_raises_no_false_agent_alert(session, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app import alerts
    from app.config import Settings

    real = datetime.now(timezone.utc)
    shift = timedelta(0)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return real + shift

    monkeypatch.setattr(alerts, "datetime", _Clock)
    monkeypatch.setattr(alerts, "_STARTED", real - timedelta(days=1))
    monkeypatch.setattr(alerts, "_clock", None)
    sent = []

    async def send(_cfg, text, link=None):
        sent.append(text)
        return []

    monkeypatch.setattr(alerts, "send_alert", send)
    st = Settings(alert_webhook="https://hook.example.test/x", agent_silent_minutes=5)
    agents = {"1": {"token": "t", "last_poll": real.isoformat(), "last_applied": real.isoformat()}}

    async def step():
        await alerts.reconcile_agents(session, st, agents, {"1": "n"}, {"1": True}, set())

    for shift in (timedelta(0), timedelta(minutes=15), timedelta(hours=-2), timedelta(0)):
        await step()
    assert not sent


async def test_end_of_the_ca_root_is_announced_once(session, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app import ca, collector
    from app.config import Settings

    until = datetime.now(timezone.utc) + timedelta(days=90)

    async def not_after(_session):
        return until

    sent = []

    async def send(_cfg, text, link=None):
        sent.append(text)
        return []

    monkeypatch.setattr(ca, "root_not_after", not_after)
    monkeypatch.setattr(collector.alerts, "send_alert", send)
    st = Settings(alert_webhook="https://hook.example.test/x")
    await collector._check_ca_expiry(session, st)
    assert not sent
    until -= timedelta(days=60)
    for _ in range(2):
        await collector._check_ca_expiry(session, st)
    assert len(sent) == 1 and until.date().isoformat() in sent[0]
