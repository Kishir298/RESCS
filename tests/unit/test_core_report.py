"""RESCS capacity reporting is authenticated and never silently zeroes I/O."""

from __future__ import annotations

import json

import pytest

from rescs.core_report import CoreReporter, CoreReportError
from rescs.quota import QuotaManager, build_policy


class FakeResponse:
    def __init__(self, status: int = 202) -> None:
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return False


def make_quota() -> QuotaManager:
    policy = build_policy(["alice"], total_budget_bytes=1000, reserved_free_bytes=100)
    return QuotaManager(policy)


def test_payload_uses_the_quota_report_and_null_io() -> None:
    reporter = CoreReporter(make_quota(), "https://core.example", "k" * 32)
    body = reporter.payload()
    assert body["schema_version"] == 1
    assert body["capacity"]["available_bytes"] == 900
    assert body["io"]["read_latency_ms"] is None
    assert body["io"]["measured"] is False


def test_send_authenticates_and_posts_the_versioned_document() -> None:
    seen: dict = {}

    def transport(request, timeout):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        seen["content"] = request.get_header("Content-type")
        seen["body"] = json.loads(request.data)
        return FakeResponse(202)

    reporter = CoreReporter(
        make_quota(), "https://core.example/", "k" * 32, transport=transport
    )
    assert reporter.send() is True
    assert seen["url"] == "https://core.example/api/internal/rescs/report"
    assert seen["auth"] == "Bearer " + "k" * 32
    assert seen["content"] == "application/json"
    assert seen["body"]["units"]["gb"] == 1024**3
    assert reporter.last_error is None
    assert reporter.last_sent is not None


def test_rejected_report_is_a_soft_failure(caplog) -> None:
    reporter = CoreReporter(
        make_quota(), "https://core.example", "k" * 32,
        transport=lambda request, timeout: FakeResponse(403),
    )
    assert reporter.send() is False
    assert "HTTP 403" in (reporter.last_error or "")


def test_missing_configuration_is_an_error() -> None:
    reporter = CoreReporter(make_quota(), "", "")
    with pytest.raises(CoreReportError):
        reporter.send()


def test_start_requires_a_sane_interval() -> None:
    reporter = CoreReporter(make_quota(), "https://core.example", "k" * 32)
    with pytest.raises(ValueError):
        reporter.start(1)
