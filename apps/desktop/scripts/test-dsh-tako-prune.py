#!/usr/bin/env python3
"""Unit tests for apps/desktop/scripts/dsh-tako-prune.py (stdlib unittest only)."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Dict, List, Tuple

SCRIPT_PATH = Path(__file__).resolve().parent / "dsh-tako-prune.py"


def load_prune_module():
    spec = importlib.util.spec_from_file_location("dsh_tako_prune", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register in sys.modules before exec_module so @dataclass works cleanly across Python versions.
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


prune = load_prune_module()


def make_release_files(root: Path, version: str, payload: bytes = b"x" * 16) -> List[Path]:
    names = [
        f"DSH-Tako-{version}-mac-arm64.dmg",
        f"DSH-Tako-{version}-mac-arm64.zip",
        f"DSH-Tako-{version}-mac-arm64.zip.blockmap",
        f"DSH-Tako-{version}-win-x64.exe",
        f"DSH-Tako-{version}-win-x64.exe.blockmap",
        f"DSH-Tako-{version}-win-x64.zip",
    ]
    created: List[Path] = []
    for name in names:
        path = root / name
        path.write_bytes(payload)
        created.append(path)
    return created


def write_standard_metadata(root: Path, version: str) -> None:
    (root / "stable.yml").write_text(
        f"version: {version}\nfiles:\n  - url: DSH-Tako-{version}-win-x64.exe\npath: DSH-Tako-{version}-win-x64.exe\n",
        encoding="utf-8",
    )
    (root / "latest.yml").write_text(
        f"version: {version}\nfiles:\n  - url: DSH-Tako-{version}-win-x64.exe\npath: DSH-Tako-{version}-win-x64.exe\n",
        encoding="utf-8",
    )
    (root / "stable-mac.yml").write_text(
        f"version: {version}\nfiles:\n  - url: DSH-Tako-{version}-mac-arm64.zip\npath: DSH-Tako-{version}-mac-arm64.zip\n",
        encoding="utf-8",
    )
    (root / "latest-mac.yml").write_text(
        f"version: {version}\nfiles:\n  - url: DSH-Tako-{version}-mac-arm64.zip\npath: DSH-Tako-{version}-mac-arm64.zip\n",
        encoding="utf-8",
    )
    (root / "latest.json").write_text(
        json.dumps(
            {
                "tag": f"v{version}",
                "version": version,
                "sources": {
                    "oss": {
                        "label": "cn",
                        "baseUrl": f"https://dsh-tako-dl.oss-cn-shanghai.aliyuncs.com/releases/v{version}",
                    }
                },
                "assets": [
                    {"name": f"DSH-Tako-{version}-mac-arm64.dmg"},
                    {"name": f"DSH-Tako-{version}-win-x64.exe"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (root / "SHA256SUMS.txt").write_text(
        f"{'0' * 64}  DSH-Tako-{version}-mac-arm64.dmg\n{'1' * 64}  DSH-Tako-{version}-win-x64.exe\n",
        encoding="utf-8",
    )
    (root / "dmg.url").write_text(
        f"https://dsh-dl.shiroha.tech/DSH-Tako-{version}-mac-arm64.dmg\n",
        encoding="utf-8",
    )


class FakeOssClient:
    """In-memory double of OssClient for deterministic OSS prune tests."""

    def __init__(
        self,
        latest_json: Tuple[int, bytes],
        objects: List[Tuple[str, int]],
    ):
        self.latest_json = latest_json
        self.objects = list(objects)
        self.deleted_keys: List[str] = []

    def get_object(self, key: str) -> Tuple[int, Dict[str, str], bytes]:
        if key == "latest.json":
            status, body = self.latest_json
            return status, {}, body
        return 404, {}, b""

    def list_objects(self, prefix: str = "releases/") -> List[Tuple[str, int]]:
        return [(k, s) for k, s in self.objects if k.startswith(prefix)]

    def delete_object(self, key: str) -> None:
        if key == "latest.json" or prune.OSS_RELEASE_KEY_RE.match(key) is None:
            raise prune.PruneError(f"refusing to delete non-release OSS key: {key!r}")
        self.deleted_keys.append(key)


class SemVerOrderingTests(unittest.TestCase):
    def test_semver_ordering_numeric_and_prerelease(self):
        versions = [
            "0.1.9",
            "0.1.10",
            "0.1.2",
            "0.1.63-rc.10",
            "0.1.63-rc.2",
            "0.1.63-beta.1",
            "0.1.63",
            "0.2.0",
            "1.0.0",
        ]
        ordered = sorted(versions, key=prune.semver_sort_key)
        self.assertEqual(
            ordered,
            [
                "0.1.2",
                "0.1.9",
                "0.1.10",
                "0.1.63-beta.1",
                "0.1.63-rc.2",
                "0.1.63-rc.10",
                "0.1.63",
                "0.2.0",
                "1.0.0",
            ],
        )

    def test_normalize_version_handles_v_prefix_and_rejects_invalid(self):
        self.assertEqual(prune.normalize_version("v0.1.64"), "0.1.64")
        self.assertEqual(prune.normalize_version("0.1.64+build.1"), "0.1.64")
        self.assertIsNone(prune.normalize_version("v01.2.3"))
        self.assertIsNone(prune.normalize_version("not-a-version"))

    def test_parse_installer_version_excludes_platform_tokens(self):
        self.assertEqual(prune.parse_installer_version("DSH-Tako-0.1.63-mac-arm64.dmg"), "0.1.63")
        self.assertEqual(prune.parse_installer_version("DSH-Tako-0.1.63-mac-arm64-unsigned.dmg"), "0.1.63")
        self.assertEqual(prune.parse_installer_version("DSH-Tako-0.1.63-win-x64.exe.blockmap"), "0.1.63")
        self.assertEqual(prune.parse_installer_version("DSH-Tako-0.1.64-rc.1-mac-arm64.dmg"), "0.1.64-rc.1")
        self.assertIsNone(prune.parse_installer_version("latest.yml"))
        self.assertIsNone(prune.parse_installer_version("latest.json"))


class LocalPruneTests(unittest.TestCase):
    def test_retains_latest_two_semantic_versions_and_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for ver in ("0.1.9", "0.1.10", "0.1.61", "0.1.62", "0.1.63"):
                make_release_files(root, ver, payload=b"a" * 100)
            # Also include unsigned dmg and unrelated non-installer file
            (root / "DSH-Tako-0.1.9-mac-arm64-unsigned.dmg").write_bytes(b"u" * 50)
            (root / "custom-health.txt").write_text("ok\n", encoding="utf-8")
            write_standard_metadata(root, "0.1.63")

            # Default dry-run deletes nothing
            plan = prune.plan_local_prune(str(root), keep=2)
            self.assertEqual(plan.versions_present, ("0.1.63", "0.1.62", "0.1.61", "0.1.10", "0.1.9"))
            self.assertEqual(plan.keep_versions, ("0.1.63", "0.1.62"))
            deleted_dry, freed_dry = prune.execute_local_prune(plan, apply=False)
            self.assertEqual(deleted_dry, [])
            self.assertEqual(freed_dry, 0)
            self.assertTrue((root / "DSH-Tako-0.1.9-mac-arm64.dmg").exists())

            # Apply deletes only 0.1.9, 0.1.10, 0.1.61 installer files (6*3 + 1 unsigned = 19 files)
            deleted, freed = prune.execute_local_prune(plan, apply=True)
            self.assertEqual(len(deleted), 19)
            self.assertEqual(freed, 18 * 100 + 50)

            remaining = {p.name for p in root.iterdir()}
            # Latest 2 versions kept completely
            for ver in ("0.1.63", "0.1.62"):
                self.assertIn(f"DSH-Tako-{ver}-mac-arm64.dmg", remaining)
                self.assertIn(f"DSH-Tako-{ver}-win-x64.exe", remaining)
                self.assertIn(f"DSH-Tako-{ver}-win-x64.exe.blockmap", remaining)
            # Older versions deleted
            for ver in ("0.1.9", "0.1.10", "0.1.61"):
                self.assertNotIn(f"DSH-Tako-{ver}-mac-arm64.dmg", remaining)
                self.assertNotIn(f"DSH-Tako-{ver}-win-x64.exe", remaining)
            self.assertNotIn("DSH-Tako-0.1.9-mac-arm64-unsigned.dmg", remaining)
            # Metadata & unrelated files untouched
            for meta in (
                "latest.yml",
                "latest-mac.yml",
                "stable.yml",
                "stable-mac.yml",
                "latest.json",
                "SHA256SUMS.txt",
                "dmg.url",
                "custom-health.txt",
            ):
                self.assertIn(meta, remaining)

    def test_protects_older_version_referenced_by_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for ver in ("0.1.58", "0.1.59", "0.1.60", "0.1.62", "0.1.63"):
                make_release_files(root, ver)
            # Rollback scenario: latest.yml points to 0.1.59, latest.json points to 0.1.60, dmg.url to 0.1.58
            (root / "latest.yml").write_text("version: '0.1.59'\n", encoding="utf-8")
            (root / "latest.json").write_text(
                json.dumps({"tag": "v0.1.60", "version": "0.1.60", "assets": []}),
                encoding="utf-8",
            )
            (root / "dmg.url").write_text(
                "https://dsh-dl.shiroha.tech/DSH-Tako-0.1.58-mac-arm64.dmg\n",
                encoding="utf-8",
            )
            # Add an even older unreferenced version 0.1.57
            make_release_files(root, "0.1.57")

            plan = prune.plan_local_prune(str(root), keep=2)
            self.assertEqual(plan.keep_versions, ("0.1.63", "0.1.62"))
            self.assertEqual(set(plan.protected_versions), {"0.1.60", "0.1.59", "0.1.58"})
            candidate_versions = {item.version for item in plan.delete_candidates}
            self.assertEqual(candidate_versions, {"0.1.57"})

            prune.execute_local_prune(plan, apply=True)
            for kept in ("0.1.58", "0.1.59", "0.1.60", "0.1.62", "0.1.63"):
                self.assertTrue((root / f"DSH-Tako-{kept}-mac-arm64.dmg").exists())
            self.assertFalse((root / "DSH-Tako-0.1.57-mac-arm64.dmg").exists())

    def test_noop_when_at_most_keep_versions_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_release_files(root, "0.1.63")
            write_standard_metadata(root, "0.1.63")

            # 1 version present
            plan1 = prune.plan_local_prune(str(root), keep=2)
            self.assertEqual(plan1.delete_candidates, ())

            # 2 versions present
            make_release_files(root, "0.1.62")
            plan2 = prune.plan_local_prune(str(root), keep=2)
            self.assertEqual(plan2.delete_candidates, ())
            deleted, freed = prune.execute_local_prune(plan2, apply=True)
            self.assertEqual(deleted, [])
            self.assertEqual(freed, 0)
            self.assertTrue((root / "DSH-Tako-0.1.62-mac-arm64.dmg").exists())
            self.assertTrue((root / "DSH-Tako-0.1.63-mac-arm64.dmg").exists())

    def test_skips_directories_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for ver in ("0.1.60", "0.1.62", "0.1.63"):
                make_release_files(root, ver)

            # Directory masquerading as an old installer
            fake_dir = root / "DSH-Tako-0.1.50-mac-arm64.dmg"
            fake_dir.mkdir()
            (fake_dir / "nested.txt").write_text("keep", encoding="utf-8")

            # Symlink masquerading as an old installer pointing to a live file
            live_target = root / "DSH-Tako-0.1.63-mac-arm64.dmg"
            fake_link = root / "DSH-Tako-0.1.51-mac-arm64.dmg"
            fake_link.symlink_to(live_target)

            # Spoofed high-version symlink must not push real versions out of top 2
            spoof_link = root / "DSH-Tako-9.9.9-mac-arm64.dmg"
            spoof_link.symlink_to(live_target)

            plan = prune.plan_local_prune(str(root), keep=2)
            self.assertEqual(plan.versions_present, ("0.1.63", "0.1.62", "0.1.60"))
            self.assertEqual(plan.keep_versions, ("0.1.63", "0.1.62"))
            candidate_names = {c.name for c in plan.delete_candidates}
            self.assertNotIn(fake_dir.name, candidate_names)
            self.assertNotIn(fake_link.name, candidate_names)
            self.assertNotIn(spoof_link.name, candidate_names)

            prune.execute_local_prune(plan, apply=True)
            self.assertTrue(fake_dir.is_dir())
            self.assertTrue(fake_link.is_symlink())
            self.assertTrue(spoof_link.is_symlink())
            self.assertTrue(live_target.exists())
            self.assertFalse((root / "DSH-Tako-0.1.60-mac-arm64.dmg").exists())

    def test_fails_closed_on_corrupt_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for ver in ("0.1.60", "0.1.62", "0.1.63"):
                make_release_files(root, ver)
            (root / "latest.json").write_text("{broken json", encoding="utf-8")

            with self.assertRaises(prune.PruneError):
                prune.plan_local_prune(str(root), keep=2)

            # Also fail closed on YAML without version
            (root / "latest.json").unlink()
            (root / "latest.yml").write_text("files: []\n", encoding="utf-8")
            with self.assertRaises(prune.PruneError):
                prune.plan_local_prune(str(root), keep=2)

    def test_cli_dry_run_default_and_apply_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for ver in ("0.1.61", "0.1.62", "0.1.63"):
                make_release_files(root, ver, payload=b"z" * 20)
            write_standard_metadata(root, "0.1.63")

            out_dry = io.StringIO()
            with redirect_stdout(out_dry):
                code = prune.main(["--data-dir", str(root), "--keep", "2"])
            self.assertEqual(code, 0)
            self.assertIn("mode=dry-run", out_dry.getvalue())
            self.assertIn("would delete DSH-Tako-0.1.61-mac-arm64.dmg", out_dry.getvalue())
            self.assertTrue((root / "DSH-Tako-0.1.61-mac-arm64.dmg").exists())

            out_apply = io.StringIO()
            with redirect_stdout(out_apply):
                code = prune.main(
                    ["--data-dir", str(root), "--keep", "2", "--protect-version", "v0.1.63", "--apply"]
                )
            self.assertEqual(code, 0)
            self.assertIn("mode=apply", out_apply.getvalue())
            self.assertIn("deleted DSH-Tako-0.1.61-mac-arm64.dmg", out_apply.getvalue())
            self.assertIn("120 B freed", out_apply.getvalue())
            self.assertFalse((root / "DSH-Tako-0.1.61-mac-arm64.dmg").exists())
            self.assertTrue((root / "DSH-Tako-0.1.62-mac-arm64.dmg").exists())
            self.assertTrue((root / "DSH-Tako-0.1.63-mac-arm64.dmg").exists())

    def test_cli_rejects_invalid_flag_combinations(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm1:
                prune.main(["--keep", "0"])
            self.assertNotEqual(cm1.exception.code, 0)
            with self.assertRaises(SystemExit) as cm2:
                prune.main(["--oss-apply"])
            self.assertNotEqual(cm2.exception.code, 0)


class OssPruneTests(unittest.TestCase):
    def test_parse_list_bucket_xml_with_and_without_namespace(self):
        xml_ns = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<ListBucketResult xmlns="http://doc.oss-cn-shanghai.aliyuncs.com">'
            b"<IsTruncated>true</IsTruncated>"
            b"<NextMarker>releases/v0.1.60/b.exe</NextMarker>"
            b"<Contents><Key>releases/v0.1.60/a.dmg</Key><Size>123</Size></Contents>"
            b"<Contents><Key>releases/v0.1.60/b.exe</Key><Size>456</Size></Contents>"
            b"</ListBucketResult>"
        )
        entries, truncated, marker = prune.parse_list_bucket_xml(xml_ns)
        self.assertEqual(entries, [("releases/v0.1.60/a.dmg", 123), ("releases/v0.1.60/b.exe", 456)])
        self.assertTrue(truncated)
        self.assertEqual(marker, "releases/v0.1.60/b.exe")

    def test_oss_prune_keeps_latest_two_and_latest_json_and_respects_dry_run(self):
        manifest = json.dumps(
            {
                "tag": "v0.1.60",
                "version": "0.1.60",
                "sources": {
                    "oss": {
                        "baseUrl": "https://dsh-tako-dl.oss-cn-shanghai.aliyuncs.com/releases/v0.1.60"
                    }
                },
                "assets": [],
            }
        ).encode("utf-8")
        objects = [
            ("releases/v0.1.58/DSH-Tako-0.1.58-mac-arm64.dmg", 100),
            ("releases/v0.1.58/SHA256SUMS.txt", 10),
            ("releases/v0.1.59/DSH-Tako-0.1.59-mac-arm64.dmg", 200),
            ("releases/v0.1.60/DSH-Tako-0.1.60-mac-arm64.dmg", 300),
            ("releases/v0.1.62/DSH-Tako-0.1.62-mac-arm64.dmg", 400),
            ("releases/v0.1.63/DSH-Tako-0.1.63-mac-arm64.dmg", 500),
            ("releases/not-semver/keep-me.txt", 42),
            ("latest.json", 99),
        ]
        client = FakeOssClient((200, manifest), objects)

        plan = prune.plan_oss_prune(client, keep=2)
        self.assertEqual(plan.keep_versions, ("0.1.63", "0.1.62"))
        self.assertEqual(plan.protected_versions, ("0.1.60",))
        self.assertEqual(plan.prune_prefixes, ("releases/v0.1.58/", "releases/v0.1.59/"))
        self.assertEqual(
            [obj.key for obj in plan.delete_candidates],
            [
                "releases/v0.1.58/DSH-Tako-0.1.58-mac-arm64.dmg",
                "releases/v0.1.58/SHA256SUMS.txt",
                "releases/v0.1.59/DSH-Tako-0.1.59-mac-arm64.dmg",
            ],
        )
        self.assertEqual(plan.bytes_to_free, 310)

        # Dry-run deletes nothing
        deleted_dry, freed_dry = prune.execute_oss_prune(client, plan, apply=False)
        self.assertEqual(deleted_dry, [])
        self.assertEqual(freed_dry, 0)
        self.assertEqual(client.deleted_keys, [])

        # Apply deletes only expired prefixes
        deleted, freed = prune.execute_oss_prune(client, plan, apply=True)
        self.assertEqual(len(deleted), 3)
        self.assertEqual(freed, 310)
        self.assertEqual(
            client.deleted_keys,
            [
                "releases/v0.1.58/DSH-Tako-0.1.58-mac-arm64.dmg",
                "releases/v0.1.58/SHA256SUMS.txt",
                "releases/v0.1.59/DSH-Tako-0.1.59-mac-arm64.dmg",
            ],
        )

    def test_oss_prune_fails_closed_when_latest_json_missing_or_invalid(self):
        client_404 = FakeOssClient((404, b"Not Found"), [])
        with self.assertRaises(prune.PruneError):
            prune.plan_oss_prune(client_404, keep=2)

        client_bad = FakeOssClient((200, b"{}"), [])
        with self.assertRaises(prune.PruneError):
            prune.plan_oss_prune(client_bad, keep=2)

    def test_oss_prune_noop_when_at_most_two_versions(self):
        manifest = json.dumps({"tag": "v0.1.63", "version": "0.1.63"}).encode("utf-8")
        objects = [
            ("releases/v0.1.62/DSH-Tako-0.1.62-mac-arm64.dmg", 100),
            ("releases/v0.1.63/DSH-Tako-0.1.63-mac-arm64.dmg", 200),
        ]
        client = FakeOssClient((200, manifest), objects)
        plan = prune.plan_oss_prune(client, keep=2)
        self.assertEqual(plan.delete_candidates, ())


if __name__ == "__main__":
    unittest.main()
