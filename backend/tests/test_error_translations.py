"""Каждый текст отказа, который видит человек, есть в английском списке фронтенда.

Сервер отвечает по-русски, переводит frontend/src/serverErrors.ts. Из 142 текстов
там было 12: в английском интерфейсе почти любой отказ приходил по-русски.
"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "backend" / "app"
CALLS = {"HTTPException", "ValueError", "UrlNotAllowed", "HeadscaleError"}
# В интерфейс не попадают: запуск процесса, командная строка, восстановление.
NOT_SHOWN = {"restore_panel.py", "backup.py", "bootstrap.py", "main.py"}
# Ответы агенту на ноде - их читает скрипт, а не человек в панели.
AGENT_ONLY = {
    "у этой ноды нет агента", "релиз агента не подписан", "подписи нет", "своя CA не создана",
    "это имя не назначено данной ноде", "CSR не может быть таким большим", "не похоже на CSR: {}",
    "нода изменилась, повторите запрос", "сертификата ещё нет",
}


def _text(node: ast.expr) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(v.value) if isinstance(v, ast.Constant) else "{}" for v in node.values)
    return ""


def _server_texts() -> dict[str, str]:
    found: dict[str, str] = {}
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(APP).as_posix()
        if rel in NOT_SHOWN:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            if getattr(node.func, "id", getattr(node.func, "attr", "")) not in CALLS:
                continue
            for arg in [*node.args, *(k.value for k in node.keywords)]:
                text = _text(arg)
                if re.search("[а-яё]", text, re.I):
                    found.setdefault(text, f"{rel}:{node.lineno}")
    return found


def test_every_refusal_has_an_english_text():
    source = (ROOT / "frontend" / "src" / "serverErrors.ts").read_text(encoding="utf-8")
    known = {
        re.sub(r"\{\w\}", "{}", m.replace("\\'", "'"))
        for m in re.findall(r"\[\s*'((?:[^'\\]|\\.)*)',", source)
    }
    texts = _server_texts()
    assert len(texts) > 100  # разбор не сломался
    # причины self-теста бэкапа уходят в ответ панели целиком
    tree = ast.parse((ROOT / "backend" / "app" / "backup.py").read_text(encoding="utf-8"))
    for func in (n for n in tree.body if getattr(n, "name", "") in ("verify_archive", "_verify_sqlite")):
        for arg in (a for call in ast.walk(func) if isinstance(call, ast.Call) for a in call.args):
            text = _text(getattr(arg, "elt", arg))
            if re.search("[а-яё]", text, re.I):
                texts[text] = "backup.py"
    missing = {t: where for t, where in texts.items() if t not in known and t not in AGENT_ONLY}
    assert not missing, "\n".join(f"{where}: {t}" for t, where in sorted(missing.items()))
