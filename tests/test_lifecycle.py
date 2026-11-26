import base64
import hashlib
import os
import time

import bencodepy
import pytest
from conftest import add_request

from companion.models import Fault
from companion.storage import payload


@pytest.mark.parametrize("protocol", ["torrents", "usenet"])
@pytest.mark.parametrize("cached", [False, True])
async def test_release_to_import(rig, protocol, cached):
    rig.cloud.cache = cached
    rig.settings.update(cached_only=cached, post_processing=2, seed="2")
    request = add_request(protocol)
    result = await rig.run("add", request)
    uid = result["client_item_id"]
    assert result == await rig.run("add", request)
    with pytest.raises(Fault):
        await rig.run("add", request, "other")
    assert (await rig.step(uid))["phase"] == "remote"
    assert (
        rig.cloud.forms[-1]["seed" if protocol == "torrents" else "post_processing"]
        == "2"
    )
    if protocol == "usenet":
        rig.cloud.remote[protocol][0]["download_state"] = "repairing"
        assert (await rig.step(uid))["phase"] == "remote"
        assert (await rig.run("list_queue"))[0]["state"] == "repairing"
        rig.cloud.remote[protocol][0]["download_state"] = "cached"
    assert (await rig.step(uid))["phase"] == "local"
    assert await rig.run("list_completed") == []
    assert (await rig.step(uid))["phase"] == "local"
    assert (await rig.run("list_queue"))[0]["progress_percent"] < 100
    rig.restart()
    assert (await rig.step(uid))["phase"] == "ready"
    items = await rig.run(
        "list_recent_completed_scoped", {"limit": 1, "scope": {"categories": ["tv"]}}
    )
    item = items["items"][0]
    assert item == await rig.run("get_completed", {"client_item_id": uid})
    assert [open(p, "rb").read() for p in item["content_paths"]] == [
        b for _, b in rig.cloud.files.values()
    ]
    assert len(item["subtitle_paths"]) == 1 and item["output_kind"] == "directory"
    assert await rig.run("get_completed", {"client_item_id": uid}, "other") is None
    assert (await rig.run("list_queue"))[0]["progress_percent"] == 100
    await rig.run("mark_imported_non_destructive", {"client_item_id": uid})
    assert not await rig.run("list_completed") and all(
        os.path.isfile(p) for p in item["content_paths"]
    )
    assert rig.cloud.remote[protocol] and rig.cloud.create_count == 1


@pytest.mark.parametrize("mode", ["async", "ambiguous"])
async def test_uncertain_creation_is_never_replayed(rig, mode):
    rig.settings["async_create"] = mode == "async"
    rig.cloud.mode = mode
    uid = (await rig.run("add", add_request()))["client_item_id"]
    assert (await rig.step(uid))["phase"] == "reconcile"
    rig.restart()
    assert (await rig.step(uid))["phase"] == "local"
    assert rig.cloud.create_count == 1


async def test_capacity_and_cleanup(rig):
    uid = (await rig.run("add", add_request()))["client_item_id"]
    rig.cloud.answers["/torrents/createtorrent"] = (
        429,
        b'{"success":false,"error":"ACTIVE_LIMIT"}',
        {"Retry-After": "120"},
    )
    j = await rig.step(uid)
    assert j["phase"] == "pending" and j["due"] >= time.time() + 119
    rig.settings["remote_remove"] = True
    await rig.run("control", {"action": "remove", "client_item_id": uid})
    await rig.step(uid)
    assert not any("controltorrent" in c for c in rig.cloud.calls)


async def test_stale_remote_id_is_never_deleted(rig):
    rig.settings["remote_remove"] = True
    uid = (await rig.run("add", add_request()))["client_item_id"]
    await rig.step(uid)
    rig.cloud.remote["torrents"][0]["name"] = "Someone else's download"
    await rig.run("control", {"action": "remove", "client_item_id": uid})
    assert (await rig.step(uid))["cleanup"] == 0
    assert not any("controltorrent" in c for c in rig.cloud.calls)


async def test_owned_cleanup_after_import(rig):
    rig.settings["remote_cleanup"] = True
    uid = (await rig.run("add", add_request()))["client_item_id"]
    for _ in range(4):
        await rig.step(uid)
    item = (await rig.run("list_history"))[0]
    await rig.run("mark_imported", {"client_item_id": uid})
    assert (await rig.step(uid))["phase"] == "imported"
    assert not rig.cloud.remote["torrents"] and os.path.exists(item["content_paths"][0])


async def test_account_and_cached_only(rig):
    rig.cloud.plan = 0
    with pytest.raises(Fault):
        await rig.run("add", add_request("usenet"))
    rig.settings["cached_only"] = True
    uid = (await rig.run("add", add_request()))["client_item_id"]
    assert (await rig.step(uid))["phase"] == "failed"
    assert not rig.cloud.remote["torrents"]


def test_hashing_bytes_and_magnet():
    info = {b"name": b"release", b"pieces": bytes(20)}
    metainfo = bencodepy.encode({b"info": info})
    digest = hashlib.sha1(bencodepy.encode(info)).digest()
    assert (
        payload(
            {"source": {"torrent_bytes_base64": base64.b64encode(metainfo).decode()}}
        )[1]
        == digest.hex()
    )
    assert (
        payload(
            {
                "source": {
                    "magnet_uri": "magnet:?xt=urn:btih:"
                    + base64.b32encode(digest).decode()
                }
            }
        )[1]
        == digest.hex()
    )


async def test_http_credentials_settings_and_leaks(rig):
    body = {
        "instance": "test",
        "command": {"operation": "test_connection"},
        "settings": {},
    }
    assert (await rig.http.post("/v1/command", json=body)).status == 401
    credentials = base64.b64encode(f"{rig.secret}:{rig.cloud.key}".encode()).decode()
    headers = {"Authorization": "Basic " + credentials}
    r = await rig.http.post("/v1/command", json=body, headers=headers)
    assert "Usenet available" in (await r.json())["ok"]
    body["settings"]["usenet_hour"] = 1000
    assert (
        "err"
        in await (await rig.http.post("/v1/command", json=body, headers=headers)).json()
    )
    for path in (rig.root.parent / "state").glob("*"):
        assert rig.cloud.key.encode() not in path.read_bytes()


async def test_unexpected_post_create_error_reconciles(rig, monkeypatch):
    uid = (await rig.run("add", add_request()))["client_item_id"]
    create = rig.engine.api.create

    async def interrupted(*args):
        await create(*args)
        raise RuntimeError("simulated interruption before recording accepted id")

    monkeypatch.setattr(rig.engine.api, "create", interrupted)
    assert (await rig.step(uid))["phase"] == "reconcile"
    rig.restart()
    assert (await rig.step(uid))["phase"] == "local"
    assert rig.cloud.create_count == 1


async def test_cache_disappeared_after_check(rig, monkeypatch):
    uid = (await rig.run("add", add_request()))["client_item_id"]

    async def stale(key, protocol, hashes):
        return set(hashes)

    monkeypatch.setattr(rig.engine.api, "cached", stale)
    assert (await rig.step(uid))["phase"] == "remote"
    assert [f["add_only_if_cached"] for f in rig.cloud.forms] == ["true", "false"]
    assert len(rig.cloud.remote["torrents"]) == 1


async def test_queue_promotion_uses_active_id_and_owned_marker(rig):
    uid = (await rig.run("add", add_request()))["client_item_id"]
    rig.cloud.answers["/torrents/createtorrent"] = (
        200,
        b'{"success":true,"data":{"hash":"hash","queued_id":7}}',
        {},
    )
    assert (await rig.step(uid))["phase"] == "queued"
    entry = dict(id=7, name="Original name", name_override=uid, hash="hash")
    rig.cloud.queued = [entry]
    assert (await rig.step(uid))["queued"] == 7
    rig.restart()
    rig.cloud.queued = []
    rig.cloud.remote["torrents"] = [
        {**entry, "id": 12, "download_state": "downloading", "progress": 0.5}
    ]
    job = await rig.step(uid)
    assert job["phase"] == "remote" and job["remote"] == 12
    item = (await rig.run("list_queue_scoped", {"scope": {"categories": [" TV "]}}))[
        "items"
    ][0]
    assert item["client_item_id"] == uid and item["progress_percent"] == 25


async def test_unconfirmed_job_stays_visible_and_resume_only_reconciles(rig):
    rig.settings["async_create"] = True
    uid = (await rig.run("add", add_request()))["client_item_id"]
    await rig.step(uid)
    rig.cloud.remote["torrents"].clear()
    rig.engine.store.update(uid, missing_since=time.time() - 3600)
    assert (await rig.step(uid))["phase"] == "held_remote"
    assert (await rig.run("list_queue"))[0]["state"] == "warning"
    await rig.run("control", {"action": "resume", "client_item_id": uid})
    assert (await rig.step(uid))["phase"] == "reconcile" and rig.cloud.create_count == 1


async def test_same_hash_without_marker_is_not_claimed(rig):
    uid = (await rig.run("add", add_request()))["client_item_id"]
    assert (await rig.step(uid))["phase"] == "remote"
    rig.cloud.remote["torrents"][0]["name"] = "Foreign job with the same content hash"
    assert (await rig.step(uid))["phase"] == "held_remote"
    assert not rig.engine.store.files(uid) and not await rig.run("list_completed")
