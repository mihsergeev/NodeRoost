"""Регрессии шестого аудита (0.38.0)."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from conftest import ADMIN_PASSWORD

from app import agent, enroll, settings_store
from app.config import Settings
from tests.test_nodes import _policy_nodes

ROOT = Path(__file__).resolve().parents[2]
SH = shutil.which("sh")
BASH = sys.platform == "linux" and shutil.which("bash") is not None
_S = Settings(headscale_server_url="https://hs.example.test", tailscale_version="1.0.0")
STATE = "https://hs.example.test/agent/tok"


# --- скрипты «curl … | sh», оборванные при скачивании ---------------------------


def _piped_scripts() -> dict[str, str]:
    pem = "-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n"
    with patch("app.ca.canonical_pem", lambda text: text):
        return {
            "setup": agent.build_setup(STATE),
            "remove": agent.build_remove(),
            "linux": enroll.build_script("linux", _S, "k", "web-1", ca_pem=pem),
            "macos": enroll.build_script("macos", _S, "k", "mac-1", ca_pem=pem),
            "ca": enroll.ca_install_script("linux", pem, "AA:BB"),
        }


@pytest.mark.parametrize("name", ["setup", "remove", "linux", "macos", "ca"])
def test_piped_script_is_one_block(name):
    text = _piped_scripts()[name]
    head, _, rest = text.partition("\n{\n")
    assert rest.rstrip().endswith("\n}"), name
    for line in head.splitlines():
        assert not line.strip() or line.startswith("#") or "set +o history" in line, line


@pytest.mark.skipif(SH is None or sys.platform == "win32", reason="нужен sh")
@pytest.mark.parametrize("name", ["setup", "remove", "linux", "macos", "ca"])
def test_cut_script_runs_nothing(name):
    text = _piped_scripts()[name].rstrip()
    assert subprocess.run([SH, "-n"], input=text.encode(), check=False).returncode == 0
    cuts = {len(text) - 1, len(text) // 2, len(text) // 3}
    cuts |= {m.end() for m in re.finditer(r"rm -rf /lib", text)}
    for cut in cuts:
        # Тело не должно выполниться, даже если первая команда в нем безвредна
        part = text[:cut].replace("\n{\n", "\n{\necho RAN\n", 1)
        done = subprocess.run(
            [SH], input=part.encode(), capture_output=True, check=False, timeout=20,
            env={"PATH": "/nonexistent"},
        )
        assert done.returncode != 0 and b"RAN" not in done.stdout, (name, cut)


def test_installer_is_one_block():
    text = (ROOT / "ops" / "install.sh").read_text(encoding="utf-8")
    head, _, _ = text.partition("\n{\n")
    assert all(line.startswith("#") for line in head.splitlines())
    assert text.endswith("\n}\n")


# --- подключение ноды -----------------------------------------------------------


@pytest.mark.parametrize("os_name", ["linux", "macos"])
def test_join_key_is_not_an_argument(os_name):
    text = enroll.build_script(os_name, _S, "authkey-abc", "web-1")
    assert text.count("authkey-abc") == 1
    assert '--authkey="$KEY"' not in text
    assert text.count('--authkey="file:$NRTMP/key"') == 2


def test_client_is_installed_after_daemon():
    """tailscale - признак готовой установки: появляется последним и целиком."""
    text = enroll.build_script("linux", _S, "k", "web-1")
    assert text.index("/usr/sbin/tailscaled\n") < text.index("enable --now tailscaled")
    assert text.index("enable --now tailscaled") < text.index("mv -f /usr/bin/.tailscale")
    assert '"$D/tailscale" /usr/bin/tailscale' not in text


# --- повтор переподключения после потерянного ответа ------------------------------


async def _reconnectable(client, monkeypatch):
    from app.hs_client import HeadscaleError

    hs, headers = await _policy_nodes(client, monkeypatch)
    hs.nodes["73"] = {"id": "73", "givenName": "gateway", "tags": ["tag:edge"]}
    keys = []
    get_node = hs.get_node

    async def read(nid):
        node = await get_node(nid)
        if not node:
            raise HeadscaleError("node not found", status_code=404)
        return node

    async def ensure_user(name):
        return {"id": "1", "name": name}

    async def create_key(uid, *, acl_tags, **options):
        keys.append(list(acl_tags))
        return {"id": str(200 + len(keys)), "key": f"hskey-auth-{len(keys)}"}

    async def delete(nid):
        if hs.nodes.pop(nid, None) is None:
            raise HeadscaleError("node not found", status_code=404)

    async def list_keys():
        return [{"id": str(201 + i)} for i in range(len(keys)) if str(201 + i) not in hs.deleted_keys]

    async def delete_key(kid):
        if hs.keys_down:
            raise HeadscaleError("headscale недоступен")
        hs.deleted_keys.append(kid)

    hs.deleted_keys, hs.keys_down = [], False
    monkeypatch.setattr(hs, "list_preauthkeys", list_keys, raising=False)
    monkeypatch.setattr(hs, "delete_preauthkey", delete_key, raising=False)
    monkeypatch.setattr(hs, "get_node", read)
    monkeypatch.setattr(hs, "ensure_user", ensure_user, raising=False)
    monkeypatch.setattr(hs, "create_preauthkey", create_key, raising=False)
    monkeypatch.setattr(hs, "delete_node", delete, raising=False)
    return hs, headers, keys


async def test_reconnect_can_be_repeated_after_a_lost_answer(client, monkeypatch):
    hs, headers, keys = await _reconnectable(client, monkeypatch)
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        await settings_store.set_node_meta(session, "73", description="шлюз", kind="server")
    body = {"os": "linux", "password": ADMIN_PASSWORD}
    first = await client.post("/api/nodes/73/reconnect", headers=headers, json=body)
    assert first.status_code == 200, first.text
    second = await client.post("/api/nodes/73/reconnect", headers=headers, json=body)
    assert second.status_code == 200, second.text
    assert second.json()["hostname"] == "gateway"
    assert "hskey-auth-2" in second.json()["script"]
    assert keys == [["tag:edge"], ["tag:edge"]]
    # по первому скрипту вошла бы вторая машина с теми же ролями
    assert hs.deleted_keys == [first.json()["key_id"]]
    async with factory() as session:
        assert [i["key_id"] for i in await settings_store.list_invites(session)] == [second.json()["key_id"]]
        _name, entry = await settings_store.pending_reconnect(session, "73")
    assert entry["key_id"] == second.json()["key_id"]
    assert entry["meta"]["description"] == "шлюз"

    # Машина вернулась по выданному ключу: новый отвязал бы от нее настройки
    hs.nodes["74"] = {"id": "74", "givenName": "gateway", "tags": ["tag:edge"],
                      "preAuthKey": {"id": entry["key_id"]}}
    third = await client.post("/api/nodes/73/reconnect", headers=headers, json=body)
    assert third.status_code == 404, third.text
    assert len(keys) == 2 and len(hs.deleted_keys) == 1


async def test_previous_key_that_was_not_deleted_stays_in_the_list(client, monkeypatch):
    hs, headers, _keys = await _reconnectable(client, monkeypatch)
    body = {"os": "linux", "password": ADMIN_PASSWORD}
    first = await client.post("/api/nodes/73/reconnect", headers=headers, json=body)
    hs.keys_down = True
    second = await client.post("/api/nodes/73/reconnect", headers=headers, json=body)
    assert second.status_code == 200, second.text
    async with client._transport.app.state.session_factory() as session:
        shown = {i["key_id"] for i in await settings_store.list_invites(session)}
    assert shown == {first.json()["key_id"], second.json()["key_id"]}


async def test_reconnect_of_unknown_node_is_still_404(client, monkeypatch):
    _hs, headers, keys = await _reconnectable(client, monkeypatch)
    resp = await client.post("/api/nodes/9999/reconnect", headers=headers,
                             json={"os": "linux", "password": ADMIN_PASSWORD})
    assert resp.status_code == 404 and not keys


# --- роли и направления из двух вкладок -------------------------------------------


@pytest.mark.usefixtures("stepped_up")
async def test_roles_from_another_tab_survive(client, monkeypatch):
    hs, headers = await _policy_nodes(client, monkeypatch)
    url = "/api/nodes/70/tags"
    hs.nodes["70"]["tags"] = ["tag:servers", "tag:db"]
    hs.policy = {"tagOwners": {}}
    # окно открыли, когда была только servers; за это время добавили db
    resp = await client.post(url, headers=headers, json={
        "tags": ["servers", "web"], "base": ["servers"]})
    assert resp.status_code == 200, resp.text
    assert set(hs.nodes["70"]["tags"]) == {"tag:servers", "tag:db", "tag:web"}
    # снятое в другой вкладке не возвращается, снятое здесь - снимается
    resp = await client.post(url, headers=headers, json={
        "tags": ["servers", "old"], "base": ["servers", "web", "old"]})
    assert resp.status_code == 200, resp.text
    assert set(hs.nodes["70"]["tags"]) == {"tag:servers", "tag:db"}
    # без base - прежнее поведение: список целиком
    resp = await client.post(url, headers=headers, json={"tags": ["servers"]})
    assert resp.status_code == 200 and hs.nodes["70"]["tags"] == ["tag:servers"]


@pytest.mark.usefixtures("stepped_up")
async def test_repeated_direction_is_not_duplicated(client, monkeypatch):
    from app.api import routing as api_routing

    hs, headers = await _policy_nodes(client, monkeypatch)
    hs.nodes["75"] = {"id": "75", "ipAddresses": ["100.64.0.75"], "tags": ["tag:servers"]}
    monkeypatch.setattr(api_routing, "get_client", lambda _: hs)
    monkeypatch.setattr(api_routing, "require_hs", lambda _: None)
    body = {"src": ["71"], "via": "75", "dst": "203.0.113.77"}
    ids = set()
    for _ in range(2):
        resp = await client.post("/api/routing", headers=headers, json=body)
        assert resp.status_code == 200, resp.text
        ids.add(resp.json()["id"])
    assert len(ids) == 1
    other = await client.post("/api/routing", headers=headers, json={**body, "ports": "443"})
    assert other.status_code == 200 and other.json()["id"] not in ids


# --- наружу не отдается весь /api, в том числе кодированный --------------------------


def test_control_api_is_closed_on_both_proxies():
    nginx = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    caddy = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "location ^~ /api {" in nginx and "handle /api* {" in caddy
    rule = r"^[^?]*%(2e|2f|5c)"
    assert f'"{rule}"' in nginx and f"(?i){rule}" in caddy
    for path in ("/api/v1/..%2fnode", "/%2E%2e/api", "/x%5c..", "/a%2F"):
        assert re.search(rule, path, re.I), path
    for path in ("/key?v=1%2f", "/oidc/callback?state=a%2Fb", "/ts2021", "/pkgs/a%20b"):
        assert not re.search(rule, path, re.I), path


def test_logged_uri_hides_tokens_on_odd_paths():
    conf = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    block = conf[conf.index("map $request_uri $noderoost_uri_logged"):]
    rules = re.findall(r'"~(\S+)"\s+"([^"]+)";', block[:block.index("}")])
    assert len(rules) == 3

    def logged(uri):
        return next((out for rx, out in rules if re.search(rx, uri)), uri)

    for uri in ("//agent/TOKEN/state", "/./agent/TOKEN", "/%61gent/TOKEN", "/join/TOKEN",
                "/x/../agent/TOKEN", "/agent/TOKEN/state?h=1"):
        assert "TOKEN" not in logged(uri), uri
    assert logged("/key?v=a%2f//") == "/key?v=a%2f//"


# --- повторный запуск install.sh с другими именами -----------------------------------


@pytest.mark.skipif(not BASH, reason="нужен bash")
def test_installer_rerun_moves_domains_and_addresses(tmp_path):
    text = (ROOT / "ops" / "install.sh").read_text(encoding="utf-8")
    start = text.index('PUBLIC_IP_GIVEN="$PUBLIC_IP"')
    body = text[start:text.index("    sed -i \"s|^NODEROOST_DOMAIN=", start)]
    body = body[:body.index('if [ -z "$PUBLIC_IP" ]')] + body[body.index("# Адрес DERP в config"):]
    tail = text[text.index("    sed -i \"s|^NODEROOST_DOMAIN=", start):]
    body += tail[:tail.index('.env\n') + 5] + "fi\n[ -e \"$HS_RESTART\" ] && echo RESTART=1 || echo RESTART=0\n"
    defs = "\n".join(re.findall(r"^(?:say|ok|warn|die|is_ipv4|is_ipv6)\(\).*?\}$", text, re.M | re.S))
    conf = tmp_path / "data/headscale/config/config.yaml"
    conf.parent.mkdir(parents=True)
    shutil.copy(ROOT / "deploy/headscale/config.example.yaml", conf)
    conf.write_text(re.sub(r"(?m)^server_url:.*", "server_url: https://hs.one.test",
                           conf.read_text(encoding="utf-8")), encoding="utf-8")
    env = tmp_path / ".env"
    env.write_text(
        "NODEROOST_DOMAIN=panel.one.test\nNODEROOST_HS_DOMAIN=hs.one.test\n"
        "NODEROOST_PANEL_URL=https://panel.one.test\nNODEROOST_PANEL_IP=203.0.113.1\n"
        "NODEROOST_ALLOW_IPS=192.0.2.1\nNODEROOST_SECRET_KEY=keep\n", encoding="utf-8")

    (tmp_path / ".git").mkdir()
    mark = tmp_path / ".git/noderoost-headscale-restart"

    def rerun(panel, hs, ip=""):
        script = (f"set -euo pipefail\nDIR={tmp_path}\nPANEL_DOMAIN={panel}\nHS_DOMAIN={hs}\n"
                  f"PUBLIC_IP={ip}\nALLOW_IPS=192.0.2.1\nVERSION=0\n{defs}\n{body}")
        done = subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True,
                              text=True, check=False, env=os.environ)
        assert done.returncode == 0, done.stderr
        (tmp_path / "err").write_text(done.stderr, encoding="utf-8")
        values = dict(line.split("=", 1) for line in env.read_text(encoding="utf-8").splitlines()
                      if "=" in line)
        return done.stdout, values, conf.read_text(encoding="utf-8")

    out, values, text_ = rerun("panel.two.test", "hs.two.test", "203.0.113.2")
    assert "RESTART=1" in out
    assert values["NODEROOST_DOMAIN"] == "panel.two.test"
    assert values["NODEROOST_HS_DOMAIN"] == "hs.two.test"
    assert values["NODEROOST_HS_DOMAIN_ALIASES"] == "hs.one.test"
    assert values["NODEROOST_PANEL_URL"] == "https://panel.two.test"
    assert values["NODEROOST_PANEL_IP"] == "203.0.113.2"
    assert values["NODEROOST_SECRET_KEY"] == "keep"
    assert "server_url: https://hs.two.test\n" in text_
    assert re.search(r"(?m)^ +ipv4: 203\.0\.113\.2\b", text_)

    # запуск оборвался до перезапуска headscale: следующий его не забывает
    out, _, _ = rerun("panel.two.test", "hs.two.test", "203.0.113.2")
    assert "RESTART=1" in out
    mark.unlink()
    out, again, _ = rerun("panel.two.test", "hs.two.test", "203.0.113.2")
    assert "RESTART=0" in out and again == values
    # вернулись к первому имени: оно больше не «старое»
    _, back, _ = rerun("panel.one.test", "hs.one.test")
    assert back["NODEROOST_HS_DOMAIN_ALIASES"] == "hs.two.test"

    # имена поменяли местами: Caddy не принимает один адрес в двух блоках
    out, swapped, _ = rerun("hs.one.test", "panel.one.test")
    assert swapped["NODEROOST_HS_DOMAIN_ALIASES"] == "hs.two.test"
    assert "is the panel now" in out + (tmp_path / "err").read_text(encoding="utf-8")

    # рядом с ipv4 руками дописан ipv6, адрес в кавычках: меняется только своя строка
    conf.write_text(re.sub(r"(?m)^( +)ipv4:.*", r'\1ipv4: "203.0.113.2"\n\1ipv6: 2001:db8::1',
                           conf.read_text(encoding="utf-8")), encoding="utf-8")
    for ip, pair in (("203.0.113.9", ["203.0.113.9", "2001:db8::1"]),
                     ("2001:db8::9", ["203.0.113.9", "2001:db8::9"])):
        _, _, text_ = rerun("hs.one.test", "panel.one.test", ip)
        assert re.findall(r"(?m)^ +ipv[46]: (\S+)", text_) == pair


