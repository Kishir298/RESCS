"""Authoritative per-account storage quota policy.

Units
=====
Every quantity in this module is **bytes**.  ``GB`` means 1024**3 bytes
(GiB); the API and UI must display that unit explicitly.  Latency/throughput
reporting is separate and uses seconds / bytes-per-second.

Logical areas
=============
The completion brief says "four areas" but names only three.  RESCS implements
the three named areas and documents the discrepancy rather than inventing a
fourth:

1. ``user_storage`` — user files.
2. ``chat_logs`` — inter-device chat logs.
3. ``ai_memory`` — AI chat logs and structured memory.

Policy
======
* A configurable total storage budget minus reserved free-space headroom.
* Equal default shares over active eligible accounts.
* Explicit administrator overrides (bytes per area), applied before the
  remaining budget is split.
* Separate limits for files, messages and AI memory.
* AI-memory cap: 20 GB per user normally, 15 GB when five or more accounts are
  active, further bounded by the account's available share.
* A shrinking quota never deletes data.  Over-quota accounts are reported and
  may not grow; they can still delete or shrink.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Mapping

BYTES_PER_GB = 1024**3
DEFAULT_TOTAL_BUDGET_GB = 200
DEFAULT_RESERVED_FREE_GB = 20

AI_MEMORY_CAP_GB = 20
AI_MEMORY_CAP_REDUCED_GB = 15
AI_MEMORY_REDUCTION_THRESHOLD = 5


class StorageArea(str, Enum):
    USER_STORAGE = "user_storage"
    CHAT_LOGS = "chat_logs"
    AI_MEMORY = "ai_memory"

    @property
    def label(self) -> str:
        return {
            StorageArea.USER_STORAGE: "User storage",
            StorageArea.CHAT_LOGS: "Inter-device chat logs",
            StorageArea.AI_MEMORY: "AI chat logs and structured memory",
        }[self]


AREAS = (
    StorageArea.USER_STORAGE,
    StorageArea.CHAT_LOGS,
    StorageArea.AI_MEMORY,
)


class QuotaStatus(str, Enum):
    OK = "ok"
    NEAR_LIMIT = "near_limit"
    OVER_QUOTA = "over_quota"


class QuotaExceeded(Exception):
    """A growth request would exceed an account's quota."""

    def __init__(self, account: str, area: StorageArea, message: str, details: dict):
        self.account = account
        self.area = area
        self.details = details
        super().__init__(message)


@dataclass(frozen=True)
class AreaLimits:
    user_storage: int
    chat_logs: int
    ai_memory: int

    def get(self, area: StorageArea) -> int:
        return getattr(self, area.value)

    @property
    def total(self) -> int:
        return self.user_storage + self.chat_logs + self.ai_memory


@dataclass(frozen=True)
class QuotaOverride:
    """Explicit administrator limits for one account (bytes per area)."""

    user_storage: int | None = None
    chat_logs: int | None = None
    ai_memory: int | None = None

    def get(self, area: StorageArea) -> int | None:
        return getattr(self, area.value)

    @property
    def any(self) -> bool:
        return any(value is not None for value in (
            self.user_storage, self.chat_logs, self.ai_memory
        ))


@dataclass(frozen=True)
class QuotaPolicy:
    """The inputs to allocation.  Immutable; rebuild when accounts change."""

    total_budget_bytes: int = DEFAULT_TOTAL_BUDGET_GB * BYTES_PER_GB
    reserved_free_bytes: int = DEFAULT_RESERVED_FREE_GB * BYTES_PER_GB
    active_accounts: tuple[str, ...] = ()
    overrides: Mapping[str, QuotaOverride] = field(default_factory=dict)
    files_fraction: float = 0.6
    messages_fraction: float = 0.1
    ai_memory_fraction: float = 0.3

    def __post_init__(self) -> None:
        if self.total_budget_bytes < 0:
            raise ValueError("total_budget_bytes must be >= 0")
        if self.reserved_free_bytes < 0:
            raise ValueError("reserved_free_bytes must be >= 0")
        if self.reserved_free_bytes > self.total_budget_bytes:
            raise ValueError("reserved headroom cannot exceed the total budget")
        fractions = (
            self.files_fraction, self.messages_fraction, self.ai_memory_fraction
        )
        if any(value < 0 for value in fractions):
            raise ValueError("area fractions must be >= 0")
        if sum(fractions) > 1.0 + 1e-9:
            raise ValueError("area fractions must not exceed 1.0 in total")

    @property
    def available_bytes(self) -> int:
        return max(0, self.total_budget_bytes - self.reserved_free_bytes)

    @property
    def account_count(self) -> int:
        return len(self.active_accounts)

    @property
    def ai_memory_cap_bytes(self) -> int:
        gb = (
            AI_MEMORY_CAP_REDUCED_GB
            if self.account_count >= AI_MEMORY_REDUCTION_THRESHOLD
            else AI_MEMORY_CAP_GB
        )
        return gb * BYTES_PER_GB

    def limits_for(self, account: str) -> AreaLimits:
        """Allocate limits for ``account`` from the shared budget."""
        return self.allocate().limits[account]

    def allocate(self) -> Allocation:
        accounts = tuple(dict.fromkeys(self.active_accounts))
        if not accounts:
            return Allocation(policy=self, limits={}, share_bytes=0)
        override_total = sum(
            sum(
                value
                for value in (
                    self.overrides[account].get(area) for area in AREAS
                )
                if value is not None
            )
            for account in accounts
            if account in self.overrides
        )
        # Overrides are honoured up to the available budget; they are reported
        # when clamped rather than silently over-committing the host.
        clamped = override_total > self.available_bytes
        remaining = max(0, self.available_bytes - min(override_total, self.available_bytes))
        plain = [account for account in accounts if account not in self.overrides]
        share = remaining // len(plain) if plain else 0
        limits: dict[str, AreaLimits] = {}
        for account in accounts:
            override = self.overrides.get(account)
            if override is not None and override.any:
                limits[account] = AreaLimits(
                    user_storage=(
                        override.user_storage
                        if override.user_storage is not None
                        else int(share * self.files_fraction)
                    ),
                    chat_logs=(
                        override.chat_logs
                        if override.chat_logs is not None
                        else int(share * self.messages_fraction)
                    ),
                    ai_memory=(
                        override.ai_memory
                        if override.ai_memory is not None
                        else min(self.ai_memory_cap_bytes, int(share * self.ai_memory_fraction))
                    ),
                )
            else:
                ai_share = min(
                    self.ai_memory_cap_bytes, int(share * self.ai_memory_fraction)
                )
                limits[account] = AreaLimits(
                    user_storage=int(share * self.files_fraction),
                    chat_logs=int(share * self.messages_fraction),
                    ai_memory=ai_share,
                )
        return Allocation(
            policy=self,
            limits=limits,
            share_bytes=share,
            override_clamped=clamped,
        )


@dataclass(frozen=True)
class Allocation:
    policy: QuotaPolicy
    limits: dict[str, AreaLimits]
    share_bytes: int
    override_clamped: bool = False

    @property
    def allocated_bytes(self) -> int:
        return sum(item.total for item in self.limits.values())

    @property
    def unreserved_remaining_bytes(self) -> int:
        return max(0, self.policy.available_bytes - self.allocated_bytes)

    def to_report(self) -> dict:
        return {
            "units": {"bytes": 1, "gb": BYTES_PER_GB},
            "total_budget_bytes": self.policy.total_budget_bytes,
            "reserved_free_bytes": self.policy.reserved_free_bytes,
            "available_bytes": self.policy.available_bytes,
            "active_accounts": list(self.policy.active_accounts),
            "per_account_share_bytes": self.share_bytes,
            "ai_memory_cap_bytes": self.policy.ai_memory_cap_bytes,
            "override_clamped": self.override_clamped,
            "allocated_bytes": self.allocated_bytes,
            "unreserved_remaining_bytes": self.unreserved_remaining_bytes,
            "accounts": {
                account: {
                    "user_storage": limits.user_storage,
                    "chat_logs": limits.chat_logs,
                    "ai_memory": limits.ai_memory,
                }
                for account, limits in self.limits.items()
            },
        }


@dataclass
class AccountUsage:
    account: str
    user_storage: int = 0
    chat_logs: int = 0
    ai_memory: int = 0

    def get(self, area: StorageArea) -> int:
        return getattr(self, area.value)

    def set(self, area: StorageArea, value: int) -> None:
        if value < 0:
            raise ValueError("usage cannot be negative")
        setattr(self, area.value, value)


@dataclass(frozen=True)
class QuotaReport:
    account: str
    limits: AreaLimits
    usage: AccountUsage
    status: dict[str, str]
    over_limits: tuple[str, ...]

    @property
    def overall(self) -> QuotaStatus:
        if self.over_limits:
            return QuotaStatus.OVER_QUOTA
        if any(status == QuotaStatus.NEAR_LIMIT.value for status in self.status.values()):
            return QuotaStatus.NEAR_LIMIT
        return QuotaStatus.OK

    def to_dict(self) -> dict:
        return {
            "account": self.account,
            "units": "bytes",
            "limits": {
                "user_storage": self.limits.user_storage,
                "chat_logs": self.limits.chat_logs,
                "ai_memory": self.limits.ai_memory,
            },
            "usage": {
                "user_storage": self.usage.user_storage,
                "chat_logs": self.usage.chat_logs,
                "ai_memory": self.usage.ai_memory,
            },
            "status": dict(self.status),
            "overall": self.overall.value,
            "over_limits": list(self.over_limits),
            "deletion_allowed": True,
            "growth_allowed": not self.over_limits,
        }


NEAR_LIMIT_RATIO = 0.9


class QuotaManager:
    """Thread-safe quota accounting and growth admission.

    A single lock serialises check-and-commit so concurrent uploads and
    memory synchronisation cannot both slip past the same limit.  Usage is
    per account and per area; a write is admitted only when it fits.  A
    deletion (or any shrink) is always admitted, and shrinking never removes
    data.
    """

    def __init__(
        self,
        policy: QuotaPolicy,
        *,
        usage: Mapping[str, AccountUsage] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._policy = policy
        self._usage: dict[str, AccountUsage] = {
            account: AccountUsage(account=account) for account in policy.active_accounts
        }
        for account, record in (usage or {}).items():
            self._usage[account] = AccountUsage(
                account=account,
                user_storage=record.user_storage,
                chat_logs=record.chat_logs,
                ai_memory=record.ai_memory,
            )
        self._allocation = policy.allocate()

    # -- policy ------------------------------------------------------------

    @property
    def policy(self) -> QuotaPolicy:
        with self._lock:
            return self._policy

    @property
    def allocation(self) -> Allocation:
        with self._lock:
            return self._allocation

    def refresh(self, policy: QuotaPolicy) -> None:
        """Adopt a new policy without deleting data or usage records."""
        with self._lock:
            self._policy = policy
            self._allocation = policy.allocate()
            for account in policy.active_accounts:
                self._usage.setdefault(account, AccountUsage(account=account))

    # -- usage -------------------------------------------------------------

    def usage(self, account: str) -> AccountUsage:
        with self._lock:
            return self._usage.setdefault(account, AccountUsage(account=account))

    def set_usage(self, account: str, area: StorageArea, value: int) -> None:
        with self._lock:
            self.usage(account).set(area, value)

    def _limits(self, account: str) -> AreaLimits:
        limits = self._allocation.limits.get(account)
        if limits is None:
            raise KeyError(f"account {account!r} is not active or has no allocation")
        return limits

    def check_growth(self, account: str, area: StorageArea, additional_bytes: int) -> None:
        """Raise :class:`QuotaExceeded` unless the growth fits."""
        if additional_bytes < 0:
            raise ValueError("additional_bytes must be >= 0")
        if additional_bytes == 0:
            return
        with self._lock:
            limits = self._limits(account)
            used = self.usage(account).get(area)
            limit = limits.get(area)
            if used + additional_bytes > limit:
                raise QuotaExceeded(
                    account,
                    area,
                    f"{area.label} quota exceeded for {account!r}",
                    {
                        "account": account,
                        "area": area.value,
                        "used": used,
                        "requested": additional_bytes,
                        "limit": limit,
                    },
                )

    def reserve(self, account: str, area: StorageArea, additional_bytes: int) -> None:
        """Atomically check and commit growth."""
        with self._lock:
            self.check_growth(account, area, additional_bytes)
            record = self.usage(account)
            record.set(area, record.get(area) + additional_bytes)

    def release(self, account: str, area: StorageArea, freed_bytes: int) -> None:
        """Record a shrink/deletion; never blocks and never deletes data."""
        if freed_bytes < 0:
            raise ValueError("freed_bytes must be >= 0")
        with self._lock:
            record = self.usage(account)
            record.set(area, max(0, record.get(area) - freed_bytes))

    def status(self, account: str) -> QuotaReport:
        with self._lock:
            limits = self._limits(account)
            record = self.usage(account)
            statuses: dict[str, str] = {}
            over: list[str] = []
            for area in AREAS:
                limit = limits.get(area)
                used = record.get(area)
                if limit <= 0:
                    statuses[area.value] = (
                        QuotaStatus.OVER_QUOTA.value if used > 0 else QuotaStatus.OK.value
                    )
                elif used > limit:
                    statuses[area.value] = QuotaStatus.OVER_QUOTA.value
                    over.append(area.value)
                elif used >= int(limit * NEAR_LIMIT_RATIO):
                    statuses[area.value] = QuotaStatus.NEAR_LIMIT.value
                else:
                    statuses[area.value] = QuotaStatus.OK.value
            if any(value == QuotaStatus.OVER_QUOTA.value for value in statuses.values()):
                over = [area.value for area in AREAS
                        if statuses[area.value] == QuotaStatus.OVER_QUOTA.value]
            return QuotaReport(
                account=account,
                limits=limits,
                usage=AccountUsage(
                    account=record.account,
                    user_storage=record.user_storage,
                    chat_logs=record.chat_logs,
                    ai_memory=record.ai_memory,
                ),
                status=statuses,
                over_limits=tuple(over),
            )

    def report_to_core(self, *, io_metrics: Mapping[str, float] | None = None) -> dict:
        """Capacity + usage report for C.O.R.E.

        ``io_metrics`` values are included only when actually measured;
        unavailable measurements are reported as ``None``, never as zero.
        """
        with self._lock:
            allocation = self._allocation
            accounts = {
                account: self.status(account).to_dict()
                for account in allocation.limits
            }
        return {
            "schema_version": 1,
            "units": {"bytes": 1, "gb": BYTES_PER_GB, "seconds": 1},
            "capacity": {
                "total_budget_bytes": allocation.policy.total_budget_bytes,
                "reserved_free_bytes": allocation.policy.reserved_free_bytes,
                "available_bytes": allocation.policy.available_bytes,
                "allocated_bytes": allocation.allocated_bytes,
                "unreserved_remaining_bytes": allocation.unreserved_remaining_bytes,
            },
            "ai_memory_cap_bytes": allocation.policy.ai_memory_cap_bytes,
            "active_accounts": len(allocation.policy.active_accounts),
            "accounts": accounts,
            "io": {
                "read_latency_ms": None if not io_metrics else io_metrics.get("read_latency_ms"),
                "write_latency_ms": None if not io_metrics else io_metrics.get("write_latency_ms"),
                "throughput_bytes_per_second": (
                    None if not io_metrics else io_metrics.get("throughput_bytes_per_second")
                ),
                "measured": bool(io_metrics),
            },
        }


def build_policy(
    active_accounts: Iterable[str],
    *,
    total_budget_bytes: int = DEFAULT_TOTAL_BUDGET_GB * BYTES_PER_GB,
    reserved_free_bytes: int = DEFAULT_RESERVED_FREE_GB * BYTES_PER_GB,
    overrides: Mapping[str, QuotaOverride] | None = None,
    files_fraction: float = 0.6,
    messages_fraction: float = 0.1,
    ai_memory_fraction: float = 0.3,
) -> QuotaPolicy:
    return QuotaPolicy(
        total_budget_bytes=total_budget_bytes,
        reserved_free_bytes=reserved_free_bytes,
        active_accounts=tuple(active_accounts),
        overrides=dict(overrides or {}),
        files_fraction=files_fraction,
        messages_fraction=messages_fraction,
        ai_memory_fraction=ai_memory_fraction,
    )


__all__ = [
    "AREAS",
    "AI_MEMORY_CAP_GB",
    "AI_MEMORY_CAP_REDUCED_GB",
    "AI_MEMORY_REDUCTION_THRESHOLD",
    "AccountUsage",
    "Allocation",
    "AreaLimits",
    "BYTES_PER_GB",
    "DEFAULT_RESERVED_FREE_GB",
    "DEFAULT_TOTAL_BUDGET_GB",
    "QuotaExceeded",
    "QuotaManager",
    "QuotaOverride",
    "QuotaPolicy",
    "QuotaReport",
    "QuotaStatus",
    "StorageArea",
    "build_policy",
]
