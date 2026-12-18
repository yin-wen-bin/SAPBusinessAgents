"""Offline declarative releases for implementations shipped by the platform."""
from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


# Only non-sensitive settings of an implementation shipped with the platform.
# Neither a local approval nor a declaration can load Python or add a capability.
PACKAGE_SETTINGS: dict[str, type[BaseModel]] = {}
MANAGED_PLUGIN_IDS = PACKAGE_SETTINGS.keys()
MAX_PACKAGE_BYTES = 65536
BUNDLED_ROOT = Path(__file__).resolve().parents[2] / "config" / "plugin-packages"
BUNDLED_RELEASES: dict[tuple[str, str], str] = {}


class PackageError(ValueError):
    def __init__(self, message: str, code: str = "plugin_package_invalid") -> None:
        super().__init__(message)
        self.code = code


class PluginPackage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["1.0"]
    plugin_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,62}$")
    version: str = Field(max_length=64, pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
    interface_version: Literal["1.0"]
    defaults: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_implementation(self) -> "PluginPackage":
        if self.plugin_id not in MANAGED_PLUGIN_IDS:
            raise ValueError("Package has no platform implementation")
        PACKAGE_SETTINGS[self.plugin_id].model_validate(self.defaults, strict=True)
        return self


class ApprovedRelease(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    plugin_id: str
    version: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Approvals(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[1]
    releases: list[ApprovedRelease]


def release_key(package: dict[str, Any]) -> tuple[str, str]:
    return package["plugin_id"], package["version"]


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _read_regular(path: Path, root: Path, limit: int) -> bytes:
    """Reject links, junctions and oversized files before reading trusted inputs."""
    resolved_root = root.resolve()
    if not path.resolve().is_relative_to(resolved_root):
        raise PackageError("Package path escapes its directory")
    current = path
    while True:
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PackageError("Package paths must not contain links or reparse points")
        if current == root:
            break
        current = current.parent
    if not path.is_file() or path.stat().st_size > limit:
        raise PackageError("Package is not a bounded regular file")
    content = path.read_bytes()
    if len(content) > limit:
        raise PackageError("Package is too large")
    return content


class PackageCatalog:
    def __init__(self, state_directory: Path) -> None:
        self.inbox = state_directory / "inbox"
        self.approval_path = state_directory / "approved-releases.json"

    def approvals(self) -> dict[tuple[str, str], str]:
        values = dict(BUNDLED_RELEASES)
        if not self.approval_path.exists():
            return values
        try:
            payload = _read_regular(self.approval_path, self.approval_path.parent, MAX_PACKAGE_BYTES)
            document = Approvals.model_validate_json(payload)
            for item in document.releases:
                key = (item.plugin_id, item.version)
                if item.plugin_id not in MANAGED_PLUGIN_IDS:
                    continue  # Inactive historical approvals grant no rights.
                if key in values and values[key] != item.sha256:
                    raise PackageError("Conflicting approved release", "plugin_version_conflict")
                values[key] = item.sha256
        except (OSError, ValueError) as exc:
            if isinstance(exc, PackageError):
                raise
            raise PackageError("The local release approval file is invalid", "plugin_approvals_invalid") from exc
        return values

    def validate(self, text: str, approvals: dict[tuple[str, str], str]) -> dict[str, Any]:
        try:
            raw = text.encode("utf-8")
            if len(raw) > MAX_PACKAGE_BYTES:
                raise PackageError("Package is too large")
            package = PluginPackage.model_validate_json(text)
            payload = package.model_dump(mode="json")
            digest = hashlib.sha256(raw).hexdigest()
            if approvals.get(release_key(payload)) != digest:
                raise PackageError("Package digest is not approved", "plugin_package_unapproved")
            return {"package": payload, "sha256": digest, "content": text}
        except (UnicodeError, ValueError) as exc:
            if isinstance(exc, PackageError):
                raise
            raise PackageError("Invalid plugin declaration or configuration") from exc

    def cached(self, record: Any, approvals: dict[tuple[str, str], str]) -> dict[str, Any]:
        if not isinstance(record, dict) or not isinstance(record.get("content"), str):
            raise PackageError("Invalid cached plugin release")
        verified = self.validate(record["content"], approvals)
        if record != verified:
            raise PackageError("Cached plugin release has changed", "plugin_package_tampered")
        return verified

    def scan(self, *, require_valid_approvals: bool = False) -> tuple[dict[tuple[str, str], dict[str, Any]], list[dict[str, str]]]:
        releases: dict[tuple[str, str], dict[str, Any]] = {}
        errors: list[dict[str, str]] = []
        observed: dict[tuple[str, str], str] = {}
        conflicts: set[tuple[str, str]] = set()
        try:
            approvals = self.approvals()
        except PackageError as exc:
            if require_valid_approvals:
                raise
            approvals = dict(BUNDLED_RELEASES)
            errors.append({"source": self.approval_path.name, "code": exc.code, "error": str(exc)})
        paths = [(BUNDLED_ROOT / plugin_id / f"{version}.json", BUNDLED_ROOT)
                 for plugin_id, version in BUNDLED_RELEASES]
        if self.inbox.is_dir():
            paths.extend((path, self.inbox) for path in sorted(self.inbox.glob("*.json")))
        for path, root in paths:
            try:
                text = _read_regular(path, root, MAX_PACKAGE_BYTES).decode("utf-8")
                document = json.loads(text)
                if isinstance(document, dict) and isinstance(document.get("plugin_id"), str) and isinstance(document.get("version"), str):
                    key = release_key(document)
                    checksum = hashlib.sha256(text.encode("utf-8")).hexdigest()
                    if key in conflicts or (key in observed and observed[key] != checksum):
                        conflicts.add(key)
                        releases.pop(key, None)
                        raise PackageError("Different content declares the same plugin version", "plugin_version_conflict")
                    observed[key] = checksum
                release = self.validate(text, approvals)
                key = release_key(release["package"])
                releases[key] = release
            except (OSError, UnicodeError, ValueError) as exc:
                errors.append({"source": path.name, "code": getattr(exc, "code", "plugin_package_invalid"),
                               "error": str(exc)})
        return releases, errors
