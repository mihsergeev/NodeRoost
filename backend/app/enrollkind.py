"""Имя и тип ноды, выбранные при выдаче приглашения («Добавить сервер»).

Раньше их записывало окно в браузере, когда видело подключение: закрыли окно
раньше - и сервер оказывался среди устройств, а машина, которая уже была в сети,
оставалась под прежним именем. Теперь их помнит панель, а ставят коллектор и опрос
окна, кто первым увидит ноду с этим ключом.
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app import audit, exitvia, noderefs, policy_apply, settings_store
from app.config import Settings
from app.hs_client import HeadscaleClient, HeadscaleError
from app.nodekind import editable_tags, guess_kind

log = logging.getLogger("noderoost.enrollkind")


async def apply_name(
    session: AsyncSession, client: HeadscaleClient, settings: Settings, node: dict, nodes: list[dict]
) -> tuple[dict, str, bool]:
    """Дать ноде имя, под которым ее подключали. Ответ: (нода, прежнее имя, если
    переименовали, занято ли имя). Занятое имя - не отказ: машина уже в сети.

    Машина, которая уже была в сети, остается под прежней записью: headscale узнает
    ее по ключу машины. Нода найдена по НАШЕМУ ключу, чужую этим не подменить.
    Вызывающий держит policy_apply.write_lock(). `nodes` - свежий список ВСЕХ нод.
    """
    from fastapi import HTTPException

    from app.api.nodes import refuse_record_name

    key = node.get("preAuthKey") or {}
    key_id = str(key.get("id") or "")
    item = (await settings_store.get_enroll_names(session)).get(key_id)
    if not item or _other_key(item, key):
        return node, "", False
    was, name = str(node.get("givenName") or ""), item["name"]
    if item["done"]:
        return node, item["was"] if was == name else "", item["busy"] and was != name
    node_id = str(node.get("id", ""))
    busy = was != name and any(
        str(o.get("givenName") or "").lower() == name and str(o.get("id", "")) != node_id
        for o in nodes
    )
    if was != name and not busy:
        try:
            await refuse_record_name(session, settings, name)
        except HTTPException:
            busy = True
    reused = ""
    if was and was != name and not busy:
        renamed = await client.rename_node(node_id, name)
        node = (renamed or {}).get("node") or renamed or node
        reused = was
        await audit.record(session, item["by"], "node_rename", node_id, name)
    await settings_store.enroll_name_done(session, key_id, was=reused, busy=busy)
    return node, reused, busy


async def apply_names(
    session: AsyncSession, client: HeadscaleClient, settings: Settings, nodes: list[dict]
) -> None:
    """То же для всех нод по списку коллектора. Сбой повторит следующий проход."""
    names = await settings_store.get_enroll_names(session)
    for n in nodes:
        item = names.get(str((n.get("preAuthKey") or {}).get("id") or ""))
        if not item or item["done"]:
            continue
        try:
            await apply_name(session, client, settings, n, nodes)
        except HeadscaleError as err:
            log.warning("имя новой ноды пока не записано: %s", err)


async def keep_roles(
    session: AsyncSession, client: HeadscaleClient, settings: Settings, nodes: list[dict]
) -> bool:
    """Вернуть роли машине, которая пришла по приглашению под свою прежнюю запись.

    headscale берет роли из ключа, а в приглашении их нет, и доступы «-> роль»
    молча переставали действовать. Роли помним, пока приглашения в ходу; возвращаем
    только той же машине (machineKey) и только после входа по нашему ключу.
    Вызывающий держит policy_apply.write_lock(). `nodes` - свежий список ВСЕХ нод.
    """
    names = await settings_store.get_enroll_names(session)
    saved = await settings_store.get_enroll_roles(session)
    if not names:
        if saved:
            await settings_store.set_enroll_roles(session, {})
        return False
    blocked = await noderefs.claim_blocked(session, nodes) if saved else set()
    state: dict[str, dict] = {}
    restored = False
    for n in nodes:
        nid, mkey = str(n.get("id", "")), str(n.get("machineKey") or "")
        pak = str((n.get("preAuthKey") or {}).get("id") or "")
        now = editable_tags(n)
        was = saved.get(nid) or {}
        lost = [t for t in was.get("tags") or [] if t not in now]
        if (
            lost and mkey and was.get("key") == mkey and was.get("pak") != pak
            and pak in names and nid not in blocked
        ):
            try:
                await policy_apply.declare_tags(session, client, settings, lost)
                await client.set_node_tags(nid, [*now, *lost])
            except HeadscaleError as err:
                log.warning("роли ноды %s пока не возвращены: %s", nid, err)
                state[nid] = was
                continue
            now = [*now, *lost]
            n["tags" if isinstance(n.get("tags"), list) else "forcedTags"] = now
            restored = True
            await audit.record(
                session, names[pak]["by"], "node_tags", nid,
                "роли возвращены после подключения: " + ", ".join(lost),
            )
        roles = [t for t in now if not exitvia.is_service_tag(t)]
        if roles and mkey:
            state[nid] = {"key": mkey, "pak": pak, "tags": roles}
    if state != saved:
        await settings_store.set_enroll_roles(session, state)
    return restored


async def apply_now(session: AsyncSession, client: HeadscaleClient, settings: Settings) -> None:
    """Тип ноды, подключенной минуту назад, - до правки, которая от него зависит:
    без него роль закрепляла новый сервер устройством, а правило к нему отклонялось.
    Вызывающий держит policy_apply.write_lock()."""
    if await settings_store.get_enroll_kinds(session):
        await apply(session, client, settings, await client.get_nodes())


def _other_key(item: dict, key: dict) -> bool:
    """Номер тот же, а ключ другой: базу headscale завели заново."""
    created = key.get("createdAt")
    return bool(
        item["key_created"] and created
        and not settings_store.same_moment(item["key_created"], created)
    )


async def apply(
    session: AsyncSession, client: HeadscaleClient, settings: Settings, nodes: list[dict]
) -> set[str]:
    """Поставить тип нодам, пришедшим по приглашениям. Возвращает их id.

    Вызывающий держит policy_apply.write_lock(). `nodes` - свежий список ВСЕХ нод.
    Подтверждение паролем уже было: тип выбран в том же запросе, что и ключ.
    """
    waiting = await settings_store.get_enroll_kinds(session)
    if not waiting:
        return set()
    # id прежней машины: настройки ждут «Принять машину», как и в карточке
    blocked = await noderefs.claim_blocked(session, nodes)
    meta = await settings_store.get_node_meta(session)
    done: list[str] = []
    changed: dict[str, dict] = {}
    refused: dict[str, dict] = {}
    for n in nodes:
        nid = str(n.get("id", ""))
        key = n.get("preAuthKey") or {}
        key_id = str(key.get("id") or "")
        item = waiting.get(key_id)
        if not nid or not item or nid in blocked:
            continue
        if _other_key(item, key):
            continue
        done.append(key_id)
        entry = meta.get(nid) if isinstance(meta.get(nid), dict) else {}
        # Машина уже была в сети. Сервером устройство делаем: ошиблись разделом и
        # добавили заново, пароль при этом спросили. Обратно - только вручную: сервер
        # потерял бы доступы к себе. Админские права сервера не бывает.
        if entry.get("kind") == item["kind"]:
            continue
        if (entry.get("admin") and item["kind"] == "server") or (
            item["kind"] == "device" and (entry.get("kind") or guess_kind(n)) == "server"
        ):
            refused[nid] = item
            continue
        changed[nid] = item
    before = {nid: (meta.get(nid) or {}).get("kind") or "" for nid in changed}
    for nid, item in changed.items():
        await settings_store.set_node_meta(session, nid, kind=item["kind"])
    if changed:
        err = await policy_apply.push_policy(session, client, settings)
        if err:
            # Без политики тип в панели обещал бы доступы, которых в сети нет.
            # Возвращаем как было: следующий проход повторит.
            for nid in changed:
                await settings_store.set_node_meta(session, nid, kind=before[nid])
            log.warning("тип новых нод пока не записан, headscale не принял политику: %s", err)
            return set()
        for nid, item in changed.items():
            await audit.record(session, item["by"], "node_meta", nid, f"kind={item['kind']}")
    for nid, item in refused.items():
        await audit.record(
            session, item["by"], "node_meta", nid,
            f"kind={item['kind']} из приглашения не применен: у машины уже выбран другой тип или права",
        )
    if done:
        await settings_store.drop_enroll_kinds(session, done)
    return set(changed)
