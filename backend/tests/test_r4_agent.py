"""Агент 17: ответы на входящие по IPv6 при принудительном выходе.

Выход Tailscale уводит в туннель и ::/0, поэтому без своей разметки ответы на
входящие по IPv6 уходили в шлюз, и нода переставала отвечать по внешнему IPv6.
Разметка (CONNMARK + ip -6 rule 5200) ставится как для IPv4, идемпотентно, и
целиком снимается при снятии выхода и удалении агента, в том числе для
интерфейса, который уже не WAN. Маршрут к панели (5190) работает и для
IPv6-литерала в адресе панели.
"""

import os
import shutil
import subprocess

import pytest

from app import agent

STATE_URL = "https://panel.example.test/agent/fake-token"
SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(not SH, reason="нужен POSIX sh")


def _apply_sh(tmp_path, state_url=STATE_URL) -> str:
    """apply.sh после той же подстановки heredoc, что делает setup.sh на ноде."""
    setup = agent.build_setup(state_url)
    body = setup.split('cat > "$DIR/apply.sh.new" <<EOF\n', 1)[1].split("\nEOF\n", 1)[0]
    builder = tmp_path / "build.sh"
    builder.write_text(
        'DIR="$1"\n'
        f'STATE_URL="{state_url}"\nAPI_URL="x"\nAGENT_TOKEN="fake-token"\n'
        'cat > "$DIR/apply.sh" <<EOF\n' + body + "\nEOF\n",
        encoding="utf-8", newline="\n",
    )
    subprocess.run([SH, str(builder), str(tmp_path)], check=True, capture_output=True)
    return (tmp_path / "apply.sh").read_text(encoding="utf-8")


def _between(text: str, start: str, end: str) -> str:
    return start + text.split(start, 1)[1].split(end, 1)[0]


# Подмены ip, iptables и ip6tables с состоянием в файлах: правила mangle по
# семействам и ip rule. Формат -S как у настоящего iptables (--set-xmark).
MOCKS = r"""
ipt() {
  f=$1; shift
  [ "$1" = "-t" ] && shift 2
  op=$1; shift
  touch "$f"
  case "$op" in
    -S) grep "^-A $1 " "$f" | sed 's/--set-mark/--set-xmark/'; return 0;;
    -C) grep -qxF -- "-A $*" "$f";;
    -A) echo "-A $*" >> "$f";;
    -D) grep -qxF -- "-A $*" "$f" || return 1
        awk -v l="-A $*" '$0 == l && !d {d = 1; next} {print}' "$f" > "$f.t"; mv "$f.t" "$f";;
  esac
}
iptables() { echo "iptables $*" >> "$STATE/log"; ipt "$STATE/v4" "$@"; }
ip6tables() { echo "ip6tables $*" >> "$STATE/log"; ipt "$STATE/v6" "$@"; }
[ -n "$MOCK_NO6" ] && unset -f ip6tables
ip() {
  echo "ip $*" >> "$STATE/log"
  fam=4
  case "$1" in -6) fam=6; shift;; -4) shift;; esac
  touch "$STATE/rules"
  case "$1 $2" in
    "route show")
      if [ $fam = 4 ] && [ -n "$MOCK_WAN" ]; then echo "default via 192.0.2.1 dev $MOCK_WAN proto dhcp metric 100"; fi
      if [ $fam = 6 ] && [ -n "$MOCK_WAN6" ]; then echo "default via fe80::1 dev $MOCK_WAN6 proto ra metric 100 pref medium"; fi
      return 0;;
    "rule add") shift 2; echo "$fam $*" >> "$STATE/rules";;
    "rule del") shift 2; k="$fam $*"
      grep -qxF -- "$k" "$STATE/rules" || return 1
      awk -v l="$k" '$0 == l && !d {d = 1; next} {print}' "$STATE/rules" > "$STATE/r.t"
      mv "$STATE/r.t" "$STATE/rules";;
  esac
  return 0
}
"""

RULE4 = "4 fwmark 0x1/0x1 table main priority 5200"
RULE6 = "6 fwmark 0x1/0x1 table main priority 5200"
PRE = "-A PREROUTING -i {} -m conntrack --ctstate NEW -j CONNMARK --set-mark 0x1/0x1"
OUT = ("-A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j CONNMARK "
       "--restore-mark --nfmask 0x1 --ctmask 0x1")

# соединения к самому серверу с остальных интерфейсов, кроме туннеля
TO_US = ("-A PREROUTING ! -i tailscale0 -m addrtype --dst-type LOCAL -m conntrack --ctstate NEW "
         "-j CONNMARK --set-mark 0x1/0x1")


def _rules(wan):
    """Вход, ответы самой машины и ответы контейнеров - с одного интерфейса."""
    return [OUT, PRE.format(wan), OUT.replace("OUTPUT", f"PREROUTING ! -i {wan}"), TO_US]


@pytest.fixture
def box(tmp_path):
    """Блок разметки из apply.sh и такой же из скрипта удаления, с подменами.
    PATH - только нужные утилиты, без настоящих ip/iptables раннера."""
    text = _apply_sh(tmp_path)
    block = _between(text, "# --- сохранение публичного inbound", "# До опроса:") + '\ninbound_rules "$USE_EXIT"\n'
    remove = _between(agent.build_remove(), "# снять connmark-правила", "# и маршрут к панели")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("awk", "sort", "head", "grep", "sed", "mv", "touch", "cat"):
        os.symlink(shutil.which(tool), bindir / tool)
    (tmp_path / "apply.sh").write_text(MOCKS + block, encoding="utf-8", newline="\n")
    (tmp_path / "remove.sh").write_text(MOCKS + remove, encoding="utf-8", newline="\n")
    state = tmp_path / "state"
    state.mkdir()

    def run(script="apply.sh", use_exit="100.64.0.1", wan="eth0", wan6="eth0", no6=False):
        r = subprocess.run(
            [SH, str(tmp_path / script)], capture_output=True, text=True, timeout=30,
            env={"PATH": str(bindir), "STATE": str(state), "USE_EXIT": use_exit,
                 "MOCK_WAN": wan, "MOCK_WAN6": wan6, "MOCK_NO6": "1" if no6 else ""},
        )
        assert r.returncode == 0, r.stderr

        def lines(name):
            p = state / name
            return p.read_text(encoding="utf-8").splitlines() if p.exists() else []

        return {"v4": lines("v4"), "v6": lines("v6"), "rules": lines("rules"), "log": lines("log")}

    return run


@needs_sh
def test_ipv6_inbound_replies_bypass_exit_and_repeat_adds_nothing(box):
    for _ in range(3):
        s = box()
    assert s["v6"] == _rules("eth0")
    assert s["v4"] == _rules("eth0")
    assert sorted(s["rules"]) == [RULE4, RULE6]


@needs_sh
def test_ipv6_wan_is_its_own_interface(box):
    s = box(wan="eth0", wan6="he-ipv6")
    assert s["v6"] == _rules("he-ipv6")
    assert s["v4"] == _rules("eth0")


@needs_sh
def test_ipv6_only_node_is_covered(box):
    s = box(wan="", wan6="eth0")
    assert s["v4"] == [] and s["v6"] == _rules("eth0")
    assert s["rules"] == [RULE6]


@needs_sh
def test_lost_ipv6_default_route_clears_ipv6_marking(box):
    box()
    s = box(wan6="")
    assert s["v6"] == [] and s["rules"] == [RULE4]
    assert s["v4"] == _rules("eth0")


@needs_sh
def test_without_ip6tables_no_ipv6_rule_and_ipv4_works(box):
    s = box(no6=True)
    assert s["v6"] == [] and s["rules"] == [RULE4]
    assert not any(c.startswith("ip -6 rule add") for c in s["log"])


@needs_sh
def test_changed_wan_drops_rule_of_old_interface(box):
    box(wan="eth0", wan6="eth0")
    s = box(wan="ens3", wan6="ens4")
    assert sorted(s["v4"]) == sorted(_rules("ens3"))
    assert sorted(s["v6"]) == sorted(_rules("ens4"))


@needs_sh
def test_exit_off_clears_both_families_even_for_old_wan(box):
    box(wan="eth0", wan6="eth0")
    # WAN сменился до снятия выхода: правила старого интерфейса тоже уходят.
    s = box(use_exit="", wan="ens3", wan6="")
    assert s["v4"] == [] and s["v6"] == [] and s["rules"] == []


@needs_sh
def test_foreign_marks_are_left_alone(box, tmp_path):
    other = PRE.format("eth0").replace("0x1/0x1", "0x2/0x2")
    (tmp_path / "state" / "v6").write_text(other + "\n", encoding="utf-8")
    box()
    s = box(use_exit="")
    assert s["v6"] == [other]


@needs_sh
def test_agent_removal_clears_ipv6_marking(box):
    box(wan="eth0", wan6="he-ipv6")
    # При удалении WAN6 уже может не быть: интерфейс берется из правил.
    s = box("remove.sh", wan="eth0", wan6="")
    assert s["v4"] == [] and s["v6"] == [] and s["rules"] == []


def test_ipv6_marking_is_in_setup_and_remove():
    setup = agent.build_setup(STATE_URL)
    assert "WAN6=\\$(ip -6 route show table main default" in setup
    assert "ip -6 rule add fwmark \\$MARK/\\$MARK table main priority 5200" in setup
    assert 'connmark_set ip6tables "\\$WAN6"' in setup
    remove = agent.build_remove()
    assert "while ip -6 rule del fwmark $MARK/$MARK table main priority 5200" in remove
    assert "for T in iptables ip6tables" in remove


# --- маршрут к панели при IPv6-литерале в адресе ---


@needs_sh
def test_panel_route_handles_ipv6_literal(tmp_path):
    text = _apply_sh(tmp_path, "https://[2001:db8::10]:8443/agent/fake-token")
    funcs = _between(text, "PANEL_PRIO=", "# До опроса:")
    script = tmp_path / "route.sh"
    script.write_text(
        'API="https://[2001:db8::10]:8443/agent/-"\n'
        'ip() { echo "ip $*" >> "$LOG"; case "$*" in *"rule del"*) return 1;; esac; return 0; }\n'
        'getent() {\n'
        '  echo "getent $*" >> "$LOG"\n'
        '  case "$1 $2" in "ahostsv6 2001:db8::10") echo "2001:db8::10 STREAM";; esac\n'
        '}\n' + funcs + "\npanel_route\n",
        encoding="utf-8", newline="\n",
    )
    log = tmp_path / "calls"
    r = subprocess.run([SH, str(script)], capture_output=True, text=True, encoding="utf-8",
                       timeout=20, env={**os.environ, "LOG": str(log)})
    assert r.returncode == 0, r.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    assert "getent ahostsv6 2001:db8::10" in calls
    assert [c for c in calls if "rule add" in c] == [
        "ip -6 rule add to 2001:db8::10/128 lookup main priority 5190"
    ]
