"""Регрессии девятого аудита."""

import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import agent, enroll
from tests.test_audit_r7 import SH, needs_sh, node  # noqa: F401 - node это фикстура
from tests.test_audit_r8 import _gnu_tar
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
def test_trust_store_is_updated_once_after_an_old_release(tmp_path):
    """Срыв на релизе до 22 или при подключении отметки не оставлял."""
    line = next(x for x in agent.TEMPLATE.replace("\\$", "$").splitlines() if "ca-checked" in x)
    calls = tmp_path / "calls"
    for rc, total in ((1, 1), (0, 2), (0, 2)):
        subprocess.run([SH, "-c", f'upd() {{ echo x >> "{calls}"; return {rc}; }}\nCA_UPD=upd\nDIR="{tmp_path}"\n{line}'],
                       check=True)
        assert len(calls.read_text(encoding="utf-8").split()) == total


@needs_sh
@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_agent_comes_back_after_the_ssh_session_is_gone(tmp_path, shell):
    """dash на HUP умирает без ловушки EXIT, и агент стоял до перезагрузки."""
    if not shutil.which(shell):
        pytest.skip(shell)
    text = enroll.build_script("linux", SimpleNamespace(
        headscale_server_url="https://hs.example.test/", tailscale_version="1.2.3",
        headscale_server_aliases=""), "k", "web-1")
    traps = [x.strip() for x in text.splitlines() if x.strip().startswith("trap ")]
    assert len(traps) == 3
    # под nohup сигнал пришел бы игнорируемым; env из busybox этого не умеет
    env = ["env", "--default-signal=HUP"]
    if subprocess.run([*env, "true"], capture_output=True).returncode:
        env = []
    done = subprocess.run(
        [*env, shell, "-c",
         'systemctl() { echo "$*"; }\nNRTMP=/nonexistent\nAGENT_ON=1\n' + "\n".join(traps) + "\nkill -HUP $$\nsleep 1\necho late"],
        capture_output=True, text=True)
    assert done.returncode == 130 and done.stdout.split("\n")[0] == "start noderoost-agent.timer", done
    assert "late" not in done.stdout


@needs_sh
@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("ra, kept", [("1", True), ("0", False)])
def test_gateway_keeps_the_ipv6_route_from_the_router(tmp_path, ra, kept, lost):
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
    addr = r"2: eth0    inet6 2001:db8::5/64 scope global dynamic mngtmpaddr \       valid_lft 86000sec"
    if lost:  # маршрут пропал еще до релиза 22, виден только адрес от роутера
        route = ""
    for shown in (route, ""):  # второй прогон: маршрута в этот момент нет
        subprocess.run([SH, "-ec", f"""ip() {{ case "$*" in *addr*) printf '%s\\n' '{addr if lost else ""}';; *) echo "{shown}";; esac; }}
TMPD="{tmp_path}"\n{part}"""], check=True)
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
                                      ("https://was.example.test/agent/-", True),
                                      ("https://old.example.test/agent/-", False)])
@pytest.mark.parametrize("up", [0, 1])
def test_agent_is_quiet_while_the_machine_changes_network(tmp_path, api, own, up):
    """Прогон во время переезда объявлял маршруты старой панели в новой сети, а
    после возвращения на свою панель таймер так и оставался выключен."""
    text = enroll.build_script("linux", SimpleNamespace(
        headscale_server_url="https://hs.example.test/", tailscale_version="1.2.3",
        headscale_server_aliases="was.example.test, $(id)"), "k", "web-1")
    assert "$(id)" not in text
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
tailscale() {{ echo "tailscale $1" >&3; [ "$1" != status ] || echo '"Online": true'; return {up}; }}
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


@needs_sh
def test_reinstalled_agent_reports_its_release_again(node):
    """Токен сменили, агента поставили заново, а задание не встает: панель так и
    не знала, что на ноде стоит."""
    (node.bin / "iptables").write_text("#!/bin/sh\nexit 4\n", encoding="utf-8")
    assert len(node().releases) == 1 and not node().releases
    assert len(node(args=["force"]).releases) == 1


async def test_agent_routes_from_an_older_window_do_not_come_back(session, monkeypatch):
    from app import settings_store
    from app.api import agent as api_agent
    from app.schemas import AgentIn
    from tests.test_r4_fin import USER, _Control, _servers

    hs = _Control(_servers("5"))
    monkeypatch.setattr(api_agent, "get_client", lambda _s: hs)
    monkeypatch.setattr(api_agent, "require_hs", lambda _s: None)

    async def put(routes, exit_node=False, **seen):
        await api_agent._put_agent("5", AgentIn(routes=routes, exit_node=exit_node, **seen), USER, session, True)
        cfg = (await settings_store.get_agent_all(session))["5"]
        return cfg["routes"], cfg["exit"]

    a, b, c = "10.1.0.0/24", "10.2.0.0/24", "10.3.0.0/24"
    await put([a, b], True)
    await put([a], False, base=[a, b], exit_base=True)
    # окно открыли раньше: оно видело b и выход, а добавляют в нем только c
    assert await put([a, b, c], True, base=[a, b], exit_base=True) == ([a, c], False)
    # прежний API без base ставит список целиком
    assert await put([b], True) == ([b], True)


# --- алерты ---

@pytest.fixture
def hook(monkeypatch):
    """Вебхук с подменой ответа и свои часы."""
    import httpx

    from app import alerts

    state = SimpleNamespace(now=1000.0, error=None, got=[], cfg={"webhook": "https://hook.example.test/x"})
    monkeypatch.setattr(alerts, "_silent", {})
    monkeypatch.setattr(alerts, "_unsure", [])
    monkeypatch.setattr(alerts, "_stored", None)
    monkeypatch.setattr(alerts.time, "monotonic", lambda: state.now)

    async def request(method, url, json=None, **k):
        state.got.append(json["text"])
        if state.error:
            raise state.error
        return httpx.Response(200, request=httpx.Request(method, url))

    monkeypatch.setattr(alerts, "alert_request", request)
    state.slow, state.refused = httpx.ReadTimeout("slow"), httpx.ConnectError("refused")

    async def send(text):
        errors = await alerts.send_alert(state.cfg, text)
        return alerts.all_failed(state.cfg, errors)

    async def resend(after=0):
        state.now += after
        state.got.clear()
        await alerts.resend_unsure(state.cfg)
        return list(state.got)

    state.send, state.resend = send, resend
    return state


async def test_message_without_an_answer_is_repeated_rarely_until_confirmed(hook):
    """Мертвый канал за прокси отвечает тем же таймаутом, что и медленный:
    сообщение считалось дошедшим после трех попыток и терялось."""
    hook.error = hook.slow
    # длительность в тексте растет, а сообщение то же; второе считается отдельно
    assert [await hook.send(f"web-1 офлайн уже {i} мин") for i in range(3)] == [True, True, False]
    assert [await hook.send("web-2 офлайн") for _ in range(3)] == [True, True, False]
    assert await hook.resend(60) == []
    # канал все еще молчит: одна проба на цикл, а не вся очередь
    assert len(await hook.resend(300)) == 1
    hook.error = None
    assert await hook.send("web-3 офлайн") is False
    again = await hook.resend(1)
    assert [t.split("\n", 1)[1] for t in again] == ["web-1 офлайн уже 2 мин", "web-2 офлайн"]
    assert all(t.startswith("🔁 Повтор") for t in again)
    assert await hook.resend(10**6) == []


async def test_repeats_to_a_slow_channel_are_limited(hook):
    from app import alerts

    hook.error = hook.slow
    for _ in range(3):
        await hook.send("web-1 офлайн")
    sent = [len(await hook.resend(60)) for _ in range(24 * 60)]
    assert sum(sent) == len(alerts.RESEND_AFTER) and not alerts._unsure
    # отказ - не молчание: повторяет сам вызывающий, пока не примут
    hook.error = hook.refused
    assert [await hook.send("x") for _ in range(5)] == [True] * 5 and not alerts._unsure


async def test_channel_check_is_not_repeated_later(hook):
    from app import alerts

    hook.error = hook.slow
    for _ in range(5):
        assert await alerts.send_alert(hook.cfg, "проверка", resend=False)
    assert not alerts._unsure


@pytest.fixture
def two(hook, monkeypatch):
    """Два канала: Telegram и вебхук, у каждого свой отказ."""
    import httpx

    from app import alerts

    hook.cfg = {"webhook": "https://hook.example.test/x", "telegram_token": "1:fake", "telegram_chat": "5"}
    hook.fail, hook.got = {}, []

    async def request(method, url, json=None, **k):
        channel = "telegram" if "chat_id" in json else "webhook"
        hook.got.append((channel, json["text"].rsplit(chr(10), 1)[-1]))
        if hook.fail.get(channel):
            raise hook.fail[channel]
        return httpx.Response(200, request=httpx.Request(method, url))

    monkeypatch.setattr(alerts, "alert_request", request)
    return hook


@pytest.mark.parametrize("why", ["refused", "slow"])
async def test_a_channel_that_missed_the_message_gets_it_later(two, why):
    """Telegram принял, вебхук отказал: повтора не было, и в вебхук сообщение не
    попадало никогда."""
    two.fail["webhook"] = getattr(two, why)
    assert await two.send("web-1 офлайн") is False
    assert await two.resend(60) == []
    assert await two.resend(300) == [("webhook", "web-1 офлайн")]
    two.fail.clear()
    assert await two.resend(60) == []
    assert await two.resend(1200) == [("webhook", "web-1 офлайн")]
    assert await two.resend(10**6) == []


async def test_message_refused_by_every_channel_is_left_to_the_caller(two):
    from app import alerts

    two.fail = {"webhook": two.refused, "telegram": two.refused}
    assert await two.send("web-1 офлайн") is True and not alerts._unsure
    # проверка каналов не повторяется, даже если один принял
    del two.fail["telegram"]
    assert await alerts.send_alert(two.cfg, "проверка", resend=False) and not alerts._unsure


async def test_sign_in_alert_waits_until_a_channel_comes_back(two, monkeypatch):
    """О входе и смене пароля сообщают один раз: при недоступных каналах терялось."""
    from app import alerts, settings_store

    async def cfg(*a):
        return two.cfg

    monkeypatch.setattr(settings_store, "get_alert_config", cfg)
    two.fail = {"webhook": two.refused, "telegram": two.slow}
    await alerts.security_alert(None, None, "вход заблокирован")
    two.fail.clear()
    assert sorted(await two.resend(301)) == [("telegram", "вход заблокирован"), ("webhook", "вход заблокирован")]
    assert await two.resend(10**6) == []


async def test_dead_channel_does_not_push_out_messages_of_the_other(two):
    from app import alerts

    two.fail["telegram"] = two.refused
    await two.send("важное")
    two.fail = {"webhook": two.refused}
    monkey = [f"n{i}" for i in range(alerts.MAX_UNSURE + 10)]
    for text in monkey:
        alerts._later("webhook", text, None)
    assert len(alerts._unsure) == alerts.MAX_UNSURE + 1
    assert ("telegram", "важное") in await two.resend(301)


@pytest.fixture
def restart(hook, session_factory, monkeypatch):
    """Остановить панель и поднять ее через столько-то секунд: в памяти пусто, а
    time.monotonic() начинается заново."""
    from datetime import datetime, timedelta, timezone

    from app import alerts
    from app.main import _save_alerts

    clock = SimpleNamespace(now=datetime(2026, 12, 27, 12, tzinfo=timezone.utc))

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now

    monkeypatch.setattr(alerts, "datetime", _Now)

    async def go(after=60):
        await _save_alerts(session_factory)
        monkeypatch.setattr(alerts, "_unsure", [])
        monkeypatch.setattr(alerts, "_stored", None)
        clock.now += timedelta(seconds=after)
        hook.now = 5.0
        async with session_factory() as s:
            await alerts.load_unsure(s)

    return go


async def test_restart_does_not_lose_messages_waiting_for_a_repeat(two, restart):
    from app import alerts

    two.fail["webhook"] = two.refused
    assert await two.send("web-1 офлайн") is False
    await restart(3600)
    assert "1 ч назад" in f"{alerts._fmt_minutes(int((two.now - alerts._unsure[0]['sent']) // 60))} назад"
    two.fail.clear()
    assert await two.resend() == [("webhook", "web-1 офлайн")]
    await restart()
    assert not alerts._unsure


async def test_restarts_do_not_reset_the_number_of_repeats(two, restart):
    from app import alerts

    two.fail["webhook"] = two.refused
    await two.send("web-1 офлайн")
    sent = 0
    for _ in range(10):
        await restart()
        sent += len(await two.resend())
    assert sent == len(alerts.RESEND_AFTER)


async def test_messages_older_than_a_day_are_not_repeated(two, restart):
    from app import alerts

    two.fail["webhook"] = two.refused
    await two.send("web-1 офлайн")
    await restart(2 * 24 * 3600)
    assert not alerts._unsure


async def test_message_queued_before_the_first_read_is_kept(two, restart, session_factory, monkeypatch):
    """Вход заблокировали сразу после старта, раньше первого цикла коллектора."""
    from app import alerts

    alerts._later("webhook", "первое", None)
    await restart()
    monkeypatch.setattr(alerts, "_unsure", [])
    monkeypatch.setattr(alerts, "_stored", None)
    alerts._later("webhook", "второе", None)
    await restart()
    assert [i["text"] for i in alerts._unsure] == ["первое", "второе"]


@pytest.mark.parametrize("raw", ["не json", "{}", "[1]", '[{"channel": "webhook"}]', "null"])
async def test_unreadable_queue_does_not_stop_alerts(two, session, raw):
    from app import alerts, settings_store

    await settings_store.set_alerts_unsent(session, raw)
    await alerts.load_unsure(session)
    alerts._later("webhook", "web-1 офлайн", None)
    await alerts.save_unsure(session)
    assert "web-1 офлайн" in await settings_store.get_alerts_unsent(session)


async def test_waiting_messages_are_not_in_the_backup(session, tmp_path):
    import io
    import json
    import tarfile

    from app import backup, settings_store
    from app.config import Settings

    await settings_store.set_alerts_unsent(session, '["web-1 офлайн"]')
    await settings_store.set_hs_down_sent(session, True)
    archive = await backup.build_archive(session, Settings(data_dir=str(tmp_path)))
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        keys = [r["key"] for r in json.load(tar.extractfile("panel.json"))["app_settings"]]
    assert keys == [settings_store.HS_DOWN_KEY]


# --- то, что прежние проверки не держали ---

async def test_collector_checks_the_ca_root_expiry(session_factory, monkeypatch):
    from app import collector
    from app.config import Settings
    from tests.test_collector import _false, _none

    class _Client:
        async def get_nodes(self):
            return [{"id": "7", "name": "srv", "givenName": "srv", "online": True}]

        async def list_preauthkeys(self):
            return []

    called = []

    async def check(*_a):
        called.append(1)

    monkeypatch.setattr(collector, "get_client", lambda _s: _Client())
    monkeypatch.setattr(collector.dnsrecords, "sync", lambda *a, **k: _false())
    monkeypatch.setattr(collector.policy_apply, "reconcile_policy", _none)
    monkeypatch.setattr(collector, "_check_ca_expiry", check)
    await collector.collect_once(session_factory, Settings(headscale_api_key="k"))
    assert called


@needs_sh
@pytest.mark.skipif(not _gnu_tar(), reason="requires GNU tar")
def test_restore_does_not_unpack_what_hides_under_a_known_name(tmp_path):
    """tar по имени файла вытаскивает и все, что лежит «внутри» него."""
    from tests.test_audit_1221_r3 import OPS, _archive, _between

    block = _between((OPS / "restore.sh").read_text(encoding="utf-8"),
                     'if ! tar --numeric-owner -tvzf "$ARCHIVE"', 'rm -f "$TMP/.list" "$TMP/.members"\n')
    archive, out = tmp_path / "a.tar.gz", tmp_path / "out"
    _archive(archive, {"panel.json": b"{}", "headscale/db.sqlite/big": b"x" * 4096, "headscale/db.sqlite": b"x"})
    out.mkdir()
    (out / ".members").write_text("panel.json\nheadscale/db.sqlite\n", encoding="utf-8")
    subprocess.run([SH, "-c", f"set -eu\n{block}"], env={"PATH": "/usr/bin:/bin", "TMP": str(out),
                                                       "ARCHIVE": str(archive)}, capture_output=True)
    assert (out / "panel.json").exists() and not (out / "headscale/db.sqlite/big").exists()


# --- алерты об агентах, ключах и бэкапе ---

@pytest.fixture
def told(monkeypatch):
    from app import alerts, settings_store

    got: list[str] = []
    cfg = {"webhook": "https://hook.example.test/x", "down_delay_minutes": 0}

    async def send(_cfg, text, _link=None):
        got.append(text)
        return []

    async def config(_session, _settings):
        return dict(cfg)

    monkeypatch.setattr(alerts, "send_alert", send)
    monkeypatch.setattr(settings_store, "get_alert_config", config)
    monkeypatch.setattr(alerts, "_agent_silent", set())
    monkeypatch.setattr(alerts, "_silent_loaded", False)
    monkeypatch.setattr(alerts, "_clock", None)
    monkeypatch.setattr(alerts, "_STARTED", datetime(2000, 1, 1, tzinfo=timezone.utc))
    return SimpleNamespace(got=got, cfg=cfg)


async def _agents(session, seen):
    from app import alerts
    from app.config import Settings

    stamp = seen.isoformat()
    await alerts.reconcile_agents(session, Settings(agent_silent_minutes=10),
                                  {"1": {"last_poll": stamp, "last_applied": stamp}}, {"1": "db"}, {"1": True})


async def test_a_database_outage_is_not_the_silence_of_agents(session, told, monkeypatch):
    from app import alerts

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(alerts, "_clock", (now - timedelta(hours=1), alerts.time.monotonic() - 3600))
    await _agents(session, now - timedelta(hours=1))
    assert told.got == []
    monkeypatch.setattr(alerts, "_STARTED", now - timedelta(hours=1))
    await _agents(session, now - timedelta(hours=1))  # а это уже молчание
    assert len(told.got) == 1


async def test_agent_recovery_is_told_after_a_panel_restart(session, told, monkeypatch):
    from app import alerts

    now = datetime.now(timezone.utc)
    await _agents(session, now - timedelta(hours=1))
    assert len(told.got) == 1
    monkeypatch.setattr(alerts, "_agent_silent", set())
    monkeypatch.setattr(alerts, "_silent_loaded", False)
    await _agents(session, now)
    assert len(told.got) == 2 and "снова" in told.got[1]


async def test_backup_recovery_is_told_after_a_panel_restart(session_factory, told, monkeypatch):
    from app import autobackup
    from app.config import Settings

    for ok, text in ((False, "не создан"), (True, "")):
        monkeypatch.setattr(autobackup, "_last_ok", True)
        monkeypatch.setattr(autobackup, "_loaded", False)
        await autobackup._report(session_factory, Settings(), ok, text)
    assert len(told.got) == 2 and "снова проходит" in told.got[1]


async def test_key_expiry_waits_for_a_channel(session, told):
    from app import collector
    from app.config import Settings
    from app.models import NodeStatus

    now = datetime.now(timezone.utc)
    session.add(NodeStatus(node_id="1", name="db", online=True, changed_at=now))
    await session.commit()
    nodes = [{"id": "1", "name": "db", "expiry": (now + timedelta(days=2)).isoformat()}]
    hook = told.cfg.pop("webhook")
    await collector._check_key_expiry(session, Settings(key_expiry_warn_days=7), nodes)
    told.cfg["webhook"] = hook
    for _ in range(2):
        await collector._check_key_expiry(session, Settings(key_expiry_warn_days=7), nodes)
    assert len(told.got) == 1


# --- бэкап и скрипты обслуживания ---

def test_backup_is_published_to_another_disk(tmp_path, monkeypatch):
    import errno

    from app import backup

    def link(*_a, **_k):
        raise OSError(errno.EXDEV, "Cross-device link")

    monkeypatch.setattr(backup.os, "link", link)
    staged, target = tmp_path / "staged", tmp_path / "backups" / "a.tar.gz"
    target.parent.mkdir()
    staged.write_bytes(b"data")
    backup._publish(str(staged), str(target))
    assert target.read_bytes() == b"data" and [p.name for p in target.parent.iterdir()] == ["a.tar.gz"]
    with pytest.raises(FileExistsError):
        backup._publish(str(staged), str(target))
    assert len(list(target.parent.iterdir())) == 1


def test_forgotten_database_copies_are_removed(tmp_path, monkeypatch):
    import os

    from app import backup

    monkeypatch.setattr(backup.tempfile, "gettempdir", lambda: str(tmp_path))
    old, fresh, other = (tmp_path / f"{backup._TMP_PREFIX}old", tmp_path / f"{backup._TMP_PREFIX}new.sqlite",
                         tmp_path / "someone.sqlite")
    old.mkdir()
    (old / "db.sqlite").write_bytes(b"x")
    fresh.write_bytes(b"x")
    other.write_bytes(b"x")
    for path in (old, other):
        os.utime(path, (1, 1))
    backup.cleanup_snapshots()
    assert not old.exists() and fresh.exists() and other.exists()


@needs_sh
@pytest.mark.skipif(not (shutil.which("git") and shutil.which("bash")), reason="нужны git и bash")
def test_a_failed_code_update_leaves_the_directory_as_it_was(tmp_path):
    """Место кончилось посреди слияния: следующий запуск видел «незакоммиченные
    изменения» и отказывал навсегда."""
    from tests.test_audit_1221_r3 import OPS, _between

    text = (OPS / "update.sh").read_text(encoding="utf-8")
    move = _between(text, "move_code() {", "\n}\n")
    repo = tmp_path / "repo"
    script = f"""set -eu
        export GIT_AUTHOR_NAME=T GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=T
        export GIT_COMMITTER_EMAIL=t@example.invalid GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
        git init -q -b main "{repo}"; cd "{repo}"; APP=$PWD
        echo old > a; git add -A; git commit -qm 1; PREV_REF=$(git rev-parse HEAD)
        echo new > a; echo x > added; echo x > mine; git add -A; git commit -qm 2; git tag v2
        git checkout -q --detach "$PREV_REF"
        echo admin > mine
        git() {{
          if [ "$1" = merge ] && [ -n "${{FULL:-}}" ]; then echo new > a; echo x > added; return 1; fi
          command git "$@"
        }}
        {move}
        FULL=1
        if move_code refs/tags/v2; then exit 3; fi
        [ "$(cat a)" = old ] && [ ! -e added ] && [ "$(cat mine)" = admin ]
        command git diff --quiet HEAD
        FULL=; rm mine
        move_code refs/tags/v2
        [ "$(cat a)" = new ] && [ -e added ]"""
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr


@needs_sh
@pytest.mark.parametrize("conf, domain, ip, words", [
    ("server_url: https://hs.a.test\nderp:\n  server:\n    ipv4: 203.0.113.5", "hs.a.test", "203.0.113.5", ()),
    ("server_url: https://hs.a.test\nderp:\n  server:\n    ipv4: 203.0.113.5", "'hs.a.test'", "203.0.113.9",
     ("DERP", "--public-ip 203.0.113.9", "--hs-domain hs.a.test")),
    ("server_url: https://hs.a.test", "hs.b.test", "203.0.113.9", ("DNS-запись", "--hs-domain hs.b.test")),
])
def test_restore_on_another_server_tells_the_command(tmp_path, conf, domain, ip, words):
    from tests.test_audit_1221_r3 import OPS, _between

    block = _between((OPS / "restore.sh").read_text(encoding="utf-8"), "env_val() {", 'echo "   Вход - с паролем').rsplit("\n", 1)[0]
    (tmp_path / "data/headscale/config").mkdir(parents=True)
    (tmp_path / "data/headscale/config/config.yaml").write_text(conf + "\n", encoding="utf-8")
    (tmp_path / ".env").write_text(
        f"NODEROOST_DOMAIN=panel.a.test\nNODEROOST_HS_DOMAIN={domain}\nNODEROOST_PANEL_IP={ip}\n"
        "NODEROOST_ALLOW_IPS=198.51.100.0/24\n", encoding="utf-8")
    done = subprocess.run([SH, "-euc", f'APP="{tmp_path}"\n{block}'], capture_output=True, text=True, check=True)
    assert all(w in done.stdout for w in words) and bool(done.stdout.strip()) == bool(words)


# --- правка ноды сразу после переподключения, до цикла коллектора ---

@pytest.mark.parametrize("extra", [{}, {"exit_gateway": True}])
async def test_a_role_right_after_a_reconnect_keeps_the_server(session, monkeypatch, extra):
    from app import settings_store
    from app.api import nodes as api_nodes
    from app.schemas import AgentIn, NodeTagsIn
    from tests.test_access_terms import _rule
    from tests.test_r4_fin import USER, _Control, _patch, _servers

    hs = _Control([*_servers("3"), {"id": "9", "givenName": "db", "ipAddresses": ["100.64.0.9"],
                                    "tags": [], "preAuthKey": {"id": "100"}}])
    _patch(monkeypatch, api_nodes, hs)
    old = {"kind": "server", "description": "база", **extra}
    await settings_store.set_node_meta(session, "1", **old)
    await settings_store.set_acl_rules(session, [_rule(src="3", dst="1")])
    await settings_store.set_agent_all(session, {"1": {"token": "old", "routes": ["10.1.0.0/24"]}})
    await settings_store.stash_node_meta(session, "db", old, old_id="1", key_id="100")

    await api_nodes._set_tags("9", NodeTagsIn(tags=["web"]), USER, session, True)
    meta = await settings_store.get_node_meta(session)
    assert meta["9"]["kind"] == "server" and "1" not in meta
    assert (await settings_store.get_acl_rules(session))[0]["dst"]["value"] == "9"
    assert "tag:web" in hs.nodes["9"]["tags"]

    from app.api import agent as api_agent
    _patch(monkeypatch, api_agent, hs)
    await settings_store.stash_node_meta(session, "db", old, old_id="9", key_id="101")
    hs.nodes["11"] = {**hs.nodes["9"], "id": "11", "ipAddresses": ["100.64.0.11"], "preAuthKey": {"id": "101"}}
    await api_agent._put_agent(
        "11", AgentIn(routes=["10.2.0.0/24"], exit_node=bool(extra), base=[], exit_base=False), USER, session, True)
    assert set((await settings_store.get_agent_all(session))["11"]["routes"]) == {"10.1.0.0/24", "10.2.0.0/24"}


# --- «Проверить доступ» ---

def _router(nid, net, **extra):
    return {"id": nid, "givenName": f"n{nid}", "ipAddresses": [f"100.64.0.{nid}"], "tags": ["tag:lan"],
            "online": True, "availableRoutes": [net], "approvedRoutes": [net], **extra}


@pytest.mark.parametrize("target, dst, port, serving, verdict, via", [
    ("8.8.4.0/24", {"kind": "internet", "value": ""}, 443, "", "ok", "n4"),
    ("8.8.4.0/24", {"kind": "internet", "value": ""}, 80, "", "blocked", "n4"),
    ("10.1.0.0/24", {"kind": "cidr", "value": "10.1.0.0/24"}, 443, "5", "ok", "n5"),
])
async def test_access_check_names_the_node_headscale_uses(session, monkeypatch, target, dst, port, serving, verdict, via):
    from app import accesscheck, policy_apply, settings_store
    from app.config import Settings
    from tests.test_access_terms import _HS

    nodes = [{"id": "3", "givenName": "n3", "ipAddresses": ["100.64.0.3"], "tags": [], "online": True},
             _router("4", target)]
    if serving:
        nodes.append(_router("5", target, subnetRoutes=[target]))

    hs = _HS()
    hs.nodes = nodes
    await settings_store.set_acl_rules(session, [
        {"src": {"kind": "node", "value": "3"}, "dst": dst, "ports": "443"}])
    hs.policy = await policy_apply.build_policy(session, hs, Settings())
    got = await accesscheck.check(session, hs, Settings(), "3", "",
                                  target.replace("0/24", "4"), port)
    assert (got["verdict"], got["via"]) == (verdict, via), got
