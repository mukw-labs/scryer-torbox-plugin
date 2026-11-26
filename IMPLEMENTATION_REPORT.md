# TorBox 0.1.0 implementation report

## Delivered

The installable native component and the Linux transfer image are in `dist/v0.1.0`. The component uses provider ID `torbox`, SDK 3.18.0 and PDK 0.8.0. It registers torrent and Usenet inputs in one Scryer download-client configuration. The companion owns remote submissions, SQLite state and the local transfer workers. Scryer owns matching, naming, library import and acknowledgement. The implementation uses released Scryer interfaces without a Core patch.

## Validation on 26 November 2026

| Area | Execution and result |
|---|---|
| Native installation | Installed the packaged .wasm.zst through the 0.23.1 host's manual upload mutation. Registered the provider, saved both secret fields and successfully ran Test Connection through the installed component. |
| Movie and television | The actual Scryer container submitted two magnets to the companion with a mock TorBox account and CDN. It imported and renamed a synthetic movie and both episodes of a season pack. All three library files matched the generated source bytes. |
| Usenet | Executed a resolved NZB add command in Wasmtime with the official conformance host. Separate HTTP integration tests covered eligible and ineligible accounts, NZB upload, post-processing, remote repair state, local multi-file retrieval, restart and import acknowledgement. |
| Companion | 62 Python cases passed. The explicitly opt-in live account check was skipped. Cases include timeout after creation, queue promotion, lost cache entries, cooldowns, scoped lists, restart recovery, range validation, CDN errors, space/permissions, concurrency, aggregate throttling, redirects, malicious paths, symlinks, collisions and cleanup ownership. |
| Component | Rust unit test, two host integration tests and generated documentation test passed. The official suite checked the WASI component world, describe/process, host calls and errors. Rustfmt, Clippy with warnings denied, Ruff formatting and lint passed. |
| Packaging | Official Scryer xtask built, stripped, embedded and compared the descriptor, validated the component and decompressed both release encodings to the same bytes. The catalog generator's test output passed the upstream community entry and artifact validators, including compressed and raw digests and raw byte lengths. |
| Containers and workflows | Built AMD64 and ARM64 manifests, loaded the offline Docker archive, and imported the companion server module on both architectures. ARM64 used emulation. The supplied Compose deployment passed its health check as UID 1000 and returned HTTP 401 for an unauthenticated command. Docker Compose validation and actionlint passed. |
| Dependencies | pip-audit found no known vulnerabilities in the locked Python runtime requirements. Cargo audit returned ten advisory warnings for transitive dependencies. No advisories were suppressed. |

The import test caught a real integration error. Core prefers an optional torrent hash when building its completed-history locator. Returning that hash alongside a different opaque item ID prevented lookup by the ID returned on submission. The plugin now preserves the hash on add and queue records and consistently supplies the managed item ID for completed-history lookup.

## Deployment boundaries

- The TorBox API and CDN were simulated for the acquisition and transfer tests. No production key, live submissions, paid quota, remote deletion or external private tracker was used. Direct live TorBox behaviour, provider retention and account-specific policies remain unverified.
- The storage tests and real imports used a local Linux filesystem. NFS and SMB deployments require a share with compatible hard links, directory fsync, file permissions and stable inode identity.
- Cargo audit attributed one unmaintained-crate warning to `atomic-polyfill 1.0.3` and nine unsoundness warnings to `heapless 0.7.17`. These arrive through the official PDK's postcard dependency. This release retains the upstream ABI and dependency chain. The audit findings do not establish whether an affected code path is reachable from this component.
- The published release workflow signed and verified the catalog, components and checksum manifest. The GHCR image was accessible anonymously for AMD64 and ARM64. Scryer 0.23.1 refused the HTTP redirect from GitHub's latest-release catalog URL during a repository installation. Its native file-upload path accepted the published component. [Public release](https://github.com/mukw-labs/scryer-torbox-plugin/releases/latest)

Build instructions, migration, settings and storage details are in [README.md](README.md). The reference commits and provider wire contracts are in [ARCHITECTURE.md](ARCHITECTURE.md) and [API_REFERENCE.md](API_REFERENCE.md).
