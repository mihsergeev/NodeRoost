from datetime import datetime, timedelta, timezone

import pytest

from app import collector
from sqlalchemy import select

from app.config import Settings
from app.hs_client import HeadscaleError

NOW = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)


def _key(kid, *, age_days=30, used=False, reusable=False, expires_in_days=None, base=NOW):
    """Ключ в том виде, в каком его отдаёт headscale (camelCase, даты — RFC3339).

    `base` — от какого момента считать возраст и срок. У _keys_to_prune «сейчас»
    передаётся явно, поэтому ему годится фиксированная дата; _prune_preauthkeys
    смотрит на реальные часы, и там база обязана быть реальной — иначе тест
    зеленеет только в те дни, когда фиксированная дата ещё не прошла.
    """
    k = {
        "id": str(kid),
        "used": used,
        "reusable": reusable,
        "createdAt": (base - timedelta(days=age_days)).isoformat().replace("+00:00", "Z"),
    }
    if expires_in_days is not None:
        exp = base + timedelta(days=expires_in_days)
        k["expiration"] = exp.isoformat().replace("+00:00", "Z")
    return k


def test_prune_picks_expired_and_spent():
    keys = [
        _key(1, expires_in_days=-5),            # просрочен
        _key(2, used=True),                     # использован одноразовый
        _key(3, expires_in_days=+30),           # живой, ещё пригодится
        _key(4, used=True, reusable=True, expires_in_days=+30),  # многоразовый
    ]
    assert collector._keys_to_prune(keys, set(), 7, NOW) == ["1", "2"]


def test_prune_spares_young_keys():
    # отработал, но моложе порога — ещё может понадобиться для разбора
    keys = [_key(1, age_days=2, used=True), _key(2, age_days=2, expires_in_days=-1)]
    assert collector._keys_to_prune(keys, set(), 7, NOW) == []


def test_prune_spares_keys_of_live_nodes():
    """Ключ живой ноды не трогаем ни при каком возрасте: нода на него ссылается."""
    keys = [_key(1, age_days=90, used=True), _key(2, age_days=90, used=True)]
    assert collector._keys_to_prune(keys, {"1"}, 7, NOW) == ["2"]


def test_prune_spares_keys_without_created_at():
    # неизвестный возраст — не повод удалять
    keys = [_key(1, used=True)]
    keys[0].pop("createdAt")
    assert collector._keys_to_prune(keys, set(), 7, NOW) == []


def test_prune_parses_headscale_nanosecond_timestamps():
    """Даты headscale приходят с наносекундами — их обязано разбирать, иначе
    возраст ключа неизвестен и подчистка молча ничего не делает."""
    key = {
        "id": "1",
        "used": True,
        "reusable": False,
        "expiration": "2026-06-17T01:10:54.988145Z",
        "createdAt": "2026-06-17T00:10:55.068712199Z",
    }
    assert collector._keys_to_prune([key], set(), 7, NOW) == ["1"]


class _FakeClient:
    def __init__(self, keys, fail_on=()):
        self.keys = keys
        self.fail_on = set(fail_on)
        self.deleted: list[str] = []

    async def list_preauthkeys(self):
        return self.keys

    async def delete_preauthkey(self, key_id):
        if key_id in self.fail_on:
            raise HeadscaleError("headscale 500: key in use")
        self.deleted.append(key_id)


@pytest.fixture
def fake_hs(monkeypatch):
    def _install(keys, fail_on=()):
        client = _FakeClient(keys, fail_on)
        monkeypatch.setattr(collector, "get_client", lambda _s: client)
        return client

    return _install


async def test_prune_preauthkeys_deletes_and_spares(fake_hs):
    now = datetime.now(timezone.utc)
    client = fake_hs([
        _key(1, used=True, base=now),
        _key(2, expires_in_days=+30, base=now),
        _key(3, expires_in_days=-1, base=now),
    ])
    # нода, зарегистрированная ключом 1 → ключ переживает подчистку
    nodes = [{"id": "7", "preAuthKey": {"id": "1"}}]
    removed = await collector._prune_preauthkeys(Settings(preauth_retention_days=7), nodes)
    assert removed == 1
    assert client.deleted == ["3"]


async def test_prune_preauthkeys_disabled(fake_hs):
    client = fake_hs([_key(1, used=True, base=datetime.now(timezone.utc))])
    assert await collector._prune_preauthkeys(Settings(preauth_retention_days=0), []) == 0
    assert client.deleted == []


async def test_prune_preauthkeys_survives_delete_error(fake_hs):
    """Упрямый ключ не должен останавливать сметание остальных."""
    now = datetime.now(timezone.utc)
    client = fake_hs([_key(1, used=True, base=now), _key(2, used=True, base=now)], fail_on=["1"])
    removed = await collector._prune_preauthkeys(Settings(preauth_retention_days=7), [])
    assert removed == 1
    assert client.deleted == ["2"]


async def _expiry_alerts(session, monkeypatch, hours_left, warn_days=14):
    """Прогнать проверку срока ключа и вернуть тексты ушедших алертов."""
    from app import alerts, settings_store
    from app.models import NodeStatus

    session.add(NodeStatus(node_id="1", name="web", online=True))
    await session.commit()

    async def fake_cfg(*a, **k):
        return {"webhook": "https://hook.example"}

    sent: list[str] = []

    async def fake_send(cfg, text, link=None):
        sent.append(text)

    monkeypatch.setattr(settings_store, "get_alert_config", fake_cfg)
    monkeypatch.setattr(alerts, "send_alert", fake_send)
    exp = datetime.now(timezone.utc) + timedelta(hours=hours_left)
    node = {"id": "1", "name": "web", "expiry": exp.isoformat().replace("+00:00", "Z")}
    await collector._check_key_expiry(
        session, Settings(key_expiry_warn_days=warn_days), [node]
    )
    return sent


async def test_key_expiry_counts_last_day_as_one(session, monkeypatch):
    """До смерти ключа 40 минут — это «через 1 дн.», а не «через 0 дн.»."""
    sent = await _expiry_alerts(session, monkeypatch, hours_left=0.7)
    assert len(sent) == 1 and "через 1 дн." in sent[0]


async def test_key_expiry_rounds_up(session, monkeypatch):
    # 47 часов — почти двое суток; обрезание вниз показывало «1 дн.»
    sent = await _expiry_alerts(session, monkeypatch, hours_left=47)
    assert "через 2 дн." in sent[0]


async def test_key_expiry_silent_beyond_threshold(session, monkeypatch):
    # 14 суток и ещё 5 часов — порог в 14 дней ещё не перейдён
    assert await _expiry_alerts(session, monkeypatch, hours_left=14 * 24 + 5) == []


async def test_collect_once_runs_to_the_end(session_factory, monkeypatch):
    """Цикл сбора обязан доходить до конца.

    Он делает всё подряд — метрики, алерты, имена, подчистку ключей, самоисцеление
    ACL, — и падение посередине тихо отменяет ВСЁ, что стоит ниже: снаружи это
    выглядит как «часть панели просто не работает». Именно так и случилось: в
    коллекторе вызывался `certs.forget`, а импорта не было, и каждый цикл умирал
    на нём, унося с собой одобрение заказанных маршрутов, подчистку ключей и
    пересборку политики. Тест держит весь проход, а не отдельные его куски.
    """
    from app import settings_store
    from app.models import Certificate

    class _Client:
        async def get_nodes(self):
            return [{"id": "7", "name": "srv", "givenName": "srv", "online": True}]

        async def list_preauthkeys(self):
            return []

    monkeypatch.setattr(collector, "get_client", lambda _s: _Client())
    monkeypatch.setattr(collector.dnsrecords, "sync", lambda *a, **k: _false())
    monkeypatch.setattr(collector.policy_apply, "reconcile_policy", _none)

    async with session_factory() as s:
        await settings_store.set_dns_records(s, [{"name": "nas.mesh", "node_id": "7", "cert": True}])
        s.add(Certificate(name="ушедшее.mesh", node_id="7", status="ok", cert_pem="pem"))
        await s.commit()

    total = await collector.collect_once(session_factory, Settings(headscale_api_key="k"))
    assert total == 1
    async with session_factory() as s:
        # сертификат имени, которого больше нет в панели, убран — то есть проход
        # дошёл до этого места и пошёл дальше
        assert await s.get(Certificate, "ушедшее.mesh") is None


async def test_reconnected_gateway_transfers_clients_only_after_tag_is_restored(session_factory, monkeypatch):
    import json

    from app import settings_store
    from app.hs_client import HeadscaleError

    class Control:
        def __init__(self):
            self.nodes = {
                "91": {"id": "91", "givenName": "gateway-new", "ipAddresses": ["100.64.0.91"],
                       "preAuthKey": {"id": "100"}, "tags": []},
                "92": {"id": "92", "givenName": "client", "ipAddresses": ["100.64.0.92"], "tags": []},
                "93": {"id": "93", "givenName": "gateway", "ipAddresses": ["100.64.0.93"],
                       "preAuthKey": {"id": "101"}, "tags": []},
            }
            self.policy = ""
            self.fail_tag = True

        async def get_nodes(self):
            return list(self.nodes.values())

        async def get_node(self, nid):
            return self.nodes.get(nid)

        async def set_node_tags(self, nid, tags):
            assert nid == "91" and tags == ["tag:xgw-91"]
            assert "tag:xgw-91" in json.loads(self.policy)["tagOwners"]
            if self.fail_tag:
                raise HeadscaleError("тег временно не установлен")
            self.nodes[nid]["tags"] = tags

        async def get_policy(self):
            return {"policy": self.policy}

        async def set_policy(self, policy):
            self.policy = policy

        async def list_preauthkeys(self):
            return []

    hs = Control()
    monkeypatch.setattr(collector, "get_client", lambda _: hs)
    monkeypatch.setattr(collector.dnsrecords, "sync", lambda *a, **k: _false())
    async with session_factory() as session:
        await settings_store.set_node_meta(session, "90", kind="server", exit_gateway=True)
        await settings_store.set_node_meta(session, "92", exit_via=["90"], force_exit="90")
        await settings_store.set_agent_all(session, {
            "90": {"exit": True}, "92": {"use_exit": "100.64.0.90"},
        })
        old_meta = (await settings_store.get_node_meta(session))["90"]
        await settings_store.stash_node_meta(session, "gateway", old_meta, old_id="90", key_id="100")

    settings = Settings(headscale_api_key="fixture")
    await collector.collect_once(session_factory, settings)
    async with session_factory() as session:
        meta = await settings_store.get_node_meta(session)
        assert meta["92"]["force_exit"] == "90"
        assert "91" not in meta and "93" not in meta
    assert hs.nodes["91"]["tags"] == hs.nodes["93"]["tags"] == []

    hs.fail_tag = False
    await collector.collect_once(session_factory, settings)
    async with session_factory() as session:
        meta = await settings_store.get_node_meta(session)
        assert meta["92"]["force_exit"] == "91" and meta["92"]["exit_via"] == ["91"]
        assert meta["91"]["exit_gateway"] and "90" not in meta and "93" not in meta
        agents = await settings_store.get_agent_all(session)
        assert agents["92"]["use_exit"] == "100.64.0.91"
        assert agents["91"]["exit"] and "90" not in agents
    assert hs.nodes["91"]["tags"] == ["tag:xgw-91"] and hs.nodes["93"]["tags"] == []
    assert json.loads(hs.policy)["grants"][0]["via"] == ["tag:xgw-91"]


async def _false():
    return False


async def _none(*a, **k):
    return False


async def test_empty_node_list_does_not_wipe_the_network(session_factory, monkeypatch):
    """Пустой ответ control-сервера при непустой сети - сбой, а не «нод нет».

    Пройти такой цикл до конца значило бы запушить пустую политику (в Tailscale
    это «запрещено всё»), стереть имена внутри сети и всю историю статусов, и
    всё это молча: удаление статуса переходом не считается, алертов не будет.
    """
    from app.models import NodeMetricSample, NodeStatus

    pushed: list = []
    synced: list = []

    class _Client:
        def __init__(self, nodes):
            self._nodes = nodes

        async def get_nodes(self):
            return self._nodes

        async def list_preauthkeys(self):
            return []

    async def _sync(session, settings, raw):
        synced.append(raw)
        return False

    monkeypatch.setattr(collector.dnsrecords, "sync", _sync)
    monkeypatch.setattr(collector.policy_apply, "reconcile_policy", _none)

    node = {"id": "7", "name": "srv", "givenName": "srv", "online": True}
    monkeypatch.setattr(collector, "get_client", lambda _s: _Client([node]))
    assert await collector.collect_once(session_factory, Settings(headscale_api_key="k")) == 1

    # теперь control-сервер отвечает пустым списком
    monkeypatch.setattr(collector, "get_client", lambda _s: _Client([]))
    before = len(synced)
    with pytest.raises(collector.EmptyNodeList):
        await collector.collect_once(session_factory, Settings(headscale_api_key="k"))
    assert len(synced) == before, "файл имён внутри сети трогать нельзя"

    async with session_factory() as s:
        # статусы нод на месте, нулевой снимок метрики не записан
        assert (await s.scalars(select(NodeStatus))).all()
        totals = [m.total for m in (await s.scalars(select(NodeMetricSample))).all()]
        assert totals == [1]
    assert pushed == []
