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

Id, занятый другой машиной, проходит ту же защиту. Права прежней ноды политика
закрывает сразу (strip_stale по сохраненному отпечатку), а хранимое снимается
только через GONE_GRACE и не при массовой смене машин: база headscale, поднятая
с нуля, раздает id 1..N заново и в другом порядке, и немедленная чистка стерла
бы настройки всей сети. Снимается только то, что было записано за id на момент
обнаружения (снимок): заданное администратором для новой машины после этого
остается. Пока снимок не снят, отложенный перенос настроек на этот id
(claim_pending_meta) ждет - иначе он смешал бы прежнюю ноду с новой.
"""

from __future__ import annotations

import hashlib
import json
import logging
import string
from collections import Counter
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app import audit, settings_store

log = logging.getLogger("noderoost.noderefs")

# {"fp": {id: {"mkey": ..., "created": ...}}, "gone": {id: iso}, "held": [ids],
#  "reused": {id: {"since": iso, "snap": {...}}}}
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


def _key_shape(mkey: str) -> tuple[int, bool]:
    return len(mkey), all(c in string.hexdigits for c in mkey)


def _other_machine(saved: object, now: dict) -> bool:
    """Отпечаток сохранен и не совпадает: id занят другой машиной.

    machineKey обязателен с обеих сторон, время регистрации - подтверждение,
    если есть у обеих: смена одного только формата поля не должна выглядеть как
    чужая машина и снимать все настройки сети. По той же причине ключи разного
    вида (длина, hex или нет) не сравниваются: /api/v1 и v0 отдают
    «mkey:<hex>», но если формат API когда-нибудь разойдется, переход с одного
    на другой не должен выглядеть как смена всех машин.
    """
    if not isinstance(saved, dict) or not saved.get("mkey") or not now.get("mkey"):
        return False
    if saved["mkey"] == now["mkey"]:
        return False
    if _key_shape(str(saved["mkey"])) != _key_shape(now["mkey"]):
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
    reused = data.get("reused") if isinstance(data.get("reused"), dict) else {}
    return {
        "fp": fp, "gone": gone, "held": [str(x) for x in held],
        "reused": {str(k): v for k, v in reused.items() if isinstance(v, dict)},
    }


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


async def claim_blocked(session: AsyncSession, nodes: list[dict]) -> set[str]:
    """id, на которые отложенный перенос настроек пока нельзя: за ними еще
    числятся настройки прежней машины (см. prune). Только чтение - вызывается
    из-под atomic_update в claim_pending_meta."""
    state = await load(session)
    return stale_ids(nodes, state) | set(state["reused"])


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


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _dir_refs(d: dict) -> dict:
    """Поля направления, которыми оно ссылается на ноды. Остальное (адреса,
    время резолва) обновляет фоновое обновление - по ним снимок не сверяем."""
    src = d.get("src")
    return {"via": str(d.get("via") or ""), "src": [str(s) for s in src] if isinstance(src, list) else src}


def _agent_desired(entry: dict) -> dict:
    from app.settings_store import _AGENT_INSTALL_FIELDS

    return {k: v for k, v in entry.items() if k not in _AGENT_INSTALL_FIELDS}


def _token_hash(entry: dict) -> str:
    token = str(entry.get("token") or "")
    return hashlib.sha256(token.encode()).hexdigest() if token else ""


def snapshot(
    nid: str, rules: list[dict], meta: dict, directions: dict, agents: dict,
    records: list[dict], pending: dict,
) -> dict:
    """Что записано за id `nid` сейчас: настройки прежней машины, когда id
    достался другой. Токен агента - только хешем: копия секрета ни к чему."""
    one = {nid}
    agent = agents.get(nid) if isinstance(agents.get(nid), dict) else None
    return {
        "rules": sorted(
            _canon(r) for r in rules or []
            if isinstance(r, dict) and (_refs_node(r.get("src"), one) or _refs_node(r.get("dst"), one))
        ),
        "meta": meta.get(nid) if isinstance(meta.get(nid), dict) else None,
        "via": sorted(
            str(k) for k, e in (meta or {}).items()
            if isinstance(e, dict) and (
                nid in [str(v) for v in e.get("exit_via") or []]
                or str(e.get("force_exit") or "") == nid
            )
        ),
        "dirs": {
            str(did): _dir_refs(d) for did, d in (directions or {}).items()
            if isinstance(d, dict) and (
                str(d.get("via") or "") == nid
                or nid in [str(s) for s in d.get("src") or [] if isinstance(d.get("src"), list)]
            )
        },
        "agent": (
            {"token": _token_hash(agent), "desired": _canon(_agent_desired(agent))}
            if agent is not None else None
        ),
        "dns": sorted(
            _canon(r) for r in records or []
            if isinstance(r, dict) and str(r.get("node_id") or "") == nid
        ),
        "pending": sorted(
            str(name) for name, e in (pending or {}).items()
            if isinstance(e, dict) and str(e.get("old_id") or "") == nid
        ),
    }


async def _forget_snapshot(session: AsyncSession, nid: str, snap: dict) -> None:
    """Снять за id `nid` только то, что было в снимке и с тех пор не менялось.

    Что администратор задал уже новой машине (новое правило, измененное поле
    заметки, другие источники направления), остается за ней.
    """
    from app.settings_store import _AGENT_INSTALL_FIELDS, NODE_META_KEY, PENDING_META_KEY

    one = {nid}
    rules = await settings_store.get_acl_rules(session)
    left = Counter(snap.get("rules") or [])
    kept = []
    for r in rules:
        c = _canon(r)
        if left[c] > 0 and (_refs_node(r.get("src"), one) or _refs_node(r.get("dst"), one)):
            left[c] -= 1
            continue
        kept.append(r)
    if len(kept) != len(rules):
        await settings_store.set_acl_rules(session, kept)

    old_meta = snap.get("meta") if isinstance(snap.get("meta"), dict) else None
    if snap.get("via") or (old_meta and old_meta.get("exit_gateway")):
        # Прежняя нода была шлюзом: устройства, выходившие через нее, не
        # должны оказаться за новой машиной.
        for device in await settings_store.drop_gateway(session, nid):
            await settings_store.set_agent_use_exit(session, device, "")
    if old_meta is not None:
        meta = await settings_store.get_node_meta(session)
        cur = meta.get(nid)
        if isinstance(cur, dict):
            rest = {k: v for k, v in cur.items() if k not in old_meta or old_meta[k] != v}
            if rest != cur:
                if rest:
                    meta[nid] = rest
                else:
                    meta.pop(nid, None)
                await settings_store.set_raw(session, NODE_META_KEY, json.dumps(meta, ensure_ascii=False))

    snap_dirs = snap.get("dirs") or {}
    directions = await settings_store.get_routing(session)
    out_dirs, touched = {}, False
    for did, d in directions.items():
        if isinstance(d, dict) and str(did) in snap_dirs and _dir_refs(d) == snap_dirs[str(did)]:
            if str(d.get("via") or "") == nid:
                touched = True
                continue
            src = d.get("src")
            if isinstance(src, list):
                new_src = [s for s in src if str(s) != nid]
                if new_src != src:
                    touched = True
                    if not new_src and d.get("src_kind", "node") == "node":
                        continue
                    d = {**d, "src": new_src}
        out_dirs[did] = d
    if touched:
        await settings_store.set_routing(session, out_dirs)

    old_agent = snap.get("agent") if isinstance(snap.get("agent"), dict) else None
    agents = await settings_store.get_agent_all(session)
    cur_agent = agents.get(nid)
    if old_agent is not None and isinstance(cur_agent, dict):
        entry = dict(cur_agent)
        if old_agent.get("token") and _token_hash(entry) == old_agent["token"]:
            # агент прежней машины: его токен новой не принадлежит
            for field in _AGENT_INSTALL_FIELDS:
                entry.pop(field, None)
        if _canon(_agent_desired(entry)) == old_agent.get("desired"):
            entry = {k: v for k, v in entry.items() if k in _AGENT_INSTALL_FIELDS}
        if entry != cur_agent:
            if entry:
                agents[nid] = entry
            else:
                agents.pop(nid, None)
            await settings_store.set_agent_all(session, agents)

    records = await settings_store.get_dns_records(session)
    left = Counter(snap.get("dns") or [])
    kept_records = []
    for r in records:
        c = _canon(r)
        if left[c] > 0 and str(r.get("node_id") or "") == nid:
            left[c] -= 1
            continue
        kept_records.append(r)
    if len(kept_records) != len(records):
        await settings_store.set_dns_records(session, kept_records)

    names = set(snap.get("pending") or [])
    if names:
        raw = await settings_store.get_raw(session, PENDING_META_KEY)
        try:
            pending = json.loads(raw) if raw else {}
        except ValueError:
            pending = {}
        if isinstance(pending, dict):
            kept_pending = {
                name: e for name, e in pending.items()
                if not (name in names and isinstance(e, dict) and str(e.get("old_id") or "") == nid)
            }
            if len(kept_pending) != len(pending):
                await settings_store.set_raw(
                    session, PENDING_META_KEY, json.dumps(kept_pending, ensure_ascii=False)
                )


async def prune(
    session: AsyncSession, nodes: list[dict], now: datetime | None = None
) -> list[str]:
    """Снять ссылки на ноды, которых больше нет в headscale, и настройки прежних
    машин на id, которые headscale отдал другим. Возвращает id, ссылки на
    которые сняты (вызывающему - перепушить политику).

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
        if not isinstance(pending, dict):
            pending = {}
        # Ноды, ждущие переподключения: их ссылки переведет на новый id
        # claim_pending_meta, снимать их нельзя.
        waiting = {str(v.get("old_id") or "") for v in pending.values() if isinstance(v, dict)}
        rules = await settings_store.get_acl_rules(session)
        meta = await settings_store.get_node_meta(session)
        directions = await settings_store.get_routing(session)
        agents = await settings_store.get_agent_all(session)
        records = await settings_store.get_dns_records(session)
        refs = referenced_ids(rules, meta, directions, agents, records)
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

        # Id, занятые другой машиной: снимок того, что за ними записано, и
        # отсчет GONE_GRACE. Политика права прежней ноды уже не выдает.
        reused: dict[str, dict] = {}
        noticed: list[str] = []
        reused_confirmed: list[str] = []
        for nid in sorted(stale):
            mark = state["reused"].get(nid) or {}
            since_ts = _parse_since(mark.get("since"))
            if since_ts is None or since_ts > now or not isinstance(mark.get("snap"), dict):
                reused[nid] = {
                    "since": now.isoformat(),
                    "snap": snapshot(nid, rules, meta, directions, agents, records, pending),
                }
                noticed.append(nid)
                continue
            reused[nid] = {"since": since_ts.isoformat(), "snap": mark["snap"]}
            if now - since_ts >= GONE_GRACE:
                reused_confirmed.append(nid)

        held: list[str] = []
        candidates = confirmed + reused_confirmed
        if len(candidates) > MASS_MIN and len(candidates) > len(present) - len(stale):
            # Исчезла или сменила машины большая часть сети - так выглядит сбой
            # или подмененная база headscale, а не удаление. Ссылки на
            # исчезнувших инертны (в политику они не попадают), а права на id,
            # занятый другой машиной, закрывает сверка отпечатков. Решение - за
            # администратором.
            held = sorted(candidates)
            confirmed, reused_confirmed = [], []
        new_hold = bool(held) and held != sorted(state["held"])

        for nid in confirmed:
            await _forget(session, nid)
            gone.pop(nid, None)
        for nid in reused_confirmed:
            await _forget_snapshot(session, nid, reused.pop(nid)["snap"])
        purge = sorted(set(confirmed) | set(reused_confirmed))

        fp = {}
        for nid, n in present.items():
            if nid in reused:
                # Пока настройки прежней машины не сняты, храним ее отпечаток:
                # по нему strip_stale закрывает ее права в политике.
                fp[nid] = state["fp"][nid]
            elif f := fingerprint(n) or state["fp"].get(nid):
                # Ответ без machineKey не стирает сохраненный отпечаток.
                fp[nid] = f
        # Отпечатки исчезнувших, на которых еще висят ссылки, храним: по ним
        # видно, что id потом занял кто-то другой.
        for nid in gone:
            if nid in state["fp"]:
                fp.setdefault(nid, state["fp"][nid])
        new_state = {"fp": fp, "gone": gone, "held": held, "reused": reused}
        if new_state != state:
            await settings_store.set_raw(session, IDENT_KEY, json.dumps(new_state, sort_keys=True))

    # Журнал - после записи настроек: audit.record делает свой commit.
    if noticed:
        log.warning(
            "id %s заняты другими машинами - права прежних нод закрыты, их настройки "
            "будут сняты через %s", ", ".join(noticed), GONE_GRACE,
        )
        await audit.record(
            session, AUDIT_USER, "node_id_reused", ",".join(noticed),
            "id достался другой машине (machineKey не совпал): права прежней ноды "
            "закрыты, ее настройки будут сняты, если машина не вернется",
        )
    if new_hold:
        log.warning(
            "из headscale разом исчезли или сменили машину %d нод при %d в сети - "
            "ссылки на них не снимаю: %s", len(held), len(present), ", ".join(held),
        )
        await audit.record(
            session, AUDIT_USER, "node_refs_held", ",".join(held),
            f"исчезли или сменили машину разом {len(held)} нод при {len(present)} в "
            "сети: ссылки оставлены, проверьте headscale",
        )
    for nid in confirmed:
        log.warning("нода %s удалена мимо панели - ссылки на нее сняты", nid)
        await audit.record(
            session, AUDIT_USER, "node_refs_cleanup", nid,
            "нода удалена в headscale мимо панели: правила, заметки, направления, "
            "агент и имена сняты",
        )
    for nid in reused_confirmed:
        log.warning("id %s занят другой машиной - настройки прежней ноды сняты", nid)
        await audit.record(
            session, AUDIT_USER, "node_refs_cleanup", nid,
            "id достался другой машине: правила, заметки, направления, агент и "
            "имена прежней ноды сняты, заданное для новой оставлено",
        )
    return purge
