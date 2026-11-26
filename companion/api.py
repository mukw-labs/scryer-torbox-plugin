import asyncio
import hashlib
import math
import time
from email.utils import parsedate_to_datetime
from weakref import WeakValueDictionary

import aiohttp
from pydantic import TypeAdapter, ValidationError

from .models import (
    Account,
    Created,
    Envelope,
    Fault,
    Link,
    Remote,
    TorrentCreate,
    UsenetCreate,
)

BASE = "https://api.torbox.app/v1/api"
AGENT = "Scryer-TorBox/0.1.0"
CAPACITY = {
    "ACTIVE_LIMIT",
    "MONTHLY_LIMIT",
    "COOLDOWN_LIMIT",
    "DAILY_BANDWIDTH_LIMIT_EXCEEDED",
    "AIRLOCK_LIMIT_REACHED",
    "DOWNLOAD_LIMIT_REACHED",
}
ERRORS = {
    "BAD_TOKEN": "TorBox rejected the API key.",
    "NO_AUTH": "TorBox requires an API key.",
    "PLAN_RESTRICTED_FEATURE": "The account does not include this feature.",
    "UPGRADE_REQUIRED": "The subscription does not permit this operation.",
    "DOWNLOAD_TOO_LARGE": "Release exceeds the account size limit.",
    "DOWNLOAD_NOT_CACHED": "Release is absent from the TorBox cache.",
    "ITEM_NOT_FOUND": "TorBox could not find the requested item.",
    "BOZO_NZB": "TorBox rejected the NZB.",
    "BOZO_TORRENT": "TorBox rejected the torrent.",
}


def fingerprint(key):
    return hashlib.sha256(key.encode()).hexdigest()


def retry_seconds(value, now):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        try:
            return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - now))
        except (ValueError, TypeError, OverflowError):
            return 0


class Budgets:
    """Single service process. Every reservation is one SQLite transaction without an await."""

    def __init__(self, db):
        self.db = db
        db.executescript("""
        CREATE TABLE IF NOT EXISTS spend(token TEXT, scope TEXT, at REAL);
        CREATE INDEX IF NOT EXISTS ledger ON spend(token,scope,at);
        CREATE TABLE IF NOT EXISTS cooldown(token TEXT,scope TEXT,until REAL,PRIMARY KEY(token,scope));
        """)

    def take(self, token, endpoint, extra=()):
        now = time.time()
        with self.db:
            self.db.execute("DELETE FROM spend WHERE at <= ?", (now - 3600,))
            limits = [(endpoint, 300, 60), *extra]
            if not extra:
                limits.append(("standard", 300, 60))
            for scope, limit, window in limits:
                cooldown = self.db.execute(
                    "SELECT until FROM cooldown WHERE token=? AND scope=?",
                    (token, scope),
                ).fetchone()
                if cooldown and cooldown[0] > now:
                    raise Fault(
                        "Waiting for TorBox's request window.",
                        "rate_limited",
                        math.ceil(cooldown[0] - now),
                    )
                rows = self.db.execute(
                    "SELECT at FROM spend WHERE token=? AND scope=? AND at>? ORDER BY at DESC LIMIT 1 OFFSET ?",
                    (token, scope, now - window, limit - 1),
                ).fetchone()
                if rows:
                    raise Fault(
                        "Waiting for submission or request budget.",
                        "rate_limited",
                        max(1, math.ceil(rows[0] + window - now)),
                    )
            self.db.executemany(
                "INSERT INTO spend VALUES(?,?,?)",
                [(token, scope, now) for scope, _, _ in limits],
            )

    def observe(self, token, endpoint, headers, status, extra=()):
        now = time.time()
        wait = retry_seconds(headers.get("Retry-After"), now)
        try:
            remaining = int(headers["X-RateLimit-Remaining"])
            limit = int(headers.get("X-RateLimit-Limit", 300))
            reset = float(headers.get("X-RateLimit-Reset", 0))
            if remaining <= 0 and limit > 0 and math.isfinite(reset):
                wait = max(
                    wait,
                    math.ceil(reset - now)
                    if reset > 1_000_000_000
                    else math.ceil(reset),
                )
        except (ValueError, KeyError, OverflowError):
            pass
        if status in (429, 503):
            wait = max(1, wait or 30)
        if wait:
            with self.db:
                # A create 429 can reflect consumption by other apps on the
                # shared hourly quota. Defer both create variants until reset.
                scopes = [endpoint]
                if status == 429 or headers.get("X-RateLimit-Remaining") == "0":
                    scopes.extend([name for name, _, _ in extra] or ["standard"])
                self.db.executemany(
                    "INSERT INTO cooldown VALUES(?,?,?) ON CONFLICT(token,scope) DO UPDATE SET until=max(until,excluded.until)",
                    [(token, scope, now + wait) for scope in scopes],
                )
        return wait


class Api:
    def __init__(self, session, db, base=BASE):
        self.session, self.base, self.budgets = session, base, Budgets(db)
        self.cache = {}
        self.locks = WeakValueDictionary()

    async def call(
        self,
        key,
        endpoint,
        method="GET",
        *,
        params=None,
        form=None,
        body=None,
        extra=(),
        create=False,
        link=False,
    ):
        token = fingerprint(key)
        self.budgets.take(token, endpoint, extra)
        params = dict(params or {})
        headers = {"User-Agent": AGENT}
        if link:
            params["token"] = key
        else:
            headers["Authorization"] = "Bearer " + key
        try:
            async with self.session.request(
                method,
                self.base + endpoint,
                params=params,
                headers=headers,
                data=form,
                json=body,
                allow_redirects=False,
            ) as r:
                delay = self.budgets.observe(
                    token, endpoint, r.headers, r.status, extra
                )
                status = r.status
                buf = bytearray()
                async for chunk in r.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > 32 * 1024**2:
                        raise Fault(
                            "TorBox response exceeded the metadata limit.",
                            "temporary",
                            30,
                            ambiguous=create,
                        )
        except (aiohttp.ClientError, TimeoutError):
            raise Fault(
                "TorBox connection interrupted.",
                "upstream_unavailable",
                30,
                ambiguous=create,
            ) from None
        try:
            result = Envelope.model_validate_json(buf)
        except ValidationError:
            result = None
        if status in (401, 403) or (
            result
            and result.error
            in (
                "BAD_TOKEN",
                "NO_AUTH",
                "AUTH_ERROR",
                "UPGRADE_REQUIRED",
                "PLAN_RESTRICTED_FEATURE",
            )
        ):
            raise Fault(
                ERRORS.get(
                    result.error if result else "",
                    "Check TorBox credentials and subscription.",
                ),
                "auth_failed",
                300,
            )
        code = result.error if result else None
        if status == 429 or code in CAPACITY or code == "RATE_LIMIT_EXCEEDED":
            raise Fault(
                "TorBox account capacity reached."
                if code in CAPACITY
                else "TorBox request limit reached.",
                "rate_limited",
                delay or 60,
                capacity=code in CAPACITY,
            )
        if status >= 500 or (
            code
            in {
                "DATABASE_ERROR",
                "AUTH_UNAVAILABLE",
                "DOWNLOAD_SERVER_ERROR",
                "TEMPORARILY_DISABLED",
                "NO_SERVERS_AVAILABLE_ERROR",
                "DOWNLOAD_SERVER_OFFLINE",
                "STORAGE_ERROR",
            }
        ):
            raise Fault(
                "TorBox is temporarily unavailable.",
                "upstream_unavailable",
                delay or 30,
                ambiguous=create,
            )
        if code == "DOWNLOAD_NOT_CACHED":
            raise Fault(ERRORS[code], "cache_miss")
        if not 200 <= status < 300 or (result and not result.success):
            raise Fault(
                ERRORS.get(code, "TorBox rejected this operation."),
                ambiguous=create and code in {"DIFF_ISSUE", "DUPLICATE_ITEM"},
            )
        if result is None or result.error:
            raise Fault(
                "Invalid TorBox response envelope.", "temporary", 30, ambiguous=create
            )
        return result.data

    async def shared(self, cache_key, ttl, fetch):
        lock = self.locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            for expired in [k for k, (until, _) in self.cache.items() if until <= now]:
                del self.cache[expired]
            hit = self.cache.get(cache_key)
            if hit and hit[0] > time.monotonic():
                return hit[1]
            value = await fetch()
            self.cache[cache_key] = (time.monotonic() + ttl, value)
            return value

    async def account(self, key):
        async def fetch():
            return Account.model_validate(await self.call(key, "/user/me"))

        return await self.shared((fingerprint(key), "account"), 60, fetch)

    async def listing(self, key, protocol, ttl, queued=False):
        path = "/queued/getqueued" if queued else f"/{protocol}/mylist"

        async def fetch():
            rows = {}
            offset = 0
            while True:
                params = {"offset": offset, "limit": 100, "bypass_cache": "true"}
                if queued:
                    params["type"] = "torrent" if protocol == "torrents" else "usenet"
                else:
                    params["files"] = "true"
                page = TypeAdapter(list[Remote]).validate_python(
                    await self.call(key, path, params=params)
                )
                if any(item.id in rows for item in page):
                    raise Fault(
                        "TorBox pagination changed during polling.", "temporary", ttl
                    )
                rows.update((item.id, item) for item in page)
                if len(page) < 100:
                    return rows
                offset += len(page)

        return await self.shared((fingerprint(key), protocol, queued), ttl, fetch)

    async def cached(self, key, protocol, hashes):
        data = await self.call(
            key,
            f"/{protocol}/checkcached",
            "POST",
            params={"format": "object"},
            body={"hashes": hashes},
        )
        if not isinstance(data, dict):
            raise Fault("Invalid cache response.", "temporary", 30)
        return set(data).intersection(hashes)

    async def create(self, key, job, source, settings, cached):
        p = job["protocol"]
        torrent = p == "torrents"
        common = dict(name=job["id"], add_only_if_cached=settings.cached_only or cached)
        if torrent:
            options = TorrentCreate(
                **common,
                allow_zip=settings.allow_zip,
                seed=None if settings.seed == "default" else settings.seed,
            )
        else:
            options = UsenetCreate(
                **common,
                post_processing=settings.post_processing,
                password=source.get("password"),
            )
        form = aiohttp.FormData(default_to_multipart=True)
        for name, value in options.multipart_fields().items():
            form.add_field(name, value)
        if "magnet" in source:
            form.add_field("magnet", source["magnet"])
        else:
            import base64

            form.add_field(
                "file",
                base64.b64decode(source["file"], validate=True),
                filename="release." + ("torrent" if torrent else "nzb"),
                content_type="application/octet-stream",
            )
        extra = [
            (
                p + "/operator",
                settings.torrent_hour if torrent else settings.usenet_hour,
                3600,
            )
        ]
        if not torrent or not (settings.cached_only or cached):
            extra.append((p + "/provider", 60, 3600))
        endpoint = (
            "/torrents/createtorrent" if torrent else "/usenet/createusenetdownload"
        )
        if settings.async_create:
            endpoint = endpoint.replace("/create", "/asynccreate")
        try:
            data = await self.call(
                key, endpoint, "POST", form=form, extra=extra, create=True
            )
        except Fault as err:
            if err.code != "cache_miss":
                raise
            if cached and not settings.cached_only:
                # The cache changed after preflight. TorBox explicitly rejected
                # the first create. Reserve the uncached budget for the next one.
                return await self.create(key, job, source, settings, False)
            raise Fault(str(err)) from None
        if settings.async_create:
            return None
        try:
            created = Created.model_validate(data)
            if all(
                v is None
                for v in (
                    created.torrent_id if torrent else created.usenetdownload_id,
                    created.queued_id,
                )
            ):
                raise ValueError
            return created
        except (ValidationError, ValueError):
            raise Fault(
                "Unconfirmed TorBox create response.", "temporary", 30, ambiguous=True
            ) from None

    async def links(self, key, protocol, remote, ids):
        name = "torrent_id" if protocol == "torrents" else "usenet_id"
        path = f"/{protocol}/requestdl"
        if len(ids) == 1:
            url = await self.call(
                key,
                path,
                params={name: remote, "file_id": ids[0], "redirect": "false"},
                link=True,
            )
            if not isinstance(url, str):
                raise Fault("Invalid CDN link response.", "temporary", 30)
            return {ids[0]: url}
        rows = TypeAdapter(list[Link]).validate_python(
            await self.call(
                key,
                path + "/batch",
                "POST",
                params={name: remote},
                body={"file_ids": ids},
                link=True,
            )
        )
        urls = {r.file_id: r.url for r in rows if r.success and r.url}
        if set(urls) != set(ids):
            raise Fault("TorBox did not issue every file link.", "temporary", 30)
        return urls
