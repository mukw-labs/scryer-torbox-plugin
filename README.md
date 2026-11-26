# TorBox download client for Scryer

TorBox 0.1.0 is a community download client for Scryer 0.23.1. One native plugin accepts torrents and Usenet releases. A small companion asks TorBox to acquire the release, streams its files to your download mount, then tells Scryer where to import them. Scryer matches titles, names files and organises the library.

## GitHub installation

In Scryer 0.23.1, open **Plugins → manual upload** and select the published WebAssembly file. The repository installer on that version rejects the redirect GitHub sends for its latest-release catalog. [Download the 0.1.0 plugin](https://github.com/mukw-labs/scryer-torbox-plugin/releases/download/plugins-v3%2Ftorbox%2Fv0.1.0/scryer-torbox-0.1.0.wasm.zst) · [All release assets](https://github.com/mukw-labs/scryer-torbox-plugin/releases/latest)

Build the companion directly from the same public release tag:

```sh
docker build -t scryer-torbox-transfer:0.1.0 'https://github.com/mukw-labs/scryer-torbox-plugin.git#plugins-v3/torbox/v0.1.0'
```

The prebuilt AMD64/ARM64 image is `ghcr.io/mukw-labs/scryer-torbox-plugin:0.1.0`. To use it with the supplied Compose file, set `TRANSFER_IMAGE=ghcr.io/mukw-labs/scryer-torbox-plugin:0.1.0` in the stack's `.env` and run `docker compose pull`. For an offline install, download the release's **linux.tar.zst** image archive. All three installation methods use the service configuration below.

Version 0.1.0 has been exercised in the released Scryer container against a mock TorBox API and CDN. Live account compatibility is unverified. [Validation results](IMPLEMENTATION_REPORT.md)

## Install

You need a TorBox API key, a Scryer administrator account, Docker with Compose, and storage writable by the companion and readable by Scryer. Local installation uses Scryer's native plugin upload. The downloaded release includes the Compose file. In a standalone release directory, omit the `dist/v0.1.0/` prefix from paths below. TorBox acquisition requires internet access.

1. If using the offline archive, verify the files and load the image. For a GitHub build or registry pull, continue with step 2. Use a Docker engine with multi-platform image support, or build locally with `docker compose build` from this source tree.

   ```sh
   (cd dist/v0.1.0 && sha256sum -c SHA256SUMS)
   docker load -i dist/v0.1.0/scryer-torbox-transfer-0.1.0-linux.tar.zst
   ```

2. From the directory containing `compose.yaml`, create persistent directories and the service secret. Run this as the user that will own the downloads. Create the secret once and save it in your password manager. The companion uses it to encrypt access keys and pending submissions. Replacing it makes the old state unreadable.

   ```sh
   mkdir -p state downloads secrets
   chmod 700 state secrets
   chmod 750 downloads
   (umask 077 && set -C && openssl rand -hex 32 > secrets/transfer_token)
   PUID="$(id -u)" PGID="$(id -g)" docker compose up -d --no-build
   docker compose ps
   ```

   Set `PUID` and `PGID` in your stack's `.env` for future starts. Ensure that this identity can read the secret and write both mounts. For Dockge, place the Compose file in a stack directory, set `STATE_PATH`, `DOWNLOAD_PATH` and `TOKEN_PATH` to the host paths and deploy. The Compose service checks `/health`, drops Linux capabilities and uses a read-only root filesystem. Keep SQLite on a local disk. The download mount may be network-backed if it supports the filesystem operations below.

3. Give Scryer a route to the companion. A host-process Scryer can use `127.0.0.1:8787`. For two containers, attach Scryer and the companion to a common Docker network and use `torbox-transfer:8787`. For example, declare the Scryer stack's existing Docker network as an external network in the companion Compose stack, and attach the service to it. The supplied host port binds to loopback. For a remote host, terminate HTTPS at a trusted reverse proxy, enable HTTPS in the client settings, and send requests directly to the final URL.

4. In Scryer's **Plugins** settings, choose the manual upload option, select `scryer-torbox-0.1.0.wasm.zst`, review the descriptor and enable the plugin. Open **Download Clients**, add **TorBox**, and enter the companion host, port, TorBox API key and the companion access token from your password manager. Choose a unique, stable **Client instance name**, for example `main`. Select **Test Connection**. It reports account plan, expiry when available, extra slots and Usenet availability. Save and enable the client.

5. Mount the download directory in Scryer. The simplest setup mounts the same host directory as `/downloads` in both containers. If Scryer uses `/data/inbox`, configure its remote path mapping for this client from `/downloads` to `/data/inbox`. Set a separate library root, for example `/library/movies` or `/library/tv`. Enable completed-download handling in Scryer. Grab an authorised release and check its destination and library import in Activity.

The GitHub release includes the v3 catalog, artifact checksums and Sigstore signature bundles. The release workflow signs them with its GitHub repository identity.

## Acquisition and import

**Torrents.** Use a Scryer indexer that returns a magnet or resolves the torrent file. Scryer handles indexer authentication and redirects during artifact retrieval. Torrent bytes are uploaded intact, preserving tracker metadata. Supply v1 hex or base32 magnets, v1 torrents, or hybrid torrents with a v1 piece list. Pure v2 acquisition is unverified and rejected. Private tracker use depends on tracker rules and TorBox support. Select account default, automatic, seed or do not seed in the native client. Scryer-side pausing suspends the managed job locally. TorBox controls the remote torrent and its seeding lifecycle.

**Usenet.** Enable Usenet on an eligible account and configure a Scryer Usenet indexer. The client uploads the resolved NZB, including the release password when supplied by the indexer. The account check uses the documented Pro plan ID and expiry. Provider-side restrictions remain authoritative. Keep TorBox's default post-processing for normal media imports. Alternatives are no processing, repair, repair and unpack, or repair/unpack/delete source archives. When you explicitly retain archives, they appear in the verified inventory according to your filters. TorBox handles extraction.

**Paths and categories.** Set movie, series and anime routing categories in Scryer. The optional download subdirectory is relative to the companion's mount. With split protocols and the category `tv`, a pack lands in `/downloads/torrents/tv/<managed-job-id>/<release-title>/`, retaining provider-relative paths. The unique job directory prevents two releases from overwriting each other. All files, including subtitles and metadata, are retained by default. Minimum size, excluded extensions and sample filtering are optional. A filter can remove a legitimate small episode or subtitle.

**Completion.** Remote progress occupies the first half of Scryer's progress bar. Local bytes occupy the second half. The companion publishes the verified directory and file inventory only after every selected file is ready. Pauses and restarts retain partial files. Scryer's import acknowledgement retires the job. Finished local files remain available even when remote cleanup is enabled. Manage local retention separately after confirming the library import. TorBox's own retention policy still applies.

## Limits and configuration

| Control | Default and effect |
|---|---|
| Cache and capacity | Cached-only is off. Both protocols accept cached and uncached jobs. At capacity, the local queue defers work. Cache changes are checked at create time. |
| Remote concurrency | Separate active torrent, active Usenet and combined limits. Zero leaves capacity to the account and provider. Observed active jobs from other clients count toward configured caps. |
| Submissions | 30 torrent and 30 Usenet creates/hour by default. One companion coordinates token budgets across its instances and across sync/async creates. Other applications' consumption is reflected in provider rate headers and capacity responses. |
| Polling | 30 seconds per active protocol/account by default. Jobs share list pages and cache checks. Errors and rate limits defer the next attempt with backoff, jitter and provider wait times. |
| Local concurrency | Two jobs and two simultaneous files by default. The instance settings and process-wide ceilings both apply. Large packs return to the scheduler between groups of files. |
| Bandwidth | Per-client, process-wide and per-file byte/second caps. Zero means unlimited at that level. One connection per file supports HTTP Range resume. |
| Hold new submissions | Pauses new remote creates while local transfers and polling continue. |
| Removal | Explicitly removing a job cancels local work. Independent options allow cleanup of its private partials, removal of the owned remote job, or remote cleanup following a destructive import acknowledgement. All default off. |

The Compose environment exposes `TRANSFER_JOBS`, `TRANSFER_FILES`, `TRANSFER_BANDWIDTH` (bytes/s), and `TRANSFER_FREE_BYTES` (10 GiB). Additional service environment variables can be set under `environment` in the stack.

| Variable | Default |
|---|---|
| TRANSFER_FILE_BANDWIDTH | 0 bytes/s |
| TRANSFER_RESUME | true |
| TRANSFER_RETRIES | 5 transient local retries |
| TRANSFER_STALL | 120 seconds |
| TRANSFER_TIMEOUT | 30 seconds for API operations and CDN connection setup |
| DOWNLOAD_ROOT / STATE_DIR | /downloads and /state |
| TOKEN_FILE | /run/secrets/transfer_token |

Use one companion per state directory and route all clients sharing an API token through it. Start with the default budgets and worker counts. Set a lower local bandwidth cap where transfers compete with playback. The standard settings and validation live in [the plugin descriptor](plugin/descriptor.json) and [the companion models](companion/models.py).

## Storage and security

Mount the download filesystem separately from the library and restrict writes to trusted processes. Partial files sit under `.scryer-partial` on the download filesystem. The companion pins parent directory handles, rejects traversal and symlink components, checks available space and length, fsyncs completed data, and creates the final name with an atomic, no-overwrite hard link. A retry can recognise its own already-committed inode. Files are created with mode 0640 and directories with 0750, subject to the service umask.

For NFS or SMB, mount the share on the Docker host and bind it into both containers. Verify hard links, stable inode identity, directory fsync, permissions and available-space reporting on that specific mount. Keep staging and final download paths on the same filesystem. Network filesystems were not exercised in release testing.

The companion uses the fixed production TorBox HTTPS API and verifies TLS. TorBox credentials travel to the private companion via HTTP Basic authentication, which requires HTTPS across untrusted networks. TorBox uses Bearer authentication for ordinary calls and a token parameter when generating links. The CDN receives a fresh, unauthenticated request. Redirects and DNS results are validated before connection. Media never enters the WebAssembly guest. Keep reverse-proxy request headers, bodies and query strings out of access logs. Preserve the service secret, state directory and Scryer configuration together in access-controlled backups.

## Troubleshooting

| Symptom | Check |
|---|---|
| Test Connection fails | Check the container health, shared network/host, TLS hostname, both secrets, and account expiry. Localhost inside Scryer points to the Scryer container. |
| Release stays queued | Check capacity, pending budget, account plan, hold-new-submissions and queue message. Allow the displayed backoff window. |
| Submission is unconfirmed | The companion searches active and queued lists for its unique marker. After the reconciliation window, inspect TorBox and resume reconciliation. Re-adding an ambiguous release can spend another slot. |
| Stalled local transfer or warning | Check disk space, file ownership, existing files, share hard-link support and remote retention. Correct the cause and resume a held local job. An interrupted transfer asks for a fresh CDN link. |
| Completed but not imported | Check Scryer's path mapping and file access from inside its container, title match, episode metadata, library root, filters and sample rules. Compare the reported destination to the actual mount. |
| Existing TorBox download detected | The companion leaves foreign jobs with their owner. Finish or resolve them in the originating client. |
| Container cannot read old state | Restore the matching service secret and verify UID/GID. Stop the running writer before starting a second process or taking a file-level state backup. |

## Migrate from RDT Client

1. Pause new grabs in Scryer. Let RDT Client finish or explicitly account for each pending job. Confirm its completed files imported. Keep RDT's database, download tree and provider configuration.
2. Disable the existing RDT-backed download client in Scryer. Install the TorBox provider, give it a distinct instance name and start with cleanup disabled.
3. To reuse an existing download mount, set a fresh relative subdirectory such as `torbox-native`. Keep RDT's directories and partial files in place. The new provider does not adopt them.
4. Submit one authorised title that is absent from both queues. Verify its local size, the reported Scryer path and the final library entry. Then resume normal grabs. To roll back, hold new work, drain the native queue and re-enable the old client.

## Upgrade, remove and build

Before upgrading, hold new submissions, drain active work, stop the companion and back up its state and secret. Retain the download mount. Load the new image, update the Compose image tag, upload the matching component, start the companion with the same paths and secret, and test the connection. Keep the prior image, component and backup together for rollback.

To uninstall, disable the client, resolve any queued jobs, remove the client and plugin in Scryer, then stop the companion with `docker compose down`. Inspect the library and pending files before deciding what to retain. Remote jobs remain in the TorBox account under its retention policy.

The reproducible build uses Rust 1.99.1, the wasm32-wasip2 target, wasm-tools, zstd, uv, Python 3.12 and the pinned official Scryer plugin tooling. The end-to-end test also needs Docker and ffmpeg.

```sh
uv sync --locked --python 3.12
uv run pytest -q
rustup target add wasm32-wasip2 --toolchain 1.99.1
RUSTUP_TOOLCHAIN=1.99.1 cargo test --locked --manifest-path plugin/Cargo.toml
git clone https://github.com/scryer-media/scryer-plugins.git ../scryer-plugins
git -C ../scryer-plugins checkout 71342570dabae156f5e0f4df43130460716d6824
RUSTUP_TOOLCHAIN=1.99.1 cargo run --locked --profile xtask-release --manifest-path ../scryer-plugins/xtask/Cargo.toml -- plugin validate "$PWD/plugin"
uv run python scripts/package.py dist/v0.1.0
docker compose build
uv run python scripts/scryer_smoke.py dist/v0.1.0/scryer-torbox-0.1.0.wasm.zst
```

The optional live test reads account information only. With an API key already supplied securely as `TORBOX_API_KEY`, run `TORBOX_LIVE_TEST=1 uv run pytest -q tests/test_live.py`. CI uses generated credentials and synthetic content. See the [CI workflow](.github/workflows/ci.yml), [release workflow](.github/workflows/release-plugin.yml), [architecture](ARCHITECTURE.md), [API reference](API_REFERENCE.md), [changelog](CHANGELOG.md) and [licences](ATTRIBUTION.md).

For maintainers, an authorised push of a tag such as `plugins-v3/torbox/v0.1.0` runs validation and releases the signed assets. Catalog rows record the uncompressed component length and digests for both the downloaded encoding and the decoded WebAssembly. The workflow verifies the tag, catalog identity and signatures before creating the release.
