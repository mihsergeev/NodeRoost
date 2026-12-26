"""Направления: «кто → куда → через какую ноду».

Зачем отдельная сущность. Чтобы устройство ходило на конкретный адрес через
конкретную ноду, нужны ДВЕ несвязанные вещи: нода-выход должна анонсировать
маршрут до этого адреса, а ACL — разрешить источнику до него ходить. Раньше это
настраивалось в двух разных местах, и домен резолвился дважды; стоило адресам
разойтись — не работало ничего, причём молча.

Здесь хранится НАМЕРЕНИЕ («ноутбук → api.example через edge-1»), а маршрут и правило
из него выводятся. Рассинхронизации быть не может: обе стороны считаются из
одной записи. Побочная выгода — домен можно перерезолвивать: адрес сайта сменится,
и панель сама обновит и маршрут, и правило, вместо того чтобы тихо сломаться.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import secrets
import socket
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app import settings_store
from app.nodekind import EXIT_ROUTES, effective_kind

# Как часто перепроверять адреса доменов. Час — компромисс: TTL у сайтов обычно
# меньше, но дёргать резолвер каждую минуту ради записи, которая меняется раз в
# полгода, ни к чему.
REFRESH_AFTER = timedelta(hours=1)
# Сколько держать прежние адреса домена, который перестал резолвиться.
STALE_AFTER = timedelta(days=7)
# Сколько ждать резолвер. Без предела зависший DNS держал бы и кнопку
# «Обновить», и фоновый цикл, а с ним и замок записи настроек.
RESOLVE_TIMEOUT = 5
# Хвост ошибки, с которым снимаются адреса устаревшего домена (см. refresh).
STALE_NOTE = "адреса сняты"


def _is_private(ip: str) -> bool:
    """Внутренний адрес (RFC 1918 и подобные) - не адрес публичного сайта."""
    try:
        return ipaddress.ip_network(str(ip), strict=False).is_private
    except ValueError:
        return False


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except (ValueError, TypeError):
        return None


def only_edited(want, base, now) -> list[str]:
    """Список после правки: к текущему применяется только то, что изменили в этом
    окне. Иначе открытое раньше окно возвращало доступ, отозванный в другом.
    Без base (прежний API) список ставится целиком."""
    if base is None:
        return list(want)
    want, base, now = list(want), set(base), list(now)
    return [x for x in want if x in now or x not in base] + [
        x for x in now if x not in base and x not in want
    ]


def canonical_ip(raw: str) -> str:
    """IPv4-адрес или сеть в канонической форме, иначе пусто.

    «10.0.0.5/24» - это сеть 10.0.0.0/24 с битами хоста: headscale такую строку
    принимает и одобряет как есть, а `tailscale set --advertise-routes` ее
    отвергает («has non-address bits set») - и вместе с ней ВЕСЬ список, так что
    на ноде-выходе переставали применяться все маршруты, включая чужие
    направления. Маска («/255.255.255.0») headscale в политике не понимает.
    Поэтому сеть всегда приводится к виду «10.0.0.0/24», одиночный адрес
    остается адресом. IPv6 тайлнет не использует - пусто.
    """
    s = str(raw or "").strip()
    try:
        net = ipaddress.ip_network(s, strict=False)
    except ValueError:
        return ""
    if net.version != 4:
        return ""
    return str(net) if "/" in s else str(net.network_address)


def normalize_dst(raw: str) -> str:
    """То, что вставил человек → то, что можно резолвить.

    Адрес почти всегда копируют из адресной строки браузера целиком: со схемой,
    путём, иногда с портом. Резолверу нужно голое имя, и «https://ifconfig.me»
    он честно не находит.

    ВАЖЕН ПОРЯДОК: подсеть разбираем ДО обрезки по слешу, иначе «10.0.0.0/24»
    превратилось бы в одинокий «10.0.0.0» — то есть в другую цель.
    """
    s = (raw or "").strip()
    if not s:
        return ""
    canonical = canonical_ip(s)
    if canonical:
        return canonical
    try:
        ipaddress.ip_network(s, strict=False)
    except ValueError:
        pass
    else:
        return s  # IPv6: отвергнет resolve_dst с понятной причиной
    if "://" in s:
        s = s.split("://", 1)[1]
    for sep in ("/", "?", "#"):
        s = s.split(sep, 1)[0]
    if "@" in s:  # user:pass@host
        s = s.rsplit("@", 1)[1]
    if s.startswith("["):  # [2a03::1]:443 — IPv6-литерал в скобках
        s = s[1:].split("]", 1)[0]
    elif s.count(":") == 1:  # host:443 (у голого IPv6 двоеточий больше)
        s = s.split(":", 1)[0]
    return s.strip(". ").lower()


async def resolve_dst(dst: str) -> tuple[list[str], str]:
    """Адрес назначения → список IPv4. Возвращает (адреса, текст ошибки).

    ТОЛЬКО IPv4: тайлнет v4-only, и AAAA в маршруте — мёртвый груз, который
    вдобавок создаёт впечатление, будто IPv6 в сети всё-таки есть.
    """
    host = normalize_dst(dst)
    if not host:
        return [], "пустой адрес"
    try:
        net = ipaddress.ip_network(host, strict=False)
    except ValueError:
        pass
    else:
        if net.version != 4:
            return [], "IPv6 не используется"
        return [canonical_ip(host)], ""
    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, host, None, socket.AF_INET),
            RESOLVE_TIMEOUT,
        )
    except TimeoutError:
        # Текст ошибки обязателен: пустой refresh принял бы за «адресов нет» и
        # снял бы рабочий маршрут из-за медленного резолвера.
        return [], f"резолвер не ответил за {RESOLVE_TIMEOUT} с"
    except Exception as exc:  # noqa: BLE001 — резолв не должен ронять запрос
        return [], str(exc)[:100] or type(exc).__name__
    raw = sorted({i[4][0] for i in infos})
    # Адрес меша из DNS — это не «сайт», а попытка увести маршрут внутрь тайлнета
    # (перехват трафика к соседней ноде). Отбрасываем сразу и говорим почему;
    # последним рубежом та же проверка стоит в _dst_ips.
    from app.aclgen import touches_mesh

    ips = [ip for ip in raw if not touches_mesh(ip) and not is_machine_local(ip)]
    if raw and not ips:
        return [], "адрес указывает внутрь меша или на саму машину — так маршрут не заводим"
    return ips, "" if ips else "нет адресов"


def _as_cidr(ip: str) -> str:
    return ip if "/" in ip else f"{ip}/32"


# Минимальная длина префикса для ПУБЛИЧНОЙ сети в направлении. Направление
# превращается в анонсируемый subnet-маршрут, а широкий публичный префикс —
# ровно тот механизм утечки, из-за которого убран полный туннель: такой маршрут
# любая нода с accept-routes забирает САМА и уводит через шлюз свой интернет.
# «0.0.0.0/0» и «0.0.0.0/1» отсекает touches_mesh (они накрывают меш), но
# «128.0.0.0/1» — пол-интернета — проходил насквозь.
MIN_PUBLIC_PREFIX = 16

# IPv6-адреса нод тайлнета (Tailscale ULA).
MESH_RANGE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def is_machine_local(dst: str) -> bool:
    """Адрес, который у каждой машины СВОЙ, — такой нельзя вести через чужой шлюз.

    127.0.0.1 — это сама машина. 169.254.0.0/16 — её собственный провод, и там же
    живёт 169.254.169.254: служба метаданных облака, которая отдаёт токены
    доступа к аккаунту. Направление на такой адрес заворачивает эти запросы на
    ЧУЖУЮ ноду — она увидит и запрос, и всё, что клиент в него положит, а в
    ответ может прислать что угодно. Мультикаст, 0.0.0.0 и зарезервированные
    сети как цель маршрута просто не имеют смысла.
    """
    try:
        net = ipaddress.ip_network(dst, strict=False)
    except ValueError:
        return False
    return (
        net.is_loopback
        or net.is_link_local
        or net.is_multicast
        or net.is_unspecified
        or net.is_reserved
    )


def too_broad(dst: str) -> bool:
    """Слишком широкая ПУБЛИЧНАЯ сеть для направления (см. MIN_PUBLIC_PREFIX).

    Приватные диапазоны (10/8, 172.16/12, 192.168/16) не ограничиваем: офисная
    сеть за subnet-роутером — законная и частая цель, и чужой интернет она не
    уводит. Ограничение — только для публичных сетей.
    """
    try:
        net = ipaddress.ip_network(dst, strict=False)
    except ValueError:
        return False
    if net.version != 4 or net.is_private:
        return False
    return net.prefixlen < MIN_PUBLIC_PREFIX


def unsafe_route(route: str) -> bool:
    """Маршрут ноды, который нельзя одобрять и раздавать, даже если он сохранен.

    Те же запреты, что на входе (schemas._wide_or_local и проверка меша), - для
    записей, сохраненных до появления проверок или в обход API. Адрес меша в
    маршруте - перехват трафика к соседней ноде (см. _dst_ips). IPv6-диапазон
    тайлнета touches_mesh теперь тоже видит, проверка ниже оставлена явной.
    """
    from app.aclgen import touches_mesh

    if too_broad(route) or is_machine_local(route) or touches_mesh(route):
        return True
    try:
        net = ipaddress.ip_network(str(route), strict=False)
    except ValueError:
        return False
    return net.version == 6 and net.overlaps(MESH_RANGE_V6)


def _dst_ips(d: dict) -> list[str]:
    """Адреса назначения направления — сохранённые (резолв домена / литеральный IP).

    Полный туннель через subnet-маршруты («весь интернет минус меш» набором широких
    префиксов) УБРАН как опасный: такие маршруты любая нода с accept-routes и правом
    в интернет забирает САМА, без спроса, — и заворачивает через ноду-выход ВЕСЬ свой
    трафик (однажды так утащило в туннель и панель). «Весь трафик сервера через
    другой» безопасно делается exit-node'ом на источнике (см. «Шлюз выхода»), а не
    subnet-маршрутами. Старые направления с full становятся инертными (ips пуст).

    Широкие публичные сети И адреса меша отбрасываем и здесь, а не только при
    создании: запись могла быть сохранена до появления проверки (или прийти в
    обход API), а цена ошибки — утечка чужого интернета через шлюз.

    Про меш отдельно. При создании проверяется СТРОКА, которую ввёл админ, а для
    домена она не адрес — `touches_mesh("service.example.com")` всегда False. Настоящий адрес
    появляется только после резолва и меняется при каждом обновлении: сменилась
    A-запись (истёк домен, угнали, подделали ответ резолверу) на 100.64.0.x — и
    нода-выход начинала бы анонсировать маршрут к tailnet-адресу СОСЕДА, а панель
    сама бы его одобрила. Это перехват трафика внутри меша, поэтому фильтр стоит
    на выдаче — общей для маршрутов агента, ACL-правил и одобрения.

    Адреса приводятся к канонической форме и здесь (canonical_ip): направление
    могло быть сохранено до канонизации на вводе, а «10.0.0.5/24» в маршруте
    ломает применение всех маршрутов ноды-выхода. IPv6 отбрасывается."""
    from app.aclgen import touches_mesh

    out: list[str] = []
    for raw in d.get("ips") or []:
        ip = canonical_ip(str(raw))
        if (
            ip
            and ip not in out
            and not too_broad(ip)
            and not touches_mesh(ip)
            and not is_machine_local(ip)
        ):
            out.append(ip)
    return out


def routes_by_node(directions: dict) -> dict[str, list[str]]:
    """Какие маршруты обязана анонсировать каждая нода-выход.

    Это НЕ то же, что маршруты, заданные руками в модалке ноды: те живут в
    конфиге агента. Итоговое состояние агента — объединение (см. api/agent.py),
    поэтому направление и ручной маршрут не затирают друг друга.
    """
    out: dict[str, set[str]] = {}
    for d in directions.values():
        via = str(d.get("via") or "")
        if not via:
            continue
        out.setdefault(via, set()).update(_as_cidr(ip) for ip in _dst_ips(d))
    return {node_id: sorted(ips) for node_id, ips in out.items() if ips}


def sources(d: dict, device_ids: list[str], server_ids: list[str]) -> list[str]:
    """Кто ходит по этому направлению — с раскрытием групп.

    «Все устройства»/«все серверы» держим ГРУППОЙ, а не снимком списка: смысл
    настройки в том, чтобы новая нода подхватывалась сама, иначе каждое новое
    устройство пришлось бы вписывать руками — ровно та работа, ради ухода от
    которой групповой выбор и заводится.

    Нода-выход из источников ВСЕГДА исключается: правило «ходи на этот адрес
    через саму себя» смысла не имеет, а маршрут к собственному адресу через
    себя же — верный способ запутать таблицу маршрутизации на ноде.
    """
    via = str(d.get("via") or "")
    kind = str(d.get("src_kind") or "node")
    if kind == "devices":
        ids = list(device_ids)
    elif kind == "servers":
        ids = list(server_ids)
    else:
        raw = d.get("src")
        ids = [raw] if isinstance(raw, str) else list(raw or [])
    return [str(i) for i in ids if str(i) and str(i) != via]


def acl_rules(
    directions: dict,
    device_ids: list[str] | None = None,
    server_ids: list[str] | None = None,
) -> list[dict]:
    """Синтетические правила доступа. В acl_rules НЕ хранятся — добавляются при
    сборке политики, как и правила админ-нод."""
    rules: list[dict] = []
    for d in directions.values():
        for src in sources(d, device_ids or [], server_ids or []):
            for ip in _dst_ips(d):
                rules.append(
                    {
                        "src": {"kind": "node", "value": src},
                        "dst": {"kind": "cidr", "value": ip},
                        "ports": d.get("ports") or "*",
                    }
                )
    return rules


async def refresh(
    session: AsyncSession, *, force: bool = False,
    accept_private: bool | None = None, held: list[str] | None = None,
) -> list[str]:
    """Перерезолвивает адреса направлений, у которых истёк срок свежести.

    Возвращает id направлений, у которых набор адресов ИЗМЕНИЛСЯ — по ним
    вызывающий должен перепушить политику и обновить состояние агентов.
    Направление с литеральным IP не резолвится вовсе.

    accept_private - принимать ли смену публичного адреса на внутренний (по
    умолчанию как force). Направления, где такая смена отклонена, попадают в held.
    """
    if accept_private is None:
        accept_private = force
    directions = await settings_store.get_routing(session)
    if not directions:
        return []
    now = datetime.now(timezone.utc)
    changed: list[str] = []
    dirty = False
    for did, d in directions.items():
        last = _parse_ts(d.get("resolved_at"))
        if not force and last is not None and abs(now - last) < REFRESH_AFTER:
            continue
        ips, err = await resolve_dst(d.get("dst", ""))
        d["resolved_at"] = now.isoformat()
        # Резолв упал — держим ПРЕЖНИЕ адреса: временная недоступность DNS не
        # повод рвать рабочий маршрут. Ошибку показываем в UI. Но не вечно:
        # домен, который не резолвится неделю, скорее всего истек, а его прежний
        # облачный адрес может достаться чужому - доступ к нему никто не продлевал.
        if not ips and err:
            since = _parse_ts(d.get("failing_since"))
            if since is None:
                d["failing_since"] = now.isoformat()
                dirty = True
            elif now - since > STALE_AFTER:
                if d.get("ips"):
                    # Запоминаем, что адреса были публичными: иначе после снятия
                    # сравнивать не с чем, и первый же приватный ответ угнанного
                    # домена фоновое обновление приняло бы молча (см. ниже).
                    d["was_public"] = not any(_is_private(str(ip)) for ip in d["ips"])
                    d["ips"] = []
                    changed.append(did)
                    dirty = True
                err = f"{err}; {STALE_NOTE}: домен не резолвится больше {STALE_AFTER.days} дней"
            if d.get("error") != err:
                d["error"] = err
                dirty = True
            continue
        if d.get("failing_since"):
            d["failing_since"] = ""
            dirty = True
        # Сайт с публичными адресами вдруг указал на внутренний (10.x, 172.16.x,
        # 192.168.x): так выглядит истекший, угнанный домен или подделанный ответ
        # резолвера, и фоновое обновление открыло бы источникам доступ к любому
        # хосту в сети ноды-выхода. Принимаем такую смену только по кнопке
        # «Обновить» после подтверждения паролем, когда админ видит, что делает.
        #
        # Адреса, снятые за неделю без резолва, не снимают и защиту: о прошлом
        # говорит флаг was_public. Запись, снятую до появления флага, узнаем по
        # тексту ошибки и считаем публичной - лишний клик дешевле угнанного
        # домена.
        old = [str(ip) for ip in (d.get("ips") or [])]
        if old:
            was_public = not any(_is_private(ip) for ip in old)
        elif "was_public" in d:
            was_public = bool(d.get("was_public"))
        else:
            was_public = STALE_NOTE in str(d.get("error") or "")
        if not accept_private and was_public and any(_is_private(ip) for ip in ips):
            if held is not None:
                held.append(did)
            err = (
                f"домен стал указывать на внутренний адрес ({', '.join(ips)}) - "
                "прежние адреса оставлены; если так и задумано, нажмите «Обновить»"
            )
            if not old and not d.get("was_public"):
                d["was_public"] = True  # текст ошибки сейчас сменится
                dirty = True
            if d.get("error") != err:
                d["error"] = err
                dirty = True
            continue
        if d.get("error"):
            d["error"] = ""
            dirty = True
        if d.get("was_public"):
            d["was_public"] = False  # адреса снова есть, сравниваем с ними
            dirty = True
        if sorted(ips) != sorted(d.get("ips") or []):
            d["ips"] = ips
            changed.append(did)
            dirty = True
    if dirty:
        # Записываем НЕ снимок, прочитанный час назад, а свежее состояние с
        # наложенными результатами резолва. Между чтением и записью мы висим в
        # getaddrinfo, и за это время админ мог удалить направление (то есть
        # отозвать доступ) или завести новое: запись снимка целиком воскресила бы
        # удалённое и стёрла созданное — причём молча, доступ вернулся бы сам.
        # Обновляем только те записи, которые ЕЩЁ существуют, и только их поля.
        from app import policy_apply

        async with policy_apply.write_lock():
            fresh = await settings_store.get_routing(session)
            merged = set()
            for did, src in directions.items():
                dst = fresh.get(did)
                if dst is None or dst.get("dst") != src.get("dst"):
                    continue
                last = _parse_ts(dst.get("resolved_at"))
                if last is not None and last >= now:
                    continue  # другой запуск уже сохранил более свежий ответ
                if src.get("resolved_at") != now.isoformat():
                    continue
                for field in ("ips", "resolved_at", "error", "failing_since", "was_public"):
                    if field in src and dst.get(field) != src[field]:
                        dst[field] = src[field]
                        merged.add(did)
            if merged:
                await settings_store.set_routing(session, fresh)
            changed = [did for did in changed if did in merged]
    return changed


def new_id() -> str:
    return secrets.token_urlsafe(8)


async def routing_loop(session_factory, settings) -> None:
    """Фоновый перерезолв адресов направлений.

    Отдельным циклом, а не в коллекторе метрик: это другая задача с другим
    ритмом (раз в час против раза в минуту), и её падение не должно задевать
    сбор метрик и алерты о нодах.

    Если адрес сайта сменился — обновляем маршрут ноды-выхода и правило доступа.
    Иначе связка ломалась бы молча: пользователь узнавал бы об этом, когда сайт
    перестал открываться.
    """
    from app import policy_apply
    from app.hs_client import get_client

    log = logging.getLogger("noderoost.routing")
    while True:
        try:
            async with session_factory() as session:
                changed = await refresh(session)
                if changed and settings.headscale_api_key:
                    client = get_client(settings)
                    async with policy_apply.write_lock():
                        await policy_apply.apply_policy(session, client, settings)
                        if await reconcile_approvals(session, client):
                            await policy_apply.apply_policy(session, client, settings)
                    log.info("адреса направлений обновились: %s", ", ".join(changed))
        except Exception:  # noqa: BLE001 — цикл не должен падать
            log.exception("ошибка обновления направлений")
        await asyncio.sleep(REFRESH_AFTER.total_seconds())


def approved_route_set(routes) -> set[str]:
    """Headscale одобряет оба exit-префикса при запросе любого из них."""
    result = set(routes)
    if result.intersection(EXIT_ROUTES):
        result.update(EXIT_ROUTES)
    return result


async def set_approved_routes(client, node_id: str, routes: list[str]) -> dict:
    from app.hs_client import HeadscaleError

    expected = approved_route_set(routes)
    node = await client.approve_routes(node_id, sorted(expected))
    if not node or set(node.get("approvedRoutes") or []) != expected:
        node = await client.get_node(node_id)
    if not node or set(node.get("approvedRoutes") or []) != expected:
        raise HeadscaleError("Headscale не подтвердил одобрения маршрутов")
    return node


async def reconcile_approvals(session: AsyncSession, client) -> bool:
    """Синхронизировать одобрения, сохраняя маршруты, одобренные вручную.

    Отказ headscale по одной ноде не останавливает остальные: раньше цикл
    обрывался на первой сбойной ноде, и при стабильной причине (нода удалена
    между запросами, headscale не подтверждает набор) остальные ноды не получали
    новых одобрений и не теряли устаревших - бесконечно, в каждом цикле.
    """
    from app import noderefs, policy_apply
    from app.hs_client import HeadscaleError

    log = logging.getLogger("noderoost.routing")
    # Только замок политики: под ним меняются направления, типы нод и учет
    # panel_approved. Замок настроек здесь держался на всю сверку - на запрос
    # к headscale по каждой ноде, - и медленный headscale останавливал опросы
    # агентов и все правки настроек. Блок агентов теперь читается снимком, а
    # учет пишется точечно под коротким замком настроек (set_agent_panel_approved).
    async with policy_apply.write_lock():
        agents = await settings_store.get_agent_all(session)
        derived = routes_by_node(await settings_store.get_routing(session))
        if not agents and not derived:
            return False
        meta = await settings_store.get_node_meta(session)
        targets = {
            str((r.get("dst") or {}).get("value") or "")
            for r in await settings_store.get_acl_rules(session)
            if (r.get("dst") or {}).get("kind") == "node"
        }
        kind_changed = False
        nodes = await client.get_nodes()
        # id, занятый другой машиной: маршруты и учет одобрений в панели -
        # прежней машины. Новой ничего не одобряем и учет не пишем, пока
        # машину не примут (noderefs).
        taken = noderefs.stale_ids(nodes, await noderefs.load(session))
        for node in nodes:
            nid = str(node["id"])
            if nid in taken:
                continue
            cfg = agents.get(nid) or {}
            # Сохраненные до проверки широкие, машинно-локальные маршруты и
            # маршруты внутрь меша не одобряем: проверка схемы стоит только на входе.
            requested = {r for r in (cfg.get("routes") or []) if not unsafe_route(r)}
            if cfg.get("exit"):
                requested.update(EXIT_ROUTES)
            # Узлу, помеченному устройством, панель маршрутов не одобряет, а свои
            # прежние одобрения снимает: устройство не бывает роутером или выходом.
            if str((meta.get(nid) or {}).get("kind") or "") == "device":
                requested = set()
            want = approved_route_set(requested & set(node.get("availableRoutes") or []))
            # Направления одобряем заранее, до первого анонса агента.
            kind = effective_kind(node, meta)
            if kind == "server":
                want.update(derived.get(nid, []))
            approved = set(node.get("approvedRoutes") or [])
            mine = approved_route_set(cfg.get("panel_approved") or [])
            stale = mine - (want | requested)
            added = want - approved
            target = (approved - stale) | added
            if (
                kind == "server"
                and nid in targets
                and effective_kind({**node, "approvedRoutes": sorted(target)}, meta) != "server"
            ):
                # Сервером ноду делал только снимаемый маршрут, а на нее ведут
                # правила доступа: став устройством, она молча выпала бы из них.
                await settings_store.set_node_meta(session, nid, kind="server")
                meta[nid] = {**(meta.get(nid) or {}), "kind": "server"}
            if added:
                # Учет пишем до запроса. Если ответ потеряется после записи
                # в Headscale, коллектор всё равно сможет отозвать маршрут.
                await settings_store.set_agent_panel_approved(
                    session, nid, sorted(mine | added)
                )
            if target != approved:
                try:
                    updated = await set_approved_routes(client, nid, sorted(target))
                except HeadscaleError:
                    # учет panel_approved не трогаем: повтор в следующем цикле
                    log.warning("одобрения маршрутов ноды %s не применены", nid, exc_info=True)
                    continue
                kind_changed |= effective_kind(updated, meta) != kind
            if stale:
                await settings_store.set_agent_panel_approved(
                    session, nid, sorted((mine | added) - stale)
                )
        return kind_changed
