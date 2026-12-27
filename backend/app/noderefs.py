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
(machineKey и время регистрации). Пока id занят другой машиной:
- политика не выдает по нему ничего из сохраненного (strip_stale);
- одобрения маршрутов, имена внутри сети, перенос отложенных настроек и
  алерты этот id пропускают;
- любая правка, которая записала бы настройки за этот id или сослалась на
  него, отвечает 409 (refuse_taken): иначе новое смешалось бы с настройками
  прежней машины, и отделить одно от другого потом было бы нельзя.
Выход один - «принять машину» (accept): настройки прежней снимаются, отпечаток
становится новым. Сам коллектор занятые id не снимает никогда: ноды в поднятую
заново сеть возвращаются по одной, и чистка по времени стерла бы настройки всей
сети раньше, чем администратор успеет вернуть старую базу headscale.

Чистка осторожная: только по успешному и полному списку нод, только после
GONE_GRACE, и не тогда, когда разом исчезает большая часть сети (MASS_MIN) -
это похоже на сбой или подмененную базу, а не на удаление. В счет идут только
ноды, которые панель недавно видела живыми: старые ссылки на давно удаленные
ноды массовым событием не считаются. Каждое снятие пишется в журнал. Удержанное
снимает администратор: gone_list показывает, что держится, forget_gone снимает.
"""

from __future__ import annotations

import json
import logging
import string
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import audit, settings_store

log = logging.getLogger("noderoost.noderefs")

# {"fp": {id: {"mkey": ..., "created": ...}},
#  "gone": {id: {"since": iso, "seen": bool, "mass": true?, "name": str?}}, "held": [ids],
#  "reused": {id: {"since": iso}}}
IDENT_KEY = "node_ident"
# Сколько нода должна не появляться в списке, прежде чем снять ссылки на нее.
GONE_GRACE = timedelta(minutes=5)
# Разом исчезло больше нод, чем осталось, и больше этого числа - не чистим.
MASS_MIN = 3
AUDIT_USER = "system"

# Отказ правке, которая записала бы настройки за занятый id. Текст - он же
# ключ перевода в интерфейсе, code - признак для кнопки «Принять машину».
REUSED_MSG = (
    "Эта нода получила id, который раньше принадлежал другой машине. Сначала "
    "примите машину в карточке ноды: настройки прежней будут сняты."
)
REUSED_CODE = "node_id_reused"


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




def reused_conflict(ids: set[str] | list[str]) -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT,
        {"msg": REUSED_MSG, "code": REUSED_CODE, "ids": sorted({str(i) for i in ids})},
    )


async def taken_ids(session: AsyncSession, nodes: list[dict]) -> set[str]:
    """id из свежего списка нод, которые сейчас заняты другой машиной."""
    return stale_ids(nodes, await load(session))


async def refuse_taken(session: AsyncSession, nodes, ids) -> None:
    """409, если среди `ids` есть id, занятый другой машиной (см. модуль).

    `nodes` - свежий список нод или корутина-функция, которая его вернет: без
    сохраненного отпечатка у этих id список не нужен, и headscale не спрашиваем.
    """
    wanted = {str(i) for i in ids if str(i)}
    state = await load(session)
    if not wanted & set(state["fp"]):
        return
    if callable(nodes):
        nodes = await nodes()
    hit = wanted & stale_ids(nodes, state)
    if hit:
        raise reused_conflict(hit)


async def _forget(session: AsyncSession, node_id: str) -> None:
    """То же, что делает удаление ноды в панели (api/nodes.delete_node)."""
    for nid in await settings_store.drop_gateway(session, node_id):
        await settings_store.set_agent_use_exit(session, nid, "")
    await settings_store.clear_node_meta(session, node_id)
    await settings_store.forget_node_refs(session, node_id)


async def _forget_reused(session: AsyncSession, node_id: str) -> None:
    """Снять за id все настройки прежней машины.

    Правки за занятый id запрещены (refuse_taken), поэтому все, что за ним
    записано, - прежней машины. Остается только учет одобрений, сделанных
    панелью (panel_approved): по нему reconcile_approvals отзовет у новой машины
    маршруты, которые панель одобряла прежней, если headscale их держит.
    """
    agents = await settings_store.get_agent_all(session)
    owned = list((agents.get(node_id) or {}).get("panel_approved") or [])
    await _forget(session, node_id)
    if owned:
        agents = await settings_store.get_agent_all(session)
        agents[node_id] = {"panel_approved": owned}
        await settings_store.set_agent_all(session, agents)


async def status_names(session: AsyncSession) -> dict[str, str]:
    """Ноды, которые коллектор видел в прошлом цикле (таблица статусов), с
    именами. При первом обновлении с версии без отпечатков это единственная история."""
    from app.models import NodeStatus

    rows = await session.execute(select(NodeStatus.node_id, NodeStatus.name))
    return {str(nid): str(name or "") for nid, name in rows}


async def _stored_refs(session: AsyncSession) -> set[str]:
    return referenced_ids(
        await settings_store.get_acl_rules(session),
        await settings_store.get_node_meta(session),
        await settings_store.get_routing(session),
        await settings_store.get_agent_all(session),
        await settings_store.get_dns_records(session),
    )


def _gone_mark(mark: object, seen_default: bool) -> tuple[datetime | None, bool]:
    if isinstance(mark, dict):
        return _parse_since(mark.get("since")), bool(mark.get("seen"))
    return _parse_since(mark), seen_default  # формат до 0.32: только время


async def prune(
    session: AsyncSession, nodes: list[dict], now: datetime | None = None
) -> list[str]:
    """Снять ссылки на ноды, которых больше нет в headscale, и отметить id,
    которые headscale отдал другим машинам. Возвращает id, ссылки на которые
    сняты (вызывающему - перепушить политику).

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
        refs = await _stored_refs(session)
        waiting = await settings_store.waiting_ids(session, now)
        absent = refs - present.keys() - waiting
        # Сколько нод осталось собой: машины на чужих id в счет не идут.
        own = len(present) - len(stale)
        # id, занятый другой машиной, на который ничего не ссылается, снимать
        # нечего: достаточно обновить отпечаток.
        stale &= refs
        # Кого панель видела живым: отпечатки и прошлые статусы коллектора.
        names = await status_names(session) if absent else {}
        seen = set(state["fp"]) | names.keys()

        gone: dict[str, dict] = {}
        confirmed: list[str] = []
        vanished: list[str] = []
        for nid in sorted(absent):
            since_ts, was_seen = _gone_mark(state["gone"].get(nid), nid in state["fp"])
            if since_ts is None or since_ts > now:
                gone[nid] = {"since": now.isoformat(), "seen": nid in seen}
                # Имя запоминаем сейчас: статус исчезнувшей ноды коллектор сотрет
                # в этом же цикле, а в списке удержанных нужно имя, а не номер.
                if names.get(nid):
                    gone[nid]["name"] = names[nid]
                if nid in seen:
                    vanished.append(nid)
                continue
            gone[nid] = {"since": since_ts.isoformat(), "seen": was_seen}
            mark = state["gone"].get(nid)
            if isinstance(mark, dict):
                if mark.get("mass"):
                    gone[nid]["mass"] = True
                if mark.get("name"):
                    gone[nid]["name"] = str(mark["name"])
            if now - since_ts >= GONE_GRACE:
                confirmed.append(nid)

        reused: dict[str, dict] = {}
        noticed: list[str] = []
        for nid in sorted(stale):
            since_ts = _parse_since((state["reused"].get(nid) or {}).get("since"))
            if since_ts is None or since_ts > now:
                reused[nid] = {"since": now.isoformat()}
                noticed.append(nid)
                continue
            reused[nid] = {"since": since_ts.isoformat()}

        # Массовость видна в момент пропажи: через GONE_GRACE половина машин уже
        # могла вернуться под другими id, и остаток сошел бы за обычное удаление.
        # Считаем все пропавшие ноды, а не только те, на которые есть ссылки: в сети,
        # где настройки у трех нод из десяти, потеря базы иначе сошла бы за удаление.
        lost = seen - present.keys() - state["gone"].keys() - waiting
        if len(lost) > MASS_MIN and len(lost) > own:
            for nid in vanished:
                gone[nid]["mass"] = True

        # Массовое событие - сбой или подмененная база headscale, а не удаление.
        # Ссылки на исчезнувших инертны (в политику они не попадают), решение -
        # за администратором. Считаются только недавно живые. Удержанное остается
        # удержанным, пока id не вернется.
        prev_held = set(state["held"])
        held = [nid for nid in confirmed if nid in prev_held]
        confirmed = [nid for nid in confirmed if nid not in prev_held]
        recent = [nid for nid in confirmed if gone[nid]["seen"]]
        if not (len(recent) > MASS_MIN and len(recent) > own):
            recent = [nid for nid in recent if gone[nid].get("mass")]
        held += recent
        confirmed = [nid for nid in confirmed if nid not in recent]
        if reused:
            # Есть непринятые машины на чужих id - базу headscale меняли. До
            # решения администратора недавно живых не снимаем вовсе.
            confirmed = [nid for nid in confirmed if not gone[nid]["seen"]]
        held = sorted(held)
        new_hold = bool(set(held) - prev_held)

        lapsed = await settings_store.lapsed_reconnects(session) if confirmed else {}
        labels = {nid: lapsed.get(nid) or gone[nid].get("name") or "" for nid in confirmed}
        for nid in confirmed:
            await _forget(session, nid)
            gone.pop(nid, None)

        fp = {}
        for nid, n in present.items():
            if nid in reused:
                # Пока настройки прежней машины не сняты, храним ее отпечаток:
                # по нему strip_stale и refuse_taken узнают занятый id.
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
            "id %s заняты другими машинами - права прежних нод закрыты, правки за "
            "этими id ждут принятия машины", ", ".join(noticed),
        )
        await audit.record(
            session, AUDIT_USER, "node_id_reused", ",".join(noticed),
            "id достался другой машине (machineKey не совпал): права прежней ноды "
            "закрыты, настройки ждут принятия машины",
        )
    if new_hold:
        log.warning(
            "разом исчезли %d нод при %d в сети - ссылки на них не снимаю: %s", len(held), len(present), ", ".join(held),
        )
        await audit.record(
            session, AUDIT_USER, "node_refs_held", ",".join(held),
            f"исчезли разом {len(held)} нод при {len(present)} в сети: ссылки "
            "оставлены, проверьте headscale",
        )
    for nid in confirmed:
        why = (
            "переподключение не завершили за сутки" if nid in lapsed
            else "нода удалена в headscale мимо панели"
        )
        log.warning("нода %s: %s - ссылки на нее сняты", nid, why)
        await audit.record(
            session, AUDIT_USER, "node_refs_cleanup", nid,
            f"{labels[nid]}: {why}, правила, заметки, направления, агент и имена сняты".removeprefix(": "),
        )
    return confirmed


async def accept(
    session: AsyncSession, nodes: list[dict], ids: list[str]
) -> tuple[list[str], settings_store.TrackedUpdate]:
    """Принять машины на занятых id: снять настройки прежних и запомнить
    отпечатки новых. Вызывающий держит замок политики и пушит политику.
    Возвращает принятые id - те из `ids`, что действительно заняты, - и запись
    об изменениях для отката (settings_store.revert_tracked)."""
    by_id = {str(n.get("id", "")): n for n in nodes}
    async with settings_store.tracked_update(session) as tracked:
        state = await load(session)
        taken = sorted({str(i) for i in ids} & stale_ids(nodes, state))
        for nid in taken:
            await _forget_reused(session, nid)
            f = fingerprint(by_id[nid])
            if f:
                state["fp"][nid] = f
            else:
                state["fp"].pop(nid, None)
            state["reused"].pop(nid, None)
            state["gone"].pop(nid, None)
        if taken:
            state["held"] = [x for x in state["held"] if x not in taken]
            await settings_store.set_raw(session, IDENT_KEY, json.dumps(state, sort_keys=True))
    return taken, tracked


async def restore_marks(session: AsyncSession, before: str | None, ids: list[str]) -> None:
    """Вернуть отметки за `ids`, какими они были в `before` (значение IDENT_KEY до
    accept или forget_gone), после отказа headscale. Только за ними: пока headscale
    отвечал, коллектор мог обновить остальное, а вернуть целиком - стереть это."""
    old, state = _load(before), await load(session)
    for nid in ids:
        for part in ("fp", "gone", "reused"):
            if nid in old[part]:
                state[part][nid] = old[part][nid]
            else:
                state[part].pop(nid, None)
    state["held"] = sorted((set(state["held"]) - set(ids)) | (set(old["held"]) & set(ids)))
    await settings_store.set_raw(session, IDENT_KEY, json.dumps(state, sort_keys=True))


async def gone_list(session: AsyncSession, nodes: list[dict]) -> list[dict]:
    """Исчезнувшие ноды, настройки которых панель держит и сама не снимет:
    пропали разом (held) или ждут, пока примут машины на чужих id (см. prune)."""
    state = await load(session)
    ids = set(state["held"])
    if state["reused"]:
        limit = datetime.now(timezone.utc) - GONE_GRACE
        for nid, mark in state["gone"].items():
            since, _ = _gone_mark(mark, False)
            if since is not None and since <= limit:
                ids.add(str(nid))
    if not ids:
        return []
    ids &= await _stored_refs(session)
    ids -= {str(n.get("id", "")) for n in nodes} | await settings_store.waiting_ids(session)
    meta = await settings_store.get_node_meta(session)
    out = []
    for nid in sorted(ids, key=lambda x: (len(x), x)):
        mark = state["gone"].get(nid)
        entry = meta.get(nid)
        since, _ = _gone_mark(mark, False)
        name = mark.get("name") if isinstance(mark, dict) else ""
        if not name and isinstance(entry, dict):
            name = entry.get("description")  # запись до 0.33 имени не помнит
        out.append({
            "id": nid, "name": str(name or ""),
            "since": since.isoformat() if since else None,
        })
    return out


async def forget_gone(
    session: AsyncSession, nodes: list[dict], ids: list[str]
) -> tuple[list[str], settings_store.TrackedUpdate]:
    """Снять настройки исчезнувших нод по решению администратора. Берутся только
    те id, что панель держит (gone_list) и которых нет в `nodes`. Условия вызова и
    ответ - как у accept."""
    async with settings_store.tracked_update(session) as tracked:
        held = {x["id"] for x in await gone_list(session, nodes)}
        done = sorted({str(i) for i in ids} & held)
        for nid in done:
            await _forget(session, nid)
        if done:
            state = await load(session)
            state["held"] = [x for x in state["held"] if x not in done]
            for nid in done:
                state["gone"].pop(nid, None)
                state["fp"].pop(nid, None)
            await settings_store.set_raw(session, IDENT_KEY, json.dumps(state, sort_keys=True))
    return done, tracked
