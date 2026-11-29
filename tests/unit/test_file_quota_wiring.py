"""The quota manager is the one byte-admission authority for writes."""

from __future__ import annotations

import threading

import pytest

from rescs.errors import QuotaExceededError
from rescs.quota import QuotaManager, StorageArea, build_policy
from rescs.repositories.memory import (
    InMemoryFileObjectRepository,
    InMemoryUploadSessionRepository,
)
from rescs.schemas.file_object import FileObjectCreate
from rescs.services.files import FileService
from rescs.services.uploads import UploadService
from rescs.storage.memory import MemoryObjectStore


def make_quota(limit: int = 1000, account: str = "alice") -> QuotaManager:
    policy = build_policy(
        [account],
        total_budget_bytes=limit,
        reserved_free_bytes=0,
        files_fraction=1.0,
        messages_fraction=0.0,
        ai_memory_fraction=0.0,
    )
    return QuotaManager(policy)


def make_service(quota: QuotaManager | None) -> tuple[FileService, InMemoryFileObjectRepository, MemoryObjectStore]:
    repo = InMemoryFileObjectRepository()
    store = MemoryObjectStore()
    return FileService(repo, store, quota=quota), repo, store


def payload(name: str = "a.bin", owner: str = "alice") -> FileObjectCreate:
    return FileObjectCreate(filename=name, owner=owner)


def create(service: FileService, data: bytes, name: str = "a.bin", owner: str = "alice"):
    return service.create(payload(name, owner), data)


def used(quota: QuotaManager, account: str = "alice") -> int:
    return quota.usage(account).get(StorageArea.USER_STORAGE)


def test_create_reserves_and_over_quota_is_refused() -> None:
    quota = make_quota()
    service, repo, store = make_service(quota)

    created = create(service, b"x" * 400)
    assert used(quota) == 400
    assert repo.count_by_owner("alice") == 1

    with pytest.raises(QuotaExceededError) as caught:
        create(service, b"y" * 700, name="b.bin")
    assert caught.value.details["limit"] == 1000
    assert caught.value.details["used"] == 400
    # Nothing was stored and usage is unchanged.
    assert used(quota) == 400
    assert repo.count_by_owner("alice") == 1
    assert store.exists(created.storage_path)


def test_failed_store_write_rolls_back_the_reservation() -> None:
    quota = make_quota()
    service, repo, _ = make_service(quota)

    class BrokenStore(MemoryObjectStore):
        def put(self, key: str, data: bytes) -> None:
            raise RuntimeError("disk full")

    broken = FileService(repo, BrokenStore(), quota=quota)
    with pytest.raises(RuntimeError):
        create(broken, b"x" * 300)
    assert used(quota) == 0
    assert repo.count_by_owner("alice") == 0

    # The quota is still usable afterwards.
    create(service, b"x" * 300)
    assert used(quota) == 300


def test_delete_releases_and_restore_requires_capacity() -> None:
    quota = make_quota()
    service, _, _ = make_service(quota)
    first = create(service, b"a" * 600)

    service.delete(first.id)
    assert used(quota) == 0

    create(service, b"b" * 600, name="b.bin")
    assert used(quota) == 600

    with pytest.raises(QuotaExceededError):
        service.restore(first.id)
    assert used(quota) == 600


def test_purge_releases_only_counted_rows() -> None:
    quota = make_quota()
    service, _, _ = make_service(quota)
    first = create(service, b"a" * 600)
    assert used(quota) == 600

    service.purge(first.id)
    assert used(quota) == 0


def test_concurrent_creates_never_exceed_the_limit() -> None:
    quota = make_quota(limit=1000)
    service, repo, _ = make_service(quota)
    successes: list[str] = []
    failures: list[Exception] = []
    guard = threading.Lock()

    def worker(index: int) -> None:
        try:
            created = create(service, b"z" * 300, name=f"f{index}.bin")
            with guard:
                successes.append(created.id)
        except Exception as exc:  # noqa: BLE001 - asserted below
            with guard:
                failures.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(successes) == 3
    assert len(failures) == 7
    assert all(isinstance(exc, QuotaExceededError) for exc in failures)
    assert used(quota) == 900
    assert repo.count_by_owner("alice") == 3


def test_upload_finalize_uses_the_same_quota() -> None:
    quota = make_quota(limit=1000)
    repo = InMemoryFileObjectRepository()
    store = MemoryObjectStore()
    uploads = UploadService(
        InMemoryUploadSessionRepository(), repo, store, quota=quota
    )

    session = uploads.create(
        owner="alice",
        filename="big.bin",
        total_size=900,
        chunk_size=64 * 1024,
    )
    uploads.put_chunk(session.id, 0, b"u" * 900)
    created = uploads.finalize(session.id)
    assert created.size == 900
    assert used(quota) == 900

    second = uploads.create(
        owner="alice",
        filename="more.bin",
        total_size=200,
        chunk_size=64 * 1024,
    )
    uploads.put_chunk(second.id, 0, b"v" * 200)
    with pytest.raises(QuotaExceededError):
        uploads.finalize(second.id)
    assert used(quota) == 900
    assert not store.exists(second.id)
