"""Клиент управляющего HTTP-API headscale.

Панель ходит сюда по ВНУТРЕННЕЙ docker-сети (``http://headscale:8080``);
наружу этот API не выставляется. Аутентификация — заголовок
``Authorization: Bearer <api_key>``.

У headscale два API, и клиент умеет оба:

* ``/api/v1`` — REST, на котором панель написана. В 0.29 его отдаёт
  gRPC-gateway; с 0.30 он заморожен (только исправления), а 0.33 его удаляет
  (CHANGELOG headscale 0.30, раздел «/api/v1 is deprecated, and removed in
  0.33»).
* ``/api/headscale/v0`` — новый собственный API headscale, появился в 0.30.
  Списки в нём постраничные, ошибки — ``application/problem+json``, поля нод
  и ключей названы иначе. При этом он объявлен нестабильным: «may change in
  any minor release».

Поэтому по умолчанию (``NODEROOST_HEADSCALE_API=auto``) панель говорит на
``/api/v1``, пока сервер его отдаёт, и переходит на v0, только когда
``/api/v1`` исчез. Явное ``v0`` включает новый API сразу (для проверки на 0.30+),
``v1`` запрещает переход. Ответы v0 приводятся к виду v1 — остальной код панели
читает одни и те же поля при любом API.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx

from app.config import Settings

V1 = "/api/v1"
V0 = "/api/headscale/v0"
API_MODES = ("auto", "v1", "v0")

# Списки v0 отдаёт страницами (по умолчанию 25, максимум 1000).
_PAGE_SIZE = 1000
_MAX_PAGES = 1000
# 0.30 ограничивает частоту запросов (около 100 за 10 с с одного адреса) и
# отвечает 429 с Retry-After. Короткую паузу переждём один раз, длинную - нет:
# вызывающий может держать замок политики.
_MAX_RETRY_AFTER = 5.0

# Базовые адреса, у которых авто-режим уже нашёл /api/v1 удалённым. Клиент
# создаётся на каждый вызов, поэтому знание хранится на уровне модуля.
_v1_gone: set[str] = set()


class HeadscaleError(Exception):
    """Ошибка обращения к headscale (сеть, авторизация, HTTP-статус).

    ``code`` и ``fields`` есть только у ошибок API v0: стабильный код проблемы
    (``name_taken``, ``invalid_field``...) и места невалидных полей
    (``body.name``). Текст ``detail`` headscale программам читать не советует.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        fields: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.fields = list(fields or [])


class _V1Gone(HeadscaleError):
    """/api/v1 на сервере больше нет, а v0 есть: операцию надо повторить в v0."""


def _grpc_status(body: object) -> bool:
    """Ошибка в формате /api/v1: {"code": <int>, "message": "..."}.

    Так отвечает и gRPC-gateway 0.29, и замороженный /api/v1 в 0.30–0.32
    (тело ошибок сохранено как в 0.29). Обычный 404 «нода не найдена» выглядит
    именно так и о пропаже API не говорит.
    """
    return (
        isinstance(body, dict)
        and isinstance(body.get("code"), int)
        and "message" in body
    )


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_ts(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


# --- приведение ответов v0 к виду v1 ---------------------------------------

_V1_REGISTER = {
    "authKey": "REGISTER_METHOD_AUTH_KEY",
    "cli": "REGISTER_METHOD_CLI",
    "oidc": "REGISTER_METHOD_OIDC",
}


def _owner(obj: dict) -> tuple[dict | None, list[str]]:
    owner = obj.get("owner")
    if not isinstance(owner, dict):
        return None, []
    user = owner.get("user") if isinstance(owner.get("user"), dict) else None
    tags = [str(t) for t in owner.get("tags") or []]
    return user, tags


def _v1_user(u: object) -> dict | None:
    """User / OwnerUser из v0 -> User из v1."""
    if not isinstance(u, dict):
        return None
    return {
        "id": str(u.get("id", "")),
        "name": u.get("name", "") or "",
        "displayName": u.get("displayName", "") or "",
        "email": u.get("email", "") or "",
        "createdAt": u.get("created"),
        "provider": u.get("provider", "") or "",
        "providerId": u.get("providerId", "") or "",
        "profilePicUrl": u.get("profilePicUrl", "") or "",
    }


def _v1_node(n: object) -> dict | None:
    """Node из v0 -> Node из v1.

    Главная ловушка: в v1 ``name`` — hostname, а ``givenName`` — имя в сети; в
    v0 ``name`` — имя в сети, а hostname отдельным полем. Владелец в v0 — либо
    пользователь, либо теги (``owner``); одобренные маршруты называются
    enabledRoutes, анонсированные — advertisedRoutes, обслуживаемые —
    servingRoutes. «online» в v0 — connectedToControl.
    """
    if not isinstance(n, dict):
        return None
    user, tags = _owner(n)
    auth = n.get("authKeyId")
    return {
        "id": str(n.get("id", "")),
        "machineKey": n.get("machineKey", "") or "",
        "nodeKey": n.get("nodeKey", "") or "",
        "discoKey": n.get("discoKey", "") or "",
        "ipAddresses": [str(a) for a in n.get("addresses") or []],
        "name": n.get("hostname", "") or "",
        "givenName": n.get("name", "") or "",
        "user": _v1_user(user),
        "lastSeen": n.get("lastSeen"),
        "expiry": n.get("expiry"),
        # Из ключа панели нужен только id: по нему узнаётся нода, пришедшая по
        # выданному панелью ключу, и не сметаются ключи живых нод.
        "preAuthKey": {"id": str(auth)} if auth not in (None, "") else None,
        "createdAt": n.get("created"),
        "registerMethod": _V1_REGISTER.get(
            str(n.get("registerMethod") or ""), "REGISTER_METHOD_UNSPECIFIED"
        ),
        "online": bool(n.get("connectedToControl", False)),
        "ephemeral": bool(n.get("ephemeral", False)),
        "approvedRoutes": [str(r) for r in n.get("enabledRoutes") or []],
        "availableRoutes": [str(r) for r in n.get("advertisedRoutes") or []],
        "subnetRoutes": [str(r) for r in n.get("servingRoutes") or []],
        "tags": tags,
        # Только в v0: то, что сам клиент сообщил о себе.
        "os": n.get("os", "") or "",
        "clientVersion": n.get("clientVersion", "") or "",
    }


def _v1_preauthkey(k: object) -> dict:
    """AuthKey / CreatedAuthKey из v0 -> PreAuthKey из v1."""
    if not isinstance(k, dict):
        return {}
    user, tags = _owner(k)
    prefix = str(k.get("prefix", "") or "")
    return {
        "id": str(k.get("id", "")),
        # Полный ключ есть только в ответе на создание, в списке — маска.
        "key": k.get("key") or (f"hskey-auth-{prefix}-***" if prefix else ""),
        "user": _v1_user(user),
        "reusable": bool(k.get("reusable", False)),
        "ephemeral": bool(k.get("ephemeral", False)),
        "used": bool(k.get("used", False)),
        "expiration": k.get("expiry"),
        "createdAt": k.get("created"),
        "aclTags": tags,
    }


def _masked_api_prefix(prefix: str) -> str:
    """Маска префикса API-ключа, как её показывал /api/v1.

    v0 отдаёт голый идентификатор. /api/v1 показывал «hskey-api-<12>-***» для
    нового формата и «<prefix>***» для старого (apiKeyMaskedPrefix в
    hscontrol/api/v1/apikeys.go). Панель по этой маске узнаёт собственный ключ.
    """
    if not prefix:
        return ""
    if len(prefix) == 12:
        return f"hskey-api-{prefix}-***"
    return f"{prefix}***"


def _v1_apikey(k: object) -> dict:
    """APIKey из v0 -> ApiKey из v1.

    Удаление в v0 отзывает ключ, но запись остаётся (state=revoked) до
    очистки. Для панели это тот же «истёкший» ключ, что оставлял expire в v1:
    срок показываем моментом отзыва, если он раньше срока ключа.
    """
    if not isinstance(k, dict):
        return {}
    expiry = k.get("expiry")
    revoked = k.get("revoked")
    rev_dt, exp_dt = _parse_ts(revoked), _parse_ts(expiry)
    if rev_dt is not None and (exp_dt is None or rev_dt < exp_dt):
        expiry = revoked
    return {
        "id": str(k.get("id", "")),
        "prefix": _masked_api_prefix(str(k.get("prefix", "") or "")),
        "expiration": expiry,
        "createdAt": k.get("created"),
        "lastSeen": k.get("lastSeen"),
    }


def _v1_policy(p: dict, *, require: bool = True) -> dict:
    policy = p.get("policy", "") or ""
    if require and not policy:
        # /api/v1 в database-режиме без политики отвечал 500 «acl policy not
        # found», и вызывающие различают этот случай по тексту. v0 отдаёт
        # пустую строку — превращаем в ту же ошибку.
        raise HeadscaleError("headscale 404: acl policy not found", status_code=404)
    return {"policy": policy, "updatedAt": p.get("updated")}


# Прием политики headscale считает сам, и со шлюзом выхода в сети на сотни нод это
# занимает секунды: общий срок обрывал запрос, headscale политику применял, а
# панель откатывала правку. Все отправки одной правки должны уложиться в
# proxy_read_timeout (frontend/nginx.conf).
POLICY_TIMEOUT = 25.0


class HeadscaleClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout: float = 10.0,
        api: str = "auto",
    ) -> None:
        self._base = base_url.rstrip("/")
        self._key = api_key
        self._timeout = timeout
        api = (api or "auto").strip().lower()
        self._api = api if api in API_MODES else "auto"

    @property
    def configured(self) -> bool:
        return bool(self._base and self._key)

    @property
    def api(self) -> str:
        """Каким API клиент говорит сейчас: "v1" или "v0"."""
        if self._api in ("v1", "v0"):
            return self._api
        return "v0" if self._base in _v1_gone else "v1"

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        return headers

    async def _send(
        self, method: str, url: str, *, limit: float | None = None, **kwargs
    ) -> httpx.Response:
        """Один HTTP-запрос с общим сроком на ВЕСЬ запрос.

        Таймаут httpx действует на каждую фазу отдельно (соединение, запись,
        каждое чтение), и сервер, отдающий ответ по капле, держал бы запрос
        сколь угодно долго. А вызывающий часто держит замок политики, и
        подвисший headscale останавливал бы все правки панели.
        limit - свой срок для запроса, который сам по себе долгий.
        """
        limit = limit or self._timeout
        try:
            async with asyncio.timeout(limit):
                async with httpx.AsyncClient(timeout=limit) as client:
                    return await client.request(
                        method, url, headers=self._headers(), **kwargs
                    )
        except TimeoutError as exc:
            raise HeadscaleError(
                f"headscale недоступен: не ответил за {limit:g} с"
            ) from exc
        except httpx.HTTPError as exc:  # сеть/таймаут/DNS
            # У таймаутов httpx текст пустой, и сообщение обрывалось на
            # двоеточии: «headscale недоступен: » — ни что случилось, ни как
            # долго ждали. Зависший control-сервер выглядит именно так, и это
            # самый частый его отказ: не упал, а перестал отвечать.
            reason = str(exc) or (
                f"не ответил за {limit:g} с"
                if isinstance(exc, httpx.TimeoutException)
                else type(exc).__name__
            )
            raise HeadscaleError(f"headscale недоступен: {reason}") from exc

    async def _v0_available(self) -> bool:
        """Отдаёт ли сервер API v0. /version в нём публичный и ничего не меняет.

        Любой сбой пробы — «нет»: решение о переходе принимается только по
        прямому ответу.
        """
        try:
            resp = await self._send("GET", f"{self._base}{V0}/version")
            data = resp.json() if resp.status_code == 200 else None
        except Exception:  # noqa: BLE001 — проба не должна ронять запрос
            return False
        return isinstance(data, dict) and bool(data.get("version"))

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        resp = await self._send(method, f"{self._base}{path}", **kwargs)
        if resp.status_code == 429:
            try:
                wait = float(resp.headers.get("Retry-After", ""))
            except ValueError:
                wait = -1.0
            if 0 <= wait <= _MAX_RETRY_AFTER:
                await asyncio.sleep(wait)
                resp = await self._send(method, f"{self._base}{path}", **kwargs)
        if resp.status_code >= 400:
            msg = resp.text[:400]
            code: str | None = None
            fields: list[str] = []
            body: object = None
            try:
                body = resp.json()
            except ValueError:
                pass
            if isinstance(body, dict):
                if isinstance(body.get("message"), str) and body["message"]:
                    # /api/v1: {"code":.., "message":"..."} — message понятен
                    # (например, ошибки валидации политики)
                    msg = body["message"]
                elif isinstance(body.get("detail"), str) and body["detail"]:
                    # v0: application/problem+json
                    code = body.get("code") if isinstance(body.get("code"), str) else None
                    errs = [e for e in body.get("errors") or [] if isinstance(e, dict)]
                    fields = [str(e.get("location", "")) for e in errs]
                    parts = [
                        f"{e.get('location', '')} {e.get('message', '')}".strip()
                        for e in errs
                    ]
                    msg = body["detail"] + (f" ({'; '.join(parts)})" if parts else "")
            if (
                resp.status_code == 404
                and self._api == "auto"
                and path.startswith(V1 + "/")
                and not _grpc_status(body)
                and await self._v0_available()
            ):
                _v1_gone.add(self._base)
                raise _V1Gone(f"headscale 404: {msg}", status_code=404)
            raise HeadscaleError(
                f"headscale {resp.status_code}: {msg}",
                status_code=resp.status_code,
                code=code,
                fields=fields,
            )
        if not resp.content:
            return {}
        try:
            data = resp.json()
        except ValueError as exc:
            raise HeadscaleError(f"headscale вернул не-JSON: {exc}") from exc
        # Список или строка вместо объекта (прокси, смена схемы) иначе падали бы
        # AttributeError на .get(): коллектор считал headscale живым, и алерт
        # самоконтроля молчал.
        if not isinstance(data, dict):
            raise HeadscaleError("headscale вернул JSON не-объект")
        return data

    async def _dual(self, v1, v0):
        """Выполнить операцию на текущем API; если /api/v1 исчез — повторить в v0.

        v1 и v0 — функции без аргументов, возвращающие корутину.
        """
        if self.api == "v0":
            return await v0()
        try:
            return await v1()
        except _V1Gone:
            return await v0()

    async def _get(self, path: str) -> dict:
        return await self._request("GET", path)

    async def _post(self, path: str, json: dict | None = None) -> dict:
        return await self._request("POST", path, json=json)

    async def _delete(self, path: str) -> dict:
        return await self._request("DELETE", path)

    async def _v0_list(self, path: str, field: str, params: dict | None = None) -> list[dict]:
        """Все страницы списка v0: nextPageToken возвращается как pageToken."""
        out: list[dict] = []
        token = ""
        seen: set[str] = set()
        for _ in range(_MAX_PAGES):
            query = {**(params or {}), "pageSize": str(_PAGE_SIZE)}
            if token:
                query["pageToken"] = token
            data = await self._request("GET", f"{V0}{path}", params=query)
            items = data.get(field)
            if not isinstance(items, list):
                # 200 без поля списка — сбой ответа, а не «пусто»: пустой список
                # нод панель читает как «все ноды исчезли».
                raise HeadscaleError(f"headscale вернул ответ без поля {field}")
            out.extend(i for i in items if isinstance(i, dict))
            token = str(data.get("nextPageToken") or "")
            if not token:
                return out
            if token in seen:
                raise HeadscaleError("headscale повторил страницу списка")
            seen.add(token)
        raise HeadscaleError("headscale отдал слишком много страниц")

    @staticmethod
    def _nid(node_id: str) -> str:
        # Идентификатор ноды и префикс маршрута экранируем: в путь они приходят
        # из запроса к панели уже раскодированными, и символ вроде # или ?
        # менял бы смысл управляющего запроса к control-серверу.
        return quote(str(node_id), safe="")

    async def ping(self) -> bool:
        """Лёгкая проверка доступности + валидности API-ключа.

        v1: ``/api/v1/apikey`` требует авторизации и ничего не меняет.
        v0: ``/me`` — кто делает запрос; тоже только с действующим ключом.
        """
        await self._dual(
            lambda: self._get(f"{V1}/apikey"),
            lambda: self._get(f"{V0}/me"),
        )
        return True

    # --- ноды ---

    async def get_users(self) -> list[dict]:
        async def v1():
            return (await self._get(f"{V1}/user")).get("users", [])

        async def v0():
            return [u for u in map(_v1_user, await self._v0_list("/users", "users")) if u]

        return await self._dual(v1, v0)

    async def get_nodes(self) -> list[dict]:
        async def v1():
            return (await self._get(f"{V1}/node")).get("nodes", [])

        async def v0():
            return [n for n in map(_v1_node, await self._v0_list("/nodes", "nodes")) if n]

        return await self._dual(v1, v0)

    async def get_node(self, node_id: str) -> dict | None:
        nid = self._nid(node_id)

        async def v1():
            return (await self._get(f"{V1}/node/{nid}")).get("node")

        async def v0():
            return _v1_node(await self._get(f"{V0}/nodes/{nid}"))

        return await self._dual(v1, v0)

    async def delete_node(self, node_id: str) -> None:
        nid = self._nid(node_id)
        await self._dual(
            lambda: self._delete(f"{V1}/node/{nid}"),
            lambda: self._delete(f"{V0}/nodes/{nid}"),
        )

    async def expire_node(self, node_id: str) -> dict | None:
        """Истечь ключ ноды — она перестанет подключаться до перерегистрации."""
        nid = self._nid(node_id)

        async def v1():
            return (await self._post(f"{V1}/node/{nid}/expire")).get("node")

        async def v0():
            return _v1_node(await self._post(f"{V0}/nodes/{nid}/expire"))

        return await self._dual(v1, v0)

    async def rename_node(self, node_id: str, new_name: str) -> dict | None:
        """Сменить givenName (имя ноды в тайлнете). В v1 имя уходит в путь URL,
        в v0 — в тело PATCH."""
        nid = self._nid(node_id)

        async def v1():
            data = await self._post(f"{V1}/node/{nid}/rename/{quote(new_name, safe='')}")
            return data.get("node")

        async def v0():
            data = await self._request("PATCH", f"{V0}/nodes/{nid}", json={"name": new_name})
            return _v1_node(data)

        return await self._dual(v1, v0)

    async def set_node_tags(self, node_id: str, tags: list[str]) -> dict | None:
        nid = self._nid(node_id)

        async def v1():
            return (await self._post(f"{V1}/node/{nid}/tags", json={"tags": tags})).get("node")

        async def v0():
            data = await self._request("PUT", f"{V0}/nodes/{nid}/tags", json={"tags": tags})
            return _v1_node(data)

        return await self._dual(v1, v0)

    async def approve_routes(self, node_id: str, routes: list[str]) -> dict | None:
        """Задаёт ПОЛНЫЙ список одобренных маршрутов ноды (не аддитивно).

        Активными (subnetRoutes) становятся одобренные, которые нода реально
        анонсирует (availableRoutes). Exit-node = одобренные 0.0.0.0/0 и ::/0.
        """
        nid = self._nid(node_id)

        async def v1():
            data = await self._post(f"{V1}/node/{nid}/approve_routes", json={"routes": routes})
            return data.get("node")

        async def v0():
            data = await self._request("PUT", f"{V0}/nodes/{nid}/routes", json={"routes": routes})
            return _v1_node(data)

        return await self._dual(v1, v0)

    # --- пользователи ---

    async def create_user(self, name: str) -> dict:
        async def v1():
            return (await self._post(f"{V1}/user", json={"name": name})).get("user", {})

        async def v0():
            return _v1_user(await self._post(f"{V0}/users", json={"name": name})) or {}

        return await self._dual(v1, v0)

    async def ensure_user(self, name: str) -> dict:
        """Возвращает пользователя по имени, создавая его при отсутствии."""
        for u in await self.get_users():
            if u.get("name") == name:
                return u
        try:
            return await self.create_user(name)
        except HeadscaleError:
            # новая панель, две выдачи сразу: пользователя только что завел соседний запрос
            for u in await self.get_users():
                if u.get("name") == name:
                    return u
            raise

    # --- pre-auth-ключи ---

    async def create_preauthkey(
        self,
        user_id: str,
        *,
        reusable: bool = False,
        ephemeral: bool = False,
        expiration: str | None = None,
        acl_tags: list[str] | None = None,
    ) -> dict:
        async def v1():
            body: dict = {
                "user": str(user_id),  # uint64 строкой
                "reusable": reusable,
                "ephemeral": ephemeral,
                "aclTags": acl_tags or [],
            }
            if expiration:
                body["expiration"] = expiration
            return (await self._post(f"{V1}/preauthkey", json=body)).get("preAuthKey", {})

        async def v0():
            # v0 требует срок, а владелец у ключа ровно один: пользователь ИЛИ
            # теги. Ключ с тегами даёт ноде теги, а не пользователя - как и
            # ключ с aclTags в /api/v1.
            body = {
                "reusable": reusable,
                "ephemeral": ephemeral,
                "expiry": expiration
                or _iso(datetime.now(timezone.utc) + timedelta(hours=1)),
            }
            if acl_tags:
                body["tags"] = list(acl_tags)
            else:
                body["userId"] = str(user_id)
            return _v1_preauthkey(await self._post(f"{V0}/auth-keys", json=body))

        return await self._dual(v1, v0)

    async def list_preauthkeys(self) -> list[dict]:
        """Все pre-auth-ключи. В 0.29 запрос без параметров — список приходит
        сразу по всем пользователям.

        v0 показывает и отозванные (удалённые) ключи, пока не очистит запись;
        для панели их уже нет — иначе она удаляла бы их снова каждый цикл.
        """
        async def v1():
            return (await self._get(f"{V1}/preauthkey")).get("preAuthKeys", [])

        async def v0():
            keys = await self._v0_list("/auth-keys", "authKeys")
            return [_v1_preauthkey(k) for k in keys if k.get("state") != "revoked"]

        return await self._dual(v1, v0)

    async def delete_preauthkey(self, key_id: str) -> None:
        """Удалить ключ. В v1 id уходит query-параметром: у DELETE-биндинга
        тела нет, и gRPC-gateway раскладывает поля запроса в query. В v0 id в
        пути, а удаление отзывает ключ сразу."""
        await self._dual(
            lambda: self._request("DELETE", f"{V1}/preauthkey", params={"id": str(key_id)}),
            lambda: self._delete(f"{V0}/auth-keys/{self._nid(key_id)}"),
        )

    # --- API-ключи headscale ---

    async def list_apikeys(self) -> list[dict]:
        async def v1():
            return (await self._get(f"{V1}/apikey")).get("apiKeys", [])

        async def v0():
            return [_v1_apikey(k) for k in await self._v0_list("/api-keys", "apiKeys")]

        return await self._dual(v1, v0)

    async def create_apikey(self, expiration: str | None = None) -> str:
        async def v1():
            body = {"expiration": expiration} if expiration else {}
            return (await self._post(f"{V1}/apikey", json=body)).get("apiKey", "")

        async def v0():
            # v0 без срока ключ не выпускает; 90 дней — срок по умолчанию CLI
            exp = expiration or _iso(datetime.now(timezone.utc) + timedelta(days=90))
            return (await self._post(f"{V0}/api-keys", json={"expiry": exp})).get("key", "")

        return await self._dual(v1, v0)

    async def _v0_apikey_id(self, prefix: str) -> str:
        """В v0 ключ удаляется только по id; панель знает маску префикса из
        списка (как в /api/v1). Голый префикс не принимаем: по маске панель
        узнает свой ключ (api/settings._is_panel_key), и голый ее обходил."""
        for k in await self._v0_list("/api-keys", "apiKeys"):
            raw = str(k.get("prefix", "") or "")
            if raw and prefix == _masked_api_prefix(raw):
                return str(k.get("id", ""))
        raise HeadscaleError("headscale 404: api key not found", status_code=404)

    async def expire_apikey(self, prefix: str) -> None:
        async def v0():
            kid = await self._v0_apikey_id(prefix)
            await self._delete(f"{V0}/api-keys/{self._nid(kid)}")

        await self._dual(
            lambda: self._post(f"{V1}/apikey/expire", json={"prefix": prefix}),
            v0,
        )

    # --- ACL-политика (только в policy.mode: database) ---

    async def get_policy(self) -> dict:
        """{policy, updatedAt}. В database-режиме без заданной политики
        headscale отдаёт 500 «acl policy not found» — обрабатывает вызывающий."""
        return await self._dual(
            lambda: self._get(f"{V1}/policy"),
            lambda: self._v0_policy("GET"),
        )

    async def set_policy(self, policy: str) -> dict:
        try:
            return await self._dual(
                lambda: self._request(
                    "PUT", f"{V1}/policy", json={"policy": policy},
                    limit=max(self._timeout, POLICY_TIMEOUT),
                ),
                lambda: self._v0_policy("PUT", policy),
            )
        except HeadscaleError as exc:
            if "larger than max" not in str(exc):
                raise
            raise HeadscaleError(
                "политика доступа больше, чем принимает headscale (4 МБ): сократите число правил и направлений",
                status_code=exc.status_code,
            ) from exc

    async def _v0_policy(self, method: str, policy: str | None = None) -> dict:
        kwargs: dict = {}
        if policy is not None:
            kwargs = {"json": {"policy": policy}, "limit": max(self._timeout, POLICY_TIMEOUT)}
        data = await self._request(method, f"{V0}/policy", **kwargs)
        return _v1_policy(data, require=policy is None)


def get_client(settings: Settings) -> HeadscaleClient:
    return HeadscaleClient(
        settings.headscale_url,
        settings.headscale_api_key,
        settings.headscale_timeout,
        getattr(settings, "headscale_api", "auto"),
    )
