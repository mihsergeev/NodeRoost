import ipaddress
import re
from datetime import datetime, timezone
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
    r"(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)

# Имя роли (тега). Двоеточие и пробел исключены намеренно: значение попадает в
# HuJSON-политику, где двоеточие отделяет цель от порта.
_ROLE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")


class RequestModel(BaseModel):
    """База для тел запросов: неизвестное поле — ошибка, а не тишина.

    По умолчанию pydantic лишние поля молча выбрасывает. Из-за этого опечатка в
    имени поля выглядела как успех: запрос отвечал 200, а настройка не менялась
    (так, «node_offline_minutes» в алертах не существует вовсе, но принимался).
    Тот, кто ходит в API скриптом, узнавал об этом в лучшем случае случайно.
    """

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _encodable(cls, data):
        """Половина суррогатной пары не кодируется в UTF-8: ответ, куда попадало
        такое значение, обрывался с 500."""
        stack = [data]
        while stack:
            v = stack.pop()
            if isinstance(v, str):
                if any("\ud800" <= ch <= "\udfff" for ch in v):
                    raise ValueError("Недопустимые символы")
            elif isinstance(v, dict):
                stack += [*v, *v.values()]
            elif isinstance(v, list):
                stack += v
        return data


def _no_nul(v: str | None) -> str | None:
    """NUL не доходит ни до хеша, ни до базы: вход без учетки отвечал 500, а пароль
    с ним сохранялся, но войти с таким паролем было нельзя."""
    if v and "\x00" in v:
        raise ValueError("Недопустимые символы")
    return v


class StepUpFields(RequestModel):
    """Необязательное подтверждение в теле запроса: текущий пароль и код 2FA.

    Интерфейс вместо них шлет заголовок с подтверждением на 5 минут
    (auth.ELEVATION_HEADER), поля - для скриптов.

    Для операций, которые выпускают новую машину в сеть или расширяют доступы:
    одного токена сессии для них мало (см. auth.confirm_step_up). Поля
    необязательные, чтобы ответ без них был понятным 400 «stepup_required», а не
    422 о недостающем поле, и чтобы правка без расширения доступа (удаление
    правила, описание ноды) проходила как раньше.
    """

    password: str | None = Field(None, max_length=128)
    otp: str | None = Field(None, max_length=16)


class BrandingIn(RequestModel):
    company_name: str = Field(max_length=80)

    @field_validator("company_name")
    @classmethod
    def normalize_company_name(cls, value: str) -> str:
        name = value.strip()
        if re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", name):
            raise ValueError(
                "Название компании должно быть одной строкой без управляющих символов"
            )
        return name


class BrandingOut(BaseModel):
    company_name: str


class LoginRequest(RequestModel):
    # Потолки не косметика: username уходит в журнал (varchar(64)), и строка
    # длиннее молча роняла запись о неудачном входе вместе с откатом сессии -
    # то есть одним полем запроса выключался единственный след брутфорса.
    username: str = Field(max_length=64)
    password: str = Field(max_length=128)
    otp: str | None = Field(None, max_length=16)
    # «не спрашивать код на этом устройстве»: учитывается только вместе с верным
    # кодом, то есть запомнить машину можно лишь пройдя 2FA целиком
    remember: bool = False

    _storable = field_validator("username", "password", "otp")(_no_nul)


class TwoFAStatusOut(BaseModel):
    enabled: bool


class TwoFAChangeOut(TwoFAStatusOut):
    # Включение и отключение 2FA завершают остальные сессии (версия токенов
    # растет). Текущая продолжает работу с этим токеном, как после смены пароля.
    access_token: str
    token_type: str = "bearer"


class TwoFASetupOut(BaseModel):
    secret: str
    otpauth_uri: str


class TwoFAVerifyRequest(RequestModel):
    """Код плюс текущий пароль.

    Пароль здесь по той же причине, что и в смене пароля: иначе угнанный токен
    позволял привязать СВОЙ секрет 2FA к чужой учётке (или снять чужой) и
    запереть владельца панели - войти он уже не мог ничем, кроме аварийного
    сброса с доступом к хосту.
    """

    otp: str = Field(min_length=1, max_length=16)
    password: str = Field(min_length=1, max_length=128)


class TwoFASetupRequest(RequestModel):
    password: str = Field(min_length=1, max_length=128)


class PasswordChangeRequest(RequestModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)
    # Код 2FA: обязателен, если она включена (иначе ответ 400 "otp_required").
    # Без него угнанный токен вместе с подсмотренным паролем менял пароль и
    # выбрасывал владельца из всех сессий.
    otp: str | None = Field(None, max_length=16)

    _storable = field_validator("new_password")(_no_nul)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class OutdatedAgentsOut(BaseModel):
    """Сколько нод с агентом прошлого релиза и какие это ноды."""

    count: int
    nodes: list[str] = []
    signed: bool = True


class LoginOptionsOut(BaseModel):
    """Что показать на форме входа до того, как человек вошёл."""

    trust_days: int


class TrustedDeviceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    label: str
    ip: str
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime


class TrustedDevicesOut(BaseModel):
    trust_days: int
    current_id: int | None = None
    devices: list[TrustedDeviceOut] = []


class TrustDaysIn(RequestModel):
    days: int = Field(ge=0, le=365)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str


class ConfigOut(BaseModel):
    """Небезопасная публичная конфигурация для фронта (только после входа)."""

    panel_ip: str = ""
    # Публичный адрес control-сервера headscale (для подсказок «tailscale up …»)
    headscale_server_url: str = ""
    # Настроен ли API-ключ headscale (без него операции с нодами недоступны)
    headscale_configured: bool = False


# --- headscale: ноды ---
# Сущности «пользователь headscale» в панели больше нет: субъект доступа — сама
# нода (устройство), доступ выдаётся ей напрямую. Все ноды заводятся под одним
# техническим владельцем (settings.default_user), наружу он не показывается.


class NodeOut(BaseModel):
    id: str
    name: str  # givenName — имя ноды в тайлнете
    hostname: str  # исходное имя хоста (name)
    ip_addresses: list[str] = []
    online: bool = False
    last_seen: str | None = None
    expiry: str | None = None
    key_expired: bool = False
    forced_tags: list[str] = []  # редактируемые через API теги
    tags: list[str] = []  # эффективные теги для отображения (valid ∪ forced)
    created_at: str | None = None
    # то, что сообщил о себе клиент Tailscale (см. app/hostinfo.py). Best-effort:
    # REST API headscale этих данных не отдаёт, поэтому могут быть пустыми.
    client_version: str = ""  # версия клиента Tailscale (видно, кто отстал)
    os: str = ""  # «Ubuntu 24.04»
    arch: str = ""  # x86_64 / aarch64
    container: bool = False
    endpoint: str = ""  # публичный адрес:порт, с которого нода видна
    # ISO-код страны по адресу из endpoint (app/geoip.py, офлайн-таблица).
    # Пусто, если адреса нет, он приватный или таблица не собрана.
    country: str = ""
    direct_ok: bool = False  # UDP работает → возможен прямой P2P, а не через DERP
    # маршруты
    available_routes: list[str] = []  # что нода анонсирует
    approved_routes: list[str] = []  # что одобрено админом
    subnet_routes: list[str] = []  # активные (одобрено ∩ анонсируется), без exit
    is_exit_node: bool = False  # одобрен как exit-node (0.0.0.0/0 в approved)
    advertises_exit_node: bool = False  # анонсирует exit (0.0.0.0/0 в available)
    description: str = ""  # произвольная заметка панели (не из headscale)
    kind: str = "server"  # server | device — классификация панели (не из headscale)
    admin: bool = False  # админ-устройство: полный доступ ко всем серверам
    muted: bool = False  # алерты по этой ноде не шлём (наблюдение продолжается)
    # Нода временно не нужна: в списке её нет (она в отдельном разделе внизу),
    # в счётчиках не считается, алерты по ней не шлются. Снимается там же.
    hidden: bool = False
    exit_gateway: bool = False  # сервер — шлюз выхода в интернет (per-device via)
    exit_via: list[str] = []  # у устройства: id серверов-шлюзов, через кот. можно выходить
    force_exit: str = ""  # id шлюза: весь трафик этой ноды принудительно через него
    group: str = ""  # группировка списков: организация…
    subgroup: str = ""  # …и проект внутри неё
    # id раньше принадлежал другой машине (база headscale поднята заново):
    # настройки за ним - прежней машины, правки ждут «Принять машину»
    reused: bool = False
    # на ноде живой агент, который обрывает соединения без доступа: снятый доступ
    # закроет и уже открытую сессию (app/sessions.py)
    cuts_sessions: bool = False


# Имя ноды = ОДНА DNS-метка: именно так его проверяет headscale, и именно из
# него собирается имя в MagicDNS. Точки, подчёркивания и хвостовой дефис он
# отвергает — раньше панель их пропускала, и пользователь получал 502 с
# английскими потрохами вместо внятного отказа.
#
# Регистр приводим к нижнему: DNS его не различает, а headscale — различает.
# Нода, названная «WEB-FRA» рядом с «web-fra», проходила проверку уникальности
# и отбирала у соседа имя: оба имени резолвились в ЧУЖОЙ адрес.
_NODE_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def normalize_node_name(v: str) -> str:
    name = str(v or "").strip().lower()
    if not _NODE_LABEL.match(name):
        raise ValueError(
            "Имя ноды — латинские буквы, цифры и дефис (до 63 символов), "
            "без точек, подчёркиваний и дефиса по краям"
        )
    return name


_PORTS_RE = re.compile(r"^(\*|\d{1,5}(-\d{1,5})?(,\d{1,5}(-\d{1,5})?)*)$", re.ASCII)


def validate_ports(v: str) -> str:
    """Порты правила: «*», номера и диапазоны через запятую.

    Одной регулярки мало — она пропускала «0», «70000» и «22-10». Такое значение
    уходит в HuJSON, headscale отвергает политику ЦЕЛИКОМ, и админ получает
    четыре строки его парсера вместо «порт вне диапазона». Хуже того: политику
    после этого перестают принимать и последующие пуши, пока плохое правило
    лежит в панели.
    """
    v = str(v or "").strip()
    if not _PORTS_RE.match(v):
        raise ValueError("Порты: «*», номера и диапазоны через запятую (напр. 22,80,8000-8080)")
    if v == "*":
        return v
    for part in v.split(","):
        bounds = [int(x) for x in part.split("-")]
        for n in bounds:
            if not 1 <= n <= 65535:
                raise ValueError(f"Порт {n} вне диапазона 1–65535")
        if len(bounds) == 2 and bounds[0] > bounds[1]:
            raise ValueError(f"Диапазон «{part}» задом наперёд: начало больше конца")
    return v


class NodeRenameIn(StepUpFields):
    name: str = Field(min_length=1, max_length=63)

    _norm_name = field_validator("name")(normalize_node_name)


class NodeTagsIn(StepUpFields):
    tags: list[str] = Field(default_factory=list, max_length=64)
    # Роли, которые видел человек, открывая окно. С ними сервер применяет только
    # разницу, без них - ставит tags целиком (прежнее поведение API).
    base: list[str] | None = Field(default=None, max_length=64)


class NodeMetaIn(StepUpFields):
    # заметка панели о ноде: произвольное описание и тип (сервер/устройство).
    # kind="" — сбросить в авто-определение.
    # None = поле НЕ передано и не должно меняться. Иначе частичный вызов (напр.
    # перетаскивание карточки в другую группу шлёт только группу) молча сбрасывал
    # бы «не слать алерты», «шлюз выхода» и принудительный туннель.
    description: str | None = Field(default=None, max_length=500)
    kind: Literal["", "server", "device"] | None = None
    admin: bool | None = None  # админ-устройство (полный доступ ко всем серверам)
    muted: bool | None = None  # не слать алерты по этой ноде
    hidden: bool | None = None  # убрать из списка до лучших времён
    exit_gateway: bool | None = None  # сервер — шлюз выхода
    # Идентификаторы шлюзов: только цифры. Раньше сюда принималась любая строка,
    # и «выход через шлюз 999999» сохранялся, отдавался в карточке и выглядел
    # рабочим, хотя в политику не попадал вовсе.
    exit_via: list[Annotated[str, Field(pattern=r"^[0-9]+$", max_length=32)]] | None = Field(
        default=None, max_length=64
    )
    # Шлюзы, которые видел человек, открывая окно (как base у ролей): отозванный за
    # это время в другом окне выход не возвращается.
    exit_via_base: list[str] | None = Field(default=None, max_length=64)
    # id шлюза, через который принудительно гнать весь трафик этой ноды (exit-node)
    force_exit: str | None = Field(default=None, max_length=32, pattern=r"^[0-9]*$")
    # группировка в списках: группа → подгруппа (напр. организация → проект).
    # Свободный текст, пусто = «без группы».
    # None = поле не передано, как и у соседей. С дефолтом "" любой частичный
    # вызов стирал группировку: мастер добавления шлёт только тип с описанием, и
    # повторное подключение уже известной машины (headscale переиспользует её
    # запись) очищало ей группу и подгруппу.
    group: str | None = Field(default=None, max_length=63)
    subgroup: str | None = Field(default=None, max_length=63)


def _wide_or_local(route: str) -> None:
    """Те же запреты, что у направлений, - для маршрутов ноды.

    Набор широких публичных префиксов (0.0.0.0/2, 64.0.0.0/3, 128.0.0.0/1...) - это
    «весь интернет минус меш», то есть полный туннель через ноду, который из
    направлений убрали как опасный. А адрес самой машины (link-local, там же
    служба метаданных облака) через чужую ноду вести нельзя вообще. Анонс
    выбирает сама нода, и одна галка админа раздала бы его всем.
    """
    from app.routing import MIN_PUBLIC_PREFIX, is_machine_local, too_broad

    if is_machine_local(route):
        raise ValueError(
            f"{route!r} — адрес самой машины (loopback, link-local, служба "
            "метаданных облака): через другую ноду его не ведут"
        )
    if too_broad(route):
        raise ValueError(
            f"{route!r} — слишком широкая публичная сеть (шире /{MIN_PUBLIC_PREFIX}): "
            "такие маршруты уводят через ноду чужой интернет-трафик; для всего "
            "трафика есть шлюз выхода"
        )


class NodeRoutesIn(StepUpFields):
    # полный список одобряемых маршрутов (CIDR); exit-node = 0.0.0.0/0 + ::/0
    routes: list[str] = Field(default_factory=list, max_length=256)
    # что было одобрено, когда открыли окно: применяется только разница
    base: list[str] | None = Field(default=None, max_length=1024)

    @field_validator("routes")
    @classmethod
    def _check_routes(cls, v: list[str]) -> list[str]:
        """Одобряемые маршруты приходят из АНОНСА САМОЙ НОДЫ: в модалке они просто
        показаны галочками («нода анонсирует — одобрить»). Значит содержимое
        выбирает потенциально скомпрометированная нода, а одобрение раздаёт
        маршрут всем остальным (все подключаются с --accept-routes).

        Поэтому здесь тот же набор проверок, что у AgentIn.routes: без него нода
        могла анонсировать 100.64.0.0/10 или /32 админского устройства, это
        выглядело бы в UI обычной строкой, а один клик админа сделал бы её
        subnet-роутером для адресов соседей — то есть точкой перехвата их трафика.

        Разница с AgentIn одна: exit-маршруты («0.0.0.0/0», «::/0») здесь законны —
        этот эндпоинт их и одобряет, когда нода помечена шлюзом выхода.
        """
        from app.aclgen import touches_mesh
        from app.nodekind import EXIT_ROUTES

        out: list[str] = []
        for raw in v:
            r = (raw or "").strip()
            if not r:
                continue
            if r in EXIT_ROUTES:  # exit-нода одобряется именно тут
                out.append(r)
                continue
            if any(c.isspace() for c in r):
                raise ValueError(f"в маршруте не должно быть пробелов: {r!r}")
            try:
                net = ipaddress.ip_network(r, strict=False)
            except ValueError:
                raise ValueError(f"неверный маршрут: {r!r}")
            if net.version != 4:
                raise ValueError(f"IPv6 не используется в этой сети: {r!r}")
            if touches_mesh(r):
                raise ValueError(
                    f"{r!r} — адрес внутри самого меша; одобрив такой маршрут, вы "
                    "разрешили бы этой ноде перехватывать трафик к соседям"
                )
            _wide_or_local(r)
            out.append(str(net))
        return out


class AcceptNodesIn(RequestModel):
    """Принять машины на id, которые раньше принадлежали другим (noderefs)."""

    ids: list[Annotated[str, Field(pattern=r"^[1-9][0-9]{0,19}$")]] = Field(
        min_length=1, max_length=500
    )


class AcceptNodesOut(BaseModel):
    accepted: list[str] = []


class GoneNodeOut(BaseModel):
    """Нода, которая пропала вместе с другими: панель держит ее настройки."""

    id: str
    name: str = ""
    since: str | None = None


class ForgetGoneIn(RequestModel):
    ids: list[Annotated[str, Field(pattern=r"^[1-9][0-9]{0,19}$")]] = Field(
        min_length=1, max_length=500
    )


class ForgetGoneOut(BaseModel):
    forgotten: list[str] = []


class ExitClientsIn(StepUpFields):
    # серверная сторона выбора выхода: id устройств, которым разрешён выход через
    # этот шлюз (обратная проекция device.exit_via)
    devices: list[str] = Field(default_factory=list, max_length=512)
    # кому выход был разрешен, когда открыли окно: применяется только разница
    base: list[str] | None = Field(default=None, max_length=512)


# --- enroll (добавление ноды) ---

class EnrollIn(StepUpFields):
    # то же имя, что станет именем ноды в сети, — правила те же
    name: str = Field(min_length=1, max_length=63)

    _norm_name = field_validator("name")(normalize_node_name)
    os: Literal["linux", "windows", "macos", "android"] = "linux"
    # раздел, из которого добавляют; без него тип определяется сам
    kind: Literal["server", "device"] | None = None


class EnrollOut(BaseModel):
    os: str
    hostname: str
    login_server: str
    script: str
    key_id: str
    expires_at: str
    # Одна команда вместо простыни: скрипт лежит по ссылке (живёт столько же,
    # сколько ключ внутри него), и машина забирает его сама.
    join_cmd: str = ""
    join_url: str = ""


class ReconnectIn(StepUpFields):
    os: Literal["linux", "windows", "macos", "android"] = "linux"


# --- версия клиента Tailscale ---

class TsVersionOut(BaseModel):
    current: str = ""  # эффективная пиновая версия (из БД, иначе env)
    env_default: str = ""


class TsVersionIn(RequestModel):
    version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$", max_length=20)


class TsCheckOut(BaseModel):
    ok: bool = False
    version: str = ""
    url: str = ""
    note: str = ""


class TsLatestOut(BaseModel):
    version: str = ""
    note: str = ""


class TsMirrorFile(BaseModel):
    name: str = ""
    ok: bool = False
    size: int = 0
    note: str = ""
    # ход текущей загрузки этого файла
    loading: bool = False
    done: int = 0
    total: int = 0


class TsMirrorOut(BaseModel):
    version: str = ""
    files: list[TsMirrorFile] = []
    # загрузка идёт прямо сейчас; done/total - байты по всем файлам,
    # total=0 означает, что размер неизвестен (сервер не назвал длину)
    running: bool = False
    done: int = 0
    total: int = 0


class EnrollStatusOut(BaseModel):
    connected: bool = False
    node: NodeOut | None = None
    # Имя, под которым эта машина уже стояла в сети: запись переиспользована.
    reused_from: str | None = None
    # Запрошенное имя занято (другой нодой или DNS-записью): нода осталась под
    # своим, переименовать ее можно в карточке.
    name_busy: bool = False


class ReconnectingOut(BaseModel):
    """Начатое переподключение: прежней записи ноды нет, машина не вернулась."""

    id: str
    name: str
    key_id: str
    until: str


class InviteOut(BaseModel):
    """Выданное приглашение, по которому никто еще не подключился. Без ссылки и
    ключа: они показаны один раз, под паролем."""

    key_id: str
    name: str = ""
    os: str = ""
    by: str = ""
    created_at: str = ""
    expires_at: str = ""
    # скрипт по ссылке уже скачивали
    opened: bool = False
    # приглашение для ноды, которую переподключают: ее прежняя запись удалена
    reconnect: bool = False
    # server или device; пусто - выдано до 0.44.2 или это переподключение
    kind: str = ""


# --- ACL-политика ---

class PolicyOut(BaseModel):
    policy: str = ""
    updated_at: str | None = None
    exists: bool = True  # False = политика ещё не задана (отдан дефолтный шаблон)


class PolicyIn(RequestModel):
    policy: str = Field(max_length=1_000_000)


# --- визуальный конструктор ACL ---

class AclSelector(RequestModel):
    # servers = все ноды-серверы (разворачивается в их IP); internet = выход в
    # интернет через exit-node (autogroup:internet); cidr = конкретный IP/подсеть.
    kind: Literal["any", "node", "tag", "servers", "internet", "cidr"] = "any"
    value: str = ""  # id ноды / имя роли / IP-CIDR; пусто для any/servers/internet

    @model_validator(mode="after")
    def _check_cidr(self) -> "AclSelector":
        if self.kind == "cidr":
            v = (self.value or "").strip()
            try:
                net = ipaddress.ip_network(v, strict=False)
            except ValueError:
                raise ValueError(f"неверный IP/подсеть: {v!r}")
            # Внешние адреса правил - только IPv4: маршруты и направления в
            # панели IPv4-only. Адреса нод (в т.ч. IPv6) дают селекторы нод.
            if net.version != 4:
                raise ValueError(f"IPv6 не используется в этой сети: {v!r}")
            # Любой адрес меша здесь запрещён — и «0.0.0.0/0», открывающий разом
            # всё, и «100.64.0.3/32», который есть адрес конкретного устройства.
            # Второе особенно коварно: голый адрес фильтр изоляции отбрасывал, а
            # тот же адрес с «/32» — уже другая строка, и он проезжал насквозь.
            # Ноды меша адресуются селекторами «нода»/«роль»/«все серверы», поле
            # IP-подсети — для внешних адресов.
            from app.aclgen import touches_mesh

            if touches_mesh(v):
                raise ValueError(
                    f"{v!r} — адрес внутри меша. Ноды выбираются селектором «нода» "
                    "или «роль», здесь указываются внешние адреса"
                )
            # Маску («/255.255.255.0») headscale в политике не понимает, а
            # «8.8.8.8» и «8.8.8.8/32» лежали двумя правилами на один адрес.
            from app.routing import canonical_ip

            self.value = canonical_ip(v).removesuffix("/32")
        if self.kind == "tag":
            from app import exitvia

            # Роли нод приводятся к нижнему регистру (headscale иначе тег не
            # примет), а правило хранило значение как ввели: «-> Web» не совпадало
            # с ролью web и не давало доступа ни к одному серверу.
            v = (self.value or "").strip().lower()
            self.value = v
            name = v[4:] if v.startswith("tag:") else v
            # Набор символов: значение уходит прямо в HuJSON-политику, где
            # двоеточие разделяет цель и порт. Тег с пробелом или двоеточием либо
            # меняет смысл правила, либо (чаще) заставляет headscale отвергнуть
            # политику ЦЕЛИКОМ — а поскольку правило уже сохранено, отвергаться
            # начнут и все последующие пуши: ACL замрёт на последней удачной версии.
            if not name or not _ROLE_NAME_RE.match(name):
                raise ValueError(
                    f"недопустимое имя роли {name!r}: латиница, цифры, дефис, точка, _"
                )
            # Служебные теги шлюзов выхода — не роли: правило на них выдавало бы
            # доступ к шлюзу (или от его имени) в обход галки «Шлюз выхода».
            if exitvia.is_service_tag(f"tag:{name}"):
                raise ValueError(
                    f"{name!r} — служебный тег шлюза выхода, он не роль: "
                    "доступ к шлюзу выдаётся обычными правилами на саму ноду"
                )
        return self


class AclRule(RequestModel):
    src: AclSelector
    dst: AclSelector
    # порт(ы): «*», «22», «5430», «80,443», «1000-2000»
    ports: str = Field(default="*", max_length=200)
    # Срок и заметка. None - поля в запросе нет: сервер сохранит то, что у
    # правила было (ruleterm.carry). Пустая строка - без срока, без заметки.
    expires_at: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=1000)
    # Когда выдано: ставит сервер, присланное значение не учитывается.
    created_at: str | None = Field(default=None, max_length=64)

    _ports = field_validator("ports")(validate_ports)

    @field_validator("expires_at")
    @classmethod
    def _check_expires(cls, v: str | None) -> str | None:
        """ISO 8601 с часовым поясом -> UTC. Без пояса не гадаем: ошибка на
        несколько часов продлила бы доступ."""
        if not v:
            return v
        try:
            moment = datetime.fromisoformat(v.strip())
            if moment.tzinfo is None:
                raise ValueError
            return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        except (ValueError, OverflowError):
            raise ValueError("срок доступа - дата и время с часовым поясом (ISO 8601)") from None

    @field_validator("note")
    @classmethod
    def _check_note(cls, v: str | None) -> str | None:
        """Одна строка до 200 символов: заметка идет в журнал и в алерты."""
        if v is None:
            return None
        v = " ".join("".join(ch if ch.isprintable() else " " for ch in v).split())
        if len(v) > 200:
            raise ValueError("заметка к правилу длиннее 200 символов")
        return v


class AccessCheckIn(RequestModel):
    """Проверка доступа: нода -> нода либо адрес, порт необязателен."""

    src: str = Field(min_length=1, max_length=32)
    dst_node: str = Field(default="", max_length=32)
    dst_ip: str = Field(default="", max_length=64)
    port: int | None = Field(default=None, ge=1, le=65535)

    @model_validator(mode="after")
    def _one_target(self) -> "AccessCheckIn":
        self.dst_ip = self.dst_ip.strip()
        if bool(self.dst_node) == bool(self.dst_ip):
            raise ValueError("укажите цель: ноду или IP-адрес")
        if self.dst_ip:
            try:
                self.dst_ip = str(ipaddress.ip_address(self.dst_ip))
            except ValueError:
                raise ValueError("цель проверки - один IP-адрес, без маски и порта") from None
        return self


class AccessCheckRule(BaseModel):
    origin: Literal["rule", "admin", "direction"]
    src: AclSelector
    dst: AclSelector
    ports: str
    expires_at: str = ""
    note: str = ""
    covers: bool


class AccessCheckHint(BaseModel):
    code: str
    name: str = ""


class AccessCheckOut(BaseModel):
    verdict: Literal["ok", "blocked", "direct"]
    rules: list[AccessCheckRule] = []
    problems: list[AccessCheckHint] = []
    notes: list[AccessCheckHint] = []
    via: str = ""
    dst_name: str = ""


class AclRulesIn(StepUpFields):
    rules: list[AclRule] = Field(default_factory=list, max_length=500)
    revision: str | None = None

    @field_validator("rules")
    @classmethod
    def _accepted_by_headscale(cls, v: list[AclRule]) -> list[AclRule]:
        """Правило, которое сейчас никого не касается, headscale не видит, и
        негодное значение сохранялось. Позже оно останавливало всю политику,
        вместе со снятием истекших доступов. Проверяем здесь, а не в AclRule:
        через него идет и показ уже сохраненных правил."""
        for r in v:
            if r.src.kind == "internet":
                raise ValueError("«Интернет» может быть только целью правила")
            for sel in (r.src, r.dst):
                if sel.kind == "tag" and not sel.value.removeprefix("tag:")[:1].isalpha():
                    raise ValueError("Имя роли начинается с латинской буквы")
        return v


class AgentIn(StepUpFields):
    # что нода должна анонсировать; применяет агент на самой ноде
    routes: list[str] = Field(default_factory=list, max_length=256)
    exit_node: bool = False
    # Какими их видело окно: к нынешним применяется только разница.
    base: list[str] | None = Field(default=None, max_length=256)
    exit_base: bool | None = None

    @field_validator("routes")
    @classmethod
    def _check_routes(cls, v: list[str]) -> list[str]:
        """Маршруты уходят на ноду и применяются там `tailscale set`, поэтому
        проверяем их здесь, а не полагаемся на поле ввода в UI.

        Отдельно про «0.0.0.0/0»: он валиден как маршрут, но означает exit-ноду.
        Пропустив его сюда, мы дали бы сделать ноду exit-нодой МИМО галки, у
        которой написано, чем это грозит — весь трафик клиента, а не выбранные
        адреса. Для этого есть exit_node.
        """
        from app.aclgen import touches_mesh

        out: list[str] = []
        for raw in v:
            r = (raw or "").strip()
            if not r:
                continue
            # перевод строки разорвал бы формат key=value, который парсит агент
            if any(c.isspace() for c in r):
                raise ValueError(f"в маршруте не должно быть пробелов: {r!r}")
            try:
                net = ipaddress.ip_network(r, strict=False)
            except ValueError:
                raise ValueError(f"неверный маршрут: {r!r}")
            if net.version != 4:
                raise ValueError(f"IPv6 не используется в этой сети: {r!r}")
            if net.prefixlen == 0:
                raise ValueError(
                    "0.0.0.0/0 — это exit-нода, а не маршрут: включается отдельной "
                    "галкой «Exit-node», потому что уводит ВЕСЬ трафик клиента"
                )
            if touches_mesh(r):
                raise ValueError(
                    f"{r!r} — адрес внутри самого меша; такой маршрут перехватывал "
                    "бы трафик к соседней ноде"
                )
            _wide_or_local(r)
            out.append(str(net))  # нормализуем: 1.2.3.4 → 1.2.3.4/32
        return out


class AgentOut(BaseModel):
    routes: list[str] = []
    exit_node: bool = False
    # Токен и команды с ним приходят только из /setup и /reissue (с паролем),
    # в остальных ответах они пустые.
    token: str = ""
    # Агент есть = он ПРИМЕНИЛ состояние и недавно выходил на связь. Одного
    # запроса по токену мало: его может сделать кто угодно, включая curl.
    installed: bool = False
    last_poll: str | None = None
    # подтверждение ПРИМЕНЕНИЯ (сам запрос состояния ничего не доказывает: ноде
    # достаточно дёргать свой URL, чтобы выглядеть живой, ничего не применяя)
    last_applied: str | None = None
    applied_hash: str = ""
    applied_current: bool = False  # применённое совпадает с текущим заданием
    # по токену ходят, но ничего не применяют: старый агент или чужой доступ
    polling_only: bool = False
    setup_oneline: str = ""
    remove_oneline: str = ""
    # агент на ноде свежий (версия его скрипта = той, что отдаёт панель). False —
    # он от прошлого релиза и новых возможностей не умеет; лечится переустановкой
    script_current: bool = True
    # Когда выдан токен. Срока жизни у него нет намеренно: сам собой
    # истёкший токен погасил бы агента на ноде без всякого повода, и узнавали бы об
    # этом по пропавшим маршрутам. Вместо срока - возраст на виду и кнопка перевыпуска.
    token_at: str | None = None


class ResolveHostIn(RequestModel):
    host: str = Field(min_length=1, max_length=253)


class ResolveHostOut(BaseModel):
    host: str = ""
    ips: list[str] = []  # A/AAAA-адреса (или сам host, если это уже IP/CIDR)
    note: str = ""


class AclRulesOut(BaseModel):
    rules: list[AclRule] = []
    generated: str = ""  # сгенерированный HuJSON (read-only превью)
    revision: str


# --- API-ключи headscale + инфо DNS/DERP ---

class ApiKeyOut(BaseModel):
    id: str
    prefix: str
    expiration: str | None = None
    created_at: str | None = None
    last_seen: str | None = None
    is_panel: bool = False  # ключ, которым ходит сама панель (не истекать!)


class StepUpIn(RequestModel):
    """Текущий пароль и, при включенной 2FA, код - для выдачи бэкапа или ключа."""

    password: str = Field(min_length=1, max_length=128)
    otp: str | None = Field(None, max_length=16)


class ElevationOut(BaseModel):
    """Подтверждение на несколько минут: шлется заголовком, а не в теле."""

    elevation_token: str
    expires_in: int


class ApiKeyCreateIn(StepUpIn):
    expiration_days: int = Field(default=90, ge=1, le=3650)


class ApiKeyCreatedOut(BaseModel):
    api_key: str  # полный ключ, показывается ОДИН раз
    prefix: str
    expiration: str | None = None


class ApiKeyExpireIn(RequestModel):
    prefix: str = Field(min_length=1, max_length=64)


class DnsInfo(BaseModel):
    magic_dns: bool = False
    base_domain: str = ""
    nameservers: list[str] = []
    search_domains: list[str] = []
    override_local_dns: bool = False
    split_repair_required: bool = False
    # версия настроек, которые меняет PUT /hs-info/dns
    revision: str = ""
    # зоны DNS, которые перехватывают имена далеко за пределами сети
    # (корень, зона верхнего уровня, публичный суффикс, обратные зоны)
    wide_zones: list[str] = []


class DerpInfo(BaseModel):
    embedded: bool = False
    urls: list[str] = []
    auto_update: bool = False


class HsInfoOut(BaseModel):
    server_url: str = ""
    dns: DnsInfo = DnsInfo()
    derp: DerpInfo = DerpInfo()
    ipv4_prefix: str = ""
    allocation: str = ""
    # Правка записана, но headscale ещё не перезапущен: флаг перезапуска лежит на
    # месте. Перезапускает его хостовый помощник, и если его не поставили (или он
    # сломан), правка так и не вступит в силу — молчать об этом нельзя.
    restart_pending: bool = False


class NetworkUpdateIn(RequestModel):
    # диапазон меша (headscale config.prefixes.v4) — обязательно внутри CGNAT
    # 100.64.0.0/10 (Tailscale). Тайлнет только IPv4 (v6 не используется).
    ipv4_prefix: str = Field(max_length=64)
    allocation: Literal["sequential", "random"] = "sequential"

    @field_validator("ipv4_prefix")
    @classmethod
    def _v4(cls, v: str) -> str:
        try:
            net = ipaddress.ip_network(v.strip(), strict=False)
        except ValueError as e:
            raise ValueError("Некорректный IPv4-диапазон (пример: 100.64.0.0/10)") from e
        if net.version != 4:
            raise ValueError("Нужен именно IPv4-диапазон")
        if not net.subnet_of(ipaddress.ip_network("100.64.0.0/10")):
            raise ValueError(
                "IPv4-диапазон должен быть внутри 100.64.0.0/10 (Tailscale CGNAT)"
            )
        return str(net)


class AuditEntryOut(BaseModel):
    ts: str | None = None
    username: str = ""
    action: str = ""
    target: str = ""
    detail: str = ""


class AuditDaysOut(BaseModel):
    days: int  # 0 - хранить всегда


class AuditDaysIn(StepUpFields):
    days: int = Field(ge=0, le=3650)


class HeadscaleLogsOut(BaseModel):
    available: bool = False
    text: str = ""
    note: str = ""


class SummaryOut(BaseModel):
    panel_version: str = ""
    headscale_url: str = ""
    headscale_ok: bool = False
    magic_dns: bool = False
    base_domain: str = ""
    nameservers: list[str] = []
    derp_embedded: bool = False
    nodes_total: int = 0
    servers: int = 0
    devices: int = 0
    online: int = 0
    last_backup: str = ""
    last_backup_at: str | None = None


class DnsUpdateIn(StepUpFields):
    magic_dns: bool = False
    base_domain: str = Field(default="", max_length=253)
    nameservers: list[str] = Field(default_factory=list, max_length=16)
    # Подменять ли резолвер на самих нодах. Выключено: сервер может ходить во
    # внутренний DNS, и отбирать его молча нельзя (см. _write_dns_config).
    override_local_dns: bool = False
    # Версия настроек, которые правили (DnsInfo.revision). Форма сохраняется
    # целиком, и вторая вкладка возвращала прежний базовый домен. Не прислали
    # (скрипты) - не сверяем.
    revision: str | None = Field(default=None, max_length=64)

    @field_validator("base_domain")
    @classmethod
    def _valid_domain(cls, v: str) -> str:
        v = v.strip().lower()
        if v and not _DOMAIN_RE.match(v):
            raise ValueError("Некорректный базовый домен (пример: noderoost.internal)")
        if v:
            from app.dnsrecords import wide_zone

            # MagicDNS уводит базовый домен целиком: «co.uk» как базовый домен
            # забрал бы у всех нод сети имена всех владельцев этого суффикса.
            reason = wide_zone(v)
            if reason:
                raise ValueError(
                    f"Базовый домен {v} слишком широкий ({reason}). "
                    "Укажите свой домен, например noderoost.internal"
                )
        return v

    @field_validator("nameservers")
    @classmethod
    def _valid_ns(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for x in v:
            x = x.strip()
            if not x:
                continue
            try:
                ipaddress.ip_address(x)
            except ValueError as e:
                raise ValueError(f"Некорректный IP DNS-сервера: {x}") from e
            # 100.100.100.100 - это сам резолвер клиента tailscale на ноде. Как
            # внешний резолвер он отправляет запрос самому себе: с подменой DNS на
            # нодах (override_local_dns) получается петля, и имена вне сети
            # перестают резолвиться на всех нодах разом.
            from app.dnsrecords import _is_mesh_resolver

            if _is_mesh_resolver(x):
                raise ValueError(
                    f"{x} - резолвер самого клиента на ноде, внешним DNS-сервером он "
                    "быть не может (запрос ушел бы по кругу). Укажите внешний резолвер"
                )
            if x not in out:
                out.append(x)
        return out

    @model_validator(mode="after")
    def _magic_needs_domain(self) -> "DnsUpdateIn":
        if self.magic_dns and not self.base_domain:
            raise ValueError("Для MagicDNS нужен базовый домен")
        return self


class DnsRecordIn(RequestModel):
    """Имя, которое панель раздаёт внутри меша.

    Цель — либо нода (адрес подставляется её текущий), либо адрес руками: так
    именуют то, до чего дотягиваются через подсеть за нодой (NAS, IPMI, камера),
    куда клиента не поставить.
    """

    name: str = Field(min_length=1, max_length=253)
    node_id: str = Field(default="", max_length=32)
    ip: str = Field(default="", max_length=64)
    # Выключенное имя не раздаётся нодам: внутри сети оно снова ведёт туда же,
    # куда снаружи. Так «внутрь» и «как обычно» переключаются, не теряя запись.
    enabled: bool = True
    # Выпускать ли для имени сертификат. Только для имён, ведущих на ноду: ключ
    # живёт на ней, и класть сертификат больше некуда.
    cert: bool = False
    # Проверять ли ширину зоны имени (dnsrecords.wide_record_error). Список
    # имен в API заменяется целиком, и там проверку делает сам обработчик: он
    # знает сохраненные записи (см. DnsRecordsUpdateIn).
    check_wide: ClassVar[bool] = True

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        v = v.strip().rstrip(".").lower()
        if not _DOMAIN_RE.match(v):
            raise ValueError(f"Некорректное имя: {v or '(пусто)'} (пример: nas.example.com)")
        if not cls.check_wide:
            return v
        from app.dnsrecords import wide_record_error

        # Имя уводит в MagicDNS свою зону на всех нодах сети (split DNS). Зона,
        # которая шире одного владельца, ломала бы им имена за пределами сети.
        error = wide_record_error(v)
        if error:
            raise ValueError(error)
        return v

    @field_validator("ip")
    @classmethod
    def _valid_ip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            return ""
        try:
            return str(ipaddress.ip_address(v))
        except ValueError as e:
            raise ValueError(f"Некорректный адрес: {v}") from e

    @model_validator(mode="after")
    def _one_target(self) -> "DnsRecordIn":
        if bool(self.node_id) == bool(self.ip):
            raise ValueError("У имени должна быть одна цель: либо нода, либо адрес")
        if self.cert and not self.node_id:
            raise ValueError(
                "Сертификат выпускается только для имени, ведущего на ноду: "
                "ключ генерится на ней, и положить его больше некуда"
            )
        return self


class DnsNodeRef(BaseModel):
    id: str = ""
    name: str = ""


class DnsRecordOut(BaseModel):
    name: str = ""
    node_id: str = ""
    node_name: str = ""  # для показа: id ноды администратору ни о чём не говорит
    ip: str = ""
    enabled: bool = True
    cert: bool = False
    # состояние сертификата для показа: ok | issuing | error | ""
    cert_status: str = ""
    cert_until: str = ""  # до какого числа действует
    cert_error: str = ""
    # на что имя ведёт внутри сети ПРЯМО СЕЙЧАС (у записи на ноду — её адреса)
    addresses: list[str] = []
    note: str = ""  # почему запись сейчас не раздаётся (нода удалена и т.п.)
    # Ноды, которые берут DNS из меша, но правила до цели имени у них нет: имя
    # подменит им внешний адрес на адрес в меше, и сервис для них пропадет
    unreachable: list[DnsNodeRef] = []


class DnsRecordListItem(DnsRecordIn):
    """Запись в списке PUT /hs-info/dns-records. Список заменяется целиком, и
    одна запись с широкой зоной, сохраненная до появления проверки, ломала бы
    любую правку (422). Ширину проверяет обработчик: новые такие имена
    запрещены, сохраненные пропускаются (маршрута они и так не получают)."""

    check_wide: ClassVar[bool] = False


class DnsRecordsUpdateIn(StepUpFields):
    records: list[DnsRecordListItem] = Field(default_factory=list, max_length=200)
    # Версия списка, который правили (DnsRecordsOut.revision). Список заменяется
    # целиком, и без нее вторая вкладка молча удаляла имена, добавленные в первой.
    # Не прислали (скрипты, работавшие с API раньше) - не сверяем.
    revision: str | None = None

    @model_validator(mode="after")
    def _no_dupes(self) -> "DnsRecordsUpdateIn":
        seen: set[str] = set()
        for r in self.records:
            if r.name in seen:
                raise ValueError(f"Имя встречается дважды: {r.name}")
            seen.add(r.name)
        return self


class CaInfo(BaseModel):
    """Корневой сертификат панели: есть ли он и что о нём показать."""

    exists: bool = False
    subject: str = ""
    not_after: str = ""
    fingerprint: str = ""  # по нему сверяют, что на устройство поставили ТОТ корень
    apple_fingerprint: str = ""  # то же для экземпляра, который ставят на iPhone, iPad и Mac
    # Домены, разрешённые корню СТАРОГО образца (пусто у нынешнего — он вместо
    # этого запрещает публичные).
    suffixes: list[str] = []
    # Сколько публичных доменов верхнего уровня корню запрещено
    blocked: int = 0
    # Сколько публичных доменов из текущего списка корень НЕ запрещает (список
    # обновился после выпуска корня - его пора выпустить заново)
    stale: int = 0
    # Корень только для TLS-серверов (EKU serverAuth, с 0.25.19)
    tls_only: bool = False
    # Команды установки сертификата на машину (пусто, если адрес control-сервера
    # не задан — без него ссылке неоткуда взяться)
    install_sh: str = ""
    install_ps1: str = ""
    # Ставить ли корень на ноды самим (агент + скрипт подключения)
    auto: bool = True


class CaSettingsIn(StepUpFields):
    """Автоустановка корня и — по явной просьбе — его перевыпуск."""

    auto: bool = True
    # ПЕРЕВЫПУСТИТЬ корень. Отдельным флагом, а не побочным эффектом сохранения
    # галочки: перевыпуск обесценивает всё, что подписано, и заставляет обойти
    # ноутбуки и телефоны заново.
    reissue: bool = False
    # Срок жизни нового корня, лет. Ставят его руками на каждое устройство,
    # поэтому короткий срок здесь — не безопасность, а обход всех машин заново.
    years: int = Field(default=20, ge=1, le=30)


class DnsRecordsOut(BaseModel):
    records: list[DnsRecordOut] = []
    revision: str = ""
    ca: CaInfo = CaInfo()
    # headscale уже знает про наш файл (иначе записи никуда не раздаются)
    active: bool = False
    restart_pending: bool = False


# --- метрики + алерты ---

class HistoryPoint(BaseModel):
    ts: str
    online: int
    total: int


class MetricsHistory(BaseModel):
    interval_seconds: int
    points: list[HistoryPoint] = []


class AlertConfigIn(StepUpFields):
    """Настройки канала алертов.

    Управляющие символы здесь запрещены не для красоты: эти значения панель раз
    в минуту пишет в файл пульса построчно (heartbeat.py), а хостовый сторож
    читает его первым совпадением grep. Перевод строки внутри значения дописал
    бы в пульс лишнюю строку ВЫШЕ настоящей - и сторож, который идёт от root вне
    контейнера, отправил бы токен бота на чужой адрес.
    """

    telegram_token: str = Field("", max_length=200)
    telegram_chat: str = Field("", max_length=200)
    telegram_api: str = Field("", max_length=400)
    webhook: str = Field("", max_length=400)
    # Сколько минут сервер или сама панель должны пролежать до алерта. None -
    # не менять сохраненное значение (старые клиенты про поле не знают).
    down_delay_minutes: int | None = Field(None, ge=0, le=24 * 60)
    # Версия настроек, которые правили (AlertConfigOut.revision). Не прислали
    # (открытая до обновления вкладка, скрипт) - не сверяем.
    revision: str | None = Field(None, max_length=64)

    @field_validator("telegram_token", "telegram_chat", "telegram_api", "webhook")
    @classmethod
    def _no_control_chars(cls, v: str) -> str:
        if any(ch < " " or ch == "\x7f" for ch in v):
            raise ValueError("управляющие символы в значении недопустимы")
        return v


class AlertConfigOut(BaseModel):
    telegram_token: str = ""
    telegram_chat: str = ""
    telegram_api: str = ""
    webhook: str = ""
    down_delay_minutes: int = 0
    enabled: bool = False
    revision: str = ""


class AlertTestResult(BaseModel):
    sent: bool
    errors: list[str] = []


# --- бэкапы ---

class BackupFileInfo(BaseModel):
    filename: str
    size: int
    created: str


class BackupRunResult(BaseModel):
    filename: str
    size: int
    problems: list[str] = []  # пусто = self-тест пройден


class BackupConfig(RequestModel):
    interval_hours: int = Field(default=24, ge=0, le=24 * 30)
    keep: int = Field(default=7, ge=1, le=365)


class DirectionIn(StepUpFields):
    """Направление: кто → куда → через какую ноду."""

    # кто ходит: конкретные ноды (src) либо группа целиком. Группа хранится
    # ГРУППОЙ, а не снимком списка, — новая нода подхватится сама.
    src_kind: Literal["node", "devices", "servers"] = "node"
    src: list[str] = Field(default_factory=list, max_length=200)
    # full УБРАН: полный туннель через subnet-маршруты оказался небезопасным (любая
    # нода с accept-routes и правом в интернет забирала широкие маршруты и текла в
    # туннель). «Весь трафик сервера через другой» делается exit-нодой (см. «Шлюз
    # выхода»). Поле оставлено для совместимости входа, но игнорируется.
    full: bool = False
    dst: str = Field(default="", max_length=253)  # домен, IP или подсеть
    via: str = Field(min_length=1, max_length=32, pattern=r"^[0-9]+$")  # id ноды-выхода
    # Тот же формат, что у AclRule.ports, и по той же причине: значение попадает
    # прямо в HuJSON-политику. Непроходной порт headscale отвергает целиком —
    # а поскольку направление уже сохранено, отвергаться начнут ВСЕ последующие
    # пуши политики, и ACL замрёт на последней удачной версии.
    ports: str = Field(default="*", max_length=200)

    _ports = field_validator("ports")(validate_ports)

    @model_validator(mode="after")
    def _check_src(self) -> "DirectionIn":
        if self.src_kind == "node":
            ids = [i.strip() for i in self.src if i.strip()]
            if not ids:
                raise ValueError("не выбрано ни одного источника")
            if not all(i.isdigit() for i in ids):
                raise ValueError("id ноды должен быть числом")
            self.src = ids
        else:
            self.src = []  # группа раскрывается при сборке политики
        if not self.dst.strip():
            raise ValueError("укажите адрес назначения")
        return self


class DirectionOut(BaseModel):
    id: str = ""
    src_kind: str = "node"
    src: list[str] = []
    full: bool = False
    dst: str = ""
    via: str = ""
    ports: str = "*"
    ips: list[str] = []  # во что резолвится dst сейчас
    resolved_at: str | None = None
    error: str = ""  # текст ошибки резолва (адреса при этом остаются прежними)
    active: bool = False  # маршрут реально раздаётся нодой-выходом
    via_agent: bool = False  # на ноде-выходе стоит агент (без него не применится)


class DirectionsOut(BaseModel):
    directions: list[DirectionOut] = []
