"""Дойдет ли одна нода до другой (или до адреса за нодой) и по какому правилу.

Правила берем из policy_apply.policy_inputs и разворачиваем тем же
aclgen.RuleResolver, что собирает политику: ответ не может разойтись с тем, что
уходит в headscale. Проверяем то, что знает панель, - правила, связь нод и
маршруты. Слушает ли порт сама программа и пускает ли файрвол на машине, отсюда
не видно, и интерфейс об этом говорит.
"""

from __future__ import annotations

import ipaddress

from app import aclgen, exitvia, policy_apply
from app.hs_client import HeadscaleClient, HeadscaleError
from app.nodekind import effective_kind, is_online, node_tags


def _name(node: dict) -> str:
    return str(node.get("givenName") or node.get("name") or node.get("id") or "")


def _covers(ports: str, port: int | None) -> bool:
    if port is None or ports == "*":
        return True
    for part in ports.split(","):
        low, _, high = part.strip().partition("-")
        if low.isdigit() and int(low) <= port <= int(high or low):
            return True
    return False


def _networks(node: dict, field: str) -> set:
    out = set()
    for raw in node.get(field) or []:
        try:
            out.add(ipaddress.ip_network(raw, strict=False))
        except ValueError:
            continue
    return out


def _route_for(nodes: list[dict], ip, reach: list[str] | None = None) -> tuple[list[dict], list[dict]]:
    """(раздают адрес, предлагают без одобрения). headscale раздает сеть, только
    если анонс и одобрение совпали точно, а нод не на связи в маршрутах нет:
    самую точную сеть ищем среди нод на связи, остальные - если других нет.
    reach - только сети, которые задевают правила источника: остальные ему не отданы."""
    active: list[tuple[bool, int, dict]] = []
    pending: list[dict] = []
    for n in nodes:
        offered = {
            net for net in _networks(n, "availableRoutes") if net.prefixlen and ip in net
        }
        served = offered & _networks(n, "approvedRoutes")
        if reach is not None:
            served = {net for net in served if _overlaps(net, reach)}
        if served:
            active.append((is_online(n), max(net.prefixlen for net in served), n))
        elif offered:
            pending.append(n)
    top = max(((online, size) for online, size, _ in active), default=None)
    return [n for online, size, n in active if (online, size) == top], pending


def _overlaps(net, reach: list[str]) -> bool:
    """Отдает ли headscale маршрут в эту сеть тому, чьи правила ведут в reach."""
    for raw in reach:
        try:
            target = ipaddress.ip_network(raw, strict=False)
        except ValueError:
            continue
        if target.version == net.version and target.overlaps(net):
            return True
    return False


def _gives_exit(node: dict, ip) -> bool:
    route = ipaddress.ip_network("0.0.0.0/0" if ip.version == 4 else "::/0")
    return is_online(node) and route in (
        _networks(node, "availableRoutes") & _networks(node, "approvedRoutes")
    )


# Чего нет в autogroup:internet у headscale 0.29 (снято с фильтра шлюза). С
# is_global не совпадает: лабораторная 198.18.0.0/15 для правил - интернет.
_NOT_INTERNET = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16"))
_INTERNET6 = ipaddress.ip_network("2000::/3")


def _internet(addr) -> bool:
    if addr.version == 6:
        return addr in _INTERNET6
    return not any(addr in net for net in _NOT_INTERNET)


async def check(
    session,
    client: HeadscaleClient,
    settings,
    src_id: str,
    dst_id: str,
    dst_ip: str,
    port: int | None,
) -> dict | None:
    """None - ноды нет в списке. verdict: ok | blocked | direct (адрес вне сети,
    правила на него не действуют). problems - почему не дойдет, notes - что
    проверить дополнительно; коды переводит интерфейс."""
    inp = await policy_apply.policy_inputs(session, client)
    if inp is None:
        raise HeadscaleError("headscale вернул пустой список нод")
    by_id = {str(n.get("id", "")): n for n in inp.nodes}
    src = by_id.get(src_id)
    dst = by_id.get(dst_id) if dst_id else None
    if src is None or (dst_id and dst is None):
        return None
    addr = None
    if not dst_id:
        addr = ipaddress.ip_address(dst_ip)
        # адрес ноды в сети - это сама нода, со всеми ее проверками
        dst = next((n for n in inp.nodes if str(addr) in aclgen._ips(n)), None)

    problems: list[dict] = []
    notes: list[dict] = []

    def problem(code: str, name: str = "") -> None:
        problems.append({"code": code, "name": name})

    def note(code: str, name: str = "") -> None:
        notes.append({"code": code, "name": name})

    def result(verdict: str, rules: list[dict], via: str = "") -> dict:
        return {
            "verdict": verdict, "rules": rules, "problems": problems, "notes": notes,
            "via": via, "dst_name": _name(dst) if dst is not None else "",
        }

    if dst is not None and dst is src:
        note("same_node")
        return result("ok", [])

    # --- правила
    if dst is not None:
        targets, target_tags = aclgen._ips(dst), node_tags(dst)
    else:
        targets, target_tags = [str(addr)], []
    sources, source_tags = aclgen._ips(src), node_tags(src)
    resolver = aclgen.RuleResolver(inp.nodes, inp.server_ips, inp.device_ips)

    def hits(selectors: list[str], ips: list[str], tags: list[str]) -> bool:
        return any(
            aclgen.selector_matches(s, ip, tags)
            or (s == "autogroup:internet" and dst is None and _internet(addr))
            for s in selectors for ip in ips
        )

    matched: list[dict] = []
    reach: list[str] = []  # все назначения правил источника
    for origin, rules in (
        ("rule", inp.rules), ("admin", inp.admin_rules), ("direction", inp.route_rules),
    ):
        for r in rules:
            resolved = resolver.resolve(r)
            if resolved is None:
                continue
            if not hits(resolved[0], sources, source_tags):
                continue
            # «Интернет» задевает и сеть с публичным адресом, которую раздает нода
            reach += [
                net for s in resolved[1]
                for net in (("0.0.0.0/0", "::/0") if s == "autogroup:internet" else (s,))
            ]
            if not hits(resolved[1], targets, target_tags):
                continue
            ports = str(r.get("ports") or "*").strip() or "*"
            matched.append({
                "origin": origin, "src": r["src"], "dst": r["dst"], "ports": ports,
                "expires_at": r.get("expires_at") or "", "note": r.get("note") or "",
                "covers": _covers(ports, port),
            })
    matched.sort(key=lambda m: not m["covers"])
    open_exit = False

    # --- адрес за нодой: кто его раздает
    via = ""
    if dst is None:
        if aclgen.touches_mesh(str(addr)):
            problem("mesh_ip_unknown")
            return result("blocked", matched)
        active, pending = _route_for(inp.nodes, addr)
        # Предложенный, но не одобренный маршрут не в счет, если сеть раздает
        # другая нода: туда источник ходит через нее, и решают правила. Пока та
        # не на связи, headscale маршрут не отдает, и источник ходит напрямую.
        serving = [n for n in active if is_online(n)]
        if any(n is src for n in (serving or [*active, *pending])):
            note("own_network", _name(src))
            return result("direct", matched)
        if addr.is_global:
            # Маршрут headscale отдает, только если раздающая нода на связи, а
            # правило источника задевает ее сеть. Иначе публичный адрес для него
            # обычный: он ходит туда мимо сети, и «не дойдет» было бы неправдой.
            # Точную сеть, которую ему не отдали, заменяет более широкая отданная.
            active, _ = _route_for([n for n in inp.nodes if is_online(n)], addr, reach)
            pending = []
        # Одну сеть раздают несколько нод: headscale ведет через одну из них
        # (subnetRoutes). Смотрим самую точную сеть: более широкую может раздавать другая.
        size = max((net.prefixlen for n in active for net in
                    _networks(n, "availableRoutes") & _networks(n, "approvedRoutes")
                    if addr in net and (not addr.is_global or _overlaps(net, reach))), default=0)
        active.sort(key=lambda n: not any(
            addr in net and net.prefixlen == size for net in _networks(n, "subnetRoutes") if net.prefixlen))
        if active:
            via = _name(active[0])
            if not is_online(active[0]):
                problem("router_offline", via)
            note("accept_routes")
            # Раздающая нода - еще и разрешенный источнику шлюз выхода: там ему
            # открыты все порты публичных адресов, что бы ни говорило правило.
            open_exit = _internet(addr) and _gives_exit(active[0], addr) and any(
                set(g["src"]) & set(sources)
                and {aclgen._tag(v) for v in g["via"]} & set(node_tags(active[0]))
                for g in inp.exit_via
            )
            if open_exit and not any(m["covers"] for m in matched):
                note("exit_opens", via)
        elif pending:
            problem("route_pending", _name(pending[0]))
        elif addr.is_global:
            # Раздающей ноды нет, адрес публичный: нода ходит туда сама, мимо
            # сети, либо через свой шлюз выхода. Правила панели тут ни при чем.
            entry = inp.meta.get(src_id) or {}
            gateways = set(exitvia.gateways(inp.meta))
            forced = str(entry.get("force_exit") or "")
            if not forced:
                note("not_in_mesh")
                chosen = [str(i) for i in entry.get("exit_via") or []]
                names = [_name(by_id[i]) for i in chosen if i in gateways and i in by_id]
                if names:
                    note("exit_choice", ", ".join(names))
                return result("direct", matched)
            gateway = by_id.get(forced)
            via = _name(gateway) if gateway else forced
            if not is_online(src):
                problem("src_offline", _name(src))
            if gateway is None or forced not in gateways or not _gives_exit(gateway, addr):
                problem("exit_closed", via)
            else:
                note("exit_forced", via)
            return result("blocked" if problems else "ok", [], via)
        else:
            problem("no_route")

    # --- ноды
    # Правила за занятым id сняты (strip_stale), а выданные роли, «всем серверам»
    # и «любому» действуют и на новую машину: вердикт считаем по ним.
    for n in (src, dst):
        if n is not None and str(n.get("id", "")) in inp.reused:
            note("reused", _name(n))
    if not is_online(src):
        problem("src_offline", _name(src))
    if dst is not None:
        if effective_kind(dst, inp.meta) != "server":
            problem("dst_device", _name(dst))
        if not is_online(dst):
            problem("dst_offline", _name(dst))
    if not open_exit and not any(m["covers"] for m in matched) and not any(p["code"] == "dst_device" for p in problems):
        problem("port_closed" if matched else "no_rule")

    # Политика в headscale могла отстать (он был недоступен, ее поменяли в обход
    # панели): ответ по правилам панели тогда еще не то, что действует в сети.
    generated = await policy_apply.build_policy(session, client, settings, inp.nodes)
    try:
        live = str((await client.get_policy()).get("policy") or "")
    except HeadscaleError as exc:
        if "not found" not in str(exc).lower():
            raise
        live = ""
    if generated is not None and not policy_apply._same_policy(generated, live):
        note("policy_pending")
    return result("blocked" if problems else "ok", matched, via)
