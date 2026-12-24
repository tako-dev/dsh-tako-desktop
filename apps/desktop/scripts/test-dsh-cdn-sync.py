#!/usr/bin/env python3
"""Unit tests for apps/desktop/scripts/dsh-cdn-sync.py (Python stdlib unittest)."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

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


class TestDshCdnSync(unittest.TestCase):
    def test_parse_sha256sums_rejects_unsafe_and_malformed(self) -> None:
        valid_hex = "a" * 64
        self.assertEqual(
            MOD.parse_sha256sums(f"{valid_hex}  DSH-Tako-0.1.65-mac-arm64.dmg\n"),
            {"DSH-Tako-0.1.65-mac-arm64.dmg": valid_hex},
        )
        with self.assertRaises(ValueError):
            MOD.parse_sha256sums("")
        with self.assertRaises(ValueError):
            MOD.parse_sha256sums(f"{valid_hex}  ../escape.dmg\n")
        with self.assertRaises(ValueError):
            MOD.parse_sha256sums("not-hex  file.dmg\n")
        with self.assertRaises(ValueError):
            MOD.parse_sha256sums(f"{valid_hex}  a.dmg\n{valid_hex}  a.dmg\n")

    def test_select_release_assets_signed_and_unsigned_and_hash_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, files = make_fixture_dir(Path(tmp), "0.1.65")
            sums = MOD.parse_sha256sums((root / "SHA256SUMS.txt").read_text(encoding="utf-8"))
            assets = MOD.select_release_assets(tag="v0.1.65", sums=sums, assets_dir=root)
            self.assertEqual(
                [a.object_key for a in assets],
                [
                    "apps/dsh-tako/macos-arm64/0.1.65/DSH-Tako-0.1.65-mac-arm64.dmg",
                    "apps/dsh-tako/windows-x64/0.1.65/DSH-Tako-0.1.65-win-x64.exe",
                ],
            )
            self.assertEqual(
                [a.cdn_url for a in assets],
                [
                    "https://dl.lven.asia/apps/dsh-tako/macos-arm64/0.1.65/DSH-Tako-0.1.65-mac-arm64.dmg",
                    "https://dl.lven.asia/apps/dsh-tako/windows-x64/0.1.65/DSH-Tako-0.1.65-win-x64.exe",
                ],
            )
            # Corrupt local DMG and verify pre-upload check rejects it.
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
        MOD.check_remote_latest_downgrade(json.dumps({"version": "0.1.64"}).encode("utf-8"), "0.1.65")

    def test_sync_release_uploads_binaries_before_manifest_and_skips_matching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, files = make_fixture_dir(Path(tmp), "0.1.65")
            sums = MOD.parse_sha256sums((root / "SHA256SUMS.txt").read_text(encoding="utf-8"))
            assets = MOD.select_release_assets(tag="v0.1.65", sums=sums, assets_dir=root)
            manifest = MOD.build_latest_manifest(tag="v0.1.65", assets=assets)

            dmg_key = assets[0].object_key
            r2 = FakeS3("r2-bucket", objects={dmg_key: (files[assets[0].name], {"sha256": assets[0].sha256})})
            doge = FakeS3("doge-bucket")

            synced = MOD.sync_release(
                tag="v0.1.65",
                assets=assets,
                manifest=manifest,
                manifest_key="apps/dsh-tako/latest.json",
                targets=[("r2", r2), ("dogecloud", doge)],
            )
            self.assertEqual(synced, {"r2", "dogecloud"})
            # R2 skipped already-present matching DMG, uploaded EXE then latest.json.
            self.assertEqual([u[0] for u in r2.uploaded], [assets[1].object_key, "apps/dsh-tako/latest.json"])
            # DogeCloud uploaded both binaries before latest.json.
            self.assertEqual(
                [u[0] for u in doge.uploaded],
                [assets[0].object_key, assets[1].object_key, "apps/dsh-tako/latest.json"],
            )
            self.assertEqual(doge.uploaded[-1][1], MOD.DOGE_MANIFEST_CACHE_CONTROL)
            self.assertEqual(r2.uploaded[-1][1], MOD.R2_MANIFEST_CACHE_CONTROL)

    def test_verify_cdn_release_checks_head_range_sha256_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, files = make_fixture_dir(Path(tmp), "0.1.65")
            sums = MOD.parse_sha256sums((root / "SHA256SUMS.txt").read_text(encoding="utf-8"))
            assets = MOD.select_release_assets(tag="v0.1.65", sums=sums, assets_dir=root)
            manifest = MOD.build_latest_manifest(tag="v0.1.65", assets=assets)
            manifest_bytes = json.dumps(manifest).encode("utf-8")
            by_url = {a.cdn_url: files[a.name] for a in assets}
            manifest_url = "https://dl.lven.asia/apps/dsh-tako/latest.json"

            def fake_opener(req, timeout=30):
                url = req.full_url
                base_url = url.split("?", 1)[0]
                if base_url == manifest_url:
                    return FakeResponse(200, manifest_bytes, {"Content-Length": str(len(manifest_bytes))})
                payload = by_url[base_url]
                method = req.get_method()
                if method == "HEAD":
                    return FakeResponse(200, b"", {"Content-Length": str(len(payload))})
                range_hdr = req.get_header("Range")
                if range_hdr:
                    start_end = range_hdr.removeprefix("bytes=").split("-")
                    start, end = int(start_end[0]), int(start_end[1])
                    chunk = payload[start : end + 1]
                    return FakeResponse(
                        206,
                        chunk,
                        {"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
                    )
                return FakeResponse(200, payload, {"Content-Length": str(len(payload))})

            MOD.verify_cdn_release(
                assets=assets,
                manifest_url=manifest_url,
                expected_manifest=manifest,
                retries=1,
                delay=0,
                opener=fake_opener,
            )

            # Corrupt one byte on full GET -> verification must fail.
            by_url[assets[1].cdn_url] = b"X" + files[assets[1].name][1:]
            with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                MOD.verify_cdn_release(
                    assets=assets,
                    manifest_url=manifest_url,
                    expected_manifest=manifest,
                    retries=1,
                    delay=0,
                    opener=fake_opener,
                )

            # Range returning 200 instead of 206 must fail.
            by_url[assets[1].cdn_url] = files[assets[1].name]

            def bad_range_opener(req, timeout=30):
                if req.get_header("Range"):
                    return FakeResponse(200, by_url[req.full_url])
                return fake_opener(req, timeout=timeout)

            with self.assertRaisesRegex(RuntimeError, "expected 206"):
                MOD.verify_cdn_release(
                    assets=assets,
                    manifest_url=manifest_url,
                    expected_manifest=manifest,
                    retries=1,
                    delay=0,
                    opener=bad_range_opener,
                )

    def test_select_keys_to_prune_keeps_newest_two_and_current(self) -> None:
        objects = [
            {"Key": "apps/dsh-tako/macos-arm64/0.1.62/DSH-Tako-0.1.62-mac-arm64.dmg", "LastModified": "2026-12-20T00:00:00Z"},
            {"Key": "apps/dsh-tako/macos-arm64/0.1.63/DSH-Tako-0.1.63-mac-arm64.dmg", "LastModified": "2026-12-22T00:00:00Z"},
            {"Key": "apps/dsh-tako/macos-arm64/0.1.64/DSH-Tako-0.1.64-mac-arm64.dmg", "LastModified": "2026-12-23T00:00:00Z"},
            {"Key": "apps/dsh-tako/macos-arm64/0.1.65/DSH-Tako-0.1.65-mac-arm64.dmg", "LastModified": "2026-12-24T00:00:00Z"},
        ]
        self.assertEqual(
            MOD.select_keys_to_prune(objects, current_version="0.1.65", keep_versions=2),
            [
                "apps/dsh-tako/macos-arm64/0.1.62/DSH-Tako-0.1.62-mac-arm64.dmg",
                "apps/dsh-tako/macos-arm64/0.1.63/DSH-Tako-0.1.63-mac-arm64.dmg",
            ],
        )

    def test_dogecloud_sts_and_cdn_refresh(self) -> None:
        calls: list[tuple[str, str, bytes | None]] = []

        def fake_opener(req, timeout=20):
            calls.append((req.get_method(), req.full_url, req.data))
            if req.full_url.endswith("/auth/tmp_token.json"):
                body = json.dumps({
                    "code": 200,
                    "data": {
                        "Credentials": {
                            "accessKeyId": "sts-ak",
                            "secretAccessKey": "sts-sk",
                            "sessionToken": "sts-tok",
                        },
                        "Buckets": [{
                            "name": "tako-dl",
                            "s3Bucket": "s-sh-1234",
                            "s3Endpoint": "https://cos.ap-shanghai.myqcloud.com",
                        }],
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
        self.assertEqual(len(calls), 2)

    def test_build_targets_enforces_required(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "R2 target required"):
                MOD.build_targets({"r2"})
            with self.assertRaisesRegex(RuntimeError, "DogeCloud target required"):
                MOD.build_targets({"doge"})


if __name__ == "__main__":
    unittest.main()
