"""Простой in-memory лимитер: попытки входа (брутфорс) и публичные эндпоинты.

Панель работает одним процессом uvicorn, поэтому общего хранилища не нужно.
Ключ — обычно IP клиента. Окно и лимит подобраны консервативно; при
превышении — временная блокировка. Сбрасывается при рестарте (приемлемо).
"""

import ipaddress
import time
from collections import OrderedDict, deque

WINDOW = 300  # сек: окно подсчёта неудачных попыток
MAX_FAILURES = 10  # неудач в окне до блокировки
# Сек: сколько держится блокировка после превышения. Отсчитывается от последней
# неудачи, а не от окна подсчёта: раньше решение принималось по WINDOW, и через
# 5 минут блокировка снималась сама - получалось 10 попыток на каждые 5 минут
# вместо обещанных 15.
LOCKOUT = 900

# Публичные роуты по токену (/agent/*): доступны из любой точки
# интернета и на КАЖДЫЙ запрос читают настройки из БД — в том числе когда токен
# неизвестен. Лимит на источник, чтобы это нельзя было раскачать. Обращение с
# действующим токеном агента после проверки переносится со счетчика адреса на
# счетчик токена (тот же лимит на ноду): иначе полсотни нод за одним CGNAT
# упирались в общий лимит адреса, получали 429 и молча не применяли состояние.
PUBLIC_WINDOW = 60
PUBLIC_MAX = 60
# Верхняя граница числа отслеживаемых источников: сам счётчик не должен стать
# способом съесть память панели запросами с рандомных адресов.
_MAX_KEYS = 10_000

_failures: OrderedDict[str, deque[float]] = OrderedDict()
_hits: OrderedDict[str, deque[float]] = OrderedDict()


def _make_room(entries: OrderedDict[str, deque[float]], cutoff: float) -> bool:
    # Порядок - по последней принятой попытке. Отказы не продлевают окно.
    while entries and next(iter(entries.values()))[-1] <= cutoff:
        entries.popitem(last=False)
    # Переполнено живыми ключами - вытесняем самый давний, а не отказываем
    # новому: раньше 10 000 адресов атакующего закрывали /agent/* и вход для
    # всех остальных, и легальный агент получал 429 к своему следующему опросу.
    while len(entries) >= _MAX_KEYS:
        entries.popitem(last=False)
    return True


def source_key(ip: str) -> str:
    """Ключ лимита для адреса: IPv6 - по /64.

    Одному клиенту обычно выдают целую /64, и по полному адресу он получал бы
    новый счетчик на каждый адрес из нее."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is None:
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return ip


def _expire(times: deque[float], cutoff: float) -> None:
    while times and times[0] <= cutoff:
        times.popleft()


def too_many(
    key: str,
    *,
    limit: int = PUBLIC_MAX,
    window: int = PUBLIC_WINDOW,
    now: float | None = None,
) -> bool:
    """Регистрирует обращение и говорит, превышен ли лимит (скользящее окно)."""
    return take(key, limit=limit, window=window, now=now) is None


def take(
    key: str,
    *,
    limit: int = PUBLIC_MAX,
    window: int = PUBLIC_WINDOW,
    now: float | None = None,
) -> float | None:
    """То же, что too_many, но возвращает отметку принятого обращения (None -
    лимит превышен): по ней обращение можно потом вернуть через refund()."""
    if limit <= 0:
        return None
    t = _now(now)
    times = _hits.get(key)
    if times is None:
        if not _make_room(_hits, t - window):
            return None
        times = _hits[key] = deque()
    _expire(times, t - window)
    if len(times) >= limit:
        return None
    times.append(t)
    _hits.move_to_end(key)
    return t


def refund(key: str, at: float) -> None:
    """Вернуть обращение, принятое take(): оно засчитано другому ключу.

    Нужен для публичных ручек агента: обращение с действующим токеном считается
    по токену, а не по адресу, иначе ноды за одним NAT делили бы один счетчик.
    """
    times = _hits.get(key)
    if times is None:
        return
    try:
        times.remove(at)
    except ValueError:
        return
    # Пустую очередь не оставляем: _make_room смотрит на последний элемент.
    if not times:
        _hits.pop(key, None)


def _now(now: float | None) -> float:
    return time.monotonic() if now is None else now


def is_locked(key: str, *, now: float | None = None) -> bool:
    t = _now(now)
    times = _failures.get(key)
    if times is None:
        return False
    _expire(times, t - LOCKOUT)
    if not times:
        _failures.pop(key)
    # блокируем, пока в пределах LOCKOUT набрано >= MAX_FAILURES неудач
    return len(times) >= MAX_FAILURES


def record_failure(key: str, *, now: float | None = None) -> bool:
    """Регистрирует неудачную попытку. Возвращает True, если ИМЕННО эта попытка
    перевела ключ в состояние блокировки (для однократного алерта).

    Алерт - на каждом переходе в блокировку, а не только при быстром переборе:
    раньше требовалось 10 неудач за WINDOW, и подбор раз в полминуты блокировался
    молча - 10 попыток на каждые 15 минут без единого сигнала.
    """
    t = _now(now)
    times = _failures.get(key)
    if times is None:
        if not _make_room(_failures, t - LOCKOUT):
            return False
        times = _failures[key] = deque()
    _expire(times, t - LOCKOUT)
    if len(times) >= MAX_FAILURES:
        return False
    times.append(t)
    _failures.move_to_end(key)
    _blocked_noted.pop(key, None)
    return len(times) == MAX_FAILURES


class Attempt:
    """Попытка входа, засчитанная неудачей заранее - до первого await.

    Проверка блокировки и запись неудачи разнесены ожиданием БД и bcrypt; пачка
    параллельных запросов проходила проверку вся, пока ни один не дошел до
    записи, и получала по попытке каждый вместо десяти на ключ. Поэтому место
    занимаем сразу (atomically: между проверкой и записью нет await), а при
    исходе, который неудачей не является, освобождаем.
    """

    __slots__ = ("key", "at", "locks")

    def __init__(self, key: str, at: float, locks: bool):
        self.key, self.at, self.locks = key, at, locks

    def release(self) -> None:
        """Попытка не была неудачей (вход удался или нужен второй фактор)."""
        times = _failures.get(self.key)
        if times is None:
            return
        try:
            times.remove(self.at)
        except ValueError:
            return
        if not times:
            _failures.pop(self.key, None)


def reserve(key: str, *, now: float | None = None) -> Attempt | None:
    """Занять попытку: None, если ключ заблокирован (или некуда записать)."""
    t = _now(now)
    if is_locked(key, now=t):
        return None
    times = _failures.get(key)
    if times is None:
        if not _make_room(_failures, t - LOCKOUT):
            return None
        times = _failures[key] = deque()
    # одинаковые отметки времени различаем, иначе release снял бы чужую
    while t in times:
        t += 1e-6
    times.append(t)
    _failures.move_to_end(key)
    _blocked_noted.pop(key, None)
    return Attempt(key, t, len(times) == MAX_FAILURES)


# Ключи, для которых отказ по блокировке уже записан в журнал: на каждый запрос
# заблокированного клиента писать нечего, а журнал показывает только последние
# записи - поток "login_blocked" вытеснил бы из него сам след перебора.
_blocked_noted: dict[str, float] = {}


def note_blocked(key: str) -> bool:
    """True - первый отказ по текущей блокировке этого ключа (его и пишем в журнал)."""
    times = _failures.get(key)
    last = times[-1] if times else 0.0
    if _blocked_noted.get(key) == last:
        return False
    if len(_blocked_noted) >= _MAX_KEYS:
        _blocked_noted.clear()
    _blocked_noted[key] = last
    return True


def clear(key: str) -> None:
    _failures.pop(key, None)
    _blocked_noted.pop(key, None)
