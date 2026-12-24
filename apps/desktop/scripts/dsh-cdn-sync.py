#!/usr/bin/env python3
"""Publish DSH Tako GitHub Release installers to dl.lven.asia (R2 + DogeCloud OSS).

Uploads the macOS arm64 DMG and Windows x64 EXE from a verified GitHub Release
asset directory to both Cloudflare R2 and DogeCloud OSS using the shared layout:
  apps/dsh-tako/macos-arm64/<version>/DSH-Tako-<version>-mac-arm64[-unsigned].dmg
  apps/dsh-tako/windows-x64/<version>/DSH-Tako-<version>-win-x64.exe
  apps/dsh-tako/latest.json

Verifies local SHA-256 against SHA256SUMS.txt before upload, refuses to downgrade
apps/dsh-tako/latest.json unless --force-older is passed, triggers a DogeCloud CDN
URL refresh, verifies HEAD 200, Range 206, and full-body SHA-256 on dl.lven.asia,
and prunes older version directories after verification succeeds.

Zero third-party Python dependencies (stdlib + aws CLI on GitHub-hosted runners).
"""

from __future__ import annotations

import argparse
import atexit
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CDN_BASE = "https://dl.lven.asia"
DEFAULT_KEY_PREFIX = "apps/dsh-tako"
DEFAULT_GITHUB_REPO = "tako-dev/dsh-tako-desktop"
DEFAULT_KEEP_VERSIONS = 2

DOGECLOUD_API_BASE = "https://api.dogecloud.com"
DOGE_TMP_TOKEN_PATH = "/auth/tmp_token.json"
DOGE_REFRESH_ADD_PATH = "/cdn/refresh/add.json"

BINARY_CACHE_CONTROL = "public, max-age=31536000, immutable"
R2_MANIFEST_CACHE_CONTROL = "public, max-age=300"
DOGE_MANIFEST_CACHE_CONTROL = "public, max-age=120"
MANIFEST_CONTENT_TYPE = "application/json; charset=utf-8"

API_TIMEOUT_SECONDS = 60
UPLOAD_TIMEOUT_SECONDS = 300
UPLOAD_TIMEOUT_FLOOR_BPS = 256 * 1024
AWS_MAX_ATTEMPTS = 3
RANGE_PROBE_MAX_BYTES = 65536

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
        raise RuntimeError(
            f"SHA256SUMS.txt for {tag} is missing {mac_signed} (or {mac_unsigned})"
        )
    if win_exe not in sums:
        raise RuntimeError(f"SHA256SUMS.txt for {tag} is missing {win_exe}")

    specs = [
        (mac_name, "macos-arm64", "mac-arm64"),
        (win_exe, "windows-x64", "win-x64"),
    ]
    selected: list[ReleaseAsset] = []
    for name, platform, role in specs:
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

    retained: set[str] = set()
    if current_version in by_version:
        retained.add(current_version)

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


def infer_s3_region(endpoint_url: str, explicit_region: str | None = None) -> str:
    if explicit_region and explicit_region.strip():
        return explicit_region.strip()
    match = re.search(r"cos\.([a-z0-9-]+)\.myqcloud\.com", endpoint_url, re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"oss-([a-z0-9-]+)\.aliyuncs\.com", endpoint_url, re.IGNORECASE)
    if match:
        return f"oss-{match.group(1)}"
    return "auto"


def dogecloud_api_request(
    access_key: str,
    secret_key: str,
    api_path: str,
    data: dict | None = None,
    *,
    json_mode: bool = True,
    timeout: float = 20.0,
    opener=urllib.request.urlopen,
) -> dict:
    if data is None:
        method = "GET"
        body = ""
        headers: dict[str, str] = {}
    else:
        method = "POST"
        if json_mode:
            body = json.dumps(data, separators=(",", ":"))
            content_type = "application/json"
        else:
            body = urllib.parse.urlencode(data)
            content_type = "application/x-www-form-urlencoded"
        headers = {"Content-Type": content_type}
    sign_str = f"{api_path}\n{body}"
    sig = hmac.new(secret_key.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha1).hexdigest()
    headers["Authorization"] = f"TOKEN {access_key}:{sig}"
    req = urllib.request.Request(
        f"{DOGECLOUD_API_BASE}{api_path}",
        data=body.encode("utf-8") if method == "POST" else None,
        headers=headers,
        method=method,
    )
    with opener(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_dogecloud_s3_credentials(
    access_key: str,
    secret_key: str,
    bucket_name: str,
    *,
    opener=urllib.request.urlopen,
) -> tuple[str, str, str, dict[str, str]]:
    payload = dogecloud_api_request(
        access_key,
        secret_key,
        DOGE_TMP_TOKEN_PATH,
        {"channel": "OSS_FULL", "scopes": [f"{bucket_name}:*"]},
        json_mode=True,
        opener=opener,
    )
    if payload.get("code") != 200:
        raise RuntimeError(f"DogeCloud tmp_token failed: {payload.get('msg') or payload}")
    data = payload.get("data") or {}
    creds = data.get("Credentials") or {}
    buckets = data.get("Buckets") or []
    if not creds.get("accessKeyId") or not creds.get("secretAccessKey") or not buckets:
        raise RuntimeError("DogeCloud tmp_token response missing Credentials or Buckets")
    target = next((b for b in buckets if b.get("name") == bucket_name), buckets[0])
    s3_bucket = str(target.get("s3Bucket") or "").strip()
    s3_endpoint = str(target.get("s3Endpoint") or "").strip()
    if not s3_bucket or not s3_endpoint:
        raise RuntimeError(f"DogeCloud bucket metadata incomplete: {target}")
    region = infer_s3_region(s3_endpoint)
    env_overrides = {
        "AWS_ACCESS_KEY_ID": str(creds["accessKeyId"]),
        "AWS_SECRET_ACCESS_KEY": str(creds["secretAccessKey"]),
        "AWS_SESSION_TOKEN": str(creds.get("sessionToken") or ""),
        "AWS_DEFAULT_REGION": region,
        "AWS_REQUEST_CHECKSUM_CALCULATION": "when_required",
        "AWS_RESPONSE_CHECKSUM_VALIDATION": "when_required",
    }
    return s3_bucket, s3_endpoint, region, env_overrides


def refresh_dogecloud_cdn_urls(
    access_key: str,
    secret_key: str,
    urls: list[str],
    *,
    opener=urllib.request.urlopen,
) -> tuple[bool, str]:
    clean_urls = [u.strip() for u in urls if u and u.strip()]
    if not clean_urls:
        return True, "no urls"
    try:
        payload = dogecloud_api_request(
            access_key,
            secret_key,
            DOGE_REFRESH_ADD_PATH,
            {"rtype": "url", "urls": json.dumps(clean_urls, separators=(",", ":"))},
            json_mode=False,
            opener=opener,
        )
    except Exception as exc:
        return False, f"DogeCloud CDN refresh request failed: {exc}"
    if isinstance(payload, dict) and payload.get("code") == 200:
        data = payload.get("data") or {}
        task_id = data.get("task_id") or "unknown"
        return True, f"task_id={task_id}, count={data.get('count', len(clean_urls))}"
    return False, f"DogeCloud CDN refresh failed: {payload}"


class S3Client:
    def __init__(
        self,
        bucket: str,
        endpoint_url: str,
        region: str = "auto",
        env_overrides: dict[str, str] | None = None,
        multipart_threshold_mb: int = 5,
        max_concurrency: int = 2,
    ) -> None:
        self.bucket = bucket
        self.endpoint_url = endpoint_url
        self.region = region
        self.env = os.environ.copy()
        self.env.setdefault("AWS_REQUEST_CHECKSUM_CALCULATION", "when_required")
        self.env.setdefault("AWS_RESPONSE_CHECKSUM_VALIDATION", "when_required")
        if env_overrides:
            self.env.update({k: v for k, v in env_overrides.items() if v is not None})
        self._cfg_path: str | None = None
        lower_ep = endpoint_url.lower()
        if "myqcloud.com" in lower_ep or "aliyuncs.com" in lower_ep:
            cfg_file = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="dsh-aws-cfg-", suffix=".ini", delete=False
            )
            cfg_file.write(
                f"[default]\nregion = {region}\nretry_mode = standard\nmax_attempts = 6\n"
                "s3 =\n"
                "    addressing_style = virtual\n"
                "    multipart_chunksize = 5MB\n"
                f"    multipart_threshold = {multipart_threshold_mb}MB\n"
                f"    max_concurrent_requests = {max_concurrency}\n"
            )
            cfg_file.close()
            self._cfg_path = cfg_file.name
            self.env["AWS_CONFIG_FILE"] = cfg_file.name
            atexit.register(self.close)

    def close(self) -> None:
        if self._cfg_path:
            try:
                os.unlink(self._cfg_path)
            except OSError:
                pass
            self._cfg_path = None

    def _base_cmd(self) -> list[str]:
        return ["aws", "--endpoint-url", self.endpoint_url, "--region", self.region]

    def _run_with_timeout(
        self,
        cmd: list[str],
        *,
        key: str,
        timeout: float,
        capture: bool,
        check: bool,
        attempts: int = AWS_MAX_ATTEMPTS,
    ) -> subprocess.CompletedProcess:
        last_timeout: subprocess.TimeoutExpired | None = None
        start = time.monotonic()
        for attempt in range(1, max(1, attempts) + 1):
            try:
                if capture:
                    return subprocess.run(
                        cmd, capture_output=True, text=True, check=check, env=self.env, timeout=timeout
                    )
                return subprocess.run(cmd, check=check, env=self.env, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                last_timeout = exc
                if attempt < max(1, attempts):
                    print(
                        f"[retry] aws operation timed out after {timeout:.0f}s for {key} "
                        f"(attempt {attempt}/{attempts}); retrying...",
                        file=sys.stderr,
                    )
        elapsed = time.monotonic() - start
        assert last_timeout is not None
        raise RuntimeError(
            f"aws operation for {key} timed out after {elapsed:.0f}s"
        ) from last_timeout

    def head_object(self, key: str) -> dict | None:
        cmd = self._base_cmd() + ["s3api", "head-object", "--bucket", self.bucket, "--key", key]
        res = self._run_with_timeout(cmd, key=key, timeout=API_TIMEOUT_SECONDS, capture=True, check=False)
        if res.returncode != 0:
            return None
        try:
            return json.loads(res.stdout)
        except json.JSONDecodeError:
            return {}

    def get_object_bytes(self, key: str) -> bytes | None:
        with tempfile.NamedTemporaryFile(prefix="dsh-s3-get-", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            cmd = self._base_cmd() + ["s3", "cp", f"s3://{self.bucket}/{key}", tmp_path]
            res = self._run_with_timeout(
                cmd, key=key, timeout=API_TIMEOUT_SECONDS, capture=True, check=False
            )
            if res.returncode != 0:
                stderr = res.stderr or ""
                if any(token in stderr for token in ("404", "Not Found", "NoSuchKey")):
                    return None
                raise RuntimeError(f"failed to read s3://{self.bucket}/{key}: {stderr.strip()}")
            return Path(tmp_path).read_bytes()
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def upload_file(
        self,
        local_path: Path,
        key: str,
        *,
        cache_control: str,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        cmd = self._base_cmd() + [
            "s3", "cp", str(local_path), f"s3://{self.bucket}/{key}",
            "--cache-control", cache_control,
        ]
        if content_type:
            cmd.extend(["--content-type", content_type])
        if metadata:
            cmd.extend(["--metadata", ",".join(f"{k}={v}" for k, v in metadata.items())])
        size = local_path.stat().st_size if local_path.exists() else 0
        timeout = max(UPLOAD_TIMEOUT_SECONDS, int(size // UPLOAD_TIMEOUT_FLOOR_BPS))
        last_err: Exception | None = None
        for attempt in range(1, AWS_MAX_ATTEMPTS + 1):
            try:
                subprocess.run(cmd, check=True, env=self.env, timeout=timeout)
                return
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                last_err = exc
                if attempt < AWS_MAX_ATTEMPTS:
                    print(
                        f"[retry] upload attempt {attempt}/{AWS_MAX_ATTEMPTS} failed for {key}; retrying...",
                        file=sys.stderr,
                    )
        assert last_err is not None
        raise RuntimeError(f"upload failed for {key} after {AWS_MAX_ATTEMPTS} attempts: {last_err}") from last_err

    def list_objects(self, prefix: str) -> list[dict]:
        cmd = self._base_cmd() + ["s3api", "list-objects-v2", "--bucket", self.bucket, "--prefix", prefix]
        res = self._run_with_timeout(cmd, key=prefix, timeout=API_TIMEOUT_SECONDS, capture=True, check=True)
        if not res.stdout.strip():
            return []
        return list(json.loads(res.stdout).get("Contents") or [])

    def delete_object(self, key: str) -> None:
        cmd = self._base_cmd() + ["s3api", "delete-object", "--bucket", self.bucket, "--key", key]
        self._run_with_timeout(cmd, key=key, timeout=API_TIMEOUT_SECONDS, capture=False, check=True)


def build_targets(required: set[str], *, opener=urllib.request.urlopen) -> list[tuple[str, S3Client]]:
    targets: list[tuple[str, S3Client]] = []
    r2_bucket = os.environ.get("R2_BUCKET", "").strip()
    r2_endpoint = os.environ.get("R2_ENDPOINT_URL", "").strip()
    if r2_bucket and r2_endpoint:
        r2_env: dict[str, str] = {}
        if os.environ.get("R2_ACCESS_KEY_ID"):
            r2_env["AWS_ACCESS_KEY_ID"] = os.environ["R2_ACCESS_KEY_ID"].strip()
        if os.environ.get("R2_SECRET_ACCESS_KEY"):
            r2_env["AWS_SECRET_ACCESS_KEY"] = os.environ["R2_SECRET_ACCESS_KEY"].strip()
        region = infer_s3_region(r2_endpoint, os.environ.get("AWS_DEFAULT_REGION"))
        targets.append(("r2", S3Client(bucket=r2_bucket, endpoint_url=r2_endpoint, region=region, env_overrides=r2_env)))
    elif "r2" in required:
        raise RuntimeError("R2 target required but R2_BUCKET/R2_ENDPOINT_URL are not configured")

    doge_ak = os.environ.get("DOGE_ACCESS_KEY", "").strip()
    doge_sk = os.environ.get("DOGE_SECRET_KEY", "").strip()
    doge_bucket = os.environ.get("DOGE_OSS_BUCKET", "").strip()
    if doge_ak and doge_sk and doge_bucket:
        print(f"[auth] exchanging DogeCloud STS token for OSS space '{doge_bucket}'")
        sb, ep, reg, env = fetch_dogecloud_s3_credentials(doge_ak, doge_sk, doge_bucket, opener=opener)
        print(f"[auth] DogeCloud S3 target: s3://{sb} ({ep}, region={reg})")
        targets.append(("dogecloud", S3Client(bucket=sb, endpoint_url=ep, region=reg, env_overrides=env)))
    elif "doge" in required:
        raise RuntimeError(
            "DogeCloud target required but DOGE_ACCESS_KEY/DOGE_SECRET_KEY/DOGE_OSS_BUCKET are not configured"
        )
    return targets


def _verify_single_asset_once(asset: ReleaseAsset, *, opener=urllib.request.urlopen) -> tuple[int, int, str]:
    headers = {"User-Agent": "dsh-tako-cdn-verify/1.0"}
    head_req = urllib.request.Request(asset.cdn_url, method="HEAD", headers=headers)
    with opener(head_req, timeout=30) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HEAD {asset.cdn_url} returned {resp.status}, expected 200")
        raw_len = resp.headers.get("Content-Length")
        if raw_len is None or not str(raw_len).isdigit():
            raise RuntimeError(f"HEAD {asset.cdn_url} missing numeric Content-Length")
        content_len = int(raw_len)
        if asset.size is not None and content_len != asset.size:
            raise RuntimeError(
                f"HEAD {asset.cdn_url} Content-Length {content_len} != expected {asset.size}"
            )

    probe_end = min(RANGE_PROBE_MAX_BYTES - 1, max(0, content_len - 1))
    range_req = urllib.request.Request(
        asset.cdn_url,
        method="GET",
        headers={**headers, "Range": f"bytes=0-{probe_end}"},
    )
    with opener(range_req, timeout=60) as resp:
        if resp.status != 206:
            raise RuntimeError(f"Range GET {asset.cdn_url} returned {resp.status}, expected 206")
        content_range = str(resp.headers.get("Content-Range") or "")
        expected_range = f"bytes 0-{probe_end}/{content_len}"
        if content_range != expected_range:
            raise RuntimeError(
                f"Range GET {asset.cdn_url} Content-Range {content_range!r} != {expected_range!r}"
            )
        chunk = resp.read()
        if len(chunk) != probe_end + 1:
            raise RuntimeError(
                f"Range GET {asset.cdn_url} body length {len(chunk)} != {probe_end + 1}"
            )

    get_req = urllib.request.Request(asset.cdn_url, method="GET", headers=headers)
    digest = hashlib.sha256()
    downloaded = 0
    with opener(get_req, timeout=600) as resp:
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
        raise RuntimeError(
            f"SHA-256 mismatch for {asset.cdn_url}: expected {asset.sha256}, got {actual_sha}"
        )
    return content_len, probe_end + 1, actual_sha


def _verify_manifest_once(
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
            url,
            method="GET",
            headers={"User-Agent": "dsh-tako-cdn-verify/1.0", "Cache-Control": "no-cache"},
        )
        with opener(req, timeout=30) as resp:
            if resp.status != 200:
                return False, f"HTTP {resp.status}"
            data = json.loads(resp.read().decode("utf-8"))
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


def verify_cdn_release(
    *,
    assets: list[ReleaseAsset],
    manifest_url: str | None,
    expected_manifest: dict | None,
    retries: int = 6,
    delay: float = 15.0,
    strict_edge: bool = False,
    opener=urllib.request.urlopen,
) -> None:
    total = max(1, retries)
    for asset in assets:
        last_err: Exception | None = None
        for attempt in range(1, total + 1):
            try:
                size, range_bytes, sha = _verify_single_asset_once(asset, opener=opener)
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

    if manifest_url and expected_manifest:
        origin_ok = False
        edge_ok = False
        last_detail = ""
        for attempt in range(1, total + 1):
            try:
                origin_ok, edge_ok, last_detail = _verify_manifest_once(
                    manifest_url, expected_manifest, attempt=attempt, opener=opener
                )
            except Exception as exc:
                origin_ok, edge_ok, last_detail = False, False, str(exc)
            if origin_ok and edge_ok:
                print(f"[verify] OK {manifest_url} ({last_detail})")
                return
            if attempt < total:
                print(
                    f"[verify] {manifest_url} attempt {attempt}/{total} ({last_detail}); "
                    f"retry in {delay:.0f}s",
                    file=sys.stderr,
                )
                time.sleep(delay)
        if not origin_ok:
            raise RuntimeError(f"Manifest origin verification failed for {manifest_url}: {last_detail}")
        warn = f"Manifest origin verified but bare edge URL {manifest_url} still stale ({last_detail})"
        print(f"[warn] {warn}", file=sys.stderr)
        if strict_edge:
            raise RuntimeError(warn)


def sync_release(
    *,
    tag: str,
    assets: list[ReleaseAsset],
    manifest: dict,
    manifest_key: str,
    targets: list[tuple[str, S3Client]],
    force_older: bool = False,
) -> set[str]:
    version = parse_stable_tag(tag)
    for name, s3 in targets:
        remote_raw = s3.get_object_bytes(manifest_key)
        check_remote_latest_downgrade(remote_raw, version, force_older=force_older)

    manifest_raw = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    synced: set[str] = set()
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix="dsh-latest-", suffix=".json", delete=False
    ) as tmp:
        tmp.write(manifest_raw)
        manifest_path = Path(tmp.name)

    try:
        for name, s3 in targets:
            print(f"=== [{name}] uploading {len(assets)} installer(s) for {tag} to s3://{s3.bucket}")
            for asset in assets:
                assert asset.local_path is not None and asset.size is not None
                head = s3.head_object(asset.object_key)
                meta = {k.lower(): str(v).lower() for k, v in ((head or {}).get("Metadata") or {}).items()}
                meta_sha = meta.get("sha256")
                if (
                    head is not None
                    and head.get("ContentLength") == asset.size
                    and (not meta_sha or meta_sha == asset.sha256)
                ):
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
            cache_ctrl = DOGE_MANIFEST_CACHE_CONTROL if name == "dogecloud" else R2_MANIFEST_CACHE_CONTROL
            print(f"  [{name}] [put]  {manifest_key}")
            s3.upload_file(
                manifest_path,
                manifest_key,
                cache_control=cache_ctrl,
                content_type=MANIFEST_CONTENT_TYPE,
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
            list_prefix = (
                f"{clean_prefix}/{asset.platform}/" if clean_prefix else f"{asset.platform}/"
            )
            existing = s3.list_objects(list_prefix)
            stale_keys = select_keys_to_prune(existing, asset.version, keep_versions)
            for stale in stale_keys:
                print(f"[prune] [{name}] deleting stale s3://{s3.bucket}/{stale}")
                s3.delete_object(stale)
                deleted.append((name, stale))
    return deleted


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
    parser.add_argument("--verify", action="store_true", help="Verify HEAD 200, Range 206, and SHA-256 on dl.lven.asia")
    parser.add_argument("--verify-only", action="store_true", help="Only verify dl.lven.asia without uploading")
    parser.add_argument("--skip-manifest-verify", action="store_true", help="Skip latest.json check during --verify-only")
    parser.add_argument("--verify-retries", type=int, default=6)
    parser.add_argument("--verify-delay", type=float, default=15.0)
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
        verify_cdn_release(
            assets=assets,
            manifest_url=None if args.skip_manifest_verify else manifest_url,
            expected_manifest=None if args.skip_manifest_verify else manifest,
            retries=args.verify_retries,
            delay=args.verify_delay,
            strict_edge=args.strict_edge_verify,
        )
        return 0

    targets = build_targets(set(args.require))
    if not targets:
        raise RuntimeError("No CDN targets configured (set R2_* and/or DOGE_* secrets)")

    try:
        synced = sync_release(
            tag=args.tag,
            assets=assets,
            manifest=manifest,
            manifest_key=manifest_key,
            targets=targets,
            force_older=args.force_older,
        )
        doge_ak = os.environ.get("DOGE_ACCESS_KEY", "").strip()
        doge_sk = os.environ.get("DOGE_SECRET_KEY", "").strip()
        if "dogecloud" in synced and not args.skip_cdn_refresh and doge_ak and doge_sk:
            refresh_urls = [manifest_url, *(asset.cdn_url for asset in assets)]
            ok, detail = refresh_dogecloud_cdn_urls(doge_ak, doge_sk, refresh_urls)
            if ok:
                print(f"[cdn-refresh] DogeCloud refresh submitted ({detail})")
            else:
                print(f"[warn] {detail}", file=sys.stderr)
                if args.strict_cdn_refresh:
                    raise RuntimeError(detail)

        if args.verify:
            verify_cdn_release(
                assets=assets,
                manifest_url=manifest_url,
                expected_manifest=manifest,
                retries=args.verify_retries,
                delay=args.verify_delay,
                strict_edge=args.strict_edge_verify,
            )

        if not args.skip_prune:
            prune_old_versions(
                targets=targets,
                assets=assets,
                key_prefix=args.key_prefix,
                keep_versions=args.keep_versions,
            )
    finally:
        for _, s3 in targets:
            s3.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
