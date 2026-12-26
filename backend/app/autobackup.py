"""Фоновый автобэкап: периодически пишет архив состояния в data/backups + self-тест."""

import asyncio
import logging
import time

from app import alerts, backup, settings_store
from app.config import Settings

log = logging.getLogger("noderoost.autobackup")

# состояние прошлого автобэкапа — алертим только на переходах ok↔проблема
_last_ok = True
_loaded = False  # прочитана ли отметка прошлого запуска панели из базы
_config_changed = asyncio.Event()
_READ_RETRY = 60  # секунд до повтора, если настройки не прочитались
_START_DELAY = 30


def configuration_changed() -> None:
    _config_changed.set()


async def _wait_for_config(seconds: float) -> None:
    try:
        await asyncio.wait_for(_config_changed.wait(), timeout=seconds)
    except TimeoutError:
        pass


def _last_attempt_from_disk(loop: asyncio.AbstractEventLoop, settings: Settings) -> float | None:
    """Время прошлого бэкапа по самому свежему архиву - в шкале loop.time().

    Без этого после каждого рестарта бэкап делался через 30 с, а ротация
    считает только количество: частые рестарты (обновления, сбои) вымывали
    хорошие старые архивы свежими копиями одного и того же состояния."""
    try:
        mtime = backup.newest_backup_mtime(settings.data_dir)
    except Exception:  # noqa: BLE001 - без этой подсказки работаем как раньше
        log.warning("не удалось прочитать время последнего бэкапа", exc_info=True)
        return None
    if mtime is None:
        return None
    return loop.time() - max(0.0, time.time() - mtime)


async def _report(session_factory, settings: Settings, ok: bool, msg: str = "") -> None:
    """Алерт только на переходах ok↔проблема.

    Переход засчитан, когда сообщение принял хоть один канал: иначе разовый сбой
    Telegram прятал бы отсутствие бэкапов до следующего перехода."""
    global _last_ok, _loaded
    if not _loaded:
        try:
            async with session_factory() as session:
                _last_ok = _last_ok and not await settings_store.get_backup_failed_sent(session)
            _loaded = True
        except Exception:  # noqa: BLE001 - база недоступна: отметку прочтем в другой раз
            log.warning("не прочитана отметка об алерте бэкапа", exc_info=True)
    was = _last_ok
    if ok:
        if not _last_ok:
            _last_ok = await alerts.maybe_alert(
                session_factory, settings,
                "✅ NodeRoost: автобэкап снова проходит (self-тест ок).",
            )
    elif _last_ok:
        log.error("проблема с бэкапом: %s", msg)
        _last_ok = not await alerts.maybe_alert(session_factory, settings, msg)
    if _last_ok != was:
        try:
            async with session_factory() as session:
                await settings_store.set_backup_failed_sent(session, not _last_ok)
        except Exception:  # noqa: BLE001
            log.warning("не записана отметка об алерте бэкапа", exc_info=True)


async def backup_loop(session_factory, settings: Settings) -> None:
    await asyncio.sleep(_START_DELAY)
    loop = asyncio.get_running_loop()
    last_attempt = _last_attempt_from_disk(loop, settings)
    unread = False
    while True:
        _config_changed.clear()
        try:
            try:
                async with session_factory() as session:
                    cfg = await settings_store.get_backup_config(session, settings)
            except Exception as e:  # noqa: BLE001
                # Раньше это уходило во внешний обработчик: час паузы и ни
                # одного алерта - бэкапы молча не делались.
                log.exception("не удалось прочитать настройки автобэкапа")
                if not unread:
                    # Перезапуск базы - не повод для тревоги: повторяем через минуту.
                    unread = True
                    await _wait_for_config(_READ_RETRY)
                    continue
                await _report(
                    session_factory, settings, False,
                    f"❌ NodeRoost: автобэкап НЕ создан — не читаются настройки "
                    f"({type(e).__name__}: {str(e)[:300]}). Проверьте БД и логи backend.",
                )
                await _wait_for_config(3600)
                continue
            unread = False
            interval = cfg["interval_hours"]
            keep = cfg["keep"]
            if interval <= 0:
                last_attempt = None
                await _wait_for_config(3600)
                continue
            if last_attempt is not None:
                delay = last_attempt + interval * 3600 - loop.time()
                if delay > 0:
                    await _wait_for_config(min(delay, 3600))
                    continue

            problems: list[str] = []
            exc: Exception | None = None
            try:
                path, _, problems = await backup.write_backup(
                    session_factory, settings, keep
                )
            except Exception as e:  # noqa: BLE001 — цикл не должен падать
                exc = e
                log.exception("ошибка автобэкапа")

            ok = exc is None and not problems
            if ok:
                log.info("автобэкап записан, self-тест пройден: %s", path)
                await _report(session_factory, settings, True)
            else:
                if exc is not None:
                    msg = (
                        f"❌ NodeRoost: автобэкап НЕ создан — {type(exc).__name__}: "
                        f"{exc}. Проверьте место на диске и логи backend."
                    )
                else:
                    msg = (
                        "⚠️ NodeRoost: бэкап не сохранён, self-тест НЕ пройден — "
                        + "; ".join(problems)
                        + "."
                    )
                await _report(session_factory, settings, False, msg)

            last_attempt = loop.time()
            if not ok:
                # Неудачу повторяем через час, а не через полный интервал: при
                # суточном расписании место освободили утром, а архив появился бы
                # только завтра. Алерт уходит только на смене состояния.
                last_attempt -= max(0, interval * 3600 - 3600)
        except Exception:  # noqa: BLE001
            log.exception("ошибка цикла автобэкапа")
            await _wait_for_config(3600)
