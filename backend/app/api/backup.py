import logging
import os

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import FileResponse

from app import audit, autobackup, backup, settings_store
from app.config import get_settings
from app.deps import CurrentUser, SessionDep
from app.api.auth import notify_sensitive, require_step_up
from app.schemas import BackupConfig, BackupFileInfo, BackupRunResult, StepUpIn

log = logging.getLogger("noderoost.backup")

router = APIRouter(prefix="/backup", tags=["backup"])


@router.get("/list", response_model=list[BackupFileInfo])
async def list_backups(_: CurrentUser) -> list[BackupFileInfo]:
    settings = get_settings()
    return [BackupFileInfo(**b) for b in backup.list_backups(settings.data_dir)]


@router.post("/run", response_model=BackupRunResult)
async def run_backup(
    request: Request, user: CurrentUser, session: SessionDep
) -> BackupRunResult:
    settings = get_settings()
    cfg = await settings_store.get_backup_config(session, settings)
    factory = request.app.state.session_factory
    try:
        path, size, problems = await backup.write_backup(factory, settings, cfg["keep"])
    except Exception as exc:  # noqa: BLE001
        # Бэкап не записался — админ должен узнать ПОЧЕМУ. Раньше отсюда уходило
        # голое «500 Internal Server Error»: ни места на диске, ни прав, ни пути.
        # Автобэкап в такой же ситуации шлёт внятный алерт — здесь было молчание.
        log.exception("ручной бэкап не удался")
        await audit.record(
            session, user.username, "backup_run", "", f"ошибка: {type(exc).__name__}"
        )
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            f"Не удалось записать бэкап: {type(exc).__name__}: {exc}. "
            "Проверьте место на диске и каталог data/backups.",
        ) from exc
    await audit.record(
        session, user.username, "backup_run", os.path.basename(path),
        "; ".join(problems) if problems else "ok",
    )
    if problems:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Бэкап не сохранён, self-тест не пройден: " + "; ".join(problems),
        )
    return BackupRunResult(
        filename=os.path.basename(path),
        size=size,
        problems=problems,
    )


# POST с паролем, а не GET: в архиве база headscale, ключ CA и настройки панели,
# то есть полный доступ к сети. Одного токена сессии для этого мало.
@router.post("/file/{name}")
async def download_backup(
    name: str, body: StepUpIn, request: Request, user: CurrentUser, session: SessionDep
) -> Response:
    settings = get_settings()
    if not backup.is_backup_name(name):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Некорректное имя файла")
    d = backup.backups_dir(settings.data_dir)
    path = os.path.join(d, name)
    # анти-traversal: итоговый путь обязан лежать внутри каталога бэкапов
    if os.path.dirname(os.path.abspath(path)) != os.path.abspath(d) or not os.path.isfile(path):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Файл не найден")
    await require_step_up(session, request, user, body.password, body.otp)
    # Пока спрашивали пароль, ротация могла удалить архив: FileResponse ответил
    # бы 500 уже после потраченного кода.
    if not os.path.isfile(path):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Файл не найден")
    await audit.record(session, user.username, "backup_download", name)
    await notify_sensitive(session, request, f"📦 NodeRoost: скачан бэкап {name} («{user.username}»)")
    # Отдаём потоком: архив вместе с базой control-сервера бывает в десятки
    # мегабайт, и читать его целиком в память на каждое скачивание ни к чему.
    return FileResponse(
        path,
        media_type="application/gzip",
        filename=name,
    )


@router.get("/config", response_model=BackupConfig)
async def get_config(_: CurrentUser, session: SessionDep) -> BackupConfig:
    cfg = await settings_store.get_backup_config(session, get_settings())
    return BackupConfig(**cfg)


@router.put("/config", response_model=BackupConfig)
async def set_config(
    body: BackupConfig, user: CurrentUser, session: SessionDep
) -> BackupConfig:
    await settings_store.set_backup_config(session, body.interval_hours, body.keep)
    autobackup.configuration_changed()
    await audit.record(
        session, user.username, "backup_config", "",
        f"interval={body.interval_hours}h keep={body.keep}",
    )
    cfg = await settings_store.get_backup_config(session, get_settings())
    return BackupConfig(**cfg)
