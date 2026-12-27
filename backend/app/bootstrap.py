import logging

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import audit, devices
from app.config import Settings
from app.models import User
from app.security import hash_password

log = logging.getLogger("noderoost.bootstrap")

# Те же границы, что у формы входа (LoginRequest) и колонки users.username:
# с паролем длиннее панель стартовала, но любой вход отвечал 422.
MAX_PASSWORD = 128
MAX_USERNAME = 64


def _check_env_credentials(settings: Settings) -> None:
    if len(settings.admin_user) > MAX_USERNAME:
        raise RuntimeError(
            f"NODEROOST_ADMIN_USER длиннее {MAX_USERNAME} символов — укоротите его."
        )
    if len(settings.admin_password) > MAX_PASSWORD:
        raise RuntimeError(
            f"NODEROOST_ADMIN_PASSWORD длиннее {MAX_PASSWORD} символов: с ним нельзя "
            "будет войти — укоротите его."
        )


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
            _check_env_credentials(settings)
            # Новое имя в NODEROOST_ADMIN_USER не переименовывает прежнюю учетку,
            # а заводит вторую - без 2FA, с паролем из .env. Прежняя остается
            # рабочей со своим паролем: пусть это будет видно, а не тихо.
            others = list(await session.scalars(select(User.username).limit(5)))
            session.add(
                User(
                    username=settings.admin_user,
                    password_hash=hash_password(settings.admin_password),
                )
            )
            await session.commit()
            if others:
                log.warning(
                    "Заведен администратор %r из .env, но в панели уже есть учетные "
                    "записи %s: они продолжают работать со своими паролями",
                    settings.admin_user, ", ".join(others),
                )
                await audit.record(
                    session, settings.admin_user, "admin_bootstrap", settings.admin_user,
                    "есть и другие учетные записи: " + ", ".join(others),
                )
        elif settings.admin_password_reset:
            _check_env_credentials(settings)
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
                "NODEROOST_ADMIN_PASSWORD_RESET из .env и выполните docker compose up -d backend"
            )
