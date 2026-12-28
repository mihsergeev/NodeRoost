"""Сертификаты имён внутри сети: что панель отдаёт ноде и чего не отдаёт никому."""

import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app import certs, settings_store
from app.config import Settings
from app.models import Certificate
from tests.conftest import ADMIN_PASSWORD


def _csr(*names: str, encoding=serialization.Encoding.DER) -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    builder = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, names[0])])
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False
        )
    )
    return builder.sign(key, hashes.SHA256()).public_bytes(encoding)


def test_csr_names_reads_cn_and_san():
    assert certs.csr_names(_csr("nas.example.com")) == {"nas.example.com"}
    both = certs.csr_names(_csr("a.example.com", "b.example.com"))
    assert both == {"a.example.com", "b.example.com"}


async def test_a_csr_for_another_name_is_refused(session):
    """Иначе владелец ноды выписывал бы сертификаты на чужие имена сети."""
    import pytest

    with pytest.raises(ValueError):
        await certs.issue(
            session, Settings(), "nas.example.com", "7", _csr("чужое.example.com")
        )


async def test_wanted_lists_only_this_nodes_names(session):
    await settings_store.set_dns_records(
        session,
        [
            {"name": "a.example.com", "node_id": "7", "cert": True},
            {"name": "b.example.com", "node_id": "8", "cert": True},  # чужая нода
            {"name": "c.example.com", "node_id": "7"},  # без сертификата
            {"name": "d.example.com", "ip": "10.0.0.1", "cert": True},  # без ноды
        ],
    )
    wanted = await certs.wanted_for_node(session, Settings(), "7")
    assert [n for n, _, _ in wanted] == ["a.example.com"]
    # сертификата ещё нет — отпечаток пуст, CSR нужен
    assert wanted[0][1] == "" and wanted[0][2] is True


def test_needs_renewal_covers_the_whole_life():
    now = datetime.now(timezone.utc)
    assert certs.needs_renewal(None, 30) is True  # сертификата нет вовсе
    fresh = Certificate(
        name="x", status="ok", cert_pem="pem", not_after=now + timedelta(days=60)
    )
    assert certs.needs_renewal(fresh, 30) is False
    soon = Certificate(
        name="x", status="ok", cert_pem="pem", not_after=now + timedelta(days=5)
    )
    assert certs.needs_renewal(soon, 30) is True
    # прошлая попытка кончилась ошибкой — просим CSR снова, но не сразу: причина
    # (имя вне разрешённых зон) сама не исчезнет, а агент спрашивает раз в минуту
    failed = Certificate(name="x", status="error", updated_at=now - timedelta(minutes=1))
    assert certs.needs_renewal(failed, 30) is False
    old_failure = Certificate(name="x", status="error", updated_at=now - timedelta(hours=1))
    assert certs.needs_renewal(old_failure, 30) is True


async def test_forget_drops_names_that_are_gone(session):
    session.add(Certificate(name="a.example.com", cert_pem="pem", status="ok"))
    session.add(Certificate(name="b.example.com", cert_pem="pem", status="ok"))
    await session.commit()
    await certs.forget(session, {"a.example.com"})
    assert [c.name for c in await certs.all_certs(session)] == ["a.example.com"]


# --- публичные ручки агента ------------------------------------------------


async def test_node_cannot_ask_for_a_name_that_is_not_its_own(client):
    app = client._transport.app
    async with app.state.session_factory() as s:
        await settings_store.set_agent_all(s, {"7": {"token": "tok7"}})
        await settings_store.set_dns_records(
            s, [{"name": "other-node.example.com", "node_id": "8", "cert": True}]
        )
    r = await client.post(
        "/agent/tok7/csr?name=other-node.example.com", content=_csr("other-node.example.com")
    )
    assert r.status_code == 403
    # и неизвестный токен не даёт ничего
    assert (await client.get("/agent/нет-такого/cert?name=x.example.com")).status_code == 404


async def test_a_name_with_traversal_is_never_written_by_the_agent():
    """Имя приходит от панели, а файлы кладутся под root. Без проверки «имя» вида
    ../../ssl/certs/ca-certificates заставило бы агента переписать системное
    хранилище корней — то есть отдать машину тому, кто захватил панель."""
    from app import agent as agent_mod

    setup = agent_mod.build_setup("https://hs.example/agent/tok")
    assert "имя сертификата отвергнуто" in setup
    # пропускаем только то, что бывает DNS-именем: без слешей, без «..», без
    # ведущего «-» (имя уходит в cert-hook.sh аргументом), без прочего
    assert r"''|.*|-*|*..*|*[!a-z0-9.-]*)" in setup


async def test_a_huge_csr_is_refused(client):
    """Тело запроса приходит с чужой машины: без предела один запрос съел бы память."""
    app = client._transport.app
    async with app.state.session_factory() as s:
        await settings_store.set_agent_all(s, {"7": {"token": "tokbig"}})
        await settings_store.set_dns_records(
            s, [{"name": "big.example.com", "node_id": "7", "cert": True}]
        )
    r = await client.post(
        "/agent/tokbig/csr?name=big.example.com", content=b"x" * (32 * 1024)
    )
    assert r.status_code == 413


async def test_a_valid_certificate_is_not_reissued(session):
    """Пока сертификат действует, повторный запрос получает ТОТ ЖЕ: иначе на одно
    имя копились бы сертификаты, и было бы не понять, какой из них где лежит."""
    request = _csr("nas.mesh")
    first = await certs.issue(session, Settings(), "nas.mesh", "7", request)
    pem = first.cert_pem
    again = await certs.issue(session, Settings(), "nas.mesh", "7", request)
    assert again.cert_pem == pem  # тот же, а не новый выпуск


@pytest.mark.parametrize("reassigned", [False, True])
async def test_agent_gets_a_certificate_for_its_new_private_key(client, reassigned):
    name = "key-change.mesh"
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        await settings_store.set_agent_all(session, {
            "7": {"token": "old-key-node"}, "8": {"token": "new-key-node"},
        })
        await settings_store.set_dns_records(session, [{"name": name, "node_id": "7", "cert": True}])
    old_response = await client.post(
        f"/agent/old-key-node/csr?name={name}",
        content=_csr(name, encoding=serialization.Encoding.PEM),
    )
    assert old_response.status_code == 200, old_response.text

    token = "old-key-node"
    if reassigned:
        token = "new-key-node"
        async with factory() as session:
            await settings_store.set_dns_records(session, [{"name": name, "node_id": "8", "cert": True}])
        state = await client.get(f"/agent/{token}")
        assert f"cert={name}||1" in state.text
        assert (await client.get(f"/agent/{token}/cert?name={name}")).status_code == 404
        assert (await client.get(f"/agent/old-key-node/cert?name={name}")).status_code == 403

    request = _csr(name, encoding=serialization.Encoding.PEM)
    response = await client.post(f"/agent/{token}/csr?name={name}", content=request)
    assert response.status_code == 200
    expected = x509.load_pem_x509_csr(request).public_key()
    actual = x509.load_pem_x509_certificate(response.content).public_key()
    assert actual == expected
    assert response.content != old_response.content
    assert (await client.get(f"/agent/{token}/cert?name={name}")).content == response.content
    assert (await client.post(f"/agent/{token}/csr?name={name}", content=request)).content == response.content


async def test_agent_cannot_finish_a_csr_after_its_name_was_reassigned(client):
    name = "in-flight.mesh"
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        await settings_store.set_agent_all(session, {"7": {"token": "former-owner"}})
        await settings_store.set_dns_records(session, [{"name": name, "node_id": "7", "cert": True}])

    async def body():
        yield _csr(name, encoding=serialization.Encoding.PEM)
        async with factory() as session:
            await settings_store.set_dns_records(session, [{"name": name, "node_id": "8", "cert": True}])

    response = await client.post(f"/agent/former-owner/csr?name={name}", content=body())
    assert response.status_code == 403
    async with factory() as session:
        assert await certs.get(session, name) is None


def test_a_csr_with_a_broken_signature_is_refused():
    """Подпись CSR доказывает владение ключом: без неё подписали бы чужой."""
    import pytest

    good = _csr("nas.mesh")
    broken = bytearray(good)
    broken[-1] ^= 0xFF  # портим подпись
    with pytest.raises(ValueError):
        certs.csr_names(bytes(broken))


async def test_node_gets_the_root_and_its_fingerprint(client):
    """Нода узнаёт из состояния, какой корень должен у неё лежать, и берёт его
    по той же ручке — со своим токеном, потому что состав внутренних зон
    посторонним знать незачем."""
    from app import ca

    app = client._transport.app
    async with app.state.session_factory() as s:
        await settings_store.set_agent_all(s, {"7": {"token": "tok7"}})
        pem = await ca.ensure_root(s)
        fp = ca.fingerprint(pem)

    state = await client.get("/agent/tok7")
    assert f"ca={fp}" in state.text
    root = await client.get("/agent/tok7/ca")
    assert root.status_code == 200 and "BEGIN CERTIFICATE" in root.text
    assert (await client.get("/agent/чужой-токен/ca")).status_code == 404


async def test_trust_is_withdrawn_when_the_tick_is_cleared(client):
    """Выключенная автоустановка обязана УБИРАТЬ корень с нод, а не просто
    переставать его обновлять: иначе «выключил» ничего не значит."""
    from app import ca

    app = client._transport.app
    async with app.state.session_factory() as s:
        await settings_store.set_agent_all(s, {"7": {"token": "tok7"}})
        await ca.ensure_root(s)
        await ca.set_auto_install(s, False)

    state = await client.get("/agent/tok7")
    assert "ca=" not in state.text  # пусто в состоянии = агент снимает корень


@pytest.mark.usefixtures("stepped_up")
async def test_rotation_reorders_the_certificates(client):
    """Перевыпуск корня обесценивает подписанное им. Панель обязана забыть эти
    сертификаты, иначе нода осталась бы с бумагами от корня, которому больше
    никто не верит, и без единого повода их обновить."""
    from app import ca

    app = client._transport.app
    async with app.state.session_factory() as s:
        await settings_store.set_dns_records(
            s, [{"name": "nas.mesh", "node_id": "7", "cert": True}]
        )
        await ca.ensure_root(s)
        await certs.issue(s, Settings(), "nas.mesh", "7", _csr("nas.mesh"))
        assert (await s.get(Certificate, "nas.mesh")).status == "ok"

    login = await client.post(
        "/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
    )
    r = await client.put(
        "/api/ca",
        json={"auto": True, "reissue": True, "years": 20},
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    )
    assert r.status_code == 200
    assert r.json()["blocked"] > 500  # публичные домены корню запрещены
    async with app.state.session_factory() as s:
        assert await s.get(Certificate, "nas.mesh") is None  # закажется заново


async def test_certificate_is_installed_by_a_command_not_by_instructions(client):
    """«Зайдите в связку ключей, найдите, поставьте» — это работа, которую панель
    обязана взять на себя. Скрипты публичны намеренно: сертификат CA и так стоит
    на каждой ноде, внутренних имён в нём нет, а ставит его человек с правами
    администратора — доступность ссылки никому ничего не даёт.
    """
    from app import ca

    app = client._transport.app
    async with app.state.session_factory() as s:
        await ca.ensure_root(s)
        fp = ca.root_info(await ca.root_cert(s))["fingerprint"]

    sh = await client.get("/ca/install.sh")
    assert sh.status_code == 200 and "BEGIN CERTIFICATE" in sh.text
    assert "update-ca-certificates" in sh.text and "add-trusted-cert" in sh.text  # linux + macOS
    assert fp in sh.text  # отпечаток печатается — есть с чем сверить
    # блок сертификата пишет в "$NRTMP" - его надо создать до блока, иначе файл
    # уходит в корень файловой системы
    assert sh.text.index("NRTMP=$(mktemp -d)") < sh.text.index('"$NRTMP/noderoost-ca.crt"')

    ps = await client.get("/ca/install.ps1")
    assert ps.status_code == 200 and "LocalMachine" in ps.text
    assert "IsInRole(" in ps.text  # без прав администратора смысла нет
    assert "Remove-Item" in ps.text  # прежний сертификат панели снимается

    crt = await client.get("/ca/noderoost-ca.crt")
    assert crt.status_code == 200 and crt.text.startswith("-----BEGIN CERTIFICATE-----")

    # у Apple свой экземпляр: отдельной ссылкой и по общей, если открыта с iPhone
    apple = await client.get("/ca/noderoost-ca-apple.crt")
    phone = await client.get("/ca/noderoost-ca.crt", headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0)"})
    assert apple.text == phone.text != crt.text and "apple" in phone.headers["content-disposition"]
    assert crt.text in sh.text and apple.text in sh.text
    assert ca.root_info(apple.text)["fingerprint"] in sh.text


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("sh"), reason="нужен sh")
@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_ca_command_picks_the_certificate(tmp_path, system):
    from app import ca, enroll

    key, full = ca.build_root("NodeRoost internal CA", 1)
    apple = ca._apple_variant(full, key)
    for name, body in {
        "uname": f"echo {system}", "id": "echo 0", "sudo": 'exec "$@"',
        "security": f'case "$1" in delete*) exit 1;; esac; for F; do :; done; cp "$F" "{tmp_path}/got"',
        "install": f'cp "$2" "{tmp_path}/got"', "update-ca-certificates": "exit 0", "update-ca-trust": "exit 0",
    }.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    done = subprocess.run(["sh"], input=enroll.ca_install_script("linux", full, "FULL", apple, "SHORT"), text=True,
                          capture_output=True, timeout=20, env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    mac = system == "Darwin"
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "got").read_text() == (apple if mac else full)
    assert ("SHORT" if mac else "FULL") in done.stdout and ("FULL" if mac else "SHORT") not in done.stdout


def test_renewal_check_survives_dates_without_a_timezone():
    """На sqlite колонки DateTime(timezone=True) отдают дату БЕЗ зоны, и
    вычитание из aware now падало с TypeError. Ловилось это не тестами, а
    панелью: после выпуска первого сертификата опрос агента отвечал 500 и
    нода переставала получать маршруты."""
    from app.models import Certificate

    # sqlite хранит UTC, но зону не отдаёт
    naive_now = datetime.now(timezone.utc).replace(tzinfo=None)
    far = naive_now + timedelta(days=90)
    cert = Certificate(
        name="stand.lab", status="ok", cert_pem="-----BEGIN CERTIFICATE-----\n",
        not_after=far,
    )
    assert certs.needs_renewal(cert, 30) is False

    soon = naive_now + timedelta(days=3)
    cert.not_after = soon
    assert certs.needs_renewal(cert, 30) is True

    cert.status = "error"
    cert.updated_at = naive_now - timedelta(hours=1)
    assert certs.needs_renewal(cert, 30) is True
