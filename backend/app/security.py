import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

# bcrypt принимает не больше 72 байт. До 5.0 лишнее молча отбрасывалось, с 5.0
# библиотека бросает ошибку: длинная парольная фраза роняла смену пароля в 500,
# а длинный стартовый пароль - весь старт панели. Длинное сворачиваем в sha256
# (base64, чтобы не было нулевых байтов). Короткие пароли хешируются как
# раньше, поэтому уже сохранённые хеши продолжают работать.
_BCRYPT_MAX = 72


def _prepare(password: str) -> bytes:
    raw = password.encode()
    if len(raw) <= _BCRYPT_MAX:
        return raw
    return base64.b64encode(hashlib.sha256(raw).digest())


def hash_password(password: str) -> str:
    return bcrypt.hashpw(_prepare(password), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(_prepare(password), password_hash.encode())
    except ValueError:
        return False


def create_access_token(
    username: str, secret: str, ttl_minutes: int, token_version: int = 0
) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": username,
        "ver": token_version,
        "iat": now,
        "exp": now + timedelta(minutes=ttl_minutes),
        # Два входа в одну секунду давали одинаковые токены, а подтверждение
        # операций привязано к конкретной сессии (см. create_elevation_token).
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


# Сколько живет подтверждение паролем (см. api/auth.confirm_step_up).
ELEVATION_TTL_SECONDS = 300
# Тип токена подтверждения. Он в aud, а не в своем поле: PyJWT отвергает токен с
# aud там, где его не ждут, и требует aud там, где он задан. Поэтому подтверждение
# не проходит как сессия (в том числе у панели прошлой версии после отката), а
# токен сессии - как подтверждение.
_ELEVATION_AUDIENCE = "noderoost-elevation"


def session_fingerprint(session_token: str) -> str:
    """Отпечаток токена сессии: по нему подтверждение привязано к своей сессии."""
    return hashlib.sha256(session_token.encode()).hexdigest()


def create_elevation_token(
    username: str, secret: str, token_version: int, session_token: str
) -> str:
    """Подтверждение паролем для этой сессии на ELEVATION_TTL_SECONDS."""
    now = datetime.now(timezone.utc)
    payload = {
        "aud": _ELEVATION_AUDIENCE,
        "sub": username,
        "ver": token_version,
        "sid": session_fingerprint(session_token),
        "iat": now,
        "exp": now + timedelta(seconds=ELEVATION_TTL_SECONDS),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def decode_elevation_token(token: str, secret: str) -> dict | None:
    return _decode(token, secret, _ELEVATION_AUDIENCE)


def decode_access_token(token: str, secret: str) -> dict | None:
    """Возвращает payload (sub/ver/…) при валидной подписи и сроке, иначе None."""
    return _decode(token, secret, None)


def _decode(token: str, secret: str, audience: str | None) -> dict | None:
    try:
        payload = jwt.decode(
            token, secret, algorithms=["HS256"], audience=audience,
            options={"verify_iat": False, "require": ["iat", "exp"]},
        )
    except jwt.PyJWTError:
        return None
    # A small backward clock correction must not invalidate a freshly issued
    # token. Apply the tolerance only to iat; PyJWT still checks exp without it.
    issued_at = payload["iat"]
    if type(issued_at) is not int or issued_at > datetime.now(timezone.utc).timestamp() + 2:
        return None
    if not isinstance(payload.get("sub"), str):
        return None
    return payload
