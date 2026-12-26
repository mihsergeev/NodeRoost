"""Регрессии десятого круга аудита (релиз 0.42.0)."""
import asyncio
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_audit_r7 import SH, needs_sh, node  # noqa: F401
from tests.test_audit_r9 import _agents, _router, hook, told  # noqa: F401


def _restart(monkeypatch):
    from app import alerts, autobackup
    monkeypatch.setattr(alerts, "_agent_silent", set())
    monkeypatch.setattr(alerts, "_silent_loaded", False)
    monkeypatch.setattr(autobackup, "_last_ok", True)
    monkeypatch.setattr(autobackup, "_loaded", False)


@pytest.mark.parametrize("interval", [60, 0])
async def test_silent_agent_metrics_interval(session, told, monkeypatch, interval):
    from app import alerts
    from app.config import Settings
    t0 = datetime.now(timezone.utc)
    st = {"now": t0, "mono": 1000.0}

    class DT(datetime):
        @classmethod
        def now(cls, tz=None):
            return st["now"]

    monkeypatch.setattr(alerts, "datetime", DT)
    monkeypatch.setattr(alerts.time, "monotonic", lambda: st["mono"])
    stamp = t0.isoformat()
    for _ in range(120):  # два часа циклов раз в минуту: так ходит collector_loop при 0
        st["now"] += timedelta(seconds=60)
        st["mono"] += 60
        await alerts.reconcile_agents(session, Settings(agent_silent_minutes=10, metrics_interval=interval),
                                      {"1": {"last_poll": stamp, "last_applied": stamp}}, {"1": "db"}, {"1": True})
    assert len(told.got) == 1, told.got


async def test_silent_agent_waits_for_a_channel(session, told, monkeypatch):
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    url = told.cfg.pop("webhook")
    await _agents(session, old)
    told.cfg["webhook"] = url
    await _agents(session, old)
    _restart(monkeypatch)
    await _agents(session, old)
    assert len(told.got) == 1 and "не забирает" in told.got[0], told.got


async def test_no_recovery_without_a_warning(session, told, monkeypatch):
    now = datetime.now(timezone.utc)
    url = told.cfg.pop("webhook")
    await _agents(session, now - timedelta(hours=1))
    told.cfg["webhook"] = url
    await _agents(session, now)
    assert told.got == []


async def test_backup_problem_waits_for_a_channel(session_factory, told, monkeypatch):
    from app import autobackup
    from app.config import Settings
    _restart(monkeypatch)
    url = told.cfg.pop("webhook")
    await autobackup._report(session_factory, Settings(), False, "не создан")
    told.cfg["webhook"] = url
    await autobackup._report(session_factory, Settings(), False, "не создан")
    _restart(monkeypatch)
    await autobackup._report(session_factory, Settings(), False, "не создан")
    assert told.got == ["не создан"], told.got


async def test_stop_while_sending_keeps_the_alert(session_factory, told, monkeypatch):
    from app import alerts, settings_store
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    started = asyncio.Event()
    quick = alerts.send_alert

    async def slow(*a, **k):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(alerts, "send_alert", slow)

    async def cycle():
        async with session_factory() as s:
            await _agents(s, old)

    task = asyncio.create_task(cycle())
    await started.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    async with session_factory() as s:
        saved = await settings_store.get_agents_silent_sent(s)
    _restart(monkeypatch)
    monkeypatch.setattr(alerts, "send_alert", quick)
    await cycle()
    assert (saved, len(told.got)) == (set(), 1)


async def test_clock_back_is_not_a_recovery(session, told, monkeypatch):
    from app import alerts
    now = datetime.now(timezone.utc)
    await _agents(session, now - timedelta(hours=1))
    assert len(told.got) == 1
    # часы перевели на 3 часа назад: та же отметка теперь в будущем
    monkeypatch.setattr(alerts, "_clock", (now + timedelta(hours=3), alerts.time.monotonic()))
    await _agents(session, now + timedelta(hours=2))
    assert len(told.got) == 1, told.got


async def test_order_of_repeats(hook):  # noqa: F811
    hook.error = hook.slow
    for _ in range(3):
        await hook.send("сервер «db» офлайн")
    hook.error = None
    hook.got.clear()
    await hook.send("сервер «db» снова онлайн")
    first = list(hook.got)
    seq = first + await hook.resend(60)
    assert "снова онлайн" in seq[0] and seq[-1].startswith("🔁 Повтор"), seq


async def test_access_check_names_the_router_of_the_exact_net(session):
    from app import accesscheck, policy_apply, settings_store
    from app.config import Settings
    from tests.test_access_terms import _HS
    hs = _HS()
    hs.nodes = [
        {"id": "3", "givenName": "n3", "ipAddresses": ["100.64.0.3"], "tags": [], "online": True},
        {**_router("4", "10.1.0.0/24", subnetRoutes=["10.1.0.0/16"]),
         "availableRoutes": ["10.1.0.0/16", "10.1.0.0/24"], "approvedRoutes": ["10.1.0.0/16", "10.1.0.0/24"]},
        _router("5", "10.1.0.0/24", subnetRoutes=["10.1.0.0/24"]),
    ]
    await settings_store.set_acl_rules(session, [
        {"src": {"kind": "node", "value": "3"}, "dst": {"kind": "cidr", "value": "10.1.0.0/24"}, "ports": "443"}])
    hs.policy = await policy_apply.build_policy(session, hs, Settings())
    got = await accesscheck.check(session, hs, Settings(), "3", "", "10.1.0.4", 443)
    assert got["via"] == "n5", got


def test_marks_of_sent_alerts_are_not_restored():
    from app import settings_store
    from app.restore_panel import _sanitize_setting
    assert _sanitize_setting(settings_store.BACKUP_FAILED_KEY, "1") is None
    assert _sanitize_setting(settings_store.HS_DOWN_KEY, "1") is None
    assert _sanitize_setting(settings_store.AGENTS_SILENT_KEY, '["1"]') is None


@pytest.mark.usefixtures("stepped_up")
async def test_two_saves_at_once(client, monkeypatch):
    from app.api import alerts as api
    from tests.test_audit_r9 import _headers
    h = await _headers(client)
    url = "/api/alerts"
    body = {"telegram_token": "1:first-1111", "telegram_chat": "5", "telegram_api": "", "webhook": "",
            "down_delay_minutes": 0}
    old = (await client.put(url, headers=h, json=body)).json()

    async def dns(_v):
        await asyncio.sleep(0.3)

    monkeypatch.setattr(api.urlguard, "check_outbound_url", dns)
    base = {**body, "telegram_token": "...1111", "revision": old["revision"]}
    a, b = await asyncio.gather(
        client.put(url, headers=h, json={**base, "telegram_token": "1:second-2222"}),
        client.put(url, headers=h, json={**base, "down_delay_minutes": 30}))
    now = (await client.get(url, headers=h)).json()
    assert sorted([a.status_code, b.status_code]) == [200, 409], (a.status_code, b.status_code, now)


async def test_exit_clients_right_after_a_reconnect(session, monkeypatch):
    """Устройство с выходом через шлюзы 1 и 2 (принудительно через 2) переподключилось."""
    from app import settings_store
    from app.api import nodes as api_nodes
    from app.schemas import ExitClientsIn
    from tests.test_r4_fin import USER, _Control, _patch, _servers

    hs = _Control([*_servers("1", "2"), {"id": "9", "givenName": "pc", "ipAddresses": ["100.64.0.9"],
                                         "tags": [], "preAuthKey": {"id": "100"}}])
    _patch(monkeypatch, api_nodes, hs)
    for gw in ("1", "2"):
        await settings_store.set_node_meta(session, gw, kind="server", exit_gateway=True)
    old = {"kind": "device", "exit_via": ["1", "2"], "force_exit": "2"}
    await settings_store.set_node_meta(session, "5", **old)
    await settings_store.set_agent_all(session, {"5": {"token": "t", "use_exit": "100.64.0.2"}})
    await settings_store.stash_node_meta(session, "pc", old, old_id="5", key_id="100")
    # окно «кому разрешен выход» шлюза 1: новая запись устройства еще без галки, ее ставят
    await api_nodes._set_exit_clients("1", ExitClientsIn(devices=["9"], base=[]), USER, session, True)
    await settings_store.claim_pending_meta(session, list(hs.nodes.values()))
    meta = (await settings_store.get_node_meta(session))["9"]
    assert sorted(meta["exit_via"]) == ["1", "2"], meta


@pytest.mark.parametrize("net, internet, want", [
    ("198.18.0.0/24", True, "ok"), ("198.18.0.0/24", False, "blocked"), ("10.9.0.0/24", True, "blocked")])
async def test_access_check_counts_the_internet_rule_like_headscale(session, net, internet, want):
    """198.18.0.0/15 для Python не публичная, а правило «интернет» ее открывает."""
    from app import accesscheck, policy_apply, settings_store
    from app.config import Settings
    from tests.test_access_terms import _HS
    hs = _HS()
    hs.nodes = [{"id": "3", "givenName": "n3", "ipAddresses": ["100.64.0.3"], "tags": [], "online": True},
                _router("4", net, subnetRoutes=[net])]
    if internet:
        await settings_store.set_acl_rules(session, [
            {"src": {"kind": "node", "value": "3"}, "dst": {"kind": "internet", "value": ""}, "ports": "*"}])
    hs.policy = await policy_apply.build_policy(session, hs, Settings())
    got = await accesscheck.check(session, hs, Settings(), "3", "", net.replace("0/24", "10"), 8080)
    assert got["verdict"] == want, got


@needs_sh
def test_exit_is_taken_off_while_the_gateway_is_dead(node):  # noqa: F811
    """Весь DNS идет через шлюз: умер он - имя панели не разрешить, и снять выход
    из панели было нельзя."""
    assert node().rc == 0
    (node.bin / "getent").write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
    curl = (node.bin / "curl").read_text(encoding="utf-8")
    (node.bin / "curl").write_text(curl.replace("cat > /dev/null", """cat > /dev/null
        case "$*" in *"--resolve panel.example.test:443:203.0.113.10 "*) ;; *) exit 6;; esac"""), encoding="utf-8")
    done = node(use_exit="")
    assert done.saved and "set --exit-node=" in done.tailscale, done.err


@needs_sh
def test_agent_needs_neither_cmp_nor_a_ready_sysctl_dir(node):  # noqa: F811
    (node.bin / "cmp").write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
    (node.bin / "cmp").chmod(0o755)
    assert node().saved
    assert not any(c.startswith("set ") for c in node().tailscale)
    from app import agent
    setup = agent.build_setup("https://panel.example.test/agent/fake-token")
    assert setup.index("mkdir -p /etc/sysctl.d") < setup.index('> "\\$FWD"') and "AccuracySec=1s" in setup


@needs_sh
def test_a_mirror_that_froze_is_a_failure():
    from app import enroll
    from tests.test_enroll import _S
    script = enroll.build_script("linux", _S, "KEY", "n1")
    assert "--speed-time" in script and "curl -fsSL \"$SRC" not in script


@needs_sh
def test_join_makes_the_agent_repeat_a_failed_ca_update():
    from app import enroll
    block = enroll._CA_LINUX
    assert block.index("rm -f /lib65/noderoost-agent/ca-checked") < block.index("install -m644")


# --- скрипты обслуживания ---

def _ops(name):
    from tests.test_audit_1221_r3 import OPS
    return (OPS / name).read_text(encoding="utf-8")


@needs_sh
@pytest.mark.parametrize("name", ["restore.sh", "update.sh"])
def test_ctrl_c_with_a_dead_tee_still_stops_the_worker(tmp_path, name):
    """tee умирал от того же Ctrl+C, и вывод сообщения убивал показывающий процесс
    раньше, чем он останавливал работу."""
    from tests.test_audit_1221_r3 import _between
    block = _between(_ops(name), "    stop_worker() {", "    trap '' PIPE\n")
    # sleep 0.3 - канал уже закрыт читателем
    script = (f'set -eu\nWORKER=77\nASKED={"" if name == "restore.sh" else 0}\nMARK=/nonexistent\n'
              f'kill() {{ command echo "$*" >> "{tmp_path}/killed"; }}\n{block}\nsleep 0.3\nstop_worker TERM\n'
              f'command echo alive >> "{tmp_path}/killed"\n')
    (tmp_path / "s.sh").write_text(script, encoding="utf-8")
    subprocess.run([SH, "-c", f'{SH} "{tmp_path}/s.sh" | true'], timeout=30)
    text = (tmp_path / "killed").read_text(encoding="utf-8")
    assert "-TERM" in text and "77" in text and "alive" in text


@needs_sh
@pytest.mark.parametrize("replaced", ["1", "2"])
def test_restore_rollback_needs_no_space_and_loses_nothing(tmp_path, replaced):
    """Возврат копией на полном диске оставлял пустой ключ, и headscale не запускался."""
    from tests.test_audit_1221_r3 import _between
    text = _ops("restore.sh")
    hs, tmp = tmp_path / "data/headscale", tmp_path / "tmp"
    for folder in (hs / "lib", hs / "config", tmp / "headscale/lib"):
        folder.mkdir(parents=True)
    (tmp / "headscale/lib/noise_private.key").write_text("new")
    (hs / "lib/noise_private.key.before-restore").write_text("old key")
    (hs / "lib/noise_private.key").write_text("")
    (hs / "lib/db.sqlite").write_text("not moved yet" if replaced == "1" else "new base")
    if replaced == "2":
        (hs / "lib/db.sqlite.before-restore").write_text("not moved yet")
        (hs / "config/extra-records.json").write_text("[]")  # до восстановления не было
    script = (f'set -eu\nAPP="{tmp_path}"\nTMP="{tmp}"\nENV_TMP=\n'
              + _between(text, 'HS_DATA="$APP/data/headscale"', "# Вывод compose - в файл")
              + "cp() { return 1; }\nquiet() { :; }\n" + _between(text, "cleanup() {", "trap cleanup EXIT")
              + f"\nSTOPPED=1\nREPLACED={replaced}\nexit 0\n")
    done = subprocess.run([SH, "-c", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    left = {p.name: p.read_text() for p in hs.rglob("*") if p.is_file()}
    assert left == {"noise_private.key": "old key", "db.sqlite": "not moved yet"}


def test_restore_starts_the_panel_base_before_stopping_anything():
    text = _ops("restore.sh")
    assert text.index("up -d --no-deps --wait db") < text.index("compose stop backend headscale")


@needs_sh
def test_interrupted_offsite_backup_does_not_go_on():
    line = next(x for x in _ops("backup-offsite.sh").splitlines() if x.startswith("trap ") and "TERM" in x)
    done = subprocess.run([SH, "-c", f"{line}\nkill -TERM $$\necho дальше"], capture_output=True, text=True)
    assert done.returncode == 143 and not done.stdout


async def test_two_reconnects_under_one_name_keep_both_settings(session):
    """Имя удаленной ноды досталось другой, и ее переподключение затирало чужую запись."""
    from app import settings_store as store
    until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    for nid, note in (("500", "первая"), ("501", "вторая")):
        await store.set_node_meta(session, nid, description=note)
        meta = await store.get_node_meta(session)
        await store.stash_node_meta(session, "srv-a", meta[nid], old_id=nid, key_id=f"k{nid}",
                                    until=until, roles=["db"])
    await store.set_acl_rules(session, [
        {"id": n, "src": {"kind": "node", "value": "9"}, "dst": {"kind": "node", "value": n}, "ports": "22"}
        for n in ("500", "501")])
    assert await store.waiting_ids(session) == {"500", "501"}
    for nid in ("500", "501"):  # повтор выдает скрипт с именем без служебной приписки
        name, entry = await store.pending_reconnect(session, nid)
        assert (name, entry["key_id"]) == ("srv-a", f"k{nid}")
    # повтор второй заменяет только свою запись
    await store.stash_node_meta(session, "srv-a", {"description": "вторая"}, old_id="501",
                                key_id="k502", until=until, roles=["db"])
    back = [{"id": "601", "givenName": "srv-a", "preAuthKey": {"id": "k500"}},
            {"id": "602", "givenName": "srv-a-1", "preAuthKey": {"id": "k502"}}]
    assert await store.claim_pending_meta(session, back) == 2
    meta = await store.get_node_meta(session)
    assert (meta["601"]["description"], meta["602"]["description"]) == ("первая", "вторая")
    assert {r["dst"]["value"] for r in await store.get_acl_rules(session)} == {"601", "602"}
    assert not await store.waiting_ids(session)


async def test_expired_reconnect_gives_its_name_back(session):
    from app import settings_store as store
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    await store.stash_node_meta(session, "pc", {"description": "a"}, old_id="1", key_id="1", until=old)
    await store.stash_node_meta(session, "pc", {"description": "b"}, old_id="2", key_id="2")
    assert await store.waiting_ids(session) == {"2"}


def test_single_address_is_checked_without_walking_all_devices(monkeypatch):
    from app import aclgen
    devices = {"100.64.0.3", "fd7a:115c:a1e0::3"}
    monkeypatch.setattr(aclgen, "_address", lambda _ip: pytest.fail("перебор устройств"))
    for dst in ("100.64.0.3", "100.64.0.3/32", "fd7a:115c:a1e0::3", "fd7a:115c:a1e0:0::3/128"):
        assert aclgen.covers_mesh(dst, devices), dst
    for dst in ("100.64.0.4", "8.8.8.8/32", "fd7a:115c:a1e0::4", "tag:db"):
        assert not aclgen.covers_mesh(dst, devices), dst


async def test_policy_gets_more_time_than_other_requests(monkeypatch):
    """headscale считает политику со шлюзом в большой сети дольше общего срока."""
    from app import hs_client

    class Slow:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, **kw):
            await asyncio.sleep(0.3)
            return hs_client.httpx.Response(200, json={"policy": "{}", "nodes": []})

    monkeypatch.setattr(hs_client.httpx, "AsyncClient", Slow)
    monkeypatch.setattr(hs_client, "POLICY_TIMEOUT", 5)
    for api in ("v1", "v0"):
        client = hs_client.HeadscaleClient("http://hs-slow:8080", "k", timeout=0.05, api=api)
        await client.set_policy("{}")
        with pytest.raises(hs_client.HeadscaleError):
            await client.get_policy()


@needs_sh
@pytest.mark.parametrize("ran", [None, 0, 1])
def test_restore_after_a_killed_one_takes_back_the_only_copies(tmp_path, ran):
    """kill -9 посреди переноса: прежние файлы лежат только рядом, под чужим именем."""
    from tests.test_audit_1221_r3 import _between
    text = _ops("restore.sh")
    hs, tmp = tmp_path / "data/headscale", tmp_path / "tmp"
    for folder in (hs / "lib", hs / "config", tmp / "headscale/lib"):
        folder.mkdir(parents=True)
    (tmp / "headscale/lib/noise_private.key").write_text("new")
    (hs / "lib/db.sqlite.before-restore").write_text("old base")
    (hs / "lib/noise_private.key.before-restore").write_text("old key")
    if ran is not None:  # база из прошлого архива уже на месте
        (hs / "lib/db.sqlite").write_text("base")
        (hs / "lib/noise_private.key").write_text("key")
    script = (f'set -eu\ncatch_signals() {{ :; }}\nHS_RAN={ran or 0}\nTMP="{tmp.as_posix()}"\nHS_DATA="{hs.as_posix()}"\nOLD=.before-restore\n'
              + _between(text, "headscale_files() {", "\n}\n")
              + _between(text, "# Прошлое восстановление убили", "REPLACED=1"))
    subprocess.run([SH, "-c", script], check=True, capture_output=True, text=True, encoding="utf-8")
    # headscale работал - нынешней базой уже пользуются, иначе нужна прежняя
    want = ("base", "key") if ran else ("old base", "old key")
    assert ((hs / "lib/db.sqlite").read_text(), (hs / "lib/noise_private.key").read_text()) == want
    assert not list(hs.rglob("*.before-restore"))
    kept = [(d / "lib/db.sqlite").read_text() for d in hs.glob("before-restore-*")]
    assert kept == ([] if ran is None else ["old base"] if ran else ["base"])
