import httpx
import pytest

from app import alerts
from app.config import Settings
from tests.conftest import ADMIN_PASSWORD


@pytest.fixture(autouse=True)
def _panel_started_long_ago(monkeypatch):
    """Панель в тестах будто работает давно: молчание агентов считается от
    старта процесса, и иначе любой «старый» last_poll выглядел бы свежим."""
    from datetime import datetime, timezone

    monkeypatch.setattr(alerts, "_STARTED", datetime(2000, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(alerts, "_hs_down_since", None)


def test_err_text_hides_telegram_token():
    """httpx кладёт полный URL (с токеном бота) в текст HTTPStatusError, а он
    уходил в ответ /api/alerts/test, в audit_log и в логи. Токена быть не должно."""
    token = "123456:fake-token-example"
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    req = httpx.Request("POST", url)
    resp = httpx.Response(400, text='{"description":"chat not found"}', request=req)
    exc = httpx.HTTPStatusError(f"Client error for url '{url}'", request=req, response=resp)

    out = alerts._err_text(exc, token, url)
    assert token not in out and "fake-token" not in out
    assert "400" in out and "chat not found" in out  # диагностика сохранена


def test_err_text_hides_webhook_url():
    hook = "https://hooks.example.com/services/T000/B000/XXXXsecretXXXX"
    exc = RuntimeError(f"connection failed for {hook}")
    out = alerts._err_text(exc, hook)
    assert hook not in out and "XXXXsecret" not in out
    assert "RuntimeError" in out


async def test_reconcile_first_down_recovery(session):
    alerts._down_streak.clear()
    st = Settings(node_down_misses=2)
    # первое наблюдение — фиксируем статус, но НЕ алертим
    assert await alerts.reconcile_nodes(session, st, {"1": True}, {"1": "a"}) == []
    # 1-й офлайн — дебаунс, ещё не «упала»
    assert await alerts.reconcile_nodes(session, st, {"1": False}, {"1": "a"}) == []
    # 2-й офлайн подряд — объявляем падение
    assert await alerts.reconcile_nodes(session, st, {"1": False}, {"1": "a"}) == [
        ("1", False)
    ]
    # снова онлайн — восстановление сразу
    assert await alerts.reconcile_nodes(session, st, {"1": True}, {"1": "a"}) == [
        ("1", True)
    ]


async def test_reconcile_servers_only_grouped(session, monkeypatch):
    from app import settings_store

    alerts._down_streak.clear()
    st = Settings(node_down_misses=1, panel_url="https://panel.example")

    async def fake_cfg(*a, **k):
        return {"webhook": "https://hook.example"}

    monkeypatch.setattr(settings_store, "get_alert_config", fake_cfg)
    sent: list[tuple[str, str | None]] = []

    async def fake_send(cfg, text, link=None):
        sent.append((text, link))
        return []

    monkeypatch.setattr(alerts, "send_alert", fake_send)

    names = {"s1": "server-1", "s2": "server-2", "d1": "laptop"}
    kinds = {"s1": "server", "s2": "server", "d1": "device"}
    # первое наблюдение — онлайн, фиксируем
    await alerts.reconcile_nodes(
        session, st, {"s1": True, "s2": True, "d1": True}, names, kinds
    )
    sent.clear()
    # 2 сервера + 1 устройство падают в одном цикле (misses=1 → сразу)
    await alerts.reconcile_nodes(
        session, st, {"s1": False, "s2": False, "d1": False}, names, kinds
    )
    # одно сгруппированное сообщение, только серверы, устройство пропущено, ссылка — параметром
    assert len(sent) == 1
    text, link = sent[0]
    assert "2 сервера офлайн" in text
    assert "server-1" in text and "server-2" in text and "laptop" not in text
    assert link == "https://panel.example"


def test_tg_html_link():
    out = alerts._tg_html("🔴 NodeRoost: сервер «a» офлайн", "https://p.example")
    assert '<a href="https://p.example">NodeRoost</a>' in out
    assert out.startswith("🔴 <a href=")


async def test_reconcile_removes_gone_node(session):
    alerts._down_streak.clear()
    st = Settings()
    await alerts.reconcile_nodes(session, st, {"9": True}, {"9": "x"})
    # ноды больше нет в тайлнете → статус удаляется, переходов нет
    assert await alerts.reconcile_nodes(session, st, {}, {}) == []
    from app.models import NodeStatus
    from sqlalchemy import select

    assert list(await session.scalars(select(NodeStatus))) == []


async def _login(client):
    r = await client.post(
        "/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}
    )
    return r.json()["access_token"]


async def test_alerts_endpoints(client):
    token = await _login(client)
    h = {"Authorization": f"Bearer {token}"}
    r = await client.get("/api/alerts", headers=h)
    assert r.status_code == 200 and r.json()["enabled"] is False
    # тест без настроенных каналов → 400
    r = await client.post("/api/alerts/test", headers=h)
    assert r.status_code == 400


async def test_alerts_requires_auth(client):
    assert (await client.get("/api/alerts")).status_code == 401


async def test_selfcheck_debounces_and_reports_recovery(session, monkeypatch):
    """Падение control-сервера объявляем только после N подряд неудач (единичный
    таймаут при рестарте headscale — не повод будить), восстановление — сразу."""
    sent: list[str] = []

    async def fake_cfg(_s, _st):
        return {"telegram_token": "t", "telegram_chat": "c"}

    async def fake_send(_cfg, text, link=None):
        sent.append(text)
        return []

    monkeypatch.setattr(alerts.settings_store, "get_alert_config", fake_cfg)
    monkeypatch.setattr(alerts, "send_alert", fake_send)
    alerts._hs_up = None
    alerts._hs_fail_streak = 0
    st = Settings(node_down_misses=2)

    # первое наблюдение (живой) — фиксируем, молчим
    assert await alerts.reconcile_selfcheck(session, st, True) is None
    # первая неудача — ещё дребезг
    assert await alerts.reconcile_selfcheck(session, st, False) is None
    # вторая подряд — объявляем падение
    assert "недоступен" in (await alerts.reconcile_selfcheck(session, st, False) or "")
    # пока лежит — не спамим
    assert await alerts.reconcile_selfcheck(session, st, False) is None
    # поднялся — сообщаем сразу
    assert "снова доступен" in (await alerts.reconcile_selfcheck(session, st, True) or "")
    # и больше не повторяем
    assert await alerts.reconcile_selfcheck(session, st, True) is None
    assert len(sent) == 2


async def test_reconcile_agents_silent_and_recovery(session, monkeypatch):
    """Агент, который отзывался и замолчал, должен породить ровно один алерт —
    и ровно один при возвращении. Никогда не ставившийся агент и агент на
    упавшей ноде не алертятся вовсе."""
    from datetime import datetime, timedelta, timezone

    sent: list[str] = []

    async def fake_cfg(*a, **k):
        return {"webhook": "https://hook.example"}

    async def fake_send(cfg, text, link=None):
        sent.append(text)
        return []

    monkeypatch.setattr(alerts.settings_store, "get_alert_config", fake_cfg)
    monkeypatch.setattr(alerts, "send_alert", fake_send)
    alerts._agent_silent.clear()
    st = Settings(agent_silent_minutes=10)

    now = datetime.now(timezone.utc)
    fresh = (now - timedelta(minutes=1)).isoformat()
    stale = (now - timedelta(minutes=30)).isoformat()
    names = {"1": "srv-1", "2": "srv-2", "3": "srv-3", "4": "notebook"}

    # свежий опрос — тихо; агента не ставили (last_poll нет) — тоже тихо
    agents = {"1": {"last_poll": fresh, "last_applied": fresh}, "2": {}}
    assert await alerts.reconcile_agents(session, st, agents, names, {"1": True, "2": True}) == []

    # нода лежит — молчание агента объясняется падением, второй алерт был бы шумом
    # по токену сходили, а состояние ни разу не применяли - агента там нет: так
    # выглядит личная машина, по которой кто-то дёрнул токен руками
    agents = {"4": {"last_poll": stale}}
    assert await alerts.reconcile_agents(session, st, agents, names, {"4": True}) == []

    agents = {"3": {"last_poll": stale, "last_applied": stale}}
    assert await alerts.reconcile_agents(session, st, agents, names, {"3": False}) == []

    # нода жива, а агент замолчал — вот это инцидент
    assert await alerts.reconcile_agents(session, st, agents, names, {"3": True}) == ["srv-3"]
    # повторно не спамим
    assert await alerts.reconcile_agents(session, st, agents, names, {"3": True}) == []

    # снова отзывается — сообщаем один раз
    agents = {"3": {"last_poll": fresh, "last_applied": fresh}}
    assert await alerts.reconcile_agents(session, st, agents, names, {"3": True}) == ["srv-3"]
    assert await alerts.reconcile_agents(session, st, agents, names, {"3": True}) == []

    assert len(sent) == 2
    # текст должен читаться человеком, который открыл телефон и не помнит, что
    # такое агент: что случилось, чем грозит, что проверить
    assert "не забирает настройки" in sent[0]
    assert "30 мин" in sent[0]                       # сколько именно молчит
    assert "доступы и соединения работают" in sent[0]
    assert "noderoost-agent.timer" in sent[0]        # что проверить на сервере
    assert "снова забирает настройки" in sent[1]


async def test_reconcile_agents_disabled(session, monkeypatch):
    """agent_silent_minutes=0 полностью выключает проверку."""
    alerts._agent_silent.clear()
    agents = {"1": {"last_poll": "2020-01-01T00:00:00+00:00"}}
    st = Settings(agent_silent_minutes=0)
    assert await alerts.reconcile_agents(session, st, agents, {"1": "a"}, {"1": True}) == []


async def test_muted_node_does_not_alert_but_is_still_tracked(session, monkeypatch):
    """«Не беспокоить» глушит уведомление, а НЕ наблюдение: переход всё равно
    фиксируется и возвращается — иначе панель показывала бы устаревший статус."""
    from app import settings_store

    sent: list[str] = []

    async def fake_cfg(*a, **k):
        return {"webhook": "https://hook.example"}

    async def fake_send(cfg, text, link=None):
        sent.append(text)
        return []

    monkeypatch.setattr(settings_store, "get_alert_config", fake_cfg)
    monkeypatch.setattr(alerts, "send_alert", fake_send)
    alerts._down_streak.clear()
    st = Settings(node_down_misses=1)
    names, kinds = {"1": "srv-1"}, {"1": "server"}

    await alerts.reconcile_nodes(session, st, {"1": True}, names, kinds, {"1"})
    # нода упала — переход зафиксирован...
    assert await alerts.reconcile_nodes(session, st, {"1": False}, names, kinds, {"1"}) == [
        ("1", False)
    ]
    # ...но наружу не ушло ничего
    assert sent == []


async def test_unmuted_node_alerts_as_before(session, monkeypatch):
    from app import settings_store

    sent: list[str] = []

    async def fake_cfg(*a, **k):
        return {"webhook": "https://hook.example"}

    async def fake_send(cfg, text, link=None):
        sent.append(text)
        return []

    monkeypatch.setattr(settings_store, "get_alert_config", fake_cfg)
    monkeypatch.setattr(alerts, "send_alert", fake_send)
    alerts._down_streak.clear()
    st = Settings(node_down_misses=1)
    names, kinds = {"2": "srv-2"}, {"2": "server"}

    await alerts.reconcile_nodes(session, st, {"2": True}, names, kinds, set())
    await alerts.reconcile_nodes(session, st, {"2": False}, names, kinds, set())
    assert len(sent) == 1 and "srv-2" in sent[0]


async def test_muted_agent_silence_is_not_reported(session, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from app import settings_store

    async def fake_cfg(*a, **k):
        return {"webhook": "https://hook.example"}

    monkeypatch.setattr(settings_store, "get_alert_config", fake_cfg)
    monkeypatch.setattr(alerts, "send_alert", lambda *a, **k: None)
    alerts._agent_silent.clear()
    st = Settings(agent_silent_minutes=10)
    stale = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    agents = {"1": {"last_poll": stale}}
    assert (
        await alerts.reconcile_agents(session, st, agents, {"1": "a"}, {"1": True}, {"1"})
        == []
    )


async def test_single_node_alert_links_to_that_node(session, monkeypatch):
    """Алерт про ОДНУ ноду ведёт в её карточку, а не на общий список: искать
    упавшую ноду глазами в тревоге — лишний шаг. И иконка падения — огонёк."""
    from app import settings_store

    alerts._down_streak.clear()
    st = Settings(node_down_misses=1, panel_url="https://panel.example/")

    async def fake_cfg(*a, **k):
        return {"webhook": "https://hook.example"}

    monkeypatch.setattr(settings_store, "get_alert_config", fake_cfg)
    sent: list[tuple[str, str | None]] = []

    async def fake_send(cfg, text, link=None):
        sent.append((text, link))
        return []

    monkeypatch.setattr(alerts, "send_alert", fake_send)

    names, kinds = {"7": "db-1", "9": "db-2"}, {"7": "server", "9": "server"}
    await alerts.reconcile_nodes(session, st, {"7": True, "9": True}, names, kinds)
    sent.clear()

    await alerts.reconcile_nodes(session, st, {"7": False, "9": True}, names, kinds)
    text, link = sent[-1]
    assert text.startswith("🔥"), text
    assert link == "https://panel.example/#node-7"

    # упали двое разом — одной карточки мало, ведём на список
    pair = {"11": "app-1", "12": "app-2"}
    kinds2 = {"11": "server", "12": "server"}
    await alerts.reconcile_nodes(session, st, {"11": True, "12": True}, pair, kinds2)
    sent.clear()
    await alerts.reconcile_nodes(session, st, {"11": False, "12": False}, pair, kinds2)
    assert sent[-1][1] == "https://panel.example/"


async def _age_status(session, nid: str, minutes: int) -> None:
    """Сдвигает время смены статуса назад: «сервер лежит уже N минут»."""
    from datetime import datetime, timedelta, timezone

    from app.models import NodeStatus

    row = await session.get(NodeStatus, nid)
    row.changed_at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    await session.commit()


def _capture(monkeypatch, cfg: dict) -> list[tuple[str, str | None]]:
    from app import settings_store

    async def fake_cfg(*a, **k):
        return dict(cfg)

    sent: list[tuple[str, str | None]] = []

    async def fake_send(c, text, link=None):
        sent.append((text, link))
        return []

    monkeypatch.setattr(settings_store, "get_alert_config", fake_cfg)
    monkeypatch.setattr(alerts, "send_alert", fake_send)
    return sent


async def test_down_delay_skips_short_outage(session, monkeypatch):
    """Ночные работы на сети: сервер лежал пару минут - ни «офлайн», ни
    «снова онлайн». Статус в панели при этом меняется как обычно."""
    sent = _capture(monkeypatch, {"webhook": "https://hook.example", "down_delay_minutes": 30})
    alerts._down_streak.clear()
    st = Settings(node_down_misses=1)
    names, kinds = {"1": "srv-1"}, {"1": "server"}

    await alerts.reconcile_nodes(session, st, {"1": True}, names, kinds)
    assert await alerts.reconcile_nodes(session, st, {"1": False}, names, kinds) == [("1", False)]
    await _age_status(session, "1", 29)
    await alerts.reconcile_nodes(session, st, {"1": False}, names, kinds)
    assert await alerts.reconcile_nodes(session, st, {"1": True}, names, kinds) == [("1", True)]
    assert sent == []


async def test_down_delay_alerts_long_outage_once_and_recovery(session, monkeypatch):
    sent = _capture(monkeypatch, {"webhook": "https://hook.example", "down_delay_minutes": 30})
    alerts._down_streak.clear()
    st = Settings(node_down_misses=1)
    names, kinds = {"1": "srv-1", "2": "laptop"}, {"1": "server", "2": "device"}

    await alerts.reconcile_nodes(session, st, {"1": True, "2": True}, names, kinds)
    await alerts.reconcile_nodes(session, st, {"1": False, "2": False}, names, kinds)
    assert sent == []
    await _age_status(session, "1", 31)
    await _age_status(session, "2", 31)
    await alerts.reconcile_nodes(session, st, {"1": False, "2": False}, names, kinds)
    assert len(sent) == 1
    assert sent[0][0] == "🔥 NodeRoost: сервер «srv-1» офлайн уже 31 мин"
    # следующие циклы не повторяют алерт
    await alerts.reconcile_nodes(session, st, {"1": False, "2": False}, names, kinds)
    assert len(sent) == 1
    await _age_status(session, "1", 75)
    await alerts.reconcile_nodes(session, st, {"1": True, "2": True}, names, kinds)
    assert len(sent) == 2
    assert sent[1][0] == "✅ NodeRoost: сервер «srv-1» снова онлайн (был офлайн 1 ч 15 мин)"


async def test_down_delay_groups_servers(session, monkeypatch):
    sent = _capture(monkeypatch, {"webhook": "https://hook.example", "down_delay_minutes": 30})
    alerts._down_streak.clear()
    st = Settings(node_down_misses=1)
    names = {"1": "a", "2": "b"}

    await alerts.reconcile_nodes(session, st, {"1": True, "2": True}, names)
    await alerts.reconcile_nodes(session, st, {"1": False, "2": False}, names)
    await _age_status(session, "1", 40)
    await _age_status(session, "2", 35)
    await alerts.reconcile_nodes(session, st, {"1": False, "2": False}, names)
    assert [t for t, _ in sent] == ["🔥 NodeRoost: 2 сервера офлайн дольше 30 мин: a, b"]


async def test_upgrade_keeps_recovery_for_servers_already_down(session, monkeypatch):
    """После обновления сервер, о падении которого уже сообщили, не должен
    прийти повторным «офлайн», а его «снова онлайн» не должно потеряться."""
    from app import settings_store
    from app.models import AppSetting

    alerts._down_streak.clear()
    st = Settings(node_down_misses=1)
    names = {"1": "srv-1"}
    sent = _capture(monkeypatch, {"webhook": "https://hook.example"})
    await alerts.reconcile_nodes(session, st, {"1": True}, names)
    await alerts.reconcile_nodes(session, st, {"1": False}, names)
    assert len(sent) == 1
    # прежняя версия не знала про отметки об отправленных алертах
    await session.delete(await session.get(AppSetting, settings_store.ALERTS_DOWN_KEY))
    await session.commit()
    await _age_status(session, "1", 120)

    sent = _capture(monkeypatch, {"webhook": "https://hook.example", "down_delay_minutes": 30})
    await alerts.reconcile_nodes(session, st, {"1": False}, names)
    assert sent == []
    await alerts.reconcile_nodes(session, st, {"1": True}, names)
    assert [t for t, _ in sent] == ["✅ NodeRoost: сервер «srv-1» снова онлайн (был офлайн 2 ч)"]


async def test_muted_long_outage_stays_quiet(session, monkeypatch):
    sent = _capture(monkeypatch, {"webhook": "https://hook.example", "down_delay_minutes": 5})
    alerts._down_streak.clear()
    st = Settings(node_down_misses=1)
    names = {"1": "srv-1"}
    await alerts.reconcile_nodes(session, st, {"1": True}, names, None, {"1"})
    await alerts.reconcile_nodes(session, st, {"1": False}, names, None, {"1"})
    await _age_status(session, "1", 60)
    await alerts.reconcile_nodes(session, st, {"1": False}, names, None, {"1"})
    # «не беспокоить» сняли, пока сервер лежал: решение о падении уже принято
    await alerts.reconcile_nodes(session, st, {"1": False}, names, None, set())
    await alerts.reconcile_nodes(session, st, {"1": True}, names, None, set())
    assert sent == []


@pytest.mark.usefixtures("stepped_up")
async def test_alerts_down_delay_setting(client):
    token = await _login(client)
    h = {"Authorization": f"Bearer {token}"}
    body = {"telegram_token": "", "telegram_chat": "", "telegram_api": "", "webhook": ""}
    r = await client.put("/api/alerts", headers=h, json={**body, "down_delay_minutes": 30})
    assert r.status_code == 200 and r.json()["down_delay_minutes"] == 30
    # старая форма без поля задержку не сбрасывает
    r = await client.put("/api/alerts", headers=h, json=body)
    assert r.status_code == 200 and r.json()["down_delay_minutes"] == 30
    assert (await client.get("/api/alerts", headers=h)).json()["down_delay_minutes"] == 30
    r = await client.put("/api/alerts", headers=h, json={**body, "down_delay_minutes": 0})
    assert r.json()["down_delay_minutes"] == 0
    for bad in (-1, 1441, "30; rm"):
        r = await client.put("/api/alerts", headers=h, json={**body, "down_delay_minutes": bad})
        assert r.status_code == 422, bad


def test_alert_delay_value_is_always_a_small_integer():
    """Задержка уходит в файл пульса, который читает сторож от root."""
    from app import settings_store

    assert settings_store._delay_minutes("30") == 30
    assert settings_store._delay_minutes("30\nwebhook=x") == 0
    assert settings_store._delay_minutes(None) == 0
    assert settings_store._delay_minutes(-5) == 0
    assert settings_store._delay_minutes(10**9) == 1440


async def test_agents_are_not_silent_while_the_panel_itself_was_down(session, monkeypatch):
    """После простоя панели агенты не могли отметиться - это не их молчание."""
    from datetime import datetime, timedelta, timezone

    sent = _capture(monkeypatch, {"webhook": "https://hook.example"})
    alerts._agent_silent.clear()
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(alerts, "_STARTED", now - timedelta(minutes=2))
    stale = (now - timedelta(minutes=40)).isoformat()
    agents = {"1": {"last_poll": stale, "last_applied": stale}}
    st = Settings(agent_silent_minutes=10)
    assert await alerts.reconcile_agents(session, st, agents, {"1": "a"}, {"1": True}) == []
    # а если панель работает дольше порога - молчание настоящее
    monkeypatch.setattr(alerts, "_STARTED", now - timedelta(minutes=20))
    assert await alerts.reconcile_agents(session, st, agents, {"1": "a"}, {"1": True}) == ["a"]
    assert len(sent) == 1


async def test_silent_agents_are_grouped_and_respect_the_delay(session, monkeypatch):
    from datetime import datetime, timedelta, timezone

    sent = _capture(monkeypatch, {"webhook": "https://hook.example", "down_delay_minutes": 30})
    alerts._agent_silent.clear()
    now = datetime.now(timezone.utc)
    names = {"1": "a", "2": "b", "3": "c"}
    online = {k: True for k in names}
    st = Settings(agent_silent_minutes=10)
    quiet20 = (now - timedelta(minutes=20)).isoformat()
    agents = {k: {"last_poll": quiet20, "last_applied": quiet20} for k in names}
    # 20 минут меньше задержки 30 - короткий сбой сети не будит
    assert await alerts.reconcile_agents(session, st, agents, names, online) == []
    quiet40 = (now - timedelta(minutes=40)).isoformat()
    agents = {k: {"last_poll": quiet40, "last_applied": quiet40} for k in names}
    await alerts.reconcile_agents(session, st, agents, names, online)
    assert len(sent) == 1
    assert sent[0][0].startswith("🟠 NodeRoost: 3 агента не забирают настройки из панели")
    assert "a, b, c" in sent[0][0]
    fresh = now.isoformat()
    agents = {k: {"last_poll": fresh, "last_applied": fresh} for k in names}
    await alerts.reconcile_agents(session, st, agents, names, online)
    assert len(sent) == 2 and sent[1][0].startswith("✅ NodeRoost: 3 агента снова забирают")


async def test_down_alert_is_retried_when_no_channel_accepted_it(session, monkeypatch):
    from app import settings_store

    async def fake_cfg(*a, **k):
        return {"webhook": "https://hook.example"}

    attempts: list[str] = []
    fail = [True]

    async def fake_send(cfg, text, link=None):
        attempts.append(text)
        return ["Webhook: HTTP 502"] if fail[0] else []

    monkeypatch.setattr(settings_store, "get_alert_config", fake_cfg)
    monkeypatch.setattr(alerts, "send_alert", fake_send)
    alerts._down_streak.clear()
    st = Settings(node_down_misses=1)
    names, kinds = {"1": "srv-1"}, {"1": "server"}
    await alerts.reconcile_nodes(session, st, {"1": True}, names, kinds)
    await alerts.reconcile_nodes(session, st, {"1": False}, names, kinds)
    assert len(attempts) == 1
    fail[0] = False
    await alerts.reconcile_nodes(session, st, {"1": False}, names, kinds)
    assert len(attempts) == 2 and "офлайн" in attempts[1]
    await alerts.reconcile_nodes(session, st, {"1": False}, names, kinds)
    assert len(attempts) == 2
    await alerts.reconcile_nodes(session, st, {"1": True}, names, kinds)
    assert len(attempts) == 3 and "снова онлайн" in attempts[2]


def test_group_alert_lists_a_bounded_number_of_names():
    names = [f"srv-{i}" for i in range(200)]
    text = alerts._fmt_group(names, False)
    assert "srv-29" in text and "srv-30" not in text and "и еще 170" in text
    assert len(text) < 1000


async def test_selfcheck_waits_for_the_down_delay(session, monkeypatch):
    from datetime import datetime, timedelta, timezone

    sent = _capture(monkeypatch, {"webhook": "https://hook.example", "down_delay_minutes": 30})
    alerts._hs_up = None
    alerts._hs_fail_streak = 0
    st = Settings(node_down_misses=2)
    assert await alerts.reconcile_selfcheck(session, st, True) is None
    assert await alerts.reconcile_selfcheck(session, st, False) is None
    assert await alerts.reconcile_selfcheck(session, st, False) is None  # лежит меньше задержки
    monkeypatch.setattr(alerts, "_hs_down_since", datetime.now(timezone.utc) - timedelta(minutes=31))
    assert "недоступен" in (await alerts.reconcile_selfcheck(session, st, False) or "")
    assert "снова доступен" in (await alerts.reconcile_selfcheck(session, st, True) or "")
    # короткий провал после восстановления снова не будит
    assert await alerts.reconcile_selfcheck(session, st, False) is None
    assert await alerts.reconcile_selfcheck(session, st, False) is None
    assert await alerts.reconcile_selfcheck(session, st, True) is None
    assert len(sent) == 2


@pytest.mark.parametrize("told, seen_down_first", [(True, False), (True, True), (False, False)])
async def test_recovery_through_reconnect_is_told(session, monkeypatch, told, seen_down_first):
    """Упавший сервер вернули через «Переподключить»: у него новый id."""
    from app import settings_store

    sent = _capture(monkeypatch, {"webhook": "https://hook.example"})
    alerts._down_streak.clear()
    st = Settings(node_down_misses=1)
    muted = set() if told else {"1"}
    names, kinds = {"1": "srv-1", "2": "srv-1", "9": "x"}, {"1": "server", "2": "server", "9": "server"}
    await alerts.reconcile_nodes(session, st, {"1": True, "9": True}, names, kinds, muted)
    await alerts.reconcile_nodes(session, st, {"1": False, "9": True}, names, kinds, muted)
    assert len(sent) == int(told)
    await settings_store.stash_node_meta(
        session, "srv-1", {"kind": "server"}, old_id="1", key_id="7", until="2999-01-01T00:00:00+00:00")
    # прежняя запись удалена, новой еще нет
    await alerts.reconcile_nodes(session, st, {"9": True}, names, kinds)
    assert await settings_store.claim_pending_meta(
        session, [{"id": "2", "givenName": "srv-1", "preAuthKey": {"id": "7"}}]) == 1
    if seen_down_first:  # вошла и пропала раньше, чем ее увидели
        await alerts.reconcile_nodes(session, st, {"2": False, "9": True}, names, kinds)
        assert len(sent) == 1
    await alerts.reconcile_nodes(session, st, {"2": True, "9": True}, names, kinds)
    assert [t for t, _ in sent[1:]] == (["✅ NodeRoost: сервер «srv-1» снова онлайн"] if told else [])
    await alerts.reconcile_nodes(session, st, {"2": True, "9": True}, names, kinds)
    assert len(sent) == (2 if told else 0)
    assert await settings_store.get_alerted_down(session) == {}


async def test_mark_of_an_abandoned_reconnect_is_dropped(session, monkeypatch):
    from app import settings_store

    _capture(monkeypatch, {"webhook": "https://hook.example"})
    await settings_store.set_alerted_down(session, {"1": "sent"})
    await settings_store.stash_node_meta(
        session, "srv-1", {}, old_id="1", key_id="7", until="2026-01-01T00:00:00+00:00")
    await alerts.reconcile_nodes(session, Settings(), {"9": True}, {"9": "x"})
    assert await settings_store.get_alerted_down(session) == {}
