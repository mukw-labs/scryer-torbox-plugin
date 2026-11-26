"""Assemble the official xtask outputs and a repository-bound Scryer v3 catalog."""

import argparse
import hashlib
import json
import re
import shutil
import tomllib
from pathlib import Path

import blake3

ROOT = Path(__file__).resolve().parents[1]


def digests(path):
    data = path.read_bytes()
    return [
        "blake3:" + blake3.blake3(data).hexdigest(),
        "shake256:" + hashlib.shake_256(data).hexdigest(32),
    ]


def checksums(out):
    lines = []
    for path in sorted(out.iterdir()):
        if path.is_file() and path.name != "SHA256SUMS":
            with path.open("rb") as file:
                lines.append(
                    hashlib.file_digest(file, "sha256").hexdigest() + "  " + path.name
                )
    (out / "SHA256SUMS").write_text("\n".join(lines) + "\n")


def package(out, repository):
    desc = json.loads((ROOT / "plugin/descriptor.json").read_bytes())
    version = desc["version"]
    meta = tomllib.loads((ROOT / "plugin/Cargo.toml").read_text())["package"]
    if meta["version"] != version:
        raise ValueError("Cargo and descriptor versions differ")
    out.mkdir(parents=True, exist_ok=True)
    raw = out / f"scryer-torbox-{version}.wasm"
    source = ROOT / "plugin/target/validated-package"
    for ext in ("", ".zst", ".br"):
        shutil.copyfile(source / ("plugin-v3.wasm" + ext), out / (raw.name + ext))
    shutil.copyfile(ROOT / "plugin/descriptor.json", out / "descriptor.json")
    for name in (
        "compose.yaml",
        "LICENSE",
        "CHANGELOG.md",
        "ATTRIBUTION.md",
        "README.md",
        "ARCHITECTURE.md",
        "API_REFERENCE.md",
        "IMPLEMENTATION_REPORT.md",
    ):
        shutil.copyfile(ROOT / name, out / name)
    if repository:
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository):
            raise ValueError("Expected a GitHub owner/repository")
        url = f"https://github.com/{repository}"
        artifacts = []
        for ext in (".zst", ".br"):
            path = out / (raw.name + ext)
            asset = (
                f"{url}/releases/download/plugins-v3%2Ftorbox%2Fv{version}/{path.name}"
            )
            artifacts.append(
                dict(
                    runtime="wasm32-wasip2",
                    required_features=[],
                    url=asset,
                    signature_url=asset + ".bundle.zst",
                    bytes=raw.stat().st_size,
                    digests=digests(path),
                    wasm_digests=digests(raw),
                )
            )
        entry = dict(
            id=desc["id"],
            name=desc["name"],
            description=meta["description"],
            plugin_type=desc["provider"]["kind"],
            provider_type=desc["provider"]["provider_type"],
            publisher=repository.split("/")[0],
            status=meta["metadata"]["scryer"]["status"],
            support_tier="unverified",
            docs_url=url,
            source_repo=url,
            required_signer=dict(
                github_repository=repository,
                github_workflow=".github/workflows/release-plugin.yml",
            ),
            releases=[
                dict(
                    version=version,
                    sdk_constraint=desc["sdk_constraint"],
                    min_scryer_version=meta["metadata"]["scryer"]["min_scryer_version"],
                    artifacts=artifacts,
                )
            ],
        )
        catalog = dict(
            schema_version="scryer.plugin.catalog.v3",
            catalog_version=1,
            plugins=[entry],
        )
        (out / "catalog-v3.json").write_text(json.dumps(catalog, indent=2) + "\n")
    checksums(out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--repository")
    parser.add_argument("--checksums-only", action="store_true")
    args = parser.parse_args()
    if args.checksums_only:
        checksums(args.out)
    else:
        package(args.out, args.repository)
