"""ops/pg-major-upgrade.sh: переход базы панели на новый мажор Postgres.

Образ Postgres 18+ хранит кластер в data/postgres/<мажор>/docker, и контейнер
нового мажора рядом со старым кластером не стартует. Простая смена образа в
deploy/postgres/Dockerfile оставляла обновленную панель без базы. Помощник
переносит данные дампом в новый кластер, сверяет строки и одним переименованием
делает его рабочим; старый кластер остается путем назад.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "ops"
LINUX_BASH = sys.platform == "linux" and shutil.which("bash") is not None

# Подставной docker. Старый сервер - сервис db (compose exec), новый - временный
# контейнер (docker exec). `compose run -d ... -e PGDATA=...` «инициализирует»
# кластер: создает каталог с PG_VERSION, как это делает initdb в образе.
FAKE_DOCKER = r"""#!/bin/bash
echo "$*" >> "$TEST_DOCKER_LOG"
case "$*" in
    "compose config --images db")
        [ "${TEST_OLD_COMPOSE:-0}" = 1 ] && { echo "unknown flag: --images" >&2; exit 1; }
        echo "app-db"; exit 0 ;;
    "image inspect -f {{range .Config.Env}}{{println .}}{{end}} app-db")
        printf 'PATH=/usr/bin\nPG_MAJOR=%s\nPG_VERSION=%s.0\n' "${TEST_IMAGE_MAJOR:-19}" "${TEST_IMAGE_MAJOR:-19}"; exit 0 ;;
    "compose run --rm --no-deps -T --entrypoint printenv db PG_MAJOR")
        echo "${TEST_IMAGE_MAJOR:-19}"; exit 0 ;;
    "compose ps --status running --services")
        printf '%s' "${TEST_RUNNING-db
headscale
backend
frontend
}"; exit 0 ;;
    "compose start backend") exit "${TEST_BACKEND_START:-0}" ;;
    "compose start db")
        [ "${TEST_NO_DB_CONTAINER:-0}" = 1 ] && { echo "no container found for project" >&2; exit 1; }
        exit 0 ;;
    "compose exec -T db sh -c"*"pg_isready"*) exit 0 ;;
    "compose exec -T db sh -c"*"printenv PG_MAJOR") echo "${TEST_RUN_MAJOR:-18}"; exit 0 ;;
    "compose exec -T db sh -c"*"pg_dump"*)
        [ "${TEST_DUMP:-ok}" = ok ] || { echo "pg_dump: error: connection lost" >&2; exit 1; }
        printf 'PGDMP-fake'; exit 0 ;;
    "compose exec -T db sh -c"*"psql -X -q -tA"*)
        cat >/dev/null; printf 'public.alembic_version=1\npublic.nodes=3\n'; exit 0 ;;
    "compose exec -T db sh -c"*"alembic_version"*) echo "0042_rev"; exit 0 ;;
    "compose run -d --no-deps --name "*)
        pgdata=$(printf '%s\n' "$@" | sed -n 's|^PGDATA=/var/lib/postgresql/||p')
        mkdir -p "data/postgres/$pgdata"
        echo "${TEST_IMAGE_MAJOR:-19}" > "data/postgres/$pgdata/PG_VERSION"
        touch "$TEST_STATE.ct"
        exit 0 ;;
    "exec -i "*"pg_isready -h 127.0.0.1"*) exit 0 ;;
    "inspect -f {{.State.Running}} "*) echo true; exit 0 ;;
    "inspect -f {{.State.ExitCode}} "*) echo 0; exit 0 ;;
    "inspect "*) [ -e "$TEST_STATE.ct" ]; exit ;;
    "exec -i "*"printenv PG_MAJOR") echo "${TEST_IMAGE_MAJOR:-19}"; exit 0 ;;
    "exec -i "*"pg_restore"*)
        cat > "$TEST_STATE.restored"
        [ -z "${TEST_SIGNAL:-}" ] || { kill "-$TEST_SIGNAL" "$PPID"; exit 0; }
        [ "${TEST_RESTORE:-ok}" = ok ] || { echo "pg_restore: error: could not execute query" >&2; exit 1; }
        exit 0 ;;
    "exec -i "*"vacuumdb"*) exit 0 ;;
    "exec -i "*"psql -X -q -tA"*)
        cat >/dev/null
        printf 'public.alembic_version=1\npublic.nodes=%s\n' "${TEST_NEW_NODES:-3}"; exit 0 ;;
    "exec -i "*"alembic_version"*) echo "0042_rev"; exit 0 ;;
    "rm -f "*|"rm "*) rm -f "$TEST_STATE.ct"; exit 0 ;;
esac
exit 0
"""


def _write_exe(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


@unittest.skipUnless(LINUX_BASH, "requires Linux bash")
class TestPgMajorUpgrade(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        _write_exe(self.bin / "docker", FAKE_DOCKER)
        self.log = root / "docker.log"
        self.result = root / "result"
        self.app = root / "app"
        (self.app / "ops").mkdir(parents=True)
        shutil.copy(OPS / "pg-major-upgrade.sh", self.app / "ops" / "pg-major-upgrade.sh")
        self.pg = self.app / "data" / "postgres"
        self.pg.mkdir(parents=True)
        self.env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                        TEST_DOCKER_LOG=str(self.log), TEST_STATE=str(root / "state"),
                        NODEROOST_PG_UPGRADE_RESULT=str(self.result))

    def cluster(self, major: str) -> Path:
        d = self.pg / major / "docker"
        d.mkdir(parents=True)
        (d / "PG_VERSION").write_text(f"{major}\n", encoding="utf-8")
        (d / "base").write_text("old data", encoding="utf-8")
        return d

    def run_helper(self, **env):
        result = subprocess.run(["bash", str(self.app / "ops" / "pg-major-upgrade.sh")],
                                cwd=self.app, env={**self.env, **env},
                                capture_output=True, text=True, timeout=60)
        calls = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return result, calls

    @staticmethod
    def first(calls, needle):
        return next(i for i, c in enumerate(calls) if needle in c)

    def assert_untouched_old(self):
        self.assertEqual((self.pg / "18" / "docker" / "base").read_text(encoding="utf-8"), "old data")
        self.assertFalse((self.pg / "19").exists())
        self.assertFalse((self.pg / ".nr-upgrade-19").exists())
        self.assertFalse(self.result.exists() and self.result.read_text().strip())

    def test_fresh_install_does_nothing(self):
        result, calls = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])

    def test_same_major_does_nothing(self):
        self.cluster("19")
        result, calls = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse([c for c in calls if "stop" in c or "pg_dump" in c], calls)
        # версия - из окружения образа, без контейнера в сети панели
        self.assertFalse([c for c in calls if c.startswith("compose run")], calls)

    def test_old_compose_reads_major_from_a_one_off_container(self):
        self.cluster("18")
        result, calls = self.run_helper(TEST_OLD_COMPOSE="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("compose run --rm --no-deps -T --entrypoint printenv db PG_MAJOR", calls)
        self.assertTrue((self.pg / "19" / "docker" / "PG_VERSION").exists())

    def test_moves_data_to_new_cluster_and_keeps_old(self):
        self.cluster("18")
        result, calls = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.pg / "19" / "docker" / "PG_VERSION").read_text().strip(), "19")
        marker = (self.pg / "19" / "NODEROOST_UPGRADED_FROM").read_text(encoding="utf-8")
        self.assertIn("from=18", marker)
        self.assertFalse((self.pg / ".nr-upgrade-19").exists())
        self.assertEqual((self.pg / "18" / "docker" / "base").read_text(encoding="utf-8"), "old data")
        self.assertEqual(self.result.read_text().split(), ["18", "19"])
        # дамп снят при остановленном backend, новый сервер - после остановки старого
        stop_backend = self.first(calls, "compose stop backend")
        dump = self.first(calls, "pg_dump")
        stop_db = self.first(calls, "compose stop db")
        run = self.first(calls, "compose run -d")
        self.assertLess(stop_backend, dump)
        self.assertLess(dump, stop_db)
        self.assertLess(stop_db, run)
        self.assertIn("PGDATA=/var/lib/postgresql/.nr-upgrade-19/docker", calls[run])
        dumps = list((self.app / "data" / "pre-update").glob("noderoost-db-pg18-to-pg19-*.dump"))
        self.assertEqual(len(dumps), 1)
        self.assertEqual(dumps[0].read_bytes(), b"PGDMP-fake")
        self.assertEqual(dumps[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(Path(self.env["TEST_STATE"] + ".restored").read_bytes(), b"PGDMP-fake")
        self.assertIn("sudo rm -rf", result.stdout)
        # штатная остановка временного сервера и без лишних контейнеров
        self.assertTrue(any(c.startswith("stop -t ") for c in calls), calls)
        self.assertFalse(Path(self.env["TEST_STATE"] + ".ct").exists())

    def test_failed_restore_rolls_back(self):
        self.cluster("18")
        result, calls = self.run_helper(TEST_RESTORE="fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("pg_restore", result.stderr)
        self.assertIn("осталась на Postgres 18", result.stderr)
        self.assert_untouched_old()
        restore = self.first(calls, "pg_restore")
        tail = calls[restore:]
        self.assertTrue(any(c.startswith("rm -f ") for c in tail), tail)
        self.assertIn("compose start db", tail)
        self.assertIn("compose start backend", tail)

    def test_panel_that_did_not_start_is_not_called_running(self):
        self.cluster("18")
        _write_exe(self.bin / "sleep", "#!/bin/sh\n")
        result, calls = self.run_helper(TEST_RESTORE="fail", TEST_BACKEND_START="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Панель НЕ запустилась", result.stderr)
        self.assertEqual(calls.count("compose start backend"), 3)

    def test_interrupted_transfer_starts_the_stopped_services(self):
        """Ctrl+C или обрыв SSH: ERR на них не срабатывает, панель оставалась лежать."""
        for name in ("INT", "TERM", "HUP"):
            with self.subTest(signal=name):
                shutil.rmtree(self.pg / "18", ignore_errors=True)
                self.log.unlink(missing_ok=True)
                self.cluster("18")
                result = subprocess.run(
                    ["env", "--default-signal=HUP,INT", "bash",
                     str(self.app / "ops" / "pg-major-upgrade.sh")],
                    cwd=self.app, env={**self.env, "TEST_SIGNAL": name},
                    capture_output=True, text=True, timeout=60)
                calls = self.log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Перенос базы прерван", result.stderr)
                self.assert_untouched_old()
                tail = calls[self.first(calls, "pg_restore"):]
                self.assertIn("compose start db", tail)
                self.assertIn("compose start backend", tail)

    def test_row_count_mismatch_rolls_back(self):
        self.cluster("18")
        result, _ = self.run_helper(TEST_NEW_NODES="2")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("не совпали", result.stderr)
        self.assertIn("public.nodes=2", result.stderr)
        self.assert_untouched_old()

    def test_failed_dump_leaves_old_running(self):
        self.cluster("18")
        result, calls = self.run_helper(TEST_DUMP="fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assert_untouched_old()
        self.assertFalse([c for c in calls if c.startswith("compose run -d")], calls)
        self.assertIn("compose start backend", calls)
        self.assertEqual(list((self.app / "data" / "pre-update").iterdir()), [])  # без .part

    def test_not_enough_space_stops_before_anything(self):
        self.cluster("18")
        _write_exe(self.bin / "df", "#!/bin/sh\necho 'Filesystem 1024-blocks Used Available Capacity Mounted'\n"
                                    "echo '/dev/x 1000000 999000 1000 99% /'\n")
        result, calls = self.run_helper()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("свободного места", result.stderr)
        self.assertFalse([c for c in calls if "stop" in c or "pg_dump" in c], calls)
        self.assert_untouched_old()

    def test_no_old_container_fails_cleanly(self):
        self.cluster("18")
        result, calls = self.run_helper(TEST_RUNNING="", TEST_NO_DB_CONTAINER="1")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("контейнера прежней версии нет", result.stderr)
        self.assertFalse([c for c in calls if "pg_dump" in c], calls)
        self.assert_untouched_old()

    def test_db_on_wrong_major_refuses(self):
        self.cluster("18")
        result, calls = self.run_helper(TEST_RUN_MAJOR="19")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse([c for c in calls if "pg_dump" in c], calls)
        self.assert_untouched_old()

    def test_leftovers_of_a_plain_image_switch_are_cleared(self):
        # git pull && docker compose up -d: образ 19 создал пустой 19/docker и упал
        self.cluster("18")
        (self.pg / "19" / "docker").mkdir(parents=True)
        (self.pg / ".nr-upgrade-19" / "docker").mkdir(parents=True)  # прерванный запуск
        (self.pg / ".nr-upgrade-19" / "docker" / "junk").write_text("x")
        result, _ = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.pg / "19" / "NODEROOST_UPGRADED_FROM").exists())
        self.assertFalse((self.pg / "19" / "docker" / "junk").exists())

    def test_non_empty_target_without_cluster_stops(self):
        self.cluster("18")
        (self.pg / "19").mkdir()
        (self.pg / "19" / "something").write_text("x")
        result, calls = self.run_helper()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse([c for c in calls if "stop" in c], calls)
        self.assertTrue((self.pg / "19" / "something").exists())

    def test_old_cluster_used_after_upgrade_stops(self):
        # перенесли на 19, откатились на прежнюю версию, она писала в 18
        self.cluster("18")
        self.cluster("19")
        marker = self.pg / "19" / "NODEROOST_UPGRADED_FROM"
        marker.write_text("from=18\n", encoding="utf-8")
        opts = self.pg / "18" / "docker" / "postmaster.opts"
        opts.write_text("postgres\n", encoding="utf-8")
        os.utime(marker, (1_700_000_000, 1_700_000_000))
        os.utime(opts, (1_700_000_100, 1_700_000_100))
        result, _ = self.run_helper()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("запускался после переноса", result.stderr)
        # кластер 18 не запускали после переноса - только напоминание про старый каталог
        os.utime(opts, (1_699_999_900, 1_699_999_900))
        result, _ = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("sudo rm -rf", result.stderr)

    def test_image_older_than_cluster_refuses(self):
        self.cluster("19")
        result, _ = self.run_helper(TEST_IMAGE_MAJOR="18")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        # а прежний кластер на месте - это откат, образ поднимется на нем
        self.cluster("18")
        result, _ = self.run_helper(TEST_IMAGE_MAJOR="18")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class TestUpdateCallsPgUpgrade(unittest.TestCase):
    def test_runs_after_dump_and_before_env_change(self):
        text = (OPS / "update.sh").read_text(encoding="utf-8")
        call = text.index("bash ops/pg-major-upgrade.sh")
        self.assertLess(text.index("exec pg_dump -U"), call)
        self.assertLess(call, text.index('sed -i "s|^NODEROOST_VERSION=.*'))
        self.assertLess(call, text.index("bash ops/ipv6-net.sh"))
        # не пропускается вместе с бэкапом
        block = text[text.rindex("\nfi\n", 0, call):call]
        self.assertNotIn("UPDATE_SKIP_BACKUP:-0", block)

    def test_db_image_is_postgres_19(self):
        text = (ROOT / "deploy" / "postgres" / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^FROM postgres:19\.\d+-alpine[\d.]+@sha256:[0-9a-f]{64}$")
