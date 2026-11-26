# Runtime and ownership

Research baseline, 26 November 2026.

| Source | Revision | Relevant implementation |
|---|---|---|
| [Scryer](https://github.com/scryer-media/scryer/tree/6f826335fe97dba2e7283eac86ee573d73828387) | 6f826335fe97dba2e7283eac86ee573d73828387 (0.23.1) | crates/scryer-plugins/src/{loader,download_client_adapter,plugin_http_host}.rs, wasmtime_host/{command_host,download_client_component_host}.rs, crates/scryer-plugin-sdk/src/{command,lib,host}.rs |
| [Scryer plugins](https://github.com/scryer-media/scryer-plugins/tree/71342570dabae156f5e0f4df43130460716d6824) | 71342570dabae156f5e0f4df43130460716d6824 | download_clients/, pdk/scryer-plugin-pdk/wit/, pdk/scryer-plugin-conformance/, xtask/, .github/workflows/release-plugin-v3.yml |
| [RDT Client](https://github.com/rogerfar/rdt-client/tree/a669bd3677d07d631fe09557fab425590cfa7a8e) | a669bd3677d07d631fe09557fab425590cfa7a8e | server/RdtClient.Service/Services/DebridClients/TorBoxDebridClient.cs, Services/{Torrents,UnpackClient,Downloaders}, RdtClient.Service.Test/Services/TorrentClients/TorBoxDebridClientTest.cs |
| [TorBox Python SDK](https://github.com/TorBox-App/torbox-sdk-py/tree/fdad9c5b5f98e00997aa4880aaa689af1c287a3f) | fdad9c5b5f98e00997aa4880aaa689af1c287a3f | torbox/client.py, generated models and upload helpers |

## Host boundary

The WASI Preview 2 world scryer:download-client/download-client@1.0.0 exports describe and process. Each exchanges UTF-8 JSON. The single scryer:host/services@1.0.0 import exchanges postcard messages. A fresh guest handles each invocation. ConfigGet reads instance settings. StateGet/StateSet share a host instance's memory across calls. There are no filesystem preopens or background tasks. HTTP responses have bounded, buffered bodies. Archive services and blackhole handoff handle specific host operations. None accepts a resumable CDN-to-disk job. A native plugin plus a separately managed companion avoids any change to Core.

The descriptor's accepted_inputs carries multiple protocols. Core's indexer artifact transport resolves protected and redirected downloads before the client router accepts their bytes. The implementation is in `crates/scryer-infrastructure-acquisition/src/indexers/artifact_transport.rs` and `crates/scryer-infrastructure-acquisition/src/downloads/clients/router.rs`. The companion accepts resolved bytes and magnets. It never connects back to an indexer. SABnzbd, NZBGet and Weaver are native Core adapters. The plugin repository supplies qBittorrent, Transmission, aria2, Deluge, Download Station, Flood, Freebox, rqbit, rTorrent, Tribler and both blackholes. Their category/directory isolation, typed queue responses and component packaging inform this implementation.

## State and import

The companion is the single writer to a local SQLite state directory. One deployment coordinates providers sharing an account. The configured instance name scopes a Scryer client because the guest configuration does not receive Core's client_id. The local job ID is independent of TorBox's protocol-scoped numeric ID. A remote name marker helps identify an accepted request after a lost create response. User-visible release titles and file paths are stored separately.

Remote acquisition and local retrieval have separate workers. Local files retain their relative paths under an exclusive managed job directory. The host adapter maps PluginCompletedDownload.dest_dir, content_paths and output_kind into Core's completed-download pipeline. MarkImported and MarkImportedNonDestructive acknowledge import. Neither requires deleting files. Mapping paths and importing media are Core responsibilities.

RDT issues #999 and #1041 and fixes a180c1b, ccab3df, e8a86cf informed handling of cached CDN links, duplicate responses, actual output paths and full file inventories. Its changelog also records undersized successful responses and CDN user-agent failures. RDT code is not linked.
