"""Алерты (Telegram / вебхук): security-события + падение/восстановление нод."""

import html
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import settings_store
from app.alert_http import alert_request
from app.config import Settings
from app.models import NodeStatus
from app.urlguard import telegram_url

log = logging.getLogger("noderoost.alerts")

NL = chr(10)  # перевод строки в тексте алерта

# антидребезг: сколько подряд циклов нода наблюдалась офлайн, пока её статус ещё
# подтверждён онлайн (сбрасывается при онлайне/подтверждении падения)
_down_streak: dict[str, int] = {}

# Самоконтроль: состояние control-сервера между циклами коллектора.
# None = ещё не наблюдали (первый замер только фиксирует, не будит).
_hs_up: bool | None = None
_hs_fail_streak = 0
_hs_down_since: datetime | None = None  # начало текущей недоступности
_hs_maybe = False  # о падении отправили, а ответа канала не дождались

# Старт процесса панели. Пока панель лежала, агенты не могли отметиться, и
# молчание считаем не раньше этого момента: иначе после любого простоя панели
# дольше agent_silent_minutes все агенты разом «молчали» и будили пачкой.
_STARTED = datetime.now(timezone.utc)

# Часы и time.monotonic() прошлой сверки: по ним виден перевод часов.
_clock: tuple[datetime, float] | None = None
_CLOCK_JUMP = 60  # секунд расхождения


def _lost_track(now: datetime, limit: float) -> bool:
    """Были ли часы переведены (пауза ВМ, NTP, правка руками) или сверки не
    проходили дольше limit секунд: лежала база, и агентам негде было отметиться."""
    global _clock
    mono, prev = time.monotonic(), _clock
    _clock = (now, mono)
    if prev is None:
        return False
    passed = mono - prev[1]
    return passed > limit or abs((now - prev[0]).total_seconds() - passed) > _CLOCK_JUMP


# Сколько имен перечислять в одном сообщении: при массовой аварии полный список
# не влезал в 4096 символов Telegram, и терялось самое важное сообщение.
MAX_NAMES = 30

# Ноды, о молчащем агенте которых уже отчитались. Копия лежит в базе.
_agent_silent: set[str] = set()
# «Молчит» отправили, а ответа канала не дождались: могло дойти.
_agent_maybe: set[str] = set()
_silent_loaded = False


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def alerts_enabled(cfg: dict) -> bool:
    return bool(
        (cfg.get("telegram_token") and cfg.get("telegram_chat"))
        or cfg.get("webhook")
    )


def _tg_html(text: str, link: str) -> str:
    """HTML-версия для Telegram: слово «NodeRoost» → кликабельная ссылка на панель."""
    safe = html.escape(text)
    anchor = f'<a href="{html.escape(link, quote=True)}">NodeRoost</a>'
    return safe.replace("NodeRoost", anchor, 1)


def _redact(text: str, *secrets: str) -> str:
    for s in secrets:
        if s and len(s) >= 8:
            text = text.replace(s, "***")
    return text


def _err_text(exc: Exception, *secrets: str) -> str:
    """Короткое описание ошибки БЕЗ секретов.

    httpx кладёт полный URL запроса в текст HTTPStatusError («... for url
    'https://api.telegram.org/bot<ТОКЕН>/sendMessage'»), а URL вебхука сам по себе
    секрет. Такой текст уходил в ответ /api/alerts/test, в audit_log и в логи
    контейнера — поэтому строим сообщение сами и дополнительно затираем секреты.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        body = _redact((exc.response.text or "").strip(), *secrets)[:200]
        msg = f"HTTP {exc.response.status_code}" + (f": {body}" if body else "")
    else:
        msg = f"{type(exc).__name__}: {exc}"
    return _redact(msg, *secrets)


class Unconfirmed(str):
    """Запрос ушел, а ответа не дождались: канал мог принять сообщение."""


class Maybe(str):
    """То же, но попытки еще не кончились: цикл повторит. О возвращении при этом
    говорим: «офлайн», возможно, уже прочитали."""


# Сколько раз канал принял это сообщение и не ответил вовремя: (канал, ключ текста).
_silent: dict[tuple[str, str], int] = {}
SILENT_TRIES = 3
# Сообщения, которые ждут повтора в своем канале: то, что один канал принял, а этот
# нет, и то, судьба чего неизвестна. Канал, который принимает, но отвечает позже таймаута, и мертвый канал за своим прокси отсюда выглядят одинаково: первый
# получал бы «офлайн» каждую минуту, во втором сообщение пропало бы совсем. Поэтому
# после SILENT_TRIES попыток цикл идет дальше, а сообщение повторяем все реже, пока
# канал не ответит. Копия лежит в базе: перезапуск панели их не теряет.
_unsure: list[dict] = []
RESEND_AFTER = (5 * 60, 20 * 60, 60 * 60, 4 * 60 * 60)
MAX_UNSURE = 50
# Панель пролежала дольше - прежние сообщения уже не новость.
UNSURE_MAX_AGE = timedelta(days=1)
# Что из очереди лежит в базе. None = после старта ее еще не читали.
_stored: str | None = None


def _key(text: str) -> str:
    """Одно и то же сообщение от цикла к циклу отличается только длительностью."""
    return re.sub(r"\d+ (мин|ч)\b", "", text)


def _answered(channel: str) -> None:
    """Канал ответил: прежние сообщения без ответа пора повторить сразу."""
    for known in [k for k in _silent if k[0] == channel]:
        del _silent[known]
    for item in _unsure:
        if item["channel"] == channel:
            item["next"] = 0.0


async def _post(channel: str, cfg: dict, text: str, link: str | None) -> tuple[str, bool]:
    """Одна отправка в один канал: текст ошибки (пусто - принято) и был ли это
    таймаут ответа."""
    token, base = cfg.get("telegram_token") or "", cfg.get("telegram_api") or ""
    url = cfg.get("webhook") or ""
    try:
        if channel == "telegram":
            # базовый адрес Bot API настраиваемый: для регионов, где api.telegram.org
            # заблокирован, можно указать зеркало/прокси (напр. https://api-tg.example.com)
            url = ""
            url = telegram_url(base, token, "sendMessage")
            body: dict = {
                "chat_id": cfg.get("telegram_chat"), "disable_web_page_preview": True,
                "text": _tg_html(text, link) if link else text,
            }
            if link:
                body["parse_mode"] = "HTML"
            response = await alert_request("POST", url, json=body, read_body=True)
        else:
            body = {"text": text}
            if link:
                body["link"] = link
            response = await alert_request("POST", url, json=body)
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001 — алерт не должен ронять цикл
        name = "Telegram" if channel == "telegram" else "Webhook"
        error = f"{name}: {_err_text(exc, token, url, base)}"
        log.warning("алерт не отправлен: %s", error)
        return error, isinstance(exc, httpx.ReadTimeout)
    _answered(channel)
    return "", False


def _channels(cfg: dict) -> list[str]:
    telegram = cfg.get("telegram_token") and cfg.get("telegram_chat")
    return (["telegram"] if telegram else []) + (["webhook"] if cfg.get("webhook") else [])


def _later(channel: str, text: str, link: str | None) -> None:
    """Сообщение для этого канала повторит resend_unsure."""
    now = time.monotonic()
    _unsure.append({"channel": channel, "text": text, "link": link, "sent": now,
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "tries": 0, "next": now + RESEND_AFTER[0]})
    mine = [item for item in _unsure if item["channel"] == channel]
    if len(mine) > MAX_UNSURE:  # предел у каждого канала свой: мертвый не вытеснит чужие
        _unsure.remove(mine[0])


def _forget_item(item: dict) -> None:
    """Пока ждали ответа, сообщение мог вытеснить из очереди предел MAX_UNSURE."""
    _unsure[:] = [other for other in _unsure if other is not item]


async def load_unsure(session: AsyncSession) -> None:
    """Один раз после старта: вернуть в очередь то, что не успели повторить до
    перезапуска. Пробуем сразу, а потраченные попытки помним: иначе панель, которая
    перезапускается по кругу, слала бы одно и то же без конца."""
    global _stored
    if _stored is not None:
        return
    raw = await settings_store.get_alerts_unsent(session)
    now, mono = datetime.now(timezone.utc), time.monotonic()
    back = []
    try:
        for item in json.loads(raw):
            age = now - _aware(datetime.fromisoformat(item["at"]))
            if age > UNSURE_MAX_AGE or not 0 <= int(item["tries"]) < len(RESEND_AFTER):
                continue
            back.append({
                "channel": str(item["channel"]), "text": str(item["text"]), "link": item["link"],
                "at": item["at"], "tries": int(item["tries"]), "next": mono,
                "sent": mono - max(0.0, age.total_seconds()),
            })
    except (ValueError, TypeError, KeyError):
        log.warning("очередь алертов в базе не читается, начинаю новую")
    _unsure[:0] = back
    _stored = raw


async def save_unsure(session: AsyncSession) -> None:
    """Записать очередь в базу, если она изменилась."""
    global _stored
    await load_unsure(session)
    raw = json.dumps(
        [{k: item[k] for k in ("channel", "text", "link", "at", "tries")} for item in _unsure],
        ensure_ascii=False,
    )
    if raw != _stored:
        await settings_store.set_alerts_unsent(session, raw)
        _stored = raw


async def send_alert(
    cfg: dict, text: str, link: str | None = None, *, resend: bool = True, once: bool = False
) -> list[str]:
    """Шлёт текст во все настроенные каналы. link (URL панели) — если задан, в
    Telegram слово «NodeRoost» станет ссылкой (HTML parse mode); вебхуку уходит
    plain text + отдельное поле link. Возвращает список ошибок (пустой = ок).
    resend=False - без повторов: проверка каналов из настроек.

    Вызывающий повторяет сообщение, только если его не принял ни один канал (см.
    all_failed). Когда один принял, а другой отказал, отказавшему повторяем сами.
    once=True - вызывающий не повторяет вовсе: в очередь идет любой отказ."""
    errors: list[str] = []
    missed: list[str] = []
    for channel in _channels(cfg):
        error, timeout = await _post(channel, cfg, text, link)
        if not error:
            continue
        known = (channel, _key(text))
        if not timeout or not resend:
            _silent.pop(known, None)
            errors.append(error)
            missed.append(channel)
            continue
        _silent[known] = _silent.get(known, 0) + 1
        if _silent[known] < SILENT_TRIES:
            errors.append(Maybe(error))
            missed.append(channel)
            continue
        del _silent[known]
        errors.append(Unconfirmed(error))
        _later(channel, text, link)
    if resend and (once or not all_failed(cfg, errors)):
        for channel in missed:
            _silent.pop((channel, _key(text)), None)
            _later(channel, text, link)
    return errors


async def resend_unsure(cfg: dict) -> None:
    """Повторяет сообщения, которые канал не подтвердил (вызывает цикл коллектора)."""
    channels = _channels(cfg)
    _unsure[:] = [item for item in _unsure if item["channel"] in channels]
    for channel in channels:
        for item in [i for i in _unsure if i["channel"] == channel]:
            now = time.monotonic()
            if item["next"] > now:
                continue
            ago = _fmt_minutes(int((now - item["sent"]) // 60))
            error, _ = await _post(
                # Пометка - первой строкой: повтор «офлайн» приходит и после «снова онлайн».
                channel, cfg, f"🔁 Повтор, впервые отправлено {ago} назад:" + NL + item["text"],
                item["link"],
            )
            if error:
                item["tries"] += 1
                if item["tries"] >= len(RESEND_AFTER):
                    _forget_item(item)
                    log.warning("алерт так и не подтвержден каналом, больше не повторяю")
                else:
                    item["next"] = now + RESEND_AFTER[item["tries"]]
                break  # канал молчит - остальные его сообщения ждут следующего раза
            _forget_item(item)


async def maybe_alert(session_factory, settings: Settings, text: str) -> bool:
    """Разовый алерт: открывает свою сессию, шлёт если каналы настроены. Best-effort.

    False - сообщение не принял ни один канал или каналов нет, есть смысл повторить."""
    try:
        async with session_factory() as session:
            cfg = await settings_store.get_alert_config(session, settings)
        return alerts_enabled(cfg) and not all_failed(cfg, await send_alert(cfg, text))
    except Exception:  # noqa: BLE001 — алерт не должен ронять вызывающий цикл
        log.warning("разовый алерт не отправлен", exc_info=True)
        return False


async def security_alert(session: AsyncSession, settings: Settings, text: str) -> None:
    """Шлёт security-событие (брутфорс, смена пароля) во все настроенные каналы.
    Best-effort — не роняет вызывающую операцию."""
    try:
        cfg = await settings_store.get_alert_config(session, settings)
        if alerts_enabled(cfg):
            await send_alert(cfg, text, once=True)
    except Exception:  # noqa: BLE001
        log.warning("security-алерт не отправлен", exc_info=True)


def _names(node_names: list[str]) -> str:
    shown = ", ".join(node_names[:MAX_NAMES])
    rest = len(node_names) - MAX_NAMES
    return shown + (f" и еще {rest}" if rest > 0 else "")


def _maybe_seen(errors: list[str]) -> bool:
    return any(isinstance(e, Maybe) for e in errors)


def all_failed(cfg: dict, errors: list[str]) -> bool:
    """Ни один настроенный канал не принял сообщение (повторять есть смысл).

    Если хоть один канал принял, повтор продублировал бы сообщение в нем: остальным
    его повторит send_alert."""
    if not errors:
        return False
    channels = int(bool(cfg.get("telegram_token") and cfg.get("telegram_chat"))) + int(
        bool(cfg.get("webhook"))
    )
    return channels > 0 and sum(not isinstance(e, Unconfirmed) for e in errors) >= channels


def _plural_ru(n: int, one: str, few: str, many: str) -> str:
    """Русская форма слова по числу: 1 сервер, 2 сервера, 5 серверов."""
    m = abs(n) % 100
    if 11 <= m <= 14:
        return many
    d = m % 10
    if d == 1:
        return one
    if 2 <= d <= 4:
        return few
    return many


def _fmt_minutes(minutes: int) -> str:
    """45 → «45 мин», 130 → «2 ч 10 мин»."""
    minutes = max(0, int(minutes))
    if minutes < 60:
        return f"{minutes} мин"
    h, m = divmod(minutes, 60)
    return f"{h} ч {m} мин" if m else f"{h} ч"


def _fmt_group(
    node_names: list[str], online: bool, *, delay: int = 0,
    minutes: int | None = None,
) -> str:
    """Одно сгруппированное сообщение о падении/восстановлении серверов.
    Слово «NodeRoost» станет ссылкой в send_alert (см. link).

    delay > 0 - алерт ушел не сразу, поэтому в тексте сказано, сколько сервер
    уже лежит (или лежал, для «снова онлайн»): иначе по сообщению кажется, что
    сервер упал только что. minutes - точная длительность для одного сервера."""
    icon = "✅" if online else "🔥"
    verb = "снова онлайн" if online else "офлайн"
    if len(node_names) == 1:
        text = f"{icon} NodeRoost: сервер «{node_names[0]}» {verb}"
        if delay > 0 and minutes is not None:
            text += (f" (был офлайн {_fmt_minutes(minutes)})" if online
                     else f" уже {_fmt_minutes(minutes)}")
        return text
    word = _plural_ru(len(node_names), "сервер", "сервера", "серверов")
    head = f"{icon} NodeRoost: {len(node_names)} {word} {verb}"
    if delay > 0 and not online:
        head += f" дольше {_fmt_minutes(delay)}"
    return head + ": " + _names(node_names)


async def reconcile_selfcheck(
    session: AsyncSession, settings: Settings, ok: bool, *, empty: bool = False
) -> str | None:
    """Самоконтроль панели: алерт, когда control-сервер headscale упал/поднялся.

    Это САМЫЙ важный алерт: пока headscale лежит, коллектор вообще не может
    опрашивать ноды — значит и алертов «нода офлайн» не будет, и молчание легко
    принять за «всё хорошо». Раньше падение только писалось в лог.

    Антидребезг тот же, что у нод (node_down_misses): единичный таймаут при
    рестарте headscale (панель сама его перезапускает при смене DNS/сети) — не
    повод будить. Восстановление сообщаем сразу. Возвращает текст отправленного
    алерта или None.
    """
    global _hs_up, _hs_fail_streak, _hs_down_since, _hs_maybe
    misses = max(1, settings.node_down_misses)
    if _hs_up is None and await settings_store.get_hs_down_sent(session):
        _hs_up = False  # о падении сообщили до перезапуска панели

    if ok:
        _hs_fail_streak = 0
        _hs_down_since = None
        if _hs_up is not False and not _hs_maybe:
            _hs_up = True
            return None
        # был упавшим → восстановился
        text = "🟢 NodeRoost: control-сервер headscale снова доступен"
        cfg = await settings_store.get_alert_config(session, settings)
        if alerts_enabled(cfg):
            errors = await send_alert(cfg, text, settings.panel_url or None)
            if all_failed(cfg, errors):
                return None  # ни один канал не принял - повторим на следующем цикле
        _hs_up, _hs_maybe = True, False
        await settings_store.set_hs_down_sent(session, False)
        return text if alerts_enabled(cfg) else None
    else:
        now = datetime.now(timezone.utc)
        _hs_fail_streak += 1
        if _hs_down_since is None or _hs_down_since > now:  # часы перевели назад
            _hs_down_since = now
        if _hs_up is False or _hs_fail_streak < misses:
            return None  # уже отчитались / ещё дребезг
        cfg = await settings_store.get_alert_config(session, settings)
        # Та же задержка, что у серверов: ночная перезагрузка хоста с панелью
        # поднимает headscale дольше пары циклов, и это не повод будить.
        if _minutes_since(_hs_down_since, now) < int(cfg.get("down_delay_minutes") or 0):
            return None
        if not alerts_enabled(cfg):
            return None  # сообщить некуда: настроят канал - скажем, если еще лежит
        was_up = _hs_up
        _hs_up = False
        text = (
            "🔥 NodeRoost: control-сервер headscale недоступен — ноды не "
            "опрашиваются, статусы устарели"
        )
        if empty:
            text = (
                "🔥 NodeRoost: headscale отвечает, но список нод пуст, хотя ноды были. "
                "Похоже на потерю базы headscale. Статусы и доступы панель пока не трогает"
            )
        errors = await send_alert(cfg, text, settings.panel_url or None)
        if all_failed(cfg, errors):
            # Ни один канал не принял: отметку «отчитались» снимаем, и
            # следующий цикл повторит. Иначе о самом важном падении никто
            # не узнавал, пока headscale не поднимется и не упадет снова.
            _hs_up = was_up
            _hs_maybe = _hs_maybe or _maybe_seen(errors)
            return None
        await settings_store.set_hs_down_sent(session, True)
        return text


async def reconcile_agents(
    session: AsyncSession,
    settings: Settings,
    agents: dict,
    names: dict[str, str],
    online: dict[str, bool],
    muted: set[str] | None = None,
) -> list[str]:
    """Алерт о том, что агент на ноде перестал забирать настройки из панели.

    Зачем отдельный алерт: агент при недоступности панели выходит с кодом 0 и
    ничего не пишет — снаружи это неотличимо от исправной работы. Ровно так один
    из них однажды простоял мёртвым сутки, и заметили это случайно. Единственный
    надёжный признак — давность последнего опроса, панель её и так хранит.

    Алертим ТОЛЬКО тех, кто хоть раз отзывался и потом замолчал: агент, который
    просто не ставили, и так показан в панели как «не установлен» — это не
    инцидент, а незаконченная настройка. Оффлайновые ноды пропускаем: там уже
    сработал алерт о падении ноды, и второе сообщение о том же событии — шум.

    Возвращает id нод, по которым отправлен алерт (для тестов).
    """
    minutes = settings.agent_silent_minutes
    if minutes <= 0:
        return []
    global _STARTED
    now = datetime.now(timezone.utc)
    if _lost_track(now, max(3 * (settings.metrics_interval if settings.metrics_interval > 0 else 60), 30)) or _STARTED > now:
        _STARTED = now  # прежние отметки агентов несравнимы, отсчет с этого момента
    global _silent_loaded
    if not _silent_loaded:
        # О ком уже сообщили до перезапуска: иначе «снова забирает» не приходило.
        _agent_silent.update(await settings_store.get_agents_silent_sent(session))
        _silent_loaded = True
    told = set(_agent_silent)
    try:
        return await _reconcile_agents(session, settings, agents, names, online, muted, now)
    except BaseException:  # панель остановили посреди отправки: лучше повтор, чем потеря
        _agent_silent.clear()
        _agent_silent.update(told)
        raise
    finally:
        if _agent_silent != told:
            await settings_store.set_agents_silent_sent(session, sorted(_agent_silent))


def _forget(nid: str) -> None:
    _agent_silent.discard(nid)
    _agent_maybe.discard(nid)


async def _reconcile_agents(
    session: AsyncSession,
    settings: Settings,
    agents: dict,
    names: dict[str, str],
    online: dict[str, bool],
    muted: set[str] | None,
    now: datetime,
) -> list[str]:
    minutes = settings.agent_silent_minutes
    cfg_alerts = await settings_store.get_alert_config(session, settings)
    # Короткие сбои сети не будят и тут: агент на той стороне провала молчит
    # столько же, сколько длится провал.
    minutes = max(minutes, int(cfg_alerts.get("down_delay_minutes") or 0))
    meta = await settings_store.get_node_meta(session)
    # Нода лежала - молчал и агент. Считаем с ее возвращения, иначе после долгого
    # простоя алерт приходил раньше первого опроса.
    returned = {
        s.node_id: _aware(s.changed_at)
        for s in await session.scalars(select(NodeStatus)) if s.online and s.changed_at
    }
    silent, back = [], []
    for nid, cfg in (agents or {}).items():
        last = _parse_ts(cfg.get("last_poll"))
        if last is None:  # ни разу не отзывался — агента просто не ставили
            _forget(nid)
            continue
        if not cfg.get("last_applied"):  # по токену ходили, но состояние не применяли
            _forget(nid)
            continue
        if nid in (muted or set()):  # «не беспокоить» по этой ноде
            _forget(nid)
            continue
        if nid not in names:  # ноду удалили (в т.ч. мимо панели) — молчать не о ком
            _forget(nid)
            continue
        if not online.get(nid, True):  # нода лежит — про это уже отчитались
            continue
        ahead = last > now  # отметка из будущего: часы перевели назад
        if ahead:
            last = _STARTED
        # пока панель не работала, отметиться было негде - это не молчание агента
        since = max(last, _STARTED, returned.get(nid, _STARTED))
        quiet_min = int((now - since).total_seconds() // 60)
        if quiet_min > minutes:
            if nid not in _agent_silent:
                _agent_silent.add(nid)
                silent.append((nid, names.get(nid, nid), quiet_min))
        elif nid in _agent_silent | _agent_maybe and not ahead and (now - last).total_seconds() // 60 <= minutes:
            # Свежим должен быть сам опрос: нода, вернувшаяся из офлайна, тоже
            # сдвигает since, но агент на ней от этого не ожил.
            _forget(nid)
            back.append((nid, names.get(nid, nid)))

    if not silent and not back:
        return []
    if not alerts_enabled(cfg_alerts):
        # Сообщать некуда: скажем, когда появится канал.
        _agent_silent.difference_update(nid for nid, _, _ in silent)
        return []
    link = settings.panel_url or None
    # Несколько нод сразу - одно сообщение, как у падений серверов: общая причина
    # (сеть, сама панель) иначе превращалась в пачку одинаковых сообщений.
    silent_each: list = silent
    back_each: list = back
    if len(silent) > 1:
        errors = await send_alert(
            cfg_alerts,
            f"🟠 NodeRoost: {len(silent)} {_plural_ru(len(silent), 'агент', 'агента', 'агентов')} не забирают настройки из панели "
            f"дольше {_fmt_minutes(minutes)}: " + _names([n for _, n, _ in silent]) + NL
            + "Сами узлы на связи. Пока так — новые маршруты и режим шлюза выхода "
            "на них не применятся; доступы и соединения работают." + NL
            + "Проверить на сервере: systemctl status noderoost-agent.timer",
            link,
        )
        if all_failed(cfg_alerts, errors):
            # Ни один канал не принял: отметку снимаем, следующий цикл повторит
            # (как у падений серверов). Иначе алерт терялся насовсем.
            _agent_silent.difference_update(nid for nid, _, _ in silent)
            if _maybe_seen(errors):
                _agent_maybe.update(nid for nid, _, _ in silent)
        silent_each = []
    if len(back) > 1:
        errors = await send_alert(
            cfg_alerts,
            f"✅ NodeRoost: {len(back)} {_plural_ru(len(back), 'агент', 'агента', 'агентов')} снова забирают настройки из панели: "
            + _names([n for _, n in back]),
            link,
        )
        if all_failed(cfg_alerts, errors):
            _agent_silent.update(nid for nid, _ in back)  # повторит следующий цикл
        back_each = []
    # Сообщение должно читаться человеком, который открыл телефон и не помнит, что
    # такое агент: сначала ЧТО происходит, потом ЧЕМ это грозит и чем НЕ грозит, в
    # конце — что проверить. Прежний текст («агент молчит, маршруты не доезжают»)
    # понятен только тому, кто и так знает устройство панели.
    for nid, name, quiet_min in silent_each:
        what = "устройство" if (meta.get(nid) or {}).get("kind") == "device" else "сервер"
        errors = await send_alert(
            cfg_alerts,
            f"🟠 NodeRoost: {what} «{name}» не забирает настройки из панели." + NL
            + f"Сам он на связи, а его агент молчит уже {quiet_min} мин "
            "(обычно приходит раз в минуту). Пока так — новые маршруты и режим "
            "шлюза выхода на нём не применятся; доступы и соединения работают." + NL
            + "Проверить на сервере: systemctl status noderoost-agent.timer",
            link,
        )
        if all_failed(cfg_alerts, errors):
            _agent_silent.discard(nid)
            if _maybe_seen(errors):
                _agent_maybe.add(nid)
    for nid, name in back_each:
        what = "устройство" if (meta.get(nid) or {}).get("kind") == "device" else "сервер"
        errors = await send_alert(
            cfg_alerts,
            f"✅ NodeRoost: {what} «{name}» снова забирает настройки из панели",
            link,
        )
        if all_failed(cfg_alerts, errors):
            _agent_silent.add(nid)
    return [name for _, name, _ in silent] + [name for _, name in back]


async def reconcile_nodes(
    session: AsyncSession,
    settings: Settings,
    online_map: dict[str, bool],
    names: dict[str, str],
    kinds: dict[str, str] | None = None,
    muted: set[str] | None = None,
) -> list[tuple[str, bool]]:
    """Сверяет текущий online/offline с сохранённым, шлёт алерты.

    Первое наблюдение ноды статус фиксирует, но не алертит. Падение объявляется
    только после N подряд офлайн-наблюдений (антидребезг); восстановление —
    сразу. Алертим ТОЛЬКО серверы (kind=='server'): пользовательские устройства
    гасят на ночь — это шум. Алерты одного цикла группируем в одно сообщение
    на падение и одно на восстановление, с ссылкой на панель. Возвращает список
    переходов статуса (node_id, online_now) — по всем нодам, для истории/тестов.

    Задержка (down_delay_minutes в настройках алертов): статус в панели меняется
    как раньше, а алерт «офлайн» уходит, только когда сервер пролежал дольше
    задержки. «Снова онлайн» приходит, только если до этого ушел «офлайн»: ночные
    работы на сети с провалами на пару минут больше не будят. При задержке 0
    алерт уходит на том же цикле, что и смена статуса, — как до появления
    настройки.
    """
    now = datetime.now(timezone.utc)
    misses = max(1, settings.node_down_misses)
    known = {s.node_id: s for s in await session.scalars(select(NodeStatus))}
    handled = await settings_store.get_alerted_down(session)
    seeded = handled is None
    if handled is None:
        # Первый запуск с задержкой: серверы, которые уже лежат, считаем
        # отчитанными, иначе после обновления пришла бы пачка старых падений.
        # "sent" - чтобы их «снова онлайн» пришло, как пришло бы до обновления.
        handled = {nid: "sent" for nid, st in known.items() if not st.online}
    before = dict(handled)
    transitions: list[tuple[str, bool]] = []
    statuses: dict[str, NodeStatus] = {}
    down_minutes: dict[str, int] = {}  # сколько лежал сервер, вернувшийся сейчас
    for nid, online in online_map.items():
        prev = known.get(nid)
        name = names.get(nid, nid)
        if prev is None:
            fresh = NodeStatus(node_id=nid, name=name, online=online, changed_at=now)
            session.add(fresh)
            statuses[nid] = fresh
            _down_streak.pop(nid, None)
            if not online:  # впервые увидели уже лежащим — не будим
                # отметку могли перенести с прежнего id (переподключение)
                handled.setdefault(nid, "quiet")
            continue
        statuses[nid] = prev
        prev.name = name  # держим имя актуальным
        if prev.changed_at is not None and _aware(prev.changed_at) > now:
            prev.changed_at = now  # часы перевели назад: иначе алерт ждал бы, пока они догонят
        if online:
            _down_streak.pop(nid, None)
            if not prev.online:
                down_minutes[nid] = _minutes_since(prev.changed_at, now)
                prev.online = True
                prev.changed_at = now
                transitions.append((nid, True))
        elif prev.online:
            _down_streak[nid] = _down_streak.get(nid, 0) + 1
            if _down_streak[nid] >= misses:
                prev.online = False
                prev.changed_at = now
                transitions.append((nid, False))
                _down_streak.pop(nid, None)
    # чистим статусы удалённых нод
    for nid in list(known):
        if nid not in online_map:
            await session.delete(known[nid])
            _down_streak.pop(nid, None)
    # Ждет переподключения - отметку переведет на новый id claim_pending_meta.
    waiting = await settings_store.waiting_ids(session) if handled else set()
    for nid in list(handled):
        if nid not in online_map and nid not in waiting:
            handled.pop(nid)

    cfg = await settings_store.get_alert_config(session, settings)
    enabled = alerts_enabled(cfg)
    delay = int(cfg.get("down_delay_minutes") or 0)
    # только серверы; kind неизвестен (None) → считаем сервером (алертим, безопасно)
    km = kinds or {}
    mt = muted or set()
    down_ids: list[str] = []
    up_ids: list[str] = []
    for nid, online in online_map.items():
        is_server = km.get(nid, "server") == "server"
        if online:
            # «снова онлайн» — только тем, о чьем падении сообщили. "back" -
            # о возвращении уже сообщали, но ни один канал не принял. "sending" -
            # панель остановили во время отправки: дошло ли, неизвестно.
            # До приема каналом держим "back", чтобы остановка не потеряла и это.
            mark = handled.pop(nid, None)
            if mark in ("back", "sending") or (mark == "sent" and nid in down_minutes):
                if is_server and nid not in mt and enabled:
                    handled[nid] = "back"
                    up_ids.append(nid)
            continue
        st = statuses[nid]
        if handled.get(nid) == "back" and not st.online:
            handled[nid] = "sent"  # упала снова раньше, чем дошло «снова онлайн»
        if handled.get(nid, "sending") != "sending" or not is_server:
            continue
        if st.online:
            continue  # падение еще не подтверждено антидребезгом
        if _minutes_since(st.changed_at, now) < delay:
            continue
        # Заглушённая нода ОСТАЁТСЯ под наблюдением: статус в панели меняется,
        # история пишется — молчит только уведомление. Иначе на плановых работах
        # пришлось бы выбирать между шумом и слепотой.
        if nid in mt or not enabled:
            handled[nid] = "quiet"
        else:
            handled[nid] = "sending"
            down_ids.append(nid)
    if seeded or handled != before:  # отметку пишем и в первый раз: без нее
        # следующий цикл снова счел бы все лежащие серверы старыми падениями
        await settings_store.set_alerted_down(session, handled)
    await session.commit()

    base = settings.panel_url or None

    def _link(ids: list[str]) -> str | None:
        """Одна нода в алерте — ведём сразу в её карточку, а не на список.
        Панель ловит #node-<id> при загрузке (frontend/src/App.tsx)."""
        if base and len(ids) == 1:
            return f"{base.rstrip('/')}/#node-{ids[0]}"
        return base

    if down_ids:
        errors = await send_alert(
            cfg,
            _fmt_group(
                [names.get(nid, nid) for nid in down_ids], False, delay=delay,
                minutes=_minutes_since(statuses[down_ids[0]].changed_at, now),
            ),
            _link(down_ids),
        )
        # Ни один канал не принял: снимаем отметку, и следующий цикл повторит.
        # Иначе «офлайн» терялся, а «снова онлайн» потом приходило без него.
        # Не дождались ответа - могло и дойти: "sending" повторит и скажет о возвращении.
        failed, maybe = all_failed(cfg, errors), _maybe_seen(errors)
        for nid in down_ids:
            if not failed:
                handled[nid] = "sent"
            elif maybe or before.get(nid) == "sending":
                handled[nid] = "sending"
            else:
                handled.pop(nid, None)
        await settings_store.set_alerted_down(session, handled)
        await session.commit()
    if up_ids:
        errors = await send_alert(
            cfg,
            _fmt_group(
                [names.get(nid, nid) for nid in up_ids], True, delay=delay,
                minutes=down_minutes.get(up_ids[0]),
            ),
            _link(up_ids),
        )
        if not all_failed(cfg, errors):
            for nid in up_ids:
                handled.pop(nid, None)
            await settings_store.set_alerted_down(session, handled)
            await session.commit()
    return transitions


def _aware(ts: datetime) -> datetime:
    """SQLite в тестах отдает время без пояса."""
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _minutes_since(ts: datetime | None, now: datetime) -> int:
    if ts is None:
        return 0
    return max(0, int((now - _aware(ts)).total_seconds() // 60))
