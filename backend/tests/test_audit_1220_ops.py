"""Хостовые скрипты после аудита 2026-12-20.

ops/update.sh: при сбое реестра (сеть, 429) раньше молча собирал релизные
образы на сервере, а после `up -d` печатал «ГОТОВО», даже если backend крутился
в рестартах на упавшей миграции. ops/install.sh: домены, список адресов, ответ
api.ipify.org и API-ключ без проверки шли в sed и .env.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parents[2] / "ops"

# Подставной docker: журнал вызовов, исход pull и проверки здоровья из окружения.
FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "$TEST_DOCKER_LOG"
case "$1 $2" in
    "compose pull")
        case "${TEST_PULL:-ok}" in
            ok) exit 0 ;;
            missing) echo "Error response from daemon: manifest unknown" >&2; exit 1 ;;
            *) echo "Error response from daemon: toomanyrequests: rate limit" >&2; exit 1 ;;
        esac ;;
    "compose exec")
        [ "${TEST_HEALTH:-ok}" = ok ] || exit 1 ;;
esac
exit 0
"""


@unittest.skipUnless(sys.platform == "linux" and shutil.which("bash"), "requires Linux bash")
class TestUpdateRegistryAndHealth(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(FAKE_DOCKER, encoding="utf-8")
        (bin_dir / "docker").chmod(0o755)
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
        (self.app / "ops" / "update.sh").write_text(patched, encoding="utf-8")
        (self.app / "ops" / "data-owner.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.app / "ops" / "data-owner.sh").chmod(0o755)
        (self.app / "ops" / "ipv6-net.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.app / "ops" / "pg-major-upgrade.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.app / "compose.yml").write_text("services: {}\n", encoding="utf-8")
        (self.app / ".env.example").write_text("NODEROOST_VERSION=0.2.0\n", encoding="utf-8")
        (self.app / ".env").write_text("NODEROOST_VERSION=0.1.0\n", encoding="utf-8")
        self.env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                        TEST_DOCKER_LOG=str(self.log))
        for name in ("NODEROOST_UPDATE_REEXEC", "NODEROOST_UPDATE_PREV", "NODEROOST_UPDATE_BUILD"):
            self.env.pop(name, None)

    def run_update(self, **env):
        result = subprocess.run(["bash", str(self.app / "ops" / "update.sh")],
                                env={**self.env, **env}, capture_output=True, text=True,
                                timeout=60)
        result.stderr += result.stdout  # рабочий процесс пишет все в один журнал
        calls = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return result, calls

    def version(self) -> str:
        return (self.app / ".env").read_text(encoding="utf-8")

    def test_registry_failure_stops_without_local_build(self):
        result, calls = self.run_update(TEST_PULL="network")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("toomanyrequests", result.stderr)  # причина видна
        self.assertFalse([c for c in calls if c.startswith("compose build")], calls)
        self.assertNotIn("compose up -d", calls)
        self.assertIn("NODEROOST_VERSION=0.1.0", self.version())

    def test_missing_release_images_are_built_locally(self):
        result, calls = self.run_update(TEST_PULL="missing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("собираю на месте", result.stdout)  # по этой строке судит стенд
        self.assertIn("compose build", calls)

    def test_explicit_local_build_skips_the_registry(self):
        result, calls = self.run_update(TEST_PULL="network", NODEROOST_UPDATE_BUILD="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse([c for c in calls if c.startswith("compose pull")], calls)
        self.assertIn("compose build", calls)

    def test_unhealthy_backend_fails_with_rollback_hint(self):
        result, calls = self.run_update(TEST_HEALTH="fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn(">> ГОТОВО", result.stdout)
        self.assertIn("обновление НЕ завершено", result.stderr)
        self.assertIn("NODEROOST_VERSION=0.1.0", result.stderr)  # прежняя версия для отката
        self.assertIn("compose logs --tail 30 backend", calls)

    def test_healthy_backend_finishes(self):
        result, _ = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(">> ГОТОВО", result.stdout)


def _install_checks() -> str:
    text = (OPS / "install.sh").read_text(encoding="utf-8")
    match = re.search(r"^is_ipv4\(\) \{.*?(?=^is_domain \"\$PANEL_DOMAIN\")", text, re.S | re.M)
    assert match, "в install.sh нет проверок формата"
    return match.group(0)


@unittest.skipUnless(shutil.which("bash"), "requires bash")
class TestInstallValueChecks(unittest.TestCase):
    def check(self, func: str, value: str) -> bool:
        result = subprocess.run(["bash", "-c", f'{_install_checks()}\n{func} "$1"', "_", value],
                                capture_output=True, text=True, timeout=10)
        return result.returncode == 0

    def test_ipv4(self):
        for good in ("192.0.2.10", "0.0.0.0", "255.255.255.255"):
            self.assertTrue(self.check("is_ipv4", good), good)
        for bad in ("256.1.1.1", "1.2.3", "08.1.1.1", "1.2.3.4\nX=1", "1.2.3.4|", "<html>", ""):
            self.assertFalse(self.check("is_ipv4", bad), bad)

    def test_ipv6(self):
        for good in ("::", "::1", "2001:db8::10"):
            self.assertTrue(self.check("is_ipv6", good), good)
        for bad in ("2001", "2001:db8::1|x", "fe80::1%eth0", ""):
            self.assertFalse(self.check("is_ipv6", bad), bad)

    def test_domain(self):
        for good in ("panel.example.com", "hs.stand.example.invalid", "xn--d1acufc.xn--p1ai"):
            self.assertTrue(self.check("is_domain", good), good)
        for bad in ("localhost", "-a.example.com", "a..example.com", "a.example.com|x",
                    "a.example.com&", "a.example.com\nNODEROOST_X=1", "a b.com", ""):
            self.assertFalse(self.check("is_domain", bad), bad)


class HostScriptPortability(unittest.TestCase):
    """install из uutils coreutils (Ubuntu 26.04 по умолчанию) не принимает
    числовые -o/-g, если такого пользователя или группы нет в /etc/passwd и
    /etc/group: restore.sh падал на `install -g 10001` и бэкап не
    восстанавливался. Владельца ставит отдельный chown, он числа принимает."""

    def test_no_install_with_owner_flags(self):
        bad = []
        for script in sorted(OPS.glob("*.sh")):
            for n, line in enumerate(script.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0]
                if re.search(r"\binstall\b[^|;&]*\s-[og]\s", code):
                    bad.append(f"{script.name}:{n}: {line.strip()}")
        self.assertEqual(bad, [])
