"""Аудит 2026-12-21, агент (релиз 16) и лимит его публичных ручек.

- Принудительный выход не отрезает ноду от панели: адреса панели идут мимо
  шлюза по своему ip rule, иначе с мертвым шлюзом выход было не снять.
- Сертификат ставится, только если он выписан на ключ этой ноды.
- Прогон агента и вызовы tailscale ограничены по времени.
- Агенты многих нод за одним NAT не упираются в общий лимит адреса.
"""

import os
import re
import shutil
import subprocess
from collections import OrderedDict

import pytest

from app import agent

API = "https://panel.example.test/agent/-"
STATE_URL = "https://panel.example.test/agent/fake-token"
SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(not SH, reason="нужен POSIX sh")


def _apply_sh(tmp_path) -> str:
    """apply.sh после той же подстановки heredoc, что делает setup.sh на ноде."""
    setup = agent.build_setup(STATE_URL)
    body = setup.split('cat > "$DIR/apply.sh.new" <<EOF\n', 1)[1].split("\nEOF\n", 1)[0]
    builder = tmp_path / "build.sh"
    builder.write_text(
        'DIR="$1"\n'
        f'STATE_URL="{STATE_URL}"\nAPI_URL="{API}"\nAGENT_TOKEN="fake-token"\n'
        'cat > "$DIR/apply.sh" <<EOF\n' + body + "\nEOF\n",
        encoding="utf-8", newline="\n",
    )
    subprocess.run([SH, str(builder), str(tmp_path)], check=True, capture_output=True)
    return (tmp_path / "apply.sh").read_text(encoding="utf-8")


def _between(text: str, start: str, end: str) -> str:
    return start + text.split(start, 1)[1].split(end, 1)[0]


# --- принудительный выход и маршрут к панели ---


def test_panel_route_priority_is_before_tailscale_and_apart_from_connmark():
    setup = agent.build_setup(STATE_URL)
    prio = int(re.search(r"^PANEL_PRIO=(\d+)$", setup, re.M).group(1))
    # Правила Tailscale - 5210..5270; 5200 занято правилом разметки входящих.
    assert prio < 5210 and prio != 5200
    assert f"while ip -4 rule del priority {prio}" in agent.build_remove()
    assert f"while ip -6 rule del priority {prio}" in agent.build_remove()


def test_panel_route_is_refreshed_before_poll_and_set_before_exit_node():
    setup = agent.build_setup(STATE_URL)
    # До опроса (после перезагрузки опрос иначе ушел бы в мертвый шлюз).
    assert setup.index("  panel_route || true") < setup.index("CURL_RC=0")
    # До включения выхода.
    assert setup.index('[ -n "\\$PANEL_DONE" ] || panel_route') < setup.index(
        'tailscale set --exit-node="\\$USE_EXIT"'
    )
    # Снимается после успешного снятия выхода, а не до него.
    off = setup.index("tailscale set --exit-node=\n")
    assert setup.index("panel_route_clear; rm -f", off) > off


@pytest.fixture
def route_script(tmp_path):
    """Только функции panel_route*, с подменой ip и getent."""
    text = _apply_sh(tmp_path)
    funcs = _between(text, "PANEL_PRIO=", "# До опроса:")
    script = tmp_path / "route.sh"
    script.write_text(
        f'API="{API}"\n'
        'ip() {\n'
        '  echo "ip $*" >> "$MOCK_LOG"\n'
        '  case "$*" in\n'
        '    *"route show table 52 match"*) printf "default dev tailscale0\\n%s" "$MOCK_T52";;\n'
        '    *"rule del"*) return 1;;\n'
        '  esac\n'
        '  return 0\n'
        '}\n'
        'getent() {\n'
        '  echo "getent $*" >> "$MOCK_LOG"\n'
        '  case "$1" in ahostsv4) printf "%b" "$MOCK_V4";; ahostsv6) printf "%b" "$MOCK_V6";; esac\n'
        '}\n'
        + funcs + "\npanel_route\n",
        encoding="utf-8", newline="\n",
    )
    return script


def _route(script, v4="", v6="", t52=""):
    log = script.parent / "calls"
    log.write_text("", encoding="utf-8")
    r = subprocess.run(
        [SH, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=20,
        env={**os.environ, "MOCK_LOG": str(log), "MOCK_V4": v4, "MOCK_V6": v6, "MOCK_T52": t52},
    )
    assert r.returncode == 0, r.stderr
    return r.stderr, log.read_text(encoding="utf-8").splitlines()


V4 = "203.0.113.10    STREAM panel.example.test\\n203.0.113.10    DGRAM\\n"
V6 = "2001:db8::10    STREAM panel.example.test\\n::ffff:203.0.113.10 STREAM\\n"


@needs_sh
def test_panel_addresses_bypass_the_exit_node(route_script):
    err, calls = _route(route_script, V4, V6)
    adds = [c for c in calls if "rule add" in c]
    assert sorted(adds) == sorted([
        "ip -6 rule add to 2001:db8::10/128 lookup main priority 5190",
        "ip -4 rule add to 203.0.113.10/32 lookup main priority 5190",
    ])
    # Свои старые правила снимаются до новых, чужие (5200) не трогаются.
    first_add = calls.index(adds[0])
    assert "ip -4 rule del priority 5190" in calls[:first_add]
    assert not any("5200" in c for c in calls)
    # Сопоставленный IPv4 (::ffff:) отдельным адресом не считается.
    assert not any("::ffff:" in c for c in adds)
    assert "адресов: 2" in err
    # В журнал - без имени и адресов панели.
    assert "panel.example.test" not in err and "203.0.113" not in err
    # Повтор с тем же итогом журнал не засоряет, но правила освежает.
    err2, calls2 = _route(route_script, V4, V6)
    assert err2 == "" and any("rule add" in c for c in calls2)


@needs_sh
def test_panel_inside_the_mesh_gets_no_rule(route_script):
    err, calls = _route(route_script, "100.64.0.7 STREAM panel.example.test\\n")
    assert not any("rule add" in c for c in calls)
    assert "внутри сети" in err
    # За подсетью, которую раздает узел меша, - тоже без правила.
    (route_script.parent / "panel-route").unlink()
    err, calls = _route(route_script, V4, "", "203.0.113.0/24 dev tailscale0\n")
    assert not any("rule add" in c for c in calls)
    assert "внутри сети" in err


@needs_sh
def test_unresolved_panel_keeps_old_rules(route_script):
    err, calls = _route(route_script)
    assert not any("rule add" in c or "rule del" in c for c in calls)
    assert "не определен" in err


@needs_sh
def test_unresolved_panel_reuses_last_addresses(route_script):
    """После перезагрузки правил нет, а DNS мог уйти в мертвый шлюз вместе с
    опросом: тогда ставим адреса, записанные в прошлый раз."""
    _route(route_script, V4)
    err, calls = _route(route_script)
    assert "ip -4 rule add to 203.0.113.10/32 lookup main priority 5190" in calls
    assert "прежний маршрут" in err and "203.0.113" not in err


# --- сертификат только на свой ключ ---


def _pem_key_and_certs(tmp_path):
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    def cert_for(key, serial):
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "app.lab")])
        now = datetime.now(timezone.utc)
        return (
            x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(serial)
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=30))
            .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)
        )

    node = ec.generate_private_key(ec.SECP256R1())
    other = ec.generate_private_key(ec.SECP256R1())
    files = {
        "key": node.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ),
        "old": cert_for(node, 1),
        "good": cert_for(node, 2),
        "bad": cert_for(other, 3),
    }
    for k, v in files.items():
        (tmp_path / f"fx-{k}.pem").write_bytes(v)
    return files


@pytest.fixture
def cert_script(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("нужен openssl")
    text = _apply_sh(tmp_path)
    block = _between(text, "CERTS=$(grep '^cert=' \"$TMP\"", "# Значения форвардинга")
    certs = tmp_path / "certs"
    block = block.replace("/etc/noderoost/certs", certs.as_posix())
    script = tmp_path / "certs.sh"
    script.write_text(
        'TMPD="$MOCK_DIR/run"; mkdir -p "$TMPD"; TMP="$TMPD/state"\n'
        "printf 'cert=app.lab|deadbeef0000|0\\n' > \"$TMP\"\n"
        f'API="{API}"\n'
        'agent_curl() {\n'
        '  out=; url=\n'
        '  while [ "$#" -gt 0 ]; do\n'
        '    case "$1" in\n'
        '      -o) out=$2; shift;;\n'
        '      -w|-X|--max-time|--max-filesize|--data-binary) shift;;\n'
        '      -*) ;;\n'
        '      *) url=$1;;\n'
        '    esac\n'
        '    shift\n'
        '  done\n'
        '  echo "$url" >> "$MOCK_DIR/calls"\n'
        '  case "$url" in\n'
        '    *"/csr?"*) cp "$MOCK_CSR" "$out";;\n'
        '    *"/cert?"*) cp "$MOCK_CERT" "$out";;\n'
        '  esac\n'
        '  printf 200\n'
        '}\n' + block,
        encoding="utf-8", newline="\n",
    )
    return script


def _certs(script, cert_reply, csr_reply):
    d = script.parent
    files = _pem_key_and_certs(d)
    certs = d / "certs"
    certs.mkdir(exist_ok=True)
    (certs / "app.lab.key").write_bytes(files["key"])
    (certs / "app.lab.crt").write_bytes(files["old"])
    (d / "calls").write_text("", encoding="utf-8")
    r = subprocess.run(
        [SH, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "MOCK_DIR": d.as_posix(),
             "MOCK_CERT": (d / f"fx-{cert_reply}.pem").as_posix(),
             "MOCK_CSR": (d / f"fx-{csr_reply}.pem").as_posix()},
    )
    assert r.returncode == 0, r.stderr
    installed = (certs / "app.lab.crt").read_bytes()
    calls = (d / "calls").read_text(encoding="utf-8").splitlines()
    return installed, files, calls, r.stderr


@needs_sh
def test_cert_for_our_key_is_installed(cert_script):
    installed, files, calls, err = _certs(cert_script, "good", "bad")
    assert installed == files["good"]
    assert not any("/csr" in c for c in calls), "лишний CSR"


@needs_sh
def test_foreign_cert_is_not_installed_and_a_new_csr_is_sent(cert_script):
    installed, files, calls, err = _certs(cert_script, "bad", "good")
    assert [c.split("/agent/-/", 1)[1].split("?")[0] for c in calls] == ["cert", "csr"]
    assert installed == files["good"]
    assert "не на ключ этой ноды" in err


@needs_sh
def test_foreign_cert_from_csr_is_not_installed(cert_script):
    installed, files, calls, err = _certs(cert_script, "bad", "bad")
    assert installed == files["old"]
    assert "не поставлен" in err


def test_every_cert_install_checks_the_key():
    setup = agent.build_setup(STATE_URL)
    lines = setup.splitlines()
    installs = [i for i, line in enumerate(lines) if line.strip() == "put_cert"]
    assert len(installs) == 2
    for i in installs:
        assert "cert_fits_key" in lines[i - 1]


# --- ограничения по времени ---


def test_agent_run_and_tailscale_calls_are_time_limited():
    setup = agent.build_setup(STATE_URL)
    assert "Type=oneshot\n" in setup and "TimeoutStartSec=5min\n" in setup
    calls = [
        line.strip() for line in setup.splitlines()
        if re.search(r"\btailscale (set|up)\b", line) and not line.lstrip().startswith("#")
    ]
    assert len(calls) == 6
    assert all(c.removeprefix("&& ").startswith("\\$TS_LIMIT tailscale ") for c in calls), calls
    assert 'TS_LIMIT="timeout 60"' in setup


# --- лимит публичных ручек: по токену, а не по адресу ---


def test_refund_returns_a_hit(monkeypatch):
    from app import ratelimit

    monkeypatch.setattr(ratelimit, "_hits", OrderedDict())
    at = [ratelimit.take("k", limit=2, now=1000 + i) for i in range(2)]
    assert all(a is not None for a in at)
    assert ratelimit.take("k", limit=2, now=1002) is None
    ratelimit.refund("k", at[0])
    assert ratelimit.take("k", limit=2, now=1003) is not None
    ratelimit.refund("k", 12345.0)  # чужая отметка - без ошибки
    ratelimit.refund("k", at[1])
    ratelimit.refund("k", 1003)
    assert "k" not in ratelimit._hits  # пустую очередь не оставляем


@pytest.fixture
def agents(monkeypatch):
    from app import ratelimit, settings_store

    monkeypatch.setattr(ratelimit, "_hits", OrderedDict())
    seen: list[str] = []

    async def fake(session, token):
        seen.append(token)
        return ("7", {"token": token}) if token.startswith("valid-") else None

    monkeypatch.setattr(settings_store, "get_agent_by_token", fake)
    return seen


async def _remove(client, token):
    return (await client.get("/agent/-/remove", headers={"X-NodeRoost-Agent": token})).status_code


async def test_many_agents_behind_one_address_are_not_limited(client, agents):
    from app import ratelimit

    for i in range(ratelimit.PUBLIC_MAX * 3):
        assert await _remove(client, f"valid-{i}") == 200
    # Неизвестные токены по-прежнему упираются в лимит адреса.
    codes = [await _remove(client, f"guess-{i}") for i in range(ratelimit.PUBLIC_MAX + 1)]
    assert codes == [404] * ratelimit.PUBLIC_MAX + [429]
    # Сверх лимита адреса в БД за токеном уже не ходим.
    before = len(agents)
    assert await _remove(client, "guess-more") == 429
    assert len(agents) == before


async def test_one_token_is_still_limited_and_fills_the_address(client, agents):
    from app import ratelimit

    codes = [await _remove(client, "valid-leaked") for _ in range(ratelimit.PUBLIC_MAX + 1)]
    assert codes == [200] * ratelimit.PUBLIC_MAX + [429]
    # Отказ по лимиту токена остается на счетчике адреса: поток с одним
    # утекшим токеном упирается и в лимит адреса.
    for _ in range(ratelimit.PUBLIC_MAX - 1):
        assert await _remove(client, "valid-leaked") == 429
    assert await _remove(client, "valid-other") == 429
