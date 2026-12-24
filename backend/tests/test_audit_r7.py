"""Регрессии седьмого аудита."""

import os
import re
import shutil
import subprocess
import textwrap
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import agent, enroll, settings_store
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
    "sleep": "exit 0",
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

    def run(use_exit="100.64.0.9", **env):
        (tmp_path / "answer").write_text(agent.state_body([], False, use_exit), encoding="utf-8")
        for name in ("tailscale", "reports", "ip"):
            (tmp_path / name).unlink(missing_ok=True)
        done = subprocess.run(
            [SH, str(home / "apply.sh")], capture_output=True, text=True, timeout=30,
            env={"PATH": f"{bindir}:/usr/sbin:/usr/bin:/sbin:/bin", "BOX": str(tmp_path), **env})

        def lines(name):
            path = tmp_path / name
            return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

        return SimpleNamespace(rc=done.returncode, err=done.stderr, rules=lines("rules"),
                               tailscale=lines("tailscale"), reports=lines("reports"),
                               saved=(home / "state").exists())

    run.box, run.bin = tmp_path, bindir
    return run


@needs_sh
def test_exit_is_not_enabled_when_the_server_would_stop_answering(node):
    # iptables на машине может и быть, поэтому отказывает он сам, а не его отсутствие
    (node.bin / "iptables").write_text("#!/bin/sh\nexit 4\n", encoding="utf-8")
    done = node()
    assert done.rc == 1 and "выход через шлюз не включен" in done.err
    assert not any("--exit-node=1" in c for c in done.tailscale)
    # «применено» панели не говорим и повторим в следующий раз
    assert not done.saved and not done.reports
    # без выхода правила не нужны
    assert node(use_exit="").rc == 0


@needs_sh
def test_reboot_while_panel_is_down_keeps_the_server_reachable(node):
    first = node()
    assert first.rc == 0 and any("--exit-node=100.64.0.9" in c for c in first.tailscale), first.err
    assert len(first.rules) == 2
    for http in ("502", "404"):
        (node.box / "rules").unlink()  # перезагрузка: правил ядра больше нет
        assert len(node(HTTP=http).rules) == 2


@needs_sh
def test_lost_report_is_sent_again(node):
    assert len(node(REPORT_RC="22").reports) == 1
    again = node()
    assert len(again.reports) == 1 and not again.tailscale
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
