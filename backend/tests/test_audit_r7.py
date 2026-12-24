"""Регрессии седьмого аудита."""

import pytest
from fastapi import HTTPException

from app import settings_store
from tests.test_r4_fin import USER, _Control, _patch, _servers


async def test_direction_route_that_is_not_announced_yet_does_not_block_the_window(session, monkeypatch):
    """Маршрут направления одобрен, но нода его еще не раздает: окно маршрутов его
    не показывает, и любое сохранение получало отказ «снимите их там»."""
    from app.api import nodes as api_nodes
    from app.schemas import NodeRoutesIn

    hs = _Control(_servers("5"))
    _patch(monkeypatch, api_nodes, hs)
    hs.nodes["5"].update(availableRoutes=["192.168.7.0/24", "10.9.0.0/16"],
                         approvedRoutes=["192.168.7.0/24", "203.0.113.7/32"])
    await settings_store.set_routing(session, {"d1": {
        "src_kind": "devices", "src": [], "dst": "203.0.113.7", "via": "5",
        "ips": ["203.0.113.7/32"]}})

    async def save(*routes):
        await api_nodes._set_routes("5", NodeRoutesIn(routes=list(routes)), USER, session, True)
        return set(hs.nodes["5"]["approvedRoutes"])

    assert await save("192.168.7.0/24", "10.9.0.0/16") == {
        "192.168.7.0/24", "10.9.0.0/16", "203.0.113.7/32"}
    assert await save() == {"203.0.113.7/32"}
    # раздается и виден в окне: снять галку здесь по-прежнему нельзя
    hs.nodes["5"]["availableRoutes"].append("203.0.113.7/32")
    with pytest.raises(HTTPException) as refused:
        await save()
    assert refused.value.status_code == 400
