"""Фоновый коллектор: периодически опрашивает headscale, пишет историю числа
нод онлайн, шлёт алерты о падении/восстановлении нод и о скором истечении ключей."""

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from math import ceil

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import alerts, ca, certs, dnsrecords, enrollkind, exitvia, noderefs, policy_apply, routing, settings_store

from app.config import Settings
from app.hs_client import HeadscaleError, get_client
from app.models import AuditLog, NodeMetricSample, NodeStatus
from app.nodekind import editable_tags, effective_kind, is_online

log = logging.getLogger("noderoost.collector")

# Как часто подчищать pre-auth-ключи. Порог отбора — дни, так что сметать их
# каждый цикл сбора (раз в минуту) смысла нет: это лишний запрос к headscale.
KEY_PRUNE_INTERVAL = timedelta(hours=1)
CA_WARN_DAYS = 60
_last_key_prune: datetime | None = None


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _fields(n: dict) -> dict:
    return {
        "id": str(n.get("id", "")),
        "name": n.get("givenName") or n.get("name", ""),
        "online": is_online(n),
        "expiry": n.get("expiry"),
    }


async def _had_nodes(session_factory) -> bool:
    """Были ли ноды в прошлый раз (по последнему снимку метрики)."""
    async with session_factory() as session:
        last = await session.scalar(
            select(NodeMetricSample.total).order_by(NodeMetricSample.ts.desc()).limit(1)
        )
    return bool(last)


async def _drop_gone_gateways(session: AsyncSession, raw: list[dict]) -> bool:
    """Шлюз удалили мимо панели (headscale nodes delete): снять ссылки на него.

    Панель снимает их сама, только когда шлюз удаляют в ней. Иначе устройства с
    принудительным выходом через него держали use_exit на пира, которого нет в
    сети, и молча оставались без интернета. Шлюз, ожидающий переподключения,
    не трогаем: его ссылки переведет на новый id claim_pending_meta.
    """
    present = {str(n.get("id", "")) for n in raw}
    waiting = await settings_store.waiting_ids(session)
    # Массовая пропажа или занятые id - это сбой либо другая база headscale, а не
    # удаление (noderefs.prune): решение за администратором, ссылки ждут его.
    state = await noderefs.load(session)
    if state["reused"]:
        return False
    waiting |= set(state["held"]) | {
        nid for nid, mark in state["gone"].items()
        if isinstance(mark, dict) and mark.get("mass")
    }
    referenced: set[str] = set()
    for entry in (await settings_store.get_node_meta(session)).values():
        if not isinstance(entry, dict):
            continue
        referenced |= {str(i) for i in (entry.get("exit_via") or [])}
        if entry.get("force_exit"):
            referenced.add(str(entry["force_exit"]))
    gone = sorted(referenced - present - waiting - {""})
    for gateway_id in gone:
        log.warning("шлюз выхода %s исчез из headscale - ссылки на него сняты", gateway_id)
        for nid in await settings_store.drop_gateway(session, gateway_id):
            await settings_store.set_agent_use_exit(session, nid, "")
    return bool(gone)


class EmptyNodeList(HeadscaleError):
    """headscale ответил, но нод у него нет, хотя в прошлый раз были."""


async def collect_once(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> int:
    if not settings.headscale_api_key:
        return 0
    client = get_client(settings)
    async with policy_apply.write_lock(), session_factory() as session:
        raw = await client.get_nodes()
        if not raw and await _had_nodes(session_factory):
            # Пустой список при непустой сети - это не «все ноды исчезли», а сбой:
            # ответ 200 без поля nodes (смена схемы, прокси, наполовину поднятый
            # control-сервер). Пройти такой цикл до конца значило бы запушить пустую
            # политику (в Tailscale пустой acls = запрещено всё), стереть файл имён
            # внутри сети и снести всю историю статусов - молча, без единого алерта,
            # потому что удаление статуса переходом не считается.
            raise EmptyNodeList("пустой список нод, цикл пропущен")

        nodes = [_fields(n) for n in raw]
        total = len(nodes)
        online = sum(1 for n in nodes if n["online"])
        session.add(NodeMetricSample(total=total, online=online))
        await session.commit()

        async def prepare_gateway(node: dict) -> bool:
            nid = str(node["id"])
            try:
                current = await client.get_node(nid)
                if not current or current.get("ipAddresses") != node.get("ipAddresses"):
                    return False
                key = (node.get("preAuthKey") or {}).get("id")
                if key != (current.get("preAuthKey") or {}).get("id"):
                    return False
                tag = exitvia.gateway_tag(nid)
                tags = editable_tags(current)
                if tag not in tags:
                    await policy_apply.declare_tags(session, client, settings, [tag])
                    updated = await client.set_node_tags(nid, [*tags, tag])
                    if not updated or tag not in editable_tags(updated):
                        updated = await client.get_node(nid)
                    if not updated or tag not in editable_tags(updated):
                        log.warning("Headscale не подтвердил тег переподключённого шлюза %s", nid)
                        return False
                return True
            except HeadscaleError:
                log.exception("Не удалось восстановить тег переподключённого шлюза %s", nid)
                return False

        # Ссылки на ноды, удаленные мимо панели, и на id, которые headscale
        # отдал другой машине. До переноса отложенных настроек: перенос на
        # занятый id ждет, пока настройки прежней машины снимутся, - иначе
        # чистка сняла бы и перенесенное. Имена внутри сети, одобрения
        # маршрутов и алерты ниже занятые id пропускают сами.
        if raw and await noderefs.prune(session, raw):
            await policy_apply.apply_policy(session, client, settings)
        # Привязки вступают в силу только после установки тега нового шлюза.
        if await settings_store.claim_pending_meta(session, raw, prepare_gateway):
            await policy_apply.apply_policy(session, client, settings)
        if raw:
            if await enrollkind.keep_roles(session, client, settings, raw):
                await policy_apply.apply_policy(session, client, settings)
            await enrollkind.apply_names(session, client, settings, raw)
            await enrollkind.apply(session, client, settings, raw)
        if raw and await _drop_gone_gateways(session, raw):
            await policy_apply.apply_policy(session, client, settings)
        # Шлюз без своего тега: headscale отказал посреди правки, и вернуть тег
        # тогда не вышло. В панели шлюз включен, а выхода через него нет.
        restored = False
        gateways = set(exitvia.gateways(await settings_store.get_node_meta(session)))
        if gateways:
            gateways -= await noderefs.taken_ids(session, raw)
        for n in raw:
            nid = str(n.get("id", ""))
            if nid in gateways and exitvia.gateway_tag(nid) not in editable_tags(n):
                restored |= await prepare_gateway(n)
        if restored:
            await policy_apply.apply_policy(session, client, settings)
        # Заметка о ноде на id, занятом другой машиной, - прежней машины: ее тип,
        # «не беспокоить» и агент к новой не относятся (noderefs).
        taken = await noderefs.taken_ids(session, raw) if raw else set()
        meta = {
            nid: e for nid, e in (await settings_store.get_node_meta(session)).items()
            if nid not in taken
        }
        # Список нод и настройки DNS читаем и публикуем под тем же замком,
        # что и сохранение DNS в панели. Алерты могут задержать остальной цикл.
        try:
            if await dnsrecords.sync(session, settings, raw):
                log.info("имена внутри сети обновлены (изменился состав нод)")
        except OSError:
            log.exception("не удалось обновить файл имён внутри сети")
        records = await settings_store.get_dns_records(session)
        if await certs.forget(session, {r["name"] for r in records if r.get("cert")}):
            log.info("сертификаты исчезнувших имён убраны")

    online_map = {n["id"]: n["online"] for n in nodes}
    names = {n["id"]: n["name"] for n in nodes}
    kinds = {str(n.get("id", "")): effective_kind(n, meta) for n in raw}
    # «не беспокоить»: помеченные ноды наблюдаем как обычно, но не уведомляем
    # Скрытая нода молчит так же, как заглушённая: её убрали из списка сознательно
    # и на время, а алерт о том, что она не отвечает, человек уже не ждёт.
    muted = {
        nid
        for nid, e in meta.items()
        if isinstance(e, dict) and (e.get("muted") or e.get("hidden"))
    }
    async with session_factory() as session:
        await alerts.reconcile_nodes(session, settings, online_map, names, kinds, muted)
    # агент на ноде умирает молча (при недоступности панели выходит с кодом 0),
    # поэтому единственный признак — давность его последнего опроса
    async with session_factory() as session:
        agents = {
            nid: cfg for nid, cfg in (await settings_store.get_agent_all(session)).items()
            if nid not in taken
        }
        await alerts.reconcile_agents(session, settings, agents, names, online_map, muted)
    async with session_factory() as session:
        await _check_key_expiry(session, settings, nodes, muted)
        await _check_ca_expiry(session, settings)
    # маршруты, заказанные в панели, одобряем без участия человека
    try:
        await _auto_approve_requested(session_factory, settings)
    except Exception:  # noqa: BLE001 — не роняем цикл сбора
        log.exception("не удалось одобрить заказанные маршруты")
    # одноразовые ключи enroll-флоу копятся вечно — сметаем отработавшие
    global _last_key_prune
    now = datetime.now(timezone.utc)
    if _last_key_prune is None or now - _last_key_prune >= KEY_PRUNE_INTERVAL:
        _last_key_prune = now
        try:
            await _prune_preauthkeys(settings, raw)
        except Exception:  # noqa: BLE001 — не роняем цикл сбора
            log.exception("не удалось подчистить pre-auth-ключи")
    # Самоисцеление ACL: если набор нод изменился (нода удалена/истекла любым путём),
    # перепушить политику, чтобы литеральный IP исчезнувшей ноды не завис в ACL и не
    # достался узлу, переиспользовавшему адрес. Пуш только при реальном изменении.
    async with session_factory() as session:
        # под тем же замком: иначе самоисцеление могло встрять между сохранением
        # правил в запросе админа и его же пушем
        async with policy_apply.write_lock():
            # Роли могли измениться за время сбора. Строим ACL по снимку из-под замка.
            live_nodes = await client.get_nodes()
            healed = bool(live_nodes or not raw) and await policy_apply.reconcile_policy(
                session, client, settings, live_nodes
            )
        if healed:
            log.info("ACL самоисцелён: набор нод изменился — политика перепушена")
    # Имена ноды, удаленной мимо панели: их маршруты DNS снимает правка config.yaml,
    # как и при удалении в панели. Последним: она перезапускает headscale.
    from app.api.settings import release_dns_routes  # settings тянет нас

    async with session_factory() as session:
        await release_dns_routes(session)
    return total


async def _auto_approve_requested(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """Сверить одобрения со свежими настройками и состоянием Headscale."""
    async with session_factory() as session:
        await routing.reconcile_approvals(session, get_client(settings))


def _keys_to_prune(
    keys: list[dict], in_use: set[str], days: int, now: datetime
) -> list[str]:
    """Отбирает id отработавших pre-auth-ключей: (просрочен ИЛИ использован
    одноразовый) И создан больше `days` дней назад.

    Многоразовый ключ с used=true рабочим быть не перестал — его сметает только
    срок. Ключ без разбираемой даты создания не трогаем: неизвестный возраст —
    не повод удалять.
    """
    cutoff = now - timedelta(days=days)
    out: list[str] = []
    for k in keys:
        kid = str(k.get("id", ""))
        if not kid or kid in in_use:
            continue
        created = _parse(k.get("createdAt"))
        if created is None or created > cutoff:
            continue
        exp = _parse(k.get("expiration"))
        expired = exp is not None and exp <= now
        spent = bool(k.get("used")) and not k.get("reusable")
        if expired or spent:
            out.append(kid)
    return out


async def _prune_preauthkeys(settings: Settings, raw: list[dict]) -> int:
    """Удаляет накопившиеся одноразовые ключи enroll-флоу: каждое подключение
    ноды создаёт ключ, и удалять их некому.

    Ключ, которым зарегистрирована живая нода, не трогаем ни при каком возрасте:
    в БД headscale нода на него ссылается, и это единственный след того, откуда
    она взялась.
    """
    days = settings.preauth_retention_days
    if days <= 0:
        return 0
    client = get_client(settings)
    keys = await client.list_preauthkeys()
    in_use = {str((n.get("preAuthKey") or {}).get("id", "")) for n in raw}
    in_use.discard("")
    removed = 0
    for kid in _keys_to_prune(keys, in_use, days, datetime.now(timezone.utc)):
        try:
            await client.delete_preauthkey(kid)
            removed += 1
        except HeadscaleError as exc:
            # один упрямый ключ (напр. ссылка из БД headscale) не должен
            # останавливать сметание остальных
            log.warning("не удалось удалить pre-auth-ключ %s: %s", kid, exc)
    if removed:
        log.info("подчищено отработавших pre-auth-ключей: %d", removed)
    return removed


async def _check_ca_expiry(session: AsyncSession, settings: Settings) -> None:
    """Один алерт за CA_WARN_DAYS до конца корня: в этот день перестают
    открываться сразу все имена внутри сети, а продлить его нельзя."""
    until = await ca.root_not_after(session)
    if until is None or until - datetime.now(timezone.utc) > timedelta(days=CA_WARN_DAYS):
        return
    day = until.date().isoformat()
    if await settings_store.get_ca_expiry_sent(session) == day:
        return
    cfg = await settings_store.get_alert_config(session, settings)
    if not alerts.alerts_enabled(cfg):
        return
    text = (
        f"🔑 NodeRoost: корень CA действует до {day}. После этого имена внутри сети "
        "перестанут открываться. Выпустите новый корень в разделе DNS."
    )
    if not alerts.all_failed(cfg, await alerts.send_alert(cfg, text, settings.panel_url or None)):
        await settings_store.set_ca_expiry_sent(session, day)


async def _check_key_expiry(
    session: AsyncSession,
    settings: Settings,
    nodes: list[dict],
    muted: set[str] | None = None,
) -> None:
    warn = settings.key_expiry_warn_days
    if warn <= 0:
        return
    now = datetime.now(timezone.utc)
    known = {s.node_id: s for s in await session.scalars(select(NodeStatus))}
    changed = False
    due: list[tuple[NodeStatus, str, int]] = []
    for n in nodes:
        st = known.get(n["id"])
        if st is None:
            continue
        expiring, days = False, 0
        dt = _parse(n["expiry"])
        if dt is not None and dt > now:
            left = dt - now
            expiring = left <= timedelta(days=warn)
            # Остаток округляем ВВЕРХ: до смерти ключа 40 минут — это «через 1 дн.»,
            # а не «через 0 дн.», как выходило при обрезании вниз.
            days = max(1, ceil(left.total_seconds() / 86400))
        if n["id"] in (muted or set()):
            continue
        if expiring and not st.key_alerted:
            due.append((st, n["name"], days))
        elif not expiring and st.key_alerted:
            st.key_alerted = False  # ключ продлили / срок далеко — сбрасываем дедуп
            changed = True
    if due:
        # Одним сообщением на все ноды: канал, который не отвечает, иначе держал
        # бы каждый цикл по таймауту на ноду.
        if len(due) == 1:
            text = f"🔑 NodeRoost: ключ ноды «{due[0][1]}» истекает через {due[0][2]} дн."
        else:
            due.sort(key=lambda d: d[2])
            text = "🔑 NodeRoost: истекают ключи нод: " + alerts._names(
                [f"{name} (через {days} дн.)" for _, name, days in due]
            )
        cfg = await settings_store.get_alert_config(session, settings)
        # Нет каналов или ни один не принял - повторим на следующем цикле: каналы
        # могут настроить позже, а ключ все так же истекает.
        if alerts.alerts_enabled(cfg) and not alerts.all_failed(
            cfg, await alerts.send_alert(cfg, text, settings.panel_url or None)
        ):
            for st, _, _ in due:
                st.key_alerted = True
            changed = True
    if changed:
        await session.commit()


# С какого момента часы идут ровно: (время, time.monotonic()).
_steady: tuple[datetime, float] | None = None
PRUNE_INTERVAL = 3600  # секунд
_CLOCK_JUMP = 60


def _prune_due() -> bool:
    """Пора ли чистить историю: раз в час и только если за этот час часы не
    переводили. ВМ, проснувшаяся с датой из будущего, иначе стерла бы все."""
    global _steady
    now, mono = datetime.now(timezone.utc), time.monotonic()
    if _steady is not None:
        passed = mono - _steady[1]
        if abs((now - _steady[0]).total_seconds() - passed) <= _CLOCK_JUMP:
            if passed < PRUNE_INTERVAL:
                return False
            _steady = (now, mono)
            return True
    _steady = (now, mono)
    return False


async def _prune(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(
        days=settings.metrics_retention_days
    )
    async with session_factory() as session:
        await session.execute(
            delete(NodeMetricSample).where(NodeMetricSample.ts < cutoff)
        )
        days = await settings_store.get_audit_days(session, settings)
        if days:
            await session.execute(delete(AuditLog).where(
                AuditLog.ts < datetime.now(timezone.utc) - timedelta(days=days)
            ))
        await session.commit()


async def collector_loop(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    interval = settings.metrics_interval
    if interval <= 0:
        # Раньше 0 останавливал цикл целиком: вместе с графиком пропадали алерты о
        # падении нод, одобрение маршрутов агентов и перенос настроек нод при
        # переподключении. Снимки метрик нужны и защите от пустого ответа
        # headscale (_had_nodes), поэтому выключить можно только их хранение.
        log.warning("metrics_interval=%s: опрос headscale нельзя выключить, интервал 60 с", interval)
        interval = 60
    while True:
        hs_ok, empty = True, False
        try:
            await collect_once(session_factory, settings)
            if _prune_due():
                await _prune(session_factory, settings)
        except HeadscaleError as exc:
            hs_ok, empty = False, isinstance(exc, EmptyNodeList)
            log.warning("headscale недоступен при сборе метрик: %s", exc)
        except Exception:  # noqa: BLE001 — цикл не должен падать
            log.exception("ошибка сбора метрик")
        # самоконтроль: сообщить, что control-сервер лёг/поднялся. Молчание
        # коллектора иначе неотличимо от «всё в порядке».
        try:
            async with session_factory() as session:
                await alerts.reconcile_selfcheck(session, settings, hs_ok, empty=empty)
        except Exception:  # noqa: BLE001 — самоконтроль не должен ронять цикл
            log.exception("ошибка самоконтроля")
        try:
            async with session_factory() as session:
                cfg = await settings_store.get_alert_config(session, settings)
                await alerts.load_unsure(session)
            await alerts.resend_unsure(cfg)
            async with session_factory() as session:
                await alerts.save_unsure(session)
        except Exception:  # noqa: BLE001 — повтор алертов не должен ронять цикл
            log.exception("ошибка повтора алертов")
        await asyncio.sleep(interval)
