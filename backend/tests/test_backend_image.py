"""Образ backend: пакеты без исправления у Debian убираются последним шагом от root.

perl-base (Critical в Module::Load) и утилиты util-linux приложению не нужны:
backend не запускает внешних программ. Удаление должно идти после всех шагов,
которым они могут понадобиться (apt, useradd), и до перехода на uid 10001.
"""

import re
import unittest
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"
REMOVED = ("perl-base", "util-linux", "mount", "login", "bsdutils")


class BackendImageTest(unittest.TestCase):
    def setUp(self):
        text = DOCKERFILE.read_text(encoding="utf-8")
        # инструкции целиком: продолжения строк склеиваем, комментарии убираем
        text = re.sub(r"\\\n", " ", text)
        self.steps = [l.strip() for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]

    def _index(self, needle):
        found = [i for i, s in enumerate(self.steps) if needle in s]
        self.assertTrue(found, needle)
        return found

    def test_purge_runs_last_as_root(self):
        purge = self._index("dpkg --purge")
        self.assertEqual(len(purge), 1)
        purge = purge[0]
        for needle in ("apt-get", "useradd", "pip install"):
            self.assertLess(max(self._index(needle)), purge, needle)
        self.assertLess(purge, self._index("USER 10001")[0])

    def test_purge_list(self):
        step = self.steps[self._index("dpkg --purge")[0]]
        for pkg in REMOVED:
            self.assertRegex(step, rf"(?<![\w-]){re.escape(pkg)}(?![\w-])", pkg)
        self.assertNotIn("--force-depends", step)
        self.assertNotIn("libuuid1", step)  # модуль uuid
        self.assertIn("dpkg --audit", step)


if __name__ == "__main__":
    unittest.main()
