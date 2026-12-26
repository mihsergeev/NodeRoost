"""Генерация HuJSON-политики headscale из визуальных правил панели.

Правило = Источник → Назначение : Порт(ы). Источник/назначение — селектор:
- any  → «*» (кто угодно / куда угодно)
- node → конкретная нода (по id панель резолвит её адреса в тайлнете: IPv4 и IPv6)
(сущности «пользователь» в панели нет: субъект доступа — сама нода/устройство)
- tag  → роль (тег headscale «tag:<роль>») — группа нод с этим тегом

Всё, что не разрешено явным правилом, режется (родной default-deny Tailscale,
как только в политике есть непустой acls). Пустой список правил = запрещено всё.
Для каждого использованного тега эмитим tagOwners (иначе headscale не валидирует
политику); владелец — переданный tag_owner (обычно дефолтный пользователь).
"""

import ipaddress
import json
from functools import lru_cache

# Проверка соединений и сборка политики сверяют каждое назначение с адресами всех
# устройств. Разбор адреса дороже самой сверки, а адреса одни и те же.
_address = lru_cache(maxsize=16384)(ipaddress.ip_address)


def _ipv4(node: dict) -> str | None:
    for ip in node.get("ipAddresses", []) or []:
        if ":" not in ip:  # IPv4 (у IPv6 есть двоеточия)
            return ip
    return None


def _ips(node: dict) -> list[str]:
    """Все адреса ноды в тайлнете: IPv4 и IPv6, в каноническом виде.

    headscale по умолчанию раздает оба (prefixes.v4 и prefixes.v6 в шаблоне
    config.yaml), и MagicDNS отдает на имя ноды и A, и AAAA. Правило только на
    IPv4 открывало ноду наполовину: по IPv6 ее не было видно, хотя правила по
    ролям (тег headscale разворачивает во все адреса) пускали туда и по IPv6.
    """
    out: list[str] = []
    for raw in node.get("ipAddresses", []) or []:
        try:
            ip = str(ipaddress.ip_address(str(raw).strip()))
        except ValueError:
            continue
        if ip not in out:
            out.append(ip)
    return sorted(out, key=lambda a: ":" in a)  # IPv4 первым


def _node_tags(node: dict) -> list[str]:
    """Теги ноды. Импортируем лениво, чтобы не тянуть nodekind в генератор."""
    from app.nodekind import node_tags

    return node_tags(node)


def _tag(value: str) -> str:
    # headscale держит теги только в нижнем регистре, а в старых правилах роль
    # осталась как ввели («Web»)
    v = value.strip().lower()
    return v if v.startswith("tag:") else f"tag:{v}"


# Диапазоны адресов меша. Tailscale требует, чтобы IPv4 тайлнета лежал внутри
# CGNAT 100.64.0.0/10, а IPv6 у клиентов Tailscale - ULA fd7a:115c:a1e0::/48
# (его раздает headscale из шаблона config.yaml).
MESH_RANGE = ipaddress.ip_network("100.64.0.0/10")
MESH_RANGE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")


def _mesh_of(net: ipaddress.IPv4Network | ipaddress.IPv6Network):
    """Диапазон меша той же версии, что и сеть."""
    return MESH_RANGE if net.version == 4 else MESH_RANGE_V6


# Порт правила видимости шлюза выхода (9/discard — заведомо никем не слушается).
# Смысл правила — только показать шлюз в netmap источника, а не дать к нему доступ.
VIS_PORT = "9"

# Владелец всех тегов политики — заведомо ПУСТАЯ группа: теги ставит только панель
# (админским API), и ни одна нода не может присвоить их себе сама. См. пояснение
# в generate_policy, где формируется tagOwners.
TAG_OWNER_GROUP = "group:noderoost-tags"


def touches_mesh(dst: str) -> bool:
    """Адрес или сеть, попадающая в диапазон меша — в ЛЮБОЙ записи, включая /32.

    Для МАРШРУТА (что нода анонсирует) и для НАПРАВЛЕНИЯ («ходить туда-то через
    ноду») это всегда ошибка: ноды меша достижимы напрямую, а маршрут внутрь
    тайлнета означает перехват трафика к соседу. Здесь поблажки для одиночного
    адреса нет и быть не может — именно точечный перехват и опаснее всего.
    """
    try:
        net = ipaddress.ip_network(dst, strict=False)
    except ValueError:
        return False
    return net.overlaps(_mesh_of(net))


def covers_mesh(dst: str, devices: set[str] | None = None) -> bool:
    """Назначение ПРАВИЛА ДОСТУПА, которое пропускать нельзя. Два случая.

    1. Сеть содержит адрес устройства — в любой записи. Сравнение строк тут не
       годится: «100.64.0.3» и «100.64.0.3/32» — разные строки и один адрес.
       Ровно так инвариант изоляции однажды и обошли: голый адрес отбрасывался,
       а тот же адрес с «/32» проезжал мимо обоих фильтров.
    2. Широкая сеть, задевающая меш («0.0.0.0/0» и подобные) — открывает разом
       всё, не совпадая буквально ни с одним адресом.

    Одиночный адрес СЕРВЕРА при этом законная цель, поэтому исключение по длине
    префикса оставлено только для второго случая. Нечисловые селекторы (tag:*,
    autogroup:internet) сюда не попадают — они не разбираются как сеть;
    autogroup:internet остаётся законным выходом наружу, он не включает тайлнет.
    """
    try:
        net = ipaddress.ip_network(dst, strict=False)
    except ValueError:
        return False
    if net.prefixlen == net.max_prefixlen:
        # Обычный случай, без перебора: проверка идет на каждое назначение каждого
        # правила, и перебор всех устройств занимал процессор в больших сетях.
        # Адреса устройств уже в каноническом виде (_ips).
        return str(net.network_address) in (devices or set())
    # Обе версии адресов: устройство с IPv6 в тайлнете так же нельзя открыть
    # сетью «fd7a:115c:a1e0::/64», как IPv4-сетью.
    if any(_address(d) in net for d in (devices or set()) if "/" not in d):
        return True
    return net.prefixlen < net.max_prefixlen and net.overlaps(_mesh_of(net))


def _resolve(sel: dict, by_id: dict[str, list[str]], server_ips: list[str]) -> list[str]:
    """Селектор → список адресов политики (обычно один; servers — все серверы)."""
    kind = sel.get("kind")
    if kind == "any":
        return ["*"]
    if kind == "tag":
        v = (sel.get("value") or "").strip()
        return [_tag(v)] if v else []
    if kind == "servers":
        return list(server_ips)  # все ноды-серверы (по IP)
    if kind == "internet":
        # выход в интернет через exit-node (autogroup:internet = публичный интернет,
        # без тайлнета/приватных сетей). Проверено: headscale 0.29 принимает.
        return ["autogroup:internet"]
    if kind == "cidr":
        # конкретный IP или подсеть (напр. 8.8.8.8, 10.0.0.0/8) — «сайт» пинится
        # в IP на стороне панели (резолвер) и хранится тоже как cidr.
        # IPv6-сети отбрасываем: внешние адреса правил, маршруты и направления
        # панель держит только IPv4 (старые могли сохраниться до того, как
        # резолвер стал v4-only). Адреса самих нод сюда не относятся - их
        # дают селекторы «нода», «роль» и «все серверы».
        v = (sel.get("value") or "").strip()
        if not v:
            return []
        try:
            if ipaddress.ip_network(v, strict=False).version != 4:
                return []
        except ValueError:
            return []
        return [v]
    if kind == "node":
        return list(by_id.get(str(sel.get("value") or "")) or [])  # [] если нода удалена
    return []


def split_dst(entry: str) -> tuple[str, str]:
    """«100.64.0.5:443» -> («100.64.0.5», «443»), «tag:web:*» -> («tag:web», «*»)."""
    host, _, ports = str(entry).rpartition(":")
    return (host, ports) if host else (str(entry), "*")


def selector_matches(selector: str, ip: str, tags: list[str]) -> bool:
    """Подходит ли адрес политики («*», адрес, сеть, тег) ноде с этим адресом и тегами."""
    if selector == "*" or selector == ip or selector in tags:
        return True
    if "/" in selector and ip:
        try:
            return ipaddress.ip_address(ip) in ipaddress.ip_network(selector, strict=False)
        except ValueError:
            return False
    return False


class RuleResolver:
    """Во что превращается правило в политике: (источники, назначения).

    Один на генератор политики и на проверку доступа (accesscheck): второй
    толкователь правил разошелся бы с тем, что на самом деле действует в сети.
    """

    def __init__(self, nodes: list[dict], server_ips: list[str], device_ips: list[str]):
        self.server_ips = list(server_ips)
        self.devices = set(device_ips)
        self.by_id: dict[str, list[str]] = {}
        self.device_tags: set[str] = set()
        for n in nodes:
            ips = _ips(n)
            if ips:
                self.by_id[str(n.get("id", ""))] = ips
            if any(ip in self.devices for ip in ips):
                # тег, висящий на устройстве, нельзя пускать в назначение: headscale
                # развернёт его и в это устройство — снова взаимная видимость
                self.device_tags.update(_node_tags(n))

    def resolve(self, r: dict) -> tuple[list[str], list[str]] | None:
        """None - правило ничего не дает и в политику не попадает."""
        srcs = _resolve(r.get("src") or {}, self.by_id, self.server_ips)
        dsts = _resolve(r.get("dst") or {}, self.by_id, self.server_ips)
        # ИНВАРИАНТ: устройство не бывает назначением — иначе устройства увидят
        # друг друга в netmap (в Tailscale грант делает стороны взаимно видимыми).
        # Фильтруем здесь, а не в UI: так правило не протащить ни через API, ни
        # через «cidr» с tailnet-IP устройства, ни выбором ноды-устройства целью.
        # «*» как назначение тоже опасен (охватывает и устройства) → это «все серверы».
        dsts = [
            d
            for d in dsts
            if d not in self.devices
            and d not in self.device_tags
            and not covers_mesh(d, self.devices)
        ]
        # «Любой» как источник - адреса сети, а не «*»: звездочка включает и чужие
        # подсети, и headscale отдавал их маршруты каждой цели такого правила.
        # Сервер из той же локальной сети уводил ее трафик в туннель и терял
        # соседей.
        if "*" in srcs:
            srcs = [str(MESH_RANGE), str(MESH_RANGE_V6)]
        # Источником «интернет» не бывает: headscale отверг бы политику целиком.
        srcs = [s for s in srcs if s != "autogroup:internet"]
        if "*" in dsts:
            dsts = [d for d in dsts if d != "*"] + list(self.server_ips)
        # Нода сама себе доступ не выдаёт: ACL не фильтрует трафик ноды к
        # собственному адресу, так что правило инертно и остаётся мусором в
        # политике. Проверка здесь, а не только в модалке: через API и через
        # выдачу внутри карточки ноды такое правило раньше проходило.
        #
        # РОЛЬ на саму себя при этом НЕ трогаем: «tag:web → tag:web» означает
        # «серверы этой роли видят друг друга» — законное правило, которое просто
        # ждёт второго участника. Отбросить его значило бы решить за админа.
        if (
            (r.get("src") or {}).get("kind") == "node"
            and (r.get("dst") or {}).get("kind") == "node"
            and srcs == dsts
        ):
            return None
        if not srcs or not dsts:
            return None  # нода удалена / пустой селектор / цель-устройство — пропускаем
        return srcs, dsts


def _merged(rows: list[dict], same: str, joined: str) -> list[dict]:
    """Записи с одинаковым `same` - одной записью, `joined` вместе. Права те же:
    {A→X, B→X} и {A,B→X} разрешают одно и то же."""
    out: dict[tuple, dict] = {}
    for row in rows:
        key = tuple(sorted(row[same]))
        if key not in out:
            out[key] = {**row, joined: []}
        out[key][joined] += row[joined]
    return [{**row, joined: list(dict.fromkeys(row[joined]))} for row in out.values()]


def generate_policy(
    rules: list[dict],
    nodes: list[dict],
    tag_owner: str = "default",
    server_ips: list[str] | None = None,
    device_ips: list[str] | None = None,
    extra_tags: list[str] | None = None,
    exit_via: list[dict] | None = None,
) -> str:
    """rules — список {src, dst, ports}; nodes — сырые ноды headscale;
    server_ips — IP всех нод-серверов (для селектора servers = «все серверы»);
    device_ips — IP всех устройств (они НИКОГДА не могут быть назначением).
    В обоих списках - все адреса нод, IPv4 и IPv6.

    exit_via — правила выхода в интернет через РАЗРЕШЁННЫЕ exit-ноды: список
    {"src": [адреса устройства], "via": [теги шлюзов]}. Эмитятся как grants с полем
    `via` (headscale 0.29): устройство видит в трее и может выходить в интернет
    ТОЛЬКО через ноды с этими тегами. Так «юзеру A можно через ноды 1,2, юзеру B
    только через 1» — headscale фильтрует и видимость, и сам выход по via."""
    resolver = RuleResolver(nodes, server_ips or [], device_ips or [])
    device_tags = resolver.device_tags
    acls: list[dict] = []
    used_tags: set[str] = set()
    for r in rules:
        resolved = resolver.resolve(r)
        if resolved is None:
            continue
        srcs, dsts = resolved
        ports = (r.get("ports") or "*").strip() or "*"
        acls.append(
            {"action": "accept", "src": srcs, "dst": [f"{d}:{ports}" for d in dsts]}
        )
        for s in (*srcs, *dsts):
            if s.startswith("tag:"):
                used_tags.add(s)
    # Теги, которые ЕЩЁ нигде не использованы, тоже надо объявить: headscale
    # отказывается навешивать на ноду тег, отсутствующий в tagOwners политики.
    # Без этого роль невозможно создать в принципе — её не назначить, пока она не
    # в правиле, и не добавить в правило, пока она не назначена.
    for tg in extra_tags or []:
        v = (tg or "").strip()
        if v:
            used_tags.add(_tag(v))
    # grants выхода через разрешённые exit-ноды (via). Каждый via-тег тоже надо
    # объявить в tagOwners, иначе headscale отвергнет политику.
    grants: list[dict] = []
    for g in exit_via or []:
        raw_src = g.get("src")
        src_ips = [str(x) for x in (raw_src if isinstance(raw_src, list) else [raw_src]) if x]
        # ИНВАРИАНТ: шлюзом выхода не может быть устройство. Иначе тег устройства
        # попал бы в назначение (правило видимости ниже) — и устройства увидели бы
        # друг друга, в обход изоляции. Держим в движке: через API ноду можно
        # пометить шлюзом, минуя UI, где галка есть только у серверов.
        vias = [_tag(v) for v in (g.get("via") or []) if v and _tag(v) not in device_tags]
        if not src_ips or not vias:
            continue
        # Все адреса устройства: с одним IPv4 его IPv6-трафик в интернет через
        # шлюз отбрасывался (адрес источника не из правила).
        grants.append(
            {"src": src_ips, "dst": ["autogroup:internet"], "via": vias, "ip": ["*"]}
        )
        # Источник ДОЛЖЕН видеть шлюз в netmap: иначе `tailscale set --exit-node`
        # падает с «no node found in netmap», а в трее шлюз не появляется. Грант
        # `autogroup:internet via tag` видимость пира сам по себе НЕ даёт (это
        # всплыло вживую: не-админ-нода не видела свой шлюз).
        #
        # Порт здесь ЗАВЕДОМО глухой (9/discard), а не «*»: правило нужно ровно для
        # того, чтобы шлюз появился в netmap и поднялся туннель, — сам выход в
        # интернет разрешает грант выше. С «*» разрешение «выходить в интернет»
        # тихо давало бы ещё и полный доступ к сервисам шлюза (SSH, БД), причём
        # невидимый в «Доступах»: правило синтетическое и в acl_rules не хранится.
        acls.append(
            {"action": "accept", "src": src_ips, "dst": [f"{v}:{VIS_PORT}" for v in vias]}
        )
        used_tags.update(vias)
    policy: dict = {}
    if used_tags:
        # Владелец тегов — ПУСТАЯ группа, а не пользователь, которому принадлежат
        # ноды. В модели Tailscale tagOwners = «кто вправе навесить этот тег», и
        # пока владельцем был `<default_user>@`, любая нода этого пользователя (то
        # есть ЛЮБАЯ нода тайлнета) могла присвоить себе тег сама, через
        # `tailscale up --advertise-tags`: взять чужую роль с её доступами или
        # выдать себя за шлюз выхода (tag:xgw-*) и принимать чужой интернет-трафик.
        # Группа без участников закрывает это: навесить тег не может НИКТО из нод.
        # Панели это не мешает — она ставит теги админским API (forced tags),
        # который принадлежность к владельцу не проверяет (проверено на 0.29.2).
        policy["groups"] = {TAG_OWNER_GROUP: []}
        policy["tagOwners"] = {t: [TAG_OWNER_GROUP] for t in sorted(used_tags)}
    # Направление «все устройства» дает запись на каждую пару «источник x адрес». В
    # большой сети политика вырастала за 4 МБ, и headscale не принимал уже никакую:
    # ни новые правила, ни снятие истекших.
    policy["acls"] = _merged(_merged(acls, "dst", "src"), "src", "dst")
    if grants:
        policy["grants"] = _merged(grants, "via", "src")
    return json.dumps(policy, indent=2, ensure_ascii=False)
