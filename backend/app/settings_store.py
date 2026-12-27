"""Хранилище редактируемых настроек панели (в БД, поверх env-дефолтов)."""

import asyncio
import hmac
import ipaddress
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from functools import wraps

from anyio import CancelScope
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import AppSetting

ALERTS_KEY = "alerts"
BACKUP_KEY = "backup"
ACL_RULES_KEY = "acl_rules"
NODE_META_KEY = "node_meta"  # {node_id: {"description": "..."}}
TS_VERSION_KEY = "tailscale_version"  # пиновая версия клиента (override env)
COMPANY_NAME_KEY = "company_name"
# желаемое состояние нод для агента: какие маршруты анонсировать, быть ли exit
AGENT_KEY = "node_agent"
# направления «кто → куда → через какую ноду»: {id: {src, dst, via, ports, ips,
# resolved_at, error}}. Маршрут агента и правило ACL ВЫВОДЯТСЯ отсюда, см. app/routing.py
ROUTING_KEY = "routing"
# имена, которые панель раздаёт внутри меша: [{name, node_id|ip}]. Адрес у
# записи, привязанной к ноде, НЕ хранится — он берётся у ноды при выгрузке
# файла для headscale (см. app/dnsrecords.py)
DNS_RECORDS_KEY = "dns_records"


# --- Запись настроек по одному в каждый момент ------------------------------
# Почти все настройки лежат ОДНИМ json-блобом на ключ (node_meta, node_agent,
# routing, ...), а правка - это «прочитать, изменить в памяти, записать». Между
# чтением и записью есть await, поэтому две одновременные правки затирали друг
# друга: обе отвечали 200, а сохранялась одна. Публичная ручка агента, куда
# ноды ходят из интернета, тем же способом могла откатить правку админа по
# ДРУГОЙ ноде.
#
# Замок реентрантный: часть функций вызывает другие такие же (claim_pending_meta
# -> _repoint_node_id), и обычный Lock на этом встал бы намертво.
_write_lock = asyncio.Lock()
_held: ContextVar[bool] = ContextVar("noderoost_settings_write_lock", default=False)
_ATOMIC_UPDATE = "noderoost_settings_atomic_update"


@asynccontextmanager
async def write_lock():
    if _held.get():
        yield
        return
    async with _write_lock:
        token = _held.set(True)
        try:
            yield
        finally:
            _held.reset(token)


def lock_held() -> bool:
    """Держит ли замок настроек сам вызывающий запрос."""
    return _held.get()


def serialized(fn):
    """Функция правит настройки: выполняем её по одной за раз."""

    @wraps(fn)
    async def wrapper(*args, **kwargs):
        async with write_lock():
            return await fn(*args, **kwargs)

    return wrapper


@asynccontextmanager
async def atomic_update(session: AsyncSession):
    """Сохранить несколько настроек одним commit, откатив их вместе при сбое.

    Session уже может иметь транзакцию после проверки авторизации. Новую begin
    не открываем: откладываем commit только для этой сессии. Внешние операции
    с собственным commit (audit, применение политики) выполняются после блока.
    """
    async with write_lock():
        if session.info.get(_ATOMIC_UPDATE):
            raise RuntimeError("Nested atomic settings updates are not supported")
        session.info[_ATOMIC_UPDATE] = True
        try:
            yield
            await session.commit()
        except BaseException:
            with CancelScope(shield=True):
                await session.rollback()
            raise
        finally:
            session.info.pop(_ATOMIC_UPDATE, None)


# --- Откат записи, сделанной до запроса к headscale -------------------------
#
# Правка заметки о ноде или блока агентов записывается короткой транзакцией, а
# пуш в headscale идет уже после нее, без замка настроек и открытой записи в БД:
# иначе медленный headscale останавливал опросы агентов и все правки (на SQLite -
# вообще любые записи). Если пуш не прошел, записанное возвращается точечно:
# только поля, которые изменил сам запрос, и только если их с тех пор никто не
# поменял. Блок агентов за это время переписывают опросы (last_poll и т.п.).

_ENTRY_KEYS = (NODE_META_KEY, AGENT_KEY)
_MISSING = object()


async def _entry_snapshot(session: AsyncSession) -> dict[str, dict]:
    return {
        NODE_META_KEY: await get_node_meta(session),
        AGENT_KEY: await get_agent_all(session),
    }


def _entry_changes(before: dict[str, dict], after: dict[str, dict]) -> dict:
    """{ключ: {id: {поле: (было, стало)}}} - чем снимки отличаются."""
    out: dict = {}
    for key in _ENTRY_KEYS:
        b, a = before.get(key) or {}, after.get(key) or {}
        per_key: dict = {}
        for eid in set(b) | set(a):
            eb = b.get(eid) if isinstance(b.get(eid), dict) else {}
            ea = a.get(eid) if isinstance(a.get(eid), dict) else {}
            fields = {
                f: (eb.get(f, _MISSING), ea.get(f, _MISSING))
                for f in set(eb) | set(ea)
                if eb.get(f, _MISSING) != ea.get(f, _MISSING)
            }
            if fields:
                per_key[eid] = fields
        if per_key:
            out[key] = per_key
    return out


class TrackedUpdate:
    """Что изменила запись в tracked_update (для revert_tracked)."""

    def __init__(self) -> None:
        self.changes: dict = {}


@asynccontextmanager
async def tracked_update(session: AsyncSession):
    """atomic_update, который запоминает изменения заметок о нодах и блока
    агентов, чтобы их можно было вернуть после отказа headscale."""
    tracked = TrackedUpdate()
    async with atomic_update(session):
        before = await _entry_snapshot(session)
        yield tracked
        tracked.changes = _entry_changes(before, await _entry_snapshot(session))


async def revert_tracked(session: AsyncSession, tracked: TrackedUpdate) -> None:
    """Вернуть поля, записанные в tracked_update, если их никто не поменял."""
    if not tracked.changes:
        return
    async with atomic_update(session):
        for key, per_key in tracked.changes.items():
            raw = await _get_raw(session, key)
            data = json.loads(raw) if raw else {}
            dirty = False
            for eid, fields in per_key.items():
                entry = data.get(eid)
                entry = dict(entry) if isinstance(entry, dict) else {}
                touched = False
                for field, (old, new) in fields.items():
                    if entry.get(field, _MISSING) != new:
                        continue  # поле уже поменяли после нас - оставляем
                    if old is _MISSING:
                        entry.pop(field, None)
                    else:
                        entry[field] = old
                    touched = True
                if not touched:
                    continue
                dirty = True
                if entry:
                    data[eid] = entry
                else:
                    data.pop(eid, None)
            if dirty:
                await _set_raw(session, key, json.dumps(data, ensure_ascii=False))


# Тот же шаблон, что у TsVersionIn в schemas.
_TS_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


async def get_tailscale_version(session: AsyncSession, settings: Settings) -> str:
    """Эффективная пиновая версия клиента: из БД, иначе — из env-дефолта.

    Значение подставляется в скрипты подключения, которые нода выполняет от
    root. В БД оно может попасть и мимо API (восстановление из архива), поэтому
    всё, что не похоже на версию, игнорируем и берём дефолт."""
    raw = (await _get_raw(session, TS_VERSION_KEY) or "").strip()
    if raw and len(raw) <= 20 and _TS_VERSION_RE.fullmatch(raw):
        return raw
    return settings.tailscale_version


async def set_tailscale_version(session: AsyncSession, version: str) -> None:
    await _set_raw(session, TS_VERSION_KEY, version.strip())


async def get_company_name(session: AsyncSession) -> str:
    return await _get_raw(session, COMPANY_NAME_KEY) or ""


@serialized
async def set_company_name(session: AsyncSession, name: str) -> None:
    await _set_raw(session, COMPANY_NAME_KEY, name)


async def get_node_meta(session: AsyncSession) -> dict:
    raw = await _get_raw(session, NODE_META_KEY)
    return json.loads(raw) if raw else {}


@serialized
async def set_node_meta(
    session: AsyncSession,
    node_id: str,
    description: str | None = None,
    kind: str | None = None,
    admin: bool | None = None,
    group: str | None = None,
    subgroup: str | None = None,
    muted: bool | None = None,
    hidden: bool | None = None,
    exit_gateway: bool | None = None,
    exit_via: list[str] | None = None,
    force_exit: str | None = None,
) -> None:
    """Заметка панели о ноде: описание, тип, флаг «админ» и группировка
    (группа → подгруппа, напр. организация → проект). Пустые поля убираются;
    kind не из {server, device} трактуется как «авто» (запись не хранится).

    exit_gateway — сервер разрешён как шлюз выхода в интернет (per-device).
    exit_via — у устройства: id серверов-шлюзов, через которые ему можно выходить.
    force_exit — id шлюза, через который ПРИНУДИТЕЛЬНО гнать весь трафик этой
    ноды (exit-node на источнике, ставит агент). Пусто = не форсим."""
    meta = await get_node_meta(session)
    # Запись СЛИЯНИЕМ: поля, которых вызывающий не касался (None), сохраняются.
    # Раньше запись перетиралась целиком, и любой частичный вызов молча сбрасывал
    # чужие поля: перетащил карточку ноды в другую группу — и с неё слетели
    # «не слать алерты», «шлюз выхода» и принудительный туннель. Настройка
    # безопасности не должна исчезать как побочный эффект перетаскивания.
    prev = meta.get(node_id) if isinstance(meta.get(node_id), dict) else {}
    entry: dict = dict(prev)

    def put(key: str, value, keep: bool) -> None:
        """None = поле не трогали; иначе пишем (пустое значение = стереть)."""
        if value is None:
            return
        if keep:
            entry[key] = value
        else:
            entry.pop(key, None)

    desc = (description or "").strip() if description is not None else None
    put("description", desc, bool(desc))
    if kind is not None:
        put("kind", kind, kind in ("server", "device"))
    put("admin", True, bool(admin)) if admin is not None else None
    put("exit_gateway", True, bool(exit_gateway)) if exit_gateway is not None else None
    if exit_via is not None:
        via = [str(i) for i in exit_via if str(i)]
        put("exit_via", via, bool(via))
    if force_exit is not None:
        put("force_exit", str(force_exit), bool(force_exit))
    # «не беспокоить»: нода остаётся под наблюдением и её статус виден в панели,
    # молчат только уведомления. Полезно на плановых работах, когда сервер гасят
    # намеренно и алерт про это — чистый шум.
    put("muted", True, bool(muted)) if muted is not None else None
    put("hidden", True, bool(hidden)) if hidden is not None else None
    if group is not None:
        put("group", group.strip(), bool(group.strip()))
    if subgroup is not None:
        put("subgroup", subgroup.strip(), bool(subgroup.strip()))
    if entry:
        meta[node_id] = entry
    else:
        meta.pop(node_id, None)
    await _set_raw(session, NODE_META_KEY, json.dumps(meta, ensure_ascii=False))


PENDING_META_KEY = "node_meta_pending"


@serialized
async def stash_node_meta(
    session: AsyncSession, name: str, entry: dict, old_id: str = "", key_id: str = "",
    until: str = "", roles: list[str] | None = None,
    key_created: str = "",
) -> None:
    """Отложить заметку до регистрации одноразовым ключом переподключения.

    Имя остаётся ключом записи для совместимости с сохранёнными заметками. Если под
    ним ждёт другая машина (её запись удалена, имя освободилось и досталось этой
    ноде), ключ получает номер ключа подключения: иначе настройки первой пропали бы.
    Старый id нужен для перевода ссылок на новую ноду. until - срок ключа: после
    него вернуться по этой записи уже некому (см. waiting_ids). roles - роли
    ноды: повтору переподключения взять их больше неоткуда, ноды уже нет.
    key_created - когда ключ выпущен: в поднятой заново базе headscale номера
    ключей идут с начала, и по одному номеру настройки достались бы чужой машине.
    """
    if not name or (not entry and not old_id):
        return
    raw = await _get_raw(session, PENDING_META_KEY)
    pending = json.loads(raw) if raw else {}
    # Повтор для той же ноды заменяет её прежнюю запись, под каким бы ключом та ни лежала.
    if old_id:
        pending = {
            k: e for k, e in pending.items()
            if not (isinstance(e, dict) and str(e.get("old_id") or "") == str(old_id))
        }
    slot = name
    if key_id and _waits(pending.get(name), datetime.now(timezone.utc)):
        slot = f"{name}#{key_id}"
    pending[slot] = {
        "name": name, "meta": entry, "old_id": str(old_id), "key_id": str(key_id), "until": until,
        "roles": list(roles or []), "key_created": key_created,
    }
    await _set_raw(session, PENDING_META_KEY, json.dumps(pending, ensure_ascii=False))


async def lapsed_reconnects(session: AsyncSession) -> dict[str, str]:
    """{прежний id: имя} всех начатых переподключений, в том числе просроченных."""
    raw = await _get_raw(session, PENDING_META_KEY)
    return {
        str(e["old_id"]): str(e.get("name") or name)
        for name, e in (json.loads(raw) if raw else {}).items()
        if isinstance(e, dict) and e.get("old_id")
    }


@serialized
async def drop_pending(session: AsyncSession, key_id: str) -> None:
    """Забыть переподключение, которое не состоялось: нода осталась на месте."""
    raw = await _get_raw(session, PENDING_META_KEY)
    pending = json.loads(raw) if raw else {}
    left = {k: e for k, e in pending.items()
            if not (isinstance(e, dict) and e.get("key_id") == key_id)}
    if len(left) != len(pending):
        await _set_raw(session, PENDING_META_KEY, json.dumps(left, ensure_ascii=False))


async def pending_reconnect(session: AsyncSession, old_id: str) -> tuple[str, dict] | None:
    """(имя, запись) начатого переподключения этой ноды. Запись без ролей (до
    0.38) не годится: ключ без них выпустил бы ноду с другими доступами."""
    raw = await _get_raw(session, PENDING_META_KEY)
    for name, entry in (json.loads(raw) if raw else {}).items():
        if isinstance(entry, dict) and entry.get("old_id") == str(old_id) and "roles" in entry:
            return str(entry.get("name") or name), entry
    return None


async def list_reconnecting(session: AsyncSession) -> list[dict]:
    """Начатые переподключения, скрипт для которых можно выдать еще раз."""
    raw = await _get_raw(session, PENDING_META_KEY)
    now = datetime.now(timezone.utc)
    return [
        {"id": entry["old_id"], "name": str(entry.get("name") or name),
         "key_id": str(entry.get("key_id") or ""), "until": str(entry.get("until") or "")}
        for name, entry in (json.loads(raw) if raw else {}).items()
        if _waits(entry, now) and "roles" in entry
    ]


# Нода могла подключиться в последний момент, а перенос ждать headscale.
_PENDING_SLACK = timedelta(days=1)


def _waits(entry: object, now: datetime) -> bool:
    """Запись еще ждет свою машину: старый id известен, ключ не истек."""
    if not isinstance(entry, dict) or not entry.get("old_id"):
        return False
    try:
        until = datetime.fromisoformat(str(entry.get("until") or ""))
    except ValueError:
        return True  # запись до 0.37: срок неизвестен
    return until > now - _PENDING_SLACK


async def waiting_ids(session: AsyncSession, now: datetime | None = None) -> set[str]:
    """Прежние id нод, ждущих переподключения: их ссылки переведет на новый id
    claim_pending_meta, снимать их нельзя. Ключ истек - ждать больше некого: раньше
    брошенное переподключение держало настройки удаленной ноды бессрочно."""
    raw = await _get_raw(session, PENDING_META_KEY)
    try:
        pending = json.loads(raw) if raw else {}
    except ValueError:
        pending = {}
    if not isinstance(pending, dict):
        return set()
    now = now or datetime.now(timezone.utc)
    return {str(entry["old_id"]) for entry in pending.values() if _waits(entry, now)}


# Имя, под которым подключали машину этим ключом: {id ключа: {name, until, by,
# key_created, done, was, busy}}. done - имя уже применили: второй раз не меняем,
# иначе переименованную потом вручную ноду вернули бы к имени из приглашения.
# was и busy - чем кончилось: применить могла и панель без окна, а окну это показать.
ENROLL_NAMES_KEY = "enroll_names"


async def get_enroll_names(session: AsyncSession) -> dict[str, dict]:
    raw = await _get_raw(session, ENROLL_NAMES_KEY)
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    now = datetime.now(timezone.utc) - _PENDING_SLACK
    out: dict[str, dict] = {}
    for key_id, item in data.items():
        try:
            if item["name"] and datetime.fromisoformat(item["until"]) > now:
                out[str(key_id)] = {
                    "name": str(item["name"]), "until": item["until"],
                    "by": str(item.get("by") or "panel"),
                    "key_created": str(item.get("key_created") or ""),
                    "done": bool(item.get("done")), "was": str(item.get("was") or ""),
                    "busy": bool(item.get("busy")),
                }
        except (KeyError, TypeError, ValueError):
            continue
    return out


@serialized
async def save_enroll_name(
    session: AsyncSession, key_id: str, name: str, until: str, *, by: str = "", key_created: str = ""
) -> None:
    data = await get_enroll_names(session)
    data[str(key_id)] = {"name": name, "until": until, "by": by, "key_created": key_created}
    await _set_raw(session, ENROLL_NAMES_KEY, json.dumps(data, ensure_ascii=False))


@serialized
async def enroll_name_done(session: AsyncSession, key_id: str, *, was: str = "", busy: bool = False) -> None:
    data = await get_enroll_names(session)
    if key_id in data:
        data[key_id] |= {"done": True, "was": was, "busy": busy}
        await _set_raw(session, ENROLL_NAMES_KEY, json.dumps(data, ensure_ascii=False))


@serialized
async def drop_enroll_name(session: AsyncSession, key_id: str) -> None:
    data = await get_enroll_names(session)
    if data.pop(str(key_id), None) is not None:
        await _set_raw(session, ENROLL_NAMES_KEY, json.dumps(data, ensure_ascii=False))


# Роли нод, пока есть неиспользованные приглашения: {id: {key, pak, tags}}. Машина,
# вышедшая из сети и подключенная приглашением, возвращается под прежней записью, но
# headscale при этом снимает с нее роли: у ключа приглашения их нет.
ENROLL_ROLES_KEY = "enroll_roles"


async def get_enroll_roles(session: AsyncSession) -> dict[str, dict]:
    raw = await _get_raw(session, ENROLL_ROLES_KEY)
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


@serialized
async def set_enroll_roles(session: AsyncSession, roles: dict[str, dict]) -> None:
    await _set_raw(session, ENROLL_ROLES_KEY, json.dumps(roles, ensure_ascii=False))


@serialized
async def forget_enroll_roles(session: AsyncSession, node_id: str) -> None:
    """Роли ноды только что правил человек: прежние возвращать нельзя."""
    roles = await get_enroll_roles(session)
    if roles.pop(node_id, None) is not None:
        await set_enroll_roles(session, roles)


# Тип ноды, выбранный вместе с ключом: {id ключа: {kind, by, key_created, until}}.
ENROLL_KINDS_KEY = "enroll_kinds"


async def get_enroll_kinds(session: AsyncSession) -> dict[str, dict]:
    """Срок - с запасом сверх ключа: нода могла войти в последнюю минуту, а
    headscale или панель в это время лежали."""
    raw = await _get_raw(session, ENROLL_KINDS_KEY)
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    now = datetime.now(timezone.utc) - _PENDING_SLACK
    out: dict[str, dict] = {}
    for key_id, item in data.items():
        try:
            if item["kind"] in ("server", "device") and datetime.fromisoformat(item["until"]) > now:
                out[str(key_id)] = {
                    "kind": item["kind"], "by": str(item.get("by") or "panel"),
                    "key_created": str(item.get("key_created") or ""), "until": item["until"],
                }
        except (KeyError, TypeError, ValueError):
            continue
    return out


@serialized
async def save_enroll_kind(
    session: AsyncSession, key_id: str, kind: str, *, until: str, by: str = "", key_created: str = ""
) -> None:
    data = await get_enroll_kinds(session)
    data[str(key_id)] = {"kind": kind, "by": by, "key_created": key_created, "until": until}
    await _set_raw(session, ENROLL_KINDS_KEY, json.dumps(data, ensure_ascii=False))


@serialized
async def drop_enroll_kinds(session: AsyncSession, key_ids: list[str]) -> None:
    data = await get_enroll_kinds(session)
    left = {k: v for k, v in data.items() if k not in key_ids}
    if len(left) != len(data):
        await _set_raw(session, ENROLL_KINDS_KEY, json.dumps(left, ensure_ascii=False))


def same_moment(a: object, b: object) -> bool:
    try:
        one, two = (datetime.fromisoformat(str(x).replace("Z", "+00:00")) for x in (a, b))
        return abs((one - two).total_seconds()) < 2
    except (TypeError, ValueError):
        return True  # не разобрать - решает номер ключа


def _pending_claims(pending: dict, meta: dict, nodes: list[dict]):
    """Ноды, которым причитается отложенная запись: (нода, id, имя, старый id,
    итоговая запись, адрес шлюза или "").

    Генератор ленивый: вызывающий между шагами меняет meta и pending, и
    следующая нода видит эти изменения - как в одном цикле.
    """
    from app.aclgen import MESH_RANGE, _ipv4
    from app.nodekind import effective_kind

    by_key = {
        str(e["key_id"]): name for name, e in pending.items()
        if isinstance(e, dict) and e.get("key_id")
    }
    for n in nodes or []:
        key = str((n.get("preAuthKey") or {}).get("id") or "")
        name = by_key.get(key) or str(n.get("givenName") or n.get("name") or "")
        nid = str(n.get("id", ""))
        entry = pending.get(name)
        if not isinstance(entry, dict) or not nid:
            continue
        old_id = str(entry.get("old_id") or "")
        expected_key = str(entry.get("key_id") or "")
        if nid == old_id or (expected_key and expected_key != key):
            continue
        created = (n.get("preAuthKey") or {}).get("createdAt")
        if entry.get("key_created") and created and not same_moment(entry["key_created"], created):
            continue
        note = entry.get("meta", entry) or {}  # старый формат: только заметка
        if not expected_key:
            # Имя выбирает сама нода. Старые записи без привязки к ключу
            # не дают права на перенос ACL, агентского токена или шлюза.
            if old_id:
                continue
            note = {field: note[field] for field in ("description", "group", "subgroup") if field in note}
        if old_id:
            # Снимок сделан при нажатии «Переподключить», а пока нода ждала,
            # ее запись под старым id могли поправить защитные механизмы:
            # снятие шлюза (drop_gateway) и перевод ссылок на новый id шлюза.
            # Поля с правами берем только из текущей записи - иначе отозванный
            # выход воскресал, а принудительный вел на мертвый id.
            current = meta.get(old_id) if isinstance(meta.get(old_id), dict) else {}
            note = {**note, **current}
            for field in ("exit_gateway", "exit_via", "force_exit"):
                if field not in current:
                    note.pop(field, None)
        merged = {**note, **(meta.get(nid) or {})}
        gateway_ip = ""
        if merged.get("exit_gateway"):
            if not merged.get("kind"):
                # Сохраненный признак шлюза подтверждает прежний выбор
                # сервера, даже если новый id еще не имеет одобрений.
                merged["kind"] = "server"
            if effective_kind(n, {nid: merged}) != "server":
                continue
            gateway_ip = _ipv4(n) or ""
            try:
                in_mesh = bool(gateway_ip and ipaddress.ip_address(gateway_ip) in MESH_RANGE)
            except ValueError:
                in_mesh = False
            if not in_mesh:
                continue
        yield n, nid, name, old_id, merged, gateway_ip


async def claim_pending_meta(
    session: AsyncSession,
    nodes: list[dict],
    prepare_gateway: Callable[[dict], Awaitable[bool]] | None = None,
) -> int:
    """Вернуть отложенные заметки нодам, которые уже переподключились.

    Что администратор успел выставить руками, не трогаем: из отложенного берём
    только те поля, которых у ноды ещё нет. Раньше запись пропускалась целиком, и
    отложенное при подключении (например «не брать DNS из меша») терялось, стоило
    панели первой записать тип ноды.

    Шлюз готовится (тег в headscale) ДО замка настроек: подготовка - это
    несколько запросов к headscale, включая пуш политики, и под замком настроек
    медленный headscale останавливал опросы агентов и все правки панели.
    Перенос под замком потом заново сверяется со свежими данными; шлюз,
    который не успели подготовить, ждёт следующего цикла.

    На id, за которым еще числятся настройки прежней машины (headscale отдал
    его другой, см. noderefs), перенос ждет, пока noderefs.prune их снимет:
    иначе перенесенное смешалось бы с чужим, а чистка потом сняла бы и его.
    """
    from app import noderefs  # локально: noderefs импортирует этот модуль

    prepared: dict[str, bool] | None = None
    if prepare_gateway is not None:
        raw = await _get_raw(session, PENDING_META_KEY)
        pending = json.loads(raw) if raw else {}
        if not pending:
            return 0
        meta = await get_node_meta(session)
        blocked = await noderefs.claim_blocked(session, nodes)
        prepared = {}
        for n, nid, _name, _old, _merged, gateway_ip in _pending_claims(pending, meta, nodes):
            if nid in blocked:
                continue
            if gateway_ip and nid not in prepared:
                prepared[nid] = bool(await prepare_gateway(n))

    async with atomic_update(session):
        raw = await _get_raw(session, PENDING_META_KEY)
        pending = json.loads(raw) if raw else {}
        if not pending:
            return 0
        meta = await get_node_meta(session)
        blocked = await noderefs.claim_blocked(session, nodes)
        moved = 0
        for _n, nid, name, old_id, merged, gateway_ip in _pending_claims(pending, meta, nodes):
            if nid in blocked:
                continue
            if gateway_ip and prepared is not None and not prepared.get(nid):
                continue
            if merged:
                meta[nid] = merged
            if old_id:
                await _repoint_node_id(session, old_id, nid, meta=meta, gateway_ip=gateway_ip)
                await _move_down_mark(session, old_id, nid)
                meta.pop(old_id, None)
            pending.pop(name)
            moved += 1
        if moved:
            await _set_raw(session, NODE_META_KEY, json.dumps(meta, ensure_ascii=False))
            await _set_raw(session, PENDING_META_KEY, json.dumps(pending, ensure_ascii=False))
        return moved


@serialized
async def mark_agent_removed(session: AsyncSession, node_id: str) -> None:
    """Агента сняли командой из панели: без этого панель ждала его опросов и слала
    алерт «агент молчит». Токен остается: им же агента ставят снова."""
    agents = await get_agent_all(session)
    cfg = agents.get(node_id)
    if isinstance(cfg, dict):
        for k in ("last_poll", "last_applied", "applied", "applied_hash", "script"):
            cfg.pop(k, None)
        await set_agent_all(session, agents)


@serialized
async def forget_node_refs(session: AsyncSession, node_id: str) -> None:
    """Убрать ссылки на УДАЛЁННУЮ ноду: правила, направления, настройки агента.

    В отличие от переподключения нода не вернётся, и ссылки на неё уже ничего не
    значат. Правило при этом оставалось в списке — админ читал его как
    действующий доступ. Запись агента жила ещё вреднее: коллектор видел «агент
    молчит» и звал на помощь по ноде, которой больше нет.
    """
    node_id = str(node_id)
    rules = await get_acl_rules(session)
    kept = [
        r for r in rules
        if not any(
            (r.get(side) or {}).get("kind") == "node"
            and str((r.get(side) or {}).get("value")) == node_id
            for side in ("src", "dst")
        )
    ]
    if len(kept) != len(rules):
        await set_acl_rules(session, kept)

    directions = await get_routing(session)
    left, touched = {}, False
    for did, d in directions.items():
        if str(d.get("via") or "") == node_id:
            touched = True  # выход через удалённую ноду — направление мертво
            continue
        src = [s for s in (d.get("src") or []) if str(s) != node_id]
        if src != (d.get("src") or []):
            # у направления «из этих нод» не осталось источников — оно ни о чём
            if not src and d.get("src_kind", "node") == "node":
                touched = True
                continue
            d["src"] = src
            touched = True
        left[did] = d
    if touched:
        await set_routing(session, left)

    agents = await get_agent_all(session)
    if node_id in agents:
        agents.pop(node_id)
        await set_agent_all(session, agents)

    records = await get_dns_records(session)
    left = [r for r in records if str(r.get("node_id") or "") != node_id]
    if len(left) != len(records):
        # имя, ведущее на адрес удалённой ноды, — хуже отсутствующего: адреса в
        # меше переиспользуются, и однажды оно приведёт на чужую машину
        await set_dns_records(session, left)
        # Маршрут зоны в config.yaml остается: запоминаем его как свой, иначе из
        # записей его уже не вывести, и он не снимался никогда.
        from app import dnsrecords

        gone = [r for r in records if r not in left]
        zones = set(dnsrecords.routes_for_split(gone, include_wide=True)) - set(
            dnsrecords.routes_for_split(left, include_wide=True))
        if zones:
            kept_zones = await dnsrecords.get_kept_routes(session)
            await dnsrecords.set_kept_routes(session, sorted(zones.union(kept_zones)))

    raw = await _get_raw(session, PENDING_META_KEY)
    pending = json.loads(raw) if raw else {}
    kept_pending = {
        name: entry for name, entry in pending.items()
        if not isinstance(entry, dict) or str(entry.get("old_id") or "") != node_id
    }
    if len(kept_pending) != len(pending):
        await _set_raw(session, PENDING_META_KEY, json.dumps(kept_pending, ensure_ascii=False))


# Поля записи агента, которые относятся к агенту, установленному на машине
# (токен и его отчеты), а не к желаемому состоянию ноды.
_AGENT_INSTALL_FIELDS = (
    "token", "token_at", "last_poll", "last_applied", "applied", "applied_hash",
    "script", "release", "update",
)


@serialized
async def _repoint_node_id(
    session: AsyncSession, old: str, new: str, *, meta: dict | None = None, gateway_ip: str = ""
) -> None:
    """Перевести всё, что ссылалось на ноду по id, на её новый id.

    После переподключения нода — та же машина, но для headscale уже другая
    запись. Правила доступа и направления держат именно id, поэтому без перевода
    они остаются висеть на несуществующей ноде: в панели правило видно, а
    доступа нет. Настройки агента переносим туда же — иначе сервер теряет свои
    маршруты.
    """
    rules = await get_acl_rules(session)
    touched = False
    for r in rules:
        for side in ("src", "dst"):
            sel = r.get(side) or {}
            if sel.get("kind") == "node" and str(sel.get("value")) == old:
                sel["value"] = new
                touched = True
    if touched:
        await set_acl_rules(session, rules)

    directions = await get_routing(session)
    touched = False
    for d in directions.values():
        if str(d.get("via") or "") == old:
            d["via"] = new
            touched = True
        src = [new if str(s) == old else s for s in (d.get("src") or [])]
        if src != (d.get("src") or []):
            d["src"] = src
            touched = True
    if touched:
        await set_routing(session, directions)

    agents = await get_agent_all(session)
    if old in agents or gateway_ip:
        previous_agent = agents.pop(old, {})
        merged = {**previous_agent, **(agents.get(new) or {})}
        if previous_agent.get("token"):
            # На машине работает агент со СТАРЫМ токеном. Если карточку новой
            # ноды успели открыть до переноса, GET /api/agent/{id} уже выдал ей
            # свой токен - и он затирал рабочий: агент получал 404 навсегда.
            # Всё, что описывает установленного агента, берём из старой записи.
            for field in _AGENT_INSTALL_FIELDS:
                if field in previous_agent:
                    merged[field] = previous_agent[field]
                else:
                    merged.pop(field, None)
        agents[new] = merged
        if gateway_ip:
            agents[new]["exit"] = True
        await set_agent_all(session, agents)

    if meta is not None and gateway_ip:
        for nid, entry in meta.items():
            if not isinstance(entry, dict):
                continue
            via = entry.get("exit_via") or []
            if old in via:
                entry["exit_via"] = list(dict.fromkeys(new if v == old else v for v in via))
            if entry.get("force_exit") == old:
                entry["force_exit"] = new
                await set_agent_use_exit(session, nid, gateway_ip)

    records = await get_dns_records(session)
    touched = False
    for r in records:
        if str(r.get("node_id") or "") == old:
            r["node_id"] = new
            touched = True
    if touched:
        await set_dns_records(session, records)


@serialized
async def clear_node_meta(session: AsyncSession, node_id: str) -> None:
    """Убрать заметку о ноде целиком (нода удалена). Отдельно от set_node_meta:
    та теперь СЛИВАЕТ поля, и «передать всё пустым» больше не значит «стереть»."""
    meta = await get_node_meta(session)
    if meta.pop(node_id, None) is not None:
        await _set_raw(session, NODE_META_KEY, json.dumps(meta, ensure_ascii=False))


@serialized
async def drop_gateway(session: AsyncSession, gateway_id: str) -> list[str]:
    """Нода перестала быть шлюзом выхода — убрать её из выбора всех устройств.

    Связь «устройство → шлюз» жила отдельно от галки на самом шлюзе и снятие
    галки переживала. В карточке устройства так и оставалось «через шлюзы:
    web-fra», хотя грант в политике уже исчез; а если выход был принудительным,
    агент устройства продолжал гнать ВЕСЬ трафик на ноду, которой политика
    выходить в интернет больше не разрешает, — устройство просто теряло сеть,
    и панель об этом молчала. Плюс повторная установка галки молча возвращала
    старые разрешения.

    Возвращает id нод, у которых снят принудительный выход: их агентам надо
    сбросить use_exit.
    """
    gateway_id = str(gateway_id)
    meta = await get_node_meta(session)
    unforced: list[str] = []
    changed = False
    for nid, entry in list(meta.items()):
        if not isinstance(entry, dict):
            continue
        via = [str(i) for i in (entry.get("exit_via") or [])]
        if gateway_id in via:
            via = [v for v in via if v != gateway_id]
            changed = True
            if via:
                entry["exit_via"] = via
            else:
                entry.pop("exit_via", None)
        if str(entry.get("force_exit") or "") == gateway_id:
            entry.pop("force_exit", None)
            unforced.append(str(nid))
            changed = True
        if entry:
            meta[nid] = entry
        else:
            meta.pop(nid, None)
    if changed:
        await _set_raw(session, NODE_META_KEY, json.dumps(meta, ensure_ascii=False))
    return unforced


@serialized
async def set_gateway_clients(
    session: AsyncSession,
    gateway_id: str,
    device_ids: list[str],
    all_device_ids: list[str],
) -> bool:
    """Серверная сторона выбора выхода: задать, каким устройствам разрешён выход
    через шлюз `gateway_id`. Точечно правит ТОЛЬКО поле `exit_via` у каждого
    устройства (добавляет/убирает этот шлюз), не затрагивая описание/тип/группу.

    Это обратная проекция device.exit_via: связь «устройство ↔ шлюз» одна, её
    можно редактировать и со стороны устройства (set_node_meta), и отсюда — со
    стороны шлюза. Возвращает True, если что-то изменилось."""
    gateway_id = str(gateway_id)
    allowed = {str(d) for d in device_ids}
    meta = await get_node_meta(session)
    changed = False
    for did in (str(d) for d in all_device_ids):
        entry = meta.get(did)
        entry = entry if isinstance(entry, dict) else {}
        via = [str(i) for i in (entry.get("exit_via") or [])]
        has, want = gateway_id in via, did in allowed
        clear_force = not want and str(entry.get("force_exit") or "") == gateway_id
        if want == has and not clear_force:
            continue
        if want and not has:
            via.append(gateway_id)
        elif not want:
            via = [v for v in via if v != gateway_id]
        if clear_force:
            entry.pop("force_exit", None)
            await set_agent_use_exit(session, did, "")
        changed = True
        if via:
            entry["exit_via"] = via
        else:
            entry.pop("exit_via", None)
        if entry:
            meta[did] = entry
        else:
            meta.pop(did, None)
    if changed:
        await _set_raw(session, NODE_META_KEY, json.dumps(meta, ensure_ascii=False))
    return changed


async def get_routing(session: AsyncSession) -> dict:
    raw = await _get_raw(session, ROUTING_KEY)
    return json.loads(raw) if raw else {}


async def set_routing(session: AsyncSession, data: dict) -> None:
    await _set_raw(session, ROUTING_KEY, json.dumps(data, ensure_ascii=False))


async def get_dns_records(session: AsyncSession) -> list[dict]:
    raw = await _get_raw(session, DNS_RECORDS_KEY)
    return json.loads(raw) if raw else []


async def set_dns_records(session: AsyncSession, records: list[dict]) -> None:
    await _set_raw(session, DNS_RECORDS_KEY, json.dumps(records, ensure_ascii=False))


async def get_agent_all(session: AsyncSession) -> dict:
    """{node_id: {token, routes: [], exit: bool, last_poll}} — желаемое состояние
    нод, которое агент забирает и применяет сам."""
    raw = await _get_raw(session, AGENT_KEY)
    return json.loads(raw) if raw else {}


async def set_agent_all(session: AsyncSession, data: dict) -> None:
    await _set_raw(session, AGENT_KEY, json.dumps(data, ensure_ascii=False))


@serialized
async def set_agent_panel_approved(
    session: AsyncSession, node_id: str, routes: list[str]
) -> None:
    """Записать учет маршрутов, одобренных панелью, для одной ноды.

    Сверка одобрений ходит в headscale по каждой ноде и держит только замок
    политики. Блок агентов при этом переписывают и опросы агентов, и правки
    админа (под замком настроек), поэтому здесь его перечитываем свежим и
    меняем одно поле одной ноды. Само поле пишут только под замком политики.
    """
    agents = await get_agent_all(session)
    cfg = agents.get(node_id) or {}
    if cfg.get("panel_approved") == routes:
        return
    cfg["panel_approved"] = list(routes)
    agents[node_id] = cfg
    await set_agent_all(session, agents)


@serialized
async def set_agent_use_exit(session: AsyncSession, node_id: str, ip: str) -> None:
    """Сохранить IPv4 шлюза в конфиге агента или сбросить принудительный выход."""
    from app.aclgen import MESH_RANGE

    if ip:
        try:
            if ipaddress.ip_address(ip) not in MESH_RANGE:
                ip = ""
        except ValueError:
            ip = ""
    agents = await get_agent_all(session)
    cfg = agents.get(node_id) or {}
    if str(cfg.get("use_exit") or "") == ip:
        return
    if ip:
        cfg["use_exit"] = ip
    else:
        cfg.pop("use_exit", None)
    agents[node_id] = cfg
    await set_agent_all(session, agents)


def _same_token(stored: object, given: str) -> bool:
    """Сравнение токена агента в постоянном времени.

    Остальные секреты панели (коды 2FA, пароли) и так сравниваются так же;
    обычное == выбивалось из этого ряда без причины.
    """
    # Сравниваем байты: compare_digest отказывается работать со строками, в
    # которых есть не-ASCII, а в путь публичного роута может прийти что угодно.
    if not isinstance(stored, str) or not isinstance(given, str):
        return False
    return hmac.compare_digest(stored.encode(), given.encode())


async def get_agent_by_token(session: AsyncSession, token: str) -> tuple[str, dict] | None:
    if not token:
        return None
    for node_id, cfg in (await get_agent_all(session)).items():
        if _same_token(cfg.get("token"), token):
            return node_id, cfg
    return None


@serialized
async def touch_agent_poll(session: AsyncSession, token: str) -> None:
    """Отметка «агент жив»: он ходит сюда раз в минуту. Пишем не чаще 30 с —
    эндпоинт публичный."""
    all_cfg = await get_agent_all(session)
    now = datetime.now(timezone.utc)
    for node_id, cfg in all_cfg.items():
        if not _same_token(cfg.get("token"), token):
            continue
        prev = cfg.get("last_poll")
        if prev:
            try:
                # отметка из будущего - часы перевели назад, ее надо обновить
                if 0 <= (now - datetime.fromisoformat(prev)).total_seconds() < 30:
                    return
            except (ValueError, TypeError):
                pass
        cfg["last_poll"] = now.isoformat()
        all_cfg[node_id] = cfg
        await set_agent_all(session, all_cfg)
        return


@serialized
async def mark_agent_applied(
    session: AsyncSession,
    token: str,
    state_hash: str,
    script: str = "",
    release: int = 0,
    cuts: bool = False,
) -> None:
    """Отметка «агент ПРИМЕНИЛ состояние» + хеш применённого. По ней панель отличает
    работающего агента от ноды, которая только опрашивает URL, и видит отставание.
    Пустой хеш - отчет только о версии агента: задание еще не применено."""
    all_cfg = await get_agent_all(session)
    for node_id, cfg in all_cfg.items():
        if not _same_token(cfg.get("token"), token):
            continue
        if (
            (not state_hash or cfg.get("applied_hash") == state_hash and cfg.get("last_applied"))
            and cfg.get("script") == script
            and cfg.get("release") == release
            and bool(cfg.get("cuts")) == cuts
        ):
            return  # ничего не изменилось — лишняя запись в БД ни к чему
        if state_hash:
            cfg["last_applied"] = datetime.now(timezone.utc).isoformat()
            cfg["applied_hash"] = state_hash
        # версия скрипта агента: пусто = агент старее, чем эта возможность, и
        # новых строк состояния (например сертификатов) он просто не понимает
        cfg["script"] = script
        cfg["release"] = release
        cfg["cuts"] = cuts  # умеет ли ядро ноды обрывать соединения (sessions)
        # Заказ снимаем, только когда нода отчиталась НУЖНЫМ релизом. Снимать его
        # по любому отчёту было ошибкой: отчёт приходит и от ноды, которая
        # обновление ещё не делала, — заказ исчезал раньше, чем срабатывал.
        if release and release >= int(cfg.get("update") or 0):
            cfg.pop("update", None)
        all_cfg[node_id] = cfg
        await set_agent_all(session, all_cfg)
        return


async def get_acl_rules(session: AsyncSession) -> list[dict]:
    raw = await _get_raw(session, ACL_RULES_KEY)
    return json.loads(raw) if raw else []


async def set_acl_rules(session: AsyncSession, rules: list[dict]) -> None:
    await _set_raw(session, ACL_RULES_KEY, json.dumps(rules, ensure_ascii=False))


async def _get_raw(session: AsyncSession, key: str) -> str | None:
    return await session.scalar(
        select(AppSetting.value).where(AppSetting.key == key)
    )


async def _set_raw(session: AsyncSession, key: str, value: str) -> None:
    row = await session.get(AppSetting, key)
    if row is None:
        session.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    if session.info.get(_ATOMIC_UPDATE):
        await session.flush()
    else:
        await session.commit()


async def get_raw(session: AsyncSession, key: str) -> str | None:
    return await _get_raw(session, key)


async def set_raw(session: AsyncSession, key: str, value: str) -> None:
    await _set_raw(session, key, value)


async def set_raw_many(session: AsyncSession, values: dict[str, str]) -> None:
    """Записать несколько ключей одним commit: все или ничего.

    Нужно там, где ключи имеют смысл только вместе (ключ и сертификат корня CA):
    сбой между двумя отдельными commit оставлял новый ключ при старом
    сертификате, и все новые сертификаты переставали проходить проверку.
    """
    if session.info.get(_ATOMIC_UPDATE):
        for key, value in values.items():
            await _set_raw(session, key, value)
        return
    async with atomic_update(session):
        for key, value in values.items():
            await _set_raw(session, key, value)


async def get_alert_config(session: AsyncSession, settings: Settings) -> dict:
    """Эффективная конфигурация алертов: значение из БД, иначе — из env.

    Важно различать «ключа в БД нет» и «в БД пусто». Раньше бралось
    `из БД or из env`, и очистка поля в панели возвращала значение из
    переменных окружения: администратор стирал вебхук, получал 200, в ответе
    снова видел старый адрес, а панель продолжала слать туда алерты.
    """
    raw = await _get_raw(session, ALERTS_KEY)
    data = json.loads(raw) if raw else {}

    def pick(key: str, env_default: str = "") -> str:
        return data[key] if key in data else env_default

    return {
        "telegram_token": pick("telegram_token", settings.alert_telegram_token),
        "telegram_chat": pick("telegram_chat", settings.alert_telegram_chat),
        # адрес Telegram Bot API: пусто = дефолт api.telegram.org (см. alerts.py).
        # Можно указать зеркало/прокси для регионов, где телега заблокирована.
        "telegram_api": pick("telegram_api"),
        "webhook": pick("webhook", settings.alert_webhook),
        "down_delay_minutes": _delay_minutes(
            data.get("down_delay_minutes", settings.alert_down_delay_minutes)
        ),
    }


MAX_DOWN_DELAY_MINUTES = 24 * 60


def _delay_minutes(raw: object) -> int:
    """Задержка алерта о падении в минутах: целое 0..сутки, мусор = 0.

    Значение попадает и в файл пульса, который читает хостовый сторож от root,
    поэтому наружу отсюда выходит только целое число."""
    try:
        value = int(raw)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0
    return min(max(value, 0), MAX_DOWN_DELAY_MINUTES)


async def set_alert_config(
    session: AsyncSession,
    telegram_token: str,
    telegram_chat: str,
    webhook: str,
    telegram_api: str = "",
    down_delay_minutes: int | None = None,
) -> None:
    """down_delay_minutes=None оставляет сохраненную задержку как есть: старая
    форма настроек про это поле не знает и не должна его сбрасывать."""
    data = {
        "telegram_token": telegram_token.strip(),
        "telegram_chat": telegram_chat.strip(),
        "telegram_api": telegram_api.strip().rstrip("/"),
        "webhook": webhook.strip(),
    }
    if down_delay_minutes is None:
        raw = await _get_raw(session, ALERTS_KEY)
        prev = json.loads(raw) if raw else {}
        if "down_delay_minutes" in prev:
            data["down_delay_minutes"] = _delay_minutes(prev["down_delay_minutes"])
    else:
        data["down_delay_minutes"] = _delay_minutes(down_delay_minutes)
    await _set_raw(session, ALERTS_KEY, json.dumps(data))


# Серверы, по которым уже решено, что делать с падением: {node_id: "sent"|"quiet"}.
# "sent" - алерт «офлайн» ушел, при возврате придет «снова онлайн»; "quiet" -
# падение отмолчали (нода заглушена, каналы выключены, нода впервые увидена уже
# лежащей). Хранится в БД, а не в памяти: задержка до алерта длиннее рестарта
# панели, и после обновления «снова онлайн» не должно теряться.
ALERTS_DOWN_KEY = "alerts_down"


async def get_alerted_down(session: AsyncSession) -> dict[str, str] | None:
    """None = ключа еще нет (первый запуск после обновления)."""
    raw = await _get_raw(session, ALERTS_DOWN_KEY)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): (v if v in ("sent", "back", "sending") else "quiet") for k, v in data.items()}


async def set_alerted_down(session: AsyncSession, data: dict[str, str]) -> None:
    await _set_raw(session, ALERTS_DOWN_KEY, json.dumps(data, sort_keys=True))


async def _move_down_mark(session: AsyncSession, old: str, new: str) -> None:
    """О падении сервера сообщили, а вернули его через «Переподключить»: id новый.
    Отметку переносим, иначе «снова онлайн» не приходило никогда."""
    down = await get_alerted_down(session)
    if not down or old not in down:
        return
    if down.pop(old) != "quiet":
        down[new] = "back"
    await set_alerted_down(session, down)


# Об упавшем headscale уже сообщили. В БД, как и у серверов: после перезапуска
# панели «снова доступен» терялся, а о все еще лежащем сообщали второй раз.
HS_DOWN_KEY = "alerts_hs_down"


async def get_hs_down_sent(session: AsyncSession) -> bool:
    return await _get_raw(session, HS_DOWN_KEY) == "1"


async def set_hs_down_sent(session: AsyncSession, sent: bool) -> None:
    await _set_raw(session, HS_DOWN_KEY, "1" if sent else "0")


# О чем уже сообщили: молчащие агенты (id нод) и проблема с автобэкапом.
AGENTS_SILENT_KEY = "alerts_agents_silent"
BACKUP_FAILED_KEY = "alerts_backup_failed"


async def get_agents_silent_sent(session: AsyncSession) -> set[str]:
    try:
        ids = json.loads(await _get_raw(session, AGENTS_SILENT_KEY) or "[]")
    except ValueError:
        return set()
    return {str(i) for i in ids} if isinstance(ids, list) else set()


async def set_agents_silent_sent(session: AsyncSession, ids: list[str]) -> None:
    await _set_raw(session, AGENTS_SILENT_KEY, json.dumps(ids))


# Алерты, которые ждут повтора (см. alerts.load_unsure). В бэкап не попадают: после
# восстановления архива пришли бы сообщения о давно прошедшем.
ALERTS_UNSENT_KEY = "alerts_unsent"


async def get_alerts_unsent(session: AsyncSession) -> str:
    return await _get_raw(session, ALERTS_UNSENT_KEY) or "[]"


async def set_alerts_unsent(session: AsyncSession, raw: str) -> None:
    await _set_raw(session, ALERTS_UNSENT_KEY, raw)


async def get_backup_failed_sent(session: AsyncSession) -> bool:
    return await _get_raw(session, BACKUP_FAILED_KEY) == "1"


async def set_backup_failed_sent(session: AsyncSession, sent: bool) -> None:
    await _set_raw(session, BACKUP_FAILED_KEY, "1" if sent else "0")


# До какого числа действовал корень CA, о конце срока которого уже сообщили.
CA_EXPIRY_KEY = "alerts_ca_expiry"


async def get_ca_expiry_sent(session: AsyncSession) -> str:
    return await _get_raw(session, CA_EXPIRY_KEY) or ""


async def set_ca_expiry_sent(session: AsyncSession, until: str) -> None:
    await _set_raw(session, CA_EXPIRY_KEY, until)


# Сколько дней хранить журнал действий (0 - всегда).
AUDIT_DAYS_KEY = "audit_retention_days"
# Меньше нельзя: иначе угнанная сессия одной настройкой стирала бы свои следы.
AUDIT_DAYS_MIN = 30


async def get_audit_days(session: AsyncSession, settings) -> int:
    days = _config_int(
        await _get_raw(session, AUDIT_DAYS_KEY) or settings.audit_retention_days, 0)
    return max(days, AUDIT_DAYS_MIN) if days > 0 else 0


async def set_audit_days(session: AsyncSession, days: int) -> None:
    await _set_raw(session, AUDIT_DAYS_KEY, str(days))


def _config_int(value, default) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return int(default)


async def get_backup_config(session: AsyncSession, settings: Settings) -> dict:
    """Эффективная конфигурация автобэкапа: значение из БД, иначе — из env.

    Значение в БД могло прийти не только из API (там его проверяет модель
    BackupConfig), но и из старого архива или правкой руками. Битый JSON или
    строка вместо числа роняли цикл автобэкапа на каждом круге, а keep < 1
    при ротации стирал все прежние архивы. Поэтому негодное поле берем из env,
    keep не меньше 1, отрицательный интервал - то же, что 0 (автобэкап выключен).
    """
    raw = await _get_raw(session, BACKUP_KEY)
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    interval = _config_int(
        data.get("interval_hours", settings.backup_interval_hours),
        settings.backup_interval_hours,
    )
    keep = _config_int(data.get("keep", settings.backup_keep), settings.backup_keep)
    return {"interval_hours": max(interval, 0), "keep": max(keep, 1)}


async def set_backup_config(
    session: AsyncSession, interval_hours: int, keep: int
) -> None:
    await _set_raw(
        session,
        BACKUP_KEY,
        json.dumps({"interval_hours": int(interval_hours), "keep": int(keep)}),
    )


JOIN_KEY = "join_scripts"  # {токен: {script, os, expires_at}} — ссылки на подключение


@serialized
async def save_join_script(
    session: AsyncSession, token: str, script: str, os_name: str, expires_at: str,
    *, key_id: str = "", name: str = "", by: str = "", reconnect: bool = False, kind: str = "",
) -> None:
    """Положить скрипт подключения под токеном, чтобы его можно было скачать одной
    командой. Живёт столько же, сколько одноразовый ключ внутри него: ссылка ровно
    настолько же секретна, и переживать ключ ей незачем.

    key_id, name, by, reconnect и kind - для списка выданных приглашений (list_invites)."""
    raw = await _get_raw(session, JOIN_KEY)
    data = json.loads(raw) if raw else {}
    now = datetime.now(timezone.utc).isoformat()
    data = {t: v for t, v in data.items() if str(v.get("expires_at", "")) > now}
    data[token] = {
        "script": script, "os": os_name, "expires_at": expires_at, "created_at": now,
        "key_id": str(key_id), "name": name, "by": by, "reconnect": reconnect, "kind": kind,
    }
    await _set_raw(session, JOIN_KEY, json.dumps(data, ensure_ascii=False))


async def list_invites(session: AsyncSession) -> list[dict]:
    """Приглашения, срок которых не вышел, без токенов и скриптов."""
    raw = await _get_raw(session, JOIN_KEY)
    now = datetime.now(timezone.utc).isoformat()
    return [
        {k: v for k, v in item.items() if k != "script"}
        for item in (json.loads(raw) if raw else {}).values()
        # запись до 0.44 не помнит своего ключа, отозвать ее нечем
        if item.get("key_id") and str(item.get("expires_at", "")) > now
    ]


@serialized
async def drop_invite(session: AsyncSession, key_id: str) -> None:
    """Закрыть ссылку с этим ключом: сам ключ удаляет вызывающий."""
    raw = await _get_raw(session, JOIN_KEY)
    data = json.loads(raw) if raw else {}
    left = {t: v for t, v in data.items() if v.get("key_id") != str(key_id)}
    if len(left) != len(data):
        await _set_raw(session, JOIN_KEY, json.dumps(left, ensure_ascii=False))
    await drop_enroll_name(session, key_id)
    await drop_enroll_kinds(session, [str(key_id)])


# Сколько ссылка живет ПОСЛЕ первой выдачи. Прямая одноразовость здесь вредит:
# человек запускает команду, та падает на полпути (забыл sudo, нет сети), он
# повторяет - и получает 404 вместо установки. Десять минут покрывают повторы
# того, кто сейчас стоит у консоли, и закрывают ссылку задолго до конца часа.
_JOIN_GRACE_S = 600


@serialized
async def take_join_script(session: AsyncSession, token: str) -> str | None:
    """Выдать скрипт и отметить ссылку как выданную.

    Без отметки ссылка жила целый час, и любой, кто ее увидел (плечо, чат,
    история браузера), мог подключить в сеть СВОЮ машину - и если успевал первым,
    панель применяла к ней настройки, приготовленные для своей.
    """
    raw = await _get_raw(session, JOIN_KEY)
    data = json.loads(raw) if raw else {}
    item = data.get(token)
    if not item:
        return None
    now = datetime.now(timezone.utc)
    if str(item.get("expires_at", "")) <= now.isoformat():
        return None  # протух вместе с ключом
    first = item.get("first_at")
    if first:
        try:
            if (now - datetime.fromisoformat(first)).total_seconds() > _JOIN_GRACE_S:
                return None
        except (ValueError, TypeError):
            return None  # испорченная отметка - считаем ссылку выданной
    else:
        item["first_at"] = now.isoformat()
        data[token] = item
        await _set_raw(session, JOIN_KEY, json.dumps(data, ensure_ascii=False))
    return str(item.get("script") or "")
