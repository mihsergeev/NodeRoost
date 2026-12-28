import asyncio
import hashlib
import json
import logging
import os
import re
import time
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import APIRouter, HTTPException, Request, Response, status

from app import audit, ca, certs, dnsreach, dnsrecords, noderefs, policy_apply, settings_store, tsmirror
from app.api.auth import (
    StepUpNeeded, confirm_step_up, notify_sensitive, require_step_up, with_step_up,
)
from app.config import get_settings
from app.deps import CurrentUser, SessionDep
from app.hs_client import get_client
from app.hs_util import hs_call, norm_ts, require_hs
from app.models import Certificate
from app.schemas import (
    ApiKeyCreatedOut,
    ApiKeyCreateIn,
    ApiKeyExpireIn,
    ApiKeyOut,
    BrandingIn,
    BrandingOut,
    DerpInfo,
    DnsInfo,
    CaInfo,
    CaSettingsIn,
    DnsNodeRef,
    DnsRecordOut,
    DnsRecordsOut,
    DnsRecordsUpdateIn,
    DnsUpdateIn,
    HsInfoOut,
    NetworkUpdateIn,
    TsCheckOut,
    TsLatestOut,
    TsMirrorFile,
    TsMirrorOut,
    TsVersionIn,
    TsVersionOut,
)

TS_PKG_BASE = "https://pkgs.tailscale.com/stable"
# кэш ответа «последняя версия»: (когда получили, что получили)
_LATEST_TTL = 24 * 3600
_latest_cache: tuple[float, "TsLatestOut"] | None = None
_dns_write_lock = asyncio.Lock()

router = APIRouter(tags=["settings"])
log = logging.getLogger("noderoost.settings")


@router.get("/branding", response_model=BrandingOut)
async def get_branding(
    _: CurrentUser, session: SessionDep, response: Response
) -> BrandingOut:
    response.headers["Cache-Control"] = "no-store"
    return BrandingOut(company_name=await settings_store.get_company_name(session))


@router.put("/branding", response_model=BrandingOut)
async def update_branding(
    body: BrandingIn, user: CurrentUser, session: SessionDep
) -> BrandingOut:
    await settings_store.set_company_name(session, body.company_name)
    await audit.record(session, user.username, "branding_update", body.company_name[:64])
    return BrandingOut(company_name=body.company_name)


def _is_panel_key(prefix: str, panel_key: str) -> bool:
    """headscale маскирует префикс как «<реальный>***». Наш ключ — тот, что
    начинается с реального префикса (работает и для старого формата
    «xxxxxxx.секрет», и для нового «hskey-api-xxxxx-секрет»).

    Голый префикс нового формата (12 символов без «hskey-api-») - тоже наш
    ключ: так его хранит headscale, и запрос с голым префиксом раньше обходил
    эту проверку и отзывал ключ, которым работает панель.

    Хвост после префикса headscale отбрасывает: «hskey-api-<12 символов>x» он
    отзовет так же, как сам ключ. Поэтому сравниваем в обе стороны."""
    real = prefix.strip().rstrip("*").removeprefix("hskey-api-")
    if not (panel_key and real):
        return False
    own = panel_key.removeprefix("hskey-api-")
    if own == panel_key:  # старый формат «<pfx>.<секрет>»
        own = own.split(".", 1)[0]
    else:  # в самом префиксе из 12 символов тоже бывает «-»
        own = own[:12] if own[12:13] == "-" else own.split("-", 1)[0]
    return real.startswith(own) or own.startswith(real)


def _key_prefix(full: str) -> str:
    """Несекретный префикс ключа — для журнала аудита и показа в UI.

    ВАЖНО: не возвращать ключ целиком ни при каком формате. У нового формата
    headscale «hskey-api-<pfx>-<секрет>» точки НЕТ, и наивный split(".") отдавал
    весь секрет — он утекал в audit_log, в UI «Журнал» и в бэкапы.
    """
    if "." in full:  # старый формат «<pfx>.<секрет>»
        return full.split(".", 1)[0]
    parts = full.split("-")
    if full.startswith("hskey-") and len(parts) >= 4:  # hskey-api-<pfx>-<секрет>
        return "-".join(parts[:3])
    return full[:8]  # неизвестный формат — режем жёстко, секрет наружу не пускаем


def _map_key(k: dict, panel_key: str) -> ApiKeyOut:
    prefix = k.get("prefix", "")
    return ApiKeyOut(
        id=str(k.get("id", "")),
        prefix=prefix,
        expiration=norm_ts(k.get("expiration")),
        created_at=norm_ts(k.get("createdAt")),
        last_seen=norm_ts(k.get("lastSeen")),
        is_panel=_is_panel_key(prefix, panel_key),
    )


@router.get("/apikeys", response_model=list[ApiKeyOut])
async def list_apikeys(_: CurrentUser) -> list[ApiKeyOut]:
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    keys = await hs_call(client.list_apikeys())
    return [_map_key(k, settings.headscale_api_key) for k in keys]


@router.post("/apikeys", response_model=ApiKeyCreatedOut)
async def create_apikey(
    body: ApiKeyCreateIn, request: Request, user: CurrentUser, session: SessionDep
) -> ApiKeyCreatedOut:
    settings = get_settings()
    require_hs(settings)
    # Ключ дает полный доступ к API headscale в обход панели: угнанного токена
    # сессии для него мало (см. require_step_up).
    await require_step_up(session, request, user, body.password, body.otp)
    client = get_client(settings)
    exp = datetime.now(timezone.utc) + timedelta(days=body.expiration_days)
    exp_iso = exp.isoformat().replace("+00:00", "Z")
    full = await hs_call(client.create_apikey(exp_iso))
    await audit.record(session, user.username, "apikey_create", _key_prefix(full))
    await notify_sensitive(
        session, request,
        f"🗝 NodeRoost: выпущен API-ключ headscale {_key_prefix(full)} («{user.username}»)",
    )
    return ApiKeyCreatedOut(
        api_key=full,  # полный ключ показывается ОДИН раз в ответе, нигде не хранится
        prefix=_key_prefix(full),
        expiration=exp_iso,
    )


@router.post("/apikeys/expire", status_code=status.HTTP_204_NO_CONTENT)
async def expire_apikey(
    body: ApiKeyExpireIn, request: Request, user: CurrentUser, session: SessionDep
) -> None:
    settings = get_settings()
    require_hs(settings)
    if _is_panel_key(body.prefix, settings.headscale_api_key):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Нельзя истечь ключ, которым работает сама панель",
        )
    client = get_client(settings)
    await hs_call(client.expire_apikey(body.prefix))
    await audit.record(session, user.username, "apikey_expire", body.prefix)


def _read_hs_config(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:  # noqa: BLE001 — конфиг может быть недоступен
        return {}


def _restart_flag_path(config_path: str) -> str:
    # флаг рядом с каталогом конфига: /data/headscale/.restart-request
    return os.path.join(os.path.dirname(os.path.dirname(config_path)), ".restart-request")


def _restart_pending(config_path: str) -> bool:
    request = Path(_restart_flag_path(config_path))
    return request.exists() or request.with_name(".restart-in-progress").exists()


def _control_host(cfg: dict, fallback_url: str) -> str:
    url = str(cfg.get("server_url") or fallback_url or "")
    return (urlparse(url).hostname or "").lower().rstrip(".")


def _guard_control_routes(server_host: str, routes: dict[str, list[str]]) -> None:
    for route in routes:
        suffix = route.lower().strip(".")
        if server_host and (
            not suffix or server_host == suffix or server_host.endswith("." + suffix)
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"DNS-зона {route} перекрывает имя control-сервера {server_host}. "
                "Выберите более точное имя вне зоны control-сервера",
            )


def _edit_hs_config(config_path: str, mutate) -> None:
    """Правит config.yaml, сохраняя остальное (комментарии/порядок), делает .bak и
    ставит флаг перезапуска headscale. mutate(data) меняет нужную секцию на месте."""
    from ruamel.yaml import YAML

    y = YAML()
    y.preserve_quotes = True
    with open(config_path, encoding="utf-8") as f:
        data = y.load(f)
    if data is None:
        raise ValueError("config.yaml пуст или не читается")
    mutate(data)
    shutil.copy2(config_path, config_path + ".bak")
    # Имя временного файла уникальное, а не config.yaml.tmp: процесс у панели
    # один, так что сейчас пересечься неоткуда, но файл с предсказуемым именем
    # рядом с конфигом control-сервера - это та мина, которая взрывается, когда
    # запись однажды уедет в поток или во второй воркер.
    fd, tmp = tempfile.mkstemp(
        dir=os.path.dirname(config_path) or ".", prefix=".config.yaml.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            y.dump(data, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, config_path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    Path(_restart_flag_path(config_path)).touch()


def _set_split_routes(ns: dict, routes: dict[str, list[str]]) -> None:
    if not routes:
        ns.pop("split", None)
        return
    current = ns.get("split")
    if not isinstance(current, dict):
        ns["split"] = routes
        return
    for name in list(current):
        if name not in routes:
            del current[name]
    for name, upstreams in routes.items():
        if name not in current or current[name] != upstreams:
            current[name] = upstreams


def _write_dns_config(
    config_path: str,
    magic_dns: bool,
    base_domain: str,
    nameservers: list[str],
    override_local: bool = False,
    split: dict[str, list[str]] | None = None,
) -> None:
    def mut(data: dict) -> None:
        dns = data.get("dns")
        if not isinstance(dns, dict):
            dns = {}
            data["dns"] = dns
        dns["magic_dns"] = magic_dns
        dns["base_domain"] = base_domain
        ns = dns.get("nameservers")
        if not isinstance(ns, dict):
            ns = {}
            dns["nameservers"] = ns
        ns["global"] = list(nameservers)
        if split is not None:
            _set_split_routes(ns, split)
        # headscale НЕ СТАРТУЕТ с пустым списком серверов при override_local_dns:
        # «dns.nameservers.global must be set when dns.override_local_dns is true».
        # Поэтому без списка флаг обязан быть выключен: очистка списка в панели
        # роняла control-сервер целиком, и панель теряла с ним связь.
        #
        # Сам флаг — отдельный выбор администратора. Он подменяет резолвер НА
        # КАЖДОЙ ноде: сервер, который ходил во внутренний DNS компании или в
        # DNS облака, перестаёт его видеть. Раньше он включался сам, стоило
        # вписать резолверы, — вписать их и потерять внутренние имена оказывалось
        # одним действием.
        dns["override_local_dns"] = bool(nameservers) and bool(override_local)

    _edit_hs_config(config_path, mut)


def _write_split_routes(config_path: str, routes: dict[str, list[str]]) -> None:
    """Прописать маршруты имён внутри сети (dns.nameservers.split).

    Отдельно от остальных настроек DNS: набор имён меняется сам по себе, а не
    когда администратор правит резолверы.
    """

    def mut(data: dict) -> None:
        dns = data.get("dns")
        if not isinstance(dns, dict):
            dns = {}
            data["dns"] = dns
        ns = dns.get("nameservers")
        if not isinstance(ns, dict):
            ns = {}
            dns["nameservers"] = ns
        _set_split_routes(ns, routes)

    _edit_hs_config(config_path, mut)


def _dns_routes_in(cfg: dict) -> tuple[str, list[str], dict[str, list[str]]]:
    dns = cfg.get("dns") or {}
    ns = dns.get("nameservers")
    if not isinstance(ns, dict):
        return str(dns.get("base_domain") or ""), ns if isinstance(ns, list) else [], {}
    split = ns.get("split")
    return (
        str(dns.get("base_domain") or ""),
        list(ns.get("global") or []),
        split if isinstance(split, dict) else {},
    )


def _write_network_config(config_path: str, v4: str, allocation: str) -> None:
    def mut(data: dict) -> None:
        pref = data.get("prefixes")
        if not isinstance(pref, dict):
            pref = {}
            data["prefixes"] = pref
        if v4:
            pref["v4"] = v4
        if allocation:
            pref["allocation"] = allocation

    _edit_hs_config(config_path, mut)


@router.put("/hs-info/dns", response_model=HsInfoOut)
async def update_dns(
    body: DnsUpdateIn, request: Request, user: CurrentUser, session: SessionDep
) -> HsInfoOut:
    """Правит DNS/MagicDNS в config.yaml и просит хост перезапустить headscale.
    ВНИМАНИЕ: смена base_domain меняет MagicDNS-имена всех нод.

    Смена любой из настроек - с паролем: чужой резолвер получил бы DNS-запросы
    всех нод и отвечал бы на них чем угодно. Повторное сохранение того же
    (починка маршрутов имен) пароля не требует."""
    return await with_step_up(
        session, request, user, body,
        lambda confirmed: _update_dns(body, user, session, confirmed),
    )


def _dns_flags(cfg: dict) -> tuple[bool, bool]:
    """(MagicDNS, подмена резолвера) - как их видит headscale: без ключа в
    config.yaml оба включены, а подмена без своих серверов не действует."""
    dns = cfg.get("dns") or {}
    _, upstreams, _ = _dns_routes_in(cfg)
    return (
        bool(cfg) and bool(dns.get("magic_dns", True)),
        bool(upstreams) and bool(dns.get("override_local_dns", True)),
    )


def _dns_settings_differ(cfg: dict, body: DnsUpdateIn) -> bool:
    magic, override = _dns_flags(cfg)
    base, upstreams, _ = _dns_routes_in(cfg)
    return (
        body.magic_dns != magic
        or body.base_domain != base.strip().lower()
        or body.nameservers != [str(x) for x in upstreams]
        or (bool(body.nameservers) and body.override_local_dns) != override
    )


def _dns_revision(cfg: dict) -> str:
    base, upstreams, _ = _dns_routes_in(cfg)
    state = [*_dns_flags(cfg), base.strip().lower(), [str(x) for x in upstreams]]
    return hashlib.sha256(json.dumps(state).encode()).hexdigest()


async def _update_dns(
    body: DnsUpdateIn, user: CurrentUser, session: SessionDep, confirmed: bool
) -> HsInfoOut:
    settings = get_settings()
    async with _dns_write_lock:
        cfg = _read_hs_config(settings.headscale_config_path)
        # Повтор того же (ответ потерялся) отказом не считаем.
        if (
            body.revision
            and body.revision != _dns_revision(cfg)
            and _dns_settings_differ(cfg, body)
        ):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Настройки DNS изменили в другом окне. Показаны новые, повторите правку.",
            )
        server_host = _control_host(cfg, settings.headscale_server_url)
        bd = body.base_domain
        if bd and server_host and (server_host == bd or server_host.endswith("." + bd)):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Базовый домен не должен совпадать с доменом control-сервера или быть его суффиксом",
            )
        records = await settings_store.get_dns_records(session)
        old_base, old_upstreams, have_routes = _dns_routes_in(cfg)
        # Зоны, оставленные правкой имен без записей, - тоже маршруты панели:
        # перезапуск здесь неизбежен, и их пора снять (см. update_dns_records).
        kept = await dnsrecords.get_kept_routes(session)
        # Прежние маршруты считаем вместе со слишком широкими: их записала
        # старая версия, и только так они узнаются как маршруты панели и снимаются.
        previous = dnsrecords.routes_for_split(
            records, old_base, old_upstreams, include_wide=True
        )
        previous = {**dnsrecords.kept_previous(kept, old_upstreams), **previous}
        routes = dnsrecords.merge_split_routes(
            have_routes,
            previous,
            dnsrecords.routes_for_split(records, bd, body.nameservers),
        )
        _guard_control_routes(server_host, routes)
        if bd and bd != old_base.strip().lower():
            # В новом домене имя ноды может совпасть с записью панели.
            names = {str(r.get("name") or "").lower() for r in records}
            # Без списка нод совпадение не увидеть: headscale недоступен - отказ.
            nodes = await hs_call(get_client(settings).get_nodes()) if names else []
            for n in nodes:
                fqdn = f"{str(n.get('givenName') or '').lower()}.{bd}"
                if fqdn in names:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        f"В домене {bd} имя {fqdn} досталось бы и ноде, и DNS-записи "
                        "панели. Уберите эту запись или переименуйте ноду.",
                    )
        if not confirmed and _dns_settings_differ(cfg, body):
            raise StepUpNeeded
        try:
            _write_dns_config(
                settings.headscale_config_path,
                body.magic_dns,
                bd,
                body.nameservers,
                body.override_local_dns,
                routes,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                f"Не удалось записать config.yaml: {e}",
            ) from e
        if kept:
            await dnsrecords.set_kept_routes(session, [])
        await audit.record(session, user.username, "dns_update", bd)
        return await hs_info(user)


def _write_extra_records_path(
    config_path: str, hs_path: str, routes: dict[str, list[str]] | None = None
) -> None:
    """Разовая правка config.yaml: показать headscale наш файл с именами."""

    def mut(data: dict) -> None:
        dns = data.get("dns")
        if not isinstance(dns, dict):
            dns = {}
            data["dns"] = dns
        dns.pop("extra_records_path", None)
        if hasattr(dns, "insert"):  # CommentedMap: ставим ключ ПЕРВЫМ в блоке
            # Новый ключ ruamel дописывает в самый конец блока, а конец блока —
            # это уже после комментария, который относится к следующей секции
            # конфига. Строка остаётся валидной, но читается как чужая: висит
            # под чужим заголовком, и удалить её при правке той секции — дело
            # одного движения.
            dns.insert(0, "extra_records_path", hs_path)
        else:
            dns["extra_records_path"] = hs_path
        # Список прямо в конфиге и файл — два источника одного и того же. Оставить
        # оба значит спорить самим с собой: что победит, по конфигу не прочитать.
        dns.pop("extra_records", None)
        if routes is not None:
            ns = dns.get("nameservers")
            if not isinstance(ns, dict):
                ns = {"global": list(ns) if isinstance(ns, list) else []}
                dns["nameservers"] = ns
            _set_split_routes(ns, routes)

    _edit_hs_config(config_path, mut)


async def _hs_nodes() -> list[dict]:
    """Ноды из headscale; он недоступен — пустой список (панель не падает)."""
    settings = get_settings()
    if not settings.headscale_api_key:
        return []
    try:
        return await get_client(settings).get_nodes()
    except Exception:  # noqa: BLE001 — состояние нод тут только для показа
        return []


def _ca_info(cert_pem: str, auto: bool = True, apple_pem: str = "") -> CaInfo:
    if not cert_pem:
        return CaInfo(auto=auto)
    info = ca.root_info(cert_pem)
    # Команды, а не инструкция «зайдите в связку ключей»: ставить сертификат
    # руками по пунктам — работа, которую панель обязана взять на себя.
    base = (get_settings().headscale_server_url or "").rstrip("/")
    return CaInfo(
        exists=True,
        auto=auto,
        install_sh=f"curl -fsSL {base}/ca/install.sh | sudo sh" if base else "",
        install_ps1=f"irm {base}/ca/install.ps1 | iex" if base else "",
        apple_fingerprint=ca.root_info(apple_pem).get("fingerprint", ""),
        **info,
    )


def _records_revision(records: list[dict]) -> str:
    encoded = json.dumps(records, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


async def _records_out(
    session, stored: list[dict], nodes: list[dict], cfg: dict, config_path: str
) -> DnsRecordsOut:
    settings = get_settings()
    cfg_root = await ca.root_cert(session)
    # Имя на id, занятом другой машиной, ведет в никуда (в файл имен не
    # попадает, см. dnsrecords.own_nodes) - так и показываем.
    taken = await noderefs.taken_ids(session, nodes) if nodes else set()
    by_id = {str(n.get("id", "")): n for n in nodes if str(n.get("id", "")) not in taken}
    # Кто получит имя, но не дойдет до цели (нет правила): ему имя подменит
    # внешний адрес на адрес в меше, и сервис для него пропадет. Считаем по
    # той же политике, что уходит в headscale; без нод - не считаем.
    lost: dict[str, list[dict]] = {}
    if nodes:
        policy = await policy_apply.build_policy(session, get_client(settings), settings, nodes=nodes)
        lost = dnsreach.unreachable(policy, stored, nodes)
    agents = await settings_store.get_agent_all(session)
    out: list[DnsRecordOut] = []
    base = str((cfg.get("dns") or {}).get("base_domain") or "").lower()
    magic = {f"{str(n.get('givenName') or '').lower()}.{base}" for n in nodes if base}
    for rec in stored:
        node_id = str(rec.get("node_id") or "")
        node = by_id.get(node_id)
        addrs = (
            [str(a) for a in (node.get("ipAddresses") or [])]
            if node
            else ([str(rec.get("ip"))] if rec.get("ip") else [])
        )
        note = ""
        if node_id and node_id in taken:
            note = "id занят другой машиной - примите ее в карточке ноды"
        elif node_id and node is None:
            note = "нода не найдена" if nodes else "headscale недоступен"
        elif str(rec.get("name") or "").lower() in magic:
            # сохранить такую запись нельзя, но нода могла войти в сеть с этим именем позже
            note = "так же называется нода сети - переименуйте ее или уберите запись"
        cert = (
            await certs.get_for_node(session, str(rec.get("name") or ""), node_id)
            if rec.get("cert") else None
        )
        out.append(
            DnsRecordOut(
                name=str(rec.get("name") or ""),
                node_id=node_id,
                node_name=str(node.get("givenName") or node.get("name") or "")
                if node
                else "",
                ip=str(rec.get("ip") or ""),
                enabled=bool(rec.get("enabled", True)),
                cert=bool(rec.get("cert", False)),
                # без агента за сертификатом никто не придет, и «заказан» было неправдой
                cert_status=(
                    cert.status if cert
                    else "" if not rec.get("cert")
                    else "issuing" if (agents.get(node_id) or {}).get("last_poll")
                    else "no_agent"
                ),
                cert_until=(
                    cert.not_after.date().isoformat() if cert and cert.not_after else ""
                ),
                cert_error=(cert.error if cert else ""),
                addresses=addrs,
                note=note,
                unreachable=[DnsNodeRef(**x) for x in lost.get(str(rec.get("name") or ""), [])],
            )
        )
    root = _ca_info(cfg_root, await ca.auto_install(session), await ca.apple_variant(session))
    return DnsRecordsOut(
        records=out,
        revision=_records_revision(stored),
        ca=root,
        active=dnsrecords.hs_path_configured(
            cfg, settings.headscale_extra_records_path_in_hs
        ),
        restart_pending=_restart_pending(config_path),
    )


@router.get("/ca")
async def download_ca(_: CurrentUser, session: SessionDep, apple: bool = False) -> Response:
    """Корневой сертификат панели — тот самый файл, который ставят на устройства.

    Секрета в нём нет (приватный ключ остаётся в панели), но и раздавать его без
    входа незачем: он говорит, какие внутренние имена вообще существуют.
    """
    pem = await (ca.apple_variant(session) if apple else ca.root_cert(session))
    if not pem:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Свой центр сертификации ещё не создан — он появится с первым именем, "
            "которому выбран издатель «своя CA»",
        )
    return Response(
        content=pem,
        media_type="application/x-pem-file",
        headers={
            "Content-Disposition": f'attachment; filename="noderoost-ca{"-apple" if apple else ""}.crt"'
        },
    )


@router.put("/ca", response_model=CaInfo)
async def update_ca(
    body: CaSettingsIn, request: Request, user: CurrentUser, session: SessionDep
) -> CaInfo:
    """Автоустановка корня на ноды и — по явной просьбе — перевыпуск корня.

    Перевыпуск обесценивает всё, что подписано старым корнем, поэтому он делается
    только по флагу, и никогда — побочным эффектом сохранения галочки.
    Сертификаты имён панель после этого забывает: ноды пришлют CSR следующим же
    опросом и получат бумаги от нового корня, без ручной работы.

    Пароль нужен на перевыпуск и на включение автоустановки: ноды начинают
    доверять корню сами. Выключение доверия не добавляет.
    """
    if body.reissue or (body.auto and not await ca.auto_install(session)):
        await confirm_step_up(session, request, user, body.password, body.otp)
    await ca.set_auto_install(session, body.auto)
    if body.reissue:
        # Всё, подписанное старым корнем, стало бесполезным — забываем, чтобы
        # ноды прислали CSR следующим же опросом и получили бумаги от нового.
        # Одним commit с корнем: сбой между ними оставлял сертификаты прежнего
        # корня «действующими» до их срока.
        async with settings_store.atomic_update(session):
            await ca.rotate(session, body.years)
            await session.execute(delete(Certificate))
        await audit.record(session, user.username, "ca_rotate", f"на {body.years} лет")
    else:
        await audit.record(
            session, user.username, "ca_auto", "включена" if body.auto else "выключена"
        )
    return _ca_info(
        await ca.root_cert(session), await ca.auto_install(session), await ca.apple_variant(session)
    )


@router.get("/hs-info/dns-records", response_model=DnsRecordsOut)
async def list_dns_records(_: CurrentUser, session: SessionDep) -> DnsRecordsOut:
    """Имена, которые панель раздаёт внутри меша (снаружи DNS не меняется)."""
    settings = get_settings()
    stored = await settings_store.get_dns_records(session)
    return await _records_out(
        session,
        stored,
        await _hs_nodes(),
        _read_hs_config(settings.headscale_config_path),
        settings.headscale_config_path,
    )


@router.put("/hs-info/dns-records", response_model=DnsRecordsOut)
async def update_dns_records(
    body: DnsRecordsUpdateIn, request: Request, user: CurrentUser, session: SessionDep
) -> DnsRecordsOut:
    """Задать имена внутри меша целиком (список заменяется).

    Записи подхватываются без перезапуска. Смена пути или split-зон требует
    применения config.yaml хостовым помощником.

    Новое, включенное или переведенное на другую цель имя - с паролем: оно уводит
    чужой домен у всех нод сети. Убрать, выключить и переставить имена можно без него.
    """
    return await with_step_up(
        session, request, user, body,
        lambda confirmed: _update_dns_records(body, user, session, confirmed),
    )


async def release_dns_routes(session: AsyncSession) -> None:
    """Снять маршруты публичных имен, которые ушли вместе с нодой.

    Без записи такое имя не разрешалось у нод вовсе: запрос шел в меш, где о нем
    уже не знают. Зоны внутри сети ждут ближайшей правки конфига, как и при
    удалении имени в разделе DNS."""
    settings = get_settings()
    async with _dns_write_lock:
        kept = await dnsrecords.get_kept_routes(session)
        public = set(ca.public_tlds())
        if not any(ca.tld_of(zone) in public for zone in kept):
            return
        try:
            base, upstreams, have = _dns_routes_in(_read_hs_config(settings.headscale_config_path))
            want = dnsrecords.merge_split_routes(
                have,
                dnsrecords.kept_previous(kept, upstreams),
                dnsrecords.routes_for_split(
                    await settings_store.get_dns_records(session), base, upstreams),
            )
            if want != have:
                _write_split_routes(settings.headscale_config_path, want)
        except Exception:  # noqa: BLE001 - нода уже удалена, зоны остаются в списке
            log.exception("маршруты имен удаленной ноды не сняты")
            return
        await dnsrecords.set_kept_routes(session, [])


def _names_widen(new: list[dict], old: list[dict]) -> bool:
    """Появляется ли действующее имя, цель или сертификат, которых не было.

    Сертификат считаем и у выключенного имени: нода получает его независимо от
    того, раздается ли имя (certs.wanted_for_node)."""
    def target(r: dict) -> tuple[str, str, str]:
        return str(r.get("name") or ""), str(r.get("node_id") or ""), str(r.get("ip") or "")

    # значения по умолчанию - как в dnsrecords для записей старых версий
    names = {target(r) for r in old if r.get("enabled", True)}
    certified = {target(r)[:2] for r in old if r.get("cert")}
    return any(
        (r["enabled"] and target(r) not in names)
        or (r["cert"] and target(r)[:2] not in certified)
        for r in new
    )


async def _update_dns_records(
    body: DnsRecordsUpdateIn, user: CurrentUser, session: SessionDep, confirmed: bool
) -> DnsRecordsOut:
    settings = get_settings()
    require_hs(settings)
    async with policy_apply.write_lock(), _dns_write_lock:
        nodes = await hs_call(get_client(settings).get_nodes())
        known = {str(n.get("id", "")) for n in nodes}
        cfg = _read_hs_config(settings.headscale_config_path)
        server_host = _control_host(cfg, settings.headscale_server_url)
        base_domain = str((cfg.get("dns") or {}).get("base_domain") or "").lower()
        magic = {
            f"{str(n.get('givenName') or n.get('name') or '').lower()}.{base_domain}"
            for n in nodes
            if base_domain
        }
        previous = await settings_store.get_dns_records(session)
        if body.revision is not None and body.revision != _records_revision(previous):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Имена изменили в другом окне. Список обновлен - повторите правку.",
            )
        stored_names = {str(r.get("name") or "") for r in previous}
        with_cert = {str(r.get("name") or "") for r in previous if r.get("cert")}
        # Имя на id, занятый другой машиной, - только уже сохраненное как есть:
        # новое или измененное ждет принятия машины (noderefs).
        kept_as_is = {
            (str(r.get("name") or ""), str(r.get("node_id") or "")) for r in previous
        }
        await noderefs.refuse_taken(session, nodes, {
            r.node_id for r in body.records
            if r.node_id and (r.name, r.node_id) not in kept_as_is
        })
        for r in body.records:
            wide = dnsrecords.wide_record_error(r.name)
            if wide and r.name not in stored_names:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, wide)
            if wide:
                # Сохранена до появления проверки: маршрута она не получает
                # (routes_for_split), а отказ ломал бы правку всего списка.
                log.warning("имя %s оставлено, хотя зона слишком широкая: %s", r.name, wide)
            if r.cert and len(r.name) > certs.MAX_NAME and r.name not in with_cert:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"{r.name}: сертификат выпускается для имени до {certs.MAX_NAME} символов",
                )
            # Сохраненное имя ноды, которая переподключается или пропала из
            # headscale, правке остальных не мешает.
            if (r.node_id and r.node_id not in known
                    and (r.name, r.node_id) not in kept_as_is):
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"Ноды {r.node_id} больше нет — обновите список",
                )
            if server_host and r.name == server_host:
                # Имя control-сервера, уведённое в меш, отрезает ноды от него
                # НАВСЕГДА: обратно они узнают об исправлении только от него же.
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"{r.name} — имя control-сервера. Уведи его внутрь сети, и ноды "
                    "потеряют связь с ним без возможности узнать об отмене",
                )
            if r.name in magic and r.name not in stored_names:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"{r.name} — это MagicDNS-имя ноды, оно и так работает внутри сети",
                )

        stored = [
            {
                "name": r.name,
                "node_id": r.node_id,
                "ip": r.ip,
                "enabled": r.enabled,
                "cert": r.cert,
            }
            for r in body.records
        ]
        if not confirmed and _names_widen(stored, previous):
            raise StepUpNeeded
        # Изолированная зона может остаться локальной после удаления ее последней
        # записи. У публичного имени удаляем маршрут, чтобы вернуть обычный DNS.
        #
        # Оставленную зону запоминаем: из записей ее уже не вывести, и без учета
        # маршрут переставал считаться маршрутом панели и не снимался никогда.
        # Снимается он при ближайшей правке конфига: здесь, если перезапуск нужен
        # и так, или при сохранении настроек DNS.
        base, upstreams, have_routes = _dns_routes_in(cfg)
        prev_routes = dnsrecords.routes_for_split(previous, base, upstreams, include_wide=True)
        prev_routes = {
            **dnsrecords.kept_previous(await dnsrecords.get_kept_routes(session), upstreams),
            **prev_routes,
        }
        desired = dnsrecords.routes_for_split(stored, base, upstreams)
        want_routes = dnsrecords.merge_split_routes(
            have_routes, prev_routes, desired, keep_unused_private=True
        )
        kept = dnsrecords.kept_private_routes(have_routes, prev_routes, desired, want_routes)
        if kept and (
            want_routes != have_routes
            or not dnsrecords.hs_path_configured(cfg, settings.headscale_extra_records_path_in_hs)
        ):
            for zone in kept:
                del want_routes[zone]
            kept = []
        _guard_control_routes(server_host, want_routes)
        # Новые зоны запоминаем до записи конфига: если записи потом не сохранятся
        # (база пропала), маршрут без имени иначе не снимался бы уже никогда.
        fresh = set(want_routes) & set(desired) - set(have_routes)
        if fresh:
            await dnsrecords.set_kept_routes(
                session, sorted(fresh | set(await dnsrecords.get_kept_routes(session))))
        # Файл — ПЕРВЫМ, конфиг — вторым: headscale не поднимется, если путь в конфиге
        # есть, а файла нет (os.Stat в конструкторе его следилки за файлом).
        try:
            dnsrecords.write_file(
                settings.headscale_extra_records_path,
                dnsrecords.entries_for(stored, await dnsrecords.own_nodes(session, nodes)),
            )
        except OSError as e:
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                f"Не удалось записать файл имён: {e}",
            ) from e
        if not dnsrecords.hs_path_configured(
            cfg, settings.headscale_extra_records_path_in_hs
        ):
            try:
                _write_extra_records_path(
                    settings.headscale_config_path,
                    settings.headscale_extra_records_path_in_hs,
                    want_routes,
                )
            except Exception as e:  # noqa: BLE001
                raise HTTPException(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    f"Не удалось записать config.yaml: {e}",
                ) from e
            cfg = _read_hs_config(settings.headscale_config_path)
        elif want_routes != have_routes:
            try:
                _write_split_routes(settings.headscale_config_path, want_routes)
            except Exception as e:  # noqa: BLE001
                raise HTTPException(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    f"Не удалось записать маршруты зон в config.yaml: {e}",
                ) from e
            cfg = _read_hs_config(settings.headscale_config_path)

        async with settings_store.atomic_update(session):
            await dnsrecords.set_kept_routes(session, kept)
            await settings_store.set_dns_records(session, stored)
        await audit.record(
            session,
            user.username,
            "dns_records_set",
            "",
            ", ".join(r.name if r.enabled else f"{r.name} (выкл)" for r in body.records)
            or "пусто",
        )
        # сертификаты имён, которых больше нет (или у которых сняли галочку), панели
        # незачем держать: они всё равно не обновятся, а в списке будут врать
        await certs.forget(session, {r.name for r in body.records if r.cert})
        return await _records_out(session, stored, nodes, cfg, settings.headscale_config_path)


@router.put("/hs-info/network", response_model=HsInfoOut)
async def update_network(
    body: NetworkUpdateIn, request: Request, user: CurrentUser, session: SessionDep
) -> HsInfoOut:
    """Меняет диапазоны меша (config.prefixes) и просит хост перезапустить headscale.
    ВНИМАНИЕ: существующие ноды сохраняют старые IP; новый диапазон — для новых нод."""
    settings = get_settings()
    try:
        _write_network_config(
            settings.headscale_config_path,
            body.ipv4_prefix,
            body.allocation,
        )
    except Exception as e:  # noqa: BLE001
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            f"Не удалось записать config.yaml: {e}",
        ) from e
    await audit.record(session, user.username, "network_update", body.ipv4_prefix)
    return await hs_info(user)


@router.get("/tailscale-version", response_model=TsVersionOut)
async def ts_version(_: CurrentUser, session: SessionDep) -> TsVersionOut:
    """Наша пиновая версия клиента Tailscale (её ставят enroll-скрипты)."""
    settings = get_settings()
    return TsVersionOut(
        current=await settings_store.get_tailscale_version(session, settings),
        env_default=settings.tailscale_version,
    )


@router.put("/tailscale-version", response_model=TsVersionOut)
async def set_ts_version(
    body: TsVersionIn, request: Request, user: CurrentUser, session: SessionDep
) -> TsVersionOut:
    settings = get_settings()
    await settings_store.set_tailscale_version(session, body.version)
    await audit.record(session, user.username, "ts_version_set", body.version)
    return TsVersionOut(current=body.version, env_default=settings.tailscale_version)


@router.get("/tailscale-version/latest", response_model=TsLatestOut)
async def ts_latest(_: CurrentUser) -> TsLatestOut:
    """Последняя стабильная версия из pkgs.tailscale.com.

    Ответ кэшируем на сутки: страницу настроек открывают часто, а версия клиента
    выходит раз в недели. Так панель может спрашивать при каждом открытии, наружу
    при этом сходив не чаще раза в день. Ошибку НЕ кэшируем — иначе разовый сбой
    сети прятал бы подсказку до завтра.
    """
    global _latest_cache
    if _latest_cache and time.time() - _latest_cache[0] < _LATEST_TTL:
        return _latest_cache[1]
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=True) as c:
            r = await c.get(f"{TS_PKG_BASE}/")
        vers = re.findall(r"tailscale_(\d+\.\d+\.\d+)_amd64\.tgz", r.text)
        if not vers:
            return TsLatestOut(note="Не удалось определить версию из pkgs.tailscale.com")
        latest = max(vers, key=lambda v: tuple(int(x) for x in v.split(".")))
        out = TsLatestOut(version=latest)
        _latest_cache = (time.time(), out)
        return out
    except Exception as e:  # noqa: BLE001
        return TsLatestOut(note=f"Ошибка запроса: {e}")


@router.get("/tailscale-version/check", response_model=TsCheckOut)
async def ts_check(version: str, _: CurrentUser) -> TsCheckOut:
    """Проверяет, что версия реально скачивается (amd64-тарбол) — т.е. enroll-скрипт
    с ней сработает."""
    v = version.strip()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", v):
        return TsCheckOut(ok=False, version=v, note="Некорректный формат версии (X.Y.Z)")
    url = f"{TS_PKG_BASE}/tailscale_{v}_amd64.tgz"
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as c:
            r = await c.get(url, headers={"Range": "bytes=0-0"})
        ok = r.status_code in (200, 206)
        return TsCheckOut(
            ok=ok,
            version=v,
            url=url,
            note="" if ok else f"HTTP {r.status_code} — версия не найдена",
        )
    except Exception as e:  # noqa: BLE001
        return TsCheckOut(ok=False, version=v, url=url, note=f"Ошибка запроса: {e}")


def _mirror_out(data_dir: str, version: str) -> TsMirrorOut:
    prog = tsmirror.progress()
    return TsMirrorOut(
        version=version,
        files=[TsMirrorFile(**f) for f in tsmirror.list_mirror(data_dir, version)],
        running=bool(prog["running"] and prog["version"] == version),
        done=prog["done"] if prog["version"] == version else 0,
        total=prog["total"] if prog["version"] == version else 0,
    )


@router.get("/tailscale-version/mirror", response_model=TsMirrorOut)
async def ts_mirror_status(_: CurrentUser, session: SessionDep) -> TsMirrorOut:
    """Что из бинарей текущей пиновой версии лежит в нашем мироре
    (data/tailscale-pkgs) и сколько уже скачано, если загрузка идёт."""
    settings = get_settings()
    v = await settings_store.get_tailscale_version(session, settings)
    return _mirror_out(settings.data_dir, v)


@router.post("/tailscale-version/mirror", response_model=TsMirrorOut)
async def ts_mirror_download(user: CurrentUser, session: SessionDep) -> TsMirrorOut:
    """Запускает загрузку бинарей текущей пиновой версии (все арх.) с
    pkgs.tailscale.com в наш мирор, с проверкой sha256.

    Отвечает сразу: шесть файлов по три десятка мегабайт качаются минутами, и
    ждать их в одном запросе значит упереться в таймаут обратного прокси. Ход
    загрузки панель забирает этой же ручкой через GET.
    """
    settings = get_settings()
    v = await settings_store.get_tailscale_version(session, settings)
    if await tsmirror.start_download(settings.data_dir, v):
        await audit.record(session, user.username, "ts_mirror", v)
    return _mirror_out(settings.data_dir, v)


def _wide_zones(base: str, split: dict) -> list[str]:
    """Зоны DNS в config.yaml, которые перехватывают лишнее (см. dnsrecords.wide_zone).

    Новые такие зоны панель не примет, а сохраненные раньше или вписанные в
    конфиг руками показываем предупреждением: запуск и чтение настроек из-за
    них падать не должны.
    """
    out: list[str] = []
    if base and dnsrecords.wide_zone(base):
        out.append(base)
    for zone, resolvers in split.items():
        name = str(zone)
        resolvers = resolvers if isinstance(resolvers, list) else []
        if dnsrecords.wide_zone(name, base, resolvers) and name not in out:
            out.append(name or ".")
    return out


@router.get("/hs-info", response_model=HsInfoOut)
async def hs_info(_: CurrentUser) -> HsInfoOut:
    """DNS/MagicDNS и DERP: читаем смонтированный config.yaml. DNS правится через
    PUT /hs-info/dns (перезапуск headscale делает хостовый помощник)."""
    settings = get_settings()
    cfg = _read_hs_config(settings.headscale_config_path)
    dns = cfg.get("dns") or {}
    base, global_ns, split = _dns_routes_in(cfg)
    magic, override = _dns_flags(cfg)
    derp = cfg.get("derp") or {}
    derp_server = derp.get("server") or {}
    pref = cfg.get("prefixes") or {}
    return HsInfoOut(
        server_url=str(cfg.get("server_url", "") or ""),
        dns=DnsInfo(
            magic_dns=magic,
            base_domain=base,
            nameservers=[str(x) for x in global_ns],
            search_domains=[str(x) for x in (dns.get("search_domains") or [])],
            override_local_dns=override,
            split_repair_required=any(
                dnsrecords.is_recursive_split_route(upstreams) for upstreams in split.values()
            ),
            wide_zones=_wide_zones(base, split),
            revision=_dns_revision(cfg),
        ),
        derp=DerpInfo(
            embedded=bool(derp_server.get("enabled", False)),
            urls=[str(x) for x in (derp.get("urls") or [])],
            auto_update=bool(derp.get("auto_update_enabled", False)),
        ),
        ipv4_prefix=str(pref.get("v4", "") or ""),
        allocation=str(pref.get("allocation", "") or ""),
        # флаг снимает хостовый помощник, перезапустив headscale; если он всё ещё
        # здесь — правка записана, но в силу не вступила
        restart_pending=_restart_pending(settings.headscale_config_path),
    )
