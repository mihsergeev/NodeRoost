"""Журнал действий панели + логи headscale + сводка по сети (для меню «Журнал»)."""

import asyncio
import os
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import desc, select

from app import audit, noderefs, settings_store
from app.api.auth import confirm_step_up
from app.api.nodes import _map_node
from app.api.settings import _read_hs_config
from app.backup import list_backups
from app.config import get_settings
from app.deps import CurrentUser, SessionDep
from app.hs_client import get_client
from app.models import AuditLog
from app.schemas import AuditDaysIn, AuditDaysOut, AuditEntryOut, HeadscaleLogsOut, SummaryOut

router = APIRouter(prefix="/logs", tags=["logs"])

HSLOG_FLAG = ".hslogs-request"  # флаг «собери логи headscale» для хостового помощника
HSLOG_FILE = "_hslogs.txt"  # сюда помощник кладёт свежие логи


@router.get("/audit", response_model=list[AuditEntryOut])
async def audit_log(
    _: CurrentUser, session: SessionDep, limit: int = 200
) -> list[AuditEntryOut]:
    """Журнал действий панели (кто/когда/что), свежие сверху."""
    limit = max(1, min(limit, 1000))
    rows = (
        await session.execute(
            select(AuditLog).order_by(desc(AuditLog.ts)).limit(limit)
        )
    ).scalars().all()
    return [
        AuditEntryOut(
            ts=r.ts.isoformat() if r.ts else None,
            username=r.username,
            action=r.action,
            target=r.target,
            detail=r.detail,
        )
        for r in rows
    ]


@router.get("/audit/days", response_model=AuditDaysOut)
async def audit_days(_: CurrentUser, session: SessionDep) -> AuditDaysOut:
    return AuditDaysOut(days=await settings_store.get_audit_days(session, get_settings()))


@router.put("/audit/days", response_model=AuditDaysOut)
async def set_audit_days(
    body: AuditDaysIn, request: Request, user: CurrentUser, session: SessionDep
) -> AuditDaysOut:
    """Срок хранения журнала. Сократить его - значит стереть старые записи, поэтому
    нужен пароль, а меньше месяца не бывает: угнанная сессия так прятала бы следы."""
    if 0 < body.days < settings_store.AUDIT_DAYS_MIN:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Журнал хранится не меньше {settings_store.AUDIT_DAYS_MIN} дней")
    was = await settings_store.get_audit_days(session, get_settings())
    if body.days and (not was or body.days < was):
        await confirm_step_up(session, request, user, body.password, body.otp)
    if body.days != was:
        await settings_store.set_audit_days(session, body.days)
        await audit.record(
            session, user.username, "audit_days", "", f"{body.days} дней" if body.days else "всегда")
    return AuditDaysOut(days=body.days)


@router.get("/headscale", response_model=HeadscaleLogsOut)
async def headscale_logs(_: CurrentUser) -> HeadscaleLogsOut:
    """Логи контейнера headscale. Бэкенд без доступа к Docker, поэтому просит
    хостовый помощник (systemd noderoost-hs-logs) сложить свежие логи в файл."""
    settings = get_settings()
    flag = os.path.join(settings.data_dir, HSLOG_FLAG)
    out = os.path.join(settings.data_dir, HSLOG_FILE)
    req = time.time()
    try:
        Path(flag).touch()
    except OSError:
        pass
    for _i in range(20):  # ждём свежий файл до ~5 c
        await asyncio.sleep(0.25)
        try:
            if os.path.exists(out) and os.path.getmtime(out) >= req - 1:
                text = Path(out).read_text(encoding="utf-8", errors="replace")
                return HeadscaleLogsOut(available=True, text=text[-20000:])
        except OSError:
            pass
    # свежих нет — отдаём что есть (устаревшее) или сообщаем, что помощник не стоит
    if os.path.exists(out):
        text = Path(out).read_text(encoding="utf-8", errors="replace")
        return HeadscaleLogsOut(
            available=True,
            text=text[-20000:],
            note="Логи могут быть устаревшими — хостовый помощник не ответил.",
        )
    return HeadscaleLogsOut(
        available=False,
        note="Логи headscale недоступны: не установлен хостовый помощник "
        "(systemd noderoost-hs-logs.path).",
    )


@router.get("/summary", response_model=SummaryOut)
async def summary(_: CurrentUser, session: SessionDep) -> SummaryOut:
    """Сводка «всё о сети»: версии, статус, DNS/DERP, счётчики, последний бэкап."""
    settings = get_settings()
    out = SummaryOut(
        panel_version=settings.version,
        headscale_url=settings.headscale_server_url,
    )
    cfg = _read_hs_config(settings.headscale_config_path)
    dns = cfg.get("dns") or {}
    ns = dns.get("nameservers") or {}
    global_ns = ns.get("global") if isinstance(ns, dict) else ns if isinstance(ns, list) else []
    out.magic_dns = bool(cfg) and bool(dns.get("magic_dns", True))  # умолчание headscale
    out.base_domain = str(dns.get("base_domain", "") or "")
    out.nameservers = [str(x) for x in (global_ns or [])]
    out.derp_embedded = bool(((cfg.get("derp") or {}).get("server") or {}).get("enabled", False))

    if settings.headscale_api_key:
        client = get_client(settings)
        try:
            out.headscale_ok = await client.ping()
        except Exception:  # noqa: BLE001
            out.headscale_ok = False
        try:
            nodes = await client.get_nodes()
            meta = await settings_store.get_node_meta(session)
            taken = await noderefs.taken_ids(session, nodes)
            mapped = [_map_node(n, meta, None, taken) for n in nodes]
            out.nodes_total = len(mapped)
            out.servers = sum(1 for m in mapped if m.kind == "server")
            out.devices = out.nodes_total - out.servers
            out.online = sum(1 for m in mapped if m.online)
        except Exception:  # noqa: BLE001
            pass
    try:
        bks = list_backups(settings.data_dir)
        if bks:
            out.last_backup = bks[0].get("filename", "")
            out.last_backup_at = bks[0].get("created")
    except Exception:  # noqa: BLE001
        pass
    return out
