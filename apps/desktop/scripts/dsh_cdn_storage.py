#!/usr/bin/env python3
"""S3-compatible (Cloudflare R2 / DogeCloud OSS) and DogeCloud CDN API helpers."""

from __future__ import annotations

import atexit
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
import urllib.parse
import urllib.request

DOGECLOUD_API_BASE = "https://api.dogecloud.com"
DOGE_TMP_TOKEN_PATH = "/auth/tmp_token.json"
DOGE_REFRESH_ADD_PATH = "/cdn/refresh/add.json"

API_TIMEOUT_SECONDS = 60
UPLOAD_TIMEOUT_SECONDS = 300
UPLOAD_TIMEOUT_FLOOR_BPS = 256 * 1024
AWS_MAX_ATTEMPTS = 3
S3_NOT_FOUND_TOKENS = ("404", "not found", "nosuchkey", "does not exist")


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
        method, body, headers = "GET", "", {}
    else:
        method = "POST"
        if json_mode:
            body, content_type = json.dumps(data, separators=(",", ":")), "application/json"
        else:
            body, content_type = urllib.parse.urlencode(data), "application/x-www-form-urlencoded"
        headers = {"Content-Type": content_type}
    sig = hmac.new(secret_key.encode("utf-8"), f"{api_path}\n{body}".encode("utf-8"), hashlib.sha1).hexdigest()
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
    creds, buckets = data.get("Credentials") or {}, data.get("Buckets") or []
    if not creds.get("accessKeyId") or not creds.get("secretAccessKey") or not buckets:
        raise RuntimeError("DogeCloud tmp_token response missing Credentials or Buckets")
    target = next((b for b in buckets if b.get("name") == bucket_name), buckets[0])
    s3_bucket = str(target.get("s3Bucket") or "").strip()
    s3_endpoint = str(target.get("s3Endpoint") or "").strip()
    if not s3_bucket or not s3_endpoint:
        raise RuntimeError(f"DogeCloud bucket metadata incomplete: {target}")
    region = infer_s3_region(s3_endpoint)
    return s3_bucket, s3_endpoint, region, {
        "AWS_ACCESS_KEY_ID": str(creds["accessKeyId"]),
        "AWS_SECRET_ACCESS_KEY": str(creds["secretAccessKey"]),
        "AWS_SESSION_TOKEN": str(creds.get("sessionToken") or ""),
        "AWS_DEFAULT_REGION": region,
        "AWS_REQUEST_CHECKSUM_CALCULATION": "when_required",
        "AWS_RESPONSE_CHECKSUM_VALIDATION": "when_required",
    }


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
        return True, f"task_id={data.get('task_id') or 'unknown'}, count={data.get('count', len(clean_urls))}"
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
            for key, val in env_overrides.items():
                if val == "":
                    self.env.pop(key, None)
                elif val is not None:
                    self.env[key] = val
        self._cfg_path: str | None = None
        if "myqcloud.com" in endpoint_url.lower() or "aliyuncs.com" in endpoint_url.lower():
            cfg_file = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="dsh-aws-cfg-", suffix=".ini", delete=False
            )
            cfg_file.write(
                f"[default]\nregion = {region}\nretry_mode = standard\nmax_attempts = 6\n"
                "s3 =\n    addressing_style = virtual\n    multipart_chunksize = 5MB\n"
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
        self, cmd: list[str], *, key: str, timeout: float, capture: bool, check: bool
    ) -> subprocess.CompletedProcess:
        last_timeout: subprocess.TimeoutExpired | None = None
        start = time.monotonic()
        for attempt in range(1, AWS_MAX_ATTEMPTS + 1):
            try:
                if capture:
                    return subprocess.run(cmd, capture_output=True, text=True, check=check, env=self.env, timeout=timeout)
                return subprocess.run(cmd, check=check, env=self.env, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                last_timeout = exc
                if attempt < AWS_MAX_ATTEMPTS:
                    print(f"[retry] aws timeout ({timeout:.0f}s) for {key} ({attempt}/{AWS_MAX_ATTEMPTS})", file=sys.stderr)
        assert last_timeout is not None
        raise RuntimeError(f"aws operation for {key} timed out after {time.monotonic() - start:.0f}s") from last_timeout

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
            res = self._run_with_timeout(cmd, key=key, timeout=API_TIMEOUT_SECONDS, capture=True, check=False)
            if res.returncode != 0:
                stderr = (res.stderr or "").lower()
                if any(token in stderr for token in S3_NOT_FOUND_TOKENS):
                    return None
                raise RuntimeError(f"failed to read s3://{self.bucket}/{key}: {(res.stderr or '').strip()}")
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
            "s3", "cp", str(local_path), f"s3://{self.bucket}/{key}", "--cache-control", cache_control,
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
                    print(f"[retry] upload {attempt}/{AWS_MAX_ATTEMPTS} failed for {key}; retrying...", file=sys.stderr)
        assert last_err is not None
        raise RuntimeError(f"upload failed for {key} after {AWS_MAX_ATTEMPTS} attempts: {last_err}") from last_err

    def list_objects(self, prefix: str) -> list[dict]:
        cmd = self._base_cmd() + ["s3api", "list-objects-v2", "--bucket", self.bucket, "--prefix", prefix]
        res = self._run_with_timeout(cmd, key=prefix, timeout=API_TIMEOUT_SECONDS, capture=True, check=True)
        return list(json.loads(res.stdout).get("Contents") or []) if res.stdout.strip() else []

    def delete_object(self, key: str) -> None:
        cmd = self._base_cmd() + ["s3api", "delete-object", "--bucket", self.bucket, "--key", key]
        self._run_with_timeout(cmd, key=key, timeout=API_TIMEOUT_SECONDS, capture=False, check=True)


def build_targets(required: set[str], *, opener=urllib.request.urlopen) -> list[tuple[str, S3Client]]:
    targets: list[tuple[str, S3Client]] = []
    r2_bucket = os.environ.get("R2_BUCKET", "").strip()
    r2_endpoint = os.environ.get("R2_ENDPOINT_URL", "").strip()
    r2_ak = os.environ.get("R2_ACCESS_KEY_ID", "").strip() or os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
    r2_sk = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip() or os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
    if r2_bucket or r2_endpoint or "r2" in required:
        missing = [
            name for name, val in (
                ("R2_BUCKET", r2_bucket),
                ("R2_ENDPOINT_URL", r2_endpoint),
                ("R2_ACCESS_KEY_ID", r2_ak),
                ("R2_SECRET_ACCESS_KEY", r2_sk),
            ) if not val
        ]
        if missing:
            raise RuntimeError(f"R2 target required/configured but missing: {', '.join(missing)}")
        region = infer_s3_region(r2_endpoint, os.environ.get("AWS_DEFAULT_REGION"))
        targets.append((
            "r2",
            S3Client(
                bucket=r2_bucket,
                endpoint_url=r2_endpoint,
                region=region,
                env_overrides={
                    "AWS_ACCESS_KEY_ID": r2_ak,
                    "AWS_SECRET_ACCESS_KEY": r2_sk,
                    "AWS_SESSION_TOKEN": "",
                },
            ),
        ))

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
