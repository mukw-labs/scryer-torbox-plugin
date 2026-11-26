import asyncio
import contextlib
import errno
import json
import logging
import os
import random
import time
from datetime import UTC, datetime

import aiohttp
from pydantic import ValidationError

from .models import Fault

LOG = logging.getLogger(__name__)


def timestamp(t):
    return datetime.fromtimestamp(t, UTC).isoformat() if t is not None else None


def matches(job, item):
    return item.name == job["id"] or item.name_override == job["id"]


def state(job):
    if job["paused"]:
        return "paused"
    phase = job["phase"]
    if phase in ("held_local", "held_remote"):
        return "warning"
    if phase == "failed":
        return "failed"
    if phase == "ready":
        return "completed"
    if phase == "local":
        return "downloading"
    if phase != "remote":
        return "queued"
    raw = job["detail"].lower()
    if "repair" in raw:
        return "repairing"
    if "unpack" in raw or "extract" in raw:
        return "extracting"
    if "verif" in raw or "check" in raw:
        return "verifying"
    if "paused" in raw:
        return "paused"
    return "downloading"


class Engine:
    def __init__(self, store, api, transfer):
        self.store, self.api, self.transfer = store, api, transfer
        self.tasks = {}
        self.wake = asyncio.Event()

    async def run(self):
        try:
            while True:
                self.wake.clear()
                self.schedule()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), 1)
        finally:
            pending = list(self.tasks.values())
            for task, _ in pending:
                task.cancel()
            await asyncio.gather(*(t for t, _ in pending), return_exceptions=True)

    def schedule(self):
        rows = self.store.db.execute(
            """SELECT * FROM jobs WHERE paused=0 AND due<=?
             AND (phase IN ('pending','reconcile','remote','queued','local') OR cleanup=1)
             ORDER BY due,updated""",
            (time.time(),),
        ).fetchall()
        local = sum(kind == "local" for _, kind in self.tasks.values())
        counts = {}
        for uid, (_, kind) in self.tasks.items():
            if kind == "local":
                ns = self.store.job(uid)["instance"]
                counts[ns] = counts.get(ns, 0) + 1
        remote = any(kind == "remote" for _, kind in self.tasks.values())
        for j in rows:
            uid = j["id"]
            if uid in self.tasks:
                continue
            if j["phase"] == "local":
                ns = j["instance"]
                if (
                    local >= self.transfer.settings.jobs
                    or counts.get(ns, 0) >= self.store.config(ns)[1].local_jobs
                ):
                    continue
                kind = "local"
                local += 1
                counts[ns] = counts.get(ns, 0) + 1
            else:
                if remote:
                    continue
                kind = "remote"
                remote = True
            task = asyncio.create_task(self.work(j))
            self.tasks[uid] = (task, kind)

            def finished(t, uid=uid):
                self.tasks.pop(uid, None)
                if not t.cancelled() and t.exception():
                    LOG.error(
                        "Worker stopped for %s (%s)", uid, type(t.exception()).__name__
                    )
                self.wake.set()

            task.add_done_callback(finished)

    async def work(self, j):
        uid = j["id"]
        key, settings = self.store.config(j["instance"])
        try:
            if j["cleanup"]:
                await self.remove_remote(j, key)
                self.store.update(uid, cleanup=0, detail="")
            elif j["phase"] == "local":
                done = await self.transfer.wave(j, key)
                if done:
                    self.check_files(j)
                    self.store.update(
                        uid, phase="ready", completed=time.time(), detail="", tries=0
                    )
                else:
                    self.store.update(uid, due=time.time(), tries=0, detail="")
            elif j["phase"] == "pending":
                await self.submit(j, key, settings)
            else:
                await self.poll(j, key, settings)
            return
        except Fault as err:
            fault = err
        except (aiohttp.ClientError, TimeoutError):
            fault = Fault("CDN connection interrupted.", "temporary", 5)
        except OSError as err:
            if err.errno in (errno.ENOSPC, errno.EDQUOT, errno.EACCES, errno.EROFS):
                fault = Fault(
                    "Check download mount space and write permissions.",
                    "storage_unavailable",
                    300,
                )
            else:
                fault = Fault(
                    "Filesystem operation failed. Check mount, symlinks and hard-link support."
                )
        except ValidationError:
            fault = Fault("Unexpected TorBox response structure.", "temporary", 30)
        except Exception as err:
            LOG.error("Job %s stopped with %s", uid, type(err).__name__)
            fault = Fault(
                "Worker encountered an internal error. Inspect service health.",
                "temporary",
                60,
            )
        latest = self.store.job(uid)
        tries = latest["tries"] + 1
        phase = latest["phase"]
        if fault.ambiguous:
            phase = "reconcile"
        limited = fault.capacity or fault.code in (
            "rate_limited",
            "auth_failed",
            "storage_unavailable",
            "insufficient_space",
        )
        permanent = fault.code in ("permanent", "unsupported", "unconfirmed") or (
            j["phase"] == "local"
            and not limited
            and tries > self.transfer.settings.retries
        )
        if fault.capacity and not settings.queue_capacity:
            permanent = True
        if fault.ambiguous:
            permanent = False
        if permanent:
            phase = (
                "held_local"
                if j["phase"] == "local"
                else "held_remote"
                if phase == "reconcile" or fault.code == "unconfirmed"
                else "failed"
            )
        delay = max(fault.delay, min(900, 2 ** min(tries, 10))) + random.uniform(0, 2)
        if j["cleanup"]:
            self.store.update(
                uid,
                detail=str(fault),
                tries=tries,
                due=time.time() + delay,
                cleanup=0 if permanent else 1,
            )
        else:
            self.store.update(
                uid,
                phase=phase,
                detail=str(fault),
                tries=tries,
                due=time.time() + delay,
            )

    async def submit(self, j, key, s):
        uid, p = j["id"], j["protocol"]
        if s.pause_acquisition:
            self.store.update(
                uid, due=time.time() + s.poll_seconds, detail="Acquisition paused"
            )
            return
        account = await self.api.account(key)
        if not (
            s.enable_torrents if p == "torrents" else s.enable_usenet and account.usenet
        ):
            raise Fault(
                "Protocol disabled or unavailable on the account.", "auth_failed", 300
            )
        rows = await self.api.listing(key, p, s.poll_seconds)
        if any(
            j["digest"] == digest.lower()
            for r in rows.values()
            for digest in (r.hash, *(r.alternative_hashes or []))
        ):
            raise Fault(
                "This source already exists on TorBox. Existing download left with its owner."
            )

        def count(protocol, listing):
            active = {
                r.id for r in listing.values() if r.active and not r.download_present
            }
            owned = self.store.db.execute(
                "SELECT remote FROM jobs WHERE account=? AND protocol=? AND phase IN ('remote','reconcile','queued')",
                (j["account"], protocol),
            ).fetchall()
            return len(active | {r[0] for r in owned if r[0] is not None}) + sum(
                r[0] is None for r in owned
            )

        current = count(p, rows)
        cap = s.torrent_slots if p == "torrents" else s.usenet_slots
        combined = current
        if s.combined_slots:
            other = "usenet" if p == "torrents" else "torrents"
            if other == "torrents" or account.usenet:
                combined += count(
                    other, await self.api.listing(key, other, s.poll_seconds)
                )
        if (cap and current >= cap) or (
            s.combined_slots and combined >= s.combined_slots
        ):
            raise Fault(
                "Waiting for a configured remote slot.",
                "rate_limited",
                s.poll_seconds,
                capacity=True,
            )
        pending = self.store.db.execute(
            "SELECT digest FROM jobs WHERE account=? AND protocol=? AND phase='pending' ORDER BY due LIMIT 100",
            (j["account"], p),
        ).fetchall()
        hashes = tuple(sorted({j["digest"], *(r[0] for r in pending)}))
        from .api import fingerprint

        cached = await self.api.shared(
            (fingerprint(key), p, hashes),
            s.poll_seconds,
            lambda: self.api.cached(key, p, list(hashes)),
        )
        source = json.loads(self.store.box.decrypt(j["source"]))
        # Crash boundary: every exit after this write must reconcile until a
        # definite rejection or a positively identified remote job is known.
        self.store.update(uid, phase="reconcile", due=time.time() + s.poll_seconds)
        try:
            result = await self.api.create(key, j, source, s, j["digest"] in cached)
        except Fault as err:
            # Only an explicit rejection (or local preflight) permits another create.
            if not err.ambiguous:
                self.store.update(uid, phase="pending")
            raise
        if result is not None:
            rid = result.torrent_id if p == "torrents" else result.usenetdownload_id
            self.store.update(
                uid,
                phase="remote" if rid is not None else "queued",
                remote=rid,
                queued=result.queued_id,
                remote_hash=result.hash,
                source=None,
                tries=0,
                detail="Submitted",
            )
        else:
            self.store.update(uid, detail="Awaiting asynchronous creation", source=None)

    async def poll(self, j, key, s):
        uid, p = j["id"], j["protocol"]
        rows = await self.api.listing(key, p, s.poll_seconds)
        item = rows.get(j["remote"])
        if item is None and j["remote"] is None:
            item = next((r for r in rows.values() if matches(j, r)), None)
        if item is None:
            if j["phase"] in ("reconcile", "queued"):
                queued = await self.api.listing(key, p, s.poll_seconds, True)
                entry = next((r for r in queued.values() if matches(j, r)), None)
                if entry:
                    self.store.update(
                        uid,
                        phase="queued",
                        queued=entry.id,
                        remote_hash=entry.hash,
                        detail="Queued remotely",
                        due=time.time() + s.poll_seconds,
                    )
                    return
            since = j["missing_since"] or time.time()
            if time.time() - since > 1800:
                raise Fault(
                    "Remote item missing or submission unconfirmed. Inspect TorBox before resuming reconciliation.",
                    "unconfirmed",
                )
            self.store.update(
                uid,
                missing_since=since,
                detail="Reconciling remote list",
                due=time.time() + s.poll_seconds,
            )
            return
        known_hash = j["remote_hash"]
        hashes = {h.lower() for h in (item.hash, *(item.alternative_hashes or []))}
        if not matches(j, item) or (known_hash and known_hash.lower() not in hashes):
            raise Fault(
                "Remote ownership could not be confirmed. Inspect the job in TorBox.",
                "unconfirmed",
            )
        raw = item.download_state.lower()
        if any(k in raw for k in ("fail", "error", "missing", "corrupt")):
            raise Fault("TorBox reported failed acquisition, repair or extraction.")
        # Expose only known state words. Remote metadata is untrusted.
        desc = next(
            (
                v
                for k, v in [
                    ("repair", "Repairing"),
                    ("unpack", "Extracting"),
                    ("extract", "Extracting"),
                    ("check", "Verifying"),
                    ("verif", "Verifying"),
                    ("meta", "Retrieving metadata"),
                    ("paused", "Paused remotely"),
                ]
                if k in raw
            ),
            "Downloading remotely",
        )
        self.store.update(
            uid,
            phase="remote",
            remote=item.id,
            remote_hash=item.hash,
            source=None,
            missing_since=None,
            total=item.size,
            progress=item.progress,
            detail=desc,
            due=time.time() + s.poll_seconds,
            tries=0,
        )
        if (
            item.download_present
            and item.download_finished
            and desc
            not in ("Repairing", "Extracting", "Verifying", "Retrieving metadata")
        ):
            self.store.record_inventory(j, item.files)

    async def remove_remote(self, j, key):
        from .models import Remote

        p = j["protocol"]
        queued = j["remote"] is None
        rid = j["queued"] if queued else j["remote"]
        if rid is None:
            return
        path = "/queued/getqueued" if queued else f"/{p}/mylist"
        params = {"id": rid, "bypass_cache": "true"}
        if queued:
            params["type"] = "torrent" if p == "torrents" else "usenet"
        data = await self.api.call(key, path, params=params)
        rows = data if isinstance(data, list) else [data] if data else []
        if not rows:
            return
        item = Remote.model_validate(rows[0])
        if item.id != rid or not matches(j, item) or item.hash != j["remote_hash"]:
            raise Fault(
                "Skipped remote cleanup because ownership could not be confirmed."
            )
        endpoint = (
            "/queued/controlqueued"
            if queued
            else "/torrents/controltorrent"
            if p == "torrents"
            else "/usenet/controlusenetdownload"
        )
        field = (
            "queued_id" if queued else "torrent_id" if p == "torrents" else "usenet_id"
        )
        await self.api.call(
            key, endpoint, "POST", body={field: rid, "operation": "delete"}
        )

    def check_files(self, j):
        import stat

        from .storage import directory_fd

        for row in self.store.files(j["id"]):
            parts = row["name"].split("/")
            with directory_fd(
                self.transfer.root, [*j["folder"].split("/"), *parts[:-1]]
            ) as fd:
                info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
                if (
                    not row["done"]
                    or not stat.S_ISREG(info.st_mode)
                    or info.st_size != row["size"]
                ):
                    raise Fault(
                        "Completed file verification failed. Check download mount."
                    )

    async def control(self, j, req, s):
        uid = j["id"]
        action = req["action"]
        if action == "resume":
            resume_phase = {"held_local": "local", "held_remote": "reconcile"}.get(
                j["phase"], j["phase"]
            )
            self.store.update(
                uid, phase=resume_phase, paused=0, due=0, tries=0, missing_since=None
            )
        elif action in ("pause", "remove"):
            self.store.update(uid, paused=1)
            active = self.tasks.get(uid)
            if active:
                task, kind = active
                if kind == "local":
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(task)
            if action == "remove":
                if s.discard_partials:
                    from .storage import directory_fd

                    with directory_fd(
                        self.transfer.root, [".scryer-partial", uid]
                    ) as stage:
                        for f in self.store.files(uid):
                            with contextlib.suppress(FileNotFoundError):
                                os.unlink(f"{f['id']}.part", dir_fd=stage)
                self.store.update(
                    uid,
                    phase="cancelled",
                    paused=0,
                    source=None,
                    cleanup=int(s.remote_remove),
                    due=0,
                )
        else:
            raise Fault("Unsupported queue control.", "unsupported")
        self.wake.set()

    def feedback(self, j, completed):
        uid = j["id"]
        files = self.store.files(uid)
        path = self.transfer.root / j["folder"]
        common = dict(
            client_item_id=uid,
            download_id=j["download_id"],
            category=j["category"],
            # Core uses a completed row's info_hash as its native history
            # locator. Keep the same opaque item ID as the add response.
            info_hash=j["digest"]
            if j["protocol"] == "torrents" and not completed
            else None,
        )
        if completed:
            paths = [str(path / f["name"]) for f in files]
            return dict(
                **common,
                name=j["release"],
                release_name=j["release"],
                dest_dir=str(path),
                output_kind="directory",
                content_paths=paths,
                subtitle_paths=[
                    p
                    for p in paths
                    if p.lower().endswith(
                        (".srt", ".ass", ".vtt", ".ssa", ".sub", ".idx")
                    )
                ],
                size_bytes=j["total"],
                completed_at=timestamp(j["completed"]),
            )
        percent = int(min(49, j["progress"] * 50))
        if j["phase"] == "local":
            percent = min(
                99, 50 + int(50 * sum(f["bytes"] for f in files) / max(1, j["total"]))
            )
        ready = j["phase"] == "ready"
        return dict(
            **common,
            title=j["release"],
            state=state(j),
            raw_state=j["phase"],
            message=j["detail"]
            or ("Retrieving files locally" if j["phase"] == "local" else j["phase"]),
            progress_percent=100 if ready else percent,
            total_size_bytes=j["total"],
            remote_output_path=str(path) if ready else None,
            can_move_files=ready,
            can_remove=ready if j["protocol"] == "usenet" else None,
            added_at=timestamp(j["created"]),
            completed_at=timestamp(j["completed"]),
        )
