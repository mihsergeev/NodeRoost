import hashlib
import os
import shutil
import subprocess

import pytest

from app import enroll, settings_store
from app.config import Settings
from tests.conftest import ADMIN_PASSWORD

_S = Settings(headscale_server_url="https://hs.test", tailscale_version="1.98.8")


def test_linux_script():
    s = enroll.build_script("linux", _S, "authkey-abc", "web-1")
    assert "1.98.8" in s
    assert "https://hs.test" in s
    assert "authkey-abc" in s
    assert "web-1" in s
    assert "pkgs.tailscale.com/stable" in s
    # контрольная сумма обязательна: из архива ставится tailscaled под root
    assert "$SRC/$PKG.sha256" in s and "sha256sum" in s
    assert "установка остановлена" in s
    assert "tailscale up --reset --login-server=" in s
    # без --accept-routes источник молча игнорирует направления/полный туннель
    assert "--accept-routes" in s


@pytest.mark.skipif(os.name != "posix", reason="runs the generated Linux shell script")
@pytest.mark.parametrize("checksum_case", ["valid", "missing", "empty", "malformed", "mismatch", "no-tool"])
def test_linux_checks_download_before_extracting(tmp_path, checksum_case):
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("awk", "mkdir", "mktemp", "rm", "tr", "uname"):
        (tools / name).symlink_to(shutil.which(name))
    if checksum_case != "no-tool":
        (tools / "sha256sum").symlink_to(shutil.which("sha256sum"))
    curl = tools / "curl"
    curl.write_text(
        """#!/bin/sh
case "$2" in
  *.sha256) [ "$CHECKSUM_CASE" != missing ] && printf '%s\\n' "$CHECKSUM" > "$4" ;;
  *) printf '%s' 'test archive' > "$4" ;;
esac
"""
    )
    curl.chmod(0o755)
    tar = tools / "tar"
    tar.write_text('#!/bin/sh\nprintf "%s\\n" extracted\nexit 42\n')
    tar.chmod(0o755)
    expected = hashlib.sha256(b"test archive").hexdigest()
    checksum = {"empty": "", "malformed": "1234", "mismatch": "0" * 64}.get(checksum_case, expected.upper())
    result = subprocess.run(
        ["/bin/sh"], input=enroll.build_script("linux", _S, "test-key", "lab").replace("/dev/net/tun", "/dev/null"),
        env={**os.environ, "PATH": str(tools), "TMPDIR": str(tmp_path),
             "CHECKSUM_CASE": checksum_case, "CHECKSUM": checksum},
        text=True, capture_output=True, timeout=15,
    )
    if checksum_case == "valid":
        assert result.returncode == 42
        assert "extracted" in result.stdout
    else:
        assert result.returncode == 1
        assert "установка остановлена" in result.stderr
        assert "extracted" not in result.stdout
    assert list(tmp_path.iterdir()) == [tools]


@pytest.mark.skipif(os.name != "posix", reason="runs the generated Linux shell script")
@pytest.mark.parametrize(
    ("magic_dns", "accept_dns", "lookup_ok", "warn"),
    [
        ("true", "true", "yes", False),
        ("true", "true", "no", True),
        ("false", "true", "no", False),
        ("true", "false", "no", False),
    ],
)
def test_linux_enroll_warns_only_if_enabled_system_dns_fails(
    tmp_path, magic_dns, accept_dns, lookup_ok, warn
):
    tailscale = tmp_path / "tailscale"
    tailscale.write_text(
        """#!/bin/sh
case "$1" in
  up) exit 0 ;;
  status) printf '{\n  "Self": {\n    "Online": true, "DNSName": "lab.example.test."\n  },\n  "CurrentTailnet": {\n    "MagicDNSEnabled": %s\n  }\n}\n' "$MAGIC_DNS" ;;
  ip) printf '100.64.0.1\n' ;;
  debug) printf '{\n  "CorpDNS": %s,\n  "WantRunning": true\n}\n' "$ACCEPT_DNS" ;;
  *) exit 1 ;;
esac
"""
    )
    tailscale.chmod(0o755)
    getent = tmp_path / "getent"
    getent.write_text(
        """#!/bin/sh
[ "$1" = hosts ] || exit 2
printf '%s' "$2" > "$LOOKUP_FILE"
[ "$LOOKUP_OK" = yes ]
"""
    )
    getent.chmod(0o755)
    lookup = tmp_path / "lookup"
    result = subprocess.run(
        ["sh"],
        input=enroll.build_script("linux", _S, "test-key", "lab"),
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "MAGIC_DNS": magic_dns,
            "ACCEPT_DNS": accept_dns,
            "LOOKUP_OK": lookup_ok,
            "LOOKUP_FILE": str(lookup),
        },
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert 'нода "lab" подключена' in result.stdout
    if magic_dns == accept_dns == "true":
        assert lookup.read_text() == "lab.example.test."
    else:
        assert not lookup.exists()
    assert ("системный DNS не разрешает lab.example.test." in result.stderr) == warn
    assert ("ufw status numbered" in result.stderr) == warn


def test_windows_script():
    s = enroll.build_script("windows", _S, "authkey-xyz", "win-1")
    assert "1.98.8" in s
    assert "tailscale-setup-" in s
    assert "PROCESSOR_ARCHITECTURE" in s
    assert "authkey-xyz" in s and "win-1" in s
    assert "msiexec" in s


async def _login(client):
    r = await client.post(
        "/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
    )
    return r.json()["access_token"]


async def test_enroll_requires_auth(client):
    r = await client.post("/api/enroll", json={"name": "x", "os": "linux"})
    assert r.status_code == 401


async def test_enroll_503_without_key(client):
    token = await _login(client)
    r = await client.post(
        "/api/enroll",
        json={"name": "web-1", "os": "linux"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 503


def test_scripts_reset_previous_tailscale_settings():
    """Без --reset `tailscale up` отказывается менять настройки на машине, где
    уже был задан хоть один неявный флаг (например --exit-node-allow-lan-access
    после выхода через шлюз): «requires mentioning all non-default flags».
    Подключение и переподключение молча падали."""
    from app.config import Settings
    from app import enroll

    st = Settings(headscale_server_url="https://hs.example")
    for os_name in ("linux", "windows"):
        script = enroll.build_script(os_name, st, "hskey-auth-x", "node-1")
        assert "--reset" in script, os_name


class _ReuseClient:
    """headscale, который узнал машину и отдал её СТАРУЮ запись."""

    def __init__(self):
        self.renamed: tuple[str, str] | None = None

    async def get_nodes(self):
        return [
            {"id": "4", "name": "new-net", "givenName": "laptop",
             "ipAddresses": ["100.64.0.4"], "preAuthKey": {"id": "5"}},
        ]

    async def rename_node(self, node_id, new_name):
        self.renamed = (node_id, new_name)
        return {"node": {"id": node_id, "name": "new-net", "givenName": new_name,
                         "ipAddresses": ["100.64.0.4"], "preAuthKey": {"id": "5"}}}


def _issued(name):
    async def get(_session):
        return {"5": {"name": name, "by": "admin", "key_created": "", "done": False, "was": "", "busy": False}}
    return get


async def _status(client, monkeypatch, hostname):
    from app.api import enroll as api_enroll

    hs = _ReuseClient()
    monkeypatch.setattr(api_enroll, "get_client", lambda _s: hs)
    monkeypatch.setattr(api_enroll, "require_hs", lambda _s: None)
    r = await client.post("/api/auth/login",
                          json={"username": "admin", "password": ADMIN_PASSWORD})
    tok = r.json()["access_token"]
    monkeypatch.setattr(settings_store, "get_enroll_names", _issued(hostname))
    resp = await client.get("/api/enroll/status?key_id=5",
                            headers={"Authorization": f"Bearer {tok}"})
    return resp.json(), hs


async def test_enroll_renames_reused_record(client, monkeypatch):
    """Машина уже была в сети: запись переиспользована — переименовать и сказать."""
    body, hs = await _status(client, monkeypatch, "new-net")
    assert body["connected"] is True
    assert body["reused_from"] == "laptop"       # чью запись заняли
    assert hs.renamed == ("4", "new-net")        # имя стало запрошенным
    assert body["node"]["name"] == "new-net"


async def test_enroll_quiet_when_name_matches(client, monkeypatch):
    body, hs = await _status(client, monkeypatch, "laptop")
    assert body["connected"] is True and body["reused_from"] is None
    assert hs.renamed is None                    # переименовывать нечего


def test_scripts_report_the_name_the_control_server_gave():
    """Скрипт должен докладывать то, что есть, а не то, что просили.

    На машине, уже подключённой к сети, `tailscale up` возвращает 0 с любым
    ключом — даже просроченным, — и скрипт бодро писал «нода подключена», хотя
    в панели не появлялось ничего.
    """
    for os_name in ("linux", "macos", "windows"):
        s = enroll.build_script(os_name, _S, "key", "web-1")
        assert 'DNSName' in s, os_name            # имя берём у control-сервера
        assert "уже была в этой сети" in s        # честный отчёт о переиспользовании
        assert "не подтвердилось" in s            # и о неподтверждённом подключении


def test_scripts_can_move_a_machine_from_another_control_server():
    """Переезд с другой панели: Tailscale не меняет control-сервер без force-reauth.

    Скрипт падал с его английской строкой «can't change --login-server without
    --force-reauth», не сказав ни что случилось, ни что делать.
    """
    for os_name in ("linux", "macos", "windows"):
        s = enroll.build_script(os_name, _S, "key", "web-1")
        assert "force-reauth" in s, os_name
        assert "другому control-серверу" in s, os_name


def test_join_script_installs_the_root():
    """Скрипт подключения ставит корень сам: на ноутбуке агента не будет никогда,
    а «сразу и без проблем» — это чтобы имя открылось с первой минуты."""
    from app import enroll as e

    from app import ca

    # настоящий корень: в скрипт идет только пересобранный из DER сертификат
    pem = ca.build_root("NodeRoost internal CA", 1)[1]
    lin = e.build_script("linux", Settings(), "KEY", "n1", ca_pem=pem)
    assert "update-ca-certificates" in lin and pem in lin
    win = e.build_script("windows", Settings(), "KEY", "n1", ca_pem=pem)
    assert r"Cert:\LocalMachine\Root" in win and pem in win
    mac = e.build_script("macos", Settings(), "KEY", "n1", ca_pem=pem)
    assert "add-trusted-cert" in mac and pem in mac
    # своей CA нет — в скрипте не должно остаться ни блока, ни следа плейсхолдера
    plain = e.build_script("linux", Settings(), "KEY", "n1")
    assert "NRCAEOF" not in plain and "BEGIN CERTIFICATE" not in plain and "@@" not in plain


def test_windows_script_fails_loudly():
    """Скрипт вставляют в консоль целиком, а PowerShell выполняет вставленное
    построчно: без общего блока падение установщика не останавливало остальное, и
    человек получал каскад вторичных ошибок («tailscale.exe не распознано»,
    «подключение не подтвердилось»), из которых настоящая причина не видна.
    Так и случилось на живой машине.
    """
    from app import enroll as e

    s = e.build_script("windows", _S, "KEY", "ms-noute")
    assert s.count("\n& {\n") == 1 and s.rstrip().endswith("}")  # один блок
    # права проверяются ДО установки: без них msiexec /quiet молча не ставит ничего
    assert "IsInRole(" in s and "ОТ АДМИНИСТРАТОРА" in s
    # код возврата установщика больше не игнорируется, и есть подробный лог
    assert "-PassThru" in s and "$p.ExitCode" in s and "/l*v" in s
    assert "1603" in s and "1618" in s  # частые коды объясняются словами
    # путь к клиенту ищется, а не угадывается (32-битный PowerShell даёт x86)
    assert "ProgramFiles(x86)" in s
    # Подпись и издатель проверяются до запуска скачанного установщика.
    assert s.index("Get-AuthenticodeSignature") < s.index("Start-Process msiexec.exe")
    assert "$signature.Status -ne 'Valid'" in s and "SERIALNUMBER=1131559-5" in s
    assert "::SimpleName, $false) -cne 'Tailscale Inc.'" in s
    # ошибки прерывают блок, а не печатаются в никуда
    assert "Write-Error" not in s


def test_old_roots_are_replaced_not_stacked():
    """Корень, выпущенный заново, старый не отменяет: без уборки в хранилище
    копились бы мёртвые «NodeRoost internal CA», которым машина всё ещё верит."""
    from app import enroll as e

    from app import ca

    # настоящий корень: в скрипт идет только пересобранный из DER сертификат
    pem = ca.build_root("NodeRoost internal CA", 1)[1]
    win = e.build_script("windows", _S, "KEY", "n1", ca_pem=pem)
    assert "NodeRoost internal CA" in win and "Remove-Item" in win
    mac = e.build_script("macos", _S, "KEY", "n1", ca_pem=pem)
    assert "delete-certificate" in mac


async def test_join_link_serves_the_script_until_the_key_expires(client):
    """Скрипт по ссылке — чтобы подключение было ОДНОЙ командой: вставленный в
    консоль текст выполняется построчно, и падение в середине не останавливает
    остальное. Ссылка живёт столько же, сколько ключ внутри неё: она ровно
    настолько же секретна, и переживать его ей незачем.
    """
    from datetime import datetime, timedelta, timezone

    from app import settings_store

    app = client._transport.app
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    async with app.state.session_factory() as s:
        await settings_store.save_join_script(s, "tok1", "#!/bin/sh\necho живой", "linux", later)
        await settings_store.save_join_script(s, "tok2", "#!/bin/sh\necho старый", "linux", past)

    r = await client.get("/join/tok1")
    assert r.status_code == 200 and "живой" in r.text
    assert r.headers["content-type"].startswith("text/plain")
    assert (await client.get("/join/tok2")).status_code == 404  # протух вместе с ключом
    assert (await client.get("/join/нет-такого")).status_code == 404


def test_join_script_does_not_make_a_gateway():
    """Шлюзом выхода нода становится в своей карточке, а не в минуту подключения.

    Флаг едет агенту, он анонсирует exit и закрепляет ip_forward сам, поэтому
    скрипту тут делать нечего - и решение не приходится принимать заранее.
    """
    from app import enroll as e

    script = e.build_script("linux", _S, "KEY", "gw-1")
    assert "--advertise-exit-node" not in script
    # снять закрепленное агентом прежней панели можно, включить - нет
    assert "ip_forward = 1" not in script and "ip_forward=1" not in script


def test_every_node_joins_with_mesh_dns():
    """Выбора у ноды больше нет, и это не упрощение ради упрощения.

    Имена сети панель раздаёт маршрутами их зон (dns.nameservers.split): нода
    спрашивает у меша ровно свои имена, а всё остальное - у собственного
    резолвера. Весь DNS уходит в меш, только если в разделе DNS заданы свои
    DNS-серверы, и решается это один раз там, а не галкой у каждой ноды.
    """
    from app import enroll as e

    for os_name in ("linux", "windows", "macos", "android"):
        assert "--accept-dns" not in e.build_script(os_name, _S, "KEY", "n1")


async def test_reconnect_leaves_mesh_dns_alone(client, monkeypatch):
    """Переподключение зовёт `tailscale up --reset`, то есть возвращает клиента к
    умолчаниям. Умолчание теперь одно для всех - DNS меша включён, - поэтому
    скрипт его не выключает. А заметки панели переезжают на новую запись ноды:
    она приходит с другим id."""
    from app import settings_store
    from app.api import nodes as api_nodes

    class _HS:
        async def get_node(self, node_id):
            return {"id": node_id, "givenName": "srv-1"}

        async def get_nodes(self):
            return [{"id": "7", "givenName": "srv-1"}]

        async def ensure_user(self, name):
            return {"id": "1", "name": name}

        async def create_preauthkey(self, *a, **k):
            return {"id": "5", "key": "hskey-auth-test"}

        async def delete_node(self, node_id):
            return {}

    monkeypatch.setattr(api_nodes, "get_client", lambda _s: _HS())
    monkeypatch.setattr(api_nodes, "require_hs", lambda _s: None)

    async def _no_policy(*a, **k):
        return None

    monkeypatch.setattr(api_nodes, "apply_policy", _no_policy)

    app = client._transport.app
    async with app.state.session_factory() as s:
        await settings_store.set_node_meta(s, "7", kind="server")

    r = await client.post("/api/auth/login",
                          json={"username": "admin", "password": ADMIN_PASSWORD})
    tok = r.json()["access_token"]
    resp = await client.post("/api/nodes/7/reconnect", json={"os": "linux", "password": ADMIN_PASSWORD},
                             headers={"Authorization": f"Bearer {tok}"})
    assert resp.status_code == 200
    assert "--accept-dns" not in resp.json()["script"]

    async with app.state.session_factory() as s:
        assert await settings_store.claim_pending_meta(s, [{"id": "42", "givenName": "srv-1"}]) == 0
        moved = await settings_store.claim_pending_meta(s, [
            {"id": "42", "givenName": "srv-1", "preAuthKey": {"id": "5"}},
        ])
        assert moved == 1
        meta = await settings_store.get_node_meta(s)
    assert meta["42"]["kind"] == "server"
    assert "7" not in meta


async def test_pending_note_survives_a_meta_written_first(session):
    """Заметка откладывается по имени (ноды ещё нет), а тип панель может записать
    раньше - сливаем, иначе отложенное потерялось бы."""
    from app import settings_store

    await settings_store.stash_node_meta(session, "srv-2", {"description": "стенд"})
    await settings_store.set_node_meta(session, "9", kind="server")
    await settings_store.claim_pending_meta(session, [{"id": "9", "givenName": "srv-2"}])
    meta = await settings_store.get_node_meta(session)
    assert meta["9"]["description"] == "стенд"
    assert meta["9"]["kind"] == "server"  # выставленное руками не затёрто


async def test_join_link_closes_after_it_has_been_handed_out(client):
    """Ссылка жила целый час и не закрывалась после выдачи: кто увидел ее в
    этот час, мог подключить в сеть свою машину вместо чужой."""
    from datetime import datetime, timedelta, timezone

    from app import settings_store
    from app.db import create_engine_and_factory
    from app.config import get_settings

    settings = get_settings()
    engine, factory = create_engine_and_factory(settings.db_url)
    exp = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    async with factory() as session:
        await settings_store.save_join_script(session, "jtok", "echo hi", "linux", exp)

    first = await client.get("/join/jtok")
    assert first.status_code == 200 and "echo hi" in first.text

    # тот же человек повторяет команду - должно работать
    again = await client.get("/join/jtok")
    assert again.status_code == 200

    # прошло больше льготного окна - ссылка закрыта
    async with factory() as session:
        raw = await settings_store._get_raw(session, settings_store.JOIN_KEY)
        import json

        data = json.loads(raw)
        data["jtok"]["first_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=settings_store._JOIN_GRACE_S + 60)
        ).isoformat()
        await settings_store._set_raw(
            session, settings_store.JOIN_KEY, json.dumps(data, ensure_ascii=False)
        )

    late = await client.get("/join/jtok")
    assert late.status_code == 404
    await engine.dispose()
