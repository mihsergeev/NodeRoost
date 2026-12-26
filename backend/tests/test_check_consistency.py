"""ops/check-consistency.py - сверка подписи агента тем ключом, что идет в узлы."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
FILES = (
    "ops/check-consistency.py",
    "backend/pyproject.toml",
    "frontend/package.json",
    "frontend/package-lock.json",
    ".env.example",
    "agent-signing/noderoost-agent.pub",
    "agent-signing/_signing.py",
    "agent-signing/keygen.py",
    "agent-signing/release.py",
    "CHANGELOG.md",
    "CHANGELOG.ru.md",
)


def _copy(tmp: Path) -> None:
    for rel in FILES:
        if not (REPO / rel).exists():
            pytest.skip(f"нет {rel} в рабочем дереве")
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, tmp / rel)
    shutil.copytree(
        REPO / "backend" / "app", tmp / "backend" / "app",
        ignore=shutil.ignore_patterns("__pycache__"),
    )


def _run(tmp: Path, *args: str, script: str = "ops/check-consistency.py") -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(tmp / script), *args], cwd=tmp, input="",
        env={**os.environ, "NODEROOST_SIGN_PASSPHRASE": "synthetic-test"},
        capture_output=True, text=True, encoding="utf-8", check=False,
    )


def test_repository_passes(tmp_path):
    _copy(tmp_path)
    result = _run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_node_key_must_match_the_signing_key(tmp_path):
    """Регрессия: подпись сверялась с agent-signing/noderoost-agent.pub, а в узлы
    вшивается agent_dist/agent.pub. Подмена одного agent_dist/agent.pub проходила
    CI - и новые узлы получали ключ, владелец которого обновлял бы на них агента."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    _copy(tmp_path)
    stranger = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    (tmp_path / "backend" / "app" / "agent_dist" / "agent.pub").write_bytes(stranger)
    result = _run(tmp_path)
    assert result.returncode == 1
    assert "agent_dist/agent.pub" in result.stdout


def test_own_build_signs_the_same_script_with_its_key(tmp_path):
    """По инструкции «своя сборка» подписать агента было нельзя: «скрипт не менялся»."""
    _copy(tmp_path)
    made = _run(tmp_path, script="agent-signing/keygen.py")
    assert made.returncode == 0, made.stdout + made.stderr
    assert _run(tmp_path).returncode == 1  # ключ свой, подпись еще прежняя
    now = json.loads((tmp_path / "backend/app/agent_dist/manifest.json").read_text())["release"]
    signed = _run(tmp_path, str(now + 1), script="agent-signing/release.py")
    assert signed.returncode == 0, signed.stdout + signed.stderr
    assert _run(tmp_path).returncode == 0
    # а своим же ключом тот же скрипт второй раз подписывать незачем
    again = _run(tmp_path, str(now + 2), script="agent-signing/release.py")
    assert again.returncode == 1 and "не менялся" in again.stderr


def test_only_a_released_commit_is_published(tmp_path):
    """Образы выходят по тегу: чужой номер перезаписал бы образы другого релиза."""
    if not shutil.which("git"):
        pytest.skip("нужен git")
    _copy(tmp_path)

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
                       cwd=tmp_path, check=True, capture_output=True)

    from app.config import Settings
    version = Settings.model_fields["version"].default
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "one")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert _run(tmp_path, "--tag", f"v{version}").returncode == 0
    assert "не про эту версию" in _run(tmp_path, "--tag", "v0.0.1").stdout
    git("commit", "-qm", "two", "--allow-empty")
    assert "нет в main" in _run(tmp_path, "--tag", f"v{version}").stdout


def test_policy_change_fits_the_proxy_timeout():
    """nginx отвечал 504 через 60 с, а правка в большой сети применялась."""
    import re

    from app.hs_client import POLICY_TIMEOUT
    conf = (REPO / "frontend/nginx.conf").read_text(encoding="utf-8")
    api = conf.split("location /api/ {", 1)[1].split("}", 1)[0]
    assert int(re.search(r"proxy_read_timeout (\d+)s;", api)[1]) >= 6 * POLICY_TIMEOUT
