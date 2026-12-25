"""Регрессии девятого аудита."""

import pytest

from tests.test_dnsrecords import _login, api_settings, hs_env  # noqa: F401 - hs_env это фикстура


async def _headers(client) -> dict:
    return {"Authorization": f"Bearer {await _login(client)}"}


@pytest.mark.usefixtures("stepped_up")
async def test_an_old_alerts_window_does_not_replace_the_token_with_its_mask(client):
    h = await _headers(client)
    url = "/api/alerts"
    body = {"telegram_token": "1:first-1111", "telegram_chat": "5", "telegram_api": "", "webhook": "",
            "down_delay_minutes": 0}
    old = (await client.put(url, headers=h, json=body)).json()
    assert old["telegram_token"] == "...1111"
    fresh = (await client.put(url, headers=h, json={**body, "telegram_token": "1:second-2222"})).json()
    assert fresh["revision"] != old["revision"]

    stale = {**body, "telegram_token": "...1111", "down_delay_minutes": 30}
    # и вкладка новой панели, и открытая до обновления (версию не шлет)
    for extra in ({"revision": old["revision"]}, {}):
        r = await client.put(url, headers=h, json={**stale, **extra})
        assert r.status_code == 409, r.text
    # другое поле: чужая правка чата тоже не теряется
    r = await client.put(url, headers=h, json={
        **body, "telegram_token": "...2222", "telegram_chat": "6", "revision": old["revision"]})
    assert r.status_code == 409, r.text
    assert (await client.get(url, headers=h)).json() == fresh

    r = await client.put(url, headers=h, json={
        **body, "telegram_token": "...2222", "down_delay_minutes": 30, "revision": fresh["revision"]})
    assert r.status_code == 200 and r.json()["telegram_token"] == "...2222", r.text
    # ответ потерялся, форму отправили еще раз: сохранять нечего, это не отказ
    r = await client.put(url, headers=h, json={
        **body, "telegram_token": "...2222", "down_delay_minutes": 30, "revision": fresh["revision"]})
    assert r.status_code == 200, r.text


@pytest.mark.usefixtures("stepped_up")
async def test_an_old_dns_window_does_not_bring_back_the_base_domain(client, hs_env, monkeypatch):  # noqa: F811
    class Hs:
        async def get_nodes(self):
            return []

    monkeypatch.setattr(api_settings, "get_client", lambda _s: Hs())
    h = await _headers(client)
    url = "/api/hs-info/dns"
    seen = (await client.get("/api/hs-info", headers=h)).json()["dns"]
    body = {"magic_dns": True, "base_domain": "corp.internal", "nameservers": ["9.9.9.9"]}
    r = await client.put(url, headers=h, json={**body, "revision": seen["revision"]})
    assert r.status_code == 200, r.text

    stale = {"magic_dns": seen["magic_dns"], "base_domain": seen["base_domain"],
             "nameservers": ["1.1.1.1"], "revision": seen["revision"]}
    r = await client.put(url, headers=h, json=stale)
    assert r.status_code == 409, r.text
    now = (await client.get("/api/hs-info", headers=h)).json()["dns"]
    assert (now["base_domain"], now["nameservers"]) == ("corp.internal", ["9.9.9.9"])
    # повтор уже сохраненного со старой версией - не отказ
    r = await client.put(url, headers=h, json={**body, "revision": seen["revision"]})
    assert r.status_code == 200, r.text
