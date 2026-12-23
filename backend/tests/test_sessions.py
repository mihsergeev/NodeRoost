"""Обрыв соединений, на которые больше нет правил: ответ панели и блок агента."""

import asyncio
import os
import shutil
import subprocess
import time
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import agent, policy_apply, ratelimit, ruleterm, sessions, settings_store
from app.api import agent as api_agent
from app.config import get_settings
from app.hs_client import HeadscaleError
from app.models import AuditLog
from tests.test_r4_agent import _apply_sh, _between
from tests.test_r4_auth import api  # noqa: F401 - фикстура

SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(not SH, reason="нужен POSIX sh")
TOKEN = {"X-NodeRoost-Agent": "fake-db-token"}


def _node(nid, ip, name, tags=()) -> dict:
    return {"id": nid, "givenName": name, "ipAddresses": [ip, f"fd7a:115c:a1e0::{nid}"],
            "tags": list(tags), "online": True}


def _rule(src, dst, ports="22", **extra) -> dict:
    def side(v):
        kind, _, value = v.partition(":")
        return {"kind": kind, "value": value}

    return {"src": side(src), "dst": side(dst), "ports": ports, **extra}


class _HS:
    def __init__(self):
        self.nodes = [
            _node("1", "100.64.0.1", "laptop"),
            _node("2", "100.64.0.2", "db", ["tag:prod"]),
            _node("3", "100.64.0.3", "phone"),
            _node("4", "100.64.0.4", "web", ["tag:web"]),
        ]
        self.fail = False
        self.hang = 0.0
        self.policy = None  # None - headscale принял ровно то, что собрала панель

    async def get_nodes(self):
        await asyncio.sleep(self.hang)
        if self.fail:
            raise HeadscaleError("headscale не отвечает")
        return self.nodes

    async def get_policy(self):
        return {"policy": self.current if self.policy is None else self.policy}


@pytest.fixture
async def panel(api, monkeypatch):  # noqa: F811
    hs = _HS()
    monkeypatch.setattr(api_agent, "get_client", lambda _s: hs)
    monkeypatch.setattr(get_settings(), "headscale_api_key", "fixture-key")
    monkeypatch.setattr(sessions, "_asked", {})
    ratelimit._hits.clear()
    inputs = policy_apply.policy_inputs

    async def spy(*a, **kw):
        inp = await inputs(*a, **kw)
        hs.current = policy_apply.generate(inp, get_settings()) if inp else ""
        return inp

    monkeypatch.setattr(policy_apply, "policy_inputs", spy)

    async def save(*rules, meta=None):
        async with api.factory() as s:
            await settings_store.set_acl_rules(s, list(rules))
            for nid in ("2", "3", "4"):
                fields = {"admin": False, "kind": "", **(meta or {}).get(nid, {})}
                await settings_store.set_node_meta(s, nid, **fields)
            await settings_store.set_agent_all(s, {"2": {"token": TOKEN["X-NodeRoost-Agent"]}})
            await s.commit()

    async def ask(*lines, me="100.64.0.2 fd7a:115c:a1e0::2") -> list[int]:
        """Номера с единицы среди lines (первую строку, «self», не считаем)."""
        ratelimit._hits.clear()
        body = "\n".join([f"self {me}", *(f"{x} 50000" for x in lines)]) + "\n"
        r = await api.post("/agent/-/sessions", content=body, headers=TOKEN)
        assert r.status_code == 200, r.text
        return [int(x) - 1 for x in r.text.split()]

    async def journal() -> list[tuple[str, str]]:
        async with api.factory() as s:
            rows = (await s.execute(select(AuditLog).order_by(AuditLog.id))).scalars().all()
        return [(r.action, r.detail) for r in rows if r.action.startswith("session_")]

    api.save, api.ask, api.journal, api.hs = save, ask, journal, hs
    return api


async def test_only_connections_without_a_rule_are_named(panel):
    await panel.save(
        _rule("node:1", "node:2", "22,8000-8010"), _rule("tag:web", "tag:prod", "5432"),
    )
    assert await panel.ask(
        "100.64.0.1 22", "100.64.0.1 443", "100.64.0.1 8005", "100.64.0.3 22",
        "100.64.0.4 5432", "100.64.0.4 22", "fd7a:115c:a1e0::1 22", "fd7a:115c:a1e0::3 22",
    ) == [2, 4, 6, 8]


async def test_expired_rule_closes_the_session_and_another_rule_does_not_save_it(panel):
    past = ruleterm.to_iso(ruleterm.now_utc() - timedelta(minutes=1))
    future = ruleterm.to_iso(ruleterm.now_utc() + timedelta(hours=1))
    await panel.save(
        _rule("node:1", "node:2", "22", expires_at=past), _rule("node:1", "node:2", "9090"),
    )
    assert await panel.ask("100.64.0.1 22", "100.64.0.1 9090") == [1]
    await panel.save(_rule("node:1", "node:2", "22", expires_at=future))
    assert await panel.ask("100.64.0.1 22") == []


async def test_admin_and_open_rules_keep_connections(panel):
    await panel.save(meta={"3": {"admin": True}, "2": {"kind": "server"}})
    assert await panel.ask("100.64.0.3 22", "100.64.0.1 22") == [2]
    await panel.save(_rule("any:", "servers:", "*"), meta={"2": {"kind": "server"}})
    assert await panel.ask("100.64.0.1 22") == []


async def test_doubt_never_cuts(panel):
    await panel.save()
    # чужой адрес, сама нода, мусор вместо строки
    assert await panel.ask(
        "100.64.0.99 22", "100.64.0.2 22", "192.0.2.7 22", "", "$(reboot) 22", "100.64.0.1 0",
        "100.64.0.1 70000", "100.64.0.1 ²", "100.64.0.1",
    ) == []
    panel.hs.fail = True
    assert await panel.ask("100.64.0.1 22") == []
    panel.hs.fail, panel.hs.nodes = False, []
    assert await panel.ask("100.64.0.1 22") == []
    assert await panel.journal() == []


async def test_nothing_is_cut_while_headscale_has_another_policy(panel):
    """Правила сохранены, а политика еще не ушла или не принята: в сети действует
    старая, и по ней соединение разрешено."""
    await panel.save()
    panel.hs.policy = '{"acls": []}x'
    assert await panel.ask("100.64.0.1 22") == []
    panel.hs.policy = None
    assert await panel.ask("100.64.0.1 22") == [1]


async def test_slow_headscale_means_no_answer_and_no_journal(panel, monkeypatch):
    await panel.save()
    monkeypatch.setattr(sessions, "TIMEOUT", 0.05)
    panel.hs.hang = 1.0
    assert await panel.ask("100.64.0.1 22") == []
    assert await panel.journal() == []


async def test_list_of_another_machine_is_ignored(panel, monkeypatch):
    """Клон машины или новый ключ: токен прежней ноды, а адреса уже другие."""
    await panel.save(_rule("node:1", "node:4", "22"))
    assert await panel.ask("100.64.0.1 22", me="100.64.0.4") == []
    assert await panel.ask("100.64.0.1 22", me="") == []
    assert await panel.ask("100.64.0.1 22", me="100.64.0.2") == [1]
    # id занят другой машиной: правила за ним сняты, но судить по ним нельзя
    monkeypatch.setattr(policy_apply.noderefs, "stale_ids", lambda *_a: {"2"})
    assert await panel.ask("100.64.0.1 22") == []


async def test_outgoing_connection_from_a_listening_port_is_kept(panel):
    """Программа звонит наружу со своего слушаемого порта: это не вход."""
    await panel.save(_rule("node:2", "node:4", "7000"), meta={"4": {"kind": "server"}})
    r = await panel.post(
        "/agent/-/sessions", headers=TOKEN,
        content="self 100.64.0.2\n100.64.0.4 4001 7000\n100.64.0.4 4001 7001\n",
    )
    assert r.text.split() == ["3"]


async def test_journal_has_one_line_per_connection_and_tells_when_it_stays(panel):
    await panel.save()
    for _ in range(5):
        assert await panel.ask("100.64.0.1 22") == [1]
    line = "laptop → db : 22"
    assert await panel.journal() == [("session_cut", line), ("session_cut_failed", line)]
    assert await panel.ask("192.0.2.1 1") == []  # соединение ушло
    assert await panel.ask("100.64.0.1 22") == [1]
    assert [a for a, _ in await panel.journal()] == [
        "session_cut", "session_cut_failed", "session_cut",
    ]


async def test_unknown_token_and_huge_list_are_refused(panel):
    await panel.save()
    r = await panel.post("/agent/-/sessions", content="x", headers={"X-NodeRoost-Agent": "no"})
    assert r.status_code == 404
    r = await panel.post("/agent/-/sessions", content="1" * 300_000, headers=TOKEN)
    assert r.status_code == 413


def test_node_promises_to_cut_only_with_a_live_new_agent():
    good = {"last_poll": api_agent._now_iso(), "release": agent.SESSIONS_RELEASE, "cuts": True}
    assert api_agent.cuts_sessions(good)
    assert not api_agent.cuts_sessions({**good, "release": agent.SESSIONS_RELEASE - 1})
    assert not api_agent.cuts_sessions({**good, "last_poll": "2026-01-01T00:00:00+00:00"})
    assert not api_agent.cuts_sessions({**good, "cuts": False})
    assert not api_agent.cuts_sessions({})


def test_signed_release_already_cuts_sessions():
    assert agent.release() >= agent.SESSIONS_RELEASE


# --- агент ---------------------------------------------------------------------

# ss с ответами из файлов; убитые сокеты - в kills.
MOCKS = r"""
ss() {
  case "$1" in
    -Htlnp) cat "$STATE/listen";;
    -Htn) cat "$STATE/host";;
    -HKtn) echo "$3 $5" >> "$STATE/kills"; [ -n "$MOCK_NOKILL" ] || echo killed;;
  esac
}
tailscale() { printf '100.64.0.2\nfd7a:115c:a1e0::2\n'; }
agent_curl() {
  while [ $# -gt 0 ]; do
    case "$1" in -o) out=$2;; --data-binary) cat "${2#@}" > "$STATE/asked";; esac
    shift
  done
  cat "$STATE/answer" > "$out"
  printf '%s' "${MOCK_CODE:-200}"
}
set -e
TS_LIMIT=""
"""

LISTEN = """\
LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=1,fd=3))
LISTEN 0 128 [::]:22 [::]:* users:(("sshd",pid=1,fd=4))
LISTEN 0 4096 *:9100 *:* users:(("node exporter",pid=5,fd=3))
LISTEN 0 4096 127.0.0.1:41795 0.0.0.0:* users:(("local",pid=6,fd=3))
LISTEN 0 4096 100.64.0.2%tailscale0:8443 0.0.0.0:* users:(("bound",pid=7,fd=3))
LISTEN 0 4096 100.64.0.2%tailscale0:41234 0.0.0.0:* users:(("tailscaled",pid=2,fd=9))
"""
HOST = """\
0 0 100.64.0.2:22 100.64.0.1:50001
0 0 100.64.0.2:22 100.64.0.1:50002
0 36 [::ffff:100.64.0.2]:9100 [::ffff:100.64.0.3]:50003
0 0 [fd7a:115c:a1e0::2]:22 [fd7a:115c:a1e0::3]:50004
0 0 100.64.0.2%tailscale0:41234 100.64.0.3:50005
0 0 100.64.0.2:55000 100.64.0.4:22
0 0 100.64.0.2:41795 100.64.0.4:443
0 0 100.64.0.2%tailscale0:8443 100.64.0.4:50009
0 0 192.168.1.5:22 100.64.0.1:50006
0 0 100.64.0.2:22 192.0.2.7:50007
0 0 100.64.0.2:22 100.64.0.2:50008
"""

@pytest.fixture
def node(tmp_path):
    block = _between(_apply_sh(tmp_path), "# --- обрыв соединений", "# --- корень своей CA")
    script = tmp_path / "cut.sh"
    script.write_text(MOCKS + block + "\necho finished\n", encoding="utf-8", newline="\n")
    state = tmp_path / "state"
    state.mkdir()
    for name, text in {"listen": LISTEN, "host": HOST}.items():
        (state / name).write_text(text, encoding="utf-8", newline="\n")

    def run(answer="", **env):
        (state / "answer").write_text(answer, encoding="utf-8", newline="\n")
        for name in ("kills", "asked"):
            (state / name).unlink(missing_ok=True)
        tmpd = tmp_path / "tmpd"
        shutil.rmtree(tmpd, ignore_errors=True)
        tmpd.mkdir()
        r = subprocess.run(
            [SH, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=30,
            env={**os.environ, "STATE": str(state), "TMPD": str(tmpd), "API": "x", **env},
        )
        assert r.returncode == 0 and r.stdout == "finished\n", r.stderr

        def lines(name):
            p = state / name
            return p.read_text(encoding="utf-8").splitlines() if p.exists() else []

        return lines("asked"), lines("kills"), r.stderr

    run.state = state
    return run


@needs_sh
def test_agent_reports_only_inbound_mesh_connections(node):
    asked, kills, err = node()
    # Нет: PeerAPI tailscaled, исходящие (в том числе с номером порта, который
    # слушают только на 127.0.0.1), не из сети, к самому себе.
    assert asked[0].split() == ["self", "100.64.0.2", "fd7a:115c:a1e0::2"]
    assert sorted(asked[1:]) == [
        "100.64.0.1 22 50001", "100.64.0.1 22 50002", "100.64.0.3 9100 50003",
        "100.64.0.4 8443 50009", "fd7a:115c:a1e0::3 22 50004",
    ]
    assert kills == [] and err == ""


@needs_sh
def test_agent_cuts_exactly_the_named_sockets(node):
    asked, _, _ = node()

    def number(line):
        return f"{asked.index(line) + 1}\n"

    _, kills, err = node(number("100.64.0.1 22 50001") + number("100.64.0.1 22 50002"))
    assert kills == [
        "100.64.0.2:22 100.64.0.1:50001", "100.64.0.2:22 100.64.0.1:50002",
    ]
    assert "оборвано соединений без доступа: 2 из 2" in err
    _, kills, _ = node(number("100.64.0.3 9100 50003") + number("fd7a:115c:a1e0::3 22 50004")
                       + number("100.64.0.4 8443 50009"))
    assert kills == [
        "[::ffff:100.64.0.2]:9100 [::ffff:100.64.0.3]:50003",
        "[fd7a:115c:a1e0::2]:22 [fd7a:115c:a1e0::3]:50004",
        "100.64.0.2:8443 100.64.0.4:50009",
    ]
    _, _, err = node(number("100.64.0.1 22 50001"), MOCK_NOKILL="1")
    assert "оборвано соединений без доступа: 0 из 1" in err


@needs_sh
@pytest.mark.parametrize(
    ("answer", "env"),
    [("1\n2\n", {"MOCK_CODE": "404"}), ("1\n", {"MOCK_CODE": "502"}), ("", {}),
     ("<html>\n0\n1\n99\n-1\n2;reboot\n100.64.0.1 22 50001\n", {})],
)
def test_agent_cuts_nothing_on_a_strange_answer(node, answer, env):
    assert node(answer, **env)[1] == []


@needs_sh
def test_agent_without_connections_is_quiet(node):
    (node.state / "host").write_text("", encoding="utf-8")
    assert node("1\n") == ([], [], "")


@needs_sh
@pytest.mark.skipif(not shutil.which("flock"), reason="нужен flock")
def test_second_run_waits_for_the_first(tmp_path):
    text = _apply_sh(tmp_path)
    head = _between(text, "# Прогоны не пересекаются", "TMPD=$(mktemp -d)")
    script = tmp_path / "locked.sh"
    script.write_text(
        "set -e\n" + head + 'echo "start $1" >> "$LOG"; sleep 1; echo "end $1" >> "$LOG"\n',
        encoding="utf-8", newline="\n",
    )
    (tmp_path / "state").write_text("old", encoding="utf-8")
    log = tmp_path / "log"
    env = {**os.environ, "LOG": str(log)}
    first = subprocess.Popen([SH, str(script), "timer"], env=env)
    deadline = time.monotonic() + 10
    while not log.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (tmp_path / "state").exists(), "обычный прогон состояние не стирает"
    second = subprocess.run([SH, str(script), "force"], env=env, timeout=30)
    assert first.wait(10) == second.returncode == 0
    assert log.read_text().split("\n")[:4] == ["start timer", "end timer", "start force", "end force"]
    assert not (tmp_path / "state").exists()


def _lock_run(tmp_path, flock: str, *args):
    head = _between(_apply_sh(tmp_path), "# Прогоны не пересекаются", "TMPD=$(mktemp -d)")
    script = tmp_path / "lock.sh"
    script.write_text(
        f"flock() {{ return {flock}; }}\nsleep() {{ :; }}\nset -e\n{head}echo ran\n",
        encoding="utf-8", newline="\n",
    )
    return subprocess.run(
        [SH, str(script), *args], capture_output=True, text=True, encoding="utf-8", timeout=30
    )


@needs_sh
def test_broken_locking_does_not_stop_the_agent(tmp_path):
    assert _lock_run(tmp_path, "71").stdout == "ran\n"


@needs_sh
def test_busy_lock_skips_the_timer_run_but_fails_the_installation(tmp_path):
    timer = _lock_run(tmp_path, "1")
    assert timer.returncode == 0 and timer.stdout == "" and "еще идет" in timer.stderr
    setup = _lock_run(tmp_path, "1", "force")
    assert setup.returncode == 1 and setup.stdout == ""


def test_lock_does_not_outlive_the_run():
    """Замок не наследуют те, кто живет дольше прогона: иначе агент встал бы."""
    assert "      exec 9>&-\n      exec sh -c" in agent.TEMPLATE
    assert '"$DIR/cert-hook.sh" \\$CHANGED_NAMES 9>&-' in agent.TEMPLATE
    assert '"$DIR/apply.sh" force' in agent.TEMPLATE
