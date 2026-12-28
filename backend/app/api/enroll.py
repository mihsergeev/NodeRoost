import re
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request, Response, status

from app import audit, ca, enroll, enrollkind, hostinfo, noderefs, policy_apply, settings_store
from app.config import get_settings
from app.deps import CurrentUser, PublicRateLimit, SessionDep, told_in_shell
from app.api.auth import confirm_step_up
from app.api.nodes import _map_node, not_returned, refuse_record_name
from app.hs_client import HeadscaleError, get_client
from app.hs_util import hs_call, require_hs
from app.schemas import EnrollIn, EnrollOut, EnrollStatusOut, InviteOut

router = APIRouter(prefix="/enroll", tags=["enroll"])
# Скрипт подключения по ссылке — публично, на домене control-сервера: машину как
# раз и подключают откуда угодно, а панель за вайтлистом ей недоступна.
public_router = APIRouter(tags=["enroll-public"], dependencies=[PublicRateLimit])


async def _join_link(session, settings, script: str, os_name: str, expires_at: str, **issued):
    """Положить скрипт под случайным токеном и вернуть (ссылка, команда запуска).

    Зачем ссылка, если скрипт и так показан: его вставляют в консоль целиком, а
    консоль выполняет вставленное построчно — падение в середине не останавливает
    остальное, и человек получает каскад вторичных ошибок вместо причины. Одна
    команда исполняется как одно целое. Заодно ключ не попадает ни в историю
    шелла, ни в буфер обмена — в них остаётся только адрес.

    Ссылка живёт столько же, сколько одноразовый ключ внутри неё: она ровно
    настолько же секретна, и переживать его ей незачем.

    issued (key_id, name, by, reconnect, kind) - кому выдано: см. invites.
    """
    token = secrets.token_urlsafe(24)
    await settings_store.save_join_script(session, token, script, os_name, expires_at, **issued)
    base = (settings.headscale_server_url or "").rstrip("/")
    url = f"{base}/join/{token}" if base else ""
    if not url:
        return "", ""
    if os_name == "windows":
        # PowerShell ОТ АДМИНИСТРАТОРА: установщик Tailscale ставится на машину.
        cmd = f"irm {url} | iex"
    elif os_name == "android":
        cmd = ""  # там инструкция для человека, а не скрипт
    else:
        cmd = f"curl -fsSL {url} | sudo sh"
    return url, cmd


@public_router.get("/join/{token}")
async def join_script(token: str, request: Request, session: SessionDep) -> Response:
    """Скрипт подключения по ссылке. Секрет здесь — сам токен.

    Первый запрос запускает короткий отсчет: повторы того, кто сейчас стоит у
    консоли, работают, а сама ссылка закрывается задолго до конца часа.
    """
    script = await settings_store.take_join_script(session, token)
    if script is None:
        told = told_in_shell(
            request,
            "NodeRoost: эта команда больше не действует: вышел срок, ее уже использовали или отозвали.",
            "  На этой машине ничего не изменено. Возьмите новую команду в панели.",
        )
        if told:
            return told
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Ссылка не найдена, устарела или уже была использована — "
            "создайте подключение в панели заново",
        )
    return Response(content=script, media_type="text/plain; charset=utf-8")


@router.post("", response_model=EnrollOut)
async def enroll_node(
    body: EnrollIn, request: Request, user: CurrentUser, session: SessionDep
) -> EnrollOut:
    settings = get_settings()
    require_hs(settings)
    # Имя, занятое DNS-записью, - отказ сразу: потом у него было бы два ответа.
    await refuse_record_name(session, settings, body.name)
    client = get_client(settings)
    if body.name in {r["name"].lower() for r in await not_returned(session, client)}:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Нода «{body.name}» ждет переподключения, и ее настройки вернет только «Новый "
            "скрипт» в приглашениях на странице нод. Если это другая машина, выберите "
            "другое имя или уберите там прежнюю.",
        )
    # Ключ подключения - это новая машина в сети. Угнанного токена сессии для
    # него мало: нужен пароль, а при 2FA и код (без них 400 «stepup_required»).
    await confirm_step_up(session, request, user, body.password, body.otp)

    # Сущность «пользователь» из панели убрана: субъект доступа — сама нода
    # (устройство), доступ выдаётся ей напрямую. headscale обязан привязать ноду
    # к какому-то владельцу, поэтому все ноды живут под одним техническим
    # пользователем default. Ключ БЕЗ тегов → владельцем станет именно он.
    hs_user = await hs_call(client.ensure_user(settings.default_user))
    user_id = str(hs_user.get("id", ""))

    exp = datetime.now(timezone.utc) + timedelta(
        minutes=settings.enroll_key_ttl_minutes
    )
    exp_iso = exp.isoformat().replace("+00:00", "Z")
    key = await hs_call(
        client.create_preauthkey(
            user_id,
            reusable=False,  # одноразовый
            ephemeral=False,
            expiration=exp_iso,
        )
    )
    key_str = key.get("key", "")
    key_id = str(key.get("id", ""))

    version = await settings_store.get_tailscale_version(session, settings)
    # Корень своей CA едет прямо в скрипте: имя внутри сети должно открываться
    # без ругани с первой минуты, а не после отдельного похода с файлом.
    ca_pem = await ca.root_for(session, body.os) if await ca.auto_install(session) else ""
    script = enroll.build_script(
        body.os, settings, key_str, body.name, version=version,
        ca_pem=ca_pem, kind=body.kind or "",
    )
    url, cmd = await _join_link(
        session, settings, script, body.os, exp_iso,
        key_id=key_id, name=body.name, by=user.username, kind=body.kind or "",
    )
    if body.kind:
        await settings_store.save_enroll_kind(
            session, key_id, body.kind, until=exp.isoformat(), by=user.username,
            key_created=str(key.get("createdAt") or ""),
        )
    await settings_store.save_enroll_name(
        session, key_id, body.name, exp.isoformat(), by=user.username,
        key_created=str(key.get("createdAt") or ""),
    )
    # Роли запоминаем сразу; не вышло - запомнит коллектор, приглашение уже выдано.
    try:
        async with policy_apply.write_lock():
            await enrollkind.keep_roles(session, client, settings, await client.get_nodes())
    except HeadscaleError:
        pass
    await audit.record(session, user.username, "node_enroll", body.name)
    return EnrollOut(
        os=body.os,
        hostname=body.name,
        login_server=settings.headscale_server_url,
        script=script,
        key_id=key_id,
        expires_at=exp_iso,
        join_url=url,
        join_cmd=cmd,
    )


@router.get("/invites", response_model=list[InviteOut])
async def invites(_: CurrentUser, session: SessionDep) -> list[InviteOut]:
    """Приглашения, по которым еще можно подключиться."""
    issued = await settings_store.list_invites(session)
    if not issued:
        return []
    settings = get_settings()
    require_hs(settings)
    keys = {str(k.get("id", "")): k for k in await hs_call(get_client(settings).list_preauthkeys())}
    return [
        InviteOut(
            key_id=i["key_id"], name=i.get("name", ""), os=i.get("os", ""), by=i.get("by", ""),
            created_at=i.get("created_at", ""), expires_at=i["expires_at"],
            opened=bool(i.get("first_at")), reconnect=bool(i.get("reconnect")),
            kind=str(i.get("kind") or ""),
        )
        for i in sorted(issued, key=lambda i: str(i.get("created_at", "")), reverse=True)
        if i["key_id"] in keys and not keys[i["key_id"]].get("used")
    ]


_JOINED = "По этому приглашению машина уже подключилась. Если она чужая, удалите ноду."


@router.delete("/invites/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_invite(key_id: str, user: CurrentUser, session: SessionDep) -> None:
    """Отозвать приглашение: удалить ключ и закрыть ссылку. Пароль не нужен -
    доступа это только убавляет.

    Сначала ключ: без него скачанный скрипт уже никого не подключит. Не ответил
    headscale - ссылка остается в списке, и отзыв можно повторить.
    """
    settings = get_settings()
    require_hs(settings)
    issued = {i["key_id"]: i for i in await settings_store.list_invites(session)}
    if key_id not in issued:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "Приглашение не найдено: его срок вышел или его уже отозвали")
    client = get_client(settings)

    async def joined() -> bool:
        return any(
            str((n.get("preAuthKey") or {}).get("id", "")) == key_id
            for n in await hs_call(client.get_nodes())
        )

    if await joined():
        raise HTTPException(status.HTTP_409_CONFLICT, _JOINED)
    if any(str(k.get("id", "")) == key_id for k in await hs_call(client.list_preauthkeys())):
        await hs_call(client.delete_preauthkey(key_id))
    await settings_store.drop_invite(session, key_id)
    await audit.record(session, user.username, "invite_revoke", issued[key_id].get("name", ""))
    if await joined():  # успели, пока удаляли ключ
        raise HTTPException(status.HTTP_409_CONFLICT, _JOINED)


@router.get("/status", response_model=EnrollStatusOut)
async def enroll_status(
    key_id: str, user: CurrentUser, session: SessionDep, hostname: str = ""
) -> EnrollStatusOut:
    """Поллинг: появилась ли нода, зарегистрированная выданным ключом.

    hostname не используется, его присылает прежний интерфейс. Имя берем то, что
    выдано вместе с ключом под паролем: по параметру запроса угнанная сессия
    переименовывала любую ноду, подключенную через панель, без пароля и следа.
    """
    settings = get_settings()
    require_hs(settings)
    client = get_client(settings)
    nodes = await hs_call(client.get_nodes())

    # ТОЛЬКО точное совпадение по выданному pre-auth-ключу: ключ — единственная
    # привязка, которую контролирует панель.
    #
    # Раньше был запасной матч по имени (givenName/name). Оба поля выбирает САМА
    # нода (`tailscale up --hostname=…`), а вызывающий — «Переподключить» —
    # переносит на найденный id мету и теги, включая флаг «админ». Отсюда прямой
    # захват прав: нода назвалась именем админского устройства, админ нажал
    # «Переподключить» на настоящем (его запись при этом удаляется, имя
    # освобождается), поллинг не нашёл ноду по новому ключу, откатился на имя и
    # вернул ноду атакующего — которой фронт и проставил admin=true.
    for n in nodes:
        pak = n.get("preAuthKey") or {}
        if key_id and str(pak.get("id", "")) != key_id:
            continue
        if not key_id:
            continue
        # Машина, которая уже была в сети, при повторном подключении прилипает к
        # СВОЕЙ старой записи: headscale узнаёт её по machine key и заводить
        # новую не станет. Имя при этом остаётся прежним — админ просил
        # «new-net», а в списке по-прежнему «laptop», и добавление выглядит как
        # будто не сработало. Переименовываем запись под запрошенное имя и
        # говорим, чью запись переиспользовали. Найдена она по НАШЕМУ ключу,
        # выданному минуту назад, так что подменить чужую ноду этим нельзя.
        # Имя и тип ставит и коллектор; здесь - не дожидаясь его, чтобы окно сразу
        # показало имя и команду агента.
        async with policy_apply.write_lock():
            fresh = await hs_call(client.get_nodes())
            # Переподключенная: тип, правила и заметку - тоже сейчас. Окно уже пишет
            # «Переподключена», а сервер до прохода коллектора лежал среди устройств.
            back = [f for f in fresh if str((f.get("preAuthKey") or {}).get("id") or "") == key_id]
            moved = await settings_store.claim_pending_meta(session, back)
            if await enrollkind.keep_roles(session, client, settings, fresh) or moved:
                await policy_apply.apply_policy(session, client, settings)
            n = next((f for f in fresh if str(f.get("id", "")) == str(n.get("id", ""))), n)
            n, reused, busy = await hs_call(
                enrollkind.apply_name(session, client, settings, n, fresh)
            )
            await enrollkind.apply(session, client, settings, nodes)
        # Мету и сведения о хосте передаём как в остальных ручках: интерфейс
        # перерисовывает карточку ЭТИМ ответом, и без них у ноды пропадали тип,
        # описание, группа, ОС и флаг страны - выглядело как потеря настроек.
        meta = await settings_store.get_node_meta(session)
        hinfo = await hostinfo.read_all_async(settings.headscale_db_path)
        return EnrollStatusOut(
            connected=True,
            node=_map_node(n, meta, hinfo, await noderefs.taken_ids(session, [n])),
            reused_from=reused or None,
            name_busy=busy,
        )
    return EnrollStatusOut(connected=False)


# --- Сертификат CA: поставить одной командой ---
# Публично и без токена намеренно: сертификат CA и так стоит на каждой ноде, а
# знать по нему нечего — внутренних имён в нём нет (он лишь запрещает публичные
# домены). Ставит его на машину человек с правами администратора, поэтому
# доступность ссылки ничего никому не даёт.


async def _ca_or_404(session) -> str:
    pem = await ca.root_cert(session)
    if not pem:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Центр сертификации ещё не создан — он появится с первым именем, "
            "которому включён сертификат",
        )
    return pem


@public_router.get("/ca/noderoost-ca.crt")
async def ca_file(request: Request, session: SessionDep) -> Response:
    """Сам сертификат — для телефонов и для `curl --cacert`.

    iPhone, iPad и Mac, открывшие общую ссылку, получают свой экземпляр: с
    обычным у них не откроется ни одно имя.
    """
    pem = await _ca_or_404(session)
    if re.search("iPhone|iPad|Macintosh", request.headers.get("user-agent", "")):
        return await ca_file_apple(session)
    return _crt(pem, "noderoost-ca.crt")


@public_router.get("/ca/noderoost-ca-apple.crt")
async def ca_file_apple(session: SessionDep) -> Response:
    """Тот же корень для iPhone, iPad и Mac, см. ca.apple_variant."""
    await _ca_or_404(session)
    return _crt(await ca.apple_variant(session), "noderoost-ca-apple.crt")


def _crt(pem: str, name: str) -> Response:
    return Response(
        content=pem,
        media_type="application/x-pem-file",
        headers={"Content-Disposition": f'attachment; filename="{name}"', "Vary": "User-Agent"},
    )


@public_router.get("/ca/install.sh")
async def ca_install_sh(session: SessionDep) -> Response:
    pem = await _ca_or_404(session)
    fp = ca.root_info(pem).get("fingerprint", "")
    apple = await ca.apple_variant(session)
    apple_fp = ca.root_info(apple).get("fingerprint", "")
    return Response(
        content=enroll.ca_install_script("linux", pem, fp, apple, apple_fp),
        media_type="text/plain; charset=utf-8",
    )


@public_router.get("/ca/install.ps1")
async def ca_install_ps1(session: SessionDep) -> Response:
    pem = await _ca_or_404(session)
    fp = ca.root_info(pem).get("fingerprint", "")
    return Response(
        content=enroll.ca_install_script("windows", pem, fp),
        media_type="text/plain; charset=utf-8",
    )
