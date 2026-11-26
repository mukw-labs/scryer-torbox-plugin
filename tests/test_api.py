import json
import time

import pytest

from companion.api import fingerprint
from companion.models import Fault


@pytest.mark.parametrize(
    "status,body,code",
    [
        (200, b'{"success":false,"error":"BAD_TOKEN"}', "auth_failed"),
        (401, b"unauthorized", "auth_failed"),
        (200, b"{", "temporary"),
        (200, b'{"success":"true","data":null}', "temporary"),
        (503, b"service unavailable", "upstream_unavailable"),
        (429, b"busy", "rate_limited"),
    ],
)
async def test_application_and_transport_errors(rig, status, body, code):
    rig.cloud.answers["/user/me"] = (status, body, {"Retry-After": "17"})
    with pytest.raises(Fault) as err:
        await rig.engine.api.account(rig.cloud.key)
    assert err.value.code == code and rig.cloud.key not in str(err.value)
    if status in (429, 503):
        assert err.value.delay >= 17


async def test_shared_poll_pagination(rig):
    rig.cloud.remote["usenet"] = [
        dict(id=i, name=str(i), hash=str(i)) for i in range(105)
    ]
    import asyncio

    calls = [rig.engine.api.listing(rig.cloud.key, "usenet", 30) for _ in range(4)]
    assert all(len(r) == 105 for r in await asyncio.gather(*calls))
    assert rig.cloud.calls.count("/usenet/mylist") == 2


async def test_budget_survives_restart(rig):
    b = rig.engine.api.budgets
    token = fingerprint(rig.cloud.key)
    b.take(token, "create", [("shared", 1, 3600)])
    rig.restart()
    with pytest.raises(Fault):
        rig.engine.api.budgets.take(token, "async-create", [("shared", 1, 3600)])
    rig.engine.api.budgets.take("different", "create", [("shared", 1, 3600)])


async def test_server_headers(rig):
    rig.cloud.answers["/user/me"] = (
        200,
        json.dumps({"success": True, "data": {"id": 1, "plan": 2}}).encode(),
        {
            "X-RateLimit-Limit": "300",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(int(time.time() + 100)),
        },
    )
    await rig.engine.api.account(rig.cloud.key)
    rig.engine.api.cache.clear()
    with pytest.raises(Fault) as err:
        await rig.engine.api.account(rig.cloud.key)
    assert err.value.delay >= 98


async def test_standard_window_and_shared_create_cooldown(rig):
    budgets = rig.engine.api.budgets
    token = fingerprint(rig.cloud.key)
    for i in range(300):
        budgets.take(token, "/user/me" if i % 2 else "/torrents/mylist")
    with pytest.raises(Fault, match="budget"):
        budgets.take(token, "/usenet/mylist")
    common = [("torrents/operator", 30, 3600)]
    budgets.observe(
        token, "/torrents/createtorrent", {"Retry-After": "42"}, 429, common
    )
    with pytest.raises(Fault) as deferred:
        budgets.take(token, "/torrents/asynccreatetorrent", common)
    assert deferred.value.delay >= 41
