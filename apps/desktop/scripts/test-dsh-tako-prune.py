#!/usr/bin/env python3
"""Unit tests for apps/desktop/scripts/dsh-tako-prune.py (Python 3.6.8+ stdlib unittest)."""
import ast
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Dict, List, Tuple
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parent / "dsh-tako-prune.py"
TEST_SCRIPT_PATH = Path(__file__).resolve()

# Standard library modules added in Python 3.7+ that do not exist on Python 3.6.8.
PY37_PLUS_STDLIB_MODULES = frozenset(
    {
        "contextvars",
        "dataclasses",
        "graphlib",
        "importlib.metadata",
        "importlib.resources",
        "tomllib",
        "zoneinfo",
    }
)
PEP585_BUILTIN_GENERICS = frozenset(
    {"list", "dict", "set", "frozenset", "tuple", "type"}
)
PY39_PLUS_STR_METHODS = frozenset({"removeprefix", "removesuffix"})


def check_python36_compatibility(source: str, filename: str = "<string>") -> List[str]:
    """Return Python 3.6.8 compatibility violations found in source via AST inspection."""
    violations = []  # type: List[str]
    try:
        if sys.version_info >= (3, 8):
            tree = ast.parse(source, filename=filename, feature_version=(3, 6))
        else:
            tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [f"syntax error under Python 3.6 grammar: {exc}"]

    def inspect_annotation(ann: ast.AST, lineno: int) -> None:
        for node in ast.walk(ann):
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
                if node.value.id in PEP585_BUILTIN_GENERICS:
                    violations.append(
                        f"line {lineno}: PEP 585 built-in generic {node.value.id}[...] requires Python 3.9+"
                    )
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
                violations.append(
                    f"line {lineno}: PEP 604 union annotation X | Y requires Python 3.10+"
                )

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "__future__":
                for alias in node.names:
                    if alias.name == "annotations":
                        violations.append(
                            f"line {node.lineno}: `from __future__ import annotations` requires Python 3.7+"
                        )
            elif module in PY37_PLUS_STDLIB_MODULES or module.split(".", 1)[0] in PY37_PLUS_STDLIB_MODULES:
                violations.append(
                    f"line {node.lineno}: import from {module!r} requires Python 3.7+"
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if name in PY37_PLUS_STDLIB_MODULES or name.split(".", 1)[0] in PY37_PLUS_STDLIB_MODULES:
                    violations.append(
                        f"line {node.lineno}: import {name!r} requires Python 3.7+"
                    )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            all_args = list(node.args.args) + list(node.args.kwonlyargs)
            if node.args.vararg is not None:
                all_args.append(node.args.vararg)
            if node.args.kwarg is not None:
                all_args.append(node.args.kwarg)
            for arg in all_args:
                if arg.annotation is not None:
                    inspect_annotation(arg.annotation, getattr(arg, "lineno", node.lineno))
            if node.returns is not None:
                inspect_annotation(node.returns, node.lineno)
        elif isinstance(node, ast.AnnAssign):
            inspect_annotation(node.annotation, node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr in PY39_PLUS_STR_METHODS:
            violations.append(
                f"line {node.lineno}: attribute .{node.attr}() requires Python 3.9+"
            )

    return violations


def load_prune_module():
    spec = importlib.util.spec_from_file_location("dsh_tako_prune", str(SCRIPT_PATH))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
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
    created = []  # type: List[Path]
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
        self.deleted_keys = []  # type: List[str]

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


class Python36CompatibilityTests(unittest.TestCase):
    def test_prune_and_test_scripts_pass_python36_guard(self):
        for path in (SCRIPT_PATH, TEST_SCRIPT_PATH):
            source = path.read_text(encoding="utf-8")
            violations = check_python36_compatibility(source, filename=str(path))
            self.assertEqual(violations, [], f"{path.name} failed Python 3.6 compatibility check: {violations}")

    def test_python36_guard_rejects_post_36_syntax_and_imports(self):
        invalid_snippets = [
            ("future annotations", "from __future__ import annotations\n"),
            ("dataclasses import", "import dataclasses\n"),
            ("dataclasses from-import", "from dataclasses import dataclass\n"),
            ("walrus operator", "if (n := len([])) > 0:\n    pass\n"),
            ("positional-only parameter", "def f(x, /):\n    return x\n"),
            ("PEP 585 generic", "def f(items: list[str]) -> tuple[str, ...]:\n    return tuple(items)\n"),
            ("PEP 604 union", "def f(x: str | None) -> int:\n    return 0\n"),
            ("str.removeprefix", "x = 'v1'.removeprefix('v')\n"),
        ]
        for label, snippet in invalid_snippets:
            violations = check_python36_compatibility(snippet, filename=f"<{label}>")
            self.assertTrue(violations, f"expected Python 3.6 guard to reject {label}")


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

    def test_concurrent_file_disappearance_between_plan_and_execute_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for ver in ("0.1.61", "0.1.62", "0.1.63"):
                make_release_files(root, ver, payload=b"r" * 30)
            write_standard_metadata(root, "0.1.63")

            plan = prune.plan_local_prune(str(root), keep=2)
            self.assertEqual(len(plan.delete_candidates), 6)

            # Simulate concurrent removal before os.lstat (e.g. hourly host timer)
            vanished_before_lstat = root / "DSH-Tako-0.1.61-mac-arm64.dmg"
            vanished_before_lstat.unlink()

            # Simulate concurrent removal between os.lstat and os.unlink on a second file
            vanished_at_unlink = root / "DSH-Tako-0.1.61-win-x64.exe"
            real_unlink = os.unlink

            def racing_unlink(path: str) -> None:
                if path == str(vanished_at_unlink):
                    real_unlink(path)
                    raise FileNotFoundError(2, "No such file or directory", path)
                real_unlink(path)

            with mock.patch.object(prune.os, "unlink", side_effect=racing_unlink):
                deleted, freed = prune.execute_local_prune(plan, apply=True)

            # Only the 4 files actually removed by this run count toward deleted and freed bytes.
            deleted_names = {item.name for item in deleted}
            self.assertEqual(len(deleted), 4)
            self.assertEqual(freed, 4 * 30)
            self.assertNotIn(vanished_before_lstat.name, deleted_names)
            self.assertNotIn(vanished_at_unlink.name, deleted_names)
            for candidate in plan.delete_candidates:
                self.assertFalse(Path(candidate.path).exists())
            self.assertTrue((root / "DSH-Tako-0.1.62-mac-arm64.dmg").exists())
            self.assertTrue((root / "DSH-Tako-0.1.63-mac-arm64.dmg").exists())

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
