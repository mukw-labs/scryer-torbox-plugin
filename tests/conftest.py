import base64
import contextlib
import secrets
from types import SimpleNamespace

import aiohttp
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from provider import Provider

from companion.api import Api
from companion.engine import Engine
from companion.models import Local, Message
from companion.server import ENGINE, TOKEN, command, execute
from companion.storage import Store
from companion.transfer import Transfer


def add_request(protocol="torrents"):
    source = (
        {"kind": "magnet_uri", "magnet_uri": "magnet:?xt=urn:btih:" + "ab" * 20}
        if protocol == "torrents"
        else {
            "kind": "nzb",
            "nzb_bytes_base64": base64.b64encode(
                b'<nzb><file poster="test"/></nzb>'
            ).decode(),
            "source_password": "from-indexer",
        }
    )
    return {
        "source": source,
        "release": {"release_title": "Show S01", "download_id": "scryer-id"},
        "title": {"title_name": "Show", "media_facet": "series"},
        "routing": {"isolation_value": "tv"},
    }


@pytest_asyncio.fixture
async def rig(tmp_path):
    cloud = Provider()
    upstream = web.Application()
    upstream.router.add_route("*", "/{tail:.*}", cloud.handle)
    async with (
        TestServer(upstream) as upstream_server,
        aiohttp.ClientSession(auto_decompress=False) as session,
        contextlib.AsyncExitStack() as stack,
    ):
        cloud.origin = str(upstream_server.make_url("")).rstrip("/")
        secret = secrets.token_urlsafe(32)
        root = tmp_path / "downloads"
        root.mkdir()

        def start():
            store = Store(tmp_path / "state", secret)
            api = Api(session, store.db, cloud.origin)

            def allow_mock(url, key):
                assert url.startswith(cloud.origin + "/file/") and key not in url

            return Engine(
                store,
                api,
                Transfer(store, api, session, root, Local(free_bytes=0), allow_mock),
            )

        t = SimpleNamespace(
            cloud=cloud, engine=start(), secret=secret, root=root, settings={}
        )

        def restart():
            t.engine.store.close()
            t.engine = start()

        t.restart = restart

        async def run(op, request=None, ns="test"):
            return await execute(
                t.engine,
                cloud.key,
                Message(
                    instance=ns,
                    settings=t.settings,
                    command={"operation": op, "request": request or {}},
                ),
            )

        async def step(uid):
            t.engine.api.cache.clear()
            await t.engine.work(t.engine.store.job(uid))
            return t.engine.store.job(uid)

        t.run, t.step = run, step
        app = web.Application()
        app[ENGINE] = t.engine
        app[TOKEN] = secret
        app.router.add_post("/v1/command", command)
        t.http = await stack.enter_async_context(TestClient(TestServer(app)))
        try:
            yield t
        finally:
            t.engine.store.close()
