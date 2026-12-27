import asyncio
import json
import logging
import secrets
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api import (
    agent as agent_api,
    alerts as alerts_api,
    auth,
    backup as backup_api,
    enroll,
    health,
    logs as logs_api,
    metrics,
    nodes,
    policy,
    routing as routing_api,
    settings as settings_api,
)
from app import alerts, geoip
from app.access_expiry import access_expiry_loop
from app.autobackup import backup_loop
from app.bootstrap import ensure_admin
from app.collector import collector_loop
from app.config import get_settings
from app.db import create_engine_and_factory
from app.heartbeat import heartbeat_loop
from app.routing import routing_loop


log = logging.getLogger("noderoost.main")

_MAX_BODY = 2 * 1024 * 1024  # байт
# Пути, ответы на которые не кешируются (см. limit_body_size).
_NO_STORE_PREFIXES = ("/api/", "/join/", "/agent/", "/ca/")

_WEAK_SECRETS = {"", "changeme", "dev-insecure-change-me"}
_WEAK_PASSWORDS = {"", "changeme", "admin"}


async def _save_alerts(session_factory) -> None:
    """Алерты, поставленные в очередь после последнего цикла коллектора."""
    try:
        async with asyncio.timeout(5), session_factory() as session:  # Docker ждет 10 секунд
            await alerts.save_unsure(session)
    except Exception:  # noqa: BLE001 - база недоступна, остановке это не помеха
        log.warning("очередь алертов при остановке не сохранена", exc_info=True)


def _enforce_secrets(settings) -> None:
    """Отказываемся стартовать в проде с дефолтными/слабыми секретами.

    В отладке панель не падает (иначе локальный запуск требовал бы возни с
    .env), но дефолтный секрет подписи ВСЁ РАВНО не остаётся: он опубликован в
    исходниках, и с ним кто угодно подписал бы себе админский токен. Вместо
    отказа подставляем случайный на время процесса - после перезапуска сессии
    просто придётся открыть заново.
    """
    weak_secret = settings.jwt_secret in _WEAK_SECRETS or len(settings.jwt_secret) < 32
    weak_password = (
        settings.admin_password in _WEAK_PASSWORDS or len(settings.admin_password) < 8
    )
    if settings.debug:
        if weak_secret:
            settings.jwt_secret = secrets.token_hex(32)
            log.warning(
                "NODEROOST_DEBUG=1 и слабый NODEROOST_JWT_SECRET: подставлен "
                "случайный секрет на время процесса, выданные токены умрут с ним"
            )
        if weak_password:
            log.warning("NODEROOST_DEBUG=1: пароль администратора слабый")
        return
    if weak_secret:
        raise RuntimeError(
            "NODEROOST_JWT_SECRET не задан или слишком слабый — задайте случайный "
            "секрет (openssl rand -hex 32). Панель не запущена в целях безопасности."
        )
    if weak_password:
        raise RuntimeError(
            "NODEROOST_ADMIN_PASSWORD не задан, дефолтный или короче 8 символов — "
            "задайте надёжный пароль. Панель не запущена в целях безопасности."
        )


async def _bad_request_body(_: Request, exc: RequestValidationError) -> Response:
    """422 без присланного значения. Обычный ответ кладет его внутрь, и на
    Infinity, половине суррогатной пары и глубокой вложенности падал с 500."""
    detail = [{k: e[k] for k in ("type", "loc", "msg") if k in e} for e in exc.errors()]
    return Response(
        json.dumps({"detail": detail}), status.HTTP_422_UNPROCESSABLE_CONTENT,
        media_type="application/json",
    )


def create_app() -> FastAPI:
    settings = get_settings()
    engine, session_factory = create_engine_and_factory(settings.db_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        _enforce_secrets(settings)
        await ensure_admin(session_factory, settings)
        # геобаза: греем в потоке, чтобы первый же список нод не ждал разбора
        warm_task = asyncio.create_task(asyncio.to_thread(geoip.preload))
        hb_task = asyncio.create_task(heartbeat_loop(session_factory, settings))
        collector_task = asyncio.create_task(collector_loop(session_factory, settings))
        backup_task = asyncio.create_task(backup_loop(session_factory, settings))
        routing_task = asyncio.create_task(routing_loop(session_factory, settings))
        expiry_task = asyncio.create_task(access_expiry_loop(session_factory, settings))
        yield
        warm_task.cancel()
        hb_task.cancel()
        collector_task.cancel()
        backup_task.cancel()
        routing_task.cancel()
        expiry_task.cancel()
        await _save_alerts(session_factory)
        await engine.dispose()

    # доки/схему API отдаём только в debug — в проде не раскрываем поверхность API
    docs_url = "/api/docs" if settings.debug else None
    openapi_url = "/api/openapi.json" if settings.debug else None
    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        docs_url=docs_url,
        openapi_url=openapi_url,
        lifespan=lifespan,
        # редирект со слешем на конце уводил бы на http://: о TLS знает прокси
        redirect_slashes=False,
    )
    app.add_exception_handler(RequestValidationError, _bad_request_body)
    app.state.engine = engine
    app.state.session_factory = session_factory

    @app.middleware("http")
    async def limit_body_size(request, call_next):
        """Потолок на размер тела запроса.

        Тело читается РАНЬШЕ, чем проверяется токен, поэтому запрос без всякой
        авторизации мог буферизоваться в память целиком. Загрузок через API у
        панели нет, самый большой запрос - политика (ограничена миллионом
        символов), так что двух мегабайт хватает с запасом. Запрос, где длина
        не указана, не отвергаем: поток разбирает уже конкретный обработчик
        (запрос сертификата читает с потолком в 16 КБ).
        """
        raw = request.headers.get("content-length")
        if raw and raw.isdigit() and int(raw) > _MAX_BODY:
            return JSONResponse(
                {"detail": "Запрос слишком большой"},
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        response = await call_next(request)
        # Ответы API - данные сети и бэкапы с ключами. Без явного запрета
        # браузер мог оставить их в HTTP-кеше (архив бэкапа отдается с ETag).
        # Публичные /join/, /agent/ и /ca/ - туда же: скрипт подключения несет
        # ключ регистрации, ответ агенту - токен и маршруты ноды, а промежуточный
        # кеш или прокси не должен держать их и отдавать повторно.
        if request.url.path.startswith(_NO_STORE_PREFIXES):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.include_router(health.router, prefix="/api")
    app.include_router(auth.router, prefix="/api")
    app.include_router(nodes.router, prefix="/api")
    app.include_router(enroll.router, prefix="/api")
    app.include_router(enroll.public_router)
    app.include_router(policy.router, prefix="/api")
    app.include_router(settings_api.router, prefix="/api")
    app.include_router(metrics.router, prefix="/api")
    app.include_router(alerts_api.router, prefix="/api")
    app.include_router(backup_api.router, prefix="/api")
    app.include_router(logs_api.router, prefix="/api")
    app.include_router(agent_api.router, prefix="/api")
    app.include_router(agent_api.public_router)
    app.include_router(routing_api.router, prefix="/api")
    return app


app = create_app()
