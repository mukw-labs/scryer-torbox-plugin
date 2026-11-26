"""Disposable Scryer smoke-test backend. Only mounted by tests; excluded from the image."""

import os
from pathlib import Path

from aiohttp import web

from companion.models import Local
from companion.server import ENGINE, create_app


async def fixture():
    secret = os.environ["FIXTURE_SECRET"]
    root = Path("/downloads")
    root.mkdir(exist_ok=True)
    app = create_app(secret, Path("/tmp/state"), root, Local(free_bytes=0))
    cloud = web.Application()

    from provider import Provider

    mock = Provider()
    mock.key = os.environ["FIXTURE_KEY"]
    mock.origin = "http://127.0.0.1:18787"
    mock.files = {
        0: ("Scryer.Fixture.2025.720p.WEB-DL.mkv", Path("/fixture.mkv").read_bytes())
    }

    async def serve(request):
        if request.path == "/torrents/createtorrent" and mock.create_count == 1:
            data = Path("/fixture.mkv").read_bytes()
            mock.files = {
                i: (f"Signal.Fixture.S01E0{i + 1}.720p.WEB-DL.mkv", data)
                for i in range(2)
            }
        return await mock.handle(request)

    cloud.router.add_route("*", "/{tail:.*}", serve)

    async def mock_api(app):
        runner = web.AppRunner(cloud, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 18787)
        await site.start()
        app[ENGINE].api.base = "http://127.0.0.1:18787"

        def validate(url, key):
            if not url.startswith(mock.origin + "/file/"):
                raise ValueError("Unexpected mock URL")

        app[ENGINE].transfer.validate = validate
        try:
            yield
        finally:
            await runner.cleanup()

    app.cleanup_ctx.append(mock_api)
    return app


web.run_app(fixture(), port=8787, access_log=None)
