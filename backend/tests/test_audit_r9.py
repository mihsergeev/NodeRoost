"""Регрессии девятого аудита."""

import subprocess
from types import SimpleNamespace

import pytest

from app import agent, enroll
from tests.test_audit_r7 import SH, needs_sh, node  # noqa: F401 - node это фикстура
from tests.test_dnsrecords import _login, api_settings, hs_env  # noqa: F401 - hs_env это фикстура


async def _headers(client) -> dict:
    return {"Authorization": f"Bearer {await _login(client)}"}


@pytest.mark.usefixtures("stepped_up")
async def test_an_old_alerts_window_does_not_replace_the_token_with_its_mask(client):
    h = await _headers(client)
    url = "/api/alerts"
    body = {"telegram_token": "1:first-1111", "telegram_chat": "5", "telegram_api": "", "webhook": "",
            "down_delay_minutes": 0}
    old = (await client.put(url, headers=h, json=body)).json()
    assert old["telegram_token"] == "...1111"
    fresh = (await client.put(url, headers=h, json={**body, "telegram_token": "1:second-2222"})).json()
    assert fresh["revision"] != old["revision"]

    stale = {**body, "telegram_token": "...1111", "down_delay_minutes": 30}
    # и вкладка новой панели, и открытая до обновления (версию не шлет)
    for extra in ({"revision": old["revision"]}, {}):
        r = await client.put(url, headers=h, json={**stale, **extra})
        assert r.status_code == 409, r.text
    # другое поле: чужая правка чата тоже не теряется
    r = await client.put(url, headers=h, json={
        **body, "telegram_token": "...2222", "telegram_chat": "6", "revision": old["revision"]})
    assert r.status_code == 409, r.text
    assert (await client.get(url, headers=h)).json() == fresh

    r = await client.put(url, headers=h, json={
        **body, "telegram_token": "...2222", "down_delay_minutes": 30, "revision": fresh["revision"]})
    assert r.status_code == 200 and r.json()["telegram_token"] == "...2222", r.text
    # ответ потерялся, форму отправили еще раз: сохранять нечего, это не отказ
    r = await client.put(url, headers=h, json={
        **body, "telegram_token": "...2222", "down_delay_minutes": 30, "revision": fresh["revision"]})
    assert r.status_code == 200, r.text


@pytest.mark.usefixtures("stepped_up")
async def test_an_old_dns_window_does_not_bring_back_the_base_domain(client, hs_env, monkeypatch):  # noqa: F811
    class Hs:
        async def get_nodes(self):
            return []

    monkeypatch.setattr(api_settings, "get_client", lambda _s: Hs())
    h = await _headers(client)
    url = "/api/hs-info/dns"
    seen = (await client.get("/api/hs-info", headers=h)).json()["dns"]
    body = {"magic_dns": True, "base_domain": "corp.internal", "nameservers": ["9.9.9.9"]}
    r = await client.put(url, headers=h, json={**body, "revision": seen["revision"]})
    assert r.status_code == 200, r.text

    stale = {"magic_dns": seen["magic_dns"], "base_domain": seen["base_domain"],
             "nameservers": ["1.1.1.1"], "revision": seen["revision"]}
    r = await client.put(url, headers=h, json=stale)
    assert r.status_code == 409, r.text
    now = (await client.get("/api/hs-info", headers=h)).json()["dns"]
    assert (now["base_domain"], now["nameservers"]) == ("corp.internal", ["9.9.9.9"])
    # повтор уже сохраненного со старой версией - не отказ
    r = await client.put(url, headers=h, json={**body, "revision": seen["revision"]})
    assert r.status_code == 200, r.text


# --- агент ---

@needs_sh
def test_forced_exit_is_dropped_before_the_node_becomes_a_gateway(node):
    """Обе роли сразу Tailscale не держит и отказывал бы каждую минуту."""
    (node.bin / "tailscale").write_text("""#!/bin/sh
        echo "$*" >> "$BOX/tailscale"
        case "$*" in
          *--exit-node=1*) touch "$BOX/uses";;
          *--exit-node=*) rm -f "$BOX/uses";;
          *--advertise-exit-node) [ ! -e "$BOX/uses" ] || exit 1;;
        esac
        exit 0
""", encoding="utf-8")
    assert node().rc == 0 and (node.box / "uses").exists()
    done = node(use_exit="", want_exit=True)
    assert done.rc == 0 and done.saved, done.err


@needs_sh
def test_replies_of_containers_keep_the_mark(node):
    rules = node().rules
    assert ("PREROUTING ! -i eth0 -m conntrack --ctstate ESTABLISHED,RELATED"
            " -j CONNMARK --restore-mark --nfmask 0x1 --ctmask 0x1") in rules


@needs_sh
def test_failed_trust_store_update_is_repeated(tmp_path):
    """Выключенный в панели корень оставался в доверенных, если обновление сорвалось."""
    body = agent.TEMPLATE.replace("\\$", "$").replace("\\\\\n", "\\\n")
    ca = body.split('CA_WAIT="$DIR/ca-pending"\n', 1)[1].split("  elif [ \"$WANT_CA\" != \"$HAVE\" ]", 1)[0]
    head, branches = ca.split("if [ -n \"$CA_DST\" ]", 1)
    branches = branches[branches.index('  if [ -z "$WANT_CA" ]; then'):]
    cert, wait, calls = tmp_path / "root.crt", tmp_path / "ca-pending", tmp_path / "calls"
    cert.write_text("root", encoding="utf-8")

    def run(rc, want="", have=""):
        done = subprocess.run(
            [SH, "-c", f'upd() {{ echo x >> "{calls}"; return {rc}; }}\nCA_UPD=upd\nCA_DST="{cert}"\n'
                       f'CA_WAIT="{wait}"\nWANT_CA={want}\nHAVE={have}\n{head}{branches}  fi\n'],
            capture_output=True, text=True, check=True)
        return done.stderr, len(calls.read_text(encoding="utf-8").split()) if calls.exists() else 0

    err, n = run(1)
    assert "повторю" in err and "убран" not in err and not cert.exists() and n == 1
    err, n = run(0)
    assert "убран из доверенных" in err and n == 2 and not wait.exists()
    assert run(0) == ("", 2)
    wait.write_text("", encoding="utf-8")
    assert "добавлен" in run(0, "aa", "aa")[0] and run(0, "aa", "aa") == ("", 3)


@needs_sh
@pytest.mark.parametrize("ra, kept", [("1", True), ("0", False)])
def test_gateway_keeps_the_ipv6_route_from_the_router(tmp_path, ra, kept):
    """С форвардингом ядро забывает маршрут из RA, если не сказать accept_ra=2."""
    body = agent.TEMPLATE.replace("\\$", "$")
    part = "  FWD=" + body.split("  FWD=", 1)[1].split("  sysctl -p", 1)[0]
    conf = tmp_path / "ipv6/conf/eth0"
    conf.mkdir(parents=True)
    (conf / "accept_ra").write_text(ra, encoding="utf-8")
    fwd = tmp_path / "fwd.conf"
    part = (part.replace("/etc/sysctl.d/99-noderoost-exit.conf", str(fwd))
            .replace("/proc/sys/net/ipv6", str(tmp_path / "ipv6")))
    route = "default via fe80::1 dev eth0 proto ra metric 1024"
    for shown in (route, ""):  # второй прогон: маршрута в этот момент нет
        subprocess.run([SH, "-ec", f'ip() {{ echo "{shown}"; }}\nTMPD="{tmp_path}"\n{part}'], check=True)
        lines = fwd.read_text(encoding="utf-8").splitlines()
        assert lines[:2] == ["net.ipv4.ip_forward = 1", "net.ipv6.conf.all.forwarding = 1"]
        assert lines[2:] == (["net/ipv6/conf/eth0/accept_ra = 2"] if kept else [])
    assert (conf / "accept_ra").read_text(encoding="utf-8").strip() == ("2" if kept else ra)


@needs_sh
@pytest.mark.parametrize("wan, all_, after", [("1", "0", "2"), ("0", "1", "2"), ("0", "0", "0"), ("1", "2", "1")])
def test_strict_reverse_path_check_is_loosened_and_restored(tmp_path, wan, all_, after):
    body = agent.TEMPLATE.replace("\\$", "$")
    part = "rp_loose() {" + body.split("rp_loose() {", 1)[1].split("# $1 - пусто: выхода нет", 1)[0]
    for name, value in (("eth0", wan), ("all", all_)):
        (tmp_path / "conf" / name).mkdir(parents=True)
        (tmp_path / "conf" / name / "rp_filter").write_text(value, encoding="utf-8")
    part = part.replace("/proc/sys/net/ipv4/conf", str(tmp_path / "conf"))

    def run(call):
        subprocess.run([SH, "-ec", f'DIR="{tmp_path}"\n{part}\n{call}'], check=True)
        return (tmp_path / "conf/eth0/rp_filter").read_text(encoding="utf-8").strip()

    assert run("rp_loose eth0") == after and run("rp_loose eth0") == after
    assert run("rp_restore") == wan and not (tmp_path / "rp-filter").exists()


@needs_sh
@pytest.mark.parametrize("api, own", [("https://hs.example.test/agent/-", True),
                                      ("https://old.example.test/agent/-", False)])
@pytest.mark.parametrize("up", [0, 1])
def test_agent_is_quiet_while_the_machine_changes_network(tmp_path, api, own, up):
    """Прогон во время переезда объявлял маршруты старой панели в новой сети, а
    после возвращения на свою панель таймер так и оставался выключен."""
    text = enroll.build_script("linux", SimpleNamespace(
        headscale_server_url="https://hs.example.test/", tailscale_version="1.2.3"), "k", "web-1")
    part = "AGENT_STATE=/lib65" + text.split("AGENT_STATE=/lib65", 1)[1].split("# Докладываем то, ЧТО ЕСТЬ", 1)[0]
    home = tmp_path / "noderoost-agent"
    home.mkdir()
    (home / "apply.sh").write_text(f'API="{api}"\n', encoding="utf-8")
    for path in ("/lib65", "/etc", "/usr", "/proc", "/sys", "/run", "/var"):
        part = part.replace(path + "/", f"{tmp_path}{'' if path == '/lib65' else path}/")
    part = part.replace(">/dev/null 2>&1", "")
    done = subprocess.run(
        [SH, "-c", f"""exec 3>&1; set -e
NRTMP="{tmp_path}/tmp"; LOGIN=https://hs.example.test/; NAME=web-1; mkdir -p "$NRTMP"
systemctl() {{ echo "systemctl $*" >&3; }}
tailscale() {{ echo "tailscale $1" >&3; return {up}; }}
ip() {{ return 1; }}
iptables() {{ return 1; }}
ip6tables() {{ return 1; }}
{part}"""], capture_output=True, text=True)
    calls = done.stdout.splitlines()
    at = calls.index("tailscale up")
    assert "systemctl stop noderoost-agent.timer" in calls[:at]
    assert "systemctl stop noderoost-agent.service" in calls[:at]
    if up:
        assert done.returncode and calls[-1] == "systemctl start noderoost-agent.timer"
        return
    assert done.returncode == 0, done.stderr
    assert ("systemctl enable --now noderoost-agent.timer" in calls[at:]) == own
    assert ("systemctl disable --now noderoost-agent.timer" in calls[at:]) != own
    assert ("другой панели" in done.stderr) != own


def test_cleanup_of_the_old_panel_keeps_the_new_root():
    from app.agent import CLEANUP_CA

    settings = SimpleNamespace(headscale_server_url="https://hs.example.test/", tailscale_version="1.2.3")
    assert CLEANUP_CA in enroll.build_script("linux", settings, "k", "web-1")
    filled = enroll._fill(enroll._LINUX_TEMPLATE, version="1.2.3", server_url="https://hs.example.test/",
                          key="k", hostname="web-1", caroot="# корень новой панели")
    assert CLEANUP_CA not in filled and "@@AGENTCLEAN@@" not in filled
