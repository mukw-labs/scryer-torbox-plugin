import asyncio
import base64
import binascii
import contextlib
import hmac
import logging
import os
from pathlib import Path

import aiohttp
from aiohttp import web
from pydantic import ValidationError

from .api import Api
from .engine import Engine
from .models import Fault, Local, Message
from .storage import Store
from .transfer import PublicResolver, Transfer

ENGINE = web.AppKey("engine", Engine)
TOKEN = web.AppKey("token", str)


async def execute(engine, key, message):
    store = engine.store
    ns, op, req = message.instance, message.command.operation, message.command.request
    settings = message.settings
    client = store.client(ns)
    known = False
    if client:
        old, previous = store.config(ns)
        known = hmac.compare_digest(old, key)
    if not known or op in ("add", "test_connection"):
        account = await engine.api.account(key)
    if not known or previous != settings:
        store.save_client(ns, client["account"] if known else account.id, key, settings)
    if op == "test_connection":
        expires = account.premium_expires_at
        return f"TorBox plan {account.plan}, Usenet {'available' if account.usenet else 'unavailable'}, additional slots {account.additional_concurrent_slots}, expiry {expires.date() if expires else 'unreported'}."
    if op == "status":
        return dict(
            version="0.1.0",
            remote_output_roots=[str(engine.transfer.root)],
            removes_completed_downloads=False,
        )
    if op == "add":
        job = store.add(ns, req, account.usenet)
        engine.wake.set()
        return {
            "client_item_id": job["id"],
            "info_hash": job["digest"] if job["protocol"] == "torrents" else None,
        }
    if op.startswith("list_"):
        base = op.removesuffix("_scoped")
        if base not in (
            "list_queue",
            "list_history",
            "list_completed",
            "list_recent_completed",
        ):
            raise Fault("Unsupported listing.", "unsupported")
        completed = base != "list_queue"
        condition = (
            "phase='ready'" if completed else "phase NOT IN ('imported','cancelled')"
        )
        rows = store.db.execute(
            "SELECT * FROM jobs WHERE instance=? AND "
            + condition
            + " ORDER BY completed DESC,created DESC",
            (ns,),
        )
        categories = {
            c.strip().casefold()
            for c in req.get("scope", {}).get("categories", [])
            if c.strip()
        }
        limit = req.get("limit", 2**31)
        items = []
        for j in rows:
            if len(items) >= limit:
                break
            if not categories or j["category"].casefold() in categories:
                items.append(engine.feedback(j, completed))
        return {"items": items, "failures": []} if op.endswith("_scoped") else items
    j = store.job(req.get("client_item_id", ""))
    if j is None or j["instance"] != ns:
        if op == "get_completed":
            return None
        raise Fault("No managed download with that identifier.", "item_not_found")
    if op == "get_completed":
        return engine.feedback(j, True) if j["phase"] == "ready" else None
    if op in ("mark_imported", "mark_imported_non_destructive"):
        if j["phase"] == "imported":
            return None
        if j["phase"] != "ready":
            raise Fault("The local download is not ready for import.")
        store.update(
            j["id"],
            phase="imported",
            due=0,
            cleanup=int(op == "mark_imported" and settings.remote_cleanup),
        )
        engine.wake.set()
        return None
    if op == "control":
        await engine.control(j, req, settings)
        return None
    raise Fault("Unsupported Scryer operation.", "unsupported")


async def command(request):
    auth = request.headers.get("Authorization", "")
    try:
        scheme, encoded = auth.split(" ", 1)
        token, key = (
            base64.b64decode(encoded, validate=True).decode("ascii").split(":", 1)
        )
    except (ValueError, binascii.Error, UnicodeError):
        raise web.HTTPUnauthorized() from None
    if scheme.lower() != "basic" or not hmac.compare_digest(token, request.app[TOKEN]):
        raise web.HTTPUnauthorized()
    try:
        if not key or not key.isascii() or len(key) > 512:
            raise Fault("Configure the TorBox API key.", "invalid_config")
        msg = Message.model_validate_json(await request.read())
        result = await execute(request.app[ENGINE], key, msg)
        return web.json_response({"ok": result})
    except Fault as e:
        return web.json_response(
            {
                "err": dict(
                    code=e.code,
                    public_message=str(e),
                    retry_after_seconds=e.delay or None,
                )
            }
        )
    except (ValidationError, ValueError, KeyError, TypeError):
        return web.json_response(
            {
                "err": dict(
                    code="invalid_config",
                    public_message="Invalid settings, source or command fields.",
                )
            }
        )
    except web.HTTPException:
        raise
    except Exception as err:
        logging.error("Command failed (%s)", type(err).__name__)
        return web.json_response(
            {
                "err": dict(
                    code="temporary",
                    public_message="Companion could not access its state.",
                )
            }
        )


async def health(request):
    request.app[ENGINE].store.db.execute("SELECT 1")
    return web.json_response({"status": "ok"})


def create_app(secret, state_dir, root, settings):
    if len(secret) < 32 or not secret.isascii() or ":" in secret:
        raise ValueError(
            "Use a random ASCII companion token of at least 32 characters without colons."
        )
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise ValueError("Mount an absolute download root directory.")
    app = web.Application(client_max_size=32 * 1024**2)
    app[TOKEN] = secret

    async def lifecycle(app):
        with contextlib.closing(Store(state_dir, secret)) as store:
            # Fail startup cleanly if the state encryption secret is incorrect.
            for row in store.db.execute("SELECT instance FROM clients"):
                store.config(row[0])
            async with (
                aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=settings.timeout),
                    cookie_jar=aiohttp.DummyCookieJar(),
                ) as api_session,
                aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(resolver=PublicResolver()),
                    auto_decompress=False,
                    cookie_jar=aiohttp.DummyCookieJar(),
                ) as cdn,
            ):
                api = Api(api_session, store.db)
                engine = Engine(store, api, Transfer(store, api, cdn, root, settings))
                app[ENGINE] = engine
                task = asyncio.create_task(engine.run())
                try:
                    yield
                finally:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    app.cleanup_ctx.append(lifecycle)
    app.router.add_post("/v1/command", command)
    app.router.add_get("/health", health)
    return app


if __name__ == "__main__":
    os.umask(0o027)
    secret = Path(os.environ["TOKEN_FILE"]).read_text().strip()
    options = {
        k: os.environ["TRANSFER_" + k.upper()]
        for k in Local.model_fields
        if "TRANSFER_" + k.upper() in os.environ
    }
    app = create_app(
        secret,
        Path(os.environ.get("STATE_DIR", "/state")),
        Path(os.environ.get("DOWNLOAD_ROOT", "/downloads")),
        Local(**options),
    )
    web.run_app(
        app, host=os.environ.get("BIND_HOST", "0.0.0.0"), port=8787, access_log=None
    )
