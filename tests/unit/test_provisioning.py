from __future__ import annotations

import json

import pytest

from rescs.provisioning import (
    MANIFEST_NAME,
    ProvisioningError,
    StorageProvisioner,
)
from rescs.quota import AREAS


def test_provision_creates_three_areas_idempotently(tmp_path):
    provisioner = StorageProvisioner(tmp_path)
    first = provisioner.provision("acct-1")
    assert first.created is True
    assert set(first.areas) == {area.value for area in AREAS}
    for area in AREAS:
        assert (first.root / area.value).is_dir()
    manifest = json.loads((first.root / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest["state"] == "ready"
    assert manifest["schema_version"] == 1

    second = provisioner.provision("acct-1")
    assert second.created is False
    assert provisioner.is_provisioned("acct-1") is True


def test_provision_repairs_missing_area_without_touching_data(tmp_path):
    provisioner = StorageProvisioner(tmp_path)
    account = provisioner.provision("acct-1")
    payload = account.root / "user_storage" / "keep.txt"
    payload.write_text("keep me", encoding="utf-8")
    (account.root / "chat_logs").rmdir()

    repaired = provisioner.provision("acct-1")
    assert repaired.repaired is True
    assert (account.root / "chat_logs").is_dir()
    assert payload.read_text(encoding="utf-8") == "keep me"


def test_account_paths_cannot_escape_the_root(tmp_path):
    provisioner = StorageProvisioner(tmp_path)
    for bad in ("../escape", "a/b", "..", "", "space id", "x" * 65):
        with pytest.raises(ProvisioningError):
            provisioner.provision(bad)
    assert not (tmp_path.parent / "escape").exists()


def test_failure_is_reported_and_retryable(tmp_path):
    blocker = tmp_path / "accounts"
    blocker.write_text("not a directory", encoding="utf-8")
    provisioner = StorageProvisioner(tmp_path)
    with pytest.raises(ProvisioningError):
        provisioner.provision("acct-1")
    assert provisioner.is_provisioned("acct-1") is False

    blocker.unlink()
    account = provisioner.provision("acct-1")
    assert account.created is True
    assert provisioner.is_provisioned("acct-1") is True


def test_is_provisioned_rejects_corrupt_manifest(tmp_path):
    provisioner = StorageProvisioner(tmp_path)
    account = provisioner.provision("acct-1")
    (account.root / MANIFEST_NAME).write_text("{bad", encoding="utf-8")
    assert provisioner.is_provisioned("acct-1") is False


def test_provision_all_is_independent(tmp_path):
    provisioner = StorageProvisioner(tmp_path)
    result = provisioner.provision_all(["a", "b"])
    assert set(result) == {"a", "b"}
    assert all(provisioner.is_provisioned(name) for name in ("a", "b"))
