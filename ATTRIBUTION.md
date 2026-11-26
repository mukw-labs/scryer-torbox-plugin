# Licence and upstream attribution

This plugin and companion are distributed under the GNU General Public License, version 3 only. The full text is in [LICENSE](LICENSE).

The host and download-client WIT definitions under `plugin/wit` come from the Scryer plugin development kit at revision `71342570dabae156f5e0f4df43130460716d6824`, licensed under GPL-3.0. The Rust component uses the official Scryer SDK and PDK. The conformance suite is a development dependency. [Scryer Plugins](https://github.com/scryer-media/scryer-plugins/tree/71342570dabae156f5e0f4df43130460716d6824)

RDT Client and TorBox's Python SDK were consulted for interoperability and API behaviour. The application does not include their implementation. Their source revisions and relevant files are recorded in [ARCHITECTURE.md](ARCHITECTURE.md).

Runtime dependencies and versions are recorded in `plugin/Cargo.lock` and `uv.lock`. The container includes Python, Debian and third-party Python packages. Their licences are retained in the corresponding installed package metadata and system copyright files.
