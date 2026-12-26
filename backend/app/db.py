from collections.abc import AsyncIterator
from pathlib import Path

from fastapi import Request
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


def create_engine_and_factory(
    db_url: str,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    url = make_url(db_url)
    if url.get_backend_name() == "sqlite" and url.database and url.database != ":memory:":
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)
    # Настройки лежат в базе целиком, и при обрыве связи текст ошибки со значениями
    # запроса уносил в журнал закрытый ключ CA, секрет 2FA и токены агентов.
    options = {"hide_parameters": True}
    if url.get_backend_name() == "postgresql":
        # Запрос держит соединение, и пока ждет замок политики или headscale.
        # Пятнадцати по умолчанию не хватало; у Postgres их 100.
        # pre_ping: после перезапуска базы первый запрос по старому соединению
        # отвечал 500.
        options |= {"pool_size": 10, "max_overflow": 30, "pool_pre_ping": True}
        # По умолчанию 60 с: пока база недоступна, каждый запрос панели висел минуту.
        options["connect_args"] = {"timeout": 10}
    engine = create_async_engine(db_url, **options)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, factory


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.session_factory() as session:
        yield session
