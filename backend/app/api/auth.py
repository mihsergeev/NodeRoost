import asyncio
import hmac
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, TypeVar
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Path, Request, Response, status
from fastapi.security.utils import get_authorization_scheme_param
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import alerts, audit, devices, ratelimit, totp
from app.clientip import client_ip
from app.config import get_settings
from app.deps import CurrentUser, SessionDep
from app.models import User
from app.schemas import (
    ElevationOut,
    LoginOptionsOut,
    LoginRequest,
    PasswordChangeRequest,
    StepUpFields,
    StepUpIn,
    TokenResponse,
    TwoFASetupOut,
    TwoFASetupRequest,
    TwoFAStatusOut,
    TrustDaysIn,
    TrustedDevicesOut,
    TwoFAChangeOut,
    TwoFAVerifyRequest,
    UserOut,
)
from app.security import (
    ELEVATION_TTL_SECONDS,
    create_access_token,
    create_elevation_token,
    decode_elevation_token,
    hash_password,
    session_fingerprint,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["auth"])

# фиктивный хэш для сравнения при несуществующем юзере — выравнивает время
# ответа, чтобы по задержке нельзя было перечислять логины
_DUMMY_HASH = hash_password("no-such-user-timing-guard")


def _client_key(request: Request) -> str:
    return client_ip(request)


def _stepup_key(request: Request) -> str:
    # IPv6 - по /64, как у /login: иначе каждый адрес из своей сети давал
    # клиенту новый счётчик.
    return f"stepup:{ratelimit.source_key(_client_key(request))}"


def _reserve_stepup(request: Request, user: User, kind: str) -> tuple[ratelimit.Attempt, ratelimit.Attempt]:
    """Попытка подтверждения: счетчик источника и счетчик учетной записи.

    Подтверждение спрашивают у того, у кого уже есть токен сессии. С одним
    счетчиком по источнику угнанный токен давал перебирать пароль или код с
    каждой /64 своего префикса - как было у кода при входе до счетчика «2fa:».
    """
    src = _reserve_attempt(f"{kind}:{ratelimit.source_key(_client_key(request))}")
    acc = ratelimit.reserve(f"{kind}:user:{user.username}")
    if acc is None:
        src.release()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Слишком много неверных попыток — подождите немного.",
        )
    return src, acc


async def _stepup_failed(
    session: AsyncSession, request: Request, user: User,
    attempts: tuple[ratelimit.Attempt, ratelimit.Attempt], what: str,
) -> None:
    """След перебора при подтверждении: запись в журнал и алерт на блокировке."""
    if not any(a.locks for a in attempts):
        return
    ip = _client_key(request)
    await audit.record(session, user.username, "stepup_lockout", ip, what)
    await alerts.security_alert(
        session, get_settings(),
        f"🚨 NodeRoost: {ratelimit.MAX_FAILURES} неверных попыток ввести {what} "
        f"при подтверждении операции для «{user.username}» (последняя с IP {ip}) — "
        "ввод временно заблокирован. У кого-то есть токен сессии этой учетной записи: "
        "смените пароль.",
    )


def _reserve_attempt(key: str) -> ratelimit.Attempt:
    """Попытка засчитывается неудачей до первого await (см. ratelimit.reserve):
    иначе пачка параллельных запросов проходила проверку блокировки вся сразу."""
    attempt = ratelimit.reserve(key)
    if attempt is None:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Слишком много неверных попыток — подождите немного.",
        )
    return attempt


async def _require_password(
    session: AsyncSession, request: Request, user: User, password: str,
) -> None:
    """Подтверждение текущим паролем перед операцией с доступом в панель.

    Один токен не должен быть достаточным условием: его можно угнать, а срок
    жизни у него длинный. Счётчик отдельный от входного, чтобы подбор пароля
    здесь не был бесплатным.
    """
    attempts = _reserve_stepup(request, user, "stepup")
    try:
        ok = await _verify_password(password, user.password_hash)
    except BaseException:
        for a in attempts:
            a.release()
        raise
    if not ok:
        await _stepup_failed(session, request, user, attempts, "пароль")
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Неверный текущий пароль")
    for a in attempts:
        ratelimit.clear(a.key)


async def require_step_up(
    session: AsyncSession, request: Request, user: User, password: str, otp: str | None,
) -> None:
    """Повторная проверка перед выдачей того, что дает полный доступ без входа:
    архива бэкапа (база headscale, ключ CA, настройки панели) и API-ключа headscale.

    Угнанного токена для этого мало: нужен текущий пароль, а при включенной 2FA и
    одноразовый код - как при смене пароля. Без кода ответ 400 «otp_required»,
    по нему интерфейс показывает поле кода.
    """
    await _require_password(session, request, user, password)
    if not user.totp_enabled:
        return
    if not otp:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "otp_required")
    await _consume_stepup_totp(session, request, user, otp)
    await session.commit()


# Подтверждение на несколько минут (POST /auth/step-up). Отдельный заголовок, а не
# кука: чужая страница его не отправит, и сам собой к запросу он не прикладывается.
ELEVATION_HEADER = "X-Noderoost-Elevation"


def _session_token(request: Request) -> str:
    return get_authorization_scheme_param(request.headers.get("authorization"))[1]


def _elevated(request: Request | None, user: User) -> bool:
    """Есть ли у запроса действующее подтверждение этой же сессии.

    Версия токенов растет при смене пароля, 2FA и выходе, поэтому подтверждение
    умирает вместе с сессией, а отпечаток не дает приложить его к чужой.
    """
    token = request.headers.get(ELEVATION_HEADER, "") if request is not None else ""
    if not token:
        return False
    payload = decode_elevation_token(token, get_settings().jwt_secret)
    return (
        payload is not None
        and payload["sub"] == user.username
        and payload.get("ver") == user.token_version
        and hmac.compare_digest(
            str(payload.get("sid")), session_fingerprint(_session_token(request))
        )
    )


async def confirm_step_up(
    session: AsyncSession, request: Request, user: User, password: str | None, otp: str | None,
) -> None:
    """Подтверждение для операций, которые расширяют доступ в сети.

    Годится либо подтверждение на 5 минут в заголовке (так делает интерфейс: одно
    окно пароля на несколько запросов, хотя код 2FA одноразовый), либо пароль и код
    в теле запроса. Без них ответ 400 «stepup_required»: по этому маркеру интерфейс
    открывает окно подтверждения и повторяет запрос.

    Архив бэкапа, API-ключ, смена пароля и 2FA зовут require_step_up и
    _require_password напрямую: заголовок для них не годится.
    """
    if _elevated(request, user):
        return
    if not password:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "stepup_required")
    await require_step_up(session, request, user, password, otp)


class StepUpNeeded(Exception):
    """Операция расширяет доступ, а подтверждения у запроса еще не проверяли."""


_T = TypeVar("_T")


async def with_step_up(
    session: AsyncSession, request: Request, user: User, creds: StepUpFields,
    op: Callable[[bool], Awaitable[_T]],
) -> _T:
    """Выполнить op, спросив подтверждение, только если она расширяет доступ.

    op(confirmed) берет замок политики, решает по свежему состоянию и, если доступ
    расширяется, а confirmed=False, бросает StepUpNeeded до первой записи. Пароль
    проверяется уже после выхода из-под замков (bcrypt не держит чужие правки), и
    op выполняется заново: решение снова принимается по свежему состоянию.
    """
    try:
        return await op(False)
    except StepUpNeeded:
        pass
    await confirm_step_up(session, request, user, creds.password, creds.otp)
    return await op(True)


async def notify_sensitive(session: AsyncSession, request: Request, text: str) -> None:
    """Алерт о выдаче того, что дает доступ в обход входа (архив, API-ключ) или
    снимает защиту входа. В журнале это и так есть, но журнал владелец открывает
    сам, а угнанной сессией пользуются, пока он не смотрит."""
    await alerts.security_alert(session, get_settings(), f"{text} (IP {_client_key(request)}).")


async def _update_auth_user(
    session: AsyncSession, user: User, *, consume_counter: int | None = None, **values,
) -> bool:
    """Меняем ровно то состояние учётных данных, которое проверил запрос."""
    stmt = update(User).where(
        User.id == user.id,
        User.password_hash == user.password_hash,
        User.token_version == user.token_version,
        User.totp_enabled == user.totp_enabled,
        User.totp_secret == user.totp_secret,
    )
    if consume_counter is not None:
        # Условие должно проверяться в самой БД: два запроса могут прочитать
        # одинаковый старый счётчик. Счётчик не может уменьшиться в этой гонке.
        stmt = stmt.where(User.totp_last_counter < consume_counter)
        values["totp_last_counter"] = consume_counter
    result = await session.execute(stmt.values(**values).execution_options(synchronize_session=False))
    return result.rowcount == 1


async def _consume_totp(session: AsyncSession, user: User, otp: str, **values) -> bool:
    counter = totp.matched_counter(user.totp_secret, otp)
    if counter is None or counter <= user.totp_last_counter:
        return False
    return await _update_auth_user(session, user, consume_counter=counter, **values)


async def _consume_stepup_totp(
    session: AsyncSession, request: Request, user: User, otp: str, **values,
) -> None:
    # Код, которым только что вошли или подтвердили другую операцию, верен, но
    # одноразов. Это не попытка угадать: говорим прямо и не засчитываем неудачей.
    counter = totp.matched_counter(user.totp_secret, otp)
    if counter is not None and counter <= user.totp_last_counter:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Код уже использован — дождитесь следующего",
        )
    # Угадывание кода ограничено отдельно: верный пароль не сбрасывает этот счётчик.
    attempts = _reserve_stepup(request, user, "stepup-otp")
    try:
        ok = await _consume_totp(session, user, otp, **values)
    except BaseException:
        for a in attempts:
            a.release()
        raise
    if not ok:
        await _stepup_failed(session, request, user, attempts, "код 2FA")
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Неверный код")
    for a in attempts:
        ratelimit.clear(a.key)


# bcrypt (cost 12) - это ~0,25 с процессора. В event loop единственного процесса
# каждая попытка входа замораживала весь бэкенд: API, агентов, health. Считаем
# в потоке и не больше двух сразу, чтобы пачка запросов не съела все ядра.
_BCRYPT_SLOTS = asyncio.Semaphore(2)


async def _verify_password(password: str, password_hash: str) -> bool:
    async with _BCRYPT_SLOTS:
        return await asyncio.to_thread(verify_password, password, password_hash)


async def _hash_password(password: str) -> str:
    async with _BCRYPT_SLOTS:
        return await asyncio.to_thread(hash_password, password)


# Алерт о блокировке - не чаще раза в LOCKOUT_ALERT_EVERY секунд на всю панель:
# перебор с сотни адресов давал сотню сообщений, Telegram упирался в лимит, и
# терялись настоящие алерты о падениях. В журнал пишется каждая блокировка.
LOCKOUT_ALERT_EVERY = 600
_last_lockout_alert: float | None = None
_lockouts_unreported = 0


async def _failed_attempt(
    session, settings, attempt: ratelimit.Attempt, ip: str, username: str, action: str
) -> None:
    """Пишет неудачный вход в журнал; на переходе в блокировку — алерт (брутфорс)."""
    global _last_lockout_alert, _lockouts_unreported
    await audit.record(session, username, action, ip)
    if not attempt.locks:
        return
    await audit.record(
        session, username, "login_lockout", attempt.key,
        f"{ratelimit.MAX_FAILURES} неудачных попыток",
    )
    now = time.monotonic()
    if _last_lockout_alert is not None and now - _last_lockout_alert < LOCKOUT_ALERT_EVERY:
        _lockouts_unreported += 1
        return
    _last_lockout_alert = now
    more = (
        f" Еще блокировок с других адресов с прошлого сообщения: {_lockouts_unreported}."
        if _lockouts_unreported else ""
    )
    _lockouts_unreported = 0
    await alerts.security_alert(
        session, settings,
        f"🚨 NodeRoost: {ratelimit.MAX_FAILURES} неудачных попыток входа "
        f"подряд с IP {attempt.key} — вход временно заблокирован.{more}",
    )


def _secure_request(request: Request) -> bool:
    """Пришёл ли запрос по https (панель может стоять и за своим прокси).

    Флаг Secure на куке за http браузер молча игнорирует, и устройство тогда не
    запоминается вовсе - поэтому ставим его по факту, а не всегда.
    """
    if urlparse(get_settings().panel_url).scheme == "https":
        return True
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    return (proto or request.url.scheme) == "https"


def _set_device_cookie(
    request: Request, response: Response, secret: str, max_age: int
) -> None:
    response.set_cookie(
        devices.COOKIE_NAME,
        secret,
        max_age=max_age,
        path=devices.COOKIE_PATH,  # кука нужна только на входе
        httponly=True,  # недоступна скриптам на странице
        samesite="lax",
        secure=_secure_request(request),
    )


@router.get("/login-options", response_model=LoginOptionsOut)
async def login_options(session: SessionDep) -> LoginOptionsOut:
    """Срок доверия устройству - чтобы форма входа знала, предлагать ли галку."""
    return LoginOptionsOut(trust_days=await devices.trust_days(session))


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest, request: Request, response: Response, session: SessionDep
) -> TokenResponse:
    settings = get_settings()
    key = _client_key(request)
    limit_key = ratelimit.source_key(key)
    # Попытка засчитывается неудачей ДО первого await и снимается только при
    # исходе, который неудачей не является: иначе пачка параллельных запросов
    # проходила проверку блокировки вся сразу.
    attempt = ratelimit.reserve(limit_key)
    if attempt is None:
        if ratelimit.note_blocked(limit_key):
            await audit.record(session, body.username, "login_blocked", key, "rate-limited")
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Слишком много попыток входа — подождите несколько минут",
        )
    try:
        user = await session.scalar(select(User).where(User.username == body.username))
        # verify_password вызываем всегда (в т.ч. по фиктивному хэшу), чтобы время
        # ответа не зависело от существования логина
        password_ok = await _verify_password(
            body.password, user.password_hash if user else _DUMMY_HASH
        )
    except BaseException:
        attempt.release()
        raise
    if user is None or not password_ok:
        await _failed_attempt(session, settings, attempt, key, body.username, "login_fail")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Неверный логин или пароль")
    device_token = request.cookies.get(devices.COOKIE_NAME)
    trusted = False
    if user.totp_enabled:
        # Запомненное устройство снимает ВТОРОЙ фактор, а не первый: сюда
        # попадают только с верным паролем, поэтому украденная кука без пароля
        # ничего не даёт.
        try:
            trusted = await devices.check(session, user.username, device_token)
        except BaseException:
            attempt.release()
            raise
        if not trusted:
            # detail — машиночитаемый маркер для фронта (показать поле кода)
            if not body.otp:
                attempt.release()
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "2fa_required")
            # Счетчик кодов на учетную запись, а не только на источник: тот, кто
            # уже знает пароль, перебирал бы код с каждой /64 своего префикса.
            code_attempt = ratelimit.reserve(f"2fa:{user.username}")
            if code_attempt is None:
                attempt.release()
                if ratelimit.note_blocked(f"2fa:{user.username}"):
                    await audit.record(session, user.username, "login_blocked", key, "2fa-limited")
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "Слишком много неверных кодов 2FA — подождите несколько минут",
                )
            # отвергаем неверный код И уже использованный (защита от replay)
            try:
                code_ok = await _consume_totp(session, user, body.otp)
            except BaseException:
                attempt.release()
                code_attempt.release()
                raise
            if not code_ok:
                await _failed_attempt(
                    session, settings, attempt, key, body.username, "login_2fa_fail"
                )
                if code_attempt.locks:
                    await alerts.security_alert(
                        session, settings,
                        f"🚨 NodeRoost: {ratelimit.MAX_FAILURES} неверных кодов 2FA для "
                        f"{user.username} с разных адресов — ввод кода временно "
                        "заблокирован. Пароль этой учетной записи известен постороннему: смените его.",
                    )
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "2fa_invalid")
            code_attempt.release()
    # Просьбу запомнить устройство выполняем только после пройденной 2FA: иначе
    # доверие выдавалось бы тем же знанием пароля, которое оно и подстраховывает.
    if user.totp_enabled and not trusted:
        made = None
        if body.remember:
            made = await devices.remember(
                session, user.username, request.headers.get("user-agent", ""), key,
                commit=False,
            )
        # Счётчик и новое устройство фиксируются вместе, до выдачи токена и audit.
        await session.commit()
        if made is not None:
            secret, max_age = made
            _set_device_cookie(request, response, secret, max_age)
            await audit.record(
                session, user.username, "device_trusted", key,
                devices.label_from_agent(request.headers.get("user-agent", "")),
            )
    ratelimit.clear(limit_key)
    token = create_access_token(
        user.username, settings.jwt_secret, settings.jwt_ttl_minutes,
        user.token_version,
    )
    await audit.record(
        session, user.username, "login_ok", key,
        "без кода, устройство запомнено" if trusted else "",
    )
    return TokenResponse(access_token=token)


@router.post("/step-up", response_model=ElevationOut)
async def step_up(
    body: StepUpIn, request: Request, user: CurrentUser, session: SessionDep
) -> ElevationOut:
    """Пароль (и код 2FA) в обмен на подтверждение операций на 5 минут.

    Проверка та же, что у бэкапа и API-ключа: те же счетчики попыток и то же
    списание одноразового кода. Продлить подтверждение им самим нельзя.
    """
    await require_step_up(session, request, user, body.password, body.otp)
    token = create_elevation_token(
        user.username, get_settings().jwt_secret, user.token_version, _session_token(request),
    )
    await audit.record(session, user.username, "stepup_ok", _client_key(request))
    return ElevationOut(elevation_token=token, expires_in=ELEVATION_TTL_SECONDS)


@router.post("/password", response_model=TokenResponse)
async def change_password(
    body: PasswordChangeRequest, request: Request, user: CurrentUser, session: SessionDep
) -> TokenResponse:
    """Смена пароля из UI: проверяет текущий (и код 2FA, если она включена),
    инвалидирует все старые токены."""
    await _require_password(session, request, user, body.current_password)
    if user.totp_enabled and not body.otp:
        # машиночитаемый маркер для фронта (показать поле кода)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "otp_required")
    version = user.token_version + 1
    new_hash = await _hash_password(body.new_password)
    if user.totp_enabled:
        # Код списывается одноразово вместе со сменой пароля (защита от повтора).
        await _consume_stepup_totp(
            session, request, user, body.otp or "",
            password_hash=new_hash, token_version=version,
        )
    elif not await _update_auth_user(
        session, user, password_hash=new_hash, token_version=version,
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "Учётные данные изменились, повторите запрос")
    # Пароль меняют в том числе когда подозревают, что его узнали. Оставить при
    # этом устройства, которым код 2FA не нужен, - значит оставить дверь, ради
    # закрытия которой всё и затевалось.
    await devices.revoke_all(session, user.username)
    await session.commit()
    await audit.record(session, user.username, "password_change", user.username)
    settings = get_settings()
    await alerts.security_alert(
        session, settings,
        f"🔑 NodeRoost: пароль администратора «{user.username}» изменён "
        f"(IP {_client_key(request)}).",
    )
    token = create_access_token(
        user.username, settings.jwt_secret, settings.jwt_ttl_minutes,
        version,
    )
    return TokenResponse(access_token=token)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request, user: CurrentUser, session: SessionDep) -> None:
    """Выход завершает сессию на сервере, а не только в браузере.

    Раньше кнопка «Выйти» просто стирала токен из localStorage, и снятая до
    этого копия работала ещё до конца срока жизни (12 часов). Поднимаем версию
    токенов: все ранее выданные перестают проходить проверку.
    """
    await session.execute(
        update(User).where(User.id == user.id, User.token_version == user.token_version)
        .values(token_version=User.token_version + 1)
    )
    await session.commit()
    await audit.record(session, user.username, "logout", user.username, _client_key(request))


@router.get("/devices", response_model=TrustedDevicesOut)
async def trusted_devices(
    request: Request, user: CurrentUser, session: SessionDep
) -> TrustedDevicesOut:
    rows = await devices.listing(session, user.username)
    return TrustedDevicesOut(
        trust_days=await devices.trust_days(session),
        current_id=devices.current_id(rows, request.cookies.get(devices.COOKIE_NAME)),
        devices=rows,
    )


@router.post("/devices/days", response_model=TrustedDevicesOut)
async def set_trust_days(
    body: TrustDaysIn, request: Request, user: CurrentUser, session: SessionDep
) -> TrustedDevicesOut:
    days = await devices.set_trust_days(session, body.days)
    await audit.record(
        session, user.username, "trusted_days", user.username,
        f"{days} дней" if days else "выключено, устройства забыты",
    )
    rows = await devices.listing(session, user.username)
    return TrustedDevicesOut(
        trust_days=days,
        current_id=devices.current_id(rows, request.cookies.get(devices.COOKIE_NAME)),
        devices=rows,
    )


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def forget_device(
    device_id: Annotated[int, Path(ge=1, le=2**31 - 1)], user: CurrentUser, session: SessionDep
) -> None:
    if not await devices.forget(session, user.username, device_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Устройство не найдено")
    await audit.record(session, user.username, "device_forget", str(device_id))


@router.post("/devices/forget-all", status_code=status.HTTP_204_NO_CONTENT)
async def forget_all_devices(user: CurrentUser, session: SessionDep) -> None:
    """Забыть все устройства - то, что нажимают с чужого компьютера или после
    потери ноутбука: со следующего входа код спросят везде."""
    count = await devices.forget_all(session, user.username)
    await audit.record(
        session, user.username, "device_forget_all", user.username, f"{count}"
    )


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser) -> User:
    return user


@router.get("/2fa", response_model=TwoFAStatusOut)
async def twofa_status(user: CurrentUser) -> TwoFAStatusOut:
    return TwoFAStatusOut(enabled=user.totp_enabled)


@router.post("/2fa/setup", response_model=TwoFASetupOut)
async def twofa_setup(
    body: TwoFASetupRequest, request: Request, user: CurrentUser, session: SessionDep
) -> TwoFASetupOut:
    await _require_password(session, request, user, body.password)
    if user.totp_enabled:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "2FA уже включена — сначала отключите её",
        )
    secret = totp.random_secret()
    # Новый ожидающий подтверждения секрет имеет свой счётчик.
    if not await _update_auth_user(session, user, totp_secret=secret, totp_last_counter=0):
        raise HTTPException(status.HTTP_409_CONFLICT, "Настройки 2FA изменились, повторите запрос")
    await session.commit()
    await audit.record(session, user.username, "2fa_setup", user.username)
    return TwoFASetupOut(
        secret=secret,
        otpauth_uri=totp.provisioning_uri(secret, user.username),
    )


def _fresh_token(user: User, version: int) -> str:
    settings = get_settings()
    return create_access_token(
        user.username, settings.jwt_secret, settings.jwt_ttl_minutes, version,
    )


@router.post("/2fa/enable", response_model=TwoFAChangeOut)
async def twofa_enable(
    body: TwoFAVerifyRequest, request: Request, user: CurrentUser, session: SessionDep
) -> TwoFAChangeOut:
    await _require_password(session, request, user, body.password)
    if user.totp_enabled:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "2FA уже включена")
    if not user.totp_secret:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Сначала запросите настройку (setup)"
        )
    # Код засчитываем ТАК ЖЕ, как при входе: одноразово. Иначе код, введённый
    # при включении, оставался годным ещё полминуты — и подсмотренный через
    # плечо (или снятый вместе с QR на скриншот) пускал в панель.
    #
    # Версия токенов растет в том же условном UPDATE: 2FA включают в том числе
    # когда подозревают, что сессию увели. Угнанный до этого токен входа с кодом
    # не проходил, и переживать включение ему незачем. Текущая сессия получает
    # новый токен в ответе, как при смене пароля.
    version = user.token_version + 1
    await _consume_stepup_totp(
        session, request, user, body.otp, totp_enabled=True, token_version=version,
    )
    await session.commit()
    await audit.record(session, user.username, "2fa_enable", user.username)
    return TwoFAChangeOut(enabled=True, access_token=_fresh_token(user, version))


@router.post("/2fa/disable", response_model=TwoFAChangeOut)
async def twofa_disable(
    body: TwoFAVerifyRequest, request: Request, user: CurrentUser, session: SessionDep
) -> TwoFAChangeOut:
    await _require_password(session, request, user, body.password)
    if not user.totp_enabled:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "2FA не включена")
    # Остальные сессии завершаются и здесь: снятие второго фактора - то самое
    # изменение защиты входа, после которого старые токены жить не должны.
    version = user.token_version + 1
    await _consume_stepup_totp(
        session, request, user, body.otp, totp_enabled=False, totp_secret="",
        token_version=version,
    )
    # Без 2FA доверять устройству нечему: записи стали бы тихо ждать включения
    # и пропустили бы вход без кода сразу после него.
    await devices.revoke_all(session, user.username)
    await session.commit()
    await audit.record(session, user.username, "2fa_disable", user.username)
    await notify_sensitive(
        session, request, f"🔓 NodeRoost: двухфакторная аутентификация «{user.username}» отключена",
    )
    return TwoFAChangeOut(enabled=False, access_token=_fresh_token(user, version))
