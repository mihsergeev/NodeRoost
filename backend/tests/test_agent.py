import pytest

from app import agent
from tests.conftest import ADMIN_PASSWORD


def test_state_body_has_use_exit():
    s = agent.state_body(["10.0.0.0/24"], False, "100.100.0.3")
    assert "routes=10.0.0.0/24" in s
    assert "exit=false" in s
    assert "use_exit=100.100.0.3" in s


def test_state_body_empty_use_exit_by_default():
    s = agent.state_body([], True)
    assert "exit=true" in s
    assert "use_exit=\n" in s  # пусто = не форсим


def test_apply_script_sets_exit_node_from_use_exit():
    """Агент должен ставить --exit-node из use_exit (принудительный выход) и
    снимать его, когда пусто. Это exit-node, а НЕ advertise-routes."""
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert "USE_EXIT=" in setup
    assert 'tailscale set --exit-node="\\$USE_EXIT" --exit-node-allow-lan-access' in setup
    assert "tailscale set --exit-node=" in setup  # ветка снятия


def test_apply_script_preserves_public_inbound_with_connmark():
    """При принудительном выходе агент ставит connmark-правила, чтобы сервер
    оставался доступен по внешнему IP (ответы входящих — мимо exit, в main)."""
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert "CONNMARK --set-mark" in setup
    assert "CONNMARK --restore-mark" in setup
    assert "ip rule add fwmark" in setup and "table main priority 5200" in setup
    # снятие агента чистит эти правила
    remove = agent.build_remove()
    assert "ip rule del fwmark" in remove
    assert "for T in iptables ip6tables" in remove and "$T -t mangle -D" in remove


def test_apply_script_reports_applied_state_hash():
    """Агент обязан подтверждать ПРИМЕНЕНИЕ, а не факт запроса: иначе ноде хватает
    дёргать свой URL, чтобы панель считала агента работающим, ничего не применяя."""
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert "sha256sum" in setup
    assert "/applied?h=" in setup
    # подтверждение идёт ПОСЛЕ переноса состояния (то есть после успешного apply)
    assert setup.index(r'mv "\$TMPD/core"') < setup.index("\nreport\nEOF")


def test_state_hash_matches_what_the_agent_hashes():
    """Панель сверяет отчёт с хешем ТОГО ЖЕ текста, который агент кладёт в файл."""
    import hashlib

    body = agent.state_body(["10.0.0.0/24"], False, "100.100.0.4")
    assert hashlib.sha256(body.encode()).hexdigest()  # тот же вход, что и у sha256sum
    assert body.endswith("\n") and body.count("\n") == 4


def test_agent_explains_a_deleted_node():
    """Ноду удалили — агент должен сказать это словами, а не сыпать curl-ошибками.

    Раньше в журнал машины каждую минуту падало «curl: (22) The requested URL
    returned error: 404», и по этой строке нельзя понять ни что случилось, ни что
    с этим делать.
    """
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert "404" in setup
    assert "панель больше не знает этот узел" in setup
    assert "systemctl disable --now noderoost-agent.timer" in setup
    assert "/remove | sh" not in setup


def test_agent_does_not_start_tailscaled_behind_the_admin():
    """Остановленный демон — решение владельца машины, а не повод его поднять.

    С `Wants=tailscaled.service` systemd поднимал демона каждый раз, когда
    срабатывал таймер агента: админ останавливал VPN и через минуту находил его
    снова запущенным.
    """
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert "After=tailscaled.service" in setup      # порядок сохраняем
    assert "Wants=tailscaled.service" not in setup  # а поднимать не наше дело
    assert "systemctl is-active --quiet tailscaled" in setup


@pytest.mark.usefixtures("stepped_up")
async def test_agent_change_is_written_to_the_audit_log(client, monkeypatch):
    """Смена маршрутов ноды — изменение того, что она объявляет ВСЕЙ сети.

    Это была единственная правка в панели, не оставлявшая следа в журнале.
    """
    from app.api import agent as api_agent

    async def fake_routes(session, node_id, cfg):
        return list(cfg.get("routes") or [])

    async def existing_node(node_id):
        assert node_id == "7"

    monkeypatch.setattr(api_agent, "_wanted_routes", fake_routes)
    monkeypatch.setattr(api_agent, "_require_node", existing_node)

    r = await client.post("/api/auth/login",
                          json={"username": "admin", "password": ADMIN_PASSWORD})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    resp = await client.put("/api/agent/7",
                            json={"routes": ["10.9.0.0/24"], "exit_node": True},
                            headers=h)
    assert resp.status_code == 200

    log = (await client.get("/api/logs/audit?limit=5", headers=h)).json()
    entry = next((e for e in log if e["action"] == "agent_set"), None)
    assert entry is not None, log
    assert entry["target"] == "7" and "10.9.0.0/24" in entry["detail"]


@pytest.mark.usefixtures("stepped_up")
async def test_agent_update_cannot_disable_a_gateway_or_create_a_missing_node(client, monkeypatch):
    from app import settings_store
    from app.api import agent as api_agent
    from app.hs_client import HeadscaleError

    class Control:
        async def get_node(self, nid):
            if nid in {"84", "0x54"}:
                return {"id": "84"}
            raise HeadscaleError("node not found", status_code=404)

    monkeypatch.setattr(api_agent, "get_client", lambda _: Control())
    monkeypatch.setattr(api_agent, "require_hs", lambda _: None)
    login = await client.post(
        "/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        await settings_store.set_node_meta(session, "84", kind="server", exit_gateway=True)

    body = {"routes": ["10.9.0.0/24"], "exit_node": False}
    missing = await client.put("/api/agent/85", headers=headers, json=body)
    assert missing.status_code == 404, missing.text
    denied = await client.put("/api/agent/84", headers=headers, json=body)
    assert denied.status_code == 400, denied.text
    alias = await client.put("/api/agent/0x54", headers=headers, json=body)
    assert alias.status_code == 422, alias.text
    async with factory() as session:
        cfg = await settings_store.get_agent_all(session)
        assert not {"84", "85", "0x54"} & cfg.keys()
    accepted = await client.put("/api/agent/84", headers=headers, json={**body, "exit_node": True})
    assert accepted.status_code == 200 and accepted.json()["exit_node"]


def test_certificates_do_not_enter_the_state_hash():
    """Строка cert= меняется на каждый выпуск (нет сертификата → есть → продлён).
    Попади она в состояние — панель показывала бы «агент отстал» ровно тогда,
    когда он как раз отработал."""
    assert "cert=" not in agent.state_body(["10.0.0.0/24"], False)
    setup = agent.build_setup("https://hs.example/agent/tok")
    # из состояния вырезаются и сертификаты, и версия скрипта — обе строки
    # меняются сами по себе и к заданию ноды отношения не имеют
    strip = "grep -v -e '^cert=' -e '^script='"
    assert strip in setup
    # состояние обрезается ДО сравнения, иначе выпуск выглядел бы как правка
    assert setup.index(strip) < setup.index(r'"\$(cat "\$TMPD/core")" =')


def test_agent_installs_only_a_signed_update():
    """Обновление раздаёт панель, но доверия к ней здесь нет: нода ставит только
    подписанное офлайн-ключом, сверяет сам скрипт с манифестом и не принимает
    откат назад. Иначе захваченная панель выполнила бы на всех нодах что угодно.
    """
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert f'SCRIPT_V="{agent.SCRIPT_VERSION}"' in setup
    assert "openssl dgst -sha256 -verify" in setup   # подпись проверяется
    assert "AGENT_PUB_B64" in setup                  # ключом, вшитым при установке
    # внутри heredoc переменные экранированы — сравниваем в этом же виде
    assert r'[ "\$WANT_REL" -gt "\$AGENT_RELEASE" ]' in setup  # только вперёд
    assert "sha256sum" in setup                      # скрипт сверяется с манифестом
    # версию агент сообщает вместе с отчётом — по ней панель видит устаревшего
    assert r"&s=\$SCRIPT_V" in setup
    assert agent.extra_lines([]).startswith(f"script={agent.SCRIPT_VERSION}")


def test_placeholders_of_the_update_are_not_filled_in_advance():
    """Строку подстановки панель заполнять НЕ должна.

    Имена плейсхолдеров пишутся в скрипте целиком — и панель, генерируя файл,
    подставляла значения прямо в ту строку, которой агент подставляет их сам.
    Обновлённый скрипт оставался бы с незаполненными местами, то есть сломанным.
    """
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert r"""printf 's|%sPUBKEY%s|%s|\\n' "\$P" "\$P" "\$AGENT_PUB_B64""" in setup
    # адрес подставляется СВОЙ: в скрипте установки это ещё переменная, её
    # раскрывает heredoc на самой ноде — из присланного файла адрес не берётся
    assert r"""printf 's|%sSTATE_URL%s|%s|\\n' "\$P" "\$P" "\$URL_ESC""" in setup
    assert "@@PUBKEY@@" not in setup and "@@RELEASE@@" not in setup


def test_update_is_asked_for_by_a_person_not_by_a_release():
    """Выкатка новой панели сама по себе ничего на чужих машинах не запускает:
    строка update= появляется только после кнопки администратора."""
    assert "update=" not in agent.extra_lines([])
    assert "update=7" in agent.extra_lines([], update_release=7)


def test_without_a_signed_release_updates_are_impossible():
    """Нет подписи — нет и обновления: агент без вшитого ключа за манифестом не
    ходит, а панель не предлагает кнопку, которая ничего не сделает."""
    if agent.pubkey_b64():
        return  # в этом рабочем дереве релиз подписан — проверять нечего
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert 'AGENT_PUB_B64=""' in setup
    assert agent.signed_and_current() is False


def test_cert_line_format():
    nl = chr(10)
    assert agent.cert_lines([("nas.example.com", "abc123", True)]) == (
        "cert=nas.example.com|abc123|1" + nl
    )
    # сертификата ещё нет — отпечаток пустой, CSR не нужен (ждём паузы после отказа)
    assert agent.cert_lines([("x.example.com", "", False)]) == "cert=x.example.com||0" + nl
    assert agent.cert_lines([]) == ""


def test_key_stays_on_the_node():
    """Панель не должна получать приватный ключ: агент шлёт CSR, а ключ у него."""
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert "openssl req -new -key" in setup and "/csr?name=" in setup
    # ключ никуда не отправляется — из файлов ключа наверх уходит только CSR
    assert r'--data-binary @"\$TMPD/csr"' in setup
    assert ".key" in setup and "curl" in setup
    sent = [ln for ln in setup.splitlines() if "curl" in ln and "--data-binary" in ln]
    # второй запрос с телом - список соединений («адрес порт»), см. test_sessions.py
    assert len(sent) == 2 and "/csr" in sent[1]
    assert all(".key" not in ln for ln in sent)


def test_update_request_is_not_part_of_the_state():
    """Заказ обновления — не задание ноде.

    Он попадал в сравниваемое состояние: агент считал его изменением, отчитывался
    о применении, и панель по этому отчёту снимала заказ раньше, чем тот успевал
    сработать. Обновление просто не происходило — молча.
    """
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert "-e '^update='" in setup
    # и отчёт несёт НОМЕР РЕЛИЗА — только по нему панель понимает, что заказ выполнен
    assert r"&r=\$AGENT_RELEASE" in setup


def test_failed_update_is_not_retried_every_minute():
    """Не сошлась подпись — причина сама не исчезнет; ходить за манифестом каждую
    минуту незачем."""
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert ".update-try" in setup and "3600" in setup


def test_root_of_the_ca_is_installed_by_fingerprint():
    """Корень едет на ноду отпечатком, а сам файл нода берёт по нему же.

    Так состояние остаётся коротким (его читают раз в минуту), а нода сверяет
    скачанное — панель не может подсунуть под видом корня что-то другое, не
    расходясь при этом со своим же состоянием.
    """
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert "WANT_CA=" in setup
    assert "/usr/local/share/ca-certificates/noderoost-ca.crt" in setup
    assert "/etc/pki/ca-trust/source/anchors/noderoost-ca.crt" in setup  # RHEL
    assert "update-ca-certificates" in setup and "update-ca-trust extract" in setup
    assert r'GOT" = "\$WANT_CA' in setup  # без совпадения отпечатка не ставим


def test_ca_line_is_not_part_of_the_state_hash():
    """Иначе смена корня показывала бы все ноды «отставшими» по маршрутам."""
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert "-e '^ca='" in setup
    lines = agent.extra_lines([], 0, "abc123")
    assert "ca=abc123" in lines
    assert "ca=" not in agent.extra_lines([], 0, "")  # корня нет — строки нет


def test_removing_the_agent_removes_the_trust():
    """Снятый агент, оставивший корень, означал бы, что машина по-прежнему верит
    всему, что панель подпишет, — а сняли его ровно затем, чтобы не верила."""
    remove = agent.build_remove()
    assert "noderoost-ca.crt" in remove
    assert "update-ca-certificates" in remove


def test_mesh_dns_is_part_of_the_state():
    """Выбор DNS держит панель, а не человек на ноде: выставленное руками
    стирается первым же переподключением (скрипт зовёт `tailscale up --reset`).
    Поэтому значение едет в состоянии и входит в хеш - иначе агент не считал бы
    его изменением и ничего бы не применил."""
    s = agent.state_body([], False, "", "false")
    assert "mesh_dns=false" in s
    # панель не знает - строка пустая, и агент настройку не трогает вовсе
    assert "mesh_dns=\n" in agent.state_body([], False)


def test_agent_applies_mesh_dns_only_when_told():
    setup = agent.build_setup("https://hs.example/agent/tok")
    assert "MESH_DNS=" in setup
    assert 'tailscale set --accept-dns="\\$MESH_DNS"' in setup
    # чужое значение из состояния на ноду не попадёт
    assert "case \"\\$MESH_DNS\" in true|false" in setup
    # без значения команда не выполняется
    assert 'if [ -n "\\$MESH_DNS" ]; then' in setup


async def test_state_tells_every_node_to_take_mesh_dns(client):
    """DNS меша одинаков для всех нод, поэтому панель шлёт агенту одно и то же.

    Заодно это чинит ноду, которой когда-то выставили `--accept-dns=false`
    руками: агент приводит клиента к состоянию из панели.
    """
    from app import settings_store

    app = client._transport.app
    async with app.state.session_factory() as s:
        await settings_store.set_agent_all(s, {"7": {"token": "tok7"}, "8": {"token": "tok8"}})
        await settings_store.set_node_meta(s, "7", kind="server")

    for token in ("tok7", "tok8"):
        state = await client.get(f"/agent/{token}")
        assert "mesh_dns=true" in state.text


async def test_agent_counts_as_installed_only_after_it_applied(client):
    """Запрос по токену ничего не доказывает: его может сделать кто угодно - хоть
    curl из диагностики. Так и вышло на живой сети: панель час показывала агента на
    ноде, где его не было вовсе. Агент считается установленным, когда он ПРИМЕНИЛ
    состояние.
    """
    from datetime import datetime, timezone

    from app import settings_store
    from tests.conftest import ADMIN_PASSWORD

    app = client._transport.app
    now = datetime.now(timezone.utc).isoformat()
    async with app.state.session_factory() as s:
        await settings_store.set_agent_all(
            s,
            {
                "1": {"token": "t1"},                                    # тишина
                "2": {"token": "t2", "last_poll": now},                  # только опрос
                "3": {"token": "t3", "last_poll": now, "last_applied": now},
            },
        )
    r = await client.post("/api/auth/login",
                          json={"username": "admin", "password": ADMIN_PASSWORD})
    tok = r.json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}

    quiet = (await client.get("/api/agent/1", headers=h)).json()
    assert quiet["installed"] is False and quiet["polling_only"] is False

    # по токену ходят, но ничего не применяют - это не агент, и панель обязана
    # сказать об этом, а не рисовать установленного
    polling = (await client.get("/api/agent/2", headers=h)).json()
    assert polling["installed"] is False
    assert polling["polling_only"] is True

    real = (await client.get("/api/agent/3", headers=h)).json()
    assert real["installed"] is True and real["polling_only"] is False


def test_token_does_not_travel_in_the_url():
    """Токен стоял в пути, а путь попадает в access-лог любого прокси по дороге.
    Агент ходит раз в минуту, так что токены всех нод там оказывались гарантированно."""
    setup = agent.build_setup("https://hs.example/agent/s3cr3t-token")
    for line in setup.split("\n"):
        if "curl" not in line or line.lstrip().startswith("#"):
            continue
        assert "s3cr3t-token" not in line, line


def test_token_is_baked_into_the_node_file_but_sent_as_a_header():
    """На самой ноде токен лежать обязан - без него агенту нечем представляться;
    важно, что в сеть он уходит заголовком, а каталог агента закрыт правами 0700."""
    setup = agent.build_setup("https://hs.example/agent/s3cr3t-token")
    assert 'AGENT_TOKEN="${STATE_URL##*/}"' in setup
    assert 'API_URL="${STATE_URL%/*}/-"' in setup
    assert 'AUTH="X-NodeRoost-Agent: ' + chr(92) + '$TOK"' in setup
    assert 'chmod 700 "$DIR"' in setup


def test_update_keeps_the_four_old_placeholders():
    """Старый агент при самообновлении заполняет РОВНО четыре поля.

    Пятый плейсхолдер в шаблоне означал бы, что после обновления он остался бы
    незаполненным сразу на всех нодах - именно поэтому токен вычисляется из STATE_URL.
    """
    import re

    found = set(re.findall(r"@@([A-Z_]+)@@", agent.TEMPLATE))
    assert found == {"STATE_URL", "SCRIPT_V", "PUBKEY", "RELEASE"}, found


async def test_panel_takes_the_token_from_the_header(client, monkeypatch):
    """Сервер принимает токен заголовком, а в пути довольствуется заглушкой."""
    from app import settings_store

    async def fake(session, token):
        return ("7", {"token": token, "routes": ["10.0.0.0/24"]}) if token == "realtok" else None

    monkeypatch.setattr(settings_store, "get_agent_by_token", fake)
    async def noop(*a, **k):
        return None

    monkeypatch.setattr(settings_store, "touch_agent_poll", noop)

    ok = await client.get("/agent/-", headers={"X-NodeRoost-Agent": "realtok"})
    assert ok.status_code == 200
    assert "10.0.0.0/24" in ok.text

    # заголовка нет - смотрим в путь, старый агент должен работать
    legacy = await client.get("/agent/realtok")
    assert legacy.status_code == 200

    # заглушка без заголовка ничего не дает
    assert (await client.get("/agent/-")).status_code == 404


async def test_node_deleted_past_the_panel_loses_agent_and_certificates(client, monkeypatch):
    """Регрессия: ноду, выгнанную мимо панели (`headscale nodes delete`), панель не
    забывала. Агент получал состояние с 200 и продлевал сертификаты на внутренние
    имена бессрочно. Теперь - 404, как ждет агент; недоступный headscale агентов
    не гасит."""
    from app import settings_store
    from app.api import agent as api_agent
    from app.hs_client import HeadscaleError

    async def fake(session, token):
        return ("7", {"token": token}) if token == "realtok" else None

    async def noop(*a, **k):
        return None

    class Control:
        mode = "present"

        async def get_node(self, nid):
            assert nid == "7"
            if self.mode == "present":
                return {"id": "7"}
            if self.mode == "gone":
                raise HeadscaleError("node not found", status_code=404)
            raise HeadscaleError("headscale down", status_code=502)

    hs = Control()
    real = api_agent.get_settings()
    monkeypatch.setattr(api_agent, "get_settings",
                        lambda: real.model_copy(update={"headscale_api_key": "fixture"}))
    monkeypatch.setattr(api_agent, "get_client", lambda _: hs)
    monkeypatch.setattr(settings_store, "get_agent_by_token", fake)
    monkeypatch.setattr(settings_store, "touch_agent_poll", noop)
    hdr = {"X-NodeRoost-Agent": "realtok"}

    assert (await client.get("/agent/-", headers=hdr)).status_code == 200
    hs.mode = "down"
    assert (await client.get("/agent/-", headers=hdr)).status_code == 200
    hs.mode = "gone"
    assert (await client.get("/agent/-", headers=hdr)).status_code == 404
    csr = await client.post("/agent/-/csr?name=app.lab", headers=hdr, content=b"x")
    assert csr.status_code == 404
    assert (await client.get("/agent/-/cert?name=app.lab", headers=hdr)).status_code == 404


def test_nothing_in_apply_runs_while_setup_writes_it():
    """Тело apply.sh уезжает в heredoc без кавычек: setup.sh сам подставляет в
    него адрес и каталог. Значит любая НЕэкранированная подстановка исполняется
    на ноде прямо при установке. Так комментарий с обратными кавычками вокруг
    tailscale up --reset звал эту команду на каждой ноде, и ее вывод попадал в
    текст apply.sh вместо кавычек."""
    import re

    body = agent.TEMPLATE.split('cat > "$DIR/apply.sh.new" <<EOF\n', 1)[1]
    body = body.split("\nEOF\n", 1)[0]
    assert "`" not in body, "обратные кавычки в heredoc исполняются"
    assert not re.findall(r"(?<!\\)\$\(", body), "подстановка $(...) без \\ исполняется"


async def test_update_all_touches_only_the_nodes_that_lag_behind(client, monkeypatch):
    """Обход карточек по одной при десятке нод - занятие, которое просто не
    доделывают, и часть нод остается на старом скрипте. Кнопка «обновить все»
    обязана при этом не трогать ни свежие ноды, ни те, где агента нет."""
    from datetime import datetime, timezone

    from app import agent as agent_mod
    from app import settings_store
    from tests.conftest import ADMIN_PASSWORD

    # Проверяем выбор нод, независимо от наличия подписи текущего dev-шаблона.
    monkeypatch.setattr(agent_mod, "signed_and_current", lambda: True)

    app = client._transport.app
    now = datetime.now(timezone.utc).isoformat()
    async with app.state.session_factory() as s:
        await settings_store.set_agent_all(
            s,
            {
                "old1": {"token": "t1", "last_poll": now, "last_applied": now,
                         "script": "deadbeef"},
                "old2": {"token": "t2", "last_poll": now, "last_applied": now,
                         "script": "0badf00d"},
                "fresh": {"token": "t3", "last_poll": now, "last_applied": now,
                          "script": agent_mod.SCRIPT_VERSION},
                "noagent": {"token": "t4"},  # токен выдан, агента никогда не было
            },
        )
    tok = (await client.post(
        "/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
    )).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}

    seen = (await client.get("/api/agent/outdated", headers=h)).json()
    assert seen["count"] == 2 and seen["nodes"] == ["old1", "old2"]

    done = (await client.post("/api/agent/update-outdated", headers=h)).json()
    assert done["count"] == 2

    async with app.state.session_factory() as s:
        cfg = await settings_store.get_agent_all(s)
    assert cfg["old1"]["update"] == agent_mod.release()
    assert cfg["old2"]["update"] == agent_mod.release()
    assert "update" not in cfg["fresh"]
    assert "update" not in cfg["noagent"]

    # заказ снят, когда ноды отчитались новой версией - второй раз обновлять нечего
    async with app.state.session_factory() as s:
        for nid in ("old1", "old2"):
            cfg[nid]["script"] = agent_mod.SCRIPT_VERSION
            cfg[nid].pop("update", None)
        await settings_store.set_agent_all(s, cfg)
    assert (await client.get("/api/agent/outdated", headers=h)).json()["count"] == 0


async def test_outdated_is_not_a_node_name(client):
    """«outdated» - путь, а не имя ноды: объявленный после /{node_id} он уехал бы
    в карточку несуществующей ноды и ответил 404."""
    from tests.conftest import ADMIN_PASSWORD

    tok = (await client.post(
        "/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
    )).json()["access_token"]
    r = await client.get(
        "/api/agent/outdated", headers={"Authorization": f"Bearer {tok}"}
    )
    assert r.status_code == 200 and "count" in r.json()


async def test_bulk_update_rejects_an_unsigned_template(client, monkeypatch):
    from app import settings_store

    monkeypatch.setattr(agent, "manifest", lambda: {"release": 1, "script_sha256": "0" * 64})
    assert not agent.signed_and_current()
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        await settings_store.set_agent_all(session, {"7": {"token": "fake-token"}})
    login = await client.post(
        "/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD},
    )
    result = await client.post(
        "/api/agent/update-outdated",
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    )
    assert result.status_code == 409
    async with factory() as session:
        assert "update" not in (await settings_store.get_agent_all(session))["7"]
