"""Ссылки панели на ноды по id и их чистка, когда ноду удалили мимо панели.

Правила доступа, заметки о нодах (тип, «админ», шлюз выхода), направления,
настройки агента и имена внутри сети держат id ноды headscale. Удаление в
панели снимает их сразу (api/nodes.delete_node). Нода, удаленная прямо в
headscale (`headscale nodes delete`, истечение и чистка, сбой), оставляла их
висеть: в политике такое правило инертно, но в «Доступах» оно выглядит
действующим, агентская запись будит алерт «агент молчит», а сам id ждет, не
достанется ли он кому-то еще.

Достаться он может. В 0.29 headscale заводит id с AUTOINCREMENT (sqlite) или
последовательностью (Postgres) и в живой базе их не повторяет. Но база
headscale, поднятая заново или возвращенная из старой копии при живой базе
панели, снова раздает id с единицы: новая машина получала бы чужой флаг
«админ», чужие правила и маршруты. Поэтому id сверяется с отпечатком ноды
(machineKey и время регистрации): id, который занят другой машиной, считается
ссылкой на исчезнувшую ноду - и в политике (strip_stale), и при чистке.

Чистка осторожная: только по успешному и полному списку нод, только после того,
как нода не видна GONE_GRACE подряд, и не тогда, когда разом исчезает большая
часть сети (MASS_MIN) - это похоже на сбой или подмененную базу, а не на
удаление. Каждое снятие пишется в журнал.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app import audit, settings_store

log = logging.getLogger("noderoost.noderefs")

# {"fp": {id: {"mkey": ..., "created": ...}}, "gone": {id: iso}, "held": [ids]}
IDENT_KEY = "node_ident"
# Сколько нода должна не появляться в списке, прежде чем снять ссылки на нее.
GONE_GRACE = timedelta(minutes=5)
# Разом исчезло больше нод, чем осталось, и больше этого числа - не чистим.
MASS_MIN = 3
AUDIT_USER = "system"


def _norm_ts(value: object) -> str:
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def fingerprint(node: dict) -> dict:
    """Чем машина отличается от другой с тем же id. Пусто - сравнить не с чем."""
    mkey = str(node.get("machineKey") or "").strip().lower()
    mkey = mkey.removeprefix("mkey:")
    if not mkey:
        return {}
    out = {"mkey": mkey}
    created = _norm_ts(node.get("createdAt")) if node.get("createdAt") else ""
    if created:
        out["created"] = created
    return out


def _other_machine(saved: object, now: dict) -> bool:
    """Отпечаток сохранен и не совпадает: id занят другой машиной.

    machineKey обязателен с обеих сторон, время регистрации - подтверждение,
    если есть у обеих: смена одного только формата поля не должна выглядеть как
    чужая машина и снимать все настройки сети.
    """
    if not isinstance(saved, dict) or not saved.get("mkey") or not now.get("mkey"):
        return False
    if saved["mkey"] == now["mkey"]:
        return False
    if saved.get("created") and now.get("created"):
        return saved["created"] != now["created"]
    return True


def _parse_since(value: object) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    if ts is not None and ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _load(raw: str | None) -> dict:
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    fp = data.get("fp") if isinstance(data.get("fp"), dict) else {}
    gone = data.get("gone") if isinstance(data.get("gone"), dict) else {}
    held = data.get("held") if isinstance(data.get("held"), list) else []
    return {"fp": fp, "gone": gone, "held": [str(x) for x in held]}


async def load(session: AsyncSession) -> dict:
    return _load(await settings_store.get_raw(session, IDENT_KEY))


def stale_ids(nodes: list[dict], ident: dict) -> set[str]:
    """id из списка нод, которые теперь принадлежат другой машине."""
    saved = ident.get("fp") or {}
    out: set[str] = set()
    for n in nodes or []:
        nid = str(n.get("id", ""))
        if nid and nid in saved and _other_machine(saved[nid], fingerprint(n)):
            out.add(nid)
    return out


def _refs_node(sel: object, ids: set[str]) -> bool:
    return isinstance(sel, dict) and sel.get("kind") == "node" and str(sel.get("value")) in ids


def strip_stale(
    ids: set[str], rules: list[dict], meta: dict, directions: dict
) -> tuple[list[dict], dict, dict]:
    """Состояние панели без ссылок на ноды `ids` - для сборки политики.

    Хранимое не трогает: чистка с журналом - дело prune, а политика до нее не
    должна выдавать новой машине права прежней.
    """
    if not ids:
        return rules, meta, directions
    rules = [
        r for r in rules
        if not (_refs_node(r.get("src"), ids) or _refs_node(r.get("dst"), ids))
    ]
    clean_meta: dict = {}
    for nid, entry in meta.items():
        if str(nid) in ids:
            continue
        if isinstance(entry, dict):
            entry = dict(entry)
            via = [str(v) for v in entry.get("exit_via") or [] if str(v) not in ids]
            if via:
                entry["exit_via"] = via
            else:
                entry.pop("exit_via", None)
            if str(entry.get("force_exit") or "") in ids:
                entry.pop("force_exit", None)
        clean_meta[nid] = entry
    clean_dirs: dict = {}
    for did, d in directions.items():
        if not isinstance(d, dict) or str(d.get("via") or "") in ids:
            continue
        src = d.get("src")
        if isinstance(src, list):
            d = {**d, "src": [s for s in src if str(s) not in ids]}
        elif isinstance(src, str) and src in ids:
            d = {**d, "src": []}
        clean_dirs[did] = d
    return rules, clean_meta, clean_dirs


def referenced_ids(
    rules: list[dict], meta: dict, directions: dict, agents: dict, records: list[dict]
) -> set[str]:
    """Все id нод, на которые ссылается состояние панели."""
    out: set[str] = set()
    for r in rules or []:
        for side in ("src", "dst"):
            sel = r.get(side) if isinstance(r, dict) else None
            if isinstance(sel, dict) and sel.get("kind") == "node":
                out.add(str(sel.get("value") or ""))
    for nid, entry in (meta or {}).items():
        out.add(str(nid))
        if isinstance(entry, dict):
            out |= {str(v) for v in entry.get("exit_via") or []}
            out.add(str(entry.get("force_exit") or ""))
    for d in (directions or {}).values():
        if not isinstance(d, dict):
            continue
        out.add(str(d.get("via") or ""))
        src = d.get("src")
        if isinstance(src, list):
            out |= {str(s) for s in src}
    out |= {str(k) for k in (agents or {})}
    out |= {str(r.get("node_id") or "") for r in records or [] if isinstance(r, dict)}
    out.discard("")
    return out


async def _forget(session: AsyncSession, node_id: str) -> None:
    """То же, что делает удаление ноды в панели (api/nodes.delete_node)."""
    for nid in await settings_store.drop_gateway(session, node_id):
        await settings_store.set_agent_use_exit(session, nid, "")
    await settings_store.clear_node_meta(session, node_id)
    await settings_store.forget_node_refs(session, node_id)


async def prune(
    session: AsyncSession, nodes: list[dict], now: datetime | None = None
) -> list[str]:
    """Снять ссылки на ноды, которых больше нет в headscale. Возвращает id,
    ссылки на которые сняты (вызывающему - перепушить политику).

    `nodes` - ПОЛНЫЙ список, только что успешно полученный от headscale. Пустой
    список или нода без id - не повод что-то снимать: это сбой ответа.
    """
    if not nodes or any(not str(n.get("id", "")) for n in nodes):
        return []
    now = now or datetime.now(timezone.utc)
    present = {str(n["id"]): n for n in nodes}
    async with settings_store.atomic_update(session):
        state = await load(session)
        stale = stale_ids(nodes, state)
        pending_raw = await settings_store.get_raw(session, settings_store.PENDING_META_KEY)
        try:
            pending = json.loads(pending_raw) if pending_raw else {}
        except ValueError:
            pending = {}
        # Ноды, ждущие переподключения: их ссылки переведет на новый id
        # claim_pending_meta, снимать их нельзя.
        waiting = {
            str(v.get("old_id") or "")
            for v in (pending.values() if isinstance(pending, dict) else [])
            if isinstance(v, dict)
        }
        refs = referenced_ids(
            await settings_store.get_acl_rules(session),
            await settings_store.get_node_meta(session),
            await settings_store.get_routing(session),
            await settings_store.get_agent_all(session),
            await settings_store.get_dns_records(session),
        )
        absent = refs - present.keys() - waiting
        # id, занятый другой машиной, на который ничего не ссылается, снимать
        # нечего: достаточно обновить отпечаток.
        stale &= refs

        gone: dict[str, str] = {}
        confirmed: list[str] = []
        for nid in sorted(absent):
            since_ts = _parse_since(state["gone"].get(nid))
            if since_ts is None or since_ts > now:
                gone[nid] = now.isoformat()
                continue
            gone[nid] = since_ts.isoformat()
            if now - since_ts >= GONE_GRACE:
                confirmed.append(nid)

        held: list[str] = []
        if len(confirmed) > MASS_MIN and len(confirmed) > len(present):
            # Исчезла большая часть сети - так выглядит сбой или подмененная
            # база headscale, а не удаление. Ссылки на исчезнувших инертны (в
            # политику они не попадают), а права на id, занятый другой машиной,
            # закрывает сверка отпечатков. Решение - за администратором.
            held, confirmed = confirmed, []
        new_hold = bool(held) and sorted(held) != sorted(state["held"])

        purge = sorted(set(confirmed) | stale)
        for nid in purge:
            await _forget(session, nid)
        for nid in confirmed:
            gone.pop(nid, None)

        # Ответ без machineKey не стирает сохраненный отпечаток.
        fp = {
            nid: f for nid, n in present.items()
            if (f := fingerprint(n) or state["fp"].get(nid))
        }
        # Отпечатки исчезнувших, на которых еще висят ссылки, храним: по ним
        # видно, что id потом занял кто-то другой.
        for nid in gone:
            if nid in state["fp"]:
                fp.setdefault(nid, state["fp"][nid])
        new_state = {"fp": fp, "gone": gone, "held": held}
        if new_state != state:
            await settings_store.set_raw(session, IDENT_KEY, json.dumps(new_state, sort_keys=True))

    # Журнал - после записи настроек: audit.record делает свой commit.
    if new_hold:
        log.warning(
            "из headscale разом исчезли %d нод при %d оставшихся - ссылки на них "
            "не снимаю: %s", len(held), len(present), ", ".join(held),
        )
        await audit.record(
            session, AUDIT_USER, "node_refs_held", ",".join(held),
            f"исчезли разом {len(held)} нод при {len(present)} в сети: "
            "ссылки оставлены, проверьте headscale",
        )
    for nid in confirmed:
        log.warning("нода %s удалена мимо панели - ссылки на нее сняты", nid)
        await audit.record(
            session, AUDIT_USER, "node_refs_cleanup", nid,
            "нода удалена в headscale мимо панели: правила, заметки, направления, "
            "агент и имена сняты",
        )
    for nid in sorted(stale):
        log.warning("id %s занят другой машиной - настройки прежней ноды сняты", nid)
        await audit.record(
            session, AUDIT_USER, "node_id_reused", nid,
            "id достался другой машине (machineKey не совпал): права и настройки "
            "прежней ноды сняты",
        )
    return purge
