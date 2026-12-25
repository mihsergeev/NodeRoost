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
