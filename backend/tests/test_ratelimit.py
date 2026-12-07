from app import ratelimit


def test_public_limit_trips_after_max():
    ratelimit._hits.clear()
    t = 1000.0
    # ровно лимит — ещё пускаем
    for i in range(ratelimit.PUBLIC_MAX):
        assert ratelimit.too_many("1.2.3.4", now=t + i * 0.1) is False
    # следующий сверх лимита — отбой
    assert ratelimit.too_many("1.2.3.4", now=t + 1) is True


def test_public_limit_is_per_source():
    ratelimit._hits.clear()
    t = 1000.0
    for i in range(ratelimit.PUBLIC_MAX + 5):
        ratelimit.too_many("1.2.3.4", now=t + i * 0.1)
    # чужой адрес не должен пострадать от соседа
    assert ratelimit.too_many("5.6.7.8", now=t) is False


def test_window_slides():
    ratelimit._hits.clear()
    t = 1000.0
    for i in range(ratelimit.PUBLIC_MAX + 5):
        ratelimit.too_many("1.2.3.4", now=t + i * 0.1)
    assert ratelimit.too_many("1.2.3.4", now=t + 1) is True
    # окно прошло — счётчик снова чист
    assert ratelimit.too_many("1.2.3.4", now=t + ratelimit.PUBLIC_WINDOW + 1) is False


def test_keys_are_pruned_not_grown_forever():
    """Счётчик сам по себе не должен становиться способом съесть память панели
    запросами с рандомных адресов."""
    ratelimit._hits.clear()
    t = 1000.0
    for i in range(ratelimit._MAX_KEYS + 50):
        ratelimit.too_many(f"10.0.{i // 256}.{i % 256}", now=t)
    assert len(ratelimit._hits) == ratelimit._MAX_KEYS
    # все записи протухли → следующий вызов подчищает их
    ratelimit.too_many("1.2.3.4", now=t + ratelimit.PUBLIC_WINDOW + 1)
    assert len(ratelimit._hits) < ratelimit._MAX_KEYS


def test_rejected_hits_do_not_extend_or_grow_the_window(monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(ratelimit, "_hits", OrderedDict())
    assert not ratelimit.too_many("source", limit=2, now=1000)
    assert not ratelimit.too_many("source", limit=2, now=1001)
    for _ in range(100):
        assert ratelimit.too_many("source", limit=2, now=1059)
    assert list(ratelimit._hits["source"]) == [1000, 1001]
    assert not ratelimit.too_many("source", limit=2, now=1060)


def test_slow_guessing_still_raises_the_lockout_alert(monkeypatch):
    """Блокировка от медленного подбора тоже сообщается (раньше алерт требовал
    10 неудач за WINDOW, а блокировка - за LOCKOUT, и подбор раз в 35 с молчал)."""
    from collections import OrderedDict

    monkeypatch.setattr(ratelimit, "_failures", OrderedDict())
    step = 35.0
    results = [ratelimit.record_failure("slow", now=1000 + i * step) for i in range(ratelimit.MAX_FAILURES)]
    assert results[-1] is True and not any(results[:-1])
    assert ratelimit.is_locked("slow", now=1000 + ratelimit.MAX_FAILURES * step)


def test_reserved_attempt_counts_until_released(monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(ratelimit, "_failures", OrderedDict())
    attempts = [ratelimit.reserve("k", now=1000) for _ in range(ratelimit.MAX_FAILURES)]
    assert all(attempts) and attempts[-1].locks and not attempts[0].locks
    assert ratelimit.reserve("k", now=1000) is None
    attempts[0].release()
    again = ratelimit.reserve("k", now=1000)
    assert again is not None and again.locks
    assert ratelimit.note_blocked("k") is True
    assert ratelimit.note_blocked("k") is False


def test_ipv6_sources_are_limited_per_64():
    assert ratelimit.source_key("2001:db8:1:2:aaaa::1") == "2001:db8:1:2::/64"
    assert ratelimit.source_key("2001:db8:1:2:bbbb::9") == "2001:db8:1:2::/64"
    assert ratelimit.source_key("203.0.113.7") == "203.0.113.7"
    assert ratelimit.source_key("::ffff:203.0.113.7") == "::ffff:203.0.113.7"
    assert ratelimit.source_key("unknown") == "unknown"


def test_full_table_evicts_the_oldest_instead_of_refusing_newcomers(monkeypatch):
    """10 000 адресов атакующего не должны закрывать /agent/* для всех остальных."""
    from collections import OrderedDict

    monkeypatch.setattr(ratelimit, "_hits", OrderedDict())
    monkeypatch.setattr(ratelimit, "_failures", OrderedDict())
    t = 1000.0
    for i in range(ratelimit._MAX_KEYS):
        ratelimit.too_many(f"flood-{i}", now=t)
        ratelimit.record_failure(f"flood-{i}", now=t)
    assert ratelimit.too_many("agent", now=t + 1) is False
    assert ratelimit.is_locked("admin", now=t + 1) is False
    assert ratelimit.reserve("admin", now=t + 1) is not None
