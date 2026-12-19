"""ops/data-owner.sh: каталоги под data/ принадлежат root, бэкенд пишет в них
через группу 10001 и sticky-бит, но не может подменить каталог симлинком."""

import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
APP_UID = 10001

pytestmark = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() != 0 or shutil.which("sh") is None,
    reason="нужен root: скрипт меняет владельцев, проверки идут от uid 10001",
)


@pytest.fixture
def app():
    # не tmp_path: каталог pytest у root закрыт (0700), uid 10001 до него не дойдет
    root = Path(tempfile.mkdtemp(prefix="nr-data-owner-"))
    os.chmod(root, 0o755)
    (root / "ops").mkdir()
    shutil.copy2(REPO / "ops" / "data-owner.sh", root / "ops" / "data-owner.sh")
    (root / "compose.yml").write_text("services: {}\n", encoding="utf-8")
    for d in ("data/headscale/config", "data/headscale/lib", "data/headscale/run",
              "data/backups", "data/tailscale-pkgs", "data/postgres"):
        (root / d).mkdir(parents=True)
    # как на установках до 0.25.28: каталоги панели принадлежат бэкенду
    for d in ("data", "data/headscale", "data/headscale/config", "data/backups",
              "data/tailscale-pkgs"):
        os.chown(root / d, APP_UID, APP_UID)
        os.chmod(root / d, 0o775)
    # конфиг, созданный install.sh от root
    (root / "data/headscale/config/config.yaml").write_text("x: 1\n", encoding="utf-8")
    (root / "data/headscale/lib/db.sqlite").write_text("db", encoding="utf-8")
    os.chmod(root / "data/headscale/lib/db.sqlite", 0o600)
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _owner(app: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", str(app / "ops" / "data-owner.sh")],
                          capture_output=True, text=True, check=False, env=env)


def _backend(app: Path, script: str) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-c", script], cwd=app, user=APP_UID, group=APP_UID,
                          extra_groups=[], capture_output=True, text=True, check=False)


def test_backend_cannot_swap_mount_sources_but_keeps_writing(app):
    result = _owner(app)
    assert result.returncode == 0, result.stdout + result.stderr

    for d in ("data", "data/headscale", "data/headscale/config", "data/backups",
              "data/tailscale-pkgs"):
        st = os.lstat(app / d)
        assert (st.st_uid, st.st_gid) == (0, APP_UID), d
        assert st.st_mode & stat.S_ISVTX and st.st_mode & stat.S_IWGRP, d

    # Подменить источник монтирования больше нельзя: каталог чужой, sticky-бит
    for d in ("data/headscale", "data/headscale/config", "data/tailscale-pkgs",
              "data/postgres", "data/backups"):
        moved = _backend(app, f"mv {d} {d}.old")
        assert moved.returncode != 0, d
        assert (app / d).is_dir() and not (app / d).is_symlink(), d

    # А работать как раньше можно: пульс, флаги, конфиг через замену, бэкап, зеркало
    work = _backend(app, """set -e
        printf 'ts=1\\n' > data/.heartbeat-x && mv -f data/.heartbeat-x data/heartbeat
        touch data/.hslogs-request data/headscale/.restart-request
        printf 'x: 2\\n' > data/headscale/config/.config.yaml.t
        mv -f data/headscale/config/.config.yaml.t data/headscale/config/config.yaml
        cp data/headscale/config/config.yaml data/headscale/config/config.yaml.bak
        printf b > data/backups/b.tar.gz && rm data/backups/b.tar.gz
        printf p > data/tailscale-pkgs/p.tmp && mv -f data/tailscale-pkgs/p.tmp data/tailscale-pkgs/p
        cat data/headscale/lib/db.sqlite >/dev/null
    """)
    assert work.returncode == 0, work.stderr

    again = _owner(app)
    assert again.returncode == 0, again.stdout + again.stderr
    assert os.stat(app / "data/headscale/config/config.yaml").st_uid == APP_UID
    db = os.stat(app / "data/headscale/lib/db.sqlite")
    assert (db.st_uid, db.st_gid, stat.S_IMODE(db.st_mode)) == (0, APP_UID, 0o640)


def test_symlink_planted_before_the_migration_stops_it(app):
    # до перехода бэкенд владел data/ и мог подменить каталог зеркала ссылкой
    planted = _backend(app, "mv data/tailscale-pkgs data/pkgs.old && ln -s /etc data/tailscale-pkgs")
    assert planted.returncode == 0, planted.stderr
    before = os.stat("/etc")

    result = _owner(app)
    assert result.returncode == 1
    assert "чужой симлинк" in result.stderr
    after = os.stat("/etc")
    assert (after.st_uid, after.st_gid, after.st_mode) == (before.st_uid, before.st_gid, before.st_mode)


def test_swap_during_chown_drops_the_link(app):
    # Подмена между проверкой и chown -h: подставной chown меняет каталог на
    # ссылку прямо перед настоящим вызовом. После chown -h ссылка root-овая, и
    # оставленная на месте она сошла бы за симлинк администратора.
    real = shutil.which("chown")
    assert real
    fake = app / "fakebin"
    fake.mkdir()
    (fake / "chown").write_text(f"""#!/bin/sh
for a; do last=$a; done
if [ "$last" = data/tailscale-pkgs ] && [ ! -e fakebin/.done ]; then
    : > fakebin/.done
    mv data/tailscale-pkgs data/pkgs.old && ln -s /etc data/tailscale-pkgs
fi
exec {real} "$@"
""", encoding="utf-8")
    os.chmod(fake / "chown", 0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    before = os.stat("/etc")

    result = _owner(app, env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "ссылка удалена" in result.stderr
    assert not os.path.lexists(app / "data/tailscale-pkgs")
    after = os.stat("/etc")
    assert (after.st_uid, after.st_gid, after.st_mode) == (before.st_uid, before.st_gid, before.st_mode)

    # следующий запуск создает каталог заново от root, а не доверяет ссылке
    again = _owner(app, env)
    assert again.returncode == 0, again.stdout + again.stderr
    st = os.lstat(app / "data/tailscale-pkgs")
    assert stat.S_ISDIR(st.st_mode) and (st.st_uid, st.st_gid) == (0, APP_UID)


def test_nested_entries_are_not_walked(app):
    # Глубже первого уровня каталог принадлежит бэкенду и может быть подменен
    # между find и chown - туда скрипт не ходит.
    nested = app / "data/backups/sub"
    nested.mkdir()
    (nested / "deep").write_text("x", encoding="utf-8")
    result = _owner(app)
    assert result.returncode == 0, result.stdout + result.stderr
    assert os.lstat(nested).st_uid == APP_UID
    assert os.lstat(nested / "deep").st_uid == 0


def test_missing_directories_are_taken_by_root_first(app):
    shutil.rmtree(app / "data/postgres")
    result = _owner(app)
    assert result.returncode == 0, result.stdout + result.stderr
    for d in ("data/postgres", "data/caddy", "data/caddy/data", "data/caddy/config"):
        assert os.lstat(app / d).st_uid == 0, d
