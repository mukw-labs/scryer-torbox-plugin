import asyncio
import contextlib
import errno
import ipaddress
import os
import re
import stat
import time
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp

from .api import AGENT
from .models import Fault
from .storage import directory_fd


class PublicResolver(aiohttp.resolver.ThreadedResolver):
    async def resolve(self, host, port=0, family=0):
        records = await super().resolve(host, port, family)
        for record in records:
            public_ip(record["host"])
        return records


def public_ip(address):
    ip = ipaddress.ip_address(address)
    if (
        not ip.is_global
        or ip.is_multicast
        or getattr(ip, "ipv4_mapped", None)
        and not ip.ipv4_mapped.is_global
    ):
        raise Fault("CDN destination is not a public unicast address.")


def validate_url(url, key):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or key in unquote(url)
        or parsed.fragment
    ):
        raise Fault("TorBox returned an unsafe CDN link.")
    try:
        ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return
    public_ip(parsed.hostname)


class Bandwidth:
    def __init__(self, rate):
        self.rate = rate
        self.next = 0.0

    async def charge(self, count):
        if self.rate:
            self.next = max(self.next, time.monotonic()) + count / self.rate
            await asyncio.sleep(max(0, self.next - time.monotonic()))


async def disk(fn, *args):
    # Wait for outstanding disk I/O before closing or reusing its descriptor.
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


def space(fd, needed):
    fs = os.fstatvfs(fd)
    if fs.f_bavail * fs.f_frsize < needed:
        raise Fault(
            "Insufficient free space on download filesystem.", "insufficient_space", 300
        )


class Transfer:
    def __init__(self, store, api, session, root, settings, validate=validate_url):
        self.store, self.api, self.session, self.root = store, api, session, root
        self.settings, self.validate = settings, validate
        self.slots = asyncio.Semaphore(settings.files)
        self.bandwidth = Bandwidth(settings.bandwidth)
        self.instance_rates = {}
        self.active_files = {}
        self.available = asyncio.Condition()

    async def open_cdn(self, url, key, offset):
        headers = {"User-Agent": AGENT, "Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        for _ in range(6):
            self.validate(url, key)
            async with asyncio.timeout(self.settings.timeout):
                r = await self.session.get(
                    url,
                    headers=headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(
                        total=None,
                        sock_connect=self.settings.timeout,
                        sock_read=None,
                    ),
                )
            if r.status not in (301, 302, 303, 307, 308):
                return r
            target = r.headers.get("Location")
            r.close()
            if not target:
                break
            url = urljoin(url, target)
        raise Fault("Invalid or excessive CDN redirects.")

    def update_file(self, job, fid, **values):
        self.store.db.execute(
            "UPDATE files SET "
            + ",".join(k + "=?" for k in values)
            + " WHERE job=? AND id=?",
            (*values.values(), job, fid),
        )
        self.store.db.commit()

    @contextlib.asynccontextmanager
    async def file_slot(self, instance, limit):
        async with self.available:
            await self.available.wait_for(
                lambda: self.active_files.get(instance, 0) < limit
            )
            self.active_files[instance] = self.active_files.get(instance, 0) + 1
        try:
            yield
        finally:
            async with self.available:
                self.active_files[instance] -= 1
                self.available.notify_all()

    async def file(self, job, row, url, key):
        _, options = self.store.config(job["instance"])
        async with self.file_slot(job["instance"], options.local_files), self.slots:
            name = row["name"].split("/")
            with (
                directory_fd(self.root, [".scryer-partial", job["id"]]) as stage,
                directory_fd(
                    self.root, [*job["folder"].split("/"), *name[:-1]]
                ) as dest,
            ):
                part = str(row["id"]) + ".part"
                fd = os.open(
                    part,
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o640,
                    dir_fd=stage,
                )
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):
                        raise Fault("Unsafe partial file.")
                    try:
                        existing = os.stat(name[-1], dir_fd=dest, follow_symlinks=False)
                    except FileNotFoundError:
                        existing = None
                    if existing:
                        if not (
                            row["verified"]
                            and info.st_size == row["size"]
                            and os.path.samestat(existing, info)
                        ):
                            raise Fault(
                                "Destination exists. Resolve the filename collision."
                            )
                    else:
                        if info.st_nlink != 1:
                            raise Fault("Unexpected hard link to partial file.")
                        if not row["verified"] or info.st_size != row["size"]:
                            await self.stream(job, row, url, key, fd)
                            await disk(os.fsync, fd)
                            self.update_file(
                                job["id"], row["id"], verified=1, bytes=row["size"]
                            )
                        # Atomic no-clobber commit. The retained inode identifies our
                        # exact file if a process dies before the SQLite commit.
                        os.link(
                            part,
                            name[-1],
                            src_dir_fd=stage,
                            dst_dir_fd=dest,
                            follow_symlinks=False,
                        )
                        await disk(os.fsync, dest)
                    self.update_file(job["id"], row["id"], done=1, bytes=row["size"])
                    os.unlink(part, dir_fd=stage)
                finally:
                    os.close(fd)

    async def stream(self, job, row, url, key, fd):
        size = row["size"]
        offset = os.fstat(fd).st_size if self.settings.resume else 0
        # An unverified full-length partial can be left by an interrupted or
        # oversize response. Only an observed HTTP EOF certifies the length.
        if offset >= size:
            offset = 0
        space(fd, self.settings.free_bytes + size - offset)
        response = await self.open_cdn(url, key, offset)
        async with response as r:
            if r.status in (401, 403, 404, 410):
                raise Fault(
                    "CDN link expired. Requesting a fresh link.", "temporary", 2
                )
            if r.status == 416 and offset:
                os.ftruncate(fd, 0)
                raise Fault(
                    "CDN refused the resume offset. Restarting this file.",
                    "temporary",
                    2,
                )
            if r.status not in (200, 206):
                raise Fault("CDN temporarily refused transfer.", "temporary", 30)
            if r.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise Fault("Unexpected CDN content encoding.", "temporary", 30)
            if r.status == 206:
                match = re.fullmatch(
                    r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range", "")
                )
                if not match or tuple(map(int, match.groups())) != (
                    offset,
                    size - 1,
                    size,
                ):
                    raise Fault(
                        "CDN Content-Range disagrees with file inventory.",
                        "temporary",
                        5,
                    )
            else:
                offset = 0
            if r.content_length is not None and r.content_length != size - offset:
                raise Fault(
                    "CDN Content-Length disagrees with file inventory.", "temporary", 5
                )
            space(fd, self.settings.free_bytes + size - offset)
            os.ftruncate(fd, offset)
            os.lseek(fd, offset, os.SEEK_SET)
            single = Bandwidth(self.settings.file_bandwidth)
            _, options = self.store.config(job["instance"])
            instance_rate = self.instance_rates.setdefault(
                job["instance"], Bandwidth(options.local_speed)
            )
            instance_rate.rate = options.local_speed
            last = time.monotonic()
            while True:
                # Operator-selected bandwidth and disk latency must not consume
                # the idle-read deadline. Bound only the wait for CDN bytes.
                async with asyncio.timeout(self.settings.stall):
                    chunk = await r.content.read(128 * 1024)
                if not chunk:
                    break
                if offset + len(chunk) > size:
                    raise Fault("CDN sent excess file data.", "temporary", 5)
                await asyncio.gather(
                    self.bandwidth.charge(len(chunk)),
                    single.charge(len(chunk)),
                    instance_rate.charge(len(chunk)),
                )
                space(fd, self.settings.free_bytes + len(chunk))
                written = await disk(os.write, fd, chunk)
                if written != len(chunk):
                    raise OSError(errno.ENOSPC, "Incomplete write")
                offset += written
                if time.monotonic() - last >= 1:
                    self.update_file(job["id"], row["id"], bytes=offset)
                    last = time.monotonic()
            if offset != size or os.fstat(fd).st_size != size:
                raise Fault("CDN ended before the expected file size.", "temporary", 5)

    async def wave(self, job, key):
        _, options = self.store.config(job["instance"])
        rows = [f for f in self.store.files(job["id"]) if not f["done"]][
            : min(options.local_files, self.settings.files)
        ]
        if not rows:
            return True
        urls = await self.api.links(
            key, job["protocol"], job["remote"], [r["id"] for r in rows]
        )
        # Wait for every writer before retrying or handing the job to another worker.
        results = await asyncio.gather(
            *(self.file(job, r, urls[r["id"]], key) for r in rows),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return all(f["done"] for f in self.store.files(job["id"]))
