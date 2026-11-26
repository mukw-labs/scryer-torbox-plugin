"""Run the released host and companion against a synthetic movie on an isolated network."""

import base64
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

import requests


def docker(*args, env=None):
    return subprocess.check_output(
        ["docker", *args],
        env=env,
        text=True,
        stderr=subprocess.STDOUT if args[0] == "logs" else None,
    ).strip()


def smoke(artifact, work, stack):
    name = "torbox-test-" + uuid.uuid4().hex[:12]
    docker("network", "create", name)
    stack.callback(docker, "network", "rm", name)
    data = work / "downloads"
    data.mkdir()
    library = work / "library"
    library.mkdir()
    config = work / "scryer"
    config.mkdir()
    for namepart in ("movies", "tv"):
        (library / namepart).mkdir()
    for path in (data, library, config):
        path.chmod(0o770)
    video = work / "fixture.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=1280x720:r=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=16000:cl=mono",
            "-t",
            "600",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-preset",
            "ultrafast",
            "-c:a",
            "pcm_s16le",
            str(video),
        ],
        check=True,
    )
    secret, key = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    env = dict(os.environ, FIXTURE_SECRET=secret, FIXTURE_KEY=key)
    tests = Path("tests").resolve()
    fixture = docker(
        "run",
        "-d",
        "--rm",
        "--network",
        name,
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--network-alias",
        "torbox-transfer",
        "-v",
        f"{data}:/downloads",
        "-v",
        f"{video}:/fixture.mkv:ro",
        "-v",
        f"{tests}:/app/fixtures:ro",
        "-e",
        "PYTHONPATH=/app",
        "-e",
        "FIXTURE_SECRET",
        "-e",
        "FIXTURE_KEY",
        "--entrypoint",
        "/app/.venv/bin/python",
        "scryer-torbox-transfer:0.1.0",
        "/app/fixtures/docker_fixture.py",
        env=env,
    )
    stack.callback(docker, "stop", fixture)
    host = docker(
        "run",
        "-d",
        "--rm",
        "--network",
        name,
        "-p",
        "127.0.0.1::8080",
        "-v",
        f"{data}:/downloads",
        "-v",
        f"{library}:/library",
        "-v",
        f"{config}:/config",
        "-e",
        f"PUID={os.getuid()}",
        "-e",
        f"PGID={os.getgid()}",
        "-e",
        "SCRYER_AUTH_ENABLED=false",
        "ghcr.io/scryer-media/scryer:0.23.1",
    )
    stack.callback(docker, "stop", host)
    url = "http://" + docker("port", host, "8080/tcp")
    session = requests.Session()
    session.headers.update({"Origin": url, "Referer": url + "/"})

    def gql(q, **variables):
        result = session.post(
            url + "/graphql", json={"query": q, "variables": variables}, timeout=60
        ).json()
        if result.get("errors"):
            raise RuntimeError([e["message"] for e in result["errors"]])
        return result["data"]

    for _ in range(90):
        try:
            if session.get(url + "/health", timeout=2).json().get("status") == "ok":
                break
        except requests.RequestException:
            pass
        time.sleep(1)
    code = re.findall(r"Scryer one-time setup code: ([\w-]+)", docker("logs", host))[-1]
    gql(
        "mutation($i:CompleteInitialAuthenticationInput!){completeInitialAuthentication(input:$i){completed}}",
        i={
            "mode": "NO_AUTHENTICATION",
            "acknowledgeNoAuthentication": True,
            "setupCode": code,
        },
    )
    session.headers["x-scryer-web-client"] = session.get(
        url + "/authless-client"
    ).json()["proof"]
    uploaded = gql(
        "mutation($i:ManualPluginUploadInput!){installUploadedPlugin(input:$i){pluginId isEnabled}}",
        i={
            "fileName": artifact.name,
            "wasmBase64": base64.b64encode(artifact.read_bytes()).decode(),
            "acknowledgeRisk": True,
        },
    )
    assert uploaded["installUploadedPlugin"] == {
        "pluginId": "torbox",
        "isEnabled": True,
    }
    vals = [
        {"key": k, t: v}
        for k, t, v in [
            ("host", "stringValue", "torbox-transfer"),
            ("port", "intValue", 8787),
            ("api_key", "secretValue", key),
            ("service_token", "secretValue", secret),
            ("instance", "stringValue", "fixture"),
            ("poll_seconds", "intValue", 15),
        ]
    ]
    cfg = {"clientType": "torbox", "config": vals}
    connection = gql(
        "mutation($i:TestDownloadClientConnectionInput!){testDownloadClientConnection(input:$i){status message}}",
        i=cfg,
    )
    assert connection["testDownloadClientConnection"]["status"] == "ok", connection
    client = gql(
        "mutation($i:CreateDownloadClientConfigInput!){createDownloadClientConfig(input:$i){id storedSecretKeys}}",
        i={**cfg, "name": "TorBox", "isEnabled": True},
    )["createDownloadClientConfig"]
    assert set(client["storedSecretKeys"]) == {"api_key", "service_token"}
    print(
        "Installed release component, registered provider and validated stored credentials.",
        flush=True,
    )
    lib = gql(
        "mutation($i:CreateLibraryInput!){createLibrary(input:$i){id}}",
        i={
            "facet": "MOVIE",
            "name": "Fixture movies",
            "roots": [{"path": "/library/movies", "isDefault": True}],
        },
    )["createLibrary"]
    grab = gql(
        "mutation($i:AddTitleInput!){addTitleAndQueueDownload(input:$i){title{id} downloadJobId}}",
        i={
            "name": "Scryer Fixture",
            "year": 2025,
            "facet": "MOVIE",
            "libraryId": lib["id"],
            "monitored": False,
            "tags": [],
            "sourceKind": "MAGNET_URI",
            "sourceHint": "magnet:?xt=urn:btih:" + "ab" * 20,
            "sourceTitle": "Scryer.Fixture.2025.720p.WEB-DL",
        },
    )
    assert grab["addTitleAndQueueDownload"]["downloadJobId"], grab
    print("Scryer accepted the magnet.", flush=True)
    for _ in range(160):
        files = list(library.rglob("*.mkv"))
        if files and files[0].read_bytes() == video.read_bytes():
            print("Scryer imported and renamed the synthetic movie.", flush=True)
            break
        time.sleep(1)
    else:
        raise AssertionError("Movie did not import")
    series = gql(
        "mutation($i:CreateLibraryInput!){createLibrary(input:$i){id}}",
        i={
            "facet": "SERIES",
            "name": "Fixture series",
            "roots": [{"path": "/library/tv", "isDefault": True}],
        },
    )["createLibrary"]
    grab = gql(
        "mutation($i:AddTitleInput!){addTitleAndQueueDownload(input:$i){title{id} downloadJobId}}",
        i={
            "name": "Signal Fixture",
            "facet": "SERIES",
            "libraryId": series["id"],
            "monitored": False,
            "tags": [],
            "sourceKind": "MAGNET_URI",
            "sourceHint": "magnet:?xt=urn:btih:" + "cd" * 20,
            "sourceTitle": "Signal.Fixture.S01.720p.WEB-DL",
        },
    )["addTitleAndQueueDownload"]
    # Seed fictional episode metadata in this disposable host; no TVDB account
    # or public series is needed. Files and download history are created by Scryer.
    from datetime import UTC, datetime

    now = datetime.now(UTC).isoformat()
    season_id = str(uuid.uuid4())
    with sqlite3.connect(config / "scryer.db", timeout=20) as db:
        db.execute(
            "INSERT INTO collections(id,title_id,collection_type,collection_index,label,created_at) VALUES(?,?,'season','1','Season 1',?)",
            (season_id, grab["title"]["id"], now),
        )
        for n in (1, 2):
            db.execute(
                "INSERT INTO episodes(id,title_id,collection_id,episode_type,episode_number,season_number,title,created_at) VALUES(?,?,?,'standard',?,'1',?,?)",
                (
                    str(uuid.uuid4()),
                    grab["title"]["id"],
                    season_id,
                    str(n),
                    f"Episode {n}",
                    now,
                ),
            )
    for _ in range(140):
        episodes = list((library / "tv").rglob("*.mkv"))
        if len(episodes) == 2 and all(
            f.read_bytes() == video.read_bytes() for f in episodes
        ):
            print(
                "Scryer imported both episodes of the synthetic season pack.",
                flush=True,
            )
            return
        time.sleep(1)
    # Emit queue state only. Service headers, signed links and setup codes stay private.
    print(
        gql(
            "{downloadQueue(includeAllActivity:true,includeImportActivity:true,activityFilter:ALL){titleName state trackedStatusMessages importErrorMessage}}"
        )
    )
    print("Transfer tree", [str(f.relative_to(data)) for f in data.rglob("*.mkv")])
    print("Library tree", [str(f.relative_to(library)) for f in library.rglob("*.mkv")])
    import json

    for line in docker("logs", host).splitlines():
        try:
            fields = json.loads(line)["fields"]
        except (ValueError, KeyError, TypeError):
            continue
        message = str(fields.get("message", ""))
        if any(
            term in message.lower()
            for term in ("episode", "import", "season", "unmapped", "match")
        ):
            print(message[:150], str(fields.get("error", ""))[:150])
    raise AssertionError("Timed out awaiting the Scryer library import")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
        smoke(Path(sys.argv[1]), Path(folder), stack)
