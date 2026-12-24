#!/usr/bin/env python3
"""Unit tests for apps/desktop/scripts/dsh-cdn-sync.py (Python stdlib unittest)."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

SCRIPT_PATH = Path(__file__).resolve().parent / "dsh-cdn-sync.py"
SPEC = importlib.util.spec_from_file_location("dsh_cdn_sync", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
sys.modules["dsh_cdn_sync"] = MOD
SPEC.loader.exec_module(MOD)


class FakeResponse:
    def __init__(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None):
        self.status = status
        self._buf = io.BytesIO(body)
        self.headers = headers or {}

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeS3:
    def __init__(self, bucket: str, objects: dict[str, tuple[bytes, dict[str, str]]] | None = None):
        self.bucket = bucket
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = dict(objects or {})
        self.uploaded: list[tuple[str, str, str | None, dict[str, str] | None]] = []
        self.deleted: list[str] = []

    def head_object(self, key: str) -> dict | None:
        item = self.objects.get(key)
        if item is None:
            return None
        raw, meta = item
        return {"ContentLength": len(raw), "Metadata": dict(meta)}

    def get_object_bytes(self, key: str) -> bytes | None:
        item = self.objects.get(key)
        return None if item is None else item[0]

    def upload_file(
        self,
        local_path: Path,
        key: str,
        *,
        cache_control: str,
        content_type: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        raw = local_path.read_bytes()
        self.objects[key] = (raw, dict(metadata or {}))
        self.uploaded.append((key, cache_control, content_type, metadata))

    def list_objects(self, prefix: str) -> list[dict]:
        return [
            {"Key": key, "LastModified": "2026-12-24T00:00:00Z"}
            for key in sorted(self.objects)
            if key.startswith(prefix)
        ]

    def delete_object(self, key: str) -> None:
        self.objects.pop(key, None)
        self.deleted.append(key)

    def close(self) -> None:
        pass


def make_fixture_dir(root: Path, version: str = "0.1.65", unsigned_mac: bool = False) -> tuple[Path, dict[str, bytes]]:
    mac_name = (
        f"DSH-Tako-{version}-mac-arm64-unsigned.dmg"
        if unsigned_mac
        else f"DSH-Tako-{version}-mac-arm64.dmg"
    )
    win_name = f"DSH-Tako-{version}-win-x64.exe"
    files = {
        mac_name: b"fake-dmg-payload-" + version.encode() * 100,
        win_name: b"fake-exe-payload-" + version.encode() * 120,
        f"DSH-Tako-{version}-mac-arm64.zip": b"fake-zip",
        "stable.yml": f"version: {version}\n".encode(),
    }
    sums_lines = []
    for name, content in sorted(files.items()):
        (root / name).write_bytes(content)
        sums_lines.append(f"{hashlib.sha256(content).hexdigest()}  {name}\n")
    (root / "SHA256SUMS.txt").write_text("".join(sums_lines), encoding="utf-8")
    return root, files


def make_cdn_opener(
    by_url: dict[str, bytes],
    manifest_url: str,
    manifest_bytes: bytes,
    *,
    bare_manifest_http_error: int | None = None,
):
    def opener(req, timeout=30):
        url = req.full_url
        if url.endswith("/cdn/refresh/add.json"):
            return FakeResponse(200, json.dumps({"code": 200, "data": {"task_id": "t-1", "count": 1}}).encode())
        base_url = url.split("?", 1)[0]
        if base_url == manifest_url:
            if "?" not in url and bare_manifest_http_error is not None:
                raise urllib.error.HTTPError(
                    url, bare_manifest_http_error, "Not Found", hdrs={}, fp=io.BytesIO(b"NoSuchKey")
                )
            return FakeResponse(200, manifest_bytes, {"Content-Length": str(len(manifest_bytes))})
        payload = by_url[base_url]
        if req.get_method() == "HEAD":
            return FakeResponse(200, b"", {"Content-Length": str(len(payload))})
        range_hdr = req.get_header("Range")
        if range_hdr:
            start, end = (int(x) for x in range_hdr.removeprefix("bytes=").split("-"))
            return FakeResponse(
                206, payload[start : end + 1], {"Content-Range": f"bytes {start}-{end}/{len(payload)}"}
            )
        return FakeResponse(200, payload, {"Content-Length": str(len(payload))})

    return opener


class TestDshCdnSync(unittest.TestCase):
    def test_parse_sha256sums_rejects_unsafe_and_malformed(self) -> None:
        valid_hex = "a" * 64
        self.assertEqual(
            MOD.parse_sha256sums(f"{valid_hex}  DSH-Tako-0.1.65-mac-arm64.dmg\n"),
            {"DSH-Tako-0.1.65-mac-arm64.dmg": valid_hex},
        )
        for bad in ("", f"{valid_hex}  ../escape.dmg\n", "not-hex  file.dmg\n", f"{valid_hex}  a.dmg\n{valid_hex}  a.dmg\n"):
            with self.assertRaises(ValueError):
                MOD.parse_sha256sums(bad)

    def test_select_release_assets_signed_and_unsigned_and_hash_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = make_fixture_dir(Path(tmp), "0.1.65")
            sums = MOD.parse_sha256sums((root / "SHA256SUMS.txt").read_text(encoding="utf-8"))
            assets = MOD.select_release_assets(tag="v0.1.65", sums=sums, assets_dir=root)
            self.assertEqual(
                [a.object_key for a in assets],
                [
                    "apps/dsh-tako/macos-arm64/0.1.65/DSH-Tako-0.1.65-mac-arm64.dmg",
                    "apps/dsh-tako/windows-x64/0.1.65/DSH-Tako-0.1.65-win-x64.exe",
                ],
            )
            (root / "DSH-Tako-0.1.65-mac-arm64.dmg").write_bytes(b"corrupted")
            with self.assertRaisesRegex(RuntimeError, "Local SHA-256 mismatch"):
                MOD.select_release_assets(tag="v0.1.65", sums=sums, assets_dir=root)

        with tempfile.TemporaryDirectory() as tmp:
            root, _ = make_fixture_dir(Path(tmp), "0.1.65", unsigned_mac=True)
            sums = MOD.parse_sha256sums((root / "SHA256SUMS.txt").read_text(encoding="utf-8"))
            assets = MOD.select_release_assets(tag="v0.1.65", sums=sums, assets_dir=root)
            self.assertEqual(
                assets[0].object_key,
                "apps/dsh-tako/macos-arm64/0.1.65/DSH-Tako-0.1.65-mac-arm64-unsigned.dmg",
            )

    def test_downgrade_guard(self) -> None:
        newer = json.dumps({"version": "0.1.66"}).encode("utf-8")
        with self.assertRaisesRegex(RuntimeError, "--force-older"):
            MOD.check_remote_latest_downgrade(newer, "0.1.65", force_older=False)
        MOD.check_remote_latest_downgrade(newer, "0.1.65", force_older=True)
        MOD.check_remote_latest_downgrade(None, "0.1.65", force_older=False)

    def test_publish_default_uploads_binaries_to_r2_only_and_manifest_prune_to_both(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, files = make_fixture_dir(Path(tmp), "0.1.65")
            sums = MOD.parse_sha256sums((root / "SHA256SUMS.txt").read_text(encoding="utf-8"))
            assets = MOD.select_release_assets(tag="v0.1.65", sums=sums, assets_dir=root)
            manifest = MOD.build_latest_manifest(tag="v0.1.65", assets=assets)
            manifest_url = "https://dl.lven.asia/apps/dsh-tako/latest.json"

            stale_mac_62 = "apps/dsh-tako/macos-arm64/0.1.62/DSH-Tako-0.1.62-mac-arm64.dmg"
            stale_mac_63 = "apps/dsh-tako/macos-arm64/0.1.63/DSH-Tako-0.1.63-mac-arm64.dmg"
            keep_mac_64 = "apps/dsh-tako/macos-arm64/0.1.64/DSH-Tako-0.1.64-mac-arm64.dmg"
            seed = {
                stale_mac_62: (b"62", {}),
                stale_mac_63: (b"63", {}),
                keep_mac_64: (b"64", {}),
            }
            r2 = FakeS3("r2-bucket", objects=seed)
            doge = FakeS3("doge-bucket", objects={**seed, assets[0].object_key: (files[assets[0].name], {})})

            opener = make_cdn_opener(
                {a.cdn_url: files[a.name] for a in assets},
                manifest_url,
                json.dumps(manifest).encode("utf-8"),
            )
            MOD.publish_release(
                tag="v0.1.65",
                assets=assets,
                manifest=manifest,
                manifest_key="apps/dsh-tako/latest.json",
                manifest_url=manifest_url,
                targets=[("r2", r2), ("dogecloud", doge)],
                verify=True,
                verify_retries=1,
                verify_delay=0,
                doge_ak="ak",
                doge_sk="sk",
                opener=opener,
            )

            # Default mode: R2 gets both binaries + latest.json; DogeCloud gets ONLY latest.json.
            self.assertEqual(
                [u[0] for u in r2.uploaded],
                [assets[0].object_key, assets[1].object_key, "apps/dsh-tako/latest.json"],
            )
            self.assertEqual([u[0] for u in doge.uploaded], ["apps/dsh-tako/latest.json"])
            self.assertEqual(r2.uploaded[-1][1], MOD.R2_MANIFEST_CACHE_CONTROL)
            self.assertEqual(doge.uploaded[-1][1], MOD.DOGE_MANIFEST_CACHE_CONTROL)
            # Both R2 and DogeCloud prune stale versions.
            self.assertEqual(r2.deleted, [stale_mac_62, stale_mac_63])
            self.assertEqual(doge.deleted, [stale_mac_62, stale_mac_63])

    def test_upload_binaries_to_doge_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = make_fixture_dir(Path(tmp), "0.1.65")
            sums = MOD.parse_sha256sums((root / "SHA256SUMS.txt").read_text(encoding="utf-8"))
            assets = MOD.select_release_assets(tag="v0.1.65", sums=sums, assets_dir=root)
            r2, doge = FakeS3("r2-bucket"), FakeS3("doge-bucket")
            MOD.upload_installers(
                tag="v0.1.65",
                assets=assets,
                targets=[("r2", r2), ("dogecloud", doge)],
                upload_binaries_to_doge=True,
            )
            self.assertEqual([u[0] for u in r2.uploaded], [assets[0].object_key, assets[1].object_key])
            self.assertEqual([u[0] for u in doge.uploaded], [assets[0].object_key, assets[1].object_key])

    def test_failed_installer_verify_blocks_manifest_flip_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, files = make_fixture_dir(Path(tmp), "0.1.65")
            sums = MOD.parse_sha256sums((root / "SHA256SUMS.txt").read_text(encoding="utf-8"))
            assets = MOD.select_release_assets(tag="v0.1.65", sums=sums, assets_dir=root)
            manifest = MOD.build_latest_manifest(tag="v0.1.65", assets=assets)
            manifest_url = "https://dl.lven.asia/apps/dsh-tako/latest.json"

            stale_key = "apps/dsh-tako/macos-arm64/0.1.60/DSH-Tako-0.1.60-mac-arm64.dmg"
            r2 = FakeS3("r2-bucket", objects={stale_key: (b"60", {})})
            doge = FakeS3("doge-bucket", objects={stale_key: (b"60", {})})

            corrupted_by_url = {
                assets[0].cdn_url: files[assets[0].name],
                assets[1].cdn_url: b"X" + files[assets[1].name][1:],
            }
            opener = make_cdn_opener(corrupted_by_url, manifest_url, json.dumps(manifest).encode("utf-8"))
            with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                MOD.publish_release(
                    tag="v0.1.65",
                    assets=assets,
                    manifest=manifest,
                    manifest_key="apps/dsh-tako/latest.json",
                    manifest_url=manifest_url,
                    targets=[("r2", r2), ("dogecloud", doge)],
                    verify=True,
                    verify_retries=1,
                    verify_delay=0,
                    opener=opener,
                )
            # Binaries were uploaded to R2, but latest.json was NEVER flipped and nothing was pruned.
            self.assertEqual([u[0] for u in r2.uploaded], [assets[0].object_key, assets[1].object_key])
            self.assertEqual(doge.uploaded, [])
            self.assertEqual(r2.deleted, [])
            self.assertEqual(doge.deleted, [])

    def test_verify_manifest_origin_200_and_bare_edge_404_independent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, files = make_fixture_dir(Path(tmp), "0.1.65")
            sums = MOD.parse_sha256sums((root / "SHA256SUMS.txt").read_text(encoding="utf-8"))
            assets = MOD.select_release_assets(tag="v0.1.65", sums=sums, assets_dir=root)
            manifest = MOD.build_latest_manifest(tag="v0.1.65", assets=assets)
            manifest_url = "https://dl.lven.asia/apps/dsh-tako/latest.json"

            opener = make_cdn_opener(
                {a.cdn_url: files[a.name] for a in assets},
                manifest_url,
                json.dumps(manifest).encode("utf-8"),
                bare_manifest_http_error=404,
            )
            # Origin verified (200) while bare edge URL returns negative-cached 404:
            # strict_edge=False succeeds with warning; strict_edge=True raises.
            MOD.verify_manifest_on_cdn(
                manifest_url, manifest, retries=1, delay=0, strict_edge=False, opener=opener
            )
            with self.assertRaisesRegex(RuntimeError, "bare edge URL .* still stale"):
                MOD.verify_manifest_on_cdn(
                    manifest_url, manifest, retries=1, delay=0, strict_edge=True, opener=opener
                )

    def test_verify_installers_rejects_bad_range_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, files = make_fixture_dir(Path(tmp), "0.1.65")
            sums = MOD.parse_sha256sums((root / "SHA256SUMS.txt").read_text(encoding="utf-8"))
            assets = MOD.select_release_assets(tag="v0.1.65", sums=sums, assets_dir=root)
            by_url = {a.cdn_url: files[a.name] for a in assets}

            def bad_range_opener(req, timeout=30):
                if req.get_header("Range"):
                    return FakeResponse(200, by_url[req.full_url])
                return FakeResponse(200, b"", {"Content-Length": str(len(by_url[req.full_url]))})

            with self.assertRaisesRegex(RuntimeError, "expected 206"):
                MOD.verify_installers_on_cdn(assets, retries=1, delay=0, opener=bad_range_opener)

    def test_build_targets_fast_fails_missing_r2_keys_and_clears_session_token(self) -> None:
        with mock.patch.dict("os.environ", {"R2_BUCKET": "b", "R2_ENDPOINT_URL": "https://r2.example"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "R2_ACCESS_KEY_ID"):
                MOD.build_targets({"r2"})
        with mock.patch.dict(
            "os.environ",
            {
                "R2_BUCKET": "b",
                "R2_ENDPOINT_URL": "https://r2.example",
                "R2_ACCESS_KEY_ID": "ak",
                "R2_SECRET_ACCESS_KEY": "sk",
                "AWS_SESSION_TOKEN": "stale-token",
            },
            clear=True,
        ):
            targets = MOD.build_targets({"r2"})
            self.assertEqual(len(targets), 1)
            self.assertNotIn("AWS_SESSION_TOKEN", targets[0][1].env)
            self.assertEqual(targets[0][1].env["AWS_ACCESS_KEY_ID"], "ak")
            self.assertEqual(targets[0][1].env["AWS_SECRET_ACCESS_KEY"], "sk")
        with mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "DogeCloud target required"):
                MOD.build_targets({"doge"})

    def test_get_object_bytes_matches_does_not_exist_as_none(self) -> None:
        client = MOD.S3Client(bucket="b", endpoint_url="https://r2.example")
        fake_res = subprocess.CompletedProcess(
            args=["aws"], returncode=1, stdout="", stderr="fatal error: Key apps/dsh-tako/latest.json does not exist"
        )
        with mock.patch.object(client, "_run_with_timeout", return_value=fake_res):
            self.assertIsNone(client.get_object_bytes("apps/dsh-tako/latest.json"))

    def test_dogecloud_sts_and_cdn_refresh(self) -> None:
        def fake_opener(req, timeout=20):
            if req.full_url.endswith("/auth/tmp_token.json"):
                body = json.dumps({
                    "code": 200,
                    "data": {
                        "Credentials": {"accessKeyId": "sts-ak", "secretAccessKey": "sts-sk", "sessionToken": "sts-tok"},
                        "Buckets": [{"name": "tako-dl", "s3Bucket": "s-sh-1234", "s3Endpoint": "https://cos.ap-shanghai.myqcloud.com"}],
                    },
                }).encode("utf-8")
                return FakeResponse(200, body)
            return FakeResponse(200, json.dumps({"code": 200, "data": {"task_id": "t-1", "count": 1}}).encode("utf-8"))

        sb, ep, reg, env = MOD.fetch_dogecloud_s3_credentials("ak", "sk", "tako-dl", opener=fake_opener)
        self.assertEqual((sb, ep, reg), ("s-sh-1234", "https://cos.ap-shanghai.myqcloud.com", "ap-shanghai"))
        self.assertEqual(env["AWS_SESSION_TOKEN"], "sts-tok")
        ok, detail = MOD.refresh_dogecloud_cdn_urls(
            "ak", "sk", ["https://dl.lven.asia/apps/dsh-tako/latest.json"], opener=fake_opener
        )
        self.assertTrue(ok)
        self.assertIn("task_id=t-1", detail)


if __name__ == "__main__":
    unittest.main()
