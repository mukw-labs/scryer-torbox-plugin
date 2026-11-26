import secrets

from aiohttp import web


class Provider:
    def __init__(self):
        self.key = secrets.token_urlsafe(32)
        self.files = {
            0: ("Show S01/Show S01E01.mkv", b"episode one"),
            1: ("Show S01/Show S01E02.mkv", b"episode two"),
            2: ("Show S01/English.srt", b"subtitle"),
        }
        self.remote = {"usenet": [], "torrents": []}
        self.queued = []
        self.calls = []
        self.cache = False
        self.answers = {}
        self.mode = "normal"
        self.plan = 2
        self.origin = ""
        self.create_count = 0
        self.cdn_headers = []
        self.forms = []

    def ok(self, data):
        return web.json_response({"success": True, "data": data, "error": None})

    async def handle(self, r):
        p = r.path.strip("/").split("/")
        self.calls.append(r.path)
        if p[0] == "file":
            assert "Authorization" not in r.headers and self.key not in str(r.rel_url)
            self.cdn_headers.append(dict(r.headers))
            data = self.files[int(p[-1])][1]
            if self.mode == "expired":
                return web.Response(status=403)
            if self.mode == "redirect" and len(p) == 2:
                raise web.HTTPFound("/file/final/" + p[-1])
            if self.mode == "short":
                return web.Response(body=data[:-1])
            if self.mode == "empty":
                return web.Response(body=b"")
            if self.mode == "interrupt":
                out = web.StreamResponse(headers={"Content-Length": str(len(data))})
                await out.prepare(r)
                await out.write(data[:3])
                r.transport.abort()
                return out
            if r.headers.get("Range") and self.mode != "ignore":
                start = int(r.headers["Range"][6:-1])
                header = (
                    f"bytes {start}-{len(data) - 1}/{len(data)}"
                    if self.mode != "bad-range"
                    else "bytes 1-2/9"
                )
                return web.Response(
                    status=206, headers={"Content-Range": header}, body=data[start:]
                )
            return web.Response(body=data)
        if "requestdl" in p:
            assert r.query["token"] == self.key and "Authorization" not in r.headers
        else:
            assert r.headers["Authorization"] == "Bearer " + self.key
        if r.path in self.answers:
            status, body, headers = self.answers[r.path]
            return web.Response(status=status, body=body, headers=headers)
        if p == ["user", "me"]:
            return self.ok({"id": 42, "plan": self.plan})
        if p[-1] == "mylist":
            rows = self.remote[p[0]]
            if "id" in r.query:
                return self.ok(
                    next((j for j in rows if j["id"] == int(r.query["id"])), None)
                )
            offset = int(r.query["offset"])
            return self.ok(rows[offset : offset + int(r.query["limit"])])
        if p[-1] == "getqueued":
            return self.ok(self.queued)
        if p[-1] == "checkcached":
            hashes = (await r.json())["hashes"]
            return self.ok({h: {"hash": h} for h in hashes} if self.cache else {})
        if "create" in p[-1]:
            self.create_count += 1
            data = await r.post()
            self.forms.append(
                {
                    k: v
                    for k, v in data.items()
                    if k not in ("file", "password", "magnet")
                }
            )
            if data["add_only_if_cached"] == "true" and not self.cache:
                return web.json_response(
                    {"success": False, "error": "DOWNLOAD_NOT_CACHED"}
                )
            item = dict(
                id=self.create_count,
                name=data["name"],
                hash="remotehash",
                progress=1,
                size=sum(len(b) for _, b in self.files.values()),
                download_state="cached",
                download_present=True,
                download_finished=True,
                files=[
                    {"id": i, "name": n, "size": len(b)}
                    for i, (n, b) in self.files.items()
                ],
            )
            self.remote[p[0]].append(item)
            if self.mode == "ambiguous":
                return web.Response(status=503)
            if "async" in p[-1]:
                return self.ok(None)
            return self.ok(
                {
                    "hash": item["hash"],
                    ("torrent_id" if p[0] == "torrents" else "usenetdownload_id"): item[
                        "id"
                    ],
                }
            )
        if p[-1] == "requestdl":
            return self.ok(self.origin + "/file/" + r.query["file_id"])
        if p[-1] == "batch":
            return self.ok(
                [
                    dict(file_id=i, success=True, url=self.origin + "/file/" + str(i))
                    for i in (await r.json())["file_ids"]
                ]
            )
        if "control" in p[-1]:
            data = await r.json()
            assert data["operation"] == "delete" and "all" not in data
            self.remote[p[0]] = [
                v for v in self.remote[p[0]] if v["id"] not in data.values()
            ]
            return self.ok(None)
        raise AssertionError(r.path)
