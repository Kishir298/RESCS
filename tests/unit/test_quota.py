from __future__ import annotations

import threading

import pytest

from rescs.quota import (
    AI_MEMORY_CAP_GB,
    BYTES_PER_GB,
    QuotaExceeded,
    QuotaManager,
    QuotaOverride,
    QuotaStatus,
    StorageArea,
    build_policy,
)


def _policy(accounts=4, *, budget_gb=1000, reserved_gb=0, overrides=None):
    return build_policy(
        [f"user-{index}" for index in range(accounts)],
        total_budget_bytes=budget_gb * BYTES_PER_GB,
        reserved_free_bytes=reserved_gb * BYTES_PER_GB,
        overrides=overrides,
    )


def test_gb_is_binary_and_documented():
    assert BYTES_PER_GB == 1024**3
    report = _policy().allocate().to_report()
    assert report["units"]["gb"] == BYTES_PER_GB


def test_equal_default_shares_after_reserved_headroom():
    policy = _policy(accounts=4, budget_gb=100, reserved_gb=20)
    allocation = policy.allocate()
    assert policy.available_bytes == 80 * BYTES_PER_GB
    limits = allocation.limits["user-0"]
    assert limits.total == 20 * BYTES_PER_GB
    assert allocation.unreserved_remaining_bytes == 0


def test_ai_memory_cap_reduces_at_five_active_users():
    four = _policy(accounts=4)
    five = _policy(accounts=5)
    assert four.ai_memory_cap_bytes == AI_MEMORY_CAP_GB * BYTES_PER_GB
    assert five.ai_memory_cap_bytes == 15 * BYTES_PER_GB
    assert four.limits_for("user-0").ai_memory == 20 * BYTES_PER_GB
    assert five.limits_for("user-0").ai_memory == 15 * BYTES_PER_GB


def test_ai_cap_is_bounded_by_available_budget():
    policy = build_policy(
        ["a", "b"], total_budget_bytes=10 * BYTES_PER_GB, reserved_free_bytes=0
    )
    # share=5GB, ai fraction 0.3 -> 1.5GB (much lower than the 20GB cap)
    assert policy.limits_for("a").ai_memory == int(5 * BYTES_PER_GB * 0.3)


def test_explicit_override_is_honoured_and_removed_from_the_pool():
    allocation = _policy(
        accounts=4,
        overrides={"user-0": QuotaOverride(user_storage=100 * BYTES_PER_GB)},
    ).allocate()
    assert allocation.limits["user-0"].user_storage == 100 * BYTES_PER_GB
    # 1000 - 100 override = 900 over the remaining 3 accounts
    assert allocation.share_bytes == 300 * BYTES_PER_GB
    assert allocation.override_clamped is False


def test_override_clamping_is_reported_not_silent():
    allocation = build_policy(
        ["a", "b"],
        total_budget_bytes=10 * BYTES_PER_GB,
        reserved_free_bytes=0,
        overrides={"a": QuotaOverride(user_storage=50 * BYTES_PER_GB)},
    ).allocate()
    assert allocation.override_clamped is True
    # 'a' keeps its explicit limit; the pool is exhausted for 'b'.
    assert allocation.limits["a"].user_storage == 50 * BYTES_PER_GB
    assert allocation.limits["b"].user_storage == 0


def test_growth_is_admitted_only_when_it_fits():
    manager = QuotaManager(_policy(accounts=4))
    limit = manager.allocation.limits["user-0"].chat_logs
    manager.check_growth("user-0", StorageArea.CHAT_LOGS, limit)
    with pytest.raises(QuotaExceeded):
        manager.check_growth("user-0", StorageArea.CHAT_LOGS, limit + 1)


def test_concurrent_reservations_never_exceed_the_limit():
    manager = QuotaManager(_policy(accounts=4))
    area = StorageArea.USER_STORAGE
    limit = manager.allocation.limits["user-0"].user_storage
    unit = limit // 10
    successes = []
    failures = []

    def worker():
        try:
            manager.reserve("user-0", area, unit)
            successes.append(1)
        except QuotaExceeded:
            failures.append(1)

    threads = [threading.Thread(target=worker) for _ in range(30)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(successes) == 10
    assert manager.usage("user-0").user_storage == 10 * unit


def test_over_quota_blocks_growth_but_allows_shrinking():
    manager = QuotaManager(_policy(accounts=4))
    area = StorageArea.USER_STORAGE
    limit = manager.allocation.limits["user-0"].user_storage
    manager.set_usage("user-0", area, limit + 1)
    report = manager.status("user-0")
    assert report.overall is QuotaStatus.OVER_QUOTA
    assert "user_storage" in report.over_limits
    assert report.to_dict()["growth_allowed"] is False
    assert report.to_dict()["deletion_allowed"] is True
    with pytest.raises(QuotaExceeded):
        manager.check_growth("user-0", area, 1)
    manager.release("user-0", area, 1)
    assert manager.usage("user-0").user_storage == limit


def test_shrinking_policy_never_deletes_usage_and_reports_over_quota():
    manager = QuotaManager(_policy(accounts=4, budget_gb=1000))
    area = StorageArea.AI_MEMORY
    old_limit = manager.allocation.limits["user-0"].ai_memory
    manager.set_usage("user-0", area, old_limit)
    manager.refresh(_policy(accounts=5, budget_gb=1000))
    assert manager.usage("user-0").ai_memory == old_limit
    assert manager.status("user-0").overall is QuotaStatus.OVER_QUOTA


def test_near_limit_status():
    manager = QuotaManager(_policy(accounts=1))
    area = StorageArea.USER_STORAGE
    limit = manager.allocation.limits["user-0"].user_storage
    manager.set_usage("user-0", area, int(limit * 0.95))
    assert manager.status("user-0").status[area.value] == QuotaStatus.NEAR_LIMIT.value


def test_core_report_distinguishes_unavailable_io_from_zero():
    manager = QuotaManager(_policy(accounts=1))
    report = manager.report_to_core()
    assert report["io"]["measured"] is False
    assert report["io"]["read_latency_ms"] is None
    assert report["io"]["write_latency_ms"] is None
    measured = manager.report_to_core(io_metrics={"read_latency_ms": 2.5})
    assert measured["io"]["read_latency_ms"] == 2.5
    assert measured["io"]["throughput_bytes_per_second"] is None
    assert measured["units"]["bytes"] == 1


def test_invalid_fractions_rejected():
    with pytest.raises(ValueError):
        build_policy([], files_fraction=0.9, messages_fraction=0.9)


def test_unknown_account_has_no_allocation():
    manager = QuotaManager(_policy(accounts=1))
    with pytest.raises(KeyError):
        manager.check_growth("stranger", StorageArea.USER_STORAGE, 1)
