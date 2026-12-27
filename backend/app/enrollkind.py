"""Тип ноды, выбранный при выдаче приглашения («Добавить сервер»).

Раньше его записывало окно в браузере, когда видело подключение: закрыли окно
раньше - и сервер оказывался среди устройств. Теперь тип помнит панель, а ставят
его коллектор и опрос окна, кто первым увидит ноду с этим ключом.
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app import audit, noderefs, policy_apply, settings_store
from app.config import Settings
from app.hs_client import HeadscaleClient
from app.nodekind import guess_kind

log = logging.getLogger("noderoost.enrollkind")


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
    for n in nodes:
        nid = str(n.get("id", ""))
        key = n.get("preAuthKey") or {}
        key_id = str(key.get("id") or "")
        item = waiting.get(key_id)
        if not nid or not item or nid in blocked:
            continue
        created = key.get("createdAt")
        if item["key_created"] and created and not settings_store.same_moment(item["key_created"], created):
            continue  # номер тот же, а ключ другой: базу headscale завели заново
        done.append(key_id)
        entry = meta.get(nid) if isinstance(meta.get(nid), dict) else {}
        # Машина уже была в сети, и ее тип или права кто-то выбрал: молча не меняем.
        # Одобренные маршруты делают ноду сервером, устройство из нее - тоже вручную.
        if entry.get("kind") or entry.get("admin") or (
            item["kind"] == "device" and guess_kind(n) == "server"
        ):
            continue
        changed[nid] = item
    for nid, item in changed.items():
        await settings_store.set_node_meta(session, nid, kind=item["kind"])
    if changed:
        err = await policy_apply.push_policy(session, client, settings)
        if err:
            # Без политики тип в панели обещал бы доступы, которых в сети нет.
            # Возвращаем как было: следующий проход повторит.
            for nid in changed:
                await settings_store.set_node_meta(session, nid, kind="")
            log.warning("тип новых нод пока не записан, headscale не принял политику: %s", err)
            return set()
        for nid, item in changed.items():
            await audit.record(session, item["by"], "node_meta", nid, f"kind={item['kind']}")
    if done:
        await settings_store.drop_enroll_kinds(session, done)
    return set(changed)
