"""Регрессии восьмого аудита."""

import io
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

OPS = Path(__file__).resolve().parents[2] / "ops"
API = "hskey" + "-api-"


@pytest.mark.parametrize("prefix", [
    API + "0123456789abx", API + "0123456789ab-x", API + "0123456789ab.x",
    "0123456789abx", API + "0123456789ab", API + "0123456789ab-***",
])
def test_panel_key_with_a_tail_is_still_the_panel_key(prefix):
    """headscale отбрасывает все после 12 символов префикса, а проверка нет:
    ключ, которым работает панель, отзывался."""
    from app.api.settings import _is_panel_key

    assert _is_panel_key(prefix, API + "0123456789ab-topsecret")
    assert not _is_panel_key(prefix, API + "ba9876543210-topsecret")


def test_panel_key_prefix_may_contain_a_dash():
    from app.api.settings import _is_panel_key

    key = API + "ab-3456789cd-topsecret"
    assert _is_panel_key(API + "ab-3456789cd-***", key)
    assert not _is_panel_key(API + "ab-3456789ce-***", key)


@pytest.mark.skipif(os.name == "nt" or not shutil.which("tar"), reason="requires tar")
def test_archive_owner_name_does_not_hide_the_size(tmp_path):
    """Имя владельца с пробелом сдвигало колонки оглавления, и предел размера
    не применялся."""
    archive = tmp_path / "a.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, data in {"panel.json": b"{}", "headscale/config.yaml": b"x" * (3 << 20)}.items():
            info = tarfile.TarInfo(name)
            info.size, info.uname, info.gname = len(data), "a b", "c d"
            tar.addfile(info, io.BytesIO(data))
    text = (OPS / "restore.sh").read_text(encoding="utf-8")
    block = re.search(r'if ! tar [^\n]*-tvzf "\$ARCHIVE".*?unset _free_kb\n', text, re.S).group(0)
    out = tmp_path / "out"
    out.mkdir()
    result = subprocess.run(["sh", "-c", f"set -eu\n{block}"], capture_output=True, text=True,
                            env=dict(os.environ, TMP=str(out), ARCHIVE=str(archive)), timeout=30)
    assert result.returncode == 1
    assert "headscale/config.yaml" in result.stderr


async def test_trailing_slash_does_not_redirect(client):
    """Редирект FastAPI собирал адрес с http://: о TLS знает только прокси."""
    assert (await client.get("/api/health")).status_code == 200
    assert (await client.get("/api/health/")).status_code == 404


# --- скрипты хоста ---


def _hs_functions():
    text = (OPS / "install.sh").read_text(encoding="utf-8")
    body = text[text.index("HS_RESTART=.git/"):text.index("\nenv_get()")]
    return 'die() { echo "Error: $*" >&2; exit 1; }\nDIR=.\nHS_CONF=data/headscale/config/config.yaml\n' + body


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="requires bash and GNU tools")
def test_installer_rerun_does_not_follow_links_of_the_backend(tmp_path):
    """Каталог data/ доступен бэкенду на запись. Повторный install.sh от root шел
    по его ссылкам: читал и обрезал файлы хоста."""
    conf = tmp_path / "data/headscale/config/config.yaml"
    conf.parent.mkdir(parents=True)
    (tmp_path / ".git").mkdir()
    secret = tmp_path / "secret"
    secret.write_text("root-only\n", encoding="utf-8")

    def run(script):
        return subprocess.run(["bash", "-c", f"set -euo pipefail\n{_hs_functions()}\n{script}"],
                              cwd=tmp_path, capture_output=True, text=True, timeout=30)

    conf.symlink_to(secret)
    done = run('hs_take; echo x >> "$HS_WORK"; hs_put')
    assert done.returncode == 1 and "symlink" in done.stderr
    # подмена между чтением и записью: заменяется сама ссылка, а не ее цель
    conf.unlink()
    conf.write_text("server_url: a\n", encoding="utf-8")
    done = run('hs_take; ln -sfn "$PWD/secret" "$HS_CONF"; echo new > "$HS_WORK"; hs_put')
    assert done.returncode == 0, done.stderr
    assert conf.read_text(encoding="utf-8") == "new\n" and not conf.is_symlink()
    # обычная правка и запуск без правки
    done = run('hs_take; cat "$HS_WORK"; hs_put')
    assert done.returncode == 0 and done.stdout == "new\n"
    assert secret.read_text(encoding="utf-8") == "root-only\n"
    text = (OPS / "install.sh").read_text(encoding="utf-8")
    assert not re.search(r'(>|sed -i[^\n]*) *"\$HS_CONF', text)


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "getuid") or os.getuid() != 0,
                    reason="offsite.env обязан принадлежать root")
@pytest.mark.parametrize("content, mode, why", [
    ("export RESTIC_PASSWORD='a((\n", 0o600, "не читается"),
    ("export RESTIC_PASSWORD=$NO_SUCH_NAME\n", 0o600, "не читается"),
    ("export RESTIC_PASSWORD=x\n", 0o600, "не задан RESTIC_REPOSITORY"),
    ("export RESTIC_PASSWORD=x\n", 0o666, "доступен на запись"),
])
def test_broken_offsite_env_raises_an_alarm(tmp_path, content, mode, why):
    """Опечатка в offsite.env обрывала выгрузку до того, как скрипт научился
    сообщать об отказе."""
    (tmp_path / "ops").mkdir()
    shutil.copy(OPS / "backup-offsite.sh", tmp_path / "ops")
    (tmp_path / "ops/send-host-alert.py").write_text(
        f"import sys\nopen({str(tmp_path / 'sent')!r}, 'a').write(sys.stdin.read() + '\\n')\n",
        encoding="utf-8")
    (tmp_path / "compose.yml").write_text("", encoding="utf-8")
    (tmp_path / "data/backups").mkdir(parents=True)
    conf = tmp_path / "offsite.env"
    conf.write_text(content, encoding="utf-8")
    conf.chmod(mode)
    for _ in range(2):  # повтор той же беды молчит
        done = subprocess.run(
            ["sh", str(tmp_path / "ops/backup-offsite.sh")], capture_output=True, text=True, timeout=30,
            env={"PATH": os.environ["PATH"], "NODEROOST_OFFSITE_ENV": str(conf),
                 "NODEROOST_OFFSITE_STATE": str(tmp_path / "state")})
        assert done.returncode == 1 and why in done.stderr
    sent = (tmp_path / "sent").read_text(encoding="utf-8").splitlines()
    assert len(sent) == 1 and "offsite.env" in sent[0]


# --- правка из окна, открытого раньше ---


async def test_stale_window_does_not_bring_back_revoked_access(session, monkeypatch):
    """Списки сохранялись целиком: окно, открытое до отзыва в другой вкладке,
    возвращало отозванный выход и отозванную подсеть."""
    from app import settings_store
    from app.api import nodes as api_nodes
    from app.schemas import ExitClientsIn, NodeMetaIn, NodeRoutesIn
    from tests.test_r4_fin import USER, _Control, _patch, _servers

    async def via():
        meta = await settings_store.get_node_meta(session)
        return {i: (meta.get(i) or {}).get("exit_via") or [] for i in ("6", "7", "8")}

    devices = [{"id": i, "ipAddresses": [f"100.64.0.{i}"]} for i in ("6", "7", "8")]
    hs = _Control([*_servers("4", "5"), *devices])
    _patch(monkeypatch, api_nodes, hs)
    for gateway in ("4", "5"):
        await settings_store.set_node_meta(session, gateway, kind="server", exit_gateway=True)
    # окно открыли с 6, в другой вкладке 6 сняли и дали 7, здесь добавили 8
    await settings_store.set_node_meta(session, "7", exit_via=["5"])
    await api_nodes._set_exit_clients(
        "5", ExitClientsIn(devices=["6", "8"], base=["6"]), USER, session, True)
    assert await via() == {"6": [], "7": ["5"], "8": ["5"]}
    # то же со стороны устройства: шлюз 5 отозвали, добавляют 4
    await api_nodes._set_meta(
        "6", NodeMetaIn(exit_via=["4", "5"], exit_via_base=["5"]), USER, session, True)
    assert (await via())["6"] == ["4"]
    # снятие и прежний вызов без base
    await api_nodes._set_exit_clients("5", ExitClientsIn(devices=["7"], base=["7", "8"]), USER, session, True)
    assert await via() == {"6": ["4"], "7": ["5"], "8": []}
    await api_nodes._set_exit_clients("5", ExitClientsIn(devices=["8"]), USER, session, True)
    assert await via() == {"6": ["4"], "7": [], "8": ["5"]}

    hs.nodes["5"].update(availableRoutes=["10.55.0.0/24", "10.56.0.0/24", "10.57.0.0/24"],
                         approvedRoutes=["10.57.0.0/24"])
    await api_nodes._set_routes(
        "5", NodeRoutesIn(routes=["10.55.0.0/24", "10.56.0.0/24"], base=["10.55.0.0/24"]),
        USER, session, True)
    assert set(hs.nodes["5"]["approvedRoutes"]) == {"10.56.0.0/24", "10.57.0.0/24"}


async def test_only_what_was_added_here_asks_for_the_password(session, monkeypatch):
    """Чужое добавление в другом окне не требует пароля от того, кто снимает."""
    from app import settings_store
    from app.api import nodes as api_nodes
    from app.schemas import ExitClientsIn
    from tests.test_r4_fin import USER, _Control, _patch, _servers

    hs = _Control([*_servers("5"), {"id": "6", "ipAddresses": ["100.64.0.6"]}])
    _patch(monkeypatch, api_nodes, hs)
    await settings_store.set_node_meta(session, "5", kind="server", exit_gateway=True)
    # 6 отозвали в другом окне, здесь его галка просто осталась
    await api_nodes._set_exit_clients("5", ExitClientsIn(devices=["6"], base=["6"]), USER, session, False)
    assert not ((await settings_store.get_node_meta(session)).get("6") or {}).get("exit_via")
