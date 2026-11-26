import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import bencodepy
from cryptography.fernet import Fernet
from defusedxml import minidom

from .models import Fault, Settings


def component(name):
    if (
        not isinstance(name, str)
        or not name
        or name in (".", "..")
        or any(c in name for c in "/\\:")
        or any(ord(c) < 32 or ord(c) == 127 for c in name)
        or len(name.encode()) > 255
    ):
        raise Fault("Unsafe or oversized path component.")
    return name


def inventory(files):
    result = []
    names = set()
    directories = set()
    ids = set()
    for f in files or []:
        parts = [component(s) for s in f.name.split("/")]
        folded = [s.casefold() for s in parts]
        path = tuple(folded)
        parents = {tuple(folded[:i]) for i in range(1, len(parts))}
        if (
            f.infected
            or f.id in ids
            or path in names
            or path in directories
            or parents & names
        ):
            raise Fault(
                "File inventory contains an infected file or conflicting paths."
            )
        ids.add(f.id)
        names.add(path)
        directories.update(parents)
        result.append((f.id, f.name, f.size))
    if not result:
        raise Fault("Waiting for TorBox's file inventory.", "temporary", 30)
    return result


def payload(request):
    source = request["source"]
    if source.get("torrent_bytes_base64"):
        data = base64.b64decode(source["torrent_bytes_base64"], validate=True)
        try:
            parsed = bencodepy.decode(data)
            info = parsed[b"info"]
            # Round-trip check preserves the exact original info bytes for BEP 3.
            if bencodepy.encode(parsed) != data or b"pieces" not in info:
                raise ValueError
            digest = hashlib.sha1(
                bencodepy.encode(info), usedforsecurity=False
            ).hexdigest()
        except (
            ValueError,
            TypeError,
            KeyError,
            RecursionError,
            bencodepy.DecodingError,
        ):
            raise Fault(
                "Expected v1 or hybrid torrent metainfo with a v1 piece list."
            ) from None
        return "torrents", digest, {"file": source["torrent_bytes_base64"]}
    if source.get("nzb_bytes_base64"):
        data = base64.b64decode(source["nzb_bytes_base64"], validate=True)
        try:
            clean = re.sub(rb"<!--[\s\S]*?-->", b"", data).strip()
            with minidom.parseString(clean) as doc:
                if doc.documentElement.localName != "nzb":
                    raise ValueError
                for el in doc.getElementsByTagName("*"):
                    if el.hasAttribute("poster"):
                        el.removeAttribute("poster")
                digest = hashlib.md5(
                    doc.toxml().encode(), usedforsecurity=False
                ).hexdigest()
        except Exception:
            raise Fault("The resolved NZB is invalid or contains unsafe XML.") from None
        return (
            "usenet",
            digest,
            {
                "file": source["nzb_bytes_base64"],
                "password": source.get("source_password"),
            },
        )
    magnet = source.get("magnet_uri") or ""
    if urlsplit(magnet).scheme == "magnet":
        for x in parse_qs(urlsplit(magnet).query).get("xt", []):
            if x.lower().startswith("urn:btih:"):
                value = x[9:]
                if re.fullmatch("[a-zA-Z2-7]{32}", value):
                    value = base64.b32decode(value.upper()).hex()
                if re.fullmatch("[a-fA-F0-9]{40}", value):
                    return "torrents", value.lower(), {"magnet": magnet}
    raise Fault(
        "Scryer must resolve the release to NZB bytes, torrent bytes or a v1-compatible magnet."
    )


class Store:
    def __init__(self, directory, secret):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = (directory / "worker.lock").open("a")
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.db = sqlite3.connect(directory / "jobs.sqlite")
        self.db.row_factory = sqlite3.Row
        self.box = Fernet(
            base64.urlsafe_b64encode(
                hashlib.sha256(b"torbox-state-v1\0" + secret.encode()).digest()
            )
        )
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS clients(instance TEXT PRIMARY KEY,account TEXT NOT NULL,key BLOB NOT NULL,settings TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs(
          id TEXT PRIMARY KEY, instance TEXT NOT NULL REFERENCES clients,account TEXT NOT NULL,protocol TEXT NOT NULL,
          digest TEXT NOT NULL, source BLOB, release TEXT NOT NULL, category TEXT NOT NULL, download_id TEXT,
          remote INTEGER, queued INTEGER, remote_hash TEXT, phase TEXT NOT NULL DEFAULT 'pending', paused INTEGER DEFAULT 0,
          detail TEXT DEFAULT '', progress REAL DEFAULT 0,total INTEGER DEFAULT 0,tries INTEGER DEFAULT 0,
          due REAL DEFAULT 0,created REAL NOT NULL,updated REAL NOT NULL,completed REAL, folder TEXT NOT NULL,
          cleanup INTEGER NOT NULL DEFAULT 0, missing_since REAL);
        CREATE UNIQUE INDEX IF NOT EXISTS active_source ON jobs(account,protocol,digest) WHERE phase != 'cancelled';
        CREATE UNIQUE INDEX IF NOT EXISTS download_identity ON jobs(instance,download_id) WHERE download_id IS NOT NULL AND phase!='cancelled';
        CREATE TABLE IF NOT EXISTS files(job TEXT REFERENCES jobs,id INTEGER,name TEXT NOT NULL,size INTEGER NOT NULL,
        done INTEGER DEFAULT 0,verified INTEGER DEFAULT 0,bytes INTEGER DEFAULT 0,PRIMARY KEY(job,id));
        """)

    def close(self):
        self.db.close()
        self.lock.close()

    def save_client(self, instance, account, key, settings):
        prior = self.client(instance)
        if prior and prior["account"] != str(account):
            raise Fault(
                "Instance already belongs to another TorBox account. Choose a new instance name.",
                "invalid_config",
            )
        with self.db:
            self.db.execute(
                "INSERT INTO clients VALUES(?,?,?,?) ON CONFLICT(instance) DO UPDATE SET key=excluded.key,settings=excluded.settings",
                (
                    instance,
                    str(account),
                    self.box.encrypt(key.encode()),
                    settings.model_dump_json(),
                ),
            )

    def client(self, instance):
        return self.db.execute(
            "SELECT * FROM clients WHERE instance=?", (instance,)
        ).fetchone()

    def config(self, instance):
        c = self.client(instance)
        return self.box.decrypt(c["key"]).decode(), Settings.model_validate_json(
            c["settings"]
        )

    def add(self, instance, request, usenet):
        p, digest, source = payload(request)
        c = self.client(instance)
        settings = Settings.model_validate_json(c["settings"])
        if not (
            settings.enable_torrents
            if p == "torrents"
            else settings.enable_usenet and usenet
        ):
            raise Fault(
                "This protocol is disabled or unavailable on the account.",
                "unsupported",
            )
        release = request["release"]
        title = component(
            release.get("release_title") or request["title"]["title_name"]
        )
        category = component(
            request["routing"].get("isolation_value") or request["title"]["media_facet"]
        )
        uid = "scryer-" + uuid.uuid4().hex
        prefix = (
            [component(x) for x in settings.directory.split("/")]
            if settings.directory
            else []
        )
        if prefix and prefix[0] == ".scryer-partial":
            raise Fault("Choose a directory outside the private staging area.")
        folder = "/".join(
            [*prefix, *([p] if settings.split_protocols else []), category, uid, title]
        )
        did = release.get("download_id")
        existing = self.db.execute(
            "SELECT * FROM jobs WHERE phase!='cancelled' AND ((account=? AND protocol=? AND digest=?) OR (instance=? AND download_id=?))",
            (c["account"], p, digest, instance, did),
        ).fetchone()
        if existing:
            if existing["instance"] != instance or existing["digest"] != digest:
                raise Fault(
                    "The source or request ID already belongs to another managed download."
                )
            return existing
        now = time.time()
        with self.db:
            self.db.execute(
                "INSERT INTO jobs(id,instance,account,protocol,digest,source,release,category,download_id,folder,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uid,
                    instance,
                    c["account"],
                    p,
                    digest,
                    self.box.encrypt(json.dumps(source).encode()),
                    title,
                    category,
                    did,
                    folder,
                    now,
                    now,
                ),
            )
        return self.job(uid)

    def job(self, uid):
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (uid,)).fetchone()

    def update(self, uid, **fields):
        fields["updated"] = time.time()
        with self.db:
            self.db.execute(
                "UPDATE jobs SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?",
                (*fields.values(), uid),
            )

    def files(self, uid):
        return self.db.execute(
            "SELECT * FROM files WHERE job=? ORDER BY id", (uid,)
        ).fetchall()

    def record_inventory(self, job, files):
        rows = inventory(files)
        _, settings = self.config(job["instance"])
        extensions = {
            s.strip().lower().lstrip(".")
            for s in settings.exclude_extensions.split(",")
            if s.strip()
        }

        def wanted(row):
            _, name, size = row
            base = name.rsplit("/", 1)[-1].lower()
            return (
                size >= settings.min_file_bytes
                and base.rsplit(".", 1)[-1] not in extensions
                and not (
                    settings.exclude_samples
                    and re.search(r"(?:^|[ ._-])sample(?:[ ._-]|$)", base)
                )
            )

        rows = [r for r in rows if wanted(r)]
        if not rows:
            raise Fault("No files matched the configured file filters.")
        with self.db:
            self.db.executemany(
                "INSERT INTO files(job,id,name,size) VALUES(?,?,?,?)",
                [(job["id"], *r) for r in rows],
            )
            self.db.execute(
                "UPDATE jobs SET phase='local',total=?,due=0,tries=0,detail='',updated=? WHERE id=?",
                (sum(r[2] for r in rows), time.time(), job["id"]),
            )


@contextlib.contextmanager
def directory_fd(root, parts):
    """Open each component relative to its pinned parent without following symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for p in parts:
            component(p)
            try:
                os.mkdir(p, mode=0o750, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(p, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)
