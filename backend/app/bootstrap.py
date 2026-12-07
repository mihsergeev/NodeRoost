import logging

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import audit, devices
from app.config import Settings
from app.models import User
from app.security import hash_password

log = logging.getLogger("noderoost.bootstrap")


async def ensure_admin(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Заводит админа ТОЛЬКО при первом старте (когда пользователя ещё нет).

    Пароль НЕ пересинхронизируется с .env на каждом запуске — иначе смена пароля
    через UI откатывалась бы при рестарте. Пароль из .env — только начальный;
    дальше меняется через POST /auth/password.

    Break-glass: если NODEROOST_ADMIN_PASSWORD_RESET=1 — сбрасывает пароль на
    admin_password и отключает 2FA (на случай утери пароля И 2FA).
    """
    async with session_factory() as session:
        user = await session.scalar(
            select(User).where(User.username == settings.admin_user)
        )
        if user is None:
            session.add(
                User(
                    username=settings.admin_user,
                    password_hash=hash_password(settings.admin_password),
                )
            )
            await session.commit()
        elif settings.admin_password_reset:
            await session.execute(
                update(User).where(User.id == user.id).values(
                    password_hash=hash_password(settings.admin_password),
                    totp_enabled=False,
                    totp_secret="",
                    totp_last_counter=0,
                    token_version=User.token_version + 1,  # инвалидируем старые токены
                )
            )
            await devices.revoke_all(session, user.username)
            await session.commit()
            # След в журнале панели: забытый в .env флаг сбрасывает пароль и 2FA
            # при каждом старте, в том числе при обычном ops/update.sh.
            await audit.record(
                session, user.username, "admin_reset", user.username,
                "NODEROOST_ADMIN_PASSWORD_RESET: пароль из .env, 2FA выключена",
            )
            log.warning(
                "АВАРИЙНЫЙ СБРОС пароля админа выполнен — удалите "
                "NODEROOST_ADMIN_PASSWORD_RESET из .env и перезапустите"
            )
