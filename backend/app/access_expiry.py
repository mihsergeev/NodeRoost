"""Снятие доступов с истекшим сроком и предупреждение за сутки до конца.

Отдельный цикл, а не часть коллектора: интервал коллектора настраивается, и при
большом значении доступ жил бы дольше обещанного. Здесь просыпаемся к самому
сроку.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import alerts, audit, policy_apply, ruleterm, settings_store
from app.config import Settings
from app.hs_client import HeadscaleError, get_client

log = logging.getLogger("noderoost.access_expiry")

# Чаще просыпаемся только к самому сроку; новое правило замечаем за этот интервал.
TICK = 30.0
WARN_BEFORE = timedelta(days=1)
# Срок «1 день» считает браузер, его часы могут спешить относительно сервера.
CLOCK_SLACK = timedelta(minutes=10)
# Срок вышел, а headscale все не принимает политику: дольше этого не молчим.
STUCK_AFTER = timedelta(minutes=10)

# О каких сроках уже предупредили: {ключ правила: "wait" | "done"}. В БД, чтобы
# перезапуск панели не присылал предупреждение второй раз.
WARNED_KEY = "acl_expiry_warned"

# Когда headscale впервые не принял снятие. Считаем от первой неудачи, а не от
# срока правила: после простоя панели срок мог выйти давно, а headscale еще
# только поднимается.
_failing_since: datetime | None = None
_stuck_alerted = False


def _names(nodes: list[dict]) -> dict[str, str]:
    return {
        str(n.get("id", "")): str(n.get("givenName") or n.get("name") or "") for n in nodes
    }


async def expire_due(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> int:
    """Снять правила, чей срок прошел. Возвращает, сколько снято.

    Сначала политика, потом список: пока headscale ее не принял, доступ в сети
    еще есть, и правило должно оставаться на виду. Следующий проход повторит.
    """
    global _failing_since, _stuck_alerted
    if not settings.headscale_api_key:
        return 0
    async with session_factory() as session:
        if not any(ruleterm.is_expired(r) for r in await settings_store.get_acl_rules(session)):
            # Просроченное правило могли убрать руками: следующий сбой - уже новый.
            _failing_since, _stuck_alerted = None, False
            return 0
    client = get_client(settings)
    async with policy_apply.write_lock(), session_factory() as session:
        now = ruleterm.now_utc()
        due = [
            r for r in await settings_store.get_acl_rules(session) if ruleterm.is_expired(r, now)
        ]
        if not due:
            return 0
        try:
            names = _names(await client.get_nodes())
            err = await policy_apply.push_policy(session, client, settings)
        except HeadscaleError as exc:
            err = str(exc)
        if not err:
            _failing_since, _stuck_alerted = None, False
            await _drop(session, due, now, names)
            return len(due)
    if _failing_since is None:
        log.warning("доступы с истекшим сроком пока не сняты: %s", err)
        _failing_since = now
    if not _stuck_alerted and now - _failing_since >= STUCK_AFTER:
        _stuck_alerted = await _alert_stuck(session_factory, settings, len(due), err)
    return 0


async def _drop(session: AsyncSession, due: list[dict], now, names: dict[str, str]) -> None:
    async with settings_store.atomic_update(session):
        current = await settings_store.get_acl_rules(session)
        await settings_store.set_acl_rules(session, ruleterm.live(current, now))
    for r in due:
        await audit.record(
            session, "panel", "acl_rule_expired", "", ruleterm.describe(r, names)
        )
    log.info("сняты доступы с истекшим сроком: %d", len(due))


async def _alert_stuck(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, count: int, err: str
) -> bool:
    """False - ни один канал не принял или каналов нет, повторим на следующем проходе."""
    async with session_factory() as session:
        cfg = await settings_store.get_alert_config(session, settings)
    if not alerts.alerts_enabled(cfg):
        return False
    text = (
        f"⚠️ NodeRoost: срок доступа вышел, а снять его не удается (правил: {count}). "
        f"headscale не принимает политику, доступ еще действует.{alerts.NL}{err}"
    )
    return not alerts.all_failed(
        cfg, await alerts.send_alert(cfg, text[:3500], settings.panel_url or None)
    )


def _mark_key(rule: dict) -> str:
    return json.dumps([ruleterm.grants(rule), rule.get("expires_at")], ensure_ascii=False)


async def warn_expiring(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> int:
    """Предупредить о доступах, которым осталось меньше суток.

    Доступ, выданный сразу на сутки или меньше, не предупреждаем: его срок
    только что выбрал сам администратор.
    """
    async with session_factory() as session:
        rules = await settings_store.get_acl_rules(session)
        raw = await settings_store.get_raw(session, WARNED_KEY)
        try:
            before = json.loads(raw) if raw else {}
        except ValueError:
            before = {}
        if not isinstance(before, dict):
            before = {}
        now = ruleterm.now_utc()
        marks: dict[str, str] = {}
        soon: list[tuple[str, dict]] = []
        for r in rules:
            if not r.get("expires_at") or ruleterm.is_expired(r, now):
                continue
            key = _mark_key(r)
            left = ruleterm.expiry(r) - now
            near = left <= WARN_BEFORE
            marks[key] = before.get(key) or (
                "done" if left <= WARN_BEFORE + CLOCK_SLACK else "wait"
            )
            if near and marks[key] == "wait":
                soon.append((key, r))
        if soon:
            cfg = await settings_store.get_alert_config(session, settings)
            # Каналов нет - предупреждение ждет: их могут настроить до срока.
            if alerts.alerts_enabled(cfg):
                try:
                    names = _names(await get_client(settings).get_nodes())
                except HeadscaleError:
                    names = {}
                shown = [ruleterm.describe(r, names) for _, r in soon[:alerts.MAX_NAMES]]
                rest = len(soon) - len(shown)
                text = "⏳ NodeRoost: доступ закончится меньше чем через сутки:" + alerts.NL
                text += alerts.NL.join(f"• {line}" for line in shown)
                text += f"{alerts.NL}и еще {rest}" if rest > 0 else ""
                # предел сообщения Telegram - 4096 символов, заметки длинные
                errors = await alerts.send_alert(cfg, text[:3500], settings.panel_url or None)
                if not alerts.all_failed(cfg, errors):
                    marks.update({key: "done" for key, _ in soon})
        if marks != before:
            await settings_store.set_raw(session, WARNED_KEY, json.dumps(marks, ensure_ascii=False))
        return len(soon)


async def _pause(session_factory: async_sessionmaker[AsyncSession]) -> float:
    """Сколько спать: до ближайшего срока, но не дольше TICK."""
    now = ruleterm.now_utc()
    async with session_factory() as session:
        rules = await settings_store.get_acl_rules(session)
    left = [
        (ruleterm.expiry(r) - now).total_seconds()
        for r in rules if r.get("expires_at") and not ruleterm.is_expired(r, now)
    ]
    return min([TICK, *(max(1.0, s) for s in left)])


async def access_expiry_loop(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    while True:
        pause = TICK
        try:
            await expire_due(session_factory, settings)
            await warn_expiring(session_factory, settings)
            pause = await _pause(session_factory)
        except Exception:  # noqa: BLE001 - цикл не должен падать
            log.exception("ошибка проверки сроков доступа")
        await asyncio.sleep(pause)
