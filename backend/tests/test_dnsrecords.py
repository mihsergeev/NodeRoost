import asyncio
import json

import pytest
import yaml

from app import dnsrecords, settings_store
from app.api import settings as api_settings
from app.config import Settings, get_settings
from tests.conftest import ADMIN_PASSWORD

NODE = {"id": "7", "givenName": "acontrol", "ipAddresses": ["100.100.0.1"]}


def test_entries_follow_the_current_address_of_the_node():
    """Адрес не запоминается: нода после переподключения — другая запись у
    headscale и, вообще говоря, другой адрес."""
    stored = [{"name": "acontrol.example.com", "node_id": "7"}]
    assert dnsrecords.entries_for(stored, [NODE]) == [
        {"name": "acontrol.example.com", "type": "A", "value": "100.100.0.1"}
    ]
    moved = {**NODE, "ipAddresses": ["100.100.0.9"]}
    assert dnsrecords.entries_for(stored, [moved])[0]["value"] == "100.100.0.9"


def test_a_switched_off_name_is_not_handed_out():
    """Снятая галочка оставляет запись в списке, но нодам её не раздаёт: внутри
    сети имя снова ведёт туда же, куда снаружи."""
    stored = [
        {"name": "acontrol.example.com", "node_id": "7", "enabled": False},
        {"name": "nas.example.com", "ip": "192.168.1.10", "enabled": True},
    ]
    assert [e["name"] for e in dnsrecords.entries_for(stored, [NODE])] == [
        "nas.example.com"
    ]


def test_a_record_without_the_field_is_on():
    """Записи, сделанные до появления галочки, поля не знают — читаем как «вкл»."""
    stored = [{"name": "acontrol.example.com", "node_id": "7"}]
    assert len(dnsrecords.entries_for(stored, [NODE])) == 1


def test_a_name_without_its_node_is_not_handed_out():
    """Имя, ведущее на адрес удалённой ноды, хуже отсутствующего: адреса в меше
    переиспользуются, и однажды оно приведёт на чужую машину."""
    stored = [{"name": "gone.example.com", "node_id": "7"}]
    assert dnsrecords.entries_for(stored, []) == []


def test_manual_address_picks_the_record_type():
    stored = [
        {"name": "nas.example.com", "ip": "192.168.1.10"},
        {"name": "six.example.com", "ip": "fd7a:115c::5"},
        {"name": "junk.example.com", "ip": "не адрес"},
    ]
    out = dnsrecords.entries_for(stored, [])
    assert out == [
        {"name": "nas.example.com", "type": "A", "value": "192.168.1.10"},
        {"name": "six.example.com", "type": "AAAA", "value": "fd7a:115c::5"},
    ]


def test_write_file_is_atomic_and_silent_when_nothing_changed(tmp_path):
    path = tmp_path / "extra-records.json"
    entries = [{"name": "a.example.com", "type": "A", "value": "100.100.0.1"}]
    assert dnsrecords.write_file(str(path), entries) is True
    assert json.loads(path.read_text(encoding="utf-8")) == entries
    assert not (tmp_path / "extra-records.json.tmp").exists()  # временный файл убран
    # то же содержимое — файл не трогаем: каждая запись будит следилку headscale
    assert dnsrecords.write_file(str(path), entries) is False
    entries[0]["value"] = "100.100.0.2"
    assert dnsrecords.write_file(str(path), entries) is True
    assert dnsrecords.read_file(str(path)) == entries


def test_read_file_survives_garbage(tmp_path):
    path = tmp_path / "extra-records.json"
    path.write_text("{ это не json", encoding="utf-8")
    assert dnsrecords.read_file(str(path)) == []
    assert dnsrecords.read_file(str(tmp_path / "нет-такого.json")) == []


async def test_sync_does_not_litter_when_the_feature_is_unused(session, tmp_path):
    path = tmp_path / "extra-records.json"
    s = Settings(headscale_extra_records_path=str(path))
    assert await dnsrecords.sync(session, s, [NODE]) is False
    assert not path.exists()  # имён нет и файла не было — незачем его заводить

    await settings_store.set_dns_records(
        session, [{"name": "acontrol.example.com", "node_id": "7"}]
    )
    assert await dnsrecords.sync(session, s, [NODE]) is True
    assert dnsrecords.read_file(str(path))[0]["value"] == "100.100.0.1"
    # нода исчезла — файл чистится сам, без похода в UI
    assert await dnsrecords.sync(session, s, []) is True
    assert dnsrecords.read_file(str(path)) == []


async def test_a_deleted_node_takes_its_name_with_it(session):
    await settings_store.set_dns_records(
        session,
        [
            {"name": "gone.example.com", "node_id": "7"},
            {"name": "nas.example.com", "ip": "192.168.1.10"},
        ],
    )
    await settings_store.forget_node_refs(session, "7")
    left = await settings_store.get_dns_records(session)
    assert [r["name"] for r in left] == ["nas.example.com"]  # ручной адрес не трогаем


async def test_a_reconnected_node_keeps_its_name(session):
    """Переподключение = новая запись у headscale. Имя должно переехать на неё,
    иначе оно молча перестанет раздаваться."""
    await settings_store.set_dns_records(
        session, [{"name": "acontrol.example.com", "node_id": "7"}]
    )
    await settings_store._repoint_node_id(session, "7", "12")
    assert (await settings_store.get_dns_records(session))[0]["node_id"] == "12"


# --- ручки ------------------------------------------------------------------


class _HS:
    """headscale с одной нодой — ровно то, что нужно ручке имён."""

    async def get_nodes(self):
        return [NODE]


@pytest.fixture
def hs_env(tmp_path, monkeypatch, stepped_up):
    """Конфиг headscale и путь к файлу имён — во временном каталоге."""
    cfg_dir = tmp_path / "headscale" / "config"
    cfg_dir.mkdir(parents=True)
    cfg = cfg_dir / "config.yaml"
    cfg.write_text(
        "server_url: https://hs.example.com\n"
        "# важный комментарий\n"
        "dns:\n"
        "  magic_dns: true\n"
        "  base_domain: mesh.internal\n",
        encoding="utf-8",
    )
    records = cfg_dir / "extra-records.json"
    monkeypatch.setenv("NODEROOST_HEADSCALE_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("NODEROOST_HEADSCALE_EXTRA_RECORDS_PATH", str(records))
    monkeypatch.setenv(
        "NODEROOST_HEADSCALE_EXTRA_RECORDS_PATH_IN_HS", "/etc/headscale/extra-records.json"
    )
    get_settings.cache_clear()
    monkeypatch.setattr(api_settings, "get_client", lambda _s: _HS())
    monkeypatch.setattr(api_settings, "require_hs", lambda _s: None)
    yield cfg, records
    get_settings.cache_clear()


async def _login(client):
    r = await client.post(
        "/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
    )
    return r.json()["access_token"]


async def _put(client, token, records):
    return await client.put(
        "/api/hs-info/dns-records",
        json={"records": records},
        headers={"Authorization": f"Bearer {token}"},
    )


async def test_dns_records_require_auth(client):
    assert (await client.get("/api/hs-info/dns-records")).status_code == 401


@pytest.fixture
def isolated_client_database(tmp_path, monkeypatch):
    monkeypatch.setenv("NODEROOST_DB_URL", f"sqlite+aiosqlite:///{(tmp_path / 'panel.db').as_posix()}")


async def test_collector_keeps_dns_for_a_node_added_after_its_sample(
    isolated_client_database, client, hs_env, monkeypatch,
):
    from app import collector

    _, records = hs_env
    sampled = asyncio.Event()
    resume = asyncio.Event()

    class Control:
        def __init__(self):
            self.nodes = [NODE]

        async def get_nodes(self):
            return self.nodes.copy()

    async def pause_after_sampling(*_):
        sampled.set()
        await resume.wait()

    async def unchanged(*_):
        return False

    control = Control()
    monkeypatch.setattr(api_settings, "get_client", lambda _: control)
    monkeypatch.setattr(collector, "get_client", lambda _: control)
    monkeypatch.setattr(collector.alerts, "reconcile_nodes", pause_after_sampling)
    monkeypatch.setattr(collector.policy_apply, "reconcile_policy", unchanged)
    monkeypatch.setattr(collector, "_auto_approve_requested", unchanged)
    token = await _login(client)
    factory = client._transport.app.state.session_factory
    settings = get_settings().model_copy(update={"headscale_api_key": "test-key", "preauth_retention_days": 0})
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(collector.collect_once(factory, settings))
        try:
            await asyncio.wait_for(sampled.wait(), timeout=5)
            control.nodes.append({"id": "8", "givenName": "new", "ipAddresses": ["100.100.0.8"]})
            result = await _put(client, token, [{"name": "new-service.mesh", "node_id": "8"}])
            assert result.status_code == 200, result.text
        finally:
            resume.set()
    assert dnsrecords.read_file(str(records)) == [
        {"name": "new-service.mesh", "type": "A", "value": "100.100.0.8"}
    ]


async def test_first_save_wires_the_config_once(client, hs_env):
    cfg, records = hs_env
    token = await _login(client)
    r = await _put(client, token, [{"name": "acontrol.example.com", "node_id": "7"}])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["records"][0]["addresses"] == ["100.100.0.1"]
    assert body["records"][0]["node_name"] == "acontrol"
    assert body["active"] is True and body["restart_pending"] is True

    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert data["dns"]["extra_records_path"] == "/etc/headscale/extra-records.json"
    assert data["dns"]["magic_dns"] is True  # прочее на месте
    assert "# важный комментарий" in cfg.read_text(encoding="utf-8")
    assert dnsrecords.read_file(str(records))[0]["value"] == "100.100.0.1"

    # Правка САМИХ ИМЁН идёт без перезапуска: headscale перечитывает файл сам.
    # Перезапуск нужен только под новый маршрут, поэтому здесь меняется адрес уже
    # маршрутизированного имени, а не заводится новое.
    flag = cfg.parent.parent / ".restart-request"
    flag.unlink()
    r = await _put(client, token, [{"name": "acontrol.example.com", "ip": "192.168.1.10"}])
    assert r.status_code == 200, r.text
    assert not flag.exists()
    assert dnsrecords.read_file(str(records)) == [
        {"name": "acontrol.example.com", "type": "A", "value": "192.168.1.10"}
    ]


def test_the_path_lands_inside_its_own_block(tmp_path):
    """Ключ должен стоять в блоке dns, а не под чужим заголовком.

    ruamel дописывает новый ключ в КОНЕЦ блока — то есть после комментария,
    который относится уже к следующей секции. YAML при этом валиден, но человек
    читает строку как часть чужой секции и уносит её вместе с ней.
    """
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "dns:\n"
        "  magic_dns: true\n"
        "\n"
        "# Unix-сокет для локального CLI внутри контейнера.\n"
        "unix_socket: /var/run/headscale/headscale.sock\n",
        encoding="utf-8",
    )
    api_settings._write_extra_records_path(str(cfg), "/etc/headscale/extra-records.json")
    text = cfg.read_text(encoding="utf-8")
    assert text.index("extra_records_path") < text.index("# Unix-сокет")
    data = yaml.safe_load(text)
    assert data["dns"]["extra_records_path"] == "/etc/headscale/extra-records.json"
    assert data["unix_socket"] == "/var/run/headscale/headscale.sock"


async def test_the_file_exists_before_the_config_points_at_it(client, hs_env, monkeypatch):
    """С extra_records_path на несуществующий файл headscale НЕ СТАРТУЕТ —
    поэтому файл пишется первым, а конфиг вторым."""
    cfg, records = hs_env
    seen: list[bool] = []
    real = api_settings._write_extra_records_path
    monkeypatch.setattr(
        api_settings,
        "_write_extra_records_path",
        lambda c, p, routes: (seen.append(records.exists()), real(c, p, routes))[1],
    )
    token = await _login(client)
    assert (
        await _put(client, token, [{"name": "acontrol.example.com", "node_id": "7"}])
    ).status_code == 200
    assert seen == [True]


async def test_the_control_server_name_is_refused(client, hs_env):
    """Имя control-сервера, уведённое в меш, отрезает ноды от него навсегда: об
    отмене они узнали бы от него же."""
    token = await _login(client)
    r = await _put(client, token, [{"name": "hs.example.com", "node_id": "7"}])
    assert r.status_code == 400
    assert "control-сервер" in r.json()["detail"]


@pytest.mark.parametrize(
    ("control", "record"),
    [("https://hs.example.com.", "example.com"), ("https://hs.lab", "other.lab")],
)
async def test_a_split_zone_cannot_cover_the_control_host(client, hs_env, control, record):
    cfg, records = hs_env
    original = cfg.read_text(encoding="utf-8").replace("https://hs.example.com", control)
    cfg.write_text(original, encoding="utf-8")
    token = await _login(client)
    r = await _put(client, token, [{"name": record, "node_id": "7"}])
    assert r.status_code == 400
    assert "control-сервера" in r.json()["detail"]
    assert cfg.read_text(encoding="utf-8") == original
    assert not records.exists()
    assert not (cfg.parent.parent / ".restart-request").exists()


async def test_dns_settings_reject_a_split_route_covering_control_host(client, hs_env):
    cfg, _ = hs_env
    original = cfg.read_text(encoding="utf-8") + "  nameservers:\n    split:\n      example.com: []\n"
    cfg.write_text(original, encoding="utf-8")
    token = await _login(client)
    r = await client.put(
        "/api/hs-info/dns",
        json={"magic_dns": True, "base_domain": "mesh.internal", "nameservers": []},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 400
    assert cfg.read_text(encoding="utf-8") == original
    assert not (cfg.parent.parent / ".restart-request").exists()


async def test_a_magicdns_name_is_refused(client, hs_env):
    token = await _login(client)
    r = await _put(client, token, [{"name": "acontrol.mesh.internal", "node_id": "7"}])
    assert r.status_code == 400
    assert "MagicDNS" in r.json()["detail"]


async def test_a_node_that_took_the_name_later_does_not_block_other_edits(
    client, hs_env, monkeypatch
):
    """Нода вошла в сеть с именем уже сохраненной записи: правка остальных имен
    получала 400, пока эту запись не уберут."""
    token = await _login(client)
    other = {"name": "other.example.com", "node_id": "7"}
    clash = {"name": "nas.mesh.internal", "ip": "192.168.1.10"}
    assert (await _put(client, token, [clash])).status_code == 200

    async def nodes(_self):
        return [NODE, {"id": "8", "givenName": "nas", "ipAddresses": ["100.100.0.2"]}]

    monkeypatch.setattr(_HS, "get_nodes", nodes)
    r = await _put(client, token, [clash, other])
    assert r.status_code == 200, r.text
    notes = {x["name"]: x["note"] for x in r.json()["records"]}
    assert "так же называется" in notes["nas.mesh.internal"] and not notes["other.example.com"]
    assert (await _put(client, token, [])).status_code == 200
    assert (await _put(client, token, [clash])).status_code == 400  # новую такую не завести


async def test_base_domain_change_does_not_give_a_name_two_answers(client, hs_env, monkeypatch):
    from app.hs_client import HeadscaleError

    down = False

    class Hs:
        async def get_nodes(self):
            if down:
                raise HeadscaleError("down")
            return [NODE]

    monkeypatch.setattr(api_settings, "get_client", lambda _s: Hs())
    token = await _login(client)
    assert (await _put(client, token, [
        {"name": "acontrol.example.test", "ip": "192.168.1.10"}])).status_code == 200
    body = {"magic_dns": True, "base_domain": "example.test", "nameservers": []}
    h = {"Authorization": f"Bearer {token}"}
    r = await client.put("/api/hs-info/dns", json=body, headers=h)
    assert r.status_code == 409 and "acontrol.example.test" in r.json()["detail"], r.text
    down = True  # список нод не получен: молча пропускать проверку нельзя
    r = await client.put("/api/hs-info/dns", json={**body, "base_domain": "mesh.test"}, headers=h)
    assert r.status_code >= 500, r.text
    down = False
    r = await client.put("/api/hs-info/dns", json={**body, "base_domain": "mesh.test"}, headers=h)
    assert r.status_code == 200, r.text


async def test_an_unknown_node_is_refused(client, hs_env):
    token = await _login(client)
    r = await _put(client, token, [{"name": "x.example.com", "node_id": "999"}])
    assert r.status_code == 400


async def test_duplicate_names_are_refused(client, hs_env):
    token = await _login(client)
    r = await _put(
        client,
        token,
        [
            {"name": "dup.example.com", "node_id": "7"},
            {"name": "DUP.example.com", "ip": "10.0.0.1"},
        ],
    )
    assert r.status_code == 422  # какая из двух победит — не угадать, отказ


async def test_a_name_needs_exactly_one_target(client, hs_env):
    token = await _login(client)
    both = await _put(
        client, token, [{"name": "x.example.com", "node_id": "7", "ip": "10.0.0.1"}]
    )
    none = await _put(client, token, [{"name": "x.example.com"}])
    assert both.status_code == 422 and none.status_code == 422


async def test_a_bad_name_is_refused(client, hs_env):
    token = await _login(client)
    r = await _put(client, token, [{"name": "не имя", "node_id": "7"}])
    assert r.status_code == 422


async def test_switching_a_name_off_keeps_it_but_stops_handing_it_out(client, hs_env):
    cfg, records = hs_env
    token = await _login(client)
    await _put(client, token, [{"name": "acontrol.example.com", "node_id": "7"}])
    flag = cfg.parent.parent / ".restart-request"
    flag.unlink()

    r = await _put(
        client,
        token,
        [{"name": "acontrol.example.com", "node_id": "7", "enabled": False}],
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["records"][0]["enabled"] is False  # запись на месте
    assert dnsrecords.read_file(str(records)) == []  # но нодам не раздаётся
    assert flag.exists()  # убрать маршрут, чтобы вернуть публичный ответ

    back = await _put(client, token, [{"name": "acontrol.example.com", "node_id": "7"}])
    assert back.json()["records"][0]["enabled"] is True
    assert dnsrecords.read_file(str(records))[0]["value"] == "100.100.0.1"


async def test_clearing_public_records_keeps_the_records_file_configured(client, hs_env):
    """Убираем публичный маршрут, сохраняя путь к пустому файлу записей."""
    cfg, records = hs_env
    token = await _login(client)
    await _put(client, token, [{"name": "acontrol.example.com", "node_id": "7"}])
    flag = cfg.parent.parent / ".restart-request"
    flag.unlink()
    r = await _put(client, token, [])
    assert r.status_code == 200
    assert dnsrecords.read_file(str(records)) == []
    assert flag.exists()
    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert "split" not in data["dns"]["nameservers"]
    assert data["dns"]["extra_records_path"] == "/etc/headscale/extra-records.json"


def test_split_routes_fit_the_kind_of_domain():
    """Выдуманный домен можно забрать целиком - в интернете его нет. А настоящий
    домен живёт своей жизнью, и маршрут на него отнял бы у ноды весь его резолв:
    соседние публичные имена перестали бы открываться (проверено на живой сети)."""
    recs = [
        {"name": "nas.mesh", "enabled": True},
        {"name": "db.mesh", "enabled": True},
        {"name": "panel.example.com", "enabled": True},
        {"name": "srv.noderoost.internal", "enabled": True},  # базовый домен
        {"name": "off.lan", "enabled": False},                 # выключено
    ]
    assert dnsrecords.routes_for_split(recs, "noderoost.internal") == {
        "mesh": [],
        "panel.example.com": [],
    }
    assert dnsrecords.routes_for_split(
        recs, "noderoost.internal", ["192.0.2.53", "100.100.100.100", "fd7a:115c:a1e0::53"]
    ) == {"mesh": [], "panel.example.com": ["192.0.2.53"]}
    assert dnsrecords.routes_for_split([], "noderoost.internal") == {}


async def test_dns_records_repair_legacy_split_without_changing_manual_routes(client, hs_env):
    import yaml

    cfg, _ = hs_env
    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    data["dns"]["nameservers"] = {
        "global": ["192.0.2.53"],
        "split": {
            "panel.example.com": ["100.100.100.100"],
            "mesh": ["100.100.100.100"],
            "old.example.com": ["100.100.100.100"],
            "private.test": ["192.0.2.54"],
        },
    }
    cfg.write_text(yaml.safe_dump(data), encoding="utf-8")
    flag = cfg.parent.parent / ".restart-request"
    token = await _login(client)
    headers = {"Authorization": f"Bearer {token}"}
    info = await client.get("/api/hs-info", headers=headers)
    assert info.json()["dns"]["split_repair_required"] is True
    payload = [
        {"name": "panel.example.com", "node_id": "7"},
        {"name": "nas.mesh", "node_id": "7"},
    ]

    r = await _put(client, token, payload)
    assert r.status_code == 200
    expected = {"panel.example.com": ["192.0.2.53"], "mesh": [], "private.test": ["192.0.2.54"]}
    assert yaml.safe_load(cfg.read_text(encoding="utf-8"))["dns"]["nameservers"]["split"] == expected
    info = await client.get("/api/hs-info", headers=headers)
    assert info.json()["dns"]["split_repair_required"] is False
    assert flag.exists()
    flag.unlink()

    r = await _put(client, token, payload)
    assert r.status_code == 200
    assert not flag.exists()

    payload[0]["enabled"] = False
    r = await _put(client, token, payload)
    assert r.status_code == 200
    assert flag.exists()
    del expected["panel.example.com"]
    assert yaml.safe_load(cfg.read_text(encoding="utf-8"))["dns"]["nameservers"]["split"] == expected


async def test_dns_settings_refresh_public_split_upstreams_without_enabling_override(client, hs_env):
    import yaml

    cfg, _ = hs_env
    token = await _login(client)
    response = await _put(client, token, [{"name": "panel.example.com", "node_id": "7"}])
    assert response.status_code == 200
    initial = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert initial["dns"]["nameservers"]["split"] == {"panel.example.com": []}

    response = await client.put(
        "/api/hs-info/dns",
        json={"magic_dns": True, "base_domain": "mesh.example.test", "nameservers": ["192.0.2.53"]},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    dns = yaml.safe_load(cfg.read_text(encoding="utf-8"))["dns"]
    assert dns["override_local_dns"] is False
    assert dns["nameservers"]["split"] == {"panel.example.com": ["192.0.2.53"]}


async def test_new_name_is_routed_to_the_mesh(client, hs_env):
    """Имя без маршрута резолвится только там, где меш забрал весь DNS, - а он его
    забирать не должен. Поэтому новый маршрут правит config.yaml и просит
    перезапуск; второе имя в том же выдуманном домене - уже нет."""
    cfg, _ = hs_env
    token = await _login(client)
    flag = cfg.parent.parent / ".restart-request"

    r = await _put(client, token, [{"name": "nas.mesh", "node_id": "7"}])
    assert r.status_code == 200
    import yaml

    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert data["dns"]["nameservers"]["split"] == {"mesh": []}
    assert flag.exists()  # без перезапуска headscale маршрут не подхватит

    flag.unlink()
    r = await _put(
        client,
        token,
        [{"name": "nas.mesh", "node_id": "7"}, {"name": "db.mesh", "node_id": "7"}],
    )
    assert r.status_code == 200
    assert not flag.exists()  # домен уже маршрутизирован целиком


async def test_name_that_went_away_does_not_cost_a_restart(client, hs_env):
    """Маршрут на исчезнувшее имя безвреден (меш ответит NXDOMAIN), а перезапуск
    останавливает регистрацию нод. Чистится он при следующей правке настроек DNS."""
    cfg, _ = hs_env
    token = await _login(client)
    await _put(client, token, [{"name": "nas.mesh", "node_id": "7"}])
    flag = cfg.parent.parent / ".restart-request"
    flag.unlink()

    r = await _put(client, token, [])
    assert r.status_code == 200
    assert not flag.exists()
    import yaml

    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert "mesh" in data["dns"]["nameservers"]["split"]
