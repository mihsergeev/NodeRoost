"""Импорт panel.json (из бэкапа) обратно в БД панели (Postgres): app_settings +
users. Файлы headscale (db.sqlite/config/ключи) кладёт на место хостовый
ops/restore.sh — у бэкенда нет доступа к их рестарту by design.

Запуск (внутри backend-образа, БД должна быть доступна):
    python -m app.restore_panel /path/to/panel.json
    python -m app.restore_panel - < panel.json

Идемпотентен: upsert по ключу настройки и по имени пользователя. Существующие
настройки/юзеры, которых нет в бэкапе, НЕ удаляются (безопасно для частичного
восстановления). Счётчик TOTP сбрасывается только при смене секрета."""

import asyncio
import base64
import ipaddress
import json
import logging
import re
import socket
import sys
import time
from pathlib import Path

from sqlalchemy import delete, select

from app import ca
from app.config import get_settings
from app.db import create_engine_and_factory
from app.models import AppSetting, Certificate, TrustedDevice, User
from app.urlguard import UrlNotAllowed, is_public_ip, parse_outbound_url

log = logging.getLogger("noderoost.restore")

# Тот же шаблон, что у TsVersionIn: версия подставляется в скрипты подключения,
# которые нода выполняет от root.
_TS_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
# Поля алертов, которые API проверяет моделью AlertConfigIn: значения уходят и
# в файл пульса, который построчно читает хостовый сторож от root.
_ALERT_TEXT_FIELDS = ("telegram_token", "telegram_chat", "telegram_api", "webhook")
# Ссылки подключения живут не дольше часа, а внутри лежит готовый shell-скрипт,
# который нода выполняет от root. Из архива их не берем: к моменту
# восстановления они все равно протухли, а подложенная запись была бы кодом.
# Тип по приглашению ждет ключ, которого после восстановления тоже уже нет.
# Отметки «об этом уже сообщили» - о той машине и том дне: в первом удачном после
# сбоя архиве лежит «о сбое сообщили», и следующий сбой прошел бы молча.
_SKIPPED_KEYS = frozenset({
    "join_scripts", "alerts_backup_failed", "alerts_agents_silent", "alerts_hs_down",
    "enroll_kinds", "enroll_names", "enroll_roles",
})


def _sanitize_setting(key: str, value: str) -> str | None:
    """Настройки из архива проходят те же проверки, что и при сохранении в UI.

    Архив — файл: его может подсунуть тот, кто добрался до каталога бэкапов или до
    offsite-репозитория. Без проверки восстановление вписывало бы в конфиг алертов
    произвольный адрес, а по нему потом ходит и панель, и хостовый watchdog под
    root — то есть внутренние адреса запрашивались бы от их имени (SSRF). Проверка
    синхронная и офлайновая: резолв здесь недоступен, поэтому отсекаем схему и
    литеральные приватные/локальные адреса. При сохранении в UI и каждой
    отправке имена также проходят проверку DNS.

    None - запись из архива не восстанавливаем (текущее значение остается).
    """
    if key in _SKIPPED_KEYS:
        log.warning("настройка %s из архива пропущена", key)
        return None
    if key == "tailscale_version":
        version = (value or "").strip()
        if version and not (len(version) <= 20 and _TS_VERSION_RE.fullmatch(version)):
            log.warning("tailscale_version из архива отброшена: неверный формат")
            return None
        return value
    if key == "node_agent":
        return _sanitize_agents(value)
    if key == "dns_records":
        return _sanitize_dns_records(value)
    if key == "backup":
        return _sanitize_backup(value)
    if key != "alerts":
        return value
    try:
        data = json.loads(value or "{}")
    except (ValueError, TypeError):
        raise ValueError("Неверный формат настроек alerts в panel.json") from None
    if not isinstance(data, dict):
        raise ValueError("Неверный формат настроек alerts в panel.json")
    from app.schemas import AlertConfigIn  # тяжелый импорт - только при восстановлении

    for field in _ALERT_TEXT_FIELDS:
        if field not in data:
            continue
        try:
            AlertConfigIn.model_validate({field: data[field]})
        except ValueError:
            log.warning("поле %s настроек алертов из архива отброшено", field)
            data[field] = ""
    for field in ("webhook", "telegram_api"):
        url = str(data.get(field) or "")
        if url and not _looks_public(url):
            data[field] = ""  # молча не оставляем: пусть админ задаст заново
    return json.dumps(data, ensure_ascii=False)


def _sanitize_agents(value: str) -> str:
    """Желаемое состояние агентов уходит нодам построчно key=value, и агент
    применяет его от root. Формат проверяем так же строго, как формат
    передачи: маршрут - сеть без пробелов, use_exit - IP. Политику (широкие
    сети, адреса меша) не перепроверяем: правила могли быть мягче в старых
    версиях, и восстановление не должно молча снимать рабочие маршруты."""
    try:
        data = json.loads(value or "{}")
    except (ValueError, TypeError):
        raise ValueError("Неверный формат настроек node_agent в panel.json") from None
    if not isinstance(data, dict) or any(not isinstance(v, dict) for v in data.values()):
        raise ValueError("Неверный формат настроек node_agent в panel.json")
    for node_id, cfg in data.items():
        routes = cfg.get("routes")
        if routes is not None:
            kept = [r for r in routes if _is_network(r)] if isinstance(routes, list) else []
            if kept != routes:
                log.warning("неверные маршруты агента ноды %r из архива отброшены", node_id)
                cfg["routes"] = kept
        use_exit = cfg.get("use_exit")
        if use_exit is not None and not (use_exit == "" or _is_address(use_exit)):
            log.warning("use_exit агента ноды %r из архива отброшен", node_id)
            cfg.pop("use_exit")
        token = cfg.get("token")
        if token is not None and not (
            isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token)
        ):
            log.warning("токен агента ноды %r из архива отброшен", node_id)
            cfg.pop("token")
        if "update" in cfg and type(cfg["update"]) is not int:
            cfg.pop("update")  # заказ обновления - номер релиза
    return json.dumps(data, ensure_ascii=False)


def _sanitize_dns_records(value: str) -> str:
    """Имена раздаются нодам (строка cert= агенту, файл записей headscale):
    запись из архива проходит ту же модель, что и в API, неверная отбрасывается."""
    from app.schemas import DnsRecordIn  # тяжелый импорт - только при восстановлении

    try:
        data = json.loads(value or "[]")
    except (ValueError, TypeError):
        raise ValueError("Неверный формат настроек dns_records в panel.json") from None
    if not isinstance(data, list):
        raise ValueError("Неверный формат настроек dns_records в panel.json")
    kept = []
    for record in data:
        try:
            fields = {k: record[k] for k in DnsRecordIn.model_fields if k in record}
            if type(fields.get("node_id")) is int:
                fields["node_id"] = str(fields["node_id"])  # старые записи
            checked = DnsRecordIn.model_validate(fields)
        except (ValueError, TypeError, KeyError):
            log.warning("DNS-запись из архива отброшена: неверный формат")
            continue
        kept.append(checked.model_dump())
    return json.dumps(kept, ensure_ascii=False)


def _sanitize_backup(value: str) -> str | None:
    """Настройки автобэкапа из архива - через ту же модель, что в API.

    keep=0 или строка вместо числа из подложенного архива при следующей
    ротации стирали бы все прежние архивы, а битое значение роняло цикл
    автобэкапа. Негодную запись не восстанавливаем: остается текущая."""
    from app.schemas import BackupConfig  # тяжелый импорт - только при восстановлении

    try:
        data = json.loads(value or "{}")
        if not isinstance(data, dict):
            raise ValueError
        # Лишние поля (из будущих версий) не повод отбрасывать всю запись.
        fields = {k: data[k] for k in BackupConfig.model_fields if k in data}
        checked = BackupConfig.model_validate(fields)
    except (ValueError, TypeError):
        log.warning("настройки автобэкапа из архива отброшены: неверный формат")
        return None
    # Только поля, что были в архиве: отсутствующее берется из env, как раньше.
    return json.dumps(checked.model_dump(include=set(fields)))


def _sanitize_ca(rows: list[dict]) -> list[dict]:
    """Корень CA ставится на новые машины скриптом подключения от root. Пару
    сертификат/ключ из архива берем только целиком и только если это
    действительно CA с ключом от него; иначе текущий корень остается."""
    from app.ca import CA_CERT, CA_KEY, valid_pair

    values = {row["key"]: row.get("value", "") for row in rows if row["key"] in (CA_CERT, CA_KEY)}
    if not values:
        return rows
    if valid_pair(values.get(CA_CERT, ""), values.get(CA_KEY, "")):
        return rows
    log.warning("корень CA из архива отброшен: неполная или неверная пара сертификат/ключ")
    return [row for row in rows if row["key"] not in (CA_CERT, CA_KEY)]


def _is_network(value: object) -> bool:
    if not isinstance(value, str) or not value or any(c.isspace() or c == "," for c in value):
        return False
    try:
        ipaddress.ip_network(value, strict=False)
    except ValueError:
        return False
    return True


def _is_address(value: object) -> bool:
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _looks_public(url: str) -> bool:
    try:
        _, host, _ = parse_outbound_url(url)
    except UrlNotAllowed:
        return False
    host = host.rstrip(".")
    if host in ("localhost",) or host.endswith(".localhost") or host.endswith(".internal"):
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        try:
            # curl и libc допускают также короткие и шестнадцатеричные IPv4.
            addr = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return True  # DNS проверяется перед исходящим соединением
    return is_public_ip(str(addr))


def _read_panel_dump(path: str) -> dict:
    data = json.load(sys.stdin) if path == "-" else json.loads(Path(path).read_bytes())
    if not isinstance(data, dict):
        raise ValueError("panel.json должен содержать объект")
    for name, fields in (("app_settings", ("key", "value")),
                         ("users", ("username", "password_hash"))):
        rows = data.get(name, [])
        if not isinstance(rows, list) or any(
            not isinstance(row, dict)
            or any(not isinstance(row.get(field, ""), str) for field in fields)
            or not row.get(fields[0])
            or (name == "users" and not row.get(fields[1]))
            for row in rows
        ):
            raise ValueError(f"Неверный формат записей {name} в panel.json")
        if len({row[fields[0]] for row in rows}) != len(rows):
            raise ValueError(f"Повторяющиеся записи {name} в panel.json")
    kept_settings = []
    for row in data.get("app_settings", []):
        value = _sanitize_setting(row["key"], row.get("value", ""))
        if value is not None:
            row["value"] = value
            kept_settings.append(row)
    if "app_settings" in data:
        data["app_settings"] = _sanitize_ca(kept_settings)
    for user in data.get("users", []):
        enabled = user.get("totp_enabled", False)
        secret = user.get("totp_secret", "")
        version = user.get("token_version", 0)
        if (
            type(enabled) is not bool or not isinstance(secret, str) or len(secret) > 64
            or type(version) is not int or not 0 <= version < 2**31 - 1
            or len(user["username"]) > 64 or len(user["password_hash"]) > 128
        ):
            raise ValueError("Неверный формат учетной записи в panel.json")
        if enabled:
            try:
                key = base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))
            except ValueError:
                key = b""
            if not key:
                raise ValueError("В panel.json включена 2FA без действительного секрета")
    return data


def _next_token_version(*known: int) -> int:
    """Версия токенов после восстановления: ни один прежний токен не подойдет.

    Шага вверх мало: в пустой базе не видно версий, выданных уже после бэкапа,
    и отозванный токен с такой версией ожил бы. Обычно версия растет на единицу
    при смене пароля, поэтому число минут с 1970 года заведомо больше.
    """
    return max(*known, int(time.time() // 60)) + 1


async def restore_panel(path: str) -> dict:
    data = _read_panel_dump(path)
    settings = get_settings()
    engine, Session = create_engine_and_factory(settings.db_url)
    try:
        async with Session() as session:
            for row in data.get("app_settings", []):
                value = row["value"]
                existing = await session.get(AppSetting, row["key"])
                if row["key"] == ca.CA_CERT and (
                    existing is None or existing.value != value
                ):
                    # Корень сменился, а в архиве сертификатов имен нет. Прежние
                    # подписаны другим корнем: ноды поставят корень из архива, и
                    # HTTPS по именам не откроется до планового продления.
                    await session.execute(delete(Certificate))
                if existing is not None:
                    existing.value = value
                else:
                    session.add(AppSetting(key=row["key"], value=value))
            for u in data.get("users", []):
                enabled = u.get("totp_enabled", False)
                secret = u.get("totp_secret", "")
                existing = await session.scalar(
                    select(User).where(User.username == u["username"])
                )
                if existing is not None:
                    credentials_changed = existing.password_hash != u["password_hash"]
                    existing.password_hash = u["password_hash"]
                    # Архив без 2FA не должен стереть секрет действующего фактора.
                    if enabled or not existing.totp_enabled:
                        credentials_changed |= (existing.totp_enabled != enabled
                                                or existing.totp_secret != secret)
                        if existing.totp_secret != secret:
                            existing.totp_last_counter = 0
                        existing.totp_secret = secret
                        existing.totp_enabled = enabled
                    if credentials_changed:
                        await session.execute(delete(TrustedDevice).where(
                            TrustedDevice.username == u["username"]
                        ))
                    existing.token_version = _next_token_version(
                        existing.token_version, u.get("token_version", 0)
                    )
                else:
                    session.add(
                        User(
                            username=u["username"],
                            password_hash=u["password_hash"],
                            totp_secret=secret,
                            totp_enabled=enabled,
                            token_version=_next_token_version(u.get("token_version", 0)),
                        )
                    )
            await session.commit()
    finally:
        await engine.dispose()
    return {
        "settings": len(data.get("app_settings", [])),
        "users": len(data.get("users", [])),
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("path", help="panel.json or - for stdin")
    args = parser.parse_args()
    if args.check:
        _read_panel_dump(args.path)
    else:
        res = asyncio.run(restore_panel(args.path))
        print(f"restored: {res['settings']} настроек, {res['users']} юзеров")
