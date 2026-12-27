import asyncio
import hashlib
import ipaddress
import json
import socket

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import ValidationError

from app import accesscheck, audit, enrollkind, noderefs, policy_apply, ruleterm, settings_store
from app.api.auth import confirm_step_up
from app.config import get_settings
from app.deps import CurrentUser, SessionDep
from app.hs_client import HeadscaleError, get_client
from app.hs_util import hs_call, norm_ts, require_hs
from app.nodekind import effective_kind, node_tags
from app.schemas import (
    AccessCheckIn,
    AccessCheckOut,
    AclRule,
    AclRulesIn,
    AclRulesOut,
    PolicyIn,
    PolicyOut,
    ResolveHostIn,
    ResolveHostOut,
)

router = APIRouter(prefix="/policy", tags=["policy"])

# Дефолтный шаблон (HuJSON — JSON с комментариями) для инициализации политики.
DEFAULT_POLICY = """// Политика доступа NodeRoost (HuJSON — JSON с комментариями).
// Документация: https://tailscale.com/kb/1018/acls
{
  "acls": [
    // По умолчанию — разрешить всем узлам общаться со всеми.
    { "action": "accept", "src": ["*"], "dst": ["*:*"] }
  ]

  // Примеры (раскомментируйте и настройте):
  // "tagOwners": { "tag:server": ["autogroup:admin"] },
  // "groups":    { "group:dev": ["alice", "bob"] },
  // "hosts":     { "office": "192.168.99.0/24" }
}
"""


@router.get("", response_model=PolicyOut)
async def get_policy(_: CurrentUser) -> PolicyOut:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    try:
        data = await client.get_policy()
    except HeadscaleError as exc:
        # database-режим без заданной политики → отдаём дефолтный шаблон
        if "not found" in str(exc).lower():
            return PolicyOut(policy=DEFAULT_POLICY, updated_at=None, exists=False)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))
    return PolicyOut(
        policy=data.get("policy", "") or "",
        updated_at=norm_ts(data.get("updatedAt")),
        exists=True,
    )


@router.put("", response_model=PolicyOut)
async def put_policy(
    body: PolicyIn, request: Request, user: CurrentUser, session: SessionDep
) -> PolicyOut:
    """Политику панель собирает сама — писать её руками нельзя.

    Раньше запись принималась и отвечала 200, а через минуту коллектор сверял
    действующую политику с той, что следует из правил панели, видел расхождение
    и возвращал свою (это самоисцеление: оно же чинит политику, изменённую в
    обход панели). Правило, написанное руками, просто исчезало — без ошибки и
    без следа, и админ был уверен, что доступ выдан.
    """
    raise HTTPException(
        status.HTTP_409_CONFLICT,
        "Политику собирает сама панель из правил в разделе «Доступы» "
        "(API: /api/policy/rules) и возвращает её при любом расхождении. "
        "Ручная правка была бы отменена в течение минуты, поэтому не принимается.",
    )


# --- визуальный конструктор ACL (правила → HuJSON) ---


def _rules_revision(rules: list[dict]) -> str:
    encoded = json.dumps(rules, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def grants_more(new: list[dict], old: list[dict]) -> bool:
    """Открывает ли новый набор больше прежнего (ruleterm.widening).

    Правила панели только разрешают (accept), поэтому удаление правила,
    перестановка, заметка и более ранний срок доступа не расширяют.
    Подтверждение паролем спрашиваем, только когда появляется новый доступ или
    срок уходит дальше: снять лишнее должно быть можно быстро и без вопросов.
    """
    return bool(ruleterm.widening(new, _as_submitted(old)))


def new_rule_nodes(new: list[dict], old: list[dict]) -> set[str]:
    """id нод в правилах, которые открывают новый доступ. Правило, которое уже
    лежит в списке, сюда не попадает: правке остальных оно не мешает."""
    out: set[str] = set()
    for r in ruleterm.widening(new, _as_submitted(old)):
        for side in ("src", "dst"):
            sel = r.get(side) or {}
            if sel.get("kind") == "node" and sel.get("value"):
                out.add(str(sel["value"]))
    return out


def _shown(rules: list[dict]) -> list[AclRule]:
    """Правила для ответа: пустые срок и заметка - строкой, а не null."""
    return [
        AclRule(**{**dict.fromkeys(ruleterm.EXTRA_FIELDS, ""), **r}) for r in rules
    ]


def _refuse_past_terms(new: list[dict], old: list[dict]) -> None:
    """Новый срок в прошлом - опечатка в дате: правило исчезло бы сразу после
    ответа «сохранено». Уже истекшее правило, которое панель еще не сняла,
    правке остальных не мешает."""
    known = {(key, r.get("expires_at") or "") for r in old for key in ruleterm.grants(r)}
    for r in new:
        if ruleterm.is_expired(r) and any(
            (key, r["expires_at"]) not in known for key in ruleterm.grants(r)
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Срок доступа уже прошел - выберите дату в будущем"
            )


def _as_submitted(rules: list[dict]) -> list[dict]:
    """Сохраненные правила в том виде, в каком их отдала бы схема запроса.

    Новые правила проходят через AclRule (роль - в нижнем регистре и т.п.), а
    сохраненные раньше могли остаться как ввели («Web»). Без приведения такое
    правило считалось новым, и пароль спрашивали даже при удалении другого.
    Правило, которое схема уже не примет, пропускаем: совпасть с новым оно не может.
    """
    out: list[dict] = []
    for r in rules:
        try:
            out.append(AclRule.model_validate(r).model_dump(exclude_none=True))
        except ValidationError:
            continue
    return out


@router.get("/rules", response_model=AclRulesOut)
async def get_rules(_: CurrentUser, session: SessionDep) -> AclRulesOut:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    rules = await settings_store.get_acl_rules(session)
    nodes = await hs_call(client.get_nodes())
    return AclRulesOut(
        rules=_shown(rules),
        generated=await policy_apply.build_policy(
            session, client, settings, nodes, rules_override=rules
        ) or "",
        revision=_rules_revision(rules),
    )


def device_role_targets(rules: list[dict], nodes: list[dict], meta: dict) -> list[str]:
    """Роли-цели правил, которые висят на устройстве (как записаны в правиле).

    Сборщик политики выкидывает такую роль из целей (aclgen: тег устройства
    в назначении нарушил бы изоляцию), и правило молча перестает работать для
    ВСЕХ серверов с этой ролью. Общая проверка для сохранения правил и для правки
    ролей и типа ноды: попасть в это состояние можно с обеих сторон.
    """
    device_tags: set[str] = set()
    for n in nodes:
        if effective_kind(n, meta) != "server":
            device_tags.update(node_tags(n))
    out: list[str] = []
    for r in rules:
        dst = r.get("dst") or {}
        if dst.get("kind") != "tag":
            continue
        tag = str(dst.get("value") or "")
        full = (tag if tag.startswith("tag:") else f"tag:{tag}").lower()
        if full in device_tags and tag not in out:
            out.append(tag)
    return out


async def _refuse_inert_rules(rules: list[dict], nodes: list[dict], meta: dict) -> None:
    """Отказать в правиле, которое ничего не даст, — вместо тихого выбрасывания.

    Сборщик политики отбрасывает правила, ведущие к устройству, к роли, висящей
    на устройстве, и ноды на саму себя: первые два нарушили бы изоляцию личных
    машин, третье бессмысленно. Это правильно и остаётся последним рубежом. Но
    панель при этом отвечала 200 и хранила такое правило в списке: администратор
    видел выданный доступ, которого в сети нет.
    """
    by_id = {str(n.get("id", "")): n for n in nodes}

    def name_of(nid: str) -> str:
        n = by_id.get(nid) or {}
        return str(n.get("givenName") or n.get("name") or nid)

    for r in rules:
        src, dst = r.get("src") or {}, r.get("dst") or {}
        if dst.get("kind") == "node":
            nid = str(dst.get("value") or "")
            node = by_id.get(nid)
            if node is not None and effective_kind(node, meta) != "server":
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"«{name_of(nid)}» — устройство, а к устройствам доступ не "
                    "открывают: они видят серверы, но не видны никому. Сделайте его "
                    "сервером, если к нему нужно ходить.",
                )
            if src.get("kind") == "node" and str(src.get("value") or "") == nid:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"«{name_of(nid)}» и источник, и цель: сама с собой нода и так "
                    "разговаривает, такое правило ничего не меняет.",
                )
    on_device = device_role_targets(rules, nodes, meta)
    if on_device:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Роль «{on_device[0]}» висит и на устройстве, поэтому целью быть не "
            "может: иначе доступ открылся бы и к личной машине. Снимите "
            "роль с устройства или выберите другую.",
        )


def _rules_conflict() -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT,
        "Правила доступа изменились или версия не указана. "
        "Обновите страницу и повторите.",
    )


async def _restore_rules(session, written: list[dict], previous: list[dict]) -> None:
    """Вернуть прежние правила, если записанные с тех пор никто не поменял."""
    async with settings_store.write_lock():
        current = await settings_store.get_acl_rules(session)
        if _rules_revision(current) == _rules_revision(written):
            await settings_store.set_acl_rules(session, previous)


@router.put("/rules", response_model=AclRulesOut)
async def put_rules(
    body: AclRulesIn, request: Request, user: CurrentUser, session: SessionDep
) -> AclRulesOut:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    submitted = [r.model_dump() for r in body.rules]
    # Новое правило - это расширенный доступ в сети: одного токена сессии для
    # него мало (без пароля 400 «stepup_required»). Пароль проверяем до
    # блокировки записи, чтобы bcrypt не держал правки.
    # Устаревшую правку отклоняем сразу, не спрашивая пароль впустую.
    current = await settings_store.get_acl_rules(session)
    if body.revision != _rules_revision(current):
        raise _rules_conflict()
    # Версия набора под замком проверяется еще раз, поэтому prev там - тот же
    # набор, что current здесь.
    rules_dicts = ruleterm.carry(submitted, current, ruleterm.now_utc())
    _refuse_past_terms(rules_dicts, current)
    # Новое правило на id, занятом другой машиной, ждет принятия машины
    # (noderefs): отказ - до пароля, и еще раз под замком по свежему списку.
    touched = new_rule_nodes(rules_dicts, current)
    if touched:
        await noderefs.refuse_taken(session, lambda: hs_call(client.get_nodes()), touched)
    if grants_more(rules_dicts, current):
        await confirm_step_up(session, request, user, body.password, body.otp)
    async with policy_apply.write_lock():
        # Правила меняются только под замком политики. Та же версия под ним
        # значит тот же набор, с которым сравнивали выше: решение о
        # подтверждении не устарело.
        prev = await settings_store.get_acl_rules(session)
        if body.revision != _rules_revision(prev):
            raise _rules_conflict()
        # Запросы к headscale - без замка настроек и открытой транзакции:
        # медленный headscale иначе останавливал опросы агентов и все правки.
        await hs_call(enrollkind.apply_now(session, client, settings))
        nodes = await hs_call(client.get_nodes())
        added = new_rule_nodes(rules_dicts, prev)
        await noderefs.refuse_taken(session, nodes, added)
        gone = sorted(added - {str(n.get("id", "")) for n in nodes})
        if gone:
            # Правило на удаленную ноду ничего не дает, а ответ был «сохранено».
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, f"Ноды {gone[0]} больше нет — обновите список"
            )
        meta = await settings_store.get_node_meta(session)
        # Только новое: правило, которое перестало работать раньше, не должно
        # мешать правке остальных, в том числе снятию чужого доступа.
        await _refuse_inert_rules(
            ruleterm.widening(rules_dicts, _as_submitted(prev)), nodes, meta
        )
        async with settings_store.atomic_update(session):
            if body.revision != _rules_revision(await settings_store.get_acl_rules(session)):
                raise _rules_conflict()
            await settings_store.set_acl_rules(session, rules_dicts)
        try:
            err = await policy_apply.push_policy(session, client, settings)
            if err:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, err)
        except BaseException:
            # Отказ, потерянный ответ или отмена запроса: возвращаем прежние
            # правила и сверяем с ними политику (headscale мог успеть принять
            # новую, а ответ - потеряться). Откат защищен от отмены.
            with CancelScope(shield=True):
                await _restore_rules(session, rules_dicts, prev)
                await policy_apply.apply_policy(session, client, settings)
            raise
        generated = (
            await policy_apply.build_policy(
                session, client, settings, nodes, rules_override=rules_dicts
            ) or ""
        )
    names = {
        str(n.get("id", "")): str(n.get("givenName") or n.get("name") or "") for n in nodes
    }
    changed = ruleterm.changes(rules_dicts, prev, names)
    await audit.record(
        session, user.username, "acl_rules_set", "",
        f"правил: {len(rules_dicts)}" + (f": {changed}" if changed else ""),
    )
    return AclRulesOut(
        rules=_shown(rules_dicts), generated=generated, revision=_rules_revision(rules_dicts)
    )


@router.post("/check", response_model=AccessCheckOut)
async def check_access(
    body: AccessCheckIn, _: CurrentUser, session: SessionDep
) -> AccessCheckOut:
    """Дойдет ли нода до цели и по какому правилу. Ничего не меняет."""
    settings = get_settings()
    require_hs(settings)
    found = await hs_call(
        accesscheck.check(
            session, get_client(settings), settings,
            body.src, body.dst_node, body.dst_ip, body.port,
        )
    )
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Нода не найдена")
    return AccessCheckOut(**found)


@router.post("/resolve-host", response_model=ResolveHostOut)
async def resolve_host(body: ResolveHostIn, _: CurrentUser) -> ResolveHostOut:
    """Резолвит домен «сайта» в IP, чтобы запинить его в правило (ACL умеет только
    IP, не URL). Если ввели уже IP/подсеть — возвращаем как есть. IP — снимок: у
    сайта они могут смениться, тогда правило надо обновить.

    ТОЛЬКО IPv4: тайлнет v4-only, AAAA-адрес в правиле — мёртвый груз, который
    вдобавок выглядит так, будто IPv6 в сети всё-таки есть."""
    host = body.host.strip()
    try:
        net = ipaddress.ip_network(host, strict=False)
        if net.version != 4:
            return ResolveHostOut(host=host, ips=[], note="IPv6 не используется")
        return ResolveHostOut(host=host, ips=[host])
    except ValueError:
        pass
    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, host, None, socket.AF_INET), 5
        )
        ips = sorted({i[4][0] for i in infos})
        return ResolveHostOut(host=host, ips=ips, note="" if ips else "нет адресов")
    except TimeoutError:
        return ResolveHostOut(host=host, ips=[], note="резолвер не ответил за 5 с")
    except Exception as e:  # noqa: BLE001 — резолв не должен ронять запрос
        return ResolveHostOut(host=host, ips=[], note=str(e)[:100])
