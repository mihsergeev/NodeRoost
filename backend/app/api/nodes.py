import ipaddress
import logging
import re
from datetime import datetime, timedelta, timezone

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import select

from app import aclgen, audit, ca, dnsrecords, enroll, enrollkind, exitvia, geoip, hostinfo, noderefs, routing, settings_store
from app.clientip import client_ip
from app.config import get_settings
from app.api.agent import cuts_sessions
from app.api.auth import StepUpNeeded, confirm_step_up, with_step_up
from app.deps import CurrentUser, NodeIdPath, SessionDep
from app.hs_client import HeadscaleClient, HeadscaleError, get_client
from app.hs_util import hs_call, norm_ts, require_hs
from app.models import NodeMetricSample
from app.nodekind import editable_tags, effective_kind, is_online, node_tags
from app.policy_apply import apply_policy, declare_tags, require_policy, write_lock
from app.schemas import (  # noqa: I001
    normalize_node_name,
    AcceptNodesIn,
    AcceptNodesOut,
    EnrollOut,
    ExitClientsIn,
    ForgetGoneIn,
    ForgetGoneOut,
    GoneNodeOut,
    ReconnectingOut,
    NodeMetaIn,
    NodeOut,
    NodeRenameIn,
    NodeRoutesIn,
    NodeTagsIn,
    ReconnectIn,
)

NODE_GONE = "Нода не найдена"
router = APIRouter(prefix="/nodes", tags=["nodes"])
log = logging.getLogger(__name__)

# CIDR, обозначающие exit-node (весь трафик)
EXIT_ROUTES = ("0.0.0.0/0", "::/0")


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _map_node(
    n: dict, meta: dict | None = None, hinfo: dict | None = None, taken: set[str] | None = None,
    agents: dict | None = None,
) -> NodeOut:
    # владелец ноды наружу не отдаётся: все ноды под одним техническим
    # пользователем headscale, субъект доступа — сама нода
    nid = str(n.get("id", ""))
    reused = nid in (taken or set())
    if reused:
        # id занят другой машиной: заметка о ноде - прежней машины, и
        # показывать ее как настройки новой нельзя (noderefs)
        meta = {k: v for k, v in (meta or {}).items() if k != nid}
    expiry = norm_ts(n.get("expiry"))
    key_expired = False
    if expiry:
        dt = _parse(expiry)
        key_expired = dt is not None and dt < datetime.now(timezone.utc)
    tags = [t for t in node_tags(n) if not exitvia.is_service_tag(t)]
    forced = [t for t in editable_tags(n) if not exitvia.is_service_tag(t)]
    available = n.get("availableRoutes", []) or []
    approved = n.get("approvedRoutes", []) or []
    # Действующие маршруты считаем сами — «одобрено И анонсируется». Ровно это
    # значит subnetRoutes, но headscale 0.29 отдаёт его пустым в ответе на запрос
    # ОДНОЙ ноды (в списке — правильно). Карточка ноды из-за этого показывала
    # работающий маршрут как неработающий, и админ шёл искать несуществующую
    # поломку.
    subnet = [r for r in approved if r in available]
    is_exit = "0.0.0.0/0" in approved
    entry = (meta or {}).get(nid) or {}
    hi = (hinfo or {}).get(nid) or {}
    kind = effective_kind(n, meta or {})
    return NodeOut(
        id=str(n.get("id", "")),
        name=n.get("givenName") or n.get("name", ""),
        hostname=n.get("name", ""),
        ip_addresses=n.get("ipAddresses", []) or [],
        # истёкший ключ = нода не на связи, чем бы ни отвечал headscale
        online=is_online(n),
        last_seen=norm_ts(n.get("lastSeen")),
        expiry=expiry,
        key_expired=key_expired,
        forced_tags=forced,
        tags=tags,
        created_at=norm_ts(n.get("createdAt")),
        client_version=hi.get("client_version", ""),
        os=hi.get("os", ""),
        arch=hi.get("arch", ""),
        container=bool(hi.get("container", False)),
        endpoint=hi.get("endpoint", ""),
        # страна — по адресу из endpoint, а не по имени ноды: имя может быть любым
        country=geoip.country_of(str(hi.get("endpoint", "")).rsplit(":", 1)[0]),
        direct_ok=bool(hi.get("direct_ok", False)),
        available_routes=available,
        approved_routes=approved,
        # для отображения «маршруты» показываем активные subnet без exit-CIDR
        subnet_routes=[r for r in subnet if r not in EXIT_ROUTES],
        is_exit_node=is_exit,
        advertises_exit_node="0.0.0.0/0" in available,
        description=entry.get("description", ""),
        kind=kind,
        admin=bool(entry.get("admin", False)),
        muted=bool(entry.get("muted", False)),
        hidden=bool(entry.get("hidden", False)),
        exit_gateway=bool(entry.get("exit_gateway", False)),
        exit_via=[str(i) for i in (entry.get("exit_via") or [])],
        force_exit=str(entry.get("force_exit") or ""),
        group=entry.get("group", ""),
        subgroup=entry.get("subgroup", ""),
        reused=reused,
        cuts_sessions=not reused and cuts_sessions((agents or {}).get(nid) or {}),
    )


_ROLE_RE = re.compile(r"^[a-z][a-z0-9._-]*$")


def _normalize_tags(tags: list[str]) -> list[str]:
    """Каждый тег headscale должен иметь префикс `tag:` — дописываем, если забыли.

    Заодно проверяем набор символов: тег попадает и в политику, и в аргументы
    headscale, и пробел/двоеточие внутри значения меняли бы её смысл.

    Регистр приводим к нижнему: headscale принимает только такие теги, и роль
    «PROD» уходила отказом «tag should be lowercase» — английским, из чужих
    потрохов, за 502. Заодно «PROD» и «prod» перестают быть двумя разными
    ролями, которыми они выглядели в списке.
    """
    out: list[str] = []
    for t in tags:
        t = t.strip().lower()
        if not t:
            continue
        if not t.startswith("tag:"):
            t = "tag:" + t
        name = t[4:]
        if not _ROLE_RE.match(name):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Недопустимое имя роли «{name}»: латиница, цифры, дефис, точка, _, "
                "первой идет буква",
            )
        if t not in out:
            out.append(t)
    return out


async def _mapped(session, node: dict | None, meta: dict, hinfo: dict) -> NodeOut:
    """_map_node одной ноды с признаком занятого id (noderefs)."""
    taken = await noderefs.taken_ids(session, [node]) if node else set()
    return _map_node(
        node or {}, meta, hinfo, taken, await settings_store.get_agent_all(session)
    )


async def refuse_record_name(session, settings, name: str) -> None:
    """409, если имя ноды в сети (имя.базовый-домен) уже занято DNS-записью панели."""
    from app.api.settings import _read_hs_config

    cfg = _read_hs_config(settings.headscale_config_path)
    base_domain = str((cfg.get("dns") or {}).get("base_domain") or "").lower()
    fqdn = f"{name.lower()}.{base_domain}"
    if base_domain and fqdn in {
        str(r.get("name") or "").lower() for r in await settings_store.get_dns_records(session)
    }:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{fqdn} уже занято DNS-записью панели. Выберите другое имя "
            "или сначала уберите эту запись.",
        )


@router.get("", response_model=list[NodeOut])
async def list_nodes(_: CurrentUser, session: SessionDep) -> list[NodeOut]:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    nodes = await hs_call(client.get_nodes())
    meta = await settings_store.get_node_meta(session)
    hinfo = await hostinfo.read_all_async(settings.headscale_db_path)
    taken = await noderefs.taken_ids(session, nodes)
    agents = await settings_store.get_agent_all(session)
    return [_map_node(n, meta, hinfo, taken, agents) for n in nodes]


# Объявлено ДО "/{node_id}": иначе этот путь уедет туда как id ноды.
@router.get("/gone", response_model=list[GoneNodeOut])
async def list_gone(_: CurrentUser, session: SessionDep) -> list[GoneNodeOut]:
    """Пропавшие ноды, настройки которых панель держит до решения администратора."""
    settings = get_settings()
    require_hs(settings)
    if not (await noderefs.load(session))["gone"]:
        return []  # обычный случай: лишний раз headscale не спрашиваем
    nodes = await hs_call(get_client(settings).get_nodes())
    return [GoneNodeOut(**x) for x in await noderefs.gone_list(session, nodes)]


async def not_returned(session: SessionDep, client: HeadscaleClient) -> list[dict]:
    """Ноды, которые начали переподключать, а они не вернулись."""
    started = await settings_store.list_reconnecting(session)
    if not started:
        return []
    nodes = await hs_call(client.get_nodes())
    # вернулась, а коллектор еще не перенес настройки - или удаление не прошло
    back = {str((n.get("preAuthKey") or {}).get("id") or "") for n in nodes}
    ids = {str(n.get("id", "")) for n in nodes}
    return [x for x in started if x["key_id"] not in back and x["id"] not in ids]


@router.get("/reconnecting", response_model=list[ReconnectingOut])
async def list_reconnecting(_: CurrentUser, session: SessionDep) -> list[ReconnectingOut]:
    """Карточки у таких нод уже нет, и закрытое окно со скриптом иначе ничем было
    не заменить."""
    settings = get_settings()
    require_hs(settings)
    return [ReconnectingOut(**x) for x in await not_returned(session, get_client(settings))]


@router.delete("/reconnecting/{node_id}", status_code=204)
async def drop_reconnecting(node_id: NodeIdPath, user: CurrentUser, session: SessionDep) -> None:
    """Нода не вернется: снять ее настройки сейчас, а не через сутки."""
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    async with write_lock():
        found = [x for x in await not_returned(session, client) if x["id"] == node_id]
        if not found:
            raise HTTPException(status.HTTP_404_NOT_FOUND, NODE_GONE)
        await _withdraw_key(session, client, found[0]["key_id"])
        async with settings_store.atomic_update(session):
            await settings_store.drop_pending(session, found[0]["key_id"])
            for nid in await settings_store.drop_gateway(session, node_id):
                await settings_store.set_agent_use_exit(session, nid, "")
            await settings_store.clear_node_meta(session, node_id)
            await settings_store.forget_node_refs(session, node_id)
        await audit.record(session, user.username, "node_delete", node_id, found[0]["name"])
        await apply_policy(session, client, settings)
        await _release_dns_routes(session)


@router.get("/{node_id}", response_model=NodeOut)
async def get_node(node_id: NodeIdPath, _: CurrentUser, session: SessionDep) -> NodeOut:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    node = await hs_call(client.get_node(node_id), not_found=NODE_GONE)
    if not node:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NODE_GONE)
    meta = await settings_store.get_node_meta(session)
    hinfo = await hostinfo.read_all_async(settings.headscale_db_path)
    return await _mapped(session, node, meta, hinfo)


def _kind_ctx(meta: dict | None, node_id, kind: str | None) -> dict:
    """Мета для effective_kind: сохранённое значение + перекрытие из запроса.

    Запрос может касаться только галки шлюза — тогда kind в теле нет (None), и
    брать его надо из БД. Раньше сюда подставлялась пустая мета, тип считался
    авто-определением, и сервер без тегов и маршрутов оказывался «устройством»:
    панель отказывалась делать шлюзом ровно ту ноду, ради которой ручной выбор
    типа и придуман.
    """
    ctx = dict(meta or {})
    nid = str(node_id)
    entry = dict(ctx.get(nid) or {})
    if kind is not None:
        entry["kind"] = kind
    ctx[nid] = entry
    return ctx


async def _set_policy_tags(session, client, settings, node_id, previous, wanted):
    await hs_call(declare_tags(session, client, settings, sorted(set(wanted) - set(previous))))
    node = await hs_call(client.set_node_tags(node_id, wanted))
    if not node or set(editable_tags(node)) != set(wanted):
        node = await hs_call(client.get_node(node_id), not_found=NODE_GONE)
    if not node or set(editable_tags(node)) != set(wanted):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Headscale не подтвердил теги ноды")
    return node


async def _restore_node_policy(session, client, settings, node_id, previous_tags=None):
    if previous_tags is not None:
        try:
            current = await client.get_node(node_id)
            if current and set(editable_tags(current)) != set(previous_tags):
                restored = exitvia.keep_tagged(previous_tags)
                await _set_policy_tags(
                    session, client, settings, node_id, editable_tags(current), restored
                )
        except Exception:
            log.exception("Не удалось восстановить теги ноды %s", node_id)
    await apply_policy(session, client, settings)


async def _refuse_role_rules_on_device(session, client, node_id, before, after, meta, new_meta, hint):
    """Не дать правке ролей или типа молча выключить правила «-> роль».

    Роль, висящая на устройстве, выпадает из целей правил (aclgen: иначе доступ
    открылся бы и к личной машине), и правила «-> tag:web» перестают работать
    для ВСЕХ серверов с этой ролью. При сохранении правил это ловит
    policy._refuse_inert_rules, а здесь та же ситуация возникает с другой
    стороны: роль дали устройству или сервер с ролью сделали устройством.
    Отказываем только в НОВОЙ потере: уже нерабочие правила правку не блокируют.
    """
    from app.api.policy import device_role_targets

    rules = await settings_store.get_acl_rules(session)
    if not any((r.get("dst") or {}).get("kind") == "tag" for r in rules):
        return
    others = [
        n for n in await hs_call(client.get_nodes()) if str(n.get("id", "")) != str(node_id)
    ]
    was = set(device_role_targets(rules, [*others, before], meta))
    lost = [t for t in device_role_targets(rules, [*others, after], new_meta) if t not in was]
    if lost:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Роль «{lost[0]}» - цель правил доступа, а на устройстве роль из целей "
            "выпадает (иначе доступ открылся бы к личной машине): эти правила "
            f"перестали бы работать для всех серверов с этой ролью. {hint}",
        )


async def _refuse_node_rules_on_device(session, node_id, node, meta, new_meta, proposed=None):
    """Не дать смене типа молча выключить правила «-> эта нода».

    Устройство не бывает назначением: сборщик выбрасывает такие правила, и
    доступ, который админ видит в «Доступах», в сети пропадал без единой ошибки.
    При сохранении правил это ловит policy._refuse_inert_rules, а здесь в то же
    состояние попадают с другой стороны - сервер переводят в устройства сменой
    типа либо снимают последнюю роль или маршрут, из-за которых он был сервером
    (`proposed` - нода после правки).
    Отказываем только в новой потере: уже устройство правку не блокирует.
    """
    after = effective_kind(proposed or node, new_meta)
    if effective_kind(node, meta) != "server" or after == "server":
        return
    nid = str(node_id)
    for r in await settings_store.get_acl_rules(session):
        dst = r.get("dst") or {}
        if dst.get("kind") == "node" and str(dst.get("value") or "") == nid:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Нода - цель правил доступа, а к устройствам доступ не открывают: "
                "эти правила перестали бы работать. Сначала уберите их в «Доступах» "
                "или задайте ноде тип «Сервер».",
            )


async def _require_server_for_routes(session, node, meta, gateway, agent_cfg=None):
    if effective_kind(node, meta) == "server":
        return
    # Маршруты и выход в интернет раздает только сервер. Узел, который админ
    # пометил устройством, с одобренными маршрутами или заданием агенту
    # становился роутером подсети или exit-нодой: другие узлы ходили через него
    # и видели его пиром, хотя устройство не бывает ни назначением, ни выходом.
    cfg = agent_cfg or {}
    if node.get("approvedRoutes") or cfg.get("routes") or cfg.get("exit"):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Маршруты и выход в интернет раздает только сервер. "
            "Сначала снимите маршруты ноды или задайте тип «Сервер».",
        )
    if gateway:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Шлюзом выхода в интернет может быть только сервер. "
            "Сначала снимите «Шлюз выхода в интернет» у этой ноды.",
        )
    directions = await settings_store.get_routing(session)
    if any(str(d.get("via") or "") == str(node["id"]) for d in directions.values()):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Нода служит выходом в разделе «Маршрутизация». "
            "Сначала уберите эти направления или задайте тип «Сервер».",
        )


def _kind_widens(before, meta, after, new_meta, directions) -> bool:
    """Расширяет ли смена типа доступ.

    Сервером нода становится целью правил «-> все серверы» и admin-устройств и
    источником правил и направлений «все серверы». Устройством - источником
    направлений «все устройства»: если такие есть, это тоже новый доступ.
    """
    kind = effective_kind(after, new_meta)
    if effective_kind(before, meta) == kind:
        return False
    return kind == "server" or any(
        d.get("src_kind") == "devices" and routing._dst_ips(d) for d in directions.values()
    )


async def _undo_node_change(session, client, settings, node_id, written, previous_tags=None):
    """Вернуть записанное запросом и сверить с ним headscale.

    Вызывается после отказа headscale, потерянного ответа или отмены запроса,
    поэтому под CancelScope(shield=True): прерванный откат оставил бы в панели
    одно, а в сети другое.
    """
    try:
        await settings_store.revert_tracked(session, written)
    except Exception:
        log.exception("Не удалось вернуть настройки ноды %s", node_id)
    await _restore_node_policy(session, client, settings, node_id, previous_tags)


def _meta_changes(before: dict, after: dict) -> str:
    """Что изменили в карточке - для журнала. Тексты и списки - только имя поля."""
    out = []
    for field in sorted(before.keys() | after.keys()):
        old, new = before.get(field), after.get(field)
        if old == new:
            continue
        if isinstance(old, bool) or isinstance(new, bool):
            out.append(f"{field}={'on' if new else 'off'}")
        elif field in ("kind", "force_exit"):
            out.append(f"{field}={new or '-'}")
        else:
            out.append(field)
    return ", ".join(out)


@router.post("/{node_id}/meta", response_model=NodeOut)
async def set_meta(
    node_id: NodeIdPath,
    body: NodeMetaIn,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> NodeOut:
    return await with_step_up(
        session, request, user, body,
        lambda confirmed: _set_meta(node_id, body, user, session, confirmed),
    )


async def _set_meta(
    node_id: str, body: NodeMetaIn, user: CurrentUser, session: SessionDep, confirmed: bool
) -> NodeOut:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    username = user.username
    async with write_lock():
        node = await hs_call(client.get_node(node_id), not_found=NODE_GONE)
        if not node:
            raise HTTPException(status.HTTP_404_NOT_FOUND, NODE_GONE)
        previous_tags = editable_tags(node)
        await settings_store.claim_pending_meta(session, [node])  # см. _set_tags
        await hs_call(enrollkind.apply_now(session, client, settings))
        # Проверки - до записи, без замка настроек и открытой транзакции: в них
        # есть запросы к headscale. Всё, что влияет на политику (тип, флаги,
        # шлюзы, выход, правила, exit агента), меняется только под замком
        # политики, а он здесь взят, так что прочитанное не устареет до записи.
        meta = await settings_store.get_node_meta(session)
        stored = meta.get(node_id) or {}
        # Нода на id, занятом другой машиной, и новый шлюз на таком id: записанное
        # смешалось бы с настройками прежней машины (noderefs). Шлюз, уже
        # выбранный раньше, правке остального не мешает.
        had_via = [str(v) for v in stored.get("exit_via") or []]
        via = body.exit_via
        if via is not None:
            via = routing.only_edited(via, body.exit_via_base, had_via)
        new_refs = {node_id} | (set(via or []) - set(had_via))
        if body.force_exit:
            new_refs.add(body.force_exit)
        await noderefs.refuse_taken(session, lambda: hs_call(client.get_nodes()), new_refs)
        was_gateway = bool(stored.get("exit_gateway"))
        gateway = was_gateway if body.exit_gateway is None else body.exit_gateway
        agents = await settings_store.get_agent_all(session)
        if body.kind is not None or gateway:
            agent_cfg = dict(agents.get(node_id) or {})
            if was_gateway and not gateway:
                agent_cfg.pop("exit", None)  # этот же запрос снимает exit у агента
            await _require_server_for_routes(
                session, node, _kind_ctx(meta, node_id, body.kind), gateway, agent_cfg
            )
        if body.kind is not None:
            await _refuse_role_rules_on_device(
                session, client, node_id, node, node, meta,
                _kind_ctx(meta, node_id, body.kind),
                "Сначала снимите роль с ноды или уберите ее из правил в «Доступах».",
            )
            await _refuse_node_rules_on_device(
                session, node_id, node, meta, _kind_ctx(meta, node_id, body.kind)
            )

        force = body.force_exit
        if via is not None or force is not None:
            effective_force = str(stored.get("force_exit") or "") if force is None else force
            via = list(stored.get("exit_via") or []) if via is None else list(via)
            if effective_force and effective_force not in via:
                via.append(effective_force)
            gateways = set(exitvia.gateways(meta))
            if (effective_force and effective_force not in gateways) or (
                body.exit_via is not None and set(via) - gateways
            ):
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "Выход возможен только через сервер, помеченный «Шлюз выхода в интернет».",
                )
        # Нода не выходит через саму себя, а шлюз - через другой шлюз:
        # tailscale не дает одновременно раздавать выход и пользоваться им,
        # агент падал каждый цикл, а шлюз переставал нормально работать.
        final_force = str(stored.get("force_exit") or "") if force is None else str(force or "")
        final_via = (
            [str(v) for v in (stored.get("exit_via") or [])] if via is None else [str(v) for v in via]
        )
        if final_force == str(node_id) or str(node_id) in final_via:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Нода не может выходить в интернет через саму себя."
            )
        if gateway and final_force:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Шлюз выхода сам не выходит через другой шлюз. "
                "Сначала снимите принудительный выход у этой ноды.",
            )
        if final_force and not gateway and (agents.get(str(node_id)) or {}).get("exit"):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Нода сама раздает выход в интернет (окно «Маршруты») и не может "
                "выходить через шлюз. Сначала снимите у нее Exit-node.",
            )
        gw_ip = ""
        if force:
            gw = await hs_call(client.get_node(force))
            gw_ip = aclgen._ipv4(gw or {}) or ""
            try:
                ready = bool(gw_ip and ipaddress.ip_address(gw_ip) in aclgen.MESH_RANGE)
            except ValueError:
                ready = False
            if not ready:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, "У шлюза выхода нет IPv4-адреса в сети"
                )

        # Все, что открывает ноде новый доступ (или открывает доступ к ней),
        # одним токеном сессии не выдается - как правило в «Доступах». Снятие
        # прав, описание и группа подтверждения не требуют. «Не слать алерты» и
        # «скрыть» требуют: ими отключаются алерты о ноде, как и в их настройках.
        if not confirmed and (
            (body.muted and not stored.get("muted"))
            or (body.hidden and not stored.get("hidden"))
            # «админ» открывает все серверы на всех портах
            or (body.admin and not stored.get("admin"))
            # шлюз принимает интернет-трафик других нод
            or (gateway and not stored.get("exit_gateway"))
            # новый разрешенный выход и увод всего трафика ноды на другой шлюз
            or (via is not None and set(map(str, via)) - set(map(str, stored.get("exit_via") or [])))
            or (force and force != str(stored.get("force_exit") or ""))
            or _kind_widens(
                node, meta, node, _kind_ctx(meta, node_id, body.kind),
                await settings_store.get_routing(session),
            )
        ):
            raise StepUpNeeded

        tag = exitvia.gateway_tag(node_id)
        async with settings_store.tracked_update(session) as written:
            await settings_store.set_node_meta(
                session, node_id, body.description, body.kind, body.admin,
                body.group, body.subgroup, body.muted, body.hidden,
                body.exit_gateway, via, force,
            )
            if was_gateway and not gateway:
                for nid in await settings_store.drop_gateway(session, node_id):
                    await settings_store.set_agent_use_exit(session, nid, "")
            if force is not None:
                await settings_store.set_agent_use_exit(session, node_id, gw_ip)
            if gateway:
                wanted = list(dict.fromkeys([*previous_tags, tag]))
                await _set_agent_exit(session, node_id, True)
                if not was_gateway:
                    await _adopt_exit_approval(session, node_id, node)
            elif tag in previous_tags:
                wanted = exitvia.keep_tagged([t for t in previous_tags if t != tag])
                await _set_agent_exit(session, node_id, False)
            else:
                wanted = previous_tags
                if was_gateway:
                    await _set_agent_exit(session, node_id, False)

        # Пуш - после записи и уже без замка настроек. Отказ, потерянный ответ
        # или отмена возвращают записанное и сверяют с ним теги и политику.
        tags_started = False
        try:
            # Чтение - тоже внутри: сбой здесь откатывает записанное, как и отказ
            # headscale.
            meta = await settings_store.get_node_meta(session)
            updated = meta.get(node_id) or {}
            if set(wanted) != set(previous_tags):
                tags_started = True
                node = await _set_policy_tags(
                    session, client, settings, node_id, previous_tags, wanted
                )
            if tags_started or any(
                updated.get(field) != stored.get(field)
                for field in ("kind", "admin", "exit_gateway", "exit_via")
            ):
                await hs_call(require_policy(session, client, settings))
        except BaseException:
            with CancelScope(shield=True):
                await _undo_node_change(
                    session, client, settings, node_id, written,
                    previous_tags if tags_started else None,
                )
            raise
    await audit.record(session, username, "node_meta", node_id, _meta_changes(stored, updated))
    hinfo = await hostinfo.read_all_async(settings.headscale_db_path)
    return _map_node(node, meta, hinfo, agents=await settings_store.get_agent_all(session))


# Что снимают принятие машины и чистка пропавших: все, что панель держит по id
# ноды. Заметки и блок агентов откатываются отдельно и по полям (revert_tracked):
# за время пуша опросы нод переписывают блок агентов, и сравнение целиком откат
# бы пропустило. Так же и отметки о нодах (restore_marks): их обновляет коллектор.
_NODE_REF_KEYS = (
    settings_store.ACL_RULES_KEY, settings_store.ROUTING_KEY, settings_store.DNS_RECORDS_KEY,
    settings_store.PENDING_META_KEY, dnsrecords.KEPT_ROUTES_KEY,
)


async def _drop_node_refs(session, client, settings, drop, ids: list[str]) -> list[str]:
    """Снять настройки за `ids` (drop - noderefs.accept или forget_gone) и
    отправить политику. Возвращает id, за которыми что-то снято; пусто - менять
    было нечего и политика не отправлялась."""
    async with write_lock():
        nodes = await hs_call(client.get_nodes())
        before = {k: await settings_store.get_raw(session, k) for k in _NODE_REF_KEYS}
        marks = await settings_store.get_raw(session, noderefs.IDENT_KEY)
        done, tracked = await drop(session, nodes, ids)
        if not done:
            return []
        after = {k: await settings_store.get_raw(session, k) for k in _NODE_REF_KEYS}
        try:
            await hs_call(require_policy(session, client, settings))
        except BaseException:
            # Отказ, потерянный ответ или отмена: возвращаем то, что сняли, если
            # с тех пор этого никто не поменял, и сверяем политику.
            with CancelScope(shield=True):
                try:
                    async with settings_store.atomic_update(session):
                        for key, value in before.items():
                            if value == after[key]:
                                continue  # этот ключ не меняли
                            if await settings_store.get_raw(session, key) == after[key]:
                                await settings_store.set_raw(session, key, value or "")
                        await noderefs.restore_marks(session, marks, done)
                    await settings_store.revert_tracked(session, tracked)
                    await apply_policy(session, client, settings)
                except Exception:
                    log.exception("Не удалось вернуть снятые настройки нод")
            raise
        await _release_dns_routes(session)
    return done


@router.post("/accept", response_model=AcceptNodesOut)
async def accept_nodes(body: AcceptNodesIn, user: CurrentUser, session: SessionDep) -> AcceptNodesOut:
    """Принять машины на id, которые раньше принадлежали другим (noderefs).

    Снимает все настройки прежних машин за этими id (правила, заметки, шлюз и
    выход через него, направления, агента, имена, отложенный перенос) и
    запоминает новые машины. Доступ это только сужает: пока id занят, политика
    и так ничего из этого не выдает. Поэтому пароль не нужен, а безвозвратность
    интерфейс объясняет в окне подтверждения.
    """
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    accepted = await _drop_node_refs(session, client, settings, noderefs.accept, body.ids)
    if not accepted:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Эти ноды уже приняты или их id не занят другой машиной. Обновите список.",
        )
    for nid in accepted:
        await audit.record(
            session, user.username, "node_accept", nid,
            "машина на id принята: настройки прежней машины сняты",
        )
    # Маршруты, которые панель одобряла прежней машине, отзовет сверка: учет
    # одобрений за id остался (noderefs._forget_reused).
    try:
        if await routing.reconcile_approvals(session, client):
            await apply_policy(session, client, settings)
    except HeadscaleError:
        log.warning("не удалось сверить одобрения после принятия машин", exc_info=True)
    return AcceptNodesOut(accepted=accepted)


@router.post("/gone/forget", response_model=ForgetGoneOut)
async def forget_gone_nodes(
    body: ForgetGoneIn, user: CurrentUser, session: SessionDep
) -> ForgetGoneOut:
    """Снять настройки нод, которые пропали разом и сами не вернутся.

    То же, что удаление ноды, только самой ноды в headscale уже нет. Доступ это
    не расширяет, поэтому без пароля; безвозвратность объясняет интерфейс.
    """
    settings = get_settings()
    require_hs(settings)
    done = await _drop_node_refs(
        session, get_client(settings), settings, noderefs.forget_gone, body.ids
    )
    if not done:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Эти ноды уже вернулись или их настройки сняты. Обновите список.",
        )
    for nid in done:
        await audit.record(
            session, user.username, "node_refs_forget", nid,
            "настройки пропавшей ноды сняты вручную",
        )
    return ForgetGoneOut(forgotten=done)


@router.post("/{node_id}/exit-clients", response_model=NodeOut)
async def set_exit_clients(
    node_id: NodeIdPath,
    body: ExitClientsIn,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> NodeOut:
    """Обновить разрешённые устройства и сбросить принудительный выход у исключённых."""
    return await with_step_up(
        session, request, user, body,
        lambda confirmed: _set_exit_clients(node_id, body, user, session, confirmed),
    )


async def _set_exit_clients(
    node_id: str, body: ExitClientsIn, user: CurrentUser, session: SessionDep, confirmed: bool
) -> NodeOut:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    username = user.username
    async with write_lock():
        node = await hs_call(client.get_node(node_id), not_found=NODE_GONE)
        if not node:
            raise HTTPException(status.HTTP_404_NOT_FOUND, NODE_GONE)
        nodes = await hs_call(client.get_nodes()) or []
        await settings_store.claim_pending_meta(
            session, [n for n in nodes if str(n.get("id", "")) in {node_id, *body.devices}])
        meta = await settings_store.get_node_meta(session)
        if node_id not in exitvia.gateways(meta):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Сервер не помечен шлюзом выхода")
        device_ids = [
            str(n.get("id", "")) for n in nodes if effective_kind(n, meta) != "server"
        ]
        allowed = {
            did for did in device_ids
            if node_id in map(str, (meta.get(did) or {}).get("exit_via") or [])
        }
        devices = routing.only_edited(body.devices, body.base, sorted(allowed))
        # Шлюз на занятом id и новый клиент на таком id ждут принятия машины
        # (noderefs). Снятие клиента проходит.
        await noderefs.refuse_taken(
            session, nodes, {node_id, *((set(device_ids) & set(devices)) - allowed)}
        )
        if not confirmed and (set(device_ids) & set(devices)) - allowed:
            raise StepUpNeeded
        # Запись - короткой транзакцией, пуш - после нее, без замка настроек.
        async with settings_store.tracked_update(session) as written:
            changed = await settings_store.set_gateway_clients(
                session, node_id, devices, device_ids
            )
        if changed:
            try:
                await hs_call(require_policy(session, client, settings))
            except BaseException:
                with CancelScope(shield=True):
                    await _undo_node_change(session, client, settings, node_id, written)
                raise
        meta = await settings_store.get_node_meta(session)
    await audit.record(session, username, "node_exit_clients", node_id, str(len(devices)))
    hinfo = await hostinfo.read_all_async(settings.headscale_db_path)
    return _map_node(node, meta, hinfo, agents=await settings_store.get_agent_all(session))


async def _adopt_exit_approval(session, node_id: str, node: dict) -> None:
    """Шлюз включен на ноде, чей exit уже одобрен вручную: одобрение переходит
    к панели.

    Иначе снятие галки шлюза его не снимало: коллектор отзывает только то, что
    одобрила сама панель, и нода оставалась рабочей exit-нодой для правил
    «в интернет», хотя в панели больше не была шлюзом.
    """
    approved = set(node.get("approvedRoutes") or [])
    if not approved & set(EXIT_ROUTES):
        return
    agents = await settings_store.get_agent_all(session)
    cfg = agents.get(node_id) or {}
    owned = set(cfg.get("panel_approved") or [])
    if set(EXIT_ROUTES) <= owned:
        return
    cfg["panel_approved"] = sorted(owned | set(EXIT_ROUTES))
    agents[node_id] = cfg
    await settings_store.set_agent_all(session, agents)


async def _set_agent_exit(session, node_id: str, on: bool) -> None:
    """Включить/выключить exit у агента ноды (шлюз выхода = exit-нода)."""
    agents = await settings_store.get_agent_all(session)
    cfg = agents.get(node_id) or {}
    if bool(cfg.get("exit")) == on:
        return
    cfg["exit"] = on
    agents[node_id] = cfg
    await settings_store.set_agent_all(session, agents)


async def _node_or_none(client, node_id: str) -> dict | None:
    try:
        return await hs_call(client.get_node(node_id), not_found=NODE_GONE) or None
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
        return None


@router.post("/{node_id}/reconnect", response_model=EnrollOut)
async def reconnect_node(
    node_id: NodeIdPath,
    body: ReconnectIn,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> EnrollOut:
    """Переподключить ноду: удаляет её запись в headscale (освобождает IP) и отдаёт
    скрипт для запуска на самой ноде (logout+up с новым ключом → новый IP из текущего
    диапазона). Имя ноды сохраняется."""
    # Занятый id - отказ до пароля: спрашивать его ради 409 незачем.
    settings = get_settings()
    require_hs(settings)
    node = await _node_or_none(get_client(settings), node_id)
    if node:
        await noderefs.refuse_taken(session, [node], {node_id})
    elif await settings_store.pending_reconnect(session, node_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NODE_GONE)
    # Ответ - одноразовый ключ подключения, то есть машина в сети с ролями этой
    # ноды. Как и обычное подключение, требует пароля (и кода при 2FA).
    await confirm_step_up(session, request, user, body.password, body.otp)
    async with write_lock():
        return await _reconnect_node(node_id, body, user, session)


async def _reconnect_node(
    node_id: str, body: ReconnectIn, user: CurrentUser, session: SessionDep
) -> EnrollOut:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    node = await _node_or_none(client, node_id)
    if not node:
        # Ответ на первую попытку мог потеряться: нода уже удалена, а скрипт
        # человек не получил. Повтор выдает новый по отложенной записи, иначе
        # настройки ноды и правила за ее id не вернулись бы никогда.
        started = await settings_store.pending_reconnect(session, node_id)
        if started is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, NODE_GONE)
        name, entry = started
        previous = str(entry.get("key_id") or "")
        for n in await hs_call(client.get_nodes()):
            # Машина уже вернулась по первому ключу и ждет переноса настроек:
            # новый ключ в записи отвязал бы их от нее.
            if str((n.get("preAuthKey") or {}).get("id") or "") == entry.get("key_id"):
                raise HTTPException(status.HTTP_404_NOT_FOUND, NODE_GONE)
        issued = await _issue_reconnect(
            node_id, name, entry["roles"], dict(entry.get("meta") or {}), body, user, session
        )
        await _withdraw_key(session, client, previous)
        return issued
    # Заметка и правила за занятым id - прежней машины: перенос отдал бы их
    # новой (noderefs).
    await noderefs.refuse_taken(session, [node], {node_id})
    # Нода только что вернулась по прошлому переподключению, и коллектор еще не
    # перенес на нее настройки: переносим сейчас, иначе новая запись затрет их.
    await settings_store.claim_pending_meta(session, [node])
    # Имя приходит из headscale, а уходит в root-скрипт, который человек
    # запускает на машине. Через обычное подключение оно валидируется схемой, и
    # тут проверка стоит одну строку: своё имя нода выбирает сама
    # (tailscale up --hostname), а headscale её выбор нормализует не до конца.
    raw_name = str(node.get("givenName") or node.get("name", "") or "node")
    try:
        name = normalize_node_name(raw_name)
    except ValueError:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Имя ноды «{raw_name}» не годится для скрипта подключения: "
            "переименуйте ноду и повторите.",
        ) from None

    # Обычные роли принадлежат ноде и переживают переподключение. Тег
    # шлюза привязан к старому id — новый назначит коллектор.
    roles = [t for t in node_tags(node) if not t.startswith(exitvia.GATEWAY_TAG_PREFIX)]
    return await _issue_reconnect(node_id, name, roles, None, body, user, session, node)


async def _withdraw_key(session: SessionDep, client: HeadscaleClient, key_id: str) -> None:
    """Погасить ключ прошлой попытки: настройки ноды ждут уже нового, а по старому
    скрипту до конца часа вошла бы вторая машина с теми же ролями. Не вышло - он
    остается в списке приглашений, где его можно отозвать."""
    try:
        if any(str(k.get("id") or "") == key_id for k in await client.list_preauthkeys()):
            await client.delete_preauthkey(key_id)
    except HeadscaleError:
        log.warning("прежний ключ переподключения %s не удален", key_id)
        return
    await settings_store.drop_invite(session, key_id)


async def _issue_reconnect(
    node_id: str, name: str, roles: list[str], note: dict | None, body: ReconnectIn,
    user: CurrentUser, session: SessionDep, node: dict | None = None,
) -> EnrollOut:
    """Ключ, скрипт и отложенные настройки. node=None - нода уже удалена первой
    попыткой, note - ее настройки из отложенной записи."""
    settings = get_settings()
    client = get_client(settings)
    await hs_call(declare_tags(session, client, settings, roles))
    hs_user = await hs_call(client.ensure_user(settings.default_user))
    exp = datetime.now(timezone.utc) + timedelta(minutes=settings.enroll_key_ttl_minutes)
    exp_iso = exp.isoformat().replace("+00:00", "Z")
    key = await hs_call(
        client.create_preauthkey(
            str(hs_user.get("id", "")),
            reusable=False,
            ephemeral=False,
            expiration=exp_iso,
            acl_tags=roles,
        )
    )
    key_id = str(key.get("id") or "")
    if not key_id or not key.get("key"):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Headscale не вернул ключ переподключения")
    version = await settings_store.get_tailscale_version(session, settings)
    ca_pem = await ca.root_for(session, body.os) if await ca.auto_install(session) else ""
    kind = effective_kind(node, await settings_store.get_node_meta(session)) if node else (note or {}).get("kind")
    script = enroll.build_script(
        body.os, settings, key.get("key", ""), name, version=version,
        force_reauth=True, ca_pem=ca_pem, kind=kind or "",
    )
    from app.api.enroll import _join_link

    # Готовим ссылку и перенос до удаления старой ноды. При ошибке записи она
    # останется на связи. Старая мета удаляется при подтверждении нового id.
    async with settings_store.atomic_update(session):
        if node is not None:
            meta = await settings_store.get_node_meta(session)
            note = dict(meta.get(node_id) or {})
            if not note.get("kind") and effective_kind(node, meta) == "server":
                # Одобрения маршрутов на новый id не переходят, и сервер, которым нода
                # была из-за них, вернулся бы устройством - без доступов к нему.
                note["kind"] = "server"
        await settings_store.stash_node_meta(
            session, name, note or {}, old_id=node_id, key_id=key_id, until=exp.isoformat(),
            roles=roles, key_created=str(key.get("createdAt") or ""),
        )
        await settings_store.save_enroll_name(
            session, key_id, name, exp.isoformat(), by=user.username,
            key_created=str(key.get("createdAt") or ""),
        )
        url, cmd = await _join_link(
            session, settings, script, body.os, exp_iso,
            key_id=key_id, name=name, by=user.username, reconnect=True,
        )
    try:
        await hs_call(_delete_if_present(client, node_id))
    except HTTPException:
        # Удаление могло выполниться, хотя ответ потерялся. Выдаем уже
        # подготовленное подключение только после подтвержденного 404. Исход
        # неясен - отказ headscale как есть: повтор найдет отложенную запись.
        if await _node_or_none(client, node_id):
            await settings_store.drop_pending(session, key_id)
            # Скрипт никто не увидел, а ключ с ролями ноды жил бы еще час.
            await settings_store.drop_invite(session, key_id)
            try:
                await client.delete_preauthkey(key_id)
            except HeadscaleError:
                log.warning("ключ несостоявшегося переподключения %s не удален", key_id)
            raise
    await audit.record(session, user.username, "node_reconnect", node_id, name)
    await _note_empty_network(session, client)
    await apply_policy(session, client, settings)
    return EnrollOut(
        os=body.os,
        hostname=name,
        login_server=settings.headscale_server_url,
        script=script,
        key_id=key_id,
        expires_at=exp_iso,
        join_url=url,
        join_cmd=cmd,
    )


@router.post("/{node_id}/rename", response_model=NodeOut)
async def rename_node(
    node_id: NodeIdPath,
    body: NodeRenameIn,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> NodeOut:
    """Имя ноды - это и ее имя в MagicDNS, поэтому новое требует пароля: иначе
    угнанной сессией имя сервера отдали бы другой машине."""
    return await with_step_up(
        session, request, user, body,
        lambda confirmed: _rename_node(node_id, body, user, session, confirmed),
    )


async def _rename_node(
    node_id: str, body: NodeRenameIn, user: CurrentUser, session: SessionDep, confirmed: bool
) -> NodeOut:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    # Занятость имени проверяем сами и БЕЗ оглядки на регистр: headscale
    # различает «WEB-FRA» и «web-fra», а MagicDNS — нет. Такая пара уживалась в
    # списке, но имя в сети доставалось одной из них, и обращение по имени
    # молча уходило на ЧУЖУЮ машину.
    # Под замком политики: его же держит сохранение DNS-записей, и проверка
    # «имя свободно» не разъедется с записью, сохранённой в тот же момент.
    async with write_lock():
        same = False
        for n in await hs_call(client.get_nodes()):
            if str(n.get("id", "")) == str(node_id):
                same = str(n.get("givenName") or "").lower() == body.name
                continue
            if str(n.get("givenName") or "").lower() == body.name:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "Имя уже занято другой нодой"
                )
        # Обратная сторона проверки при сохранении DNS-записей: там запрещено
        # заводить запись с MagicDNS-именем ноды, а переименование ноды в имя уже
        # существующей записи проходило. Два ответа на одно имя - и обращение
        # по нему уходило то на ноду, то по записи панели.
        await refuse_record_name(session, get_settings(), body.name)
        if not confirmed and not same:
            raise StepUpNeeded
        node = await hs_call(client.rename_node(node_id, body.name), not_found=NODE_GONE)
    await audit.record(session, user.username, "node_rename", node_id, body.name)
    meta = await settings_store.get_node_meta(session)
    hinfo = await hostinfo.read_all_async(get_settings().headscale_db_path)
    return await _mapped(session, node, meta, hinfo)


@router.post("/{node_id}/tags", response_model=NodeOut)
async def set_tags(
    node_id: NodeIdPath,
    body: NodeTagsIn,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> NodeOut:
    return await with_step_up(
        session, request, user, body,
        lambda confirmed: _set_tags(node_id, body, user, session, confirmed),
    )


async def _set_tags(
    node_id: str, body: NodeTagsIn, user: CurrentUser, session: SessionDep, confirmed: bool
) -> NodeOut:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    tags = _normalize_tags(body.tags)
    # Служебные теги (tag:xgw-*) — не роли, их ставит только сама панель по галке
    # «Шлюз выхода». Принять такой тег снаружи означало бы дать выдать ЛЮБУЮ ноду
    # за шлюз выхода: она попала бы под via-грант чужих устройств и принимала бы их
    # интернет-трафик, причём незаметно — в UI служебные теги скрыты.
    if any(exitvia.is_service_tag(t) for t in tags):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Служебные теги шлюза выхода назначаются только галкой «Шлюз выхода в "
            "интернет» — вручную их задавать нельзя.",
        )
    # Уже висящие служебные теги СОХРАНЯЕМ: список тегов перезаписывается целиком,
    # а роли в UI показываются без служебных — иначе правка роли у сервера-шлюза
    # молча срывала бы с него тег, и выход через этот шлюз перестал бы работать.
    async with write_lock():
        current = await hs_call(client.get_node(node_id), not_found=NODE_GONE)
        if not current:
            raise HTTPException(status.HTTP_404_NOT_FOUND, NODE_GONE)
        # Нода только что переподключилась, а ее тип, правила и шлюз еще ждут
        # коллектора: без типа она выглядела устройством, роль закрепляла это
        # навсегда, и сервер выпадал из целей своих же правил.
        await settings_store.claim_pending_meta(session, [current])
        await hs_call(enrollkind.apply_now(session, client, settings))
        previous = editable_tags(current)
        if body.base is not None:
            # Только то, что изменили в этом окне: роли, которые за это время
            # поставили или сняли в другом, остаются как есть.
            base, now = set(_normalize_tags(body.base)), set(node_tags(current))
            tags = [t for t in tags if t in now or t not in base] + [
                t for t in previous if t not in base and t not in tags
                and not exitvia.is_service_tag(t)
            ]
        if set(tags) - set(node_tags(current)):
            # Новая роль на занятом id ждет принятия машины, снятие проходит.
            await noderefs.refuse_taken(session, [current], {node_id})
        keep = [t for t in previous if exitvia.is_service_tag(t)]
        # При снятии последней роли остаётся служебный маркер Headscale.
        want = exitvia.keep_tagged(tags + keep)
        node = current
        if set(want) != set(previous):
            meta = await settings_store.get_node_meta(session)
            tag_field = "tags" if isinstance(current.get("tags"), list) else "forcedTags"
            proposed = {**current, tag_field: want}
            # Роль не должна молча менять тип. Авто-тип считает сервером любую
            # ноду с ролью, и устройство без явного типа после «+ роль» становилось
            # сервером: целью правил «-> все серверы», а admin-устройства получали к
            # нему «*». Админ видел в карточке «Устройство» и тип не менял, значит
            # такой и фиксируем. Сервером нода становится только явным выбором типа.
            stored_kind = (meta.get(node_id) or {}).get("kind")
            # Со снятием последней роли - то же в другую сторону: сервер становился
            # устройством, и доступы к нему вместе с алертами молча пропадали.
            kind_now = effective_kind(current, meta)
            pin = (
                kind_now
                if stored_kind not in ("server", "device")
                and effective_kind(proposed, meta) != kind_now
                else ""
            )
            new_meta = _kind_ctx(meta, node_id, pin) if pin else meta
            await _require_server_for_routes(
                session, proposed, new_meta, node_id in exitvia.gateways(meta),
                (await settings_store.get_agent_all(session)).get(node_id),
            )
            await _refuse_role_rules_on_device(
                session, client, node_id, current, proposed, meta, new_meta,
                "Сделайте ноду сервером или выберите другую роль.",
            )
            await _refuse_node_rules_on_device(
                session, node_id, current, meta, new_meta, proposed
            )
            # Роль приносит ноде доступы, которые на нее выданы. Снятие роли
            # доступ сужает, кроме смены типа (сервер без ролей - устройство).
            if not confirmed and (
                set(tags) - set(node_tags(current))
                or _kind_widens(
                    current, meta, proposed, new_meta, await settings_store.get_routing(session)
                )
            ):
                raise StepUpNeeded
            # Тип пишем до пуша: политика собирается из БД и должна уже видеть
            # «устройство». Запросы к headscale идут после записи, без замка
            # настроек, а при сбое тип возвращается вместе с тегами.
            async with settings_store.tracked_update(session) as written:
                if pin:
                    await settings_store.set_node_meta(session, node_id, kind=pin)
            try:
                node = await _set_policy_tags(session, client, settings, node_id, previous, want)
                await hs_call(require_policy(session, client, settings))
            except BaseException:
                with CancelScope(shield=True):
                    await _undo_node_change(
                        session, client, settings, node_id, written, previous
                    )
                raise
        await settings_store.forget_enroll_roles(session, node_id)
    await audit.record(session, user.username, "node_tags", node_id, ", ".join(tags))
    meta = await settings_store.get_node_meta(session)
    hinfo = await hostinfo.read_all_async(get_settings().headscale_db_path)
    return await _mapped(session, node, meta, hinfo)


@router.post("/{node_id}/routes", response_model=NodeOut)
async def set_routes(
    node_id: NodeIdPath,
    body: NodeRoutesIn,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> NodeOut:
    """Задаёт полный список одобренных маршрутов ноды (subnet + exit)."""
    return await with_step_up(
        session, request, user, body,
        lambda confirmed: _set_routes(node_id, body, user, session, confirmed),
    )


async def _set_routes(
    node_id: str, body: NodeRoutesIn, user: CurrentUser, session: SessionDep, confirmed: bool
) -> NodeOut:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    routes = sorted(routing.approved_route_set(body.routes))
    # Снятая галка должна означать «маршрута больше нет», а не «нет до
    # следующего цикла»: коллектор заново одобряет всё, что панель держит в
    # конфиге агента или выводит из направлений. Раньше запрос отвечал 200, в
    # интерфейсе маршрут исчезал, а через минуту возвращался в сеть.
    # Маршруты агента и направления меняются только под замком политики, так
    # что замок настроек нужен лишь на короткую запись конфига агента: запросы
    # к headscale под ним останавливали опросы агентов и все правки.
    async with write_lock():
        node = await hs_call(client.get_node(node_id), not_found=NODE_GONE)
        if not node:
            raise HTTPException(status.HTTP_404_NOT_FOUND, NODE_GONE)
        previous = node.get("approvedRoutes") or []
        if body.base is not None:
            routes = sorted(routing.only_edited(routes, routing.approved_route_set(body.base), previous))
        if set(routes) - routing.approved_route_set(previous):
            # Новое одобрение на занятом id ждет принятия машины, снятие проходит.
            await noderefs.refuse_taken(session, [node], {node_id})
        meta = await settings_store.get_node_meta(session)
        gateway = node_id in exitvia.gateways(meta)
        # Маршрут, который агенту задали, а нода еще не раздала, одобрит коллектор
        # по анонсу и возьмет на учет. Одобренный здесь он остался бы ручным.
        requested = set(routes)
        agent_cfg = (await settings_store.get_agent_all(session)).get(node_id) or {}
        # Так же и маршрут направления: он снимется вместе с ним.
        derived = routing.routes_by_node(await settings_store.get_routing(session))
        waiting = routing.approved_route_set(
            [*(agent_cfg.get("routes") or []), *derived.get(node_id, [])]
        ) - set(previous)
        routes = [r for r in routes if r not in waiting]
        # Маршрут направления одобряется до анонса, а в окне видны только
        # анонсированные: его не снимали, а не видели. Оставляем как есть.
        unticked = (set(derived.get(node_id, [])) - requested) & set(previous)
        unseen = unticked - set(node.get("availableRoutes") or [])
        routes = sorted({*routes, *unseen})
        # Галочки модалки относятся к subnet-маршрутам. Exit-маршруты
        # агента управляются отдельно и сохраняются при правке галочек.
        if agent_cfg.get("exit"):
            routes = list(dict.fromkeys([*routes, *(r for r in previous if r in EXIT_ROUTES)]))
        proposed = {**node, "approvedRoutes": routes}
        # Одобренная подсеть доступна всем, кому ее открывают правила, и приходит
        # на все ноды с accept-routes, а нода без явного типа становится сервером.
        if not confirmed and (
            set(routes) - routing.approved_route_set(previous)
            or _kind_widens(node, meta, proposed, meta, await settings_store.get_routing(session))
        ):
            raise StepUpNeeded
        async with settings_store.tracked_update(session) as written:
            all_cfg = await settings_store.get_agent_all(session)
            cfg = all_cfg.get(node_id) or {}
            from_directions = unticked - unseen
            if from_directions:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"Маршруты {', '.join(sorted(from_directions))} заданы "
                    "в разделе «Маршрутизация» — снимите их там.",
                )
            await _require_server_for_routes(session, proposed, meta, gateway)
            await _refuse_node_rules_on_device(session, node_id, node, meta, meta, proposed)
            kind_changed = effective_kind(node, meta) != effective_kind(proposed, meta)
            if cfg:
                desired = {**cfg}
                for key in ("routes", "panel_approved"):
                    if key in cfg:
                        # Не было в прежних одобрениях - значит, галку с него не
                        # снимали: маршрут агенту задали, а нода его еще не раздала.
                        desired[key] = [
                            r for r in (cfg[key] or []) if r in routes or r not in previous
                        ]
                if desired != cfg:
                    all_cfg[node_id] = desired
                    await settings_store.set_agent_all(session, all_cfg)
        if set(routes) != set(previous):
            try:
                node = await hs_call(routing.set_approved_routes(client, node_id, routes))
                if kind_changed:
                    await hs_call(require_policy(session, client, settings))
            except BaseException:
                # Отказ, потерянный ответ или отмена: возвращаем конфиг агента и
                # прежние одобрения, политику сверяем с ними.
                with CancelScope(shield=True):
                    try:
                        await settings_store.revert_tracked(session, written)
                        current = await client.get_node(node_id)
                        if current and set(current.get("approvedRoutes") or []) != set(previous):
                            await routing.set_approved_routes(client, node_id, previous)
                        if kind_changed:
                            await apply_policy(session, client, settings)
                    except Exception:
                        log.exception("Не удалось восстановить одобрения маршрутов ноды %s", node_id)
                raise
    await audit.record(session, user.username, "node_routes", node_id, ", ".join(routes))
    hinfo = await hostinfo.read_all_async(get_settings().headscale_db_path)
    return await _mapped(session, node, meta, hinfo)


@router.post("/{node_id}/expire", response_model=NodeOut)
async def expire_node(
    node_id: NodeIdPath, request: Request, user: CurrentUser, session: SessionDep
) -> NodeOut:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    node = await hs_call(client.expire_node(node_id), not_found=NODE_GONE)
    await audit.record(session, user.username, "node_expire", node_id)
    meta = await settings_store.get_node_meta(session)
    hinfo = await hostinfo.read_all_async(get_settings().headscale_db_path)
    return await _mapped(session, node, meta, hinfo)


async def _note_empty_network(session, client) -> None:
    """Ушла последняя нода: пустой список теперь законный, и коллектор не должен
    принять его за потерю базы headscale (_had_nodes)."""
    try:
        empty = not await client.get_nodes()
    except HeadscaleError:
        # Нода уже удалена, а списка нет: судим по последнему снимку. Без этого
        # пустая сеть навсегда оставалась «потерянной базой headscale».
        last = await session.scalar(
            select(NodeMetricSample.total).order_by(NodeMetricSample.ts.desc()).limit(1)
        )
        empty = last == 1
    if empty:
        session.add(NodeMetricSample(total=0, online=0))
        await session.commit()


async def _release_dns_routes(session) -> None:
    from app.api.settings import release_dns_routes  # settings тянет нас

    await release_dns_routes(session)


async def _delete_if_present(client, node_id: str) -> None:
    try:
        await client.delete_node(node_id)
    except HeadscaleError as exc:
        # После сбоя локальной БД ноды уже может не быть в headscale.
        # Только настоящий HTTP 404 разрешает повторить локальную очистку.
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise


async def _is_gone(client, node_id: str) -> bool:
    """Ноды точно нет: только настоящий 404, пустой ответ и отказ не в счет."""
    try:
        await client.get_node(node_id)
    except HeadscaleError as exc:
        return exc.status_code == status.HTTP_404_NOT_FOUND
    return False


@router.delete("/{node_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_node(
    node_id: NodeIdPath, request: Request, user: CurrentUser, session: SessionDep
) -> None:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    async with write_lock():
        name = (await noderefs.status_names(session)).get(node_id, "")
        try:
            await hs_call(_delete_if_present(client, node_id))
        except HTTPException:
            # Ответ мог потеряться уже после удаления: ноды нет - доводим до конца.
            if not await _is_gone(client, node_id):
                raise
        async with settings_store.atomic_update(session):
            # Метаданные, агенты, ACL, маршрутизация и DNS очищаются вместе.
            for nid in await settings_store.drop_gateway(session, node_id):
                await settings_store.set_agent_use_exit(session, nid, "")
            await settings_store.clear_node_meta(session, node_id)
            await settings_store.forget_node_refs(session, node_id)
        await audit.record(session, user.username, "node_delete", node_id, f"{name} {client_ip(request)}".strip())
        await _note_empty_network(session, client)
        # Набор серверов мог измениться после удаления.
        await apply_policy(session, client, settings)
        # Последним: правка config.yaml перезапускает headscale.
        await _release_dns_routes(session)
