import hashlib
import json

from fastapi import APIRouter, HTTPException, Request, status

from app import alerts, audit, settings_store, urlguard
from app.api.auth import StepUpNeeded, with_step_up
from app.config import get_settings
from app.deps import CurrentUser, SessionDep
from app.schemas import AlertConfigIn, AlertConfigOut, AlertTestResult

router = APIRouter(prefix="/alerts", tags=["alerts"])


def mask_secret(value: str) -> str:
    """Токен бота и вебхук наружу - только хвостом.

    В остальном коде секреты уже вычищаются из текстов ошибок и из журнала, а
    эта ручка отдавала их целиком: одного GET хватало, чтобы писать от имени
    бота и читать его сообщения уже без доступа к панели.
    """
    if not value:
        return ""
    tail = value[-4:]
    return f"...{tail}"


def _is_mask(value: str) -> bool:
    return value.strip().startswith("...") and len(value.strip()) <= 7


def mask_userinfo(url: str) -> str:
    """Адрес Bot API без логина и пароля прокси: https://user:pass@host -> https://***@host."""
    head, sep, rest = url.partition("://")
    authority, slash, path = rest.partition("/")
    if not sep or "@" not in authority:
        return url
    return f"{head}://***@{authority.rpartition('@')[2]}{slash}{path}"


def _out(cfg: dict) -> AlertConfigOut:
    out = AlertConfigOut(
        telegram_token=mask_secret(cfg["telegram_token"]),
        telegram_chat=cfg["telegram_chat"],
        telegram_api=mask_userinfo(cfg["telegram_api"]),
        webhook=mask_secret(cfg["webhook"]),
        down_delay_minutes=cfg["down_delay_minutes"],
        enabled=alerts.alerts_enabled(cfg),
    )
    # По тому, что и так отдаем: хеш самих секретов можно было бы подбирать.
    shown = json.dumps(out.model_dump(exclude={"revision"}), sort_keys=True)
    out.revision = hashlib.sha256(shown.encode()).hexdigest()
    return out


_STALE = "Настройки алертов изменили в другом окне. Закройте окно и откройте его заново."


@router.get("", response_model=AlertConfigOut)
async def get_alerts(_: CurrentUser, session: SessionDep) -> AlertConfigOut:
    cfg = await settings_store.get_alert_config(session, get_settings())
    return _out(cfg)


@router.put("", response_model=AlertConfigOut)
async def put_alerts(
    body: AlertConfigIn, request: Request, user: CurrentUser, session: SessionDep
) -> AlertConfigOut:
    """Любое изменение - с паролем: алерты сообщают о входах и правках, и с
    угнанной сессией их первым делом отключили бы или увели на свой адрес."""
    return await with_step_up(
        session, request, user, body,
        lambda confirmed: _put_alerts(body, user, session, confirmed),
    )


def _changes(cur: dict, token: str, webhook: str, body: AlertConfigIn) -> bool:
    """Отличается ли то, что сохранят, от действующего (в том же виде, в каком
    его пишет set_alert_config). «Проверить» в интерфейсе сохраняет форму как
    есть, и на неизмененной пароль не нужен."""
    new = (token.strip(), body.telegram_chat.strip(),
           body.telegram_api.strip().rstrip("/"), webhook.strip())
    old = (cur["telegram_token"].strip(), cur["telegram_chat"].strip(),
           cur["telegram_api"].strip().rstrip("/"), cur["webhook"].strip())
    delay = body.down_delay_minutes
    return new != old or (delay is not None and delay != cur["down_delay_minutes"])


async def _put_alerts(
    body: AlertConfigIn, user: CurrentUser, session: SessionDep, confirmed: bool
) -> AlertConfigOut:
    cur = await settings_store.get_alert_config(session, get_settings())
    # Поле вернулось таким же, каким мы его отдали (маской) - значит его не
    # трогали: подставляем прежнее значение, иначе сохранение любой соседней
    # настройки затирало бы токен тремя точками.
    token_masked = bool(body.telegram_token) and body.telegram_token == mask_secret(
        cur["telegram_token"]
    )
    if "***@" in body.telegram_api and body.telegram_api.strip().rstrip("/") == mask_userinfo(
        cur["telegram_api"]
    ).strip().rstrip("/"):
        body = body.model_copy(update={"telegram_api": cur["telegram_api"]})
    elif "***@" in body.telegram_api:
        # Адрес поменяли, а маска осталась: она ушла бы на прокси вместо логина.
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Введите логин и пароль прокси заново при смене адреса API",
        )
    # Сохраненный токен уходит только на тот адрес Bot API, при котором его
    # ввели. Иначе достаточно сменить адрес на свой сервер и нажать «тест»,
    # чтобы получить токен бота, ни разу его не увидев.
    if token_masked and (body.telegram_api or "").strip().rstrip("/") != (
        cur["telegram_api"] or ""
    ).strip().rstrip("/"):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Введите токен бота заново при смене адреса API",
        )
    token = cur["telegram_token"] if token_masked else body.telegram_token
    webhook = (
        cur["webhook"]
        if body.webhook and body.webhook == mask_secret(cur["webhook"])
        else body.webhook
    )
    if not _changes(cur, token, webhook, body):
        # Не пишем вовсе: запись без пароля могла бы вернуть прежние настройки
        # поверх тех, что сохранили в этот же момент из другой вкладки.
        return _out(cur)
    # Форма открыта до чужой правки. Она вернула бы прежний чат или задержку, а
    # маску прежнего токена панель сохранила бы вместо токена.
    if body.revision and body.revision != _out(cur).revision:
        raise HTTPException(status.HTTP_409_CONFLICT, _STALE)
    if _is_mask(token) or _is_mask(webhook):
        raise HTTPException(status.HTTP_409_CONFLICT, _STALE)
    if not confirmed:
        raise StepUpNeeded
    # адреса, по которым панель пойдёт САМА, — проверяем до сохранения (см. urlguard)
    for field, value in (("Вебхук", webhook), ("Адрес Bot API", body.telegram_api)):
        try:
            await urlguard.check_outbound_url(value)
        except urlguard.UrlNotAllowed as exc:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, f"{field}: {exc}"
            ) from exc
    async with settings_store.write_lock():
        # Пока проверяли адреса, настройки могли сохранить из другого окна.
        if await settings_store.get_alert_config(session, get_settings()) != cur:
            raise HTTPException(status.HTTP_409_CONFLICT, _STALE)
        await settings_store.set_alert_config(
            session,
            token,
            body.telegram_chat,
            webhook,
            telegram_api=body.telegram_api,
            down_delay_minutes=body.down_delay_minutes,
        )
    cfg = await settings_store.get_alert_config(session, get_settings())
    channels = []
    if cfg["telegram_token"] and cfg["telegram_chat"]:
        channels.append("telegram")
    if cfg["webhook"]:
        channels.append("webhook")
    detail = ", ".join(channels) or "выключено"
    if cfg["down_delay_minutes"]:
        detail += f"; задержка {cfg['down_delay_minutes']} мин"
    await audit.record(session, user.username, "alerts_update", "", detail)
    return _out(cfg)


@router.post("/test", response_model=AlertTestResult)
async def test_alerts(user: CurrentUser, session: SessionDep) -> AlertTestResult:
    cfg = await settings_store.get_alert_config(session, get_settings())
    if not alerts.alerts_enabled(cfg):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Каналы алертов не настроены"
        )
    errors = await alerts.send_alert(cfg, "🔔 Тестовый алерт NodeRoost", resend=False)
    await audit.record(
        session, user.username, "alerts_test", "",
        "; ".join(errors) if errors else "ok",
    )
    return AlertTestResult(sent=not errors, errors=errors)
