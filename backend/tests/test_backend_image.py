"""Образ backend: Alpine по digest, исправления базы, колеса только из lock.

В базе Debian оставались High без исправления у дистрибутива (glibc, libstdc++,
sqlite, libacl), поэтому образ на Alpine. Права на data/ даются через группу
10001 (ops/data-owner.sh): uid и gid пользователя образа менять нельзя.
"""

import re
import unittest
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


class BackendImageTest(unittest.TestCase):
    def setUp(self):
        text = DOCKERFILE.read_text(encoding="utf-8")
        text = re.sub(r"\\\n", " ", text)  # продолжения строк - в одну инструкцию
        self.steps = [l.strip() for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]

    def _step(self, needle):
        found = [i for i, s in enumerate(self.steps) if needle in s]
        self.assertEqual(len(found), 1, needle)
        return found[0]

    def test_alpine_base_pinned_by_digest(self):
        base = self.steps[self._step("FROM ")]
        self.assertRegex(base, r"^FROM python:[\d.]+-alpine[\d.]+@sha256:[0-9a-f]{64}$")

    def test_base_fixes_applied_first(self):
        self.assertIn("apk upgrade --no-cache", self.steps[self._step("apk upgrade")])
        self.assertLess(self._step("apk upgrade"), self._step("pip install"))

    def test_only_locked_wheels(self):
        pip = self.steps[self._step("pip install")]
        for flag in ("--require-hashes", "--only-binary=:all:", "-r requirements.lock"):
            self.assertIn(flag, pip)

    def test_user_keeps_uid_and_gid_10001(self):
        self.assertIn("addgroup -S -g 10001 noderoost", self.steps[self._step("addgroup")])
        user = self.steps[self._step("adduser")]
        self.assertIn("-u 10001", user)
        self.assertIn("-G noderoost", user)
        self.assertGreater(self._step("USER 10001"), self._step("adduser"))
        self.assertGreater(self._step("USER 10001"), self._step("compileall"))

    def test_musl_wheels_are_imported_at_build(self):
        smoke = self.steps[self._step("compileall")]
        for mod in ("sqlite3", "asyncpg", "bcrypt", "cryptography", "greenlet", "app.main"):
            self.assertIn(mod, smoke)


if __name__ == "__main__":
    unittest.main()
