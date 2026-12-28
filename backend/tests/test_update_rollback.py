"""ops/update.sh: новая версия не поднялась - скрипт сам возвращает прежнюю.

Раньше после неудачного обновления панель оставалась лежать, а вернуть ее
предлагалось руками по подсказке: код, .env, образ базы и схема по отдельности.
"""

import contextlib
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parents[2] / "ops"
LINUX = sys.platform == "linux" and shutil.which("bash") and shutil.which("git")

# Подставной docker. Версия стека - та, с которой последний раз сделан `up -d`
# ($S/up), ревизия схемы - в $S/rev. TEST_BAD - что ломается в версии 0.2.0.
FAKE_DOCKER = r"""#!/bin/bash
S="$TEST_STATE"
v="${NODEROOST_VERSION:-$(sed -n 's/^NODEROOST_VERSION=//p' .env | tail -1)}"
echo "$* [$v]" >> "$S/log"
up="$(cat "$S/up")"
bad() { [ "$up" = 0.2.0 ] && [ "${TEST_BAD:-}" = "$1" ]; }
case "$*" in
    "compose ps --status running --services")
        printf 'db\nheadscale\nbackend\n'; bad frontend || echo frontend; exit 0 ;;
    "compose config --services") printf 'db\nheadscale\nbackend\nfrontend\n'; exit 0 ;;
    "compose config --images "*) echo "app-${!#}"; exit 0 ;;
    "compose ps -aq") echo ct-all; exit 0 ;;
    "inspect -f {{index .Config.Labels \"com.docker.compose.oneoff\"}} ct-leftover") echo True; exit 0 ;;
    "inspect -f {{index .Config.Labels \"com.docker.compose.oneoff\"}} "*) echo False; exit 0 ;;
    "inspect -f {{index .Config.Labels"*)
        n=0; if bad flap; then n=$(($(cat "$S/flap" 2>/dev/null || echo 0) + 1)); echo "$n" > "$S/flap"; fi
        printf 'db 0\nfrontend %s\n' "$n"; exit 0 ;;
    "compose ps -aq db") printf 'ct-leftover\nct-db\n'; exit 0 ;;  # первым - от убитого переноса базы
    "compose ps -aq "*) echo "ct-${!#}"; exit 0 ;;
    "inspect -f {{.Image}} ct-headscale") echo sha256:hs-old; exit 0 ;;
    "inspect -f {{.Config.Image}} ct-backend") echo "app-backend:$up"; exit 0 ;;
    "compose pull --quiet backend frontend")
        [ -z "${TEST_NOPULL:-}" ] || { echo "dial tcp: i/o timeout" >&2; exit 1; }; exit 0 ;;
    "inspect -f {{.Image}} ct-db") echo sha256:db-old; exit 0 ;;
    "image inspect -f {{.Id}} app-headscale") echo "sha256:${TEST_HS_NEW:-hs-old}"; exit 0 ;;
    "inspect -f {{.State.Status}} {{.RestartCount}} ct-backend")
        if bad crash; then echo "restarting 7"; elif bad notstarted; then echo "created 0"; else echo "running 0"; fi; exit 0 ;;
    "compose up -d")
        echo "$v" > "$S/up"
        if [ "$v" = 0.2.0 ]; then
            [ -z "${TEST_MIGRATE:-}" ] || echo "$TEST_MIGRATE" > "$S/rev"
            [ "${TEST_HS_NEW:-}" = "" ] || echo migrated > data/headscale/lib/db.sqlite
            [ "${TEST_BAD:-}" != notstarted ] || exit 1
            [ -z "${TEST_KILL:-}" ] || kill -9 "$PPID"
            [ -z "${TEST_SIGNAL:-}" ] || kill "-$TEST_SIGNAL" "$PPID"
            [ -z "${TEST_SLOW:-}" ] || { echo "stack is starting"; /bin/sleep 3; }
        elif [ "${TEST_OLD_BAD:-0}" = 1 ]; then echo 0.2.0 > "$S/up"; fi
        [ -z "${TEST_CADDY:-}" ] || { echo "port 443 is already allocated" >&2; exit 1; }
        exit 0 ;;
    "compose up -d db headscale backend frontend") [ "${TEST_CADDY:-}" != all ]; exit ;;
    *"python -m app.backup"*)
        echo "NODEROOST_BACKUP=/data/backups/noderoost-backup-20261222-101010-123456-0123456789abcdef.tar.gz"; exit 0 ;;
    *"pg_dump"*) printf 'PGDMP-fake'; exit 0 ;;
    *"pg_isready"*) exit 0 ;;
    *"alembic_version"*)
        if [ -n "${TEST_NOREV:-}" ] && [ ! -e "$S/asked" ]; then touch "$S/asked"; exit 1; fi
        cat "$S/rev"; exit 0 ;;
    "compose exec -T db pg_restore -f -")
        [ "$(cat)" = PGDMP-fake ] && [ "${TEST_RESTORE:-ok}" = ok ] || { echo "pg_restore: error" >&2; exit 1; }
        echo "-- schema from the dump"; exit 0 ;;
    *"psql -X -q -v ON_ERROR_STOP=1"*)
        cat > "$S/sql"; grep -q '^COMMIT;$' "$S/sql" && echo rev1 > "$S/rev"; exit 0 ;;
    *"python -c"*) if bad crash || bad notstarted || bad silent; then exit 1; fi; exit 0 ;;
esac
exit 0
"""


# Время в именах копий - до секунды, а с подставным sleep два обновления подряд
# укладывались в одну, и вторая копия падала на готовом каталоге. Здесь каждый
# такой вызов на секунду позже прошлого.
FAKE_DATE = """#!/bin/sh
case "$*" in
  *+%Y%m%d-%H%M%S*)
    n=$(($(cat "$TEST_STATE/clock" 2>/dev/null || echo "$(/bin/date +%s)") + 1))
    echo "$n" > "$TEST_STATE/clock"
    exec /bin/date -d "@$n" "$@" ;;
esac
exec /bin/date "$@"
"""


@unittest.skipUnless(LINUX, "requires Linux bash and git")
class TestUpdateRollback(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.state = root / "state"
        self.state.mkdir()
        (self.state / "up").write_text("0.1.0\n")
        (self.state / "rev").write_text("rev1\n")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name, text in (("docker", FAKE_DOCKER), ("date", FAKE_DATE), ("sleep", "#!/bin/sh\nexit 0\n")):
            (bin_dir / name).write_text(text, encoding="utf-8")
            (bin_dir / name).chmod(0o755)
        self.env = dict(
            os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            TEST_STATE=str(self.state), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
            GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid",
        )
        for name in ("NODEROOST_UPDATE_REEXEC", "NODEROOST_UPDATE_PREV", "NODEROOST_VERSION",
                     "NODEROOST_UPDATE_BUILD", "NODEROOST_UPDATE_SKIP_BACKUP"):
            self.env.pop(name, None)
        self.origin = root / "origin"
        (self.origin / "ops").mkdir(parents=True)
        text = (OPS / "update.sh").read_text(encoding="utf-8")
        text = text.replace("if mkdir -p /lib65/noderoost 2>/dev/null; then", "if false; then")
        text = text.replace("/run/noderoost-hs-apply.lock", str(root / "hs.lock"))
        text = text.replace("/run/noderoost-update-", str(root / "update-"))
        # не секунда: на медленном раннере она проходила раньше первой проверки
        text = text.replace("deadline=$((SECONDS + 300))", "deadline=$((SECONDS + 4))")
        # запасной путь без отдельного процесса (нет setsid)
        text = text.replace("command -v setsid", '[ -z "${TEST_INLINE:-}" ] && command -v setsid')
        for name, body in (("update.sh", text), ("data-owner.sh", "#!/bin/sh\n"),
                           ("ipv6-net.sh", "#!/bin/sh\n"),
                           ("pg-major-upgrade.sh", self.pg_helper())):
            (self.origin / "ops" / name).write_text(body, encoding="utf-8")
            (self.origin / "ops" / name).chmod(0o755)
        (self.origin / "compose.yml").write_text("services: {}\n")
        (self.origin / ".gitignore").write_text(".env\ndata/\n")
        self.git(self.origin, "init", "-q", "-b", "main")
        for version in ("0.1.0", "0.2.0"):
            (self.origin / ".env.example").write_text(f"NODEROOST_VERSION={version}\n")
            self.git(self.origin, "add", "-A")
            self.git(self.origin, "commit", "-q", "-m", version)
            self.git(self.origin, "tag", f"v{version}")
        self.app = root / "app"
        self.git(root, "clone", "-q", str(self.origin), str(self.app))
        self.git(self.app, "checkout", "-q", "--detach", "v0.1.0")
        (self.app / ".env").write_text("NODEROOST_VERSION=0.1.0\nCOMPOSE_FILE=compose.yml\n")
        self.lib = self.app / "data" / "headscale" / "lib"
        self.lib.mkdir(parents=True)
        (self.lib / "db.sqlite").write_text("nodes before")

    @staticmethod
    def pg_helper() -> str:
        # переход на новый мажор «создает» кластер 19 рядом с 18
        return ('#!/bin/sh\n[ -n "${TEST_PG:-}" ] || exit 0\n'
                'mkdir -p data/postgres/18/docker data/postgres/19/docker\n'
                'echo 18 > data/postgres/18/docker/PG_VERSION\n'
                'echo 19 > data/postgres/19/docker/PG_VERSION\n'
                'printf "18\\n19\\n" > "$NODEROOST_PG_UPGRADE_RESULT"\n')

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True, text=True,
                              capture_output=True, timeout=30).stdout.strip()

    def update(self, **env):
        # Исполнитель CI может сам игнорировать HUP (как nohup), а сигнал,
        # который игнорировался до запуска, bash не перехватывает.
        result = subprocess.run(["bash", str(self.app / "ops" / "update.sh")],
                                env={**self.env, **env}, capture_output=True, text=True, timeout=60,
                                preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL))
        result.stderr += result.stdout  # рабочий процесс пишет все в один журнал
        return result, (self.state / "log").read_text(encoding="utf-8").splitlines()

    def version(self) -> str:
        return (self.app / ".env").read_text(encoding="utf-8").splitlines()[0]

    def assert_rolled_back(self, result):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("панель снова работает на версии 0.1.0", result.stderr)
        self.assertNotIn("ГОТОВО", result.stdout)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.1.0")
        self.assertEqual(self.git(self.app, "describe", "--tags", "--exact-match"), "v0.1.0")
        self.assertEqual((self.state / "up").read_text().strip(), "0.1.0")
        self.assertEqual((self.state / "rev").read_text().strip(), "rev1")

    def test_good_release_is_kept(self):
        result, calls = self.update(TEST_MIGRATE="rev2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ГОТОВО", result.stdout)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.2.0")
        self.assertFalse([c for c in calls if "stop" in c], calls)

    def test_shallow_clone_of_the_old_installer_is_updated(self):
        """Установщик до 0.39: main впереди тега, теги - обрезанные корни."""
        import shutil

        self.git(self.origin, "checkout", "-q", "-B", "main", "v0.1.0")
        self.git(self.origin, "commit", "-q", "--allow-empty", "-m", "after 0.1.0")
        self.git(self.origin, "tag", "-d", "v0.2.0")
        kept = self.app.with_name("kept")
        kept.mkdir()
        for name in (".env", "data"):
            shutil.move(self.app / name, kept / name)
        shutil.rmtree(self.app)
        url = self.origin.as_uri()
        self.git(self.origin.parent, "clone", "-q", "--depth", "1", url, str(self.app))
        self.git(self.app, "fetch", "-q", "--tags", "--force", "--depth", "1", "origin")
        self.git(self.app, "checkout", "-q", "v0.1.0")
        for name in (".env", "data"):
            shutil.move(kept / name, self.app / name)
        (self.origin / ".env.example").write_text("NODEROOST_VERSION=0.2.0\n")
        self.git(self.origin, "commit", "-qam", "0.2.0")
        self.git(self.origin, "tag", "v0.2.0")
        result, _ = self.update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.2.0")

    def test_crashing_release_without_migration_keeps_the_data(self):
        for bad in ("crash", "silent", "frontend"):
            with self.subTest(bad=bad):
                (self.state / "log").unlink(missing_ok=True)
                result, calls = self.update(TEST_BAD=bad)
                self.assert_rolled_back(result)
                self.assertFalse((self.state / "sql").exists())
                # прежний образ базы - по метке, без пересборки
                self.assertIn("tag sha256:db-old app-db-rollback", " | ".join(calls))
                self.assertTrue([c for c in calls if c.startswith("tag app-db-rollback app-db ")], calls)
                log = self.app / "data" / "pre-update" / "failed-update.log"
                self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_migrated_schema_comes_back_from_the_dump_in_one_transaction(self):
        result, calls = self.update(TEST_BAD="crash", TEST_MIGRATE="rev2")
        self.assert_rolled_back(result)
        sql = (self.state / "sql").read_text(encoding="utf-8").splitlines()
        self.assertEqual((sql[0], sql[-1]), ("BEGIN;", "COMMIT;"))
        self.assertIn("DROP SCHEMA public CASCADE;", sql)
        stop = next(i for i, c in enumerate(calls) if c.startswith("compose stop frontend backend"))
        load = next(i for i, c in enumerate(calls) if "pg_restore" in c)
        self.assertLess(stop, load)

    def test_failed_load_never_commits_and_prints_the_manual_way(self):
        result, _ = self.update(TEST_BAD="crash", TEST_MIGRATE="rev2", TEST_RESTORE="fail")
        self.assertEqual(result.returncode, 1)
        self.assertIn("откат не удался, шаг: возврат базы панели", result.stderr)
        self.assertIn("Ручной откат", result.stderr)
        self.assertNotIn("COMMIT;", (self.state / "sql").read_text(encoding="utf-8"))

    def test_backend_that_never_started_is_not_waited_for(self):
        result, _ = self.update(TEST_BAD="notstarted")
        self.assert_rolled_back(result)
        self.assertIn("backend не запущен", result.stderr)

    def test_headscale_database_returns_only_when_its_version_changed(self):
        result, calls = self.update(TEST_BAD="crash", TEST_HS_NEW="hs-new")
        self.assert_rolled_back(result)
        self.assertEqual((self.lib / "db.sqlite").read_text(), "nodes before")
        snaps = list((self.app / "data" / "pre-update").glob("headscale-db-0.1.0-*"))
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0].stat().st_mode & 0o777, 0o700)

        (self.state / "log").unlink()
        result, calls = self.update(TEST_BAD="crash")
        self.assert_rolled_back(result)
        self.assertFalse([c for c in calls if "stop headscale" in c], calls)

    def test_failed_headscale_copy_rolls_back_before_the_new_version_starts(self):
        cp = self.state.parent / "bin" / "cp"
        cp.write_text("#!/bin/sh\nexit 1\n")
        cp.chmod(0o755)
        result, calls = self.update(TEST_HS_NEW="hs-new")
        self.assertEqual(result.returncode, 1)
        self.assertIn("панель снова работает на версии 0.1.0", result.stderr)
        self.assertEqual((self.lib / "db.sqlite").read_text(), "nodes before")
        self.assertFalse([c for c in calls if c == "compose up -d [0.2.0]"], calls)

    def test_headscale_database_is_copied_even_without_automatic_rollback(self):
        result, _ = self.update(TEST_BAD="crash", TEST_HS_NEW="hs-new", NODEROOST_UPDATE_NO_ROLLBACK="1")
        self.assertEqual(result.returncode, 1)
        snap, = (self.app / "data" / "pre-update").glob("headscale-db-0.1.0-*")
        self.assertEqual((snap / "db.sqlite").read_text(), "nodes before")
        self.assertIn(f"cp -a {snap}/db.sqlite*", result.stderr)

    # По тесту на сигнал: имя копии базы headscale - время с точностью до секунды,
    # и второй прогон в ту же секунду откатывался из-за mkdir, а не из-за сигнала.
    def interrupted(self, name: str, reason: str):
        result, _ = self.update(TEST_INLINE="1", TEST_SIGNAL=name, TEST_HS_NEW="hs-new", TEST_MIGRATE="rev2")
        if name == "HUP":  # терминала больше нет, ход отката - в файле
            log = self.app / "data" / "pre-update" / "update-interrupted.log"
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            result.stderr += log.read_text(encoding="utf-8")
        self.assert_rolled_back(result)
        self.assertIn(f"Причина: {reason}.", result.stderr)
        self.assertEqual((self.lib / "db.sqlite").read_text(), "nodes before")

    def test_update_interrupted_by_ctrl_c_goes_back(self):
        self.interrupted("INT", "Обновление прервано")

    def test_update_interrupted_by_term_goes_back(self):
        self.interrupted("TERM", "Обновление прервано")

    def test_update_cut_off_by_a_lost_terminal_goes_back(self):
        self.interrupted("HUP", "Соединение с терминалом потеряно")

    # --- запуск из терминала: работает отдельный процесс, терминал только показывает ---

    def terminal(self, **env):
        import pty

        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe("bash", ["bash", str(self.app / "ops" / "update.sh")],
                       {**self.env, "TEST_SLOW": "1", **env})
        self.addCleanup(self.close, fd)
        return pid, fd

    @staticmethod
    def close(fd):
        with contextlib.suppress(OSError):
            os.close(fd)

    def read(self, fd, until: str = "") -> str:
        out, deadline = b"", time.monotonic() + 40
        while time.monotonic() < deadline and not (until and until in out.decode("utf-8", "ignore")):
            if not select.select([fd], [], [], 1)[0]:
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        return out.decode("utf-8", "ignore").replace("\r\n", "\n")

    def log_with(self, text: str) -> str:
        log = self.app / "data" / "pre-update" / "update.log"
        for _ in range(400):
            body = log.read_text(encoding="utf-8")
            if text in body:
                return body
            time.sleep(0.1)
        self.fail(body)

    def test_terminal_shows_the_whole_update(self):
        pid, fd = self.terminal()
        out = self.read(fd)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 0, out)
        self.assertIn("ГОТОВО", out)
        self.assertEqual(out.count("забираю свежий код"), 1)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.2.0")
        log = self.app / "data" / "pre-update" / "update.log"
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_update_goes_on_when_the_terminal_is_lost(self):
        pid, fd = self.terminal()
        self.read(fd, "stack is starting")
        # второй запуск рядом с идущим обновлением не говорит «готово»
        second = subprocess.run(["bash", str(self.app / "ops" / "update.sh")], env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(second.returncode, 1, second.stdout)
        self.assertIn("уже идет", second.stderr)
        os.close(fd)
        os.waitpid(pid, 0)
        self.log_with("ГОТОВО")
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.2.0")
        self.assertEqual((self.state / "up").read_text().strip(), "0.2.0")

    def test_ctrl_c_in_the_terminal_rolls_back_once(self):
        pid, fd = self.terminal(TEST_MIGRATE="rev2")
        out = self.read(fd, "stack is starting")
        os.write(fd, b"\x03")
        out += self.read(fd, "возвращаю версию")
        os.write(fd, b"\x03\x03")  # нетерпеливый второй раз откат не ломает
        out += self.read(fd)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 1, out)
        self.assertIn("Причина: Обновление прервано.", out)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.1.0")
        self.assertEqual((self.state / "up").read_text().strip(), "0.1.0")
        self.assertEqual((self.state / "rev").read_text().strip(), "rev1")

    def test_rollback_after_a_lost_terminal_keeps_the_code_readable(self):
        self.interrupted("HUP", "Соединение с терминалом потеряно")
        self.assertEqual((self.app / ".env.example").stat().st_mode & 0o044, 0o044)

    def test_lost_connection_without_a_terminal_does_not_stop_the_rollback(self):
        # ssh host 'sudo ops/update.sh': обрыв виден только при записи в закрытый канал
        proc = subprocess.Popen(["bash", str(self.app / "ops" / "update.sh")], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                env={**self.env, "TEST_SLOW": "1", "TEST_BAD": "crash", "TEST_MIGRATE": "rev2"})
        for line in proc.stdout:
            if "stack is starting" in line:
                break
        proc.stdout.close()
        self.log_with("панель снова работает на версии 0.1.0")
        proc.wait(timeout=30)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.1.0")
        self.assertEqual((self.state / "rev").read_text().strip(), "rev1")

    def test_stop_before_env_change_puts_the_code_and_the_db_image_back(self):
        part = self.app / "data" / "pre-update" / ".noderoost-db-0.1.0-1.dump.part"
        part.parent.mkdir(mode=0o700)
        part.touch()
        result, calls = self.update(TEST_NOPULL="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn(".env не тронуты", result.stderr)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.1.0")
        self.assertEqual(self.git(self.app, "describe", "--tags", "--exact-match"), "v0.1.0")
        self.assertTrue([c for c in calls if c.startswith("tag app-db-rollback app-db ")], calls)
        result, _ = self.update()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.2.0")
        self.assertFalse(part.exists())
        self.assertFalse((part.parent / "update.state").exists())

    def test_quotes_and_windows_newlines_in_env_do_not_turn_the_rollback_off(self):
        for value in ('"0.1.0"\n', "0.1.0\r\n"):
            with self.subTest(value=value):
                (self.app / ".env").write_bytes(f"NODEROOST_VERSION={value}COMPOSE_FILE=compose.yml\n".encode())
                result, _ = self.update(TEST_BAD="crash")
                self.assert_rolled_back(result)

    def killed(self, **env):
        result, _ = self.update(TEST_KILL="1", TEST_MIGRATE="rev2", TEST_HS_NEW="hs-new", **env)
        self.assertEqual(result.returncode, 137, result.stdout)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.2.0")
        self.assertEqual((self.lib / "db.sqlite").read_text(), "migrated\n")

    def test_killed_update_remembers_where_it_started(self):
        self.killed()
        result, _ = self.update(TEST_BAD="crash", TEST_MIGRATE="rev2", TEST_HS_NEW="hs-new")
        self.assertIn("прошлое обновление с 0.1.0 на 0.2.0 оборвалось", result.stdout)
        self.assert_rolled_back(result)
        self.assertEqual((self.lib / "db.sqlite").read_text(), "nodes before")
        saved = self.app / "data" / "pre-update"
        self.assertEqual(len(list(saved.glob("*.dump"))), 1)  # дамп новой схемы не снимался
        self.assertFalse((saved / "update.state").exists())

    def test_killed_update_that_works_anyway_is_kept(self):
        self.killed()
        result, _ = self.update(TEST_MIGRATE="rev2", TEST_HS_NEW="hs-new")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("оборвалось", result.stdout)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.2.0")
        self.assertFalse((self.app / "data" / "pre-update" / "update.state").exists())

    def test_killed_update_with_a_broken_frontend_is_rolled_back(self):
        for bad in ("frontend", "flap"):
            with self.subTest(bad=bad):
                self.killed()
                result, _ = self.update(TEST_BAD=bad, TEST_MIGRATE="rev2", TEST_HS_NEW="hs-new")
                self.assertIn("оборвалось", result.stdout)
                self.assert_rolled_back(result)

    def test_repeat_after_a_kill_keeps_the_new_database_image(self):
        # .env уже новый: прежний образ базы под ним поднял бы старый кластер
        self.killed()
        (self.state / "log").write_text("")
        result, calls = self.update(TEST_BAD="crash", TEST_NOPULL="1")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertFalse([c for c in calls if c.startswith("tag app-db-rollback app-db ")], calls)

    def test_old_record_of_a_killed_update_is_ignored(self):
        self.killed()
        state = self.app / "data" / "pre-update" / "update.state"
        os.utime(state, (time.time() - 90000,) * 2)
        result, _ = self.update(TEST_BAD="crash")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("оборвалось", result.stdout)
        self.assertNotIn("снова работает", result.stdout)

    def test_a_git_failure_is_not_called_local_changes(self):
        (self.app / ".git" / "index").write_bytes(b"broken")
        result = subprocess.run(["bash", str(self.app / "ops" / "update.sh")], env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertIn("git не смог проверить", result.stderr)
        self.assertNotIn("незакоммиченные", result.stdout + result.stderr)

    def test_service_that_was_down_before_does_not_cancel_a_good_update(self):
        result, _ = self.update(TEST_CADDY="only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("запустились не все сервисы", result.stderr)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.2.0")

    def test_restarting_service_is_not_taken_for_a_working_one(self):
        result, _ = self.update(TEST_BAD="flap")
        self.assert_rolled_back(result)
        self.assertIn("запускаются и падают", result.stderr)

    def test_unknown_schema_revision_does_not_spoil_a_good_restore(self):
        result, _ = self.update(TEST_BAD="crash", TEST_MIGRATE="rev2", TEST_NOREV="1")
        self.assert_rolled_back(result)

    def test_own_commits_survive_the_rollback(self):
        self.git(self.app, "checkout", "-q", "main")
        self.git(self.app, "reset", "-q", "--hard", "v0.1.0")
        (self.app / "Caddyfile").write_text("own proxy\n")
        self.git(self.app, "add", "-A")
        self.git(self.app, "commit", "-q", "-m", "own proxy")
        own = self.git(self.app, "rev-parse", "HEAD")
        self.git(self.app, "merge", "-q", "--no-edit", "v0.2.0")
        merged = self.git(self.app, "rev-parse", "HEAD")
        result, _ = self.update(TEST_BAD="crash")
        self.assertIn("панель снова работает на версии 0.1.0", result.stderr)
        self.assertEqual(self.git(self.app, "rev-parse", "main"), own)
        self.assertEqual((self.app / "Caddyfile").read_text(), "own proxy\n")
        saved = self.git(self.app, "for-each-ref", "--format=%(objectname)", "refs/heads/before-rollback-*")
        self.assertEqual(saved, merged)

    def test_new_postgres_cluster_is_dropped_and_the_old_one_kept(self):
        result, _ = self.update(TEST_BAD="crash", TEST_PG="1")
        self.assert_rolled_back(result)
        pg = self.app / "data" / "postgres"
        self.assertEqual([p.name for p in pg.iterdir()], ["18"])
        self.assertFalse((self.state / "sql").exists())

    def test_branch_install_goes_back_on_its_branch(self):
        self.git(self.app, "checkout", "-q", "main")
        self.git(self.app, "reset", "-q", "--hard", "v0.1.0")
        result, _ = self.update(TEST_BAD="crash")
        self.assert_rolled_back(result)
        self.assertEqual(self.git(self.app, "symbolic-ref", "--short", "HEAD"), "main")
        # следующий запуск снова видит новую версию и проходит
        result, _ = self.update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.version(), "NODEROOST_VERSION=0.2.0")

    def test_code_pulled_by_hand_before_the_update_goes_back_to_the_tag(self):
        self.git(self.app, "checkout", "-q", "--detach", "v0.2.0")
        result, _ = self.update(TEST_BAD="crash")
        self.assert_rolled_back(result)

    def test_no_rollback_when_asked_or_when_it_cannot_help(self):
        cases = (
            ({"NODEROOST_UPDATE_NO_ROLLBACK": "1"}, "NODEROOST_UPDATE_NO_ROLLBACK=1"),
            ({"NODEROOST_UPDATE_SKIP_BACKUP": "1", "TEST_MIGRATE": "rev2"}, "дампа перед обновлением нет"),
        )
        for env, reason in cases:
            with self.subTest(reason=reason):
                (self.app / ".env").write_text("NODEROOST_VERSION=0.1.0\n")
                self.git(self.app, "checkout", "-q", "--detach", "v0.1.0")
                (self.state / "up").write_text("0.1.0\n")
                (self.state / "rev").write_text("rev1\n")
                result, _ = self.update(TEST_BAD="crash", **env)
                self.assertEqual(result.returncode, 1)
                self.assertIn("Автоматического отката не будет", result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertIn("Ручной откат", result.stderr)
                self.assertEqual(self.version(), "NODEROOST_VERSION=0.2.0")

    def test_panel_that_was_down_before_is_not_rolled_back(self):
        (self.state / "up").write_text("0.2.0\n")  # не отвечала и до обновления
        result, _ = self.update(TEST_BAD="crash")
        self.assertEqual(result.returncode, 1)
        self.assertIn("не отвечала и до обновления", result.stderr)

    def test_old_version_that_does_not_start_either_is_reported(self):
        result, _ = self.update(TEST_BAD="crash", TEST_OLD_BAD="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("откат не удался, шаг: запуск версии 0.1.0", result.stderr)
        self.assertIn("Ручной откат", result.stderr)
