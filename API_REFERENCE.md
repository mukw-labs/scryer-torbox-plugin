# TorBox API baseline

The production origin is https://api.torbox.app/v1/api. The [OpenAPI document](https://api.torbox.app/openapi.json) inspected on 26 November 2026 had SHA-256 b892f55b20c813b3ad4e754766acea4c82d76a8866135c3ddb287f9767e04ebb.

| Operation | Wire contract |
|---|---|
| Account | GET /user/me with Bearer, settings omitted. Plan, premium_expires_at and additional_concurrent_slots are descriptive. There is no universal numeric total-slot field. |
| Create | POST /torrents/createtorrent with multipart file or magnet. POST /usenet/createusenetdownload with file or a non-redirecting link. Normal success returns torrent_id or usenetdownload_id and hash. A queued result has queued_id. |
| Async alternative | /torrents/asynccreatetorrent and /usenet/asynccreateusenetdownload acknowledge acceptance with null data. A durable local queue can use synchronous creation without holding a Scryer invocation open. |
| Cache | GET or POST /{torrents,usenet}/checkcached. Batch POST JSON hashes, format=object. add_only_if_cached enforces the policy atomically at creation. Combining it with as_queued can enqueue an uncached item. |
| Monitor | GET /{torrents,usenet}/mylist, offset/limit, files, bypass_cache. A single id changes the response shape to an object. Lists can be cached for 600 seconds. |
| Queue | GET /queued/getqueued with type and pagination, POST /queued/controlqueued. A queue ID and an active download ID have different meanings. |
| File links | GET /{torrents,usenet}/requestdl with token, torrent_id or usenet_id, file_id and redirect=false. POST requestdl/batch accepts file_ids and returns a per-file result. Links expire. The CDN request carries no API authorization header. |
| Control | POST /torrents/controltorrent supports delete, resume and reannounce. POST /usenet/controlusenetdownload supports delete. There is no documented generic remote pause. |
| Acquisition options | Omit seed for account default, 1 auto, 2 seed, 3 do not seed. NZB post_processing values are -1 default, 0 none, 1 repair, 2 repair and unpack, 3 repair, unpack and delete sources. password is an NZB multipart field. |

The companion shares a conservative 300/minute budget across ordinary endpoints for each token, alongside endpoint-specific limits. All torrent creates count toward their endpoint's minute quota. Uncached creates share 60/hour across both forms. Usenet creates share 60/hour. Web downloads have their own 60/hour budget and are outside this client's protocol set. Retry-After, X-RateLimit-Limit, -Remaining and -Reset reflect consumption by other applications. The SDK also handles 429 and 503. Creation needs special handling because replay can produce another download.

Account restrictions can change independently of plan names. Treat API decisions as authoritative. The OAuth authorization-code flow uses PKCE S256, dynamic registration and returns the account API key with no refresh token. The download-client settings contract lacks a browser callback. Password fields support direct API key configuration.

[Authentication](https://api-docs.torbox.app/docs/authentication) · [Rate limits](https://api-docs.torbox.app/docs/rate-limits) · [Errors](https://api-docs.torbox.app/docs/errors) · [Torrents](https://api-docs.torbox.app/docs/torrents) · [Usenet](https://api-docs.torbox.app/docs/usenet) · [SDK differences](https://api-docs.torbox.app/docs/sdks)

## Companion control API

The native component sends one `POST /v1/command` to the configured companion origin. HTTP Basic carries the companion secret as username and TorBox key as password. Use private networking or a TLS reverse proxy. The companion never returns either credential. An unauthenticated `GET /health` checks database access and returns a status string.

The JSON request has three fields. `instance` names a stable Scryer client, `settings` contains only descriptor-defined acquisition and local settings, and `command` is Scryer's SDK-serialized download-client operation and request. A successful HTTP 200 contains `{"ok": ...}`. An application error contains `{"err":{"code":"...","public_message":"...","retry_after_seconds":30}}`. Invalid companion authentication returns HTTP 401. Add commands return a stable client item ID and optional torrent hash. Queue/history/scoped feedback, completed lookup, controls and both import acknowledgements use the corresponding SDK shapes. The native component checks replies against the SDK type before returning them to Scryer. [SDK command definitions](https://github.com/scryer-media/scryer/blob/6f826335fe97dba2e7283eac86ee573d73828387/crates/scryer-plugin-sdk/src/command.rs)

A successful asynchronous create can have null data. The worker records a reconciliation state before transmitting and searches the lists for its unique name marker. A transport interruption or malformed success reply takes the same path. A confirmed capacity rejection defers the job. A vanished cache entry can fall back to an uncached create only after an explicit rejection and a new budget reservation. The resumed HTTP download checks the complete range and expected file length. A size match records transfer completeness, not a provider cryptographic checksum.
