"""Общие хелперы для роутеров, работающих с headscale."""

from fastapi import HTTPException, status

from app.hs_client import HeadscaleError


def norm_ts(ts: str | None) -> str | None:
    """headscale отдаёт «нулевое» время как 0001-01-01… — нормализуем в None."""
    if not ts or str(ts).startswith("0001-01-01"):
        return None
    return ts


def require_hs(settings) -> None:
    if not settings.headscale_api_key:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "headscale API-ключ не настроен — задайте NODEROOST_HEADSCALE_API_KEY",
        )


# Ошибки, которые headscale возвращает на НЕВЕРНЫЙ ВВОД, а не на свою поломку.
# Он отдаёт их как 500 с английским текстом внутри, и панель показывала это
# админу дословно: «502 headscale 500: renaming node: "srv.prod" is not a valid
# DNS label…». Переводим в понятный отказ.
_INPUT_ERRORS = (
    ("name is not unique", status.HTTP_409_CONFLICT, "Имя уже занято другой нодой"),
    (
        "not a valid dns label",
        status.HTTP_400_BAD_REQUEST,
        "Недопустимое имя: латинские буквы, цифры и дефис, без точек и подчёркиваний",
    ),
)


def _input_error(exc: HeadscaleError) -> tuple[int, str] | None:
    # API v0 headscale отдаёт стабильный код проблемы и место поля; текст
    # detail там читать программам не советуют.
    code = getattr(exc, "code", None)
    if code == "name_taken":
        return _INPUT_ERRORS[0][1], _INPUT_ERRORS[0][2]
    if code == "invalid_field" and "body.name" in getattr(exc, "fields", []):
        return _INPUT_ERRORS[1][1], _INPUT_ERRORS[1][2]
    low = str(exc).lower()
    for needle, code, human in _INPUT_ERRORS:
        if needle in low:
            return code, human
    return None


async def hs_call(coro, *, not_found: str = ""):
    """Выполняет вызов headscale, превращая HeadscaleError в HTTP-ошибку.

    ``not_found`` - ответ 404 на операцию с одной записью: удаленная нода - не
    поломка headscale, и «502 headscale 404» тут только сбивало с толку. На
    переименование и сброс ключа headscale отвечает о ней кодом 500."""
    try:
        return await coro
    except HeadscaleError as exc:
        if not_found and (
            exc.status_code == 404 or "node no longer exists" in str(exc).lower()
        ):
            raise HTTPException(status.HTTP_404_NOT_FOUND, not_found) from exc
        known = _input_error(exc)
        if known:
            raise HTTPException(*known) from exc
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
