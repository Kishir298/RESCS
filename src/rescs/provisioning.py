"""Idempotent per-account storage provisioning.

When a C.O.R.E. account becomes active, RESCS provisions three logical areas:

* ``user_storage`` — user files,
* ``chat_logs`` — inter-device chat logs,
* ``ai_memory`` — AI chat logs and structured memory.

(The brief mentions four areas but names three; a fourth is deliberately not
invented.  Logical folders are used, and the API/UI presents them as these
three namespaces.)

Provisioning is idempotent: calling it again returns the existing account and
completes any missing area.  A failure raises :class:`ProvisioningError`; it
never reports success for an account that is not fully created.  Existing data
is never deleted or overwritten.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .quota import AREAS, StorageArea

MANIFEST_NAME = "provision.json"
MANIFEST_VERSION = 1
_ACCOUNT_ID = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class ProvisioningError(Exception):
    """Provisioning failed; the account is not ready."""


@dataclass(frozen=True)
class ProvisionedAccount:
    account_id: str
    root: Path
    areas: dict[str, str]
    created: bool
    repaired: bool = False

    def to_dict(self) -> dict:
        return {
            "account_id": self.account_id,
            "root": str(self.root),
            "areas": dict(self.areas),
            "created": self.created,
            "repaired": self.repaired,
            "status": "ready",
        }


def _safe_account(account_id: str) -> str:
    if not isinstance(account_id, str) or not _ACCOUNT_ID.match(account_id):
        raise ProvisioningError("account id must be 1-64 characters of [A-Za-z0-9_.-]")
    if account_id in (".", ".."):
        raise ProvisioningError("invalid account id")
    return account_id


class StorageProvisioner:
    """Create and repair per-account storage areas."""

    def __init__(self, base_dir: str | os.PathLike[str]) -> None:
        self.base = Path(base_dir)

    def _account_root(self, account_id: str) -> Path:
        root = (self.base / "accounts" / account_id).resolve()
        base = self.base.resolve()
        try:
            common = os.path.commonpath([os.path.normcase(str(base)), os.path.normcase(str(root))])
        except ValueError as exc:
            raise ProvisioningError("account path escapes the storage root") from exc
        if common != os.path.normcase(str(base)):
            raise ProvisioningError("account path escapes the storage root")
        return root

    def provision(self, account_id: str) -> ProvisionedAccount:
        account = _safe_account(account_id)
        root = self._account_root(account)
        manifest_path = root / MANIFEST_NAME
        existed = root.is_dir() and manifest_path.is_file()
        created = not root.exists()
        repaired = False
        try:
            root.mkdir(parents=True, exist_ok=True)
            if os.name == "posix":
                _chmod(root, 0o700)
            areas: dict[str, str] = {}
            for area in AREAS:
                directory = root / area.value
                if not directory.is_dir():
                    directory.mkdir(parents=True, exist_ok=True)
                    repaired = repaired or existed
                if os.name == "posix":
                    _chmod(directory, 0o700)
                areas[area.value] = str(directory)
            manifest = {
                "schema_version": MANIFEST_VERSION,
                "account_id": account,
                "areas": [area.value for area in AREAS],
                "created_at": _existing_created_at(manifest_path) or time.time(),
                "updated_at": time.time(),
                "state": "ready",
            }
            _write_manifest(manifest_path, manifest)
        except OSError as exc:
            raise ProvisioningError(
                f"could not provision storage for account {account!r}: {exc}"
            ) from exc
        # Verify the result instead of assuming success.
        for area in AREAS:
            if not (root / area.value).is_dir():
                raise ProvisioningError(
                    f"provisioning check failed: {area.value} is missing"
                )
        if not manifest_path.is_file():
            raise ProvisioningError("provisioning check failed: manifest is missing")
        return ProvisionedAccount(
            account_id=account,
            root=root,
            areas=areas,
            created=created,
            repaired=repaired,
        )

    def is_provisioned(self, account_id: str) -> bool:
        try:
            account = _safe_account(account_id)
        except ProvisioningError:
            return False
        root = self._account_root(account)
        manifest_path = root / MANIFEST_NAME
        if not manifest_path.is_file():
            return False
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict) or data.get("state") != "ready":
            return False
        return all((root / area.value).is_dir() for area in AREAS)

    def provision_all(self, account_ids: list[str]) -> dict[str, ProvisionedAccount]:
        """Provision several accounts; independent retries are caller-driven."""
        return {account: self.provision(account) for account in account_ids}


def _chmod(path: Path, mode: int) -> None:
    try:
        path.chmod(mode)
    except OSError:
        pass


def _existing_created_at(manifest_path: Path) -> float | None:
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get("created_at") if isinstance(data, dict) else None
    return float(value) if isinstance(value, (int, float)) else None


def _write_manifest(path: Path, payload: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


__all__ = [
    "MANIFEST_NAME",
    "MANIFEST_VERSION",
    "ProvisionedAccount",
    "ProvisioningError",
    "StorageArea",
    "StorageProvisioner",
]
