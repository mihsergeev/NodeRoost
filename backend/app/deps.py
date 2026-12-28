import shlex
from typing import Annotated

from fastapi import Depends, HTTPException, Path, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import ratelimit
from app.clientip import client_ip
from app.config import get_settings
from app.db import get_session
from app.models import User
from app.security import decode_access_token

bearer_scheme = HTTPBearer(auto_error=False)

SessionDep = Annotated[AsyncSession, Depends(get_session)]
# Headscale's REST gateway also accepts octal and hex, but panel settings use decimal keys.
NodeIdPath = Annotated[str, Path(pattern=r"^[1-9][0-9]{0,19}$")]


async def get_current_user(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(bearer_scheme)
    ],
    session: SessionDep,
) -> User:
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED, "Недействительный или отсутствующий токен"
    )
    if credentials is None:
        raise unauthorized
    payload = decode_access_token(credentials.credentials, get_settings().jwt_secret)
    if payload is None:
        raise unauthorized
    user = await session.scalar(select(User).where(User.username == payload["sub"]))
    if user is None:
        raise unauthorized
    # токен, выпущенный до смены пароля (иная version), больше не действителен
    if payload.get("ver", 0) != user.token_version:
        raise unauthorized
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def public_rate_limit(request: Request) -> None:
    """Ограничитель для роутов, доступных БЕЗ сессии (по токену в URL).

    Такой роут открыт всему интернету и на каждый запрос лезет в БД за
    настройками — в том числе чтобы понять, что токен неизвестен. Без лимита
    это дешёвый способ нагружать панель, а токены утекают легко: они видны в
    URL, а значит в истории шелла, в логах прокси и на любом скриншоте.
    """
    # По полному адресу, а не по /64: в облаке соседние машины одной подсети
    # делят /64 (AWS VPC, DigitalOcean), и агенты разных узлов упирались бы в
    # общий лимит. Перебор пароля по-прежнему считается по /64 - в auth.py.
    key = client_ip(request)
    at = ratelimit.take(key)
    if at is None:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Слишком много запросов"
        )
    # Ручки агента, проверив токен, переносят это обращение на счетчик токена
    # (api/agent.py, _known). Неизвестный токен остается на счетчике адреса.
    request.state.public_hit = (key, at)


PublicRateLimit = Depends(public_rate_limit)


def from_curl(request: Request) -> bool:
    return request.headers.get("user-agent", "").lower().startswith("curl/")


def told_in_shell(request: Request, *lines: str) -> Response | None:
    """Отказ для «curl -fsSL … | sudo sh» и «irm … | iex», который человек увидит.

    С кодом 404 curl -f тело не показывает, sh получает пустой ввод, и команда
    завершается успешно, ничего не сделав. Поэтому curl отдаем скрипт, который
    объясняет причину и выходит с ошибкой; остальным (None) - обычный 404. А
    PowerShell причину показывает, но внутри JSON и пяти строк о самом себе.
    """
    if "PowerShell/" in request.headers.get("user-agent", ""):
        said = "".join("Write-Host '" + line.replace("'", "''") + "' -ForegroundColor Red\n" for line in lines)
        return Response(said, media_type="text/plain; charset=utf-8")
    if not from_curl(request):
        return None
    said = "".join(f"echo {shlex.quote(line)} >&2\n" for line in lines)
    return Response(f"#!/bin/sh\n{said}exit 1\n", media_type="text/plain; charset=utf-8")
