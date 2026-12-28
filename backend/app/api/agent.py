"""API агента ноды: панель задаёт желаемое состояние (маршруты, exit), нода
забирает его по токену и применяет сама.

Публичные роуты (без сессии) отдают только то, что нода и так о себе знает —
свои маршруты. Токен 128-битный, неизвестный → 404.
"""

import hashlib
import ipaddress
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from app import (
    agent, audit, ca, certs, noderefs, policy_apply, ratelimit, routing, sessions, settings_store,
)
from app.api.auth import StepUpNeeded, confirm_step_up, with_step_up
from app.config import get_settings
from app.deps import CurrentUser, NodeIdPath, PublicRateLimit, SessionDep, from_curl, told_in_shell
from app.hs_client import HeadscaleError, get_client
from app.hs_util import require_hs
from app.schemas import AgentIn, AgentOut, OutdatedAgentsOut, StepUpFields

router = APIRouter(prefix="/agent", tags=["agent"])
# публичные роуты — под лимитом на источник (см. deps.public_rate_limit)
public_router = APIRouter(tags=["agent-public"], dependencies=[PublicRateLimit])

# агент ходит раз в минуту; 5 минут тишины — считаем, что его нет
_ALIVE_S = 300


def _state_url(token: str) -> str:
    base = (get_settings().headscale_server_url or "").rstrip("/")
    return f"{base}/agent/{token}" if token else ""


# Агент с релиза 9 шлет токен этим заголовком, а в пути оставляет заглушку.
# Путь попадает в access-лог любого прокси по дороге, а агент ходит раз в
# минуту - так токены всех нод гарантированно оказывались в логах открытым текстом.
AGENT_TOKEN_HEADER = "X-NodeRoost-Agent"


async def _agent_token(request: Request, token: str) -> str:
    """Токен из заголовка, а если его нет - из пути.

    Путь оставлен рабочим надолго: агенты обновляются по кнопке руками, по одному,
    и сломать старый способ значило бы погасить все ноды сразу после выкатки панели.
    """
    hdr = request.headers.get(AGENT_TOKEN_HEADER, "").strip()
    return hdr or token


AgentToken = Annotated[str, Depends(_agent_token)]


def _charge_token(request: Request | None, token: str) -> None:
    """Обращение с ДЕЙСТВУЮЩИМ токеном считаем по токену, а не по адресу.

    Лимит публичных ручек (deps.public_rate_limit) считает по адресу: так
    перебор и поток с неизвестными токенами упирается в него, не доходя до БД.
    Но агенты всех нод за одним NAT/CGNAT приходят с одного адреса, и
    полсотни нод уже упирались в 429. Поэтому, когда токен проверен, обращение
    снимаем со счетчика адреса и записываем на счетчик токена с тем же
    лимитом. Исчерпал токен свой лимит - отказ, и обращение остается на
    счетчике адреса: поток с одним утекшим токеном упрется и в лимит адреса.
    """
    hit = getattr(request.state, "public_hit", None) if request is not None else None
    if hit is None:
        return  # уже перенесено (повторная проверка) или вызов не из публичной ручки
    request.state.public_hit = None
    key = "agent:" + hashlib.sha256(token.encode()).hexdigest()[:32]
    if ratelimit.too_many(key):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Слишком много запросов")
    ratelimit.refund(*hit)


async def _known(request: Request | None, session, token: str) -> tuple[str, dict]:
    """Нода по токену (или 404) с переносом обращения на счетчик токена."""
    found = await settings_store.get_agent_by_token(session, token)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown token")
    _charge_token(request, token)
    if not settings_store.lock_held():
        # Дальше запрос ждет headscale и замок настроек. С занятым соединением
        # ждать нельзя: держателю замка тоже нужно соединение, и при полусотне
        # одновременных опросов все стояли до таймаута пула.
        await session.rollback()
    return found


async def _wanted_routes(session, node_id: str, cfg: dict) -> list[str]:
    """Что нода реально должна анонсировать: маршруты, заданные на ней руками,
    ПЛЮС выведенные из направлений («кто → куда через неё»).

    Объединяем при отдаче, а не при записи: так направление и ручной маршрут не
    затирают друг друга, и удаление направления не может унести чужой маршрут.
    """
    derived = routing.routes_by_node(await settings_store.get_routing(session))
    wanted = set(cfg.get("routes") or []) | set(derived.get(str(node_id), []))
    # Ручные маршруты проверяются на входе (AgentIn), но запись могла быть
    # сохранена до появления проверок, прийти из архива или в обход API.
    # Маршрут на адрес меша - перехват трафика к соседней ноде, а строка не
    # в формате сети разорвала бы построчный формат, который читает агент.
    return sorted(r for r in wanted if _sendable_route(r))


def _sendable_route(route: object) -> bool:
    if not isinstance(route, str) or not route or any(c.isspace() or c == "," for c in route):
        return False
    try:
        ipaddress.ip_network(route, strict=False)
    except ValueError:
        return False
    return not routing.unsafe_route(route)


def _alive(cfg: dict) -> bool:
    try:
        polled = datetime.fromisoformat(cfg.get("last_poll") or "")
        return datetime.now(timezone.utc) - polled < timedelta(seconds=_ALIVE_S)
    except (ValueError, TypeError):
        return False


def cuts_sessions(cfg: dict) -> bool:
    """Оборвет ли агент ноды соединения, на которые больше нет правил (sessions)."""
    return (
        _alive(cfg)
        and int(cfg.get("release") or 0) >= agent.SESSIONS_RELEASE
        and bool(cfg.get("cuts"))
    )


def _out(cfg: dict, wanted_hash: str = "", *, secret: bool = False) -> AgentOut:
    """Состояние агента для интерфейса. Токен и команды с ним - только при
    secret=True: по токену нода получает свои маршруты и сертификаты, поэтому его
    выдают лишь ручки с подтверждением паролем (setup, reissue)."""
    token = cfg.get("token", "") if secret else ""
    url = _state_url(token)
    raw = cfg.get("last_poll")
    alive = _alive(cfg)
    # «Агент есть» = он ПРИМЕНИЛ состояние, а не просто сходил за ним. Запрос по
    # токену может сделать кто угодно - хоть curl из диагностики, - и раньше
    # панель принимала это за работающего агента: показывала его на ноде, где его
    # не было вовсе, пока рядом стояли пустые «релиз» и «применил».
    applied_ever = bool(cfg.get("last_applied"))
    installed = alive and applied_ever
    return AgentOut(
        routes=cfg.get("routes", []),
        exit_node=bool(cfg.get("exit", False)),
        token=token,
        installed=installed,
        last_poll=raw,
        last_applied=cfg.get("last_applied"),
        applied_hash=str(cfg.get("applied_hash") or ""),
        # применённое совпадает с тем, что панель просит СЕЙЧАС. Если нода
        # опрашивает, но не применяет (или отстала) — здесь будет False
        applied_current=bool(
            wanted_hash and str(cfg.get("applied_hash") or "") == wanted_hash
        ),
        # По токену ходят, но состояние не применяется. Либо агент очень старый
        # (до отчётов о применении), либо на ноде его нет, а токен утёк, - и то и
        # другое лечится переустановкой, поэтому молчать об этом нельзя.
        polling_only=alive and not applied_ever,
        setup_oneline=f"curl -fsSL {url}/setup | sudo sh" if url else "",
        remove_oneline=f"curl -fsSL {url}/remove | sudo sh" if url else "",
        # Агент, поставленный до появления новой возможности, о ней не знает и
        # молча её игнорирует. Пока панель этого не показывала, выглядело это как
        # «включил — ничего не произошло». Свежие агенты обновляются сами.
        script_current=(not installed) or cfg.get("script") == agent.SCRIPT_VERSION,
        token_at=cfg.get("token_at") or None,
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _require_node(node_id: str) -> dict:
    """Токен выдаём только существующей ноде.

    Раньше запрос на любую строку в пути заводил запись с новым токеном, и
    цикл по случайным идентификаторам раздувал блок настроек, который потом
    переписывается целиком на каждый опрос агента.
    """
    settings = get_settings()
    require_hs(settings)
    try:
        node = await get_client(settings).get_node(node_id)
    except HeadscaleError as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
        node = None
    if not node:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Нода не найдена")
    return node


@asynccontextmanager
async def _agent_entry_lock(session, node_id: str, *, check: bool = False):
    """Замок на правку записи агента ноды, с проверкой ноды в headscale до него.

    Запрос к headscale под замком настроек держал все правки панели и опросы
    агентов, пока headscale отвечает или висит до таймаута. Поэтому проверка
    идет под замком политики, а замок настроек берется уже после нее. Под
    замком политики же нода и удаляется (вместе с ее записью агента), так что
    проверенная нода не исчезнет до записи. Порядок замков - политика, затем
    настройки - как и везде.

    check=False - проверять ноду, только если записи агента у нее еще нет;
    тогда при уже заведенной записи замок политики не нужен.
    """
    if not check:
        async with settings_store.write_lock():
            if node_id in await settings_store.get_agent_all(session):
                yield
                return
    async with policy_apply.write_lock():
        if check or node_id not in await settings_store.get_agent_all(session):
            node = await _require_node(node_id)
            # Маршруты, заданные сразу после переподключения, перенос прежних
            # настроек заменил бы старыми: переносим их до правки.
            await settings_store.claim_pending_meta(session, [node])
        async with settings_store.write_lock():
            yield


async def _refuse_taken(session, node_id: str) -> None:
    """409, если id ноды занят другой машиной (noderefs): запись агента за ним -
    прежней машины, и токен, маршруты или заказ обновления ей и достались бы.
    Недоступный headscale проверку пропускает: запись без ноды отсечет
    _require_node."""
    settings = get_settings()
    if not settings.headscale_api_key:
        return

    async def nodes() -> list[dict]:
        try:
            node = await get_client(settings).get_node(node_id)
        except HeadscaleError:
            return []
        return [node] if node else []

    await noderefs.refuse_taken(session, nodes, {node_id})


async def _node_gone(node_id: str) -> bool:
    """Headscale подтвердил, что такой ноды больше нет.

    Ноду выгоняют и мимо панели (`headscale nodes delete`), и тогда ее ссылки в
    панели не чистятся: агент продолжал получать состояние с 200 и бессрочно
    продлевать сертификаты на внутренние имена. Недоступный headscale - не повод
    гасить агентов, поэтому «нет» здесь только по прямому ответу.
    """
    settings = get_settings()
    if not settings.headscale_api_key:
        return False
    try:
        node = await get_client(settings).get_node(node_id)
    except HeadscaleError as exc:
        return exc.status_code == status.HTTP_404_NOT_FOUND
    except Exception:  # noqa: BLE001 - сеть, таймаут: отвечаем как раньше
        return False
    return not node


def _outdated(all_cfg: dict) -> list[str]:
    """Ноды, где стоит агент от прошлого релиза.

    Пустой `script` - это нода, с которой агент ни разу не отчитывался: там его
    либо нет, либо он не доехал, и обновлять нечего.
    """
    return sorted(
        node_id
        for node_id, cfg in all_cfg.items()
        if cfg.get("token")
        and cfg.get("script")
        and cfg.get("script") != agent.SCRIPT_VERSION
    )


# Объявлено ДО "/{node_id}": иначе этот путь уедет туда как имя ноды.
@router.get("/outdated", response_model=OutdatedAgentsOut)
async def outdated_agents(_: CurrentUser, session: SessionDep) -> OutdatedAgentsOut:
    nodes = _outdated(await settings_store.get_agent_all(session))
    return OutdatedAgentsOut(
        count=len(nodes), nodes=nodes, signed=agent.signed_and_current()
    )


@router.post("/update-outdated", response_model=OutdatedAgentsOut)
async def update_outdated_agents(
    user: CurrentUser, session: SessionDep
) -> OutdatedAgentsOut:
    """Заказать обновление всем нодам, где агент от прошлого релиза.

    Обходить карточки по одной при десятке нод - занятие на полчаса, и ровно
    поэтому часть нод так и остаётся на старом скрипте. Заказ всё тот же: нода
    сама проверит подпись и номер релиза, так что кнопка не даёт панели права
    выполнить на ноде произвольный код.
    """
    if not agent.signed_and_current():
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Скрипт агента не подписан этой версией панели: ноды отвергнут "
            "обновление. Подпишите релиз (agent-signing/release.py) и выкатите панель.",
        )
    async with settings_store.write_lock():
        all_cfg = await settings_store.get_agent_all(session)
        nodes = _outdated(all_cfg)
        for node_id in nodes:
            all_cfg[node_id]["update"] = agent.release()
        if nodes:
            await settings_store.set_agent_all(session, all_cfg)
    if nodes:
        await audit.record(
            session, user.username, "agent_update_all", ",".join(nodes),
            f"релиз {agent.release()}, нод: {len(nodes)}",
        )
    return OutdatedAgentsOut(count=len(nodes), nodes=nodes)


@router.get("/{node_id}", response_model=AgentOut)
async def get_agent(node_id: NodeIdPath, _: CurrentUser, session: SessionDep) -> AgentOut:
    """Что с агентом на ноде. Токена и команды установки здесь нет, и заводить
    запись чтение не заводит: их выдает POST /{node_id}/setup."""
    await _refuse_taken(session, node_id)
    cfg = (await settings_store.get_agent_all(session)).get(node_id)
    if cfg is None:
        await _require_node(node_id)
        cfg = {}
    return _out(cfg, await _wanted_hash(session, node_id, cfg))


@router.post("/{node_id}/setup", response_model=AgentOut)
async def agent_setup(
    node_id: NodeIdPath, request: Request, user: CurrentUser, session: SessionDep,
    body: StepUpFields | None = None,
) -> AgentOut:
    """Команды установки и удаления агента вместе с его токеном.

    Токен действует бессрочно, и с ним любой получает маршруты ноды и заказывает
    сертификаты на ее внутренние имена, поэтому одной сессии мало: нужен пароль.
    """
    await _refuse_taken(session, node_id)
    creds = body or StepUpFields()
    await confirm_step_up(session, request, user, creds.password, creds.otp)
    async with _agent_entry_lock(session, node_id):
        all_cfg = await settings_store.get_agent_all(session)
        cfg = all_cfg.get(node_id, {})
        if not cfg.get("token"):  # токен выдаём один раз и держим стабильным
            cfg["token"] = secrets.token_urlsafe(16)
            cfg["token_at"] = _now_iso()
            all_cfg[node_id] = cfg
            await settings_store.set_agent_all(session, all_cfg)
    await audit.record(
        session, user.username, "agent_setup_show", node_id, "показана команда установки с токеном"
    )
    return _out(cfg, await _wanted_hash(session, node_id, cfg), secret=True)


@router.put("/{node_id}", response_model=AgentOut)
async def put_agent(
    node_id: NodeIdPath, body: AgentIn, request: Request, user: CurrentUser, session: SessionDep
) -> AgentOut:
    await _refuse_taken(session, node_id)
    return await with_step_up(
        session, request, user, body,
        lambda confirmed: _put_agent(node_id, body, user, session, confirmed),
    )


async def _put_agent(
    node_id: str, body: AgentIn, user: CurrentUser, session: SessionDep, confirmed: bool
) -> AgentOut:
    async with _agent_entry_lock(session, node_id, check=True):
        meta = (await settings_store.get_node_meta(session)).get(node_id) or {}
        all_cfg = await settings_store.get_agent_all(session)
        cfg = all_cfg.get(node_id, {})
        had = {routing._as_cidr(routing.canonical_ip(r) or r) for r in cfg.get("routes") or []}
        # Правка поверх нынешнего списка: окно, открытое раньше, не возвращает то,
        # что убрали в другом.
        want = list(dict.fromkeys(r.strip() for r in body.routes if r.strip()))
        if body.base is not None:
            seen = {routing._as_cidr(routing.canonical_ip(r) or r) for r in body.base}
            want = routing.only_edited(want, seen, sorted(had))
        want_exit = body.exit_node
        if body.exit_base is not None and body.exit_base == want_exit:
            want_exit = bool(cfg.get("exit"))
        if meta.get("exit_gateway") and not want_exit:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Сначала снимите «Шлюз выхода в интернет» в карточке ноды.",
            )
        # Узел, помеченный устройством, не раздает ни подсети, ни выход: иначе
        # коллектор одобрял ему маршруты, и устройство становилось роутером или
        # exit-нодой для других узлов в обход изоляции и правила «шлюз - сервер».
        if meta.get("kind") == "device" and (
            want or want_exit
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Маршруты и выход в интернет раздает только сервер. "
                "Задайте ноде тип «Сервер» или «Авто».",
            )
        # tailscale не дает раздавать выход и пользоваться чужим одновременно:
        # агент падал бы на каждом цикле, не применяя и маршруты.
        if want_exit and meta.get("force_exit"):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Нода выходит в интернет через шлюз и сама выход раздавать не может. "
                "Сначала снимите принудительный выход в карточке ноды.",
            )
        # Маршрут и exit из этого конфига коллектор одобряет сам: подсеть за нодой
        # становится доступна всем, кому ее открывают правила, а выход - всем с
        # доступом «в интернет». Новое требует подтверждения, снятие - нет.
        if (set(want) - had or (want_exit and not cfg.get("exit"))) and not confirmed:
            raise StepUpNeeded
        if not cfg.get("token"):
            cfg["token"] = secrets.token_urlsafe(16)
            cfg["token_at"] = _now_iso()
        # Один и тот же маршрут дважды (после канонизации) - лишний чип в окне и
        # лишняя строка в журнале.
        cfg["routes"] = want
        cfg["exit"] = want_exit
        all_cfg[node_id] = cfg
        await settings_store.set_agent_all(session, all_cfg)
    # Это меняет то, ЧТО НОДА ОБЪЯВЛЯЕТ ВСЕЙ СЕТИ: подсеть за ней и выход в
    # интернет через неё. Такое обязано попадать в журнал наравне с правилами
    # доступа — раньше единственное изменение, которое не оставляло следа.
    await audit.record(
        session,
        user.username,
        "agent_set",
        node_id,
        f"маршруты: {', '.join(cfg['routes']) or 'нет'}; exit: {'да' if cfg['exit'] else 'нет'}",
    )
    return _out(cfg, await _wanted_hash(session, node_id, cfg))


@router.post("/{node_id}/reissue", response_model=AgentOut)
async def reissue_agent_token(
    node_id: NodeIdPath, request: Request, user: CurrentUser, session: SessionDep,
    body: StepUpFields | None = None,
) -> AgentOut:
    """Выдать ноде НОВЫЙ токен агента, старый перестает работать сразу.

    Раньше токен выдавался один раз и навсегда: сменить его было нечем, даже
    если он утек (логи прокси, снятый диск, чужой root на ноде), а им заказывается
    сертификат на внутренние имена этой ноды. Срока жизни у токена нет намеренно:
    истёкший сам по себе погасил бы агента на рабочей ноде без всякого повода.

    После перевыпуска агента на ноде надо поставить заново - команда в ответе,
    поэтому и подтверждение то же, что у показа команды.
    """
    await _refuse_taken(session, node_id)
    creds = body or StepUpFields()
    await confirm_step_up(session, request, user, creds.password, creds.otp)
    async with _agent_entry_lock(session, node_id):
        all_cfg = await settings_store.get_agent_all(session)
        cfg = all_cfg.get(node_id, {})
        cfg["token"] = secrets.token_urlsafe(16)
        cfg["token_at"] = _now_iso()
        # Старый агент больше не придет, и считать его установленным нельзя.
        for k in ("last_poll", "last_applied", "applied", "script"):
            cfg.pop(k, None)
        all_cfg[node_id] = cfg
        await settings_store.set_agent_all(session, all_cfg)
    await audit.record(
        session, user.username, "agent_token_reissue", node_id, "выдан новый токен агента"
    )
    return _out(cfg, await _wanted_hash(session, node_id, cfg), secret=True)


@router.post("/{node_id}/update", response_model=AgentOut)
async def request_agent_update(
    node_id: NodeIdPath, user: CurrentUser, session: SessionDep
) -> AgentOut:
    """Заказать ноде обновление агента до текущего подписанного релиза.

    Обновление начинает человек, а не релиз панели: выкатка нового скрипта сама
    по себе ничего на чужих машинах не запускает. Нода при этом проверит подпись
    и всё равно откажется ставить неподписанное — так что кнопка не даёт панели
    власти выполнить на ноде произвольный код.
    """
    await _refuse_taken(session, node_id)
    if not agent.signed_and_current():
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Скрипт агента не подписан этой версией панели: нода отвергнет "
            "обновление. Подпишите релиз (agent-signing/release.py) и выкатите панель.",
        )
    async with settings_store.write_lock():
        all_cfg = await settings_store.get_agent_all(session)
        cfg = all_cfg.get(node_id, {})
        if not cfg.get("token"):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "у этой ноды нет агента")
        cfg["update"] = agent.release()
        all_cfg[node_id] = cfg
        await settings_store.set_agent_all(session, all_cfg)
    await audit.record(
        session, user.username, "agent_update", node_id, f"релиз {agent.release()}"
    )
    return _out(cfg, await _wanted_hash(session, node_id, cfg))


async def _wanted_hash(session, node_id: str, cfg: dict) -> str:
    """sha256 состояния, которое панель отдаёт ноде СЕЙЧАС, — ровно того текста,
    что агент кладёт в файл и хеширует у себя."""
    return hashlib.sha256((await _state_body(session, node_id, cfg)).encode()).hexdigest()


async def _state_body(session, node_id: str, cfg: dict) -> str:
    want_exit = bool(cfg.get("exit", False))
    return agent.state_body(
        await _wanted_routes(session, node_id, cfg),
        want_exit,
        # Записи, сохраненные до проверки в API: раздающая выход нода чужим не
        # пользуется, иначе ее агент не применяет ничего.
        "" if want_exit else str(cfg.get("use_exit") or ""),
        "true",
    )


@public_router.get("/agent/{token}/setup")
async def agent_setup(token: AgentToken, request: Request, session: SessionDep) -> Response:
    try:
        node_id, _ = await _known(request, session, token)
    except HTTPException as exc:
        told = exc.status_code == status.HTTP_404_NOT_FOUND and told_in_shell(
            request,
            "NodeRoost: эта команда больше не действует: ее перевыпустили или ноду удалили из панели.",
            "  Агент не установлен. Возьмите новую команду в карточке этой машины.",
        )
        if not told:
            raise
        return told
    try:
        node = await get_client(get_settings()).get_node(node_id) or {}
    except HeadscaleError:
        node = {}  # не ответил - ставим без сверки адреса, как раньше
    return Response(
        content=agent.build_setup(
            _state_url(token), str(node.get("givenName") or ""), node.get("ipAddresses") or []
        ),
        media_type="text/plain",
    )


@public_router.get("/agent/{token}/manifest")
async def agent_manifest(token: AgentToken, request: Request, session: SessionDep) -> Response:
    """Подписанный манифест релиза: что именно нода имеет право поставить."""
    await _known(request, session, token)
    raw = agent._dist("manifest.json")
    if not raw:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "релиз агента не подписан")
    return Response(content=raw, media_type="application/json")


@public_router.get("/agent/{token}/manifest.sig")
async def agent_manifest_sig(token: AgentToken, request: Request, session: SessionDep) -> Response:
    """Подпись манифеста офлайн-ключом. Панель её только раздаёт: приватного
    ключа у неё нет, поэтому подделать содержимое обновления она не может."""
    await _known(request, session, token)
    sig = agent.manifest_signature()
    if not sig:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "подписи нет")
    return Response(content=sig, media_type="application/octet-stream")


@public_router.get("/agent/{token}/setup.tmpl")
async def agent_setup_template(token: AgentToken, request: Request, session: SessionDep) -> Response:
    """Скрипт агента БЕЗ подстановок — ровно те байты, что покрыты подписью.

    Свои значения (адрес состояния, ключ подписи) нода подставляет сама: возьми
    она их отсюда, подпись защищала бы не то, что важно.
    """
    await _known(request, session, token)
    return Response(content=agent.TEMPLATE, media_type="text/plain")


@public_router.get("/agent/{token}/remove")
async def agent_remove(token: AgentToken, request: Request, session: SessionDep) -> Response:
    try:
        await _known(request, session, token)
    except HTTPException as exc:
        # Ноду удалили из панели, а агент на машине остался: снять его надо как раз
        # теперь. Скрипт один для всех, секретов в нем нет.
        if exc.status_code != status.HTTP_404_NOT_FOUND or not from_curl(request):
            raise
        return Response(content=agent.build_remove(), media_type="text/plain")
    return Response(content=agent.build_remove(_state_url(token)), media_type="text/plain")


@public_router.post("/agent/{token}/removed")
async def agent_removed(token: AgentToken, request: Request, session: SessionDep) -> Response:
    """Команда снятия отработала на ноде: агента больше нет, ждать его незачем."""
    node_id, _ = await _known(request, session, token)
    await settings_store.mark_agent_removed(session, node_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@public_router.post("/agent/{token}/applied")
async def agent_applied(
    token: AgentToken, h: str, request: Request, session: SessionDep, s: str = "", r: int = 0,
    k: int = 0,
) -> Response:
    """Агент подтверждает, что ПРИМЕНИЛ состояние (h — sha256 применённого файла).

    Отдельно от запроса состояния: сам по себе запрос ничего не доказывает — ноде
    достаточно дёргать свой URL, чтобы панель считала агента живым, ничего при этом
    не применяя. Сверяя хеш с текущим заданием, панель видит и «агент есть, но
    отстал». Токен тот же, что и у состояния: больше прав это не даёт — подделать
    можно лишь отчёт о СВОЁМ применении, а расхождение хеша всё равно вылезет.
    """
    found = await _known(request, session, token)
    node_id, _ = found
    await settings_store.mark_agent_applied(
        # Номер релиза нода сообщает о себе сама, поэтому сверху ограничиваем
        # тем, что вообще выпущено: иначе отчёт с заведомо большим числом снимал
        # заказ на обновление, и кнопка «обновить агента» переставала работать
        # незаметно для глаза.
        session, token, (h or "")[:64], (s or "")[:16], max(0, min(r, agent.release())), k == 1
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@public_router.get("/agent/{token}")
async def agent_state(token: AgentToken, request: Request, session: SessionDep) -> Response:
    """Желаемое состояние для ноды. Сам факт запроса = агент жив."""
    found = await _known(request, session, token)
    node_id, cfg = found
    if await _node_gone(node_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown token")
    await settings_store.touch_agent_poll(session, token)
    body = await _state_body(session, node_id, cfg)
    settings = get_settings()
    # Заказ обновления живёт в настройках ноды: его ставит администратор кнопкой,
    # и он висит, пока агент не отчитается уже новой версией скрипта.
    # Заказали при прошлом релизе, а нода была выключена: прежнего релиза панель уже
    # не отдаст, и нода отказывалась бы раз в час. Ставим текущий.
    want = int(cfg.get("update") or 0)
    if 0 < want < agent.release() and agent.signed_and_current():
        want = agent.release()
    # Корень своей CA: нода должна ему доверять, чтобы имена внутри сети
    # открывались без ругани. Отпечаток отдаём только когда автоустановка
    # включена — выключенная галочка обязана снимать доверие, а не замораживать.
    root = await ca.root_cert(session) if await ca.auto_install(session) else ""
    body += agent.extra_lines(
        await certs.wanted_for_node(session, settings, node_id),
        want if want > 0 else 0,
        ca.fingerprint(root),
    )
    return Response(content=body, media_type="text/plain")


@public_router.get("/agent/{token}/ca")
async def agent_ca(token: AgentToken, request: Request, session: SessionDep) -> Response:
    """Корневой сертификат панели — нода ставит его себе в доверенные.

    Секрета тут нет (приватный ключ остаётся в панели), но ручка всё равно за
    токеном: посторонним незачем знать, какие внутренние зоны существуют.
    """
    await _known(request, session, token)
    pem = await ca.root_cert(session)
    if not pem:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "своя CA не создана")
    return Response(content=pem, media_type="application/x-pem-file")


async def _read_body(request: Request, limit: int, refusal: str) -> bytes:
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            raise HTTPException(413, refusal)
    return raw


@public_router.post("/agent/{token}/sessions")
async def agent_sessions(token: AgentToken, request: Request, session: SessionDep) -> Response:
    """Кто сейчас подключен к ноде; в ответ - номера строк, которые пора оборвать.

    Список нигде не хранится: в журнал попадает только то, что обрываем. Ответ -
    номера из присланного списка, поэтому захваченная панель может оборвать
    соединения этой ноды, но не передать ей свои данные в команду.
    """
    node_id, _ = await _known(request, session, token)
    # Агент спрашивает раз в минуту, а каждый запрос идет в headscale и может
    # писать в журнал: общего лимита публичных ручек тут много.
    if ratelimit.too_many(f"sessions:{node_id}", limit=sessions.MAX_PER_MINUTE):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Слишком много запросов")
    settings = get_settings()
    if not settings.headscale_api_key:
        return Response(content="", media_type="text/plain")
    raw = await _read_body(request, 256 * 1024, "слишком длинный список соединений")
    numbers = await sessions.to_cut(
        session, get_client(settings), settings, node_id, raw.decode("utf-8", "replace")
    )
    return Response(content="".join(f"{n}\n" for n in numbers), media_type="text/plain")


async def _node_may_ask(
    session, token: str, name: str, *, check_gone: bool = True, request: Request | None = None
) -> str:
    """Нода вправе просить сертификат только на имя, которое панель ей и назначила.

    Без этой проверки владелец любой ноды выпускал бы сертификаты на чужие имена
    сети — токен агента давал бы куда больше, чем свои маршруты.

    check_gone=False - без запроса в headscale: для повторной проверки под
    замком настроек, когда существование ноды уже проверено до него.
    """
    found = await _known(request, session, token)
    node_id, _ = found
    if check_gone and await _node_gone(node_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown token")
    records = await settings_store.get_dns_records(session)
    if not any(
        r.get("cert") and r.get("name") == name and str(r.get("node_id") or "") == node_id
        for r in records
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "это имя не назначено данной ноде"
        )
    return node_id


@public_router.post("/agent/{token}/csr")
async def agent_csr(token: AgentToken, name: str, request: Request, session: SessionDep) -> Response:
    """Нода прислала CSR — панель подписывает его своим корнем и отвечает.

    Ключ остаётся на ноде: сюда приезжает только запрос на подпись.
    """
    checked_id = await _node_may_ask(session, token, name, request=request)
    # Читаем с потолком: CSR — это пара килобайт, а тело запроса приходит с чужой
    # машины. Без предела нода (или тот, кто добрался до её токена) отправила бы
    # гигабайт и съела память панели одним запросом.
    raw = await _read_body(request, 16 * 1024, "CSR не может быть таким большим")
    pem = raw.decode("utf-8", "replace")
    try:
        csr_der = x509.load_pem_x509_csr(pem.encode()).public_bytes(Encoding.DER)
    except Exception as e:  # noqa: BLE001 — сюда приходит текст с чужой машины
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"не похоже на CSR: {e}") from e
    try:
        # Существование ноды в headscale проверено выше: сетевой запрос под
        # замком настроек держал бы все правки панели и опросы агентов, пока
        # отвечает (или висит до таймаута) headscale.
        async with settings_store.write_lock():
            # Назначение имени и токен могли измениться, пока загружался CSR.
            node_id = await _node_may_ask(session, token, name, check_gone=False)
            if node_id != checked_id:
                # токен успел переехать на другую ноду - ее в headscale мы не
                # проверяли; агент повторит на следующем цикле
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "нода изменилась, повторите запрос"
                )
            row = await certs.issue(session, get_settings(), name, node_id, csr_der)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    if row.status != "ok":
        # Агент не должен долбиться в ответ на отказ: причина видна в панели
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, row.error or "сертификат не выдан"
        )
    return Response(content=row.cert_pem, media_type="application/x-pem-file")


@public_router.get("/agent/{token}/cert")
async def agent_cert(token: AgentToken, name: str, request: Request, session: SessionDep) -> Response:
    """Забрать уже выданный сертификат (например, если файл на ноде потерялся)."""
    node_id = await _node_may_ask(session, token, name, request=request)
    row = await certs.get_for_node(session, name, node_id)
    if row is None or not row.cert_pem:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "сертификата ещё нет")
    return Response(content=row.cert_pem, media_type="application/x-pem-file")

