"""Read-only connectivity check. Both explicit opt-in and a key are required."""

import os
import sqlite3

import aiohttp
import pytest

from companion.api import Api


@pytest.mark.skipif(
    os.environ.get("TORBOX_LIVE_TEST") != "1" or not os.environ.get("TORBOX_API_KEY"),
    reason="opt-in TorBox connection test",
)
async def test_live_account():
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30)
    ) as session:
        db = sqlite3.connect(":memory:")
        try:
            account = await Api(session, db).account(os.environ["TORBOX_API_KEY"])
        finally:
            db.close()
        assert account.id is not None
