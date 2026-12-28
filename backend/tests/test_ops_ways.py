"""Установка, обновление и подключение не из учебника: другой каталог, опечатка в
.env, свои коммиты, контейнер без tun, Alpine."""
import os
import shutil
import subprocess
import sys

import pytest

from app import agent, enroll
from tests.test_audit_1220_ops import OPS
from tests.test_audit_r7 import SH, needs_sh
from tests.test_enroll import _S

linux = pytest.mark.skipif(sys.platform != "linux" or not shutil.which("git"), reason="requires Linux, bash and git")


def _tool(directory, name, body):
    (directory / name).write_text(f"#!/bin/sh\n{body}\n")
    (directory / name).chmod(0o755)


def _install(tmp_path, *args, other=""):
    """install.sh от «root» до первого обращения к git: дальше он менял бы сервер."""
    tools = tmp_path / "bin"
    tools.mkdir()
    _tool(tools, "id", "echo 0")
    _tool(tools, "git", 'echo "STOP $2" >&2; exit 3')
    _tool(tools, "docker", f'case "$1" in ps) echo c1 ;; inspect) echo "{other}" ;; esac')
    app = tmp_path / "NodeRoost"
    (app / "ops").mkdir(parents=True)
    (app / ".git").mkdir()
    shutil.copy(OPS / "install.sh", app / "ops")
    (app / "compose.yml").touch()
    (app / ".env").touch()
    done = subprocess.run(
        ["bash", str(app / "ops" / "install.sh"), "--panel-domain", "p.example.com", "--hs-domain",
         "hs.example.com", "--allow-ips", "192.0.2.1", *args],
        capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
        env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"})
    assert done.returncode != 0
    return app, done.stdout + done.stderr


@linux
def test_install_repairs_the_panel_it_lies_in(tmp_path):
    app, out = _install(tmp_path)
    assert f"STOP {app}" in out and "/opt/noderoost" not in out


@linux
def test_install_does_not_start_a_second_panel(tmp_path):
    running = tmp_path / "running"
    running.mkdir()
    (running / ".env").touch()
    _, out = _install(tmp_path, "--dir", str(tmp_path / "new"), other=str(running))
    assert f"add --dir {running}" in out and "STOP" not in out
    assert not (tmp_path / "new").exists()


@pytest.fixture
def repo(tmp_path):
    """Установка на v0.1.0, в origin уже есть v0.2.0; docker записывает вызовы."""
    env = {**os.environ, "PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "HOME": str(tmp_path)}
    env |= {f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}
    (tmp_path / "bin").mkdir()
    _tool(tmp_path / "bin", "docker", f'echo "$*" >> "{tmp_path}/docker.log"; exit 1')
    origin, app = tmp_path / "origin", tmp_path / "app"

    def git(cwd, *args):
        return subprocess.run(["git", "-c", "advice.detachedHead=false", *args], cwd=cwd, env=env, check=True,
                              capture_output=True, text=True, timeout=30).stdout.strip()

    (origin / "ops").mkdir(parents=True)
    shutil.copy(OPS / "update.sh", origin / "ops")
    (origin / ".gitignore").write_text(".env\ndata/\n")
    (origin / "compose.yml").write_text("services: {}\n")
    (origin / "Caddyfile").write_text("one\n")
    git(origin, "init", "-q")
    for version in ("0.1.0", "0.2.0"):
        (origin / ".env.example").write_text(f"NODEROOST_VERSION={version}\n")
        git(origin, "add", "-A")
        git(origin, "commit", "-q", "-m", version)
        git(origin, "tag", f"v{version}")
    git(tmp_path, "clone", "-q", str(origin), str(app))
    git(app, "checkout", "-q", "v0.1.0")
    (app / "data").mkdir()
    (app / ".env").write_text("NODEROOST_VERSION=0.1.0\n")

    def update():
        done = subprocess.run(["bash", str(app / "ops" / "update.sh")], env=env, capture_output=True, text=True,
                              timeout=60, stdin=subprocess.DEVNULL)
        return done.returncode, done.stdout + done.stderr

    return app, git, update


@linux
def test_update_explains_own_commits_and_the_advice_works(repo):
    app, git, update = repo
    base = git(app, "rev-parse", "HEAD")
    (app / "Caddyfile").write_text("mine\n")
    git(app, "commit", "-q", "-am", "mine")
    mine = git(app, "rev-parse", "HEAD")
    code, out = update()
    assert code == 1 and "свои коммиты" in out and git(app, "rev-parse", "HEAD") == mine
    # ровно те команды, что напечатаны (без sudo)
    patch, reset = f"git diff --output=.git/my.patch {base} HEAD", f"git reset --hard {base}"
    assert patch in out and reset in out and "git apply --3way .git/my.patch" in out
    for command in (patch, reset, "merge --ff-only v0.2.0", "apply --3way .git/my.patch"):
        git(app, *command.removeprefix("git ").split())
    assert (app / "Caddyfile").read_text() == "mine\n"
    code, out = update()
    assert code == 1 and "git stash && sudo ops/update.sh && sudo git stash pop" in out


@linux
@pytest.mark.parametrize("value, bad", [
    ("192.0.2.1,198.51.100.0/24", "192.0.2.1,198.51.100.0/24"), ("192.0.2.1 198.51.100.0/33", "198.51.100.0/33"),
    ("192.0.2.300", "192.0.2.300"), ("2001:db8::/129", "2001:db8::/129"), ("office", "office"),
    ("'192.0.2.1 198.51.100.0/24 2001:db8::/32'", ""), ("private_ranges 0.0.0.0/0 ::/0 # все", ""), ("", ""),
])
def test_update_stops_on_a_broken_address_list(repo, value, bad):
    app, _git, update = repo
    with (app / ".env").open("a") as fh:
        fh.write(f"NODEROOST_ALLOW_IPS={value}\r\n")
    _, out = update()
    assert (f"«{bad}» - не адрес" in out) if bad else ("не адрес" not in out)
    calls = app.parent / "docker.log"
    assert calls.exists() is not bool(bad)



@needs_sh
def test_join_says_what_is_missing_without_tun(tmp_path):
    """LXC без tun: скрипт советовал запустить службу, а она запуститься не могла."""
    for name in ("curl", "modprobe"):
        _tool(tmp_path, name, f'echo {name} >> "{tmp_path}/log"; exit 1')
    script = enroll.build_script("linux", _S, "k", "lab").replace("/dev/net/tun", str(tmp_path / "no-tun"))
    done = subprocess.run([SH], input=script, text=True, capture_output=True, timeout=30,
                          env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert done.returncode == 1 and "Proxmox" in done.stderr
    assert "curl" not in (tmp_path / "log").read_text()


@needs_sh
@pytest.mark.parametrize("running", [True, False])
def test_join_starts_a_stopped_client_on_alpine(tmp_path, running):
    if running:
        (tmp_path / "on").touch()
    _tool(tmp_path, "systemctl", "exit 1")
    _tool(tmp_path, "rc-update", "exit 0")
    _tool(tmp_path, "rc-service", f'''echo "$*" >> "{tmp_path}/log"
case "$*" in
  "-e tailscale") exit 0 ;;
  "-q tailscale status") [ -e "{tmp_path}/on" ] ;;
  "tailscale start") touch "{tmp_path}/on" ;;
esac''')
    _tool(tmp_path, "tailscale", f'''[ -e "{tmp_path}/on" ] || {{ echo "failed to connect to local tailscaled" >&2; exit 1; }}
case "$1" in
  up) touch "{tmp_path}/joined" ;;
  status) printf '{{\\n  "BackendState": "Running",\\n  "Self": {{\\n    "Online": true,\\n    "DNSName": "lab.example.test."\\n  }}\\n}}\\n' ;;
  ip) echo 100.64.0.1 ;;
esac''')
    done = subprocess.run([SH], input=enroll.build_script("linux", _S, "k", "lab").replace("/dev/net/tun", "/dev/null"),
                          text=True, capture_output=True, timeout=30,
                          env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert done.returncode == 0 and (tmp_path / "joined").exists(), done.stderr
    assert ("tailscale start" in (tmp_path / "log").read_text()) is not running


def _join(tmp_path, *, version="1.98.0", state="NoState", online=True, note="", fail=(), os_name="linux", **kw):
    """Скрипт подключения с подставным клиентом. fail - ответы up по очереди."""
    for i, text in enumerate(fail, 1):
        (tmp_path / f"fail{i}").write_text(text)
    _tool(tmp_path, "systemctl", "exit 1")
    _tool(tmp_path, "sleep", "exit 0")
    _tool(tmp_path, "tailscale", f'''case "$1" in
  version) echo "{version}" ;;
  down) touch "{tmp_path}/down" ;;
  up) echo "$*" >> "{tmp_path}/ups"; n=$(wc -l < "{tmp_path}/ups" | tr -d ' ')
      [ ! -f "{tmp_path}/fail$n" ] || {{ cat "{tmp_path}/fail$n" >&2; exit 1; }} ;;
  status) printf '{{\\n  "BackendState": "{state}",\\n  "Self": {{\\n    "Online": {str(online).lower()},\\n    "Health": "{note}",\\n    "DNSName": "lab.example.test."\\n  }}\\n}}\\n' ;;
  ip) echo 100.64.0.1 ;;
esac''')
    script = enroll.build_script(os_name, _S, "k", "lab", **kw).replace("/dev/net/tun", "/dev/null")
    done = subprocess.run([SH], input=script, text=True, capture_output=True, timeout=30,
                          env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    return done, (tmp_path / "ups").read_text().splitlines()


@needs_sh
@pytest.mark.parametrize("os_name", ["linux", "macos"])
@pytest.mark.parametrize("version, fail, says", [
    ("1.66.4", "timeout waiting for Tailscale service to enter a Running state", "слишком старый"),
    ("1.98.0", "timeout waiting for Tailscale service to enter a Running state", "не ответил"),
    ("1.98.0", "backend error: authkey already used", "по этой команде уже подключили"),
    ("1.98.0", "backend error: authkey expired", "срок команды вышел"),
    ("1.98.0", "backend error: invalid pre auth key", "больше не действует"),
    ("1.98.0", 'Warning: client version "1.98.0" != tailscaled server version "1.66.4"\ntimeout waiting', "прежней версии"),
    ("1.98.0", "aborted; pass --accept-risk=lose-ssh", "через ту сеть Tailscale"),
])
def test_join_explains_a_refusal(tmp_path, os_name, version, fail, says):
    used = "already used" in fail
    done, ups = _join(tmp_path, version=version, fail=[fail, "timeout", "timeout"] if used else [fail], os_name=os_name)
    assert done.returncode == 1 and says in done.stderr and fail in done.stderr
    assert "подключена (" not in done.stdout
    assert len(ups) == 1 + 2 * used and "--timeout=" in ups[0]


@needs_sh
@pytest.mark.parametrize("os_name", ["linux", "macos"])
@pytest.mark.parametrize("online, stuck", [(True, False), (True, True), (False, False)])
def test_join_asks_again_when_the_client_sent_the_key_twice(tmp_path, os_name, online, stuck):
    """Первый запрос записал машину, второй получил отказ: она в сети, а скрипт говорил «уже подключили»."""
    done, ups = _join(tmp_path, os_name=os_name, state="Stopped", online=online,
                      fail=["backend error: authkey already used"] + ["timeout"] * stuck)
    assert len(ups) == (2 if online and not stuck else 3) and (tmp_path / "down").exists()
    assert ["--authkey" in u for u in ups] == [True] + [False] * (len(ups) - 1)
    assert done.returncode == (0 if online else 1), done.stderr
    assert ("подключена (" in done.stdout) is online and ("уже подключили" in done.stderr) is not online


@needs_sh
@pytest.mark.parametrize("os_name", ["linux", "macos"])
@pytest.mark.parametrize("note, says", [
    ("The last login error was: authkey already used", "по этой команде уже подключили"),
    ("The last login error was: authkey expired", "срок команды вышел"), ("", "связи с "),
])
def test_join_waits_for_the_connection(tmp_path, os_name, note, says):
    """Запись удалили, а ключ использован: up отвечал «готово», и скрипт писал «подключена»."""
    done, ups = _join(tmp_path, os_name=os_name, online=False, note=note)
    assert done.returncode == 1 and says in done.stderr and "подключена (" not in done.stdout and len(ups) == 1


@needs_sh
def test_join_on_a_mac(tmp_path):
    """Подсказка звала systemctl, а Homebrew не находился, если его нет в PATH."""
    done, _ = _join(tmp_path, os_name="macos", fail=['client version "1.98.0" != tailscaled server version "1.66.4"'])
    assert "sudo brew services restart tailscale" in done.stderr and "systemctl" not in done.stderr
    text = enroll.build_script("macos", _S, "k", "lab")
    brew, app = tmp_path / "opt", tmp_path / "Tailscale.app"
    brew.mkdir()
    _tool(brew, "brew", f'echo "$*" >> "{tmp_path}/brew"')
    _tool(tmp_path, "id", "echo 501")
    _tool(tmp_path, "sudo", "exit 3")
    (tmp_path / "tailscale").unlink()
    text = text.replace("/opt/homebrew/bin", str(brew)).replace("/Applications/Tailscale.app", str(app))
    run = lambda: subprocess.run([SH], input=text, text=True, capture_output=True, timeout=30,
                                 env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert run().returncode == 3 and (tmp_path / "brew").read_text() == "install tailscale\n"
    app.mkdir()
    done = run()
    assert done.returncode == 1 and "стоит приложение Tailscale" in done.stderr
    assert (tmp_path / "brew").read_text() == "install tailscale\n"


@needs_sh
def test_join_after_down_checks_the_key(tmp_path):
    """После tailscale down клиент отвечал «готово» по прежней сети с любым ключом."""
    done, ups = _join(tmp_path, state="Stopped")
    assert done.returncode == 0 and "--force-reauth" in ups[0], done.stderr


@needs_sh
def test_join_from_another_server_over_its_own_ssh(tmp_path):
    moved = "can't change --login-server without --force-reauth"
    risk = "To skip this warning, use --accept-risk=lose-ssh"
    done, ups = _join(tmp_path, fail=[moved, risk])
    assert done.returncode == 1 and "Ничего не изменено" in done.stderr
    assert ["--force-reauth" in u for u in ups] == [False, True]


@needs_sh
@pytest.mark.parametrize("here, ok", [("100.64.0.7", True), ("100.64.0.70", False), ("", True)])
def test_agent_command_is_refused_on_another_machine(tmp_path, here, ok):
    _tool(tmp_path, "tailscale", f'echo "{here}"')
    _tool(tmp_path, "id", "echo 0")
    _tool(tmp_path, "systemctl", "exit 0")
    script = agent.build_setup("https://hs/agent/t", 'web"$(x)', ["100.64.0.7", "fd7a::7", "$(x)"])
    head = script[:script.index("set -e")] + "echo PASSED\n}\n"
    done = subprocess.run([SH], input=head, text=True, capture_output=True, timeout=10,
                          env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert ("PASSED" in done.stdout) is ok and done.returncode == (0 if ok else 1), done.stderr
    assert ok or ("webx (100.64.0.7)" in done.stderr and here in done.stderr)


@needs_sh
def test_agent_setup_says_that_tailscale_is_stopped(tmp_path):
    """Установка кончалась невнятным «состояние не получено»."""
    _tool(tmp_path, "id", "echo 0")
    _tool(tmp_path, "tailscale", "exit 1")
    _tool(tmp_path, "systemctl", '[ "$*" != "is-active --quiet tailscaled" ] || exit 3')
    script = agent.build_setup("https://hs/agent/t", "web", ["100.64.0.7"])
    head = script[:script.index("set -e")] + "echo PASSED\n}\n"
    done = subprocess.run([SH], input=head, text=True, capture_output=True, timeout=10,
                          env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert done.returncode == 1 and "systemctl enable --now tailscaled" in done.stderr
    assert "PASSED" not in done.stdout


@needs_sh
@pytest.mark.parametrize("path", ["/join/gone", "/agent/gone/setup"])
async def test_dead_command_explains_itself(client, path):
    """curl -f прятал ответ, sudo sh получал пустоту и выходил с кодом 0."""
    r = await client.get(path, headers={"User-Agent": "curl/8.5.0"})
    done = subprocess.run([SH], input=r.text, text=True, capture_output=True, timeout=10)
    assert r.status_code == 200 and done.returncode == 1 and "больше не действует" in done.stderr
    assert (await client.get(path)).status_code == 404


async def test_agent_of_a_deleted_node_can_be_removed(client):
    curl = {"User-Agent": "curl/8.5.0"}
    r = await client.get("/agent/gone/remove", headers=curl)
    assert r.status_code == 200 and "rm -rf /lib65/noderoost-agent" in r.text
    assert "@@" not in r.text and "/removed" not in r.text and "gone" not in r.text
    # самому агенту и всем прочим неизвестный токен отвечает по-прежнему
    assert (await client.get("/agent/gone/remove")).status_code == 404
    for path in ("/agent/gone", "/agent/gone/ca", "/agent/gone/setup.tmpl", "/agent/gone/manifest"):
        assert (await client.get(path, headers=curl)).status_code == 404


@needs_sh
@pytest.mark.parametrize("script", [agent.build_setup("https://hs/agent/t"), agent.build_remove("https://hs/agent/t")])
def test_agent_commands_need_root(tmp_path, script):
    """Снятие от обычного пользователя писало «агент снят», а агент работал."""
    for name in ("systemctl", "curl", "rm"):
        _tool(tmp_path, name, f'touch "{tmp_path}/ran"')
    _tool(tmp_path, "id", "echo 1000")
    done = subprocess.run([SH], input=script, text=True, capture_output=True, timeout=10,
                          env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    assert done.returncode == 1 and "нужны права root" in done.stderr and not (tmp_path / "ran").exists()


@needs_sh
@pytest.mark.parametrize("os_name", ["linux", "macos"])
@pytest.mark.parametrize("state", ["Running", "Stopped", 'NeedsLogin",\\n  "HaveNodeKey": true,\\n  "X": "'])
def test_reconnect_asks_for_reauth_once(tmp_path, os_name, state):
    """Повторенный флаг клиент отвергает: «flag provided multiple times»."""
    done, ups = _join(tmp_path, state=state, os_name=os_name, force_reauth=True)
    assert done.returncode == 0, done.stderr
    assert [u.count("--force-reauth") for u in ups] == [1]


def test_reconnect_on_windows_asks_for_reauth_once():
    again, first = (enroll.build_script("windows", _S, "k", "lab", force_reauth=f) for f in (True, False))
    assert "$reauth = @('--force-reauth')\n" in again and "$reauth = @()\n" in first
    assert "--accept-routes --force-reauth" not in again and "@@" not in again


def test_windows_server_stays_without_a_signed_in_user():
    """После перезагрузки Windows-сервер пропадал из сети до первого входа, а
    «Переподключить» выключало этот режим и там, где его включил человек."""
    server, device = (enroll.build_script("windows", _S, "k", "lab", kind=k) for k in ("server", "device"))
    assert "$stay = @('--unattended')\n$" not in device and "$stay = @()\n" in device
    assert "$stay = @('--unattended')\nif (" in server
    for text in (server, device):
        assert text.count(" @stay ") == text.count("& $ts up ") == 3 and "ForceDaemon" in text and "@@" not in text
        assert "throw " not in text.replace("Не throw", "")
    assert "--unattended" not in enroll.build_script("linux", _S, "k", "lab", kind="server")


@pytest.mark.skipif(not shutil.which("pwsh"), reason="requires PowerShell")
@pytest.mark.parametrize("kind", ["server", ""])
def test_windows_script_is_parsed_by_powershell(tmp_path, kind):
    script = enroll.build_script("windows", _S, "k", "lab", force_reauth=True, kind=kind)
    (tmp_path / "join.ps1").write_text(script, encoding="utf-8")
    done = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", "$e = $null; [void][Management.Automation.Language.Parser]::ParseFile("
         f"'{tmp_path / 'join.ps1'}', [ref]$null, [ref]$e); $e | % Message; exit $e.Count"],
        capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr


async def test_dead_command_explains_itself_in_powershell(client):
    ua = {"User-Agent": "Mozilla/5.0 (Windows NT; Windows NT 10.0; en-US) WindowsPowerShell/5.1.26100.6584"}
    r = await client.get("/join/gone", headers=ua)
    assert r.status_code == 200 and "больше не действует" in r.text
    assert all(x.startswith("Write-Host '") and x.endswith("' -ForegroundColor Red") for x in r.text.splitlines())


@needs_sh
def test_usage_text_is_not_taken_for_a_refusal(tmp_path):
    """В справке клиента есть и force-reauth, и lose-ssh."""
    done, ups = _join(tmp_path, fail=["invalid flag\n  --force-reauth  force\n  risk types: lose-ssh,all"])
    assert done.returncode == 1 and len(ups) == 1 and "через ту сеть" not in done.stderr
