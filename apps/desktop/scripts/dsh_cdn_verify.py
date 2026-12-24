#!/usr/bin/env python3
"""Live HTTP verification helpers (HEAD 200, Range 206, SHA-256, manifest) for dl.lven.asia."""

from __future__ import annotations

import hashlib
import json
import sys
import time
import urllib.error
import urllib.request

DEFAULT_VERIFY_RETRIES = 6
DEFAULT_VERIFY_DELAY = 20.0
HEAD_TIMEOUT_SECONDS = 60
RANGE_TIMEOUT_SECONDS = 60
RANGE_PROBE_MAX_BYTES = 65536


def verify_single_asset_once(asset, *, opener=urllib.request.urlopen) -> tuple[int, int, str]:
    headers = {"User-Agent": "dsh-tako-cdn-verify/1.0"}
    with opener(urllib.request.Request(asset.cdn_url, method="HEAD", headers=headers), timeout=HEAD_TIMEOUT_SECONDS) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HEAD {asset.cdn_url} returned {resp.status}, expected 200")
        raw_len = resp.headers.get("Content-Length")
        if raw_len is None or not str(raw_len).isdigit():
            raise RuntimeError(f"HEAD {asset.cdn_url} missing numeric Content-Length")
        content_len = int(raw_len)
        if asset.size is not None and content_len != asset.size:
            raise RuntimeError(f"HEAD {asset.cdn_url} Content-Length {content_len} != expected {asset.size}")

    probe_end = min(RANGE_PROBE_MAX_BYTES - 1, max(0, content_len - 1))
    range_req = urllib.request.Request(
        asset.cdn_url, method="GET", headers={**headers, "Range": f"bytes=0-{probe_end}"}
    )
    with opener(range_req, timeout=RANGE_TIMEOUT_SECONDS) as resp:
        if resp.status != 206:
            raise RuntimeError(f"Range GET {asset.cdn_url} returned {resp.status}, expected 206")
        content_range = str(resp.headers.get("Content-Range") or "")
        expected_range = f"bytes 0-{probe_end}/{content_len}"
        if content_range != expected_range:
            raise RuntimeError(f"Range GET {asset.cdn_url} Content-Range {content_range!r} != {expected_range!r}")
        chunk = resp.read()
        if len(chunk) != probe_end + 1:
            raise RuntimeError(f"Range GET {asset.cdn_url} body length {len(chunk)} != {probe_end + 1}")

    digest = hashlib.sha256()
    downloaded = 0
    with opener(urllib.request.Request(asset.cdn_url, method="GET", headers=headers), timeout=600) as resp:
        if resp.status != 200:
            raise RuntimeError(f"GET {asset.cdn_url} returned {resp.status}, expected 200")
        while True:
            buf = resp.read(1024 * 1024)
            if not buf:
                break
            downloaded += len(buf)
            digest.update(buf)
    actual_sha = digest.hexdigest()
    if downloaded != content_len:
        raise RuntimeError(f"GET {asset.cdn_url} downloaded {downloaded} B != Content-Length {content_len} B")
    if actual_sha != asset.sha256:
        raise RuntimeError(f"SHA-256 mismatch for {asset.cdn_url}: expected {asset.sha256}, got {actual_sha}")
    return content_len, probe_end + 1, actual_sha


def verify_installers_on_cdn(
    assets: list,
    *,
    retries: int = DEFAULT_VERIFY_RETRIES,
    delay: float = DEFAULT_VERIFY_DELAY,
    opener=urllib.request.urlopen,
) -> None:
    total = max(1, retries)
    for asset in assets:
        last_err: Exception | None = None
        for attempt in range(1, total + 1):
            try:
                size, range_bytes, sha = verify_single_asset_once(asset, opener=opener)
                print(
                    f"[verify] OK {asset.cdn_url} (HEAD 200, size={size} B, "
                    f"Range 206={range_bytes} B, sha256={sha})"
                )
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                if attempt < total:
                    print(
                        f"[verify] {asset.cdn_url} attempt {attempt}/{total} failed: {exc}; "
                        f"retry in {delay:.0f}s",
                        file=sys.stderr,
                    )
                    time.sleep(delay)
        if last_err is not None:
            raise RuntimeError(f"CDN verification failed for {asset.cdn_url}: {last_err}") from last_err


def verify_manifest_once(
    manifest_url: str,
    expected_manifest: dict,
    *,
    attempt: int,
    opener=urllib.request.urlopen,
) -> tuple[bool, bool, str]:
    sep = "&" if "?" in manifest_url else "?"
    origin_url = f"{manifest_url}{sep}cb={expected_manifest['version']}-{int(time.time())}-{attempt}"

    def _matches(url: str) -> tuple[bool, str]:
        req = urllib.request.Request(
            url, method="GET", headers={"User-Agent": "dsh-tako-cdn-verify/1.0", "Cache-Control": "no-cache"}
        )
        try:
            with opener(req, timeout=30) as resp:
                if resp.status != 200:
                    return False, f"HTTP {resp.status}"
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return False, f"HTTP {exc.code}"
            finally:
                exc.close()
        except Exception as exc:
            return False, str(exc)
        if not isinstance(data, dict):
            return False, "non-object JSON"
        if data.get("tag") != expected_manifest["tag"] or data.get("version") != expected_manifest["version"]:
            return False, f"tag/version mismatch ({data.get('tag')!r})"
        actual_assets = {a.get("name"): a for a in (data.get("assets") or []) if isinstance(a, dict)}
        expected_assets = {a["name"]: a for a in expected_manifest["assets"]}
        if set(actual_assets) != set(expected_assets):
            return False, "asset list mismatch"
        for name, exp in expected_assets.items():
            act = actual_assets[name]
            for field in ("platform", "role", "url", "githubUrl", "sha256"):
                if act.get(field) != exp.get(field):
                    return False, f"{name}.{field} mismatch"
            if exp.get("size") is not None and act.get("size") != exp.get("size"):
                return False, f"{name}.size mismatch"
        return True, "ok"

    origin_ok, origin_msg = _matches(origin_url)
    edge_ok, edge_msg = _matches(manifest_url)
    return origin_ok, edge_ok, f"origin={origin_msg}, edge={edge_msg}"


def verify_manifest_on_cdn(
    manifest_url: str,
    expected_manifest: dict,
    *,
    retries: int = DEFAULT_VERIFY_RETRIES,
    delay: float = DEFAULT_VERIFY_DELAY,
    strict_edge: bool = False,
    opener=urllib.request.urlopen,
) -> None:
    total = max(1, retries)
    origin_ok, edge_ok, last_detail = False, False, ""
    for attempt in range(1, total + 1):
        origin_ok, edge_ok, last_detail = verify_manifest_once(
            manifest_url, expected_manifest, attempt=attempt, opener=opener
        )
        if origin_ok and edge_ok:
            print(f"[verify] OK {manifest_url} ({last_detail})")
            return
        if attempt < total:
            print(
                f"[verify] {manifest_url} attempt {attempt}/{total} ({last_detail}); retry in {delay:.0f}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    if not origin_ok:
        raise RuntimeError(f"Manifest origin verification failed for {manifest_url}: {last_detail}")
    warn = f"Manifest origin verified but bare edge URL {manifest_url} still stale ({last_detail})"
    print(f"[warn] {warn}", file=sys.stderr)
    if strict_edge:
        raise RuntimeError(warn)
