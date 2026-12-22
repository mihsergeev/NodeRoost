"""Пересборка и пуш ACL-политики в headscale из хранимых правил + авто-правил
админ-нод. Вызывается как побочный эффект при изменениях, влияющих на политику
(тип ноды, флаг «админ», удаление ноды), чтобы они сразу вступали в силу, и
периодически из коллектора как самоисцеление (см. reconcile_policy)."""

import asyncio
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app import aclgen, exitvia, noderefs, routing, ruleterm, settings_store
from app.config import Settings
from app.hs_client import HeadscaleClient, HeadscaleError
from app.nodekind import effective_kind, node_tags

log = logging.getLogger(__name__)

# Последняя успешно запушенная политика (HuJSON-строка). Нужна, чтобы коллектор
# перепушивал ТОЛЬКО при изменении, а не каждый цикл. Сбрасывается на рестарте
# процесса → после старта один раз сверяется с реальностью (лечит дрейф за простой).
_last_pushed: str | None = None

# Замок на пару «сохранить правила → запушить политику». Два запроса, пришедшие
# одновременно, раскладывались как «A сохранил, B сохранил, B запушил, A
# запушил»: в панели оставались правила B, а в сети действовали правила A.
# Расходилось это до следующего цикла самоисцеления — минуту панель показывала
# не тот доступ, который на самом деле работает. Бэкенд — один процесс, поэтому
# asyncio-замка достаточно.
_write_lock = asyncio.Lock()
_held: ContextVar[bool] = ContextVar("noderoost_policy_write_lock", default=False)


@asynccontextmanager
async def write_lock():
    """Взять перед изменением состояния, влияющего на политику, и держать до пуша.

    Реентрантный: сборку с пушем берёт под замок и сам apply_policy, а часть
    обработчиков держит замок шире - от сохранения правил. Обычный Lock на
    такой вложенности встал бы намертво.
    """
    if _held.get():
        yield
        return
    async with _write_lock:
        token = _held.set(True)
        try:
            yield
        finally:
            _held.reset(token)


def _expects_nodes(rules: list[dict], meta: dict, directions: dict) -> bool:
    """Ссылается ли состояние панели на конкретные ноды.

    Свежая установка без нод с правилами вида «роль -> роль» - законное
    состояние, и пушить его надо. А правило на ноду, заметка о ноде или
    направление через ноду значат, что ноды были, и пустой список - сбой.
    """
    for r in rules:
        for side in ("src", "dst"):
            if (r.get(side) or {}).get("kind") == "node":
                return True
    if any(isinstance(e, dict) and e for e in meta.values()):
        return True
    return any(
        isinstance(d, dict) and str(d.get("via") or "") for d in directions.values()
    )


@dataclass
class PolicyInputs:
    """Из чего собирается политика. Отдельно от сборки, чтобы проверка доступа
    (accesscheck) видела те же правила, что уходят в headscale."""

    nodes: list[dict]
    meta: dict
    rules: list[dict]
    admin_rules: list[dict]
    route_rules: list[dict]
    server_ips: list[str]
    device_ips: list[str]
    tags: list[str]
    exit_via: list[dict]
    reused: set[str]


async def policy_inputs(
    session: AsyncSession,
    client: HeadscaleClient,
    nodes: list[dict] | None = None,
    rules_override: list[dict] | None = None,
) -> PolicyInputs | None:
    """None - headscale вернул пустой список при том, что ноды были."""
    rules = (
        rules_override
        if rules_override is not None
        else await settings_store.get_acl_rules(session)
    )
    if nodes is None:
        nodes = await client.get_nodes()
    meta = await settings_store.get_node_meta(session)
    directions = await settings_store.get_routing(session)
    # id, который headscale отдал другой машине (база headscale поднята
    # заново или возвращена из старой копии), не должен приносить новой
    # машине права прежней: ни правила, ни «админ», ни шлюз, ни направления.
    # Хранимое снимет noderefs.prune в коллекторе, а до того - не выдаем.
    reused = noderefs.stale_ids(nodes, await noderefs.load(session))
    rules, meta, directions = noderefs.strip_stale(reused, rules, meta, directions)
    if not nodes and _expects_nodes(rules, meta, directions):
        # Пустой список при том, что панель знает ноды, - сбой ответа
        # headscale (200 без поля nodes, прокси, полуподнятый сервер), а не
        # «все ноды исчезли». Политика из такого списка теряет все правила на
        # ноды и серверы, а пуш ее закрывает сеть. Коллектор это уже ловит, а
        # запросы панели (сохранение правил, карточка ноды, удаление) пушили.
        log.warning("Политика не собрана: headscale вернул пустой список нод")
        return None
    # Доступ с истекшим сроком не выдаем при любой сборке: снятие из списка
    # (access_expiry) может отстать, а список - приехать из старого бэкапа.
    rules = ruleterm.live(rules)
    # Все адреса нод - IPv4 и IPv6: правило должно действовать одинаково
    # по обоим, иначе нода «наполовину» открыта или закрыта.
    server_ips = [
        ip
        for n in nodes
        if effective_kind(n, meta) == "server"
        for ip in aclgen._ips(n)
    ]
    # устройства не могут быть назначением — их IP отдаём генератору,
    # чтобы он вычистил их из dst любого правила (см. aclgen.generate_policy)
    device_ips = [
        ip
        for n in nodes
        if effective_kind(n, meta) != "server"
        for ip in aclgen._ips(n)
    ]
    admin_rules = [
        {
            "src": {"kind": "node", "value": nid},
            "dst": {"kind": "servers", "value": ""},
            "ports": "*",
        }
        for nid, e in meta.items()
        if isinstance(e, dict) and e.get("admin")
    ]
    # правила направлений («кто → куда через ноду») тоже синтетические:
    # хранится намерение, правило выводится из него (см. app/routing.py).
    # id нод нужны, чтобы раскрыть групповые источники «все устройства» и
    # «все серверы» — они хранятся группой, а не снимком списка
    device_ids = [
        str(n.get("id", "")) for n in nodes if effective_kind(n, meta) != "server"
    ]
    server_node_ids = [
        str(n.get("id", "")) for n in nodes if effective_kind(n, meta) == "server"
    ]
    servers = set(server_node_ids)
    route_rules = routing.acl_rules(
        {did: d for did, d in directions.items() if str(d.get("via") or "") in servers},
        device_ids,
        server_node_ids,
    )
    # Теги, УЖЕ висящие на нодах, объявляем всегда — иначе следующий пуш
    # выбросил бы из tagOwners роль, которая ни в одном правиле не участвует,
    # и созданная роль тихо перестала бы существовать для headscale.
    on_nodes = [t for n in nodes for t in node_tags(n)]
    # выход в интернет через разрешённые шлюзы (via). id → IP для устройств,
    # плюс служебные теги шлюзов надо объявить, даже если ни одно устройство
    # их пока не использует (иначе тег «повиснет» и via сломается на следующем
    # устройстве).
    ip_by_id = {str(n.get("id", "")): ips for n in nodes if (ips := aclgen._ips(n))}
    gateways = set(exitvia.gateways(meta)) & servers
    active_gateways = {
        nid for n in nodes
        if (nid := str(n.get("id", ""))) in gateways
        and exitvia.gateway_tag(nid) in node_tags(n)
    }
    exit_meta = {
        nid: ({**entry, "exit_gateway": False} if nid not in active_gateways else entry)
        for nid, entry in meta.items() if isinstance(entry, dict)
    }
    exit_via = exitvia.exit_via_grants(exit_meta, ip_by_id)
    gw_tags = [exitvia.gateway_tag(i) for i in sorted(gateways)]
    return PolicyInputs(
        nodes=nodes,
        meta=meta,
        rules=rules,
        admin_rules=admin_rules,
        route_rules=route_rules,
        server_ips=server_ips,
        device_ips=device_ips,
        tags=on_nodes + gw_tags,
        exit_via=exit_via,
        reused=reused,
    )


def generate(inp: PolicyInputs, settings: Settings, extra_tags: list[str] | None = None) -> str:
    return aclgen.generate_policy(
        inp.rules + inp.admin_rules + inp.route_rules,
        inp.nodes,
        settings.default_user,
        inp.server_ips,
        inp.device_ips,
        inp.tags + list(extra_tags or []),
        inp.exit_via,
    )


async def build_policy(
    session: AsyncSession,
    client: HeadscaleClient,
    settings: Settings,
    nodes: list[dict] | None = None,
    extra_tags: list[str] | None = None,
    rules_override: list[dict] | None = None,
) -> str | None:
    """Собрать HuJSON-политику из хранимых правил + синтетических правил админ-нод.
    Возвращает строку политики или None при ошибке/недоступности headscale.

    extra_tags — теги, которые надо объявить в tagOwners сверх использованных в
    правилах. Нужно при СОЗДАНИИ роли: headscale не даст навесить на ноду тег,
    которого нет в политике.

    rules_override — собрать политику для ЕЩЁ НЕ СОХРАНЁННОГО набора правил
    (предпросмотр и пуш из раздела «Доступы»). Раньше там был свой, второй
    сборщик, и он разошёлся с этим: терял exit_via-гранты и tagOwners служебных
    тегов, из-за чего простое сохранение доступов сносило весь выход через шлюзы,
    а _last_pushed при этом не обновлялся — и самоисцеление расхождения не
    замечало. Сборщик должен быть один."""
    try:
        inp = await policy_inputs(session, client, nodes, rules_override)
        if inp is None:
            return None
        return generate(inp, settings, extra_tags)
    except HeadscaleError as exc:
        # headscale недоступен - обычное дело при его рестарте, без трейсбека
        log.warning("Политика не собрана: %s", exc)
        return None
    except Exception:  # noqa: BLE001 — сборка политики best-effort
        # Ошибка в данных панели или в коде: молча самоисцеление не работало
        # вовсе, а причину было не найти.
        log.exception("Политика не собрана: ошибка сборки")
        return None


async def declare_tags(
    session: AsyncSession,
    client: HeadscaleClient,
    settings: Settings,
    tags: list[str],
) -> None:
    """Объявить теги в политике, чтобы headscale разрешил навесить их на ноду.

    headscale отвергает `set_node_tags` с тегом, которого нет в tagOwners, — а
    туда он попадает, только когда использован в правиле. Новую роль иначе не
    завести вовсе: замкнутый круг.

    Вызывающий держит общий замок до окончания смены тегов. Объявление использует
    полную действующую политику, включая правила панели и маршрутизацию.
    """
    if not tags:
        return
    async with write_lock():
        generated = await build_policy(session, client, settings, extra_tags=tags)
        if generated is None:
            raise HeadscaleError("Не удалось собрать политику для объявления тегов")
        await client.set_policy(generated)


async def push_policy(
    session: AsyncSession, client: HeadscaleClient, settings: Settings
) -> str:
    """Как apply_policy, но НЕ глотает отказ headscale: возвращает его текст
    (пустая строка = успех).

    Нужно там, где вызывающий сохранил что-то новое и может это откатить.
    Молча проглоченный отказ страшнее, чем кажется: политика собирается из ВСЕГО
    хранимого состояния, поэтому одна негодная запись валит не только свой пуш,
    а все последующие — ACL замирает на последней удачной версии, а панель при
    этом продолжает показывать успех.
    """
    global _last_pushed
    async with write_lock():
        generated = await build_policy(session, client, settings)
        if generated is None:
            return "не удалось собрать политику (headscale недоступен?) — изменение не применено"
        try:
            await client.set_policy(generated)
            _last_pushed = generated
            return ""
        except Exception as exc:  # noqa: BLE001 — текст отдаём вызывающему
            return str(exc) or type(exc).__name__


async def require_policy(session: AsyncSession, client: HeadscaleClient, settings: Settings) -> None:
    err = await push_policy(session, client, settings)
    if err:
        raise HeadscaleError(err)


async def apply_policy(
    session: AsyncSession, client: HeadscaleClient, settings: Settings
) -> None:
    """Best-effort: не роняет вызвавшую операцию, если headscale недоступен/отверг.

    Собираем и пушим под общим замком. Иначе правка карточки ноды, начатая до
    отзыва доступа, собирала политику из СТАРЫХ правил и пушила её уже после
    отзыва: в панели доступ снят, а в сети правило снова действует - до
    следующего цикла самоисцеления.
    """
    err = await push_policy(session, client, settings)
    if err:
        log.warning("Не удалось применить политику Headscale: %s", err)


def _same_policy(a: str, b: str) -> bool:
    """Одна ли это политика по СМЫСЛУ. Сравнивать строки нельзя: headscale хранит
    то, что мы прислали, но пробелы/порядок ключей могут отличаться после любой
    правки извне — а лишний пуш каждую минуту нам не нужен."""
    import json as _json

    try:
        return _json.loads(a) == _json.loads(b)
    except (ValueError, TypeError):
        return a.strip() == b.strip()


async def reconcile_policy(
    session: AsyncSession,
    client: HeadscaleClient,
    settings: Settings,
    nodes: list[dict] | None = None,
) -> bool:
    """Самоисцеление ACL: сверяет политику, которая ДЕЙСТВУЕТ в headscale, с той,
    что следует из текущего состояния панели, и перепушивает при расхождении. Так
    литеральный IP удалённой (любым путём — панель/CLI/истечение/сбой) ноды не
    зависает в скомпилированном ACL. Возвращает True, если запушили.

    Сверяемся с ЖИВОЙ политикой, а не с кэшем «что мы пушили последний раз». Кэш
    знает только про наши собственные пуши, поэтому политика, изменённая в обход
    панели (headscale CLI, чужой API-ключ, оборванный пуш), не чинилась никогда:
    сгенерированное совпадало с кэшем, и самоисцеление считало, что всё в порядке.
    А расхождение как раз и опасно тем, что живая политика может оказаться ШИРЕ.
    """
    global _last_pushed
    generated = await build_policy(session, client, settings, nodes)
    if generated is None:
        return False
    try:
        live = (await client.get_policy()).get("policy", "")
    except Exception:  # noqa: BLE001 — политики может не быть вовсе (её и запушим)
        live = ""
    if _same_policy(generated, live):
        _last_pushed = generated
        return False
    try:
        await client.set_policy(generated)
        _last_pushed = generated
        return True
    except HeadscaleError as exc:
        log.warning("Самоисцеление ACL: политика не запушена: %s", exc)
        return False
    except Exception:  # noqa: BLE001 — best-effort
        log.exception("Самоисцеление ACL: политика не запушена")
        return False
