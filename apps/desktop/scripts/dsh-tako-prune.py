#!/usr/bin/env python3
"""Prune expired DSH Tako installer releases on the China mirror host and Aliyun OSS.

Retains the newest `--keep` semantic versions (default 2) plus every version
referenced by live mirror metadata (`latest*.yml`, `stable*.yml`, `latest.json`,
`SHA256SUMS.txt`, `dmg.url`) or passed via `--protect-version`.

Compatible with Python 3.6.8+ standard library (the mirror host runs Python 3.6).

Safety invariants:
- Dry-run by default: local files are deleted only with `--apply`; OSS objects
  are deleted only with `--prune-oss --oss-apply`.
- Local pruning only deletes regular files matching `DSH-Tako-<semver>-*.{dmg,zip,exe,blockmap}`
  directly inside `--data-dir`; it never deletes directories, never follows or
  deletes symlinks, and never deletes metadata or unrelated files.
- OSS pruning reads remote `latest.json` first and fails closed if the manifest
  is missing or unreadable; only objects under `releases/v<semver>/` are eligible.

Usage:
  dsh-tako-prune.py --data-dir /srv/dsh-dl/data --keep 2            # local dry-run
  dsh-tako-prune.py --data-dir /srv/dsh-dl/data --keep 2 --apply    # local apply
  dsh-tako-prune.py --skip-local --keep 2 --prune-oss               # OSS dry-run
  dsh-tako-prune.py --skip-local --keep 2 --prune-oss --oss-apply   # OSS apply
"""
import argparse
import base64
import collections
import email.utils
import hashlib
import hmac
import http.client
import json
import os
import re
import ssl
import stat
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

DEFAULT_DATA_DIR = "/srv/dsh-dl/data"
DEFAULT_KEEP = 2
DEFAULT_OSS_BUCKET = "dsh-tako-dl"
DEFAULT_OSS_REGION = "oss-cn-shanghai"
DEFAULT_OSS_ENV_FILE = "/etc/dsh-dl-oss.env"

SEMVER_PATTERN = (
    r"(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<pre>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)
SEMVER_RE = re.compile(rf"^{SEMVER_PATTERN}$")

VERSION_CAPTURE = (
    r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
# Installer filenames separate version from platform/arch with `-` (for example
# `DSH-Tako-0.1.63-mac-arm64.dmg`), so only recognized prerelease labels belong
# to the version segment and platform tokens (`-mac`, `-win`, `-linux`) never do.
INSTALLER_VERSION_CAPTURE = (
    r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-(?:alpha|beta|rc|canary|preview|pre|dev|nightly)(?:\.[0-9A-Za-z]+)*)?"
)
INSTALLER_RE = re.compile(
    rf"^DSH-Tako-(?P<version>{INSTALLER_VERSION_CAPTURE})-.+\.(?:dmg|zip|exe|blockmap)$"
)
INSTALLER_SUBSTRING_RE = re.compile(
    rf"DSH-Tako-(?P<version>{INSTALLER_VERSION_CAPTURE})-[^\s/\"']+\.(?:dmg|zip|exe|blockmap)"
)
OSS_RELEASE_KEY_RE = re.compile(
    rf"^releases/(?P<tag>v(?P<version>{VERSION_CAPTURE}))/(?P<asset>.+)$"
)
OSS_RELEASE_URL_RE = re.compile(
    rf"/releases/(?P<tag>v(?P<version>{VERSION_CAPTURE}))(?:/|$)"
)
YAML_VERSION_RE = re.compile(r"^\s*version:\s*['\"]?([^'\"\s#]+)['\"]?\s*(?:#.*)?$")
YAML_FILE_REF_RE = re.compile(
    r"^\s*(?:-\s+)?(?:url|path):\s*['\"]?([^'\"\n#]+?)['\"]?\s*(?:#.*)?$"
)

EXACT_METADATA_FILES = frozenset({"latest.json", "SHA256SUMS.txt", "dmg.url"})


class PruneError(RuntimeError):
    """Raised when pruning cannot safely proceed."""


LocalArtifact = collections.namedtuple(
    "LocalArtifact",
    ("name", "path", "version", "size"),
)

_LocalPrunePlanBase = collections.namedtuple(
    "_LocalPrunePlanBase",
    (
        "data_dir",
        "keep",
        "versions_present",
        "keep_versions",
        "protected_versions",
        "protected_files",
        "delete_candidates",
    ),
)


class LocalPrunePlan(_LocalPrunePlanBase):
    __slots__ = ()

    @property
    def bytes_to_free(self) -> int:
        return sum(item.size for item in self.delete_candidates)


OssObject = collections.namedtuple(
    "OssObject",
    ("key", "size", "tag", "version"),
)

_OssPrunePlanBase = collections.namedtuple(
    "_OssPrunePlanBase",
    (
        "bucket",
        "region",
        "keep",
        "versions_present",
        "keep_versions",
        "protected_versions",
        "delete_candidates",
    ),
)


class OssPrunePlan(_OssPrunePlanBase):
    __slots__ = ()

    @property
    def bytes_to_free(self) -> int:
        return sum(item.size for item in self.delete_candidates)

    @property
    def prune_prefixes(self) -> Tuple[str, ...]:
        seen = set()  # type: Set[str]
        ordered = []  # type: List[str]
        for item in self.delete_candidates:
            prefix = f"releases/{item.tag}/"
            if prefix not in seen:
                seen.add(prefix)
                ordered.append(prefix)
        return tuple(ordered)


def normalize_version(raw: str) -> Optional[str]:
    """Normalize a bare or v-prefixed SemVer string; return None when invalid."""
    text = raw.strip()
    if text.startswith(("v", "V")):
        text = text[1:]
    match = SEMVER_RE.match(text)
    if match is None:
        return None
    core = f"{match.group('major')}.{match.group('minor')}.{match.group('patch')}"
    pre = match.group("pre")
    return f"{core}-{pre}" if pre else core


def semver_sort_key(version: str) -> Tuple[int, int, int, int, Tuple[Tuple[int, int, str], ...]]:
    """Return a SemVer 2.0.0 comparison key where stable > prerelease of the same core."""
    normalized = normalize_version(version)
    if normalized is None:
        raise ValueError(f"invalid semantic version: {version!r}")
    match = SEMVER_RE.match(normalized)
    assert match is not None
    major = int(match.group("major"))
    minor = int(match.group("minor"))
    patch = int(match.group("patch"))
    pre = match.group("pre")
    if not pre:
        return (major, minor, patch, 1, ())
    pre_parts = []  # type: List[Tuple[int, int, str]]
    for part in pre.split("."):
        if part.isdigit():
            pre_parts.append((0, int(part), ""))
        else:
            pre_parts.append((1, 0, part))
    return (major, minor, patch, 0, tuple(pre_parts))


def is_metadata_filename(name: str) -> bool:
    """Return True for mirror metadata files that must never be deleted."""
    if name in EXACT_METADATA_FILES:
        return True
    return (name.startswith("latest") or name.startswith("stable")) and name.endswith(".yml")


def parse_installer_version(name: str) -> Optional[str]:
    """Extract the normalized version from a DSH-Tako installer/blockmap filename."""
    if is_metadata_filename(name):
        return None
    match = INSTALLER_RE.match(name)
    if match is None:
        return None
    return normalize_version(match.group("version"))


def format_bytes(num_bytes: int) -> str:
    """Render a byte count with a human-readable unit suffix."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes} B ({num_bytes / 1024:.2f} KiB)"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes} B ({num_bytes / (1024 * 1024):.2f} MiB)"
    return f"{num_bytes} B ({num_bytes / (1024 * 1024 * 1024):.2f} GiB)"


def _parse_yaml_metadata(path: str, name: str) -> Tuple[Set[str], Set[str]]:
    """Read version and referenced filenames from a latest*.yml or stable*.yml file."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError as exc:
        raise PruneError(f"cannot read metadata file {name}: {exc}") from exc

    versions = set()  # type: Set[str]
    files = set()  # type: Set[str]
    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        ver_match = YAML_VERSION_RE.match(line)
        if ver_match is not None:
            normalized = normalize_version(ver_match.group(1))
            if normalized is None:
                raise PruneError(f"metadata file {name} has invalid version: {ver_match.group(1)!r}")
            versions.add(normalized)
        ref_match = YAML_FILE_REF_RE.match(line)
        if ref_match is not None:
            ref_name = os.path.basename(ref_match.group(1).strip())
            if ref_name:
                files.add(ref_name)
                ref_ver = parse_installer_version(ref_name)
                if ref_ver is not None:
                    versions.add(ref_ver)

    if not versions:
        raise PruneError(f"metadata file {name} has no valid version field")
    return versions, files


def _parse_latest_json(data: bytes, source_label: str) -> Tuple[Set[str], Set[str]]:
    """Read protected versions and filenames from a latest.json manifest."""
    try:
        manifest = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PruneError(f"{source_label} is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise PruneError(f"{source_label} root must be a JSON object")

    versions = set()  # type: Set[str]
    files = set()  # type: Set[str]

    for field in ("version", "tag"):
        val = manifest.get(field)
        if isinstance(val, str) and val.strip():
            normalized = normalize_version(val)
            if normalized is None:
                raise PruneError(f"{source_label} has invalid {field}: {val!r}")
            versions.add(normalized)

    sources = manifest.get("sources")
    if isinstance(sources, dict):
        for source in sources.values():
            if isinstance(source, dict):
                base_url = source.get("baseUrl")
                if isinstance(base_url, str):
                    for match in OSS_RELEASE_URL_RE.finditer(base_url):
                        normalized = normalize_version(match.group("version"))
                        if normalized is not None:
                            versions.add(normalized)

    assets = manifest.get("assets")
    if isinstance(assets, list):
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            asset_name = asset.get("name")
            if isinstance(asset_name, str) and asset_name.strip():
                base = os.path.basename(asset_name.strip())
                files.add(base)
                asset_ver = parse_installer_version(base)
                if asset_ver is not None:
                    versions.add(asset_ver)
            oss_url = asset.get("ossUrl")
            if isinstance(oss_url, str):
                for match in OSS_RELEASE_URL_RE.finditer(oss_url):
                    normalized = normalize_version(match.group("version"))
                    if normalized is not None:
                        versions.add(normalized)

    if not versions:
        raise PruneError(f"{source_label} declares no valid version or tag")
    return versions, files


def _parse_sha256sums(path: str) -> Tuple[Set[str], Set[str]]:
    """Read referenced filenames and versions from SHA256SUMS.txt."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError as exc:
        raise PruneError(f"cannot read SHA256SUMS.txt: {exc}") from exc

    versions = set()  # type: Set[str]
    files = set()  # type: Set[str]
    for raw_line in lines:
        parts = raw_line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        fname = os.path.basename(parts[1].lstrip("*").strip())
        if fname:
            files.add(fname)
            ver = parse_installer_version(fname)
            if ver is not None:
                versions.add(ver)
    return versions, files


def _parse_dmg_url(path: str) -> Tuple[Set[str], Set[str]]:
    """Scan dmg.url for any referenced installer filename or version."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        raise PruneError(f"cannot read dmg.url: {exc}") from exc

    versions = set()  # type: Set[str]
    files = set()  # type: Set[str]
    for match in INSTALLER_SUBSTRING_RE.finditer(text):
        files.add(match.group(0))
        normalized = normalize_version(match.group("version"))
        if normalized is not None:
            versions.add(normalized)
    return versions, files


def _normalize_explicit_protections(protect_versions: Sequence[str]) -> Set[str]:
    result = set()  # type: Set[str]
    for raw in protect_versions:
        normalized = normalize_version(raw)
        if normalized is None:
            raise PruneError(f"invalid --protect-version value: {raw!r}")
        result.add(normalized)
    return result


def collect_local_metadata_protections(data_dir: str) -> Tuple[Set[str], Set[str]]:
    """Inspect regular metadata files in data_dir and return protected versions and filenames."""
    protected_versions = set()  # type: Set[str]
    protected_files = set()  # type: Set[str]

    with os.scandir(data_dir) as it:
        entries = sorted(it, key=lambda e: e.name)

    for entry in entries:
        if not entry.is_file(follow_symlinks=False):
            continue
        name = entry.name
        if not is_metadata_filename(name):
            continue
        if name == "latest.json":
            try:
                with open(entry.path, "rb") as fh:
                    raw = fh.read()
            except OSError as exc:
                raise PruneError(f"cannot read metadata file latest.json: {exc}") from exc
            vers, files = _parse_latest_json(raw, "local latest.json")
        elif name == "SHA256SUMS.txt":
            vers, files = _parse_sha256sums(entry.path)
        elif name == "dmg.url":
            vers, files = _parse_dmg_url(entry.path)
        else:
            vers, files = _parse_yaml_metadata(entry.path, name)
        protected_versions.update(vers)
        protected_files.update(files)

    return protected_versions, protected_files


def plan_local_prune(
    data_dir: str,
    keep: int = DEFAULT_KEEP,
    protect_versions: Sequence[str] = (),
) -> LocalPrunePlan:
    """Compute which installer files in data_dir would be pruned without modifying disk."""
    if keep < 1:
        raise PruneError(f"--keep must be >= 1, got {keep}")
    if not os.path.isdir(data_dir):
        raise PruneError(f"data directory does not exist or is not a directory: {data_dir}")

    meta_versions, protected_files = collect_local_metadata_protections(data_dir)
    explicit_versions = _normalize_explicit_protections(protect_versions)
    protected_versions = meta_versions | explicit_versions

    artifacts = []  # type: List[LocalArtifact]
    with os.scandir(data_dir) as it:
        entries = sorted(it, key=lambda e: e.name)

    for entry in entries:
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            version = parse_installer_version(entry.name)
            if version is None:
                continue
            size = entry.stat(follow_symlinks=False).st_size
        except FileNotFoundError:
            # Another pruner (e.g. host systemd timer) removed this entry concurrently.
            continue
        artifacts.append(LocalArtifact(name=entry.name, path=entry.path, version=version, size=size))

    versions_present = tuple(
        sorted({item.version for item in artifacts}, key=semver_sort_key, reverse=True)
    )
    keep_versions = tuple(versions_present[:keep])
    retained = set(keep_versions) | protected_versions

    delete_candidates = tuple(
        sorted(
            (
                item
                for item in artifacts
                if item.version not in retained and item.name not in protected_files
            ),
            key=lambda item: (semver_sort_key(item.version), item.name),
        )
    )

    return LocalPrunePlan(
        data_dir=data_dir,
        keep=keep,
        versions_present=versions_present,
        keep_versions=keep_versions,
        protected_versions=tuple(sorted(protected_versions, key=semver_sort_key, reverse=True)),
        protected_files=tuple(sorted(protected_files)),
        delete_candidates=delete_candidates,
    )


def execute_local_prune(plan: LocalPrunePlan, apply: bool = False) -> Tuple[List[LocalArtifact], int]:
    """Apply or preview a LocalPrunePlan, verifying regular-file status before each unlink."""
    deleted = []  # type: List[LocalArtifact]
    if not apply:
        return deleted, 0

    for item in plan.delete_candidates:
        if is_metadata_filename(item.name) or parse_installer_version(item.name) is None:
            raise PruneError(f"refusing to delete non-installer file: {item.name}")
        try:
            st = os.lstat(item.path)
        except FileNotFoundError:
            # Already removed concurrently (e.g. by the host's hourly prune timer).
            continue
        if not stat.S_ISREG(st.st_mode):
            raise PruneError(f"refusing to delete non-regular path: {item.path}")
        try:
            os.unlink(item.path)
        except FileNotFoundError:
            continue
        deleted.append(item)

    return deleted, sum(item.size for item in deleted)


def load_env(path: str) -> Dict[str, str]:
    """Load KEY=VALUE pairs from an env file (matching dsh-oss-sync.py)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError as exc:
        raise PruneError(f"cannot read OSS env file {path}: {exc}") from exc

    env = {}  # type: Dict[str, str]
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, val = line.split("=", 1)
            env[key.strip()] = val.strip()
    return env


def sign_v1(secret_key: str, verb: str, resource: str, ctype: str = "") -> Tuple[str, str]:
    """Compute an Aliyun OSS V1 HMAC-SHA1 Authorization signature and GMT Date header."""
    date = email.utils.formatdate(usegmt=True)
    to_sign = "\n".join([verb, "", ctype, date]) + "\n" + resource
    digest = hmac.new(secret_key.encode("utf-8"), to_sign.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii"), date


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_list_bucket_xml(xml_bytes: bytes) -> Tuple[List[Tuple[str, int]], bool, Optional[str]]:
    """Parse an OSS ListObjects V1 XML response into ([(key, size)], is_truncated, next_marker)."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise PruneError(f"malformed OSS ListObjects XML response: {exc}") from exc

    entries = []  # type: List[Tuple[str, int]]
    is_truncated = False
    next_marker = None  # type: Optional[str]

    for child in root:
        name = _xml_local_name(child.tag)
        if name == "IsTruncated":
            is_truncated = (child.text or "").strip().lower() == "true"
        elif name == "NextMarker":
            text = (child.text or "").strip()
            if text:
                next_marker = text
        elif name == "Contents":
            obj_key = None  # type: Optional[str]
            obj_size = 0
            for field in child:
                field_name = _xml_local_name(field.tag)
                if field_name == "Key":
                    obj_key = field.text or ""
                elif field_name == "Size":
                    try:
                        obj_size = int((field.text or "0").strip())
                    except ValueError as exc:
                        raise PruneError(f"invalid OSS object size for {obj_key!r}") from exc
            if obj_key is not None:
                entries.append((obj_key, obj_size))

    return entries, is_truncated, next_marker


class OssClient:
    """Minimal stdlib-only Aliyun OSS client for listing, reading latest.json, and deleting."""

    def __init__(self, access_key: str, secret_key: str, bucket: str, host: str, timeout: int = 60):
        self.access_key = access_key
        self.secret_key = secret_key
        self.bucket = bucket
        self.host = urllib.parse.urlparse(host).netloc or host
        self.timeout = timeout

    def _request(
        self,
        verb: str,
        request_target: str,
        canonical_resource: str,
        ctype: str = "",
    ) -> Tuple[int, Dict[str, str], bytes]:
        conn = http.client.HTTPSConnection(
            self.host, timeout=self.timeout, context=ssl.create_default_context()
        )
        try:
            sig, date = sign_v1(self.secret_key, verb, canonical_resource, ctype)
            headers = {
                "Date": date,
                "Authorization": f"OSS {self.access_key}:{sig}",
            }
            if ctype:
                headers["Content-Type"] = ctype
            conn.request(verb, request_target, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def get_object(self, key: str) -> Tuple[int, Dict[str, str], bytes]:
        encoded_path = "/" + urllib.parse.quote(key, safe="/-_.~")
        resource = f"/{self.bucket}/{key}"
        return self._request("GET", encoded_path, resource)

    def list_objects(self, prefix: str = "releases/") -> List[Tuple[str, int]]:
        collected = []  # type: List[Tuple[str, int]]
        marker = None  # type: Optional[str]
        while True:
            params = [("prefix", prefix), ("max-keys", "1000")]  # type: List[Tuple[str, str]]
            if marker is not None:
                params.append(("marker", marker))
            query = urllib.parse.urlencode(params)
            status, _, body = self._request("GET", f"/?{query}", f"/{self.bucket}/")
            if status != 200:
                snippet = body[:300].decode("utf-8", errors="replace")
                raise PruneError(f"OSS list failed (status {status}): {snippet}")
            page_entries, is_truncated, next_marker = parse_list_bucket_xml(body)
            collected.extend(page_entries)
            if not is_truncated:
                break
            candidate_marker = next_marker or (page_entries[-1][0] if page_entries else None)
            if not candidate_marker or candidate_marker == marker:
                raise PruneError("OSS list pagination did not advance; aborting")
            marker = candidate_marker
        return collected

    def delete_object(self, key: str) -> None:
        if key == "latest.json" or OSS_RELEASE_KEY_RE.match(key) is None:
            raise PruneError(f"refusing to delete non-release OSS key: {key!r}")
        encoded_path = "/" + urllib.parse.quote(key, safe="/-_.~")
        resource = f"/{self.bucket}/{key}"
        status, _, body = self._request("DELETE", encoded_path, resource)
        if status not in (200, 204):
            snippet = body[:300].decode("utf-8", errors="replace")
            raise PruneError(f"OSS delete failed for {key!r} (status {status}): {snippet}")


def parse_oss_release_key(key: str) -> Optional[Tuple[str, str]]:
    """Return (tag, normalized_version) for a `releases/v<semver>/<asset>` key, else None."""
    match = OSS_RELEASE_KEY_RE.match(key)
    if match is None:
        return None
    normalized = normalize_version(match.group("version"))
    if normalized is None:
        return None
    return match.group("tag"), normalized


def plan_oss_prune(
    client: OssClient,
    bucket: str = DEFAULT_OSS_BUCKET,
    region: str = DEFAULT_OSS_REGION,
    keep: int = DEFAULT_KEEP,
    protect_versions: Sequence[str] = (),
) -> OssPrunePlan:
    """Compute which OSS `releases/<tag>/` objects would be pruned without deleting them."""
    if keep < 1:
        raise PruneError(f"--keep must be >= 1, got {keep}")

    status, _, body = client.get_object("latest.json")
    if status != 200:
        raise PruneError(f"cannot read remote OSS latest.json (status {status}); refusing to prune OSS")
    remote_versions, _ = _parse_latest_json(body, "remote OSS latest.json")
    explicit_versions = _normalize_explicit_protections(protect_versions)
    protected_versions = remote_versions | explicit_versions

    raw_objects = client.list_objects(prefix="releases/")
    release_objects = []  # type: List[OssObject]
    for key, size in raw_objects:
        parsed = parse_oss_release_key(key)
        if parsed is None:
            continue
        tag, version = parsed
        release_objects.append(OssObject(key=key, size=size, tag=tag, version=version))

    versions_present = tuple(
        sorted({obj.version for obj in release_objects}, key=semver_sort_key, reverse=True)
    )
    keep_versions = tuple(versions_present[:keep])
    retained = set(keep_versions) | protected_versions

    delete_candidates = tuple(
        sorted(
            (obj for obj in release_objects if obj.version not in retained),
            key=lambda obj: (semver_sort_key(obj.version), obj.key),
        )
    )

    return OssPrunePlan(
        bucket=bucket,
        region=region,
        keep=keep,
        versions_present=versions_present,
        keep_versions=keep_versions,
        protected_versions=tuple(sorted(protected_versions, key=semver_sort_key, reverse=True)),
        delete_candidates=delete_candidates,
    )


def execute_oss_prune(
    client: OssClient,
    plan: OssPrunePlan,
    apply: bool = False,
) -> Tuple[List[OssObject], int]:
    """Apply or preview an OssPrunePlan."""
    deleted = []  # type: List[OssObject]
    if not apply:
        return deleted, 0

    for obj in plan.delete_candidates:
        client.delete_object(obj.key)
        deleted.append(obj)

    return deleted, sum(obj.size for obj in deleted)


def _print_local_report(plan: LocalPrunePlan, apply: bool, deleted: Sequence[LocalArtifact]) -> None:
    mode = "apply" if apply else "dry-run"
    print(f"[local] mode={mode} data_dir={plan.data_dir} keep={plan.keep}")
    print(
        f"[local] versions_present={list(plan.versions_present)} "
        f"keep_versions={list(plan.keep_versions)} "
        f"protected_versions={list(plan.protected_versions)}"
    )
    if not plan.delete_candidates:
        print("[local] nothing to prune")
        return
    verb = "deleted" if apply else "would delete"
    items = deleted if apply else plan.delete_candidates
    for item in items:
        print(f"[local] {verb} {item.name} ({format_bytes(item.size)})")
    total_bytes = sum(item.size for item in items)
    action = "freed" if apply else "reclaimable"
    print(f"[local] summary: {len(items)} file(s) {verb}, {format_bytes(total_bytes)} {action}")


def _print_oss_report(plan: OssPrunePlan, apply: bool, deleted: Sequence[OssObject]) -> None:
    mode = "apply" if apply else "dry-run"
    print(f"[oss] mode={mode} bucket={plan.bucket} region={plan.region} keep={plan.keep}")
    print(
        f"[oss] versions_present={list(plan.versions_present)} "
        f"keep_versions={list(plan.keep_versions)} "
        f"protected_versions={list(plan.protected_versions)}"
    )
    if not plan.delete_candidates:
        print("[oss] nothing to prune")
        return
    print(f"[oss] prune_prefixes={list(plan.prune_prefixes)}")
    verb = "deleted" if apply else "would delete"
    items = deleted if apply else plan.delete_candidates
    for obj in items:
        print(f"[oss] {verb} {obj.key} ({format_bytes(obj.size)})")
    total_bytes = sum(obj.size for obj in items)
    action = "freed" if apply else "reclaimable"
    print(
        f"[oss] summary: {len(items)} object(s) across {len(plan.prune_prefixes)} prefix(es) "
        f"{verb}, {format_bytes(total_bytes)} {action}"
    )


def _dedupe_ordered(values: Iterable[str]) -> List[str]:
    seen = set()  # type: Set[str]
    out = []  # type: List[str]
    for item in values:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dsh-tako-prune.py",
        description=(
            "Prune expired DSH Tako installer releases on the China mirror host "
            "(and optionally Aliyun OSS), keeping the newest versions and metadata."
        ),
    )
    parser.add_argument(
        "--data-dir",
        default=DEFAULT_DATA_DIR,
        help=f"local mirror directory to prune (default: {DEFAULT_DATA_DIR})",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_KEEP,
        help=f"number of newest semantic versions to retain (default: {DEFAULT_KEEP})",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="actually delete expired local installer files (default: dry-run)",
    )
    parser.add_argument(
        "--skip-local",
        action="store_true",
        help="skip local mirror directory pruning",
    )
    parser.add_argument(
        "--protect-version",
        action="append",
        default=[],
        metavar="VERSION",
        help="additional version or v-tag to protect (repeatable)",
    )
    parser.add_argument(
        "--prune-oss",
        action="store_true",
        help="also plan/prune old releases/<tag>/ prefixes in Aliyun OSS (dry-run unless --oss-apply)",
    )
    parser.add_argument(
        "--oss-apply",
        action="store_true",
        help="actually delete expired OSS objects (requires --prune-oss)",
    )
    parser.add_argument(
        "--oss-env-file",
        default=DEFAULT_OSS_ENV_FILE,
        help=f"path to OSS credentials env file (default: {DEFAULT_OSS_ENV_FILE})",
    )
    parser.add_argument(
        "--oss-bucket",
        default=DEFAULT_OSS_BUCKET,
        help=f"Aliyun OSS bucket name (default: {DEFAULT_OSS_BUCKET})",
    )
    parser.add_argument(
        "--oss-region",
        default=DEFAULT_OSS_REGION,
        help=f"Aliyun OSS region id (default: {DEFAULT_OSS_REGION})",
    )
    parser.add_argument(
        "--oss-external",
        action="store_true",
        help="use the public OSS endpoint instead of the internal endpoint",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.keep < 1:
        parser.error("--keep must be >= 1")
    if args.oss_apply and not args.prune_oss:
        parser.error("--oss-apply requires --prune-oss")
    if args.skip_local and not args.prune_oss:
        parser.error("nothing to do: --skip-local set without --prune-oss")

    local_protected = ()  # type: Iterable[str]
    if not args.skip_local:
        local_plan = plan_local_prune(
            data_dir=args.data_dir,
            keep=args.keep,
            protect_versions=args.protect_version,
        )
        local_deleted, _ = execute_local_prune(local_plan, apply=args.apply)
        _print_local_report(local_plan, apply=args.apply, deleted=local_deleted)
        local_protected = local_plan.protected_versions

    if args.prune_oss:
        env = load_env(args.oss_env_file)
        ak = env.get("OSS_ACCESS_KEY_ID", "")
        sk = env.get("OSS_ACCESS_KEY_SECRET", "")
        if not ak or not sk:
            raise PruneError(
                f"OSS env file {args.oss_env_file} must define OSS_ACCESS_KEY_ID and OSS_ACCESS_KEY_SECRET"
            )
        suffix = "" if args.oss_external else "-internal"
        host = f"https://{args.oss_bucket}.{args.oss_region}{suffix}.aliyuncs.com"
        client = OssClient(ak, sk, args.oss_bucket, host)
        combined_protections = _dedupe_ordered(list(args.protect_version) + list(local_protected))
        oss_plan = plan_oss_prune(
            client=client,
            bucket=args.oss_bucket,
            region=args.oss_region,
            keep=args.keep,
            protect_versions=combined_protections,
        )
        oss_deleted, _ = execute_oss_prune(client, oss_plan, apply=args.oss_apply)
        _print_oss_report(oss_plan, apply=args.oss_apply, deleted=oss_deleted)

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PruneError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
