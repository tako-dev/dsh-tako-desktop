#!/usr/bin/env python3
"""Publish DSH Tako GitHub Release installers to dl.lven.asia (R2 + DogeCloud CDN).

Uploads the macOS arm64 DMG and Windows x64 EXE from a verified GitHub Release
asset directory under the shared layout:
  apps/dsh-tako/macos-arm64/<version>/DSH-Tako-<version>-mac-arm64[-unsigned].dmg
  apps/dsh-tako/windows-x64/<version>/DSH-Tako-<version>-win-x64.exe
  apps/dsh-tako/latest.json

Atomic publish sequence:
  1. Verify local SHA-256 against SHA256SUMS.txt and check remote latest.json
     downgrade guard (refusing to regress unless --force-older is passed).
  2. Upload immutable installers to Cloudflare R2 (default; DogeCloud OSS pulls
     binaries on demand via mirror-storage; pass --upload-binaries-to-doge on
     China/HK runners to also push binaries directly to DogeCloud OSS).
  3. When --verify is set, verify every installer URL on dl.lven.asia (HEAD 200,
     Range 206, and full-body SHA-256 matching SHA256SUMS.txt) BEFORE flipping
     latest.json.
  4. Upload apps/dsh-tako/latest.json to both R2 and DogeCloud OSS, submit a
     DogeCloud CDN URL refresh, and verify latest.json consistency.
  5. Prune older version directories on both R2 and DogeCloud OSS.

Zero third-party Python dependencies (stdlib + aws CLI on GitHub-hosted runners).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import urllib.request

SCRIPTS_DIR = Path(__file__).resolve().parent


def _load_sibling_module(name: str, filename: str):
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_STORAGE = _load_sibling_module("dsh_cdn_storage", "dsh_cdn_storage.py")
_VERIFY = _load_sibling_module("dsh_cdn_verify", "dsh_cdn_verify.py")

S3Client = _STORAGE.S3Client
build_targets = _STORAGE.build_targets
dogecloud_api_request = _STORAGE.dogecloud_api_request
fetch_dogecloud_s3_credentials = _STORAGE.fetch_dogecloud_s3_credentials
infer_s3_region = _STORAGE.infer_s3_region
refresh_dogecloud_cdn_urls = _STORAGE.refresh_dogecloud_cdn_urls

DEFAULT_VERIFY_RETRIES = _VERIFY.DEFAULT_VERIFY_RETRIES
DEFAULT_VERIFY_DELAY = _VERIFY.DEFAULT_VERIFY_DELAY
HEAD_TIMEOUT_SECONDS = _VERIFY.HEAD_TIMEOUT_SECONDS
RANGE_TIMEOUT_SECONDS = _VERIFY.RANGE_TIMEOUT_SECONDS
RANGE_PROBE_MAX_BYTES = _VERIFY.RANGE_PROBE_MAX_BYTES
_verify_single_asset_once = _VERIFY.verify_single_asset_once
verify_installers_on_cdn = _VERIFY.verify_installers_on_cdn
_verify_manifest_once = _VERIFY.verify_manifest_once
verify_manifest_on_cdn = _VERIFY.verify_manifest_on_cdn

DEFAULT_CDN_BASE = "https://dl.lven.asia"
DEFAULT_KEY_PREFIX = "apps/dsh-tako"
DEFAULT_GITHUB_REPO = "tako-dev/dsh-tako-desktop"
DEFAULT_KEEP_VERSIONS = 2

BINARY_CACHE_CONTROL = "public, max-age=31536000, immutable"
R2_MANIFEST_CACHE_CONTROL = "public, max-age=300"
DOGE_MANIFEST_CACHE_CONTROL = "public, max-age=120"
MANIFEST_CONTENT_TYPE = "application/json; charset=utf-8"

STABLE_TAG_RE = re.compile(r"^v(\d+\.\d+\.\d+)$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    platform: str
    role: str
    version: str
    local_path: Path | None
    sha256: str
    size: int | None
    object_key: str
    cdn_url: str
    github_url: str


def parse_version_tuple(version: str) -> tuple[int, int, int] | None:
    raw = version.strip()
    if raw.startswith("v"):
        raw = raw[1:]
    parts = raw.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def parse_stable_tag(tag: str) -> str:
    match = STABLE_TAG_RE.fullmatch(tag.strip())
    if not match:
        raise ValueError(f"Release tag must be stable vMAJOR.MINOR.PATCH, got {tag!r}")
    return match.group(1)


def parse_sha256sums(text: str) -> dict[str, str]:
    sums: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) != 2:
            raise ValueError(f"Malformed SHA256SUMS.txt line: {line!r}")
        digest, name = parts[0].lower(), parts[1]
        if not SHA256_HEX_RE.fullmatch(digest):
            raise ValueError(f"Invalid SHA-256 digest in SHA256SUMS.txt: {line!r}")
        if name != os.path.basename(name) or name in (".", "..") or "/" in name or "\\" in name:
            raise ValueError(f"Unsafe asset filename in SHA256SUMS.txt: {name!r}")
        if name in sums:
            raise ValueError(f"Duplicate entry in SHA256SUMS.txt: {name!r}")
        sums[name] = digest
    if not sums:
        raise ValueError("SHA256SUMS.txt is empty")
    return sums


def compute_sha256_and_size(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            digest.update(chunk)
    return digest.hexdigest(), total


def select_release_assets(
    *,
    tag: str,
    sums: dict[str, str],
    assets_dir: Path | None,
    cdn_base: str = DEFAULT_CDN_BASE,
    key_prefix: str = DEFAULT_KEY_PREFIX,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> list[ReleaseAsset]:
    version = parse_stable_tag(tag)
    clean_prefix = key_prefix.strip("/")
    clean_cdn = cdn_base.rstrip("/")
    gh_base = f"https://github.com/{github_repo}/releases/download/{tag}"

    mac_signed = f"DSH-Tako-{version}-mac-arm64.dmg"
    mac_unsigned = f"DSH-Tako-{version}-mac-arm64-unsigned.dmg"
    win_exe = f"DSH-Tako-{version}-win-x64.exe"

    if mac_signed in sums:
        mac_name = mac_signed
    elif mac_unsigned in sums:
        mac_name = mac_unsigned
    else:
        raise RuntimeError(f"SHA256SUMS.txt for {tag} is missing {mac_signed} (or {mac_unsigned})")
    if win_exe not in sums:
        raise RuntimeError(f"SHA256SUMS.txt for {tag} is missing {win_exe}")

    selected: list[ReleaseAsset] = []
    for name, platform, role in ((mac_name, "macos-arm64", "mac-arm64"), (win_exe, "windows-x64", "win-x64")):
        expected_sha = sums[name]
        local_path: Path | None = None
        size: int | None = None
        if assets_dir is not None:
            local_path = assets_dir / name
            if not local_path.is_file():
                raise RuntimeError(f"Expected release asset missing: {local_path}")
            actual_sha, size = compute_sha256_and_size(local_path)
            if actual_sha != expected_sha:
                raise RuntimeError(
                    f"Local SHA-256 mismatch for {name}: expected {expected_sha}, got {actual_sha}"
                )
        key = f"{clean_prefix}/{platform}/{version}/{name}" if clean_prefix else f"{platform}/{version}/{name}"
        selected.append(
            ReleaseAsset(
                name=name,
                platform=platform,
                role=role,
                version=version,
                local_path=local_path,
                sha256=expected_sha,
                size=size,
                object_key=key,
                cdn_url=f"{clean_cdn}/{key}",
                github_url=f"{gh_base}/{name}",
            )
        )
    return selected


def build_latest_manifest(
    *,
    tag: str,
    assets: list[ReleaseAsset],
    cdn_base: str = DEFAULT_CDN_BASE,
    key_prefix: str = DEFAULT_KEY_PREFIX,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> dict:
    version = parse_stable_tag(tag)
    clean_prefix = key_prefix.strip("/")
    clean_cdn = cdn_base.rstrip("/")
    cdn_prefix_url = f"{clean_cdn}/{clean_prefix}" if clean_prefix else clean_cdn
    return {
        "tag": tag,
        "version": version,
        "githubReleaseUrl": f"https://github.com/{github_repo}/releases/tag/{tag}",
        "sources": {
            "cdn": {"label": "cn", "baseUrl": cdn_prefix_url},
            "github": {
                "label": "global",
                "baseUrl": f"https://github.com/{github_repo}/releases/download/{tag}",
            },
        },
        "assets": [
            {
                "name": asset.name,
                "platform": asset.platform,
                "role": asset.role,
                "url": asset.cdn_url,
                "githubUrl": asset.github_url,
                "sha256": asset.sha256,
                "size": asset.size,
            }
            for asset in assets
        ],
        "generatedBy": "dsh-cdn-sync.py",
    }


def check_remote_latest_downgrade(
    remote_raw: bytes | None,
    version: str,
    *,
    force_older: bool = False,
) -> None:
    if remote_raw is None:
        return
    try:
        data = json.loads(remote_raw.decode("utf-8"))
        remote_version = data["version"]
        if not isinstance(remote_version, str):
            raise ValueError("version is not a string")
    except Exception:
        refused = "remote latest.json is malformed"
    else:
        remote_key = parse_version_tuple(remote_version)
        local_key = parse_version_tuple(version)
        if remote_key is None or local_key is None:
            refused = f"cannot order {version!r} against remote latest.json version {remote_version!r}"
        elif remote_key > local_key:
            refused = f"remote latest.json is already at {remote_version} > {version}"
        else:
            return
    if not force_older:
        raise RuntimeError(f"{refused}; re-run with --force-older to overwrite")
    print(f"[warn] {refused}; overwriting because --force-older was set", file=sys.stderr)


def select_keys_to_prune(
    objects: list[dict],
    current_version: str,
    keep_versions: int = DEFAULT_KEEP_VERSIONS,
) -> list[str]:
    keep = max(1, keep_versions)
    by_version: dict[str, tuple[str, list[str]]] = {}
    for obj in objects:
        key = str(obj.get("Key") or "")
        if not key or key.endswith("/"):
            continue
        parts = key.split("/")
        if len(parts) < 2:
            continue
        ver = parts[-2]
        if parse_version_tuple(ver) is None:
            continue
        last_mod = str(obj.get("LastModified") or "")
        prev_mod, keys = by_version.get(ver, ("", []))
        keys.append(key)
        by_version[ver] = (max(prev_mod, last_mod), keys)

    if len(by_version) <= keep:
        return []

    retained: set[str] = {current_version} if current_version in by_version else set()
    others = sorted(
        ((ver, meta[0]) for ver, meta in by_version.items() if ver not in retained),
        key=lambda item: (parse_version_tuple(item[0]) or (0, 0, 0), item[1], item[0]),
        reverse=True,
    )
    for ver, _ in others:
        if len(retained) >= keep:
            break
        retained.add(ver)

    to_delete: list[str] = []
    for ver, (_, keys) in by_version.items():
        if ver not in retained:
            to_delete.extend(sorted(keys))
    return sorted(to_delete)


def upload_installers(
    *,
    tag: str,
    assets: list[ReleaseAsset],
    targets: list[tuple[str, S3Client]],
    upload_binaries_to_doge: bool = False,
) -> set[str]:
    binary_targets = [
        (name, s3) for name, s3 in targets if name != "dogecloud" or upload_binaries_to_doge
    ]
    if not binary_targets:
        raise RuntimeError("No binary upload target available (configure R2 or pass --upload-binaries-to-doge)")
    synced: set[str] = set()
    for name, s3 in binary_targets:
        print(f"=== [{name}] uploading {len(assets)} installer(s) for {tag} to s3://{s3.bucket}")
        for asset in assets:
            assert asset.local_path is not None and asset.size is not None
            head = s3.head_object(asset.object_key)
            meta = {k.lower(): str(v).lower() for k, v in ((head or {}).get("Metadata") or {}).items()}
            meta_sha = meta.get("sha256")
            if head is not None and head.get("ContentLength") == asset.size and (not meta_sha or meta_sha == asset.sha256):
                print(f"  [{name}] [skip] {asset.object_key} ({asset.size} B)")
            else:
                print(f"  [{name}] [put]  {asset.object_key} ({asset.size} B)")
                s3.upload_file(
                    asset.local_path,
                    asset.object_key,
                    cache_control=BINARY_CACHE_CONTROL,
                    content_type="application/octet-stream",
                    metadata={"sha256": asset.sha256},
                )
        synced.add(name)
    return synced


def upload_manifest(
    *, manifest: dict, manifest_key: str, targets: list[tuple[str, S3Client]]
) -> set[str]:
    manifest_raw = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    synced: set[str] = set()
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix="dsh-latest-", suffix=".json", delete=False
    ) as tmp:
        tmp.write(manifest_raw)
        manifest_path = Path(tmp.name)
    try:
        for name, s3 in targets:
            cache_ctrl = DOGE_MANIFEST_CACHE_CONTROL if name == "dogecloud" else R2_MANIFEST_CACHE_CONTROL
            print(f"  [{name}] [put]  {manifest_key}")
            s3.upload_file(
                manifest_path, manifest_key, cache_control=cache_ctrl, content_type=MANIFEST_CONTENT_TYPE
            )
            synced.add(name)
    finally:
        try:
            manifest_path.unlink()
        except OSError:
            pass
    return synced


def prune_old_versions(
    *,
    targets: list[tuple[str, S3Client]],
    assets: list[ReleaseAsset],
    key_prefix: str = DEFAULT_KEY_PREFIX,
    keep_versions: int = DEFAULT_KEEP_VERSIONS,
) -> list[tuple[str, str]]:
    clean_prefix = key_prefix.strip("/")
    deleted: list[tuple[str, str]] = []
    for name, s3 in targets:
        for asset in assets:
            list_prefix = f"{clean_prefix}/{asset.platform}/" if clean_prefix else f"{asset.platform}/"
            for stale in select_keys_to_prune(s3.list_objects(list_prefix), asset.version, keep_versions):
                print(f"[prune] [{name}] deleting stale s3://{s3.bucket}/{stale}")
                s3.delete_object(stale)
                deleted.append((name, stale))
    return deleted


def publish_release(
    *,
    tag: str,
    assets: list[ReleaseAsset],
    manifest: dict,
    manifest_key: str,
    manifest_url: str,
    targets: list[tuple[str, S3Client]],
    key_prefix: str = DEFAULT_KEY_PREFIX,
    keep_versions: int = DEFAULT_KEEP_VERSIONS,
    force_older: bool = False,
    upload_binaries_to_doge: bool = False,
    verify: bool = False,
    verify_retries: int = DEFAULT_VERIFY_RETRIES,
    verify_delay: float = DEFAULT_VERIFY_DELAY,
    skip_cdn_refresh: bool = False,
    strict_cdn_refresh: bool = False,
    strict_edge_verify: bool = False,
    skip_prune: bool = False,
    doge_ak: str = "",
    doge_sk: str = "",
    opener=urllib.request.urlopen,
) -> None:
    version = parse_stable_tag(tag)
    for _, s3 in targets:
        check_remote_latest_downgrade(s3.get_object_bytes(manifest_key), version, force_older=force_older)

    upload_installers(
        tag=tag, assets=assets, targets=targets, upload_binaries_to_doge=upload_binaries_to_doge
    )
    if verify:
        verify_installers_on_cdn(assets, retries=verify_retries, delay=verify_delay, opener=opener)

    manifest_synced = upload_manifest(manifest=manifest, manifest_key=manifest_key, targets=targets)
    if "dogecloud" in manifest_synced and not skip_cdn_refresh and doge_ak and doge_sk:
        ok, detail = refresh_dogecloud_cdn_urls(doge_ak, doge_sk, [manifest_url], opener=opener)
        if ok:
            print(f"[cdn-refresh] DogeCloud refresh submitted ({detail})")
        else:
            print(f"[warn] {detail}", file=sys.stderr)
            if strict_cdn_refresh:
                raise RuntimeError(detail)

    if verify:
        verify_manifest_on_cdn(
            manifest_url,
            manifest,
            retries=verify_retries,
            delay=verify_delay,
            strict_edge=strict_edge_verify,
            opener=opener,
        )

    if not skip_prune:
        prune_old_versions(targets=targets, assets=assets, key_prefix=key_prefix, keep_versions=keep_versions)


def load_sums_for_cli(args: argparse.Namespace) -> tuple[dict[str, str], Path | None]:
    if args.assets_dir:
        assets_dir = Path(args.assets_dir)
        sums_path = assets_dir / "SHA256SUMS.txt"
        if not sums_path.is_file():
            raise RuntimeError(f"SHA256SUMS.txt not found in {assets_dir}")
        return parse_sha256sums(sums_path.read_text(encoding="utf-8")), assets_dir
    url = f"https://github.com/{args.github_repo}/releases/download/{args.tag}/SHA256SUMS.txt"
    with urllib.request.urlopen(url, timeout=30) as resp:
        return parse_sha256sums(resp.read().decode("utf-8")), None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True, help="Release tag, e.g. v0.1.64")
    parser.add_argument("--assets-dir", default="", help="Directory holding downloaded GitHub Release assets")
    parser.add_argument("--cdn-base", default=DEFAULT_CDN_BASE, help="Public China CDN base URL")
    parser.add_argument("--key-prefix", default=DEFAULT_KEY_PREFIX, help="Object key prefix inside buckets")
    parser.add_argument("--github-repo", default=DEFAULT_GITHUB_REPO, help="GitHub repository owner/name")
    parser.add_argument("--keep-versions", type=int, default=DEFAULT_KEEP_VERSIONS)
    parser.add_argument("--force-older", action="store_true", help="Allow latest.json to move back to an older tag")
    parser.add_argument("--require", action="append", choices=["r2", "doge"], default=[])
    parser.add_argument(
        "--upload-binaries-to-doge",
        action="store_true",
        help="Also upload large installers directly to DogeCloud OSS (recommended only on HK/China runners)",
    )
    parser.add_argument("--verify", action="store_true", help="Verify HEAD 200, Range 206, and SHA-256 on dl.lven.asia")
    parser.add_argument("--verify-only", action="store_true", help="Only verify dl.lven.asia without uploading")
    parser.add_argument("--skip-manifest-verify", action="store_true", help="Skip latest.json check during --verify-only")
    parser.add_argument("--verify-retries", type=int, default=DEFAULT_VERIFY_RETRIES)
    parser.add_argument("--verify-delay", type=float, default=DEFAULT_VERIFY_DELAY)
    parser.add_argument("--skip-cdn-refresh", action="store_true")
    parser.add_argument("--strict-cdn-refresh", action="store_true")
    parser.add_argument("--strict-edge-verify", action="store_true")
    parser.add_argument("--skip-prune", action="store_true")
    args = parser.parse_args(argv)

    sums, assets_dir = load_sums_for_cli(args)
    if not args.verify_only and assets_dir is None:
        raise RuntimeError("--assets-dir is required unless --verify-only is specified")

    assets = select_release_assets(
        tag=args.tag,
        sums=sums,
        assets_dir=None if args.verify_only else assets_dir,
        cdn_base=args.cdn_base,
        key_prefix=args.key_prefix,
        github_repo=args.github_repo,
    )
    clean_prefix = args.key_prefix.strip("/")
    manifest_key = f"{clean_prefix}/latest.json" if clean_prefix else "latest.json"
    manifest_url = f"{args.cdn_base.rstrip('/')}/{manifest_key}"
    manifest = build_latest_manifest(
        tag=args.tag,
        assets=assets,
        cdn_base=args.cdn_base,
        key_prefix=args.key_prefix,
        github_repo=args.github_repo,
    )

    if args.verify_only:
        verify_installers_on_cdn(assets, retries=args.verify_retries, delay=args.verify_delay)
        if not args.skip_manifest_verify:
            verify_manifest_on_cdn(
                manifest_url,
                manifest,
                retries=args.verify_retries,
                delay=args.verify_delay,
                strict_edge=args.strict_edge_verify,
            )
        return 0

    targets = build_targets(set(args.require))
    if not targets:
        raise RuntimeError("No CDN targets configured (set R2_* and/or DOGE_* secrets)")

    try:
        publish_release(
            tag=args.tag,
            assets=assets,
            manifest=manifest,
            manifest_key=manifest_key,
            manifest_url=manifest_url,
            targets=targets,
            key_prefix=args.key_prefix,
            keep_versions=args.keep_versions,
            force_older=args.force_older,
            upload_binaries_to_doge=args.upload_binaries_to_doge,
            verify=args.verify,
            verify_retries=args.verify_retries,
            verify_delay=args.verify_delay,
            skip_cdn_refresh=args.skip_cdn_refresh,
            strict_cdn_refresh=args.strict_cdn_refresh,
            strict_edge_verify=args.strict_edge_verify,
            skip_prune=args.skip_prune,
            doge_ak=os.environ.get("DOGE_ACCESS_KEY", "").strip(),
            doge_sk=os.environ.get("DOGE_SECRET_KEY", "").strip(),
        )
    finally:
        for _, s3 in targets:
            s3.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
