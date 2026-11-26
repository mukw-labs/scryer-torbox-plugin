import asyncio
import errno
import os
import time

import pytest
from conftest import add_request

from companion.models import Fault, File
from companion.storage import inventory
from companion.transfer import Bandwidth, validate_url


async def local(rig):
    uid = (await rig.run("add", add_request()))["client_item_id"]
    await rig.step(uid)
    j = await rig.step(uid)
    return uid, rig.root / j["folder"], rig.root / ".scryer-partial" / uid


@pytest.mark.parametrize("mode", ["normal", "ignore", "redirect"])
async def test_restart_with_partial(rig, mode):
    rig.cloud.files = {0: ("episode.mkv", b"verified video")}
    uid, dest, stage = await local(rig)
    stage.mkdir(parents=True)
    (stage / "0.part").write_bytes(b"veri")
    rig.restart()
    rig.cloud.mode = mode
    assert (await rig.step(uid))["phase"] == "ready"
    assert rig.cloud.cdn_headers[-1]["Range"] == "bytes=4-"
    assert (dest / "episode.mkv").read_bytes() == b"verified video"
    assert not list(stage.iterdir())


@pytest.mark.parametrize(
    "mode", ["expired", "empty", "short", "bad-range", "interrupt"]
)
async def test_failed_cdn_reacquires_fresh_link(rig, mode):
    rig.cloud.files = {0: ("episode.mkv", b"complete media")}
    uid, dest, stage = await local(rig)
    stage.mkdir(parents=True)
    (stage / "0.part").write_bytes(b"com")
    rig.cloud.mode = mode
    j = await rig.step(uid)
    assert j["phase"] == "local" and j["tries"] == 1
    assert not (dest / "episode.mkv").exists() and not await rig.run("list_completed")
    rig.cloud.mode = "normal"
    assert (await rig.step(uid))["phase"] == "ready"
    assert (dest / "episode.mkv").read_bytes() == b"complete media"
    assert rig.cloud.calls.count("/torrents/requestdl") == 2


@pytest.mark.parametrize(
    "unsafe",
    [
        "../x",
        "dir/../x",
        "/abs",
        "C:/temp",
        "foo\\bar",
        "x\x00y",
        "//host",
        "a//b",
        "foo/.",
    ],
)
def test_paths(unsafe):
    with pytest.raises(Fault):
        inventory([File(id=0, size=1, name=unsafe)])


@pytest.mark.parametrize("names", [["a", "a/b"], ["a/b", "a"], ["x", "X"]])
def test_filename_conflicts(names):
    with pytest.raises(Fault):
        inventory([File(id=i, size=1, name=n) for i, n in enumerate(names)])


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org/x",
        "https://127.0.0.1/x",
        "https://[::1]/x",
        "https://169.254.169.254/x",
        "https://user:pass@example.org/x",
        "https://example.org/?token=sensitive",
        "https://[::ffff:127.0.0.1]/",
    ],
)
def test_cdn_redirect_restrictions(url):
    with pytest.raises(Fault):
        validate_url(url, "sensitive")


@pytest.mark.parametrize(
    "conflict", ["existing", "dir_symlink", "partial_symlink", "file_symlink"]
)
async def test_no_clobber_or_symlink_follow(rig, conflict):
    rig.cloud.files = {0: ("sub/media.mkv", b"content")}
    uid, dest, stage = await local(rig)
    dest.mkdir(parents=True)
    other = rig.root.parent / "outside"
    other.mkdir()
    existing = other / "media.mkv"
    existing.write_bytes(b"original")
    if conflict == "dir_symlink":
        (dest / "sub").symlink_to(other)
    elif conflict == "partial_symlink":
        stage.mkdir(parents=True)
        (stage / "0.part").symlink_to(existing)
    else:
        (dest / "sub").mkdir()
        file = dest / "sub/media.mkv"
        if conflict == "existing":
            file.write_bytes(b"content")
        else:
            file.symlink_to(existing)
    assert (await rig.step(uid))["phase"] == "held_local"
    assert existing.read_bytes() == b"original" and not await rig.run("list_completed")


async def test_disk_space_and_permission(rig, monkeypatch):
    rig.cloud.files = {0: ("file.mkv", b"video")}
    uid, dest, _ = await local(rig)
    rig.engine.transfer.settings.free_bytes = 10**20
    assert (await rig.step(uid))["phase"] == "local"
    assert not (dest / "file.mkv").exists()
    rig.engine.transfer.settings.free_bytes = 0

    def refused(*args, **kwargs):
        raise PermissionError(errno.EACCES, "denied", str(dest))

    monkeypatch.setattr(os, "link", refused)
    assert "permissions" in (await rig.step(uid))["detail"]


async def test_limits_and_pause(rig):
    uid, dest, _ = await local(rig)
    started = asyncio.Event()
    active = 0
    peak = 0
    orig = rig.engine.transfer.stream

    async def block(*args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        started.set()
        try:
            await asyncio.sleep(10)
            await orig(*args)
        finally:
            active -= 1

    rig.engine.transfer.stream = block
    rig.engine.schedule()
    await asyncio.wait_for(started.wait(), 2)
    await rig.run("control", {"action": "pause", "client_item_id": uid})
    assert (
        (await rig.run("list_queue"))[0]["state"] == "paused"
        and 0 < peak <= 2
        and active == 0
    )
    assert all(not p.is_file() for p in dest.rglob("*"))
    await rig.run("control", {"action": "resume", "client_item_id": uid})
    rig.engine.transfer.stream = orig
    await rig.step(uid)
    assert (await rig.step(uid))["phase"] == "ready"


async def test_bandwidth_budget_is_aggregate():
    b = Bandwidth(10000)
    start = time.monotonic()
    await asyncio.gather(b.charge(1000), b.charge(1000))
    assert time.monotonic() - start >= 0.19


async def test_scheduler_obeys_simultaneous_job_limit(rig):
    from conftest import add_request

    rig.settings.update(local_jobs=2)
    uids = []
    for n in range(3):
        request = add_request()
        request["source"]["magnet_uri"] = "magnet:?xt=urn:btih:" + f"{n + 1:040x}"
        request["release"]["download_id"] = str(n)
        uid = (await rig.run("add", request))["client_item_id"]
        rig.engine.store.update(uid, phase="local", due=0)
        uids.append(uid)
    release = asyncio.Event()
    active = []

    async def work(job):
        active.append(job["id"])
        await release.wait()
        rig.engine.store.update(job["id"], phase="ready")

    rig.engine.work = work
    rig.engine.schedule()
    await asyncio.sleep(0)
    assert len(active) == 2
    release.set()
    await asyncio.gather(*(t for t, _ in rig.engine.tasks.values()))
    rig.engine.schedule()
    await asyncio.gather(*(t for t, _ in rig.engine.tasks.values()))
    assert set(active) == set(uids)
