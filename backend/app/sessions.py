"""Какие открытые соединения к ноде правила больше не разрешают.

Tailscale проверяет правила в начале соединения, поэтому снятый или истекший
доступ не обрывает уже открытую SSH-сессию. Агент ноды раз в минуту присылает,
кто к ней сейчас подключен из сети, а панель отвечает номерами строк, которые
пора оборвать. Первая строка запроса - адреса самой ноды («self ...»), дальше
«адрес клиента, порт ноды, порт клиента».

Правила берем из policy_apply.policy_inputs и разворачиваем тем же
aclgen.RuleResolver, что собирает политику. Любое сомнение (headscale не
отвечает или держит другую политику, список прислала не та нода, адрес не
знаком, строка не разбирается) - соединение не трогаем.
"""

from __future__ import annotations

import asyncio
import ipaddress
import itertools
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app import accesscheck, aclgen, audit, policy_apply
from app.config import Settings
from app.hs_client import HeadscaleClient, HeadscaleError
from app.nodekind import node_tags

log = logging.getLogger("noderoost.sessions")

Conn = tuple[str, int, int]  # адрес клиента, порт ноды, порт клиента

MAX_LINES = 2001
MAX_PER_MINUTE = 5
# Поле журнала вмещает 2000 символов: не поместившееся считаем, а не теряем.
MAX_DETAIL = 1900
# Агент ждет ответа 15 секунд. Не успели - отвечаем пусто и ничего не пишем в
# журнал: обрыва не будет.
TIMEOUT = 10.0
# На каком подряд опросе то же соединение считаем не поддавшимся: первый раз
# просим оборвать, второй - если агент не успел или клиент пришел снова.
FAILED_AFTER = 3
# Сколько соединений одной ноды помним. Список присылает сама нода: без потолка
# взломанная раздувала бы память панели.
MAX_ASKED = 4000

# Что просили оборвать в прошлый раз: {id ноды: {(id клиента, порт): раз подряд}}.
# Журналу нужна одна запись на соединение, а не по записи в минуту. Только в
# памяти: после перезапуска панели запись может повториться один раз.
_asked: dict[str, dict[tuple[str, int], int]] = {}


def _ip(raw: str) -> str:
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return ""


def _port(raw: str) -> int:
    ok = raw.isascii() and raw.isdigit() and len(raw) <= 5
    return int(raw) if ok and 0 < int(raw) < 65536 else 0


def parse(text: str) -> tuple[set[str], dict[int, Conn]]:
    """(адреса ноды, {номер строки с единицы: соединение})."""
    lines = text.splitlines()[:MAX_LINES]
    head = lines[0].split() if lines else []
    if not head or head[0] != "self":
        return set(), {}
    conns: dict[int, Conn] = {}
    for number, line in enumerate(lines[1:], 2):
        parts = line.split()
        if len(parts) != 3:
            continue
        ip, own, peer = _ip(parts[0]), _port(parts[1]), _port(parts[2])
        if ip and own and peer:
            conns[number] = (ip, own, peer)
    return {_ip(x) for x in head[1:]}, conns


def _node(inp: policy_apply.PolicyInputs, node_id: str) -> dict | None:
    return next((n for n in inp.nodes if str(n.get("id", "")) == node_id), None)


def denied(
    inp: policy_apply.PolicyInputs, node_id: str, own: set[str], conns: dict[int, Conn]
) -> dict[int, str]:
    """{номер строки: id клиента} - на что нет ни одного правила."""
    node = _node(inp, node_id)
    # Токен мог остаться на другой машине (клон, новый ключ, занятый id): по
    # правилам этой ноды ее соединения судить нельзя.
    if node is None or node_id in inp.reused or not own or not own <= set(aclgen._ips(node)):
        return {}
    resolver = aclgen.RuleResolver(inp.nodes, inp.server_ips, inp.device_ips)
    rules: list[tuple[list[str], list[str], str]] = []
    for r in inp.rules + inp.admin_rules + inp.route_rules:
        resolved = resolver.resolve(r)
        if resolved:
            rules.append((*resolved, str(r.get("ports") or "*").strip() or "*"))

    def match(selectors: list[str], ips: list[str], tags: list[str]) -> bool:
        return any(aclgen.selector_matches(s, ip, tags) for s in selectors for ip in ips)

    here = (aclgen._ips(node), node_tags(node))
    inbound = [r for r in rules if match(r[1], *here)]
    outbound = [r for r in rules if match(r[0], *here)]
    owner = {ip: n for n in inp.nodes for ip in aclgen._ips(n)}
    # Правила клиента подбираем один раз на адрес, а не на каждое соединение: на
    # двух тысячах строк с одного адреса панель иначе замирала на секунды.
    ports: dict[str, tuple[list[str], list[str]]] = {}
    out: dict[int, str] = {}
    for number, (ip, port, client_port) in conns.items():
        client = owner.get(ip)
        if client is None or client is node:
            continue
        if ip not in ports:
            there = ([ip], node_tags(client))
            ports[ip] = (
                sorted({p for src, _, p in inbound if match(src, *there)}),
                sorted({p for _, dst, p in outbound if match(dst, *there)}),
            )
        allowed, allowed_back = ports[ip]
        if any(accesscheck._covers(p, port) for p in allowed):
            continue
        # Программа может звонить наружу со своего слушаемого порта: такое
        # соединение разрешает правило в обратную сторону.
        if any(accesscheck._covers(p, client_port) for p in allowed_back):
            continue
        out[number] = str(client.get("id", ""))
    return out


async def to_cut(
    session: AsyncSession, client: HeadscaleClient, settings: Settings, node_id: str, text: str
) -> list[int]:
    own, conns = parse(text)
    if not conns:
        return []
    # Соединение с БД не держим, пока отвечает headscale.
    await session.rollback()
    try:
        async with asyncio.timeout(TIMEOUT):
            nodes = await client.get_nodes()
            inp = await policy_apply.policy_inputs(session, client, nodes)
            if inp is None:
                return []
            found = denied(inp, node_id, own, conns)
            if found:
                # Рвем, только если в сети действует ровно эта политика: правила
                # могли как раз меняться, а headscale - не принять новые.
                await session.rollback()
                live = str((await client.get_policy()).get("policy") or "")
                if not policy_apply._same_policy(policy_apply.generate(inp, settings), live):
                    log.info("политика в headscale другая, соединения не обрываем")
                    return []
    except (HeadscaleError, TimeoutError) as exc:
        log.warning("соединения ноды не проверены: %s", str(exc) or "таймаут")
        return []
    owner = {ip: str(n.get("id", "")) for n in inp.nodes for ip in aclgen._ips(n)}
    # Полная порция - не все соединения ноды: остальные придут в следующих.
    seen = {(owner.get(ip, ""), port) for ip, port, _ in conns.values()}
    await _record(
        session, inp, node_id, {(who, conns[i][1]) for i, who in found.items()},
        seen if len(text.splitlines()) >= MAX_LINES else None,
    )
    return sorted(found)


async def _record(
    session: AsyncSession, inp: policy_apply.PolicyInputs, node_id: str, now: set[tuple[str, int]],
    portion: set[tuple[str, int]] | None = None,
) -> None:
    """now - что просим оборвать; portion - что вообще было в присланном, если это
    только часть соединений: о том, чего в ней нет, она ничего не говорит."""
    before = _asked.get(node_id, {})
    times = {key: before.get(key, 0) + 1 for key in now}
    if portion is not None:
        rest = ((key, n) for key, n in before.items() if key not in portion)
        times |= dict(itertools.islice(rest, max(0, MAX_ASKED - len(times))))
    if times:
        _asked[node_id] = times
    else:
        _asked.pop(node_id, None)
    names = {str(n.get("id", "")): accesscheck._name(n) for n in inp.nodes}
    for action, count in (("session_cut", 1), ("session_cut_failed", FAILED_AFTER)):
        rows = sorted(
            f"{names.get(who) or who} → {names.get(node_id) or node_id} : {port}"
            for (who, port), n in times.items() if n == count and (who, port) in now
        )
        if rows:
            await audit.record(session, "panel", action, node_id, _joined(rows))


def _joined(rows: list[str]) -> str:
    size = shown = 0
    for row in rows:
        size += len(row) + 2
        if size > MAX_DETAIL:
            break
        shown += 1
    rest = len(rows) - shown
    return "; ".join(rows[:shown]) + (f" и еще {rest}" if rest else "")
