"""Хостовые скрипты, второй круг аудита 2026-12-20.

install.sh --ufw открывал только 22/tcp и отрезал SSH на другом порту.
update.sh менял .env до того, как скачаны все образы новой версии, обновлял без
свежего бэкапа и молча оставлял закрепленный в .env образ headscale. Мелочи:
перезапись работающих root-скриптов на месте, права каталога после смены
владельца, распаковка всего архива при восстановлении, тихий выход из install.sh
под pipefail, формат пропуска от прокси, вечный configtest.
"""

import asyncio
import io
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "ops"
LINUX_BASH = sys.platform == "linux" and shutil.which("bash") is not None


def _write_exe(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _install_text() -> str:
    return (OPS / "install.sh").read_text(encoding="utf-8")


def _install_defs() -> str:
    """say/ok/warn/die из install.sh - однострочные функции."""
    lines = [l for l in _install_text().splitlines()
             if re.match(r"^(say|ok|warn|die)\(\)", l)]
    assert len(lines) == 4, lines
    return "\n".join(lines)


def _install_checks() -> str:
    match = re.search(r"^is_ipv4\(\) \{.*?(?=^is_domain \"\$PANEL_DOMAIN\")",
                      _install_text(), re.S | re.M)
    assert match, "в install.sh нет проверок формата"
    return match.group(0)


def _between(text: str, start: str, end: str) -> str:
    i = text.index(start)
    j = text.index(end, i)
    return text[i:j + len(end)]


# ── п.1: --ufw открывает порты, на которых работает sshd ────────────────────

SSHD_STUB = """#!/bin/sh
[ "$1" = -T ] || exit 1
[ -n "${TEST_SSHD_PORTS:-}" ] || exit 255
for p in $TEST_SSHD_PORTS; do echo "port $p"; done
echo "permitrootlogin no"
"""
SS_STUB = """#!/bin/sh
for p in ${TEST_SS_PORTS:-}; do
    echo "LISTEN 0      128          0.0.0.0:$p        0.0.0.0:*    users:((\\"sshd\\",pid=1,fd=3))"
    echo "LISTEN 0      128             [::]:$p           [::]:*    users:((\\"sshd\\",pid=1,fd=4))"
done
echo 'LISTEN 0      4096       127.0.0.1:5432      0.0.0.0:*    users:(("postgres",pid=9,fd=5))'
"""


@unittest.skipUnless(LINUX_BASH, "requires Linux bash")
class TestUfwKeepsSsh(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        _write_exe(bin_dir / "sshd", SSHD_STUB)
        _write_exe(bin_dir / "ss", SS_STUB)
        _write_exe(bin_dir / "systemctl", "#!/bin/sh\nexit 3\n")  # ssh.socket не активен
        _write_exe(bin_dir / "ufw", '#!/bin/sh\necho "$*" >> "$TEST_UFW_LOG"\n')
        _write_exe(bin_dir / "apt-get", "#!/bin/sh\nexit 1\n")
        self.ufw_log = root / "ufw.log"
        self.env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                        TEST_UFW_LOG=str(self.ufw_log))
        section = re.search(r"^# ── 6\. Фаервол.*?(?=^# Имя, которое еще не ведет)", _install_text(),
                            re.S | re.M)
        assert section, "в install.sh нет раздела фаервола"
        self.script = f"set -euo pipefail\n{_install_defs()}\nUFW=1\n{section.group(0)}"

    def run_ufw(self, sshd_ports: str, ss_ports: str):
        result = subprocess.run(
            ["bash", "-c", self.script],
            env={**self.env, "TEST_SSHD_PORTS": sshd_ports, "TEST_SS_PORTS": ss_ports},
            capture_output=True, text=True, timeout=30,
        )
        calls = self.ufw_log.read_text(encoding="utf-8").splitlines() if self.ufw_log.exists() else []
        return result, calls

    def test_custom_ssh_port_is_allowed_before_enable(self):
        result, calls = self.run_ufw("2221", "2221 2222")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("allow 2221/tcp", calls)
        self.assertIn("allow 2222/tcp", calls)  # sshd слушает и на втором порту
        self.assertEqual(calls.count("allow 2221/tcp"), 1, calls)  # без дублей
        self.assertNotIn("allow 22/tcp", calls)
        self.assertNotIn("allow OpenSSH", calls)
        self.assertIn("--force enable", calls)
        # SSH открыт раньше, чем запрет по умолчанию и включение
        self.assertLess(calls.index("allow 2221/tcp"), calls.index("default deny incoming"))
        self.assertLess(calls.index("allow 2222/tcp"), calls.index("--force enable"))

    def test_listening_socket_is_enough_when_sshd_t_fails(self):
        result, calls = self.run_ufw("", "2221")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("allow 2221/tcp", calls)
        self.assertIn("--force enable", calls)

    def test_unknown_ssh_port_leaves_ufw_off(self):
        result, calls = self.run_ufw("", "")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls, [])  # ни правил, ни enable
        self.assertIn("ufw left untouched", result.stderr)
        self.assertIn("ufw allow <ssh port>/tcp", result.stderr)  # что сделать руками


# ── п.2, п.3, п.4, формат пропуска: ops/update.sh ───────────────────────────

ARCHIVE = "noderoost-backup-20261220-101010-123456-0123456789abcdef.tar.gz"
DEFAULT_HS = "headscale/headscale:0.29.8@sha256:" + "a" * 64

# Подставной docker: журнал вызовов вместе с версией в .env на момент вызова -
# по нему видно, что pull и бэкап идут до правки .env.
FAKE_DOCKER = """#!/bin/sh
v=$(sed -n 's/^NODEROOST_VERSION=//p' .env 2>/dev/null | tail -1)
echo "$* [env=$v]" >> "$TEST_DOCKER_LOG"
case "$*" in
    "compose pull --help")
        echo "Usage:  docker compose pull [OPTIONS] [SERVICE...]"
        if [ "${TEST_OLD_COMPOSE:-0}" != 1 ]; then
            echo "      --ignore-buildable   Ignore images that can be built"
            echo "      --policy string      Apply pull policy (missing, always)"
        fi
        echo "  -q, --quiet              Pull without printing progress information"
        exit 0 ;;
    "compose pull --quiet --policy missing --ignore-buildable")
        [ "${TEST_EXTRA_PULL:-ok}" = ok ] && exit 0
        echo "Error response from daemon: toomanyrequests: rate limit" >&2
        exit 1 ;;
    "compose ps --status running --services")
        [ "${TEST_RUNNING:-1}" = 1 ] && printf 'db\\nheadscale\\nbackend\\nfrontend\\n'
        exit 0 ;;
    *"python -m app.backup"*)
        case "${TEST_BACKUP:-ok}" in
            ok) echo "NODEROOST_BACKUP=/data/backups/ARCHIVE"
                echo "backup written" >&2
                exit 0 ;;
            absent) exit 0 ;;
            nomodule) echo "/usr/local/bin/python: No module named app.backup" >&2; exit 1 ;;
            *) echo "backup failed: OSError: [Errno 28] No space left on device" >&2; exit 1 ;;
        esac ;;
    *"pg_dump"*)
        [ "${TEST_DUMP:-ok}" = ok ] || { echo "pg_dump: error: connection to server failed" >&2; exit 1; }
        printf 'PGDMP-fake-dump'
        exit 0 ;;
    *"alembic_version"*)
        echo "0042_test_rev"
        exit 0 ;;
    "compose exec"*)
        [ "${TEST_HEALTH:-ok}" = ok ] || exit 1 ;;
esac
exit 0
""".replace("ARCHIVE", ARCHIVE)


@unittest.skipUnless(LINUX_BASH, "requires Linux bash")
class TestUpdateBeforeEnvChange(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        _write_exe(bin_dir / "docker", FAKE_DOCKER)
        (bin_dir / "sleep").symlink_to(shutil.which("true"))
        self.log = root / "docker.log"
        self.app = root / "app"
        (self.app / "ops").mkdir(parents=True)
        (self.app / "data").mkdir()
        text = (OPS / "update.sh").read_text(encoding="utf-8")
        # помощники вне каталога панели не ставим, ожидание здоровья - без 5 минут
        patched = text.replace("if mkdir -p /lib65/noderoost 2>/dev/null; then", "if false; then")
        patched = patched.replace("deadline=$((SECONDS + 300))", "deadline=$((SECONDS + 0))")
        assert patched.count("if false; then") == 1 and "SECONDS + 0" in patched
        _write_exe(self.app / "ops" / "update.sh", patched)
        _write_exe(self.app / "ops" / "data-owner.sh", "#!/bin/sh\nexit 0\n")
        _write_exe(self.app / "ops" / "ipv6-net.sh", "#!/bin/sh\nexit 0\n")
        _write_exe(self.app / "ops" / "pg-major-upgrade.sh", "#!/bin/sh\nexit 0\n")
        (self.app / "compose.yml").write_text(
            "services:\n  headscale:\n"
            f"    image: ${{NODEROOST_HEADSCALE_IMAGE:-{DEFAULT_HS}}}\n",
            encoding="utf-8",
        )
        (self.app / ".env.example").write_text("NODEROOST_VERSION=0.2.0\n", encoding="utf-8")
        self.write_env()
        self.env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                        TEST_DOCKER_LOG=str(self.log))
        for name in ("NODEROOST_UPDATE_REEXEC", "NODEROOST_UPDATE_PREV",
                     "NODEROOST_UPDATE_BUILD", "NODEROOST_UPDATE_SKIP_BACKUP"):
            self.env.pop(name, None)

    def write_env(self, extra: str = "") -> None:
        (self.app / ".env").write_text("NODEROOST_VERSION=0.1.0\n" + extra, encoding="utf-8")

    def env_text(self) -> str:
        return (self.app / ".env").read_text(encoding="utf-8")

    def run_update(self, **env):
        result = subprocess.run(["bash", str(self.app / "ops" / "update.sh")],
                                env={**self.env, **env}, capture_output=True, text=True,
                                timeout=60)
        # рабочий процесс пишет все в один журнал, он показан в stdout
        result.stderr += result.stdout
        calls = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return result, calls

    @staticmethod
    def find(calls, prefix):
        return [i for i, c in enumerate(calls) if c.startswith(prefix)]

    # п.3 и п.4: порядок
    def test_images_and_backup_come_before_env_change(self):
        result, calls = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        extra = self.find(calls, "compose pull --quiet --policy missing --ignore-buildable")
        backup = self.find(calls, "compose exec -T backend python -m app.backup")
        up = self.find(calls, "compose up -d")
        self.assertEqual(len(extra), 1, calls)
        self.assertEqual(len(backup), 1, calls)
        self.assertTrue(up, calls)
        self.assertTrue(calls[extra[0]].endswith("[env=0.1.0]"), calls)
        self.assertTrue(calls[backup[0]].endswith("[env=0.1.0]"), calls)
        self.assertTrue(calls[up[0]].endswith("[env=0.2.0]"), calls)
        self.assertLess(extra[0], backup[0])
        self.assertIn(ARCHIVE, result.stdout)

    def test_failed_extra_pull_keeps_env(self):
        result, calls = self.run_update(TEST_EXTRA_PULL="fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("toomanyrequests", result.stderr)
        self.assertIn(".env не тронуты", result.stderr)
        self.assertFalse(self.find(calls, "compose up"), calls)
        self.assertFalse(self.find(calls, "compose exec -T backend python -m app.backup"), calls)
        self.assertIn("NODEROOST_VERSION=0.1.0", self.env_text())

    def test_old_compose_without_pull_policy_keeps_working(self):
        result, calls = self.run_update(TEST_OLD_COMPOSE="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.find(calls, "compose pull --quiet --policy"), calls)
        self.assertIn("без pull --policy", result.stdout)

    def test_failed_backup_stops_before_env_change(self):
        result, calls = self.run_update(TEST_BACKUP="fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("No space left on device", result.stderr)  # причина видна
        self.assertIn("NODEROOST_UPDATE_SKIP_BACKUP=1", result.stderr)
        self.assertFalse(self.find(calls, "compose up"), calls)
        self.assertIn("NODEROOST_VERSION=0.1.0", self.env_text())

    def test_old_backend_without_backup_command_only_warns(self):
        for mode in ("absent", "nomodule"):
            with self.subTest(mode=mode):
                self.log.unlink(missing_ok=True)
                self.write_env()
                result, calls = self.run_update(TEST_BACKUP=mode)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("нет команды бэкапа", result.stderr)
                self.assertTrue(self.find(calls, "compose up -d"), calls)
                self.assertIn("NODEROOST_VERSION=0.2.0", self.env_text())

    def test_stopped_backend_and_explicit_skip_do_not_block(self):
        result, calls = self.run_update(TEST_RUNNING="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("backend не запущен", result.stderr)
        self.assertFalse(self.find(calls, "compose exec -T backend python -m app.backup"))

        self.log.unlink()
        self.write_env()
        result, calls = self.run_update(NODEROOST_UPDATE_SKIP_BACKUP="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.find(calls, "compose exec -T backend python -m app.backup"))

    def test_same_version_takes_no_backup(self):
        (self.app / ".env.example").write_text("NODEROOST_VERSION=0.1.0\n", encoding="utf-8")
        result, calls = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.find(calls, "compose exec -T backend python -m app.backup"))

    def test_rollback_hint_names_the_pre_update_archive(self):
        result, _ = self.run_update(TEST_HEALTH="fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"sudo ops/restore.sh data/backups/{ARCHIVE}", result.stderr)

    # r3: дамп Postgres перед сменой версии - старый backend на новой схеме не стартует
    def dumps(self):
        d = self.app / "data" / "pre-update"
        return sorted(p.name for p in d.glob("noderoost-db-*.dump")) if d.is_dir() else []

    def test_db_dump_before_env_change_and_in_rollback_hint(self):
        result, calls = self.run_update(TEST_HEALTH="fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        dump = self.find(calls, "compose exec -T db sh -c")
        self.assertTrue(dump, calls)
        self.assertTrue(all(calls[i].endswith("[env=0.1.0]") for i in dump), calls)
        names = self.dumps()
        self.assertEqual(len(names), 1, result.stdout)
        self.assertTrue(names[0].startswith("noderoost-db-0.1.0-"), names)
        path = self.app / "data" / "pre-update" / names[0]
        self.assertEqual(path.read_bytes(), b"PGDMP-fake-dump")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertIn("pg_restore", result.stderr)
        # схема пересоздается целиком: --clean не убрал бы таблицы новой миграции
        self.assertIn("DROP SCHEMA public CASCADE; CREATE SCHEMA public;", result.stderr)
        self.assertNotIn("--clean", result.stderr)
        self.assertIn(names[0], result.stderr)
        self.assertIn("0042_test_rev", result.stderr)  # ревизия схемы до обновления

    def test_failed_db_dump_stops_before_env_change(self):
        result, calls = self.run_update(TEST_DUMP="fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("connection to server failed", result.stderr)
        self.assertIn(".env не тронуты", result.stderr)
        self.assertFalse(self.find(calls, "compose up"), calls)
        self.assertIn("NODEROOST_VERSION=0.1.0", self.env_text())
        self.assertEqual(self.dumps(), [])
        self.assertEqual(list((self.app / "data" / "pre-update").glob("*dump*")), [])  # без .part

    def test_db_dumps_keep_last_three(self):
        d = self.app / "data" / "pre-update"
        d.mkdir(mode=0o700)
        for i in range(4):
            old = d / f"noderoost-db-0.0.{i}-20260101-00000{i}.dump"
            old.write_bytes(b"PGDMP")
            os.utime(old, (1_700_000_000 + i, 1_700_000_000 + i))
        result, _ = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        names = self.dumps()
        self.assertEqual(len(names), 3, names)
        self.assertIn("noderoost-db-0.0.3-20260101-000003.dump", names)
        self.assertIn("noderoost-db-0.0.2-20260101-000002.dump", names)

    def test_planted_dump_dir_symlink_stops_update(self):
        target = self.app.parent / "elsewhere"
        target.mkdir()
        (self.app / "data" / "pre-update").symlink_to(target)
        result, calls = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse([c for c in calls if "pg_dump" in c], calls)
        self.assertEqual(list(target.iterdir()), [])
        self.assertIn("NODEROOST_VERSION=0.1.0", self.env_text())

    def test_failed_up_after_env_change_prints_rollback(self):
        # сбой после правки .env: раньше set -e выходил молча
        fake = (self.app.parent / "bin" / "docker")
        fake.write_text(fake.read_text(encoding="utf-8").replace(
            'case "$*" in\n',
            'case "$*" in\n    "compose up -d"*) echo "boom" >&2; exit 7 ;;\n', 1), encoding="utf-8")
        result, _ = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("docker compose up -d завершился с ошибкой", result.stderr)
        # каталог без git: вернуть код нечем, остается подсказка
        self.assertIn("Автоматического отката не будет", result.stderr)
        self.assertIn("NODEROOST_VERSION=0.1.0", result.stderr)  # куда возвращать
        self.assertIn("pg_restore", result.stderr)

    def test_db_password_with_url_breaking_chars_warns(self):
        self.write_env("NODEROOST_DB_PASSWORD=p@ss/word\n")
        result, _ = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("NODEROOST_DB_PASSWORD", result.stderr)
        self.log.unlink()
        self.write_env("NODEROOST_DB_PASSWORD=0123abcdef\n")
        result, _ = self.run_update()
        self.assertNotIn("NODEROOST_DB_PASSWORD", result.stderr)

    # п.2: закрепленный образ headscale
    def test_pinned_registry_headscale_warns(self):
        self.write_env("NODEROOST_HEADSCALE_IMAGE=headscale/headscale:0.26.1\n")
        result, _ = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)  # не падаем
        self.assertIn("закреплен образ headscale: headscale/headscale:0.26.1", result.stderr)
        self.assertIn(DEFAULT_HS, result.stderr)
        self.assertIn("NODEROOST_HEADSCALE_IMAGE=headscale/headscale:0.26.1", self.env_text())

    def test_local_or_matching_headscale_does_not_warn(self):
        for line in ("NODEROOST_HEADSCALE_IMAGE=local/noderoost/headscale:0.29.8-patched\n",
                     f"NODEROOST_HEADSCALE_IMAGE={DEFAULT_HS}\n",
                     "NODEROOST_HEADSCALE_IMAGE=\n", ""):
            with self.subTest(line=line):
                self.log.unlink(missing_ok=True)
                self.write_env(line)
                result, _ = self.run_update()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("закреплен образ headscale", result.stderr)
        self.write_env("NODEROOST_HEADSCALE_IMAGE=local/noderoost/headscale:test\n")
        result, _ = self.run_update()
        self.assertIn("своего образа (local/noderoost/headscale:test)", result.stdout)

    # формат пропуска от прокси: он попадает в регулярку nginx
    def test_bad_edge_secret_stops_before_any_change(self):
        bad = "NODEROOST_EDGE_SECRET=abc.def+ghi*0123456789abcdef0123456789\n"
        self.write_env(bad)
        result, calls = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("NODEROOST_EDGE_SECRET в .env неверного формата", result.stderr)
        self.assertIn("openssl rand -hex 32", result.stderr)
        self.assertEqual(calls, [])
        self.assertEqual(self.env_text(), "NODEROOST_VERSION=0.1.0\n" + bad)

    def test_short_edge_secret_is_rejected_and_good_one_kept(self):
        self.write_env("NODEROOST_EDGE_SECRET=abc123\n")
        result, _ = self.run_update()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

        good = "Ab3" * 12
        self.write_env(f'NODEROOST_EDGE_SECRET="{good}"\n')
        result, _ = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f'NODEROOST_EDGE_SECRET="{good}"', self.env_text())


@unittest.skipUnless(LINUX_BASH, "requires Linux bash")
class TestInstallEdgeSecretCheck(unittest.TestCase):
    def run_check(self, value: str):
        block = _between(_install_text(), 'EDGE_CHECK="$(sed -n', "unset EDGE_CHECK")
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".env").write_text(f"NODEROOST_EDGE_SECRET={value}\n", encoding="utf-8")
            return subprocess.run(
                ["bash", "-c", f"set -euo pipefail\n{_install_defs()}\nDIR=/opt/noderoost\n{block}"],
                cwd=d, capture_output=True, text=True, timeout=10,
            )

    def test_format(self):
        self.assertEqual(self.run_check("0123456789abcdef" * 4).returncode, 0)
        self.assertEqual(self.run_check("").returncode, 0)  # compose.tls.yml: пусто можно
        for bad in ("short", "a" * 31, "0123456789abcdef0123456789abcdef.*",
                    "0123456789abcdef0123456789abcdef|x"):
            result = self.run_check(bad)
            self.assertEqual(result.returncode, 1, bad)
            self.assertIn("openssl rand -hex 32", result.stderr)


# ── п.6: помощники ставятся через временный файл и переименование ───────────

@unittest.skipUnless(LINUX_BASH, "requires Linux bash")
class TestPutHelper(unittest.TestCase):
    def setUp(self):
        update = (OPS / "update.sh").read_text(encoding="utf-8")
        match = re.search(r"^put_helper\(\) \{.*?^\}\n", update, re.S | re.M)
        assert match, "в update.sh нет put_helper"
        self.func = match.group(0)
        # install.sh ставит теми же правилами
        assert re.sub(r"(?m)^    ", "", self.func) in re.sub(r"(?m)^    ", "", _install_text())

    def put(self, d: Path, *cmd: str):
        return subprocess.run(
            ["bash", "-c", f'set -euo pipefail\n{self.func}\nput_helper "$@"', "_",
             str(d / "hs-apply.sh"), *cmd],
            capture_output=True, text=True, timeout=10,
        )

    def test_running_copy_is_not_rewritten_in_place(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            src = d / "src.sh"
            src.write_text("APP_DIR=/old\necho new\n", encoding="utf-8")
            dst = d / "hs-apply.sh"
            dst.write_text("echo old\n", encoding="utf-8")
            with dst.open(encoding="utf-8") as running:  # так файл держит работающий sh
                result = self.put(d, "sed", "s|^APP_DIR=.*|APP_DIR=/opt/x|", str(src))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(running.read(), "echo old\n")
            self.assertEqual(dst.read_text(encoding="utf-8"), "APP_DIR=/opt/x\necho new\n")
            self.assertEqual(stat.S_IMODE(dst.stat().st_mode), 0o755)
            self.assertEqual(sorted(p.name for p in d.iterdir()), ["hs-apply.sh", "src.sh"])

    def test_failed_command_keeps_old_copy(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            dst = d / "hs-apply.sh"
            dst.write_text("echo old\n", encoding="utf-8")
            result = self.put(d, "sed", "s/a/b/", str(d / "missing.sh"))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(dst.read_text(encoding="utf-8"), "echo old\n")
            self.assertEqual([p.name for p in d.iterdir()], ["hs-apply.sh"])  # без мусора


# ── п.7: каталог чужой службы после смены владельца без записи группе ───────

APP_UID = 10001


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0 or shutil.which("sh") is None,
                    reason="нужен root: скрипт меняет владельцев")
def test_kept_dir_loses_group_and_world_write():
    root = Path(tempfile.mkdtemp(prefix="nr-keep-dir-"))
    try:
        os.chmod(root, 0o755)
        (root / "ops").mkdir()
        shutil.copy2(OPS / "data-owner.sh", root / "ops" / "data-owner.sh")
        (root / "compose.yml").write_text("services: {}\n", encoding="utf-8")
        for d in ("data/headscale/config", "data/headscale/lib", "data/headscale/run",
                  "data/backups", "data/tailscale-pkgs", "data/postgres", "data/caddy"):
            (root / d).mkdir(parents=True)
        # каталоги, созданные бэкендом: его владелец и запись всем
        for d in ("data/postgres", "data/caddy", "data/headscale/run"):
            os.chown(root / d, APP_UID, APP_UID)
            os.chmod(root / d, 0o777)
        # симлинк администратора на другой диск: цель не трогаем
        outside = Path(tempfile.mkdtemp(prefix="nr-keep-dir-target-"))
        os.chown(outside, APP_UID, APP_UID)
        os.chmod(outside, 0o777)
        os.symlink(outside, root / "data/caddy/data")

        result = subprocess.run(["sh", str(root / "ops" / "data-owner.sh")],
                                capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stdout + result.stderr

        for d in ("data/postgres", "data/caddy", "data/headscale/run"):
            st = os.lstat(root / d)
            assert st.st_uid == 0, d
            assert not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH), (d, oct(st.st_mode))
        st = os.stat(outside)
        assert (st.st_uid, stat.S_IMODE(st.st_mode)) == (APP_UID, 0o777)
        shutil.rmtree(outside, ignore_errors=True)
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ── п.9: install.sh под pipefail не выходит молча ───────────────────────────

@unittest.skipUnless(LINUX_BASH, "requires Linux bash")
class TestInstallNoSilentExit(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}")

    def bash(self, body: str):
        return subprocess.run(["bash", "-c", f"set -euo pipefail\n{_install_defs()}\n{body}"],
                              cwd=self.root, env=self.env, capture_output=True, text=True,
                              timeout=30)

    def test_no_route_names_public_ip_option(self):
        block = re.search(
            r'^if \[ -z "\$PUBLIC_IP" \]; then\n    PUBLIC_IP="\$\(curl.*?^is_ipv4 "\$PUBLIC_IP" \|\| is_ipv6[^\n]*\n',
            _install_text(), re.S | re.M)
        assert block, "в install.sh нет определения адреса"
        _write_exe(self.bin / "curl", "#!/bin/sh\nexit 7\n")
        _write_exe(self.bin / "ip", "#!/bin/sh\necho 'RTNETLINK answers: Network is unreachable' >&2\nexit 2\n")
        result = self.bash(f'{_install_checks()}\nPUBLIC_IP=""\n{block.group(0)}')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("could not detect the public IP, pass --public-ip", result.stderr)

        _write_exe(self.bin / "ip", "#!/bin/sh\necho '1.1.1.1 via 192.0.2.1 dev eth0 src 192.0.2.10 uid 0'\n")
        result = self.bash(f'{_install_checks()}\nPUBLIC_IP=""\n{block.group(0)}echo "ip=$PUBLIC_IP"')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ip=192.0.2.10", result.stdout)

    def test_failed_api_key_command_says_so(self):
        block = _between(_install_text(),
                         "if ! grep -q '^NODEROOST_HEADSCALE_API_KEY=[^[:cntrl:]]' .env; then",
                         '    ok "key written to .env"\nfi\n')
        _write_exe(self.bin / "docker", "#!/bin/sh\necho 'service \"headscale\" is not running' >&2\nexit 1\n")
        (self.root / ".env").write_text("NODEROOST_HEADSCALE_API_KEY=\n", encoding="utf-8")
        result = self.bash(f"COMPOSE=(docker compose --env-file .env)\n{block}")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("could not create the API key", result.stderr)


# ── п.5: configtest с таймаутом, юниты с пределом, restore ждет замок не вечно ─

@unittest.skipUnless(sys.platform == "linux" and shutil.which("timeout") and shutil.which("flock"),
                     "requires Linux timeout and flock")
class TestConfigtestTimeout(unittest.TestCase):
    def test_hung_configtest_is_killed_and_removed(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            log = root / "docker.log"
            _write_exe(bin_dir / "docker", """#!/bin/sh
echo "$*" >> "$TEST_DOCKER_LOG"
case "$1 $2" in
    "compose run") exec sleep 30 ;;
esac
exit 0
""")
            app = root / "app"
            (app / "data/headscale/config").mkdir(parents=True)
            (app / "data/headscale/lib").mkdir()
            (app / "data/headscale/run").mkdir()
            (app / "compose.yml").write_text("services: {}\n", encoding="utf-8")
            (app / "data/headscale/config/config.yaml").write_text("x: 1\n", encoding="utf-8")
            (app / "data/headscale/.restart-in-progress").write_text("", encoding="utf-8")
            text = (OPS / "hs-apply.sh").read_text(encoding="utf-8")
            patched = (text.replace("/run/noderoost-hs-apply.lock", str(root / "lock"))
                           .replace("/run/noderoost-hs-apply.stamp", str(root / "stamp"))
                           .replace("timeout -k 10 120 docker", "timeout -k 1 1 docker"))
            assert patched.count(str(root)) == 2 and "timeout -k 1 1 docker" in patched
            _write_exe(root / "hs-apply.sh", patched)
            env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                       TEST_DOCKER_LOG=str(log), NODEROOST_APP=str(app),
                       NODEROOST_HS_APPLY_GAP="0")
            result = subprocess.run(["sh", str(root / "hs-apply.sh")], env=env,
                                    capture_output=True, text=True, timeout=25)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            calls = log.read_text(encoding="utf-8").splitlines()
            run = [c for c in calls if c.startswith("compose run")]
            self.assertEqual(len(run), 1, calls)
            name = re.search(r"--name (\S+)", run[0]).group(1)
            self.assertIn(f"rm -f {name}", calls)  # повисший контейнер удален
            self.assertFalse([c for c in calls if c.startswith("compose restart")], calls)


def test_oneshot_units_have_start_timeout():
    for unit in ("noderoost-hs-apply.service", "noderoost-hs-logs.service"):
        text = (OPS / unit).read_text(encoding="utf-8")
        assert re.search(r"^TimeoutStartSec=\d+min$", text, re.M), unit


def test_restore_waits_for_lock_with_limit():
    text = (OPS / "restore.sh").read_text(encoding="utf-8")
    assert "flock -w 300 9" in text
    assert not re.search(r"^flock 9$", text, re.M)


def test_every_configtest_run_has_timeout():
    for script in ("restore.sh", "hs-apply.sh"):
        # строки с переносом через \ склеиваем: команда и ее аргументы - одна строка
        joined = (OPS / script).read_text(encoding="utf-8").replace("\\\n", " ")
        runs = [l for l in joined.splitlines()
                if "docker compose run" in l and "headscale configtest" in l]
        assert runs, script
        for line in runs:
            assert re.search(r"timeout -k \d+ \d+ docker compose run .*--name ", line), line
            # timeout уводит команду в фон: чтение терминала останавливало ее навсегда
            assert "configtest </dev/null" in line, line


@unittest.skipUnless(LINUX_BASH and shutil.which("flock"), "requires Linux bash and flock")
class TestHsApply(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        _write_exe(bin_dir / "docker", '#!/bin/sh\n[ "$2" != run ] || cat\nexit 0\n')
        _write_exe(bin_dir / "sleep", '#!/bin/sh\necho "$1" >> "$SLEPT"\n')
        data = self.root / "app" / "data" / "headscale"
        (data / "config").mkdir(parents=True)
        (data / "config" / "config.yaml").write_text("server_url: x\n")
        self.flag = data / ".restart-request"
        self.flag.touch()
        (self.root / "app" / "compose.yml").write_text("services: {}\n")
        text = (OPS / "hs-apply.sh").read_text(encoding="utf-8")
        script = self.root / "hs-apply.sh"
        script.write_text(text.replace("/run/noderoost-hs-apply", str(self.root / "hs")), encoding="utf-8")
        self.command = ["sh", str(script)]
        self.env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                        NODEROOST_APP=str(self.root / "app"), SLEPT=str(self.root / "slept"))

    def test_clock_that_went_back_does_not_block_the_next_change(self):
        (self.root / "hs.stamp").write_text(str(int(time.time()) + 21600))
        subprocess.run(self.command, env=self.env, check=True, timeout=30, stdin=subprocess.DEVNULL)
        self.assertEqual((self.root / "slept").read_text().split(), ["20"])
        self.assertFalse(self.flag.exists())
        self.assertEqual((self.root / "hs.lock").stat().st_mode & 0o777, 0o600)

    def test_configtest_does_not_wait_for_the_terminal(self):
        import pty

        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe(self.command[0], self.command, self.env)
        try:
            for _ in range(200):
                done, status = os.waitpid(pid, os.WNOHANG)
                if done:
                    break
                time.sleep(0.1)
            else:
                os.killpg(pid, 9)
                self.fail("hs-apply.sh waits for the terminal")
        finally:
            os.close(fd)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)


# ── п.8: restore.sh достает из архива только нужные пути ────────────────────

@unittest.skipUnless(sys.platform == "linux" and shutil.which("tar") and shutil.which("sh"),
                     "requires Linux tar")
class TestRestoreExtractsOnlyKnownFiles(unittest.TestCase):
    def test_only_known_paths_land_on_disk(self):
        block = _between((OPS / "restore.sh").read_text(encoding="utf-8"),
                         'if ! tar -tzf "$ARCHIVE"', 'rm -f "$TMP/.list" "$TMP/.members"\n')
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            archive = root / "a.tar.gz"
            wanted = {"panel.json", "headscale/db.sqlite", "headscale/config.yaml",
                      "headscale/extra-records.json", "headscale/lib/noise_private.key",
                      "headscale/lib/derp_server_private.key"}
            extra = {"junk/big.bin", "headscale/lib/sub/x.key", "etc/cron.d/evil",
                     "headscale/other.txt", "headscale/lib/notes.txt"}
            with tarfile.open(archive, "w:gz") as tar:
                for name in sorted(wanted | extra):
                    data = name.encode()
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            out = root / "out"
            out.mkdir()
            result = subprocess.run(["sh", "-c", f"set -eu\n{block}"],
                                    env=dict(os.environ, TMP=str(out), ARCHIVE=str(archive)),
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            got = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}
            self.assertEqual(got, wanted)

            # не архив - понятная ошибка, а не сообщение gzip
            bad = root / "bad.tar.gz"
            bad.write_bytes(b"not a tarball")
            result = subprocess.run(["sh", "-c", f"set -eu\n{block}"],
                                    env=dict(os.environ, TMP=str(out), ARCHIVE=str(bad)),
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1)
            self.assertIn("не читается как архив бэкапа", result.stderr)


# ── п.4: python -m app.backup - тот же write_backup, путь в stdout ──────────

def _cli_settings(tmp_path, with_headscale_db: bool):
    from app import db, models  # noqa: F401 - регистрирует таблицы
    from app.config import Settings

    url = f"sqlite+aiosqlite:///{tmp_path.as_posix()}/cli.db"

    async def prepare():
        engine, _ = db.create_engine_and_factory(url)
        async with engine.begin() as conn:
            await conn.run_sync(db.Base.metadata.create_all)
        await engine.dispose()

    asyncio.run(prepare())
    data = tmp_path / "data"
    lib = data / "headscale" / "lib"
    lib.mkdir(parents=True)
    if with_headscale_db:
        with sqlite3.connect(lib / "db.sqlite") as conn:
            conn.execute("create table nodes (id integer)")
    return Settings(db_url=url, data_dir=str(data),
                    headscale_extra_records_path=str(tmp_path / "none.json"))


def test_backup_cli_prints_archive_path(tmp_path, monkeypatch, capsys):
    from app import backup, config

    settings = _cli_settings(tmp_path, with_headscale_db=True)
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    assert backup.main() == 0
    out = capsys.readouterr().out
    line = next(l for l in out.splitlines() if l.startswith(backup.CLI_MARKER))
    path = Path(line.removeprefix(backup.CLI_MARKER))
    assert path.parent == tmp_path / "data" / "backups"
    assert backup.is_backup_name(path.name) and path.is_file()


def test_backup_cli_fails_on_problems(tmp_path, monkeypatch, capsys):
    from app import backup, config

    settings = _cli_settings(tmp_path, with_headscale_db=False)  # без базы headscale
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    assert backup.main() == 1
    captured = capsys.readouterr()
    assert backup.CLI_MARKER not in captured.out
    assert "headscale/db.sqlite" in captured.err


# ── прочее ─────────────────────────────────────────────────────────────────

def test_env_example_does_not_pin_headscale():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert not re.search(r"^NODEROOST_HEADSCALE_IMAGE=", text, re.M)


def test_nginx_api_body_limit_covers_backend_limit():
    from app.main import _MAX_BODY

    conf = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    api = re.search(r"location /api/ \{(.*?)\n    \}", conf, re.S)
    assert api, "нет location /api/"
    size = re.search(r"client_max_body_size (\d+)m;", api.group(1))
    assert size and int(size.group(1)) * 1024 * 1024 >= _MAX_BODY
    # только для API: остальное на умолчании nginx
    assert conf.count("client_max_body_size") == 1


def test_caddy_proxy_example_is_pinned_by_digest():
    text = (ROOT / "deploy" / "caddy-proxy.example.yml").read_text(encoding="utf-8")
    assert re.search(r"image: lucaslorentz/caddy-docker-proxy:[\d.]+@sha256:[0-9a-f]{64}$", text, re.M)


def test_offsite_has_no_predictable_tmp_fallback():
    text = (OPS / "backup-offsite.sh").read_text(encoding="utf-8")
    assert "/tmp/noderoost-offsite" not in text


@unittest.skipUnless(shutil.which("bash"), "requires bash")
class TestInstallDirAndVersion(unittest.TestCase):
    def run_check(self, directory: str, version: str):
        block = _between(_install_text(), 'DIR="${DIR%/}"', "\nfi\n")
        return subprocess.run(
            ["bash", "-c", f'set -euo pipefail\n{_install_defs()}\nDIR="$1"\nVERSION="$2"\n'
                           f'{block}echo "dir=$DIR version=$VERSION"', "_", directory, version],
            capture_output=True, text=True, timeout=10,
        )

    def test_good_values(self):
        result = self.run_check("/opt/noderoost/", "v0.28.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dir=/opt/noderoost version=0.28.0", result.stdout)
        self.assertEqual(self.run_check("/srv/nr-2.test", "").returncode, 0)

    def test_bad_values(self):
        for directory in ("opt/noderoost", "/", "/opt/a b", "/opt/x|y", "/opt/x&y",
                          "/opt/../etc", "/opt/x\nY=1", ""):
            self.assertEqual(self.run_check(directory, "").returncode, 1, directory)
        for version in ("0.28.0|x", "0.28.0\nX=1", "-rc", "0.28 0", "a/b"):
            self.assertEqual(self.run_check("/opt/noderoost", version).returncode, 1, version)
