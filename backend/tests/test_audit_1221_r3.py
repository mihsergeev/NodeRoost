"""Аудит 2026-12-21, третий круг: бэкап-конфиг, кеш публичных ответов, хостовые скрипты.

Настройка backup из архива шла в базу без проверки: keep=0 при следующей
ротации стирал все прежние архивы, строка вместо числа роняла автобэкап.
/join/, /agent/ и /ca/ отдавались без Cache-Control. install.sh на готовой
панели молча переводил версию (без бэкапа и дампа базы), брал тег вида
v1.2.3-rc1 и падал в режиме compose.caddy.yml на «no such service: caddy».
restore.sh распаковывал файлы любого размера и восстанавливал архив более новой
версии панели.
"""

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

import pytest

from app import backup, settings_store
from app.config import Settings
from app.models import AppSetting

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "ops"
LINUX = sys.platform == "linux" and shutil.which("bash") is not None


# ── настройка автобэкапа из архива и из базы ────────────────────────────────

def test_backup_setting_from_archive_goes_through_the_model():
    from app.restore_panel import _sanitize_setting

    assert json.loads(_sanitize_setting("backup", '{"interval_hours": 12, "keep": 5}')) == {
        "interval_hours": 12, "keep": 5}
    # отсутствующее поле не подставляется: его берет env, как раньше
    assert json.loads(_sanitize_setting("backup", '{"keep": 3}')) == {"keep": 3}
    # лишнее поле будущей версии не повод терять запись
    assert json.loads(_sanitize_setting("backup", '{"keep": 2, "future": true}')) == {"keep": 2}
    for bad in ('{"keep": 0}', '{"keep": -1}', '{"keep": "много"}',
                '{"interval_hours": -5}', "[]", "не json", '{"keep": 100000}'):
        assert _sanitize_setting("backup", bad) is None, bad


async def test_backup_config_survives_bad_stored_values(session):
    defaults = Settings()
    for raw, expected in (
        ('{"interval_hours": "x", "keep": 0}', {"interval_hours": defaults.backup_interval_hours, "keep": 1}),
        ('{"interval_hours": -3, "keep": -7}', {"interval_hours": 0, "keep": 1}),
        ("не json", {"interval_hours": defaults.backup_interval_hours, "keep": defaults.backup_keep}),
        ("[1, 2]", {"interval_hours": defaults.backup_interval_hours, "keep": defaults.backup_keep}),
        ('{"interval_hours": 6, "keep": 4}', {"interval_hours": 6, "keep": 4}),
    ):
        row = await session.get(AppSetting, settings_store.BACKUP_KEY)
        if row is None:
            session.add(AppSetting(key=settings_store.BACKUP_KEY, value=raw))
        else:
            row.value = raw
        await session.commit()
        assert await settings_store.get_backup_config(session, defaults) == expected, raw


def _names(d: Path, count: int) -> list[str]:
    names = [f"noderoost-backup-20260101-0000{i:02d}.tar.gz" for i in range(count)]
    for name in names:
        (d / name).write_bytes(b"x")
    return names


@pytest.mark.parametrize("keep, left", [(0, 1), (-5, 1), ("abc", 7), (None, 7), (3, 3)])
def test_prune_never_drops_below_one_and_ignores_garbage(tmp_path, keep, left):
    names = _names(tmp_path, 10)
    current = names[-1]
    backup.prune_backups(str(tmp_path), keep, current)
    kept = sorted(p.name for p in tmp_path.iterdir())
    assert current in kept
    assert len(kept) == min(left, 10)


# ── Cache-Control на публичных путях ────────────────────────────────────────

async def test_public_paths_are_not_cached(client):
    for path in ("/join/no-such-token", "/agent/no-such-token/manifest", "/ca/install.sh"):
        resp = await client.get(path)
        assert resp.headers.get("cache-control") == "no-store", path
    resp = await client.get("/no-such-page")
    assert "cache-control" not in resp.headers


# ── install.sh ──────────────────────────────────────────────────────────────

def _between(text: str, start: str, end: str) -> str:
    i = text.index(start)
    j = text.index(end, i)
    return text[i:j + len(end)]


def _install_text() -> str:
    return (OPS / "install.sh").read_text(encoding="utf-8")


def _install_defs() -> str:
    lines = [l for l in _install_text().splitlines()
             if l.startswith(("say()", "ok()", "warn()", "die()", "is_version()"))]
    assert len(lines) == 5, lines
    return "\n".join(lines)


@unittest.skipUnless(LINUX and shutil.which("git"), "requires Linux bash and git")
class TestInstallVersionChoice(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.env = env
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "r"],
                     ["tag", "v0.2.0"], ["tag", "v0.10.0"], ["tag", "v0.11.0-rc1"]):
            subprocess.run(["git", *args], cwd=self.repo, env=env, check=True,
                           capture_output=True, timeout=30)
        (self.repo / ".env.example").write_text("NODEROOST_VERSION=0.10.0\n", encoding="utf-8")
        self.block = _between(_install_text(), 'LATEST="$(git tag',
                              'unexpected release tag in the repository: $VERSION"\nfi\n')

    def run_block(self, version: str = "", env_version: str | None = None):
        if env_version is None:
            (self.repo / ".env").unlink(missing_ok=True)
        else:
            (self.repo / ".env").write_text(f"NODEROOST_VERSION={env_version}\n", encoding="utf-8")
        script = (f"set -euo pipefail\n{_install_defs()}\nDIR=/opt/noderoost\nBUILD=0\n"
                  f'VERSION="$1"\n{self.block}echo "version=$VERSION build=$BUILD"')
        return subprocess.run(["bash", "-c", script, "_", version], cwd=self.repo, env=self.env,
                              capture_output=True, text=True, timeout=30)

    def test_fresh_install_takes_latest_stable_tag(self):
        result = self.run_block()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("version=0.10.0 ", result.stdout)  # не 0.11.0-rc1 и не 0.2.0

    def test_rerun_keeps_installed_version_and_points_to_update(self):
        result = self.run_block(env_version="0.2.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("version=0.2.0 ", result.stdout)
        self.assertIn("0.10.0", result.stderr)
        self.assertIn("ops/update.sh", result.stderr)

    def test_rerun_with_other_version_refuses(self):
        result = self.run_block(version="0.10.0", env_version="0.2.0")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("ops/update.sh", result.stderr)
        result = self.run_block(version="0.2.0", env_version="0.2.0")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_local_build_install_is_repaired_by_building(self):
        result = self.run_block(env_version="0.0.0-local")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("version=0.0.0-local build=1", result.stdout)


@unittest.skipUnless(LINUX, "requires Linux bash")
class TestInstallFirstStart(unittest.TestCase):
    def test_services_come_from_active_compose_files(self):
        block = _between(_install_text(), 'SERVICES="$("${COMPOSE[@]}" config --services',
                         '"${COMPOSE[@]}" up -d "${FIRST[@]}" </dev/null\n')
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            log = root / "log"
            docker = root / "docker"
            docker.write_text(
                '#!/bin/sh\necho "$*" >> "$LOG"\n'
                'case "$*" in *"config --services"*) printf "db\\nheadscale\\nbackend\\nfrontend\\n" ;; esac\n'
                "exit 0\n", encoding="utf-8")
            docker.chmod(0o755)
            result = subprocess.run(
                ["bash", "-c", f"set -euo pipefail\n{_install_defs()}\n"
                               f"COMPOSE=(docker compose --env-file .env)\n{block}"],
                cwd=root, env=dict(os.environ, PATH=f"{root}{os.pathsep}{os.environ['PATH']}",
                                   LOG=str(log)),
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = log.read_text(encoding="utf-8").splitlines()
            # режим compose.caddy.yml: сервиса caddy нет - и в списке его нет
            self.assertIn("compose --env-file .env up -d db headscale frontend", calls)


# ── restore.sh ──────────────────────────────────────────────────────────────

def _archive(path: Path, files: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


@unittest.skipUnless(sys.platform == "linux" and shutil.which("tar") and shutil.which("sh"),
                     "requires Linux tar")
class TestRestoreSizeLimits(unittest.TestCase):
    def run_check(self, files: dict[str, bytes], **env):
        block = _between((OPS / "restore.sh").read_text(encoding="utf-8"),
                         'if ! tar --numeric-owner -tvzf "$ARCHIVE"', "unset _free_kb\n")
        with tempfile.TemporaryDirectory() as d:
            archive = Path(d) / "a.tar.gz"
            _archive(archive, files)
            out = Path(d) / "out"
            out.mkdir()
            return subprocess.run(["sh", "-c", f"set -eu\n{block}"],
                                  env=dict(os.environ, TMP=str(out), ARCHIVE=str(archive), **env),
                                  capture_output=True, text=True, timeout=30)

    def test_normal_archive_passes(self):
        result = self.run_check({"panel.json": b"{}", "headscale/db.sqlite": b"x" * 4096,
                                 "headscale/lib/noise_private.key": b"k" * 64})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_oversized_member_is_refused_before_extraction(self):
        result = self.run_check({"panel.json": b"{}",
                                 "headscale/lib/noise_private.key": b"k" * (17 * 1024)})
        self.assertEqual(result.returncode, 1)
        self.assertIn("headscale/lib/noise_private.key", result.stderr)
        self.assertIn("до распаковки", result.stderr)

    def test_unused_members_do_not_count(self):
        # лишнее не распаковывается вовсе - и под пределы не попадает
        result = self.run_check({"panel.json": b"{}", "junk/big.bin": b"j" * (2 * 1024 * 1024)})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_db_limit_can_be_set(self):
        result = self.run_check({"panel.json": b"{}", "headscale/db.sqlite": b"x" * 10},
                                NODEROOST_RESTORE_MAX_DB_MB="0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("headscale/db.sqlite", result.stderr)


@unittest.skipUnless(sys.platform == "linux" and shutil.which("tar") and shutil.which("python3"),
                     "requires Linux tar and python3")
class TestRestoreNewerArchive(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        db = self.root / "db.sqlite"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE node(x)")
        con.commit()
        con.close()
        self.db = db.read_bytes()
        self.app = self.root / "app"
        self.app.mkdir()
        (self.app / ".env").write_text("NODEROOST_VERSION=0.29.0\n", encoding="utf-8")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        self.log = self.root / "docker.log"
        docker = bin_dir / "docker"
        docker.write_text('#!/bin/sh\necho "$*" >> "$LOG"\nexit 99\n', encoding="utf-8")
        docker.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                        LOG=str(self.log))

    def restore(self, version: str, *extra: str):
        archive = self.root / f"{version}.tar.gz"
        _archive(archive, {"panel.json": json.dumps({"version": version}).encode(),
                           "headscale/db.sqlite": self.db})
        self.log.unlink(missing_ok=True)
        return subprocess.run(["sh", str(OPS / "restore.sh"), *extra, str(archive), str(self.app)],
                              env=self.env, capture_output=True, text=True, timeout=60)

    def test_newer_archive_needs_force(self):
        result = self.restore("0.30.1")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("более новой версией", result.stdout + result.stderr)
        self.assertIn("--force", result.stdout + result.stderr)
        self.assertFalse(self.log.exists())  # до docker не дошло

        result = self.restore("0.30.1", "--force")
        self.assertNotIn("более новой версией", result.stdout + result.stderr)
        self.assertTrue(self.log.exists())  # дальше обычный путь (здесь docker - заглушка)

    def test_same_or_older_archive_passes_the_check(self):
        for version in ("0.29.0", "0.28.5", "0.9.0"):
            with self.subTest(version=version):
                result = self.restore(version)
                self.assertNotIn("более новой версией", result.stdout + result.stderr)
                self.assertTrue(self.log.exists())
