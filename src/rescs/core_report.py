"""Push capacity and usage reports to C.O.R.E.

RESCS remains the source of truth for storage accounting.  CORE stores the
latest snapshot for the owner-facing security/quota surfaces; it never derives
quota itself.  Reports are authenticated service-to-service with the shared
RESCS key and are additive, versioned documents.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from rescs.logging import get_logger
from rescs.quota import QuotaManager

logger = get_logger(__name__)

REPORT_PATH = "/api/internal/rescs/report"
MIN_INTERVAL_SECONDS = 5


class CoreReportError(RuntimeError):
    """CORE rejected the report or could not be reached."""


class CoreReporter:
    """Serialise and deliver :meth:`QuotaManager.report_to_core` payloads."""

    def __init__(
        self,
        quota: QuotaManager,
        base_url: str,
        key: str,
        *,
        timeout: float = 5.0,
        transport: Callable[[urllib.request.Request, float], Any] | None = None,
    ) -> None:
        self._quota = quota
        self._base_url = base_url.rstrip("/")
        self._key = key
        self._timeout = timeout
        self._transport = transport or self._urlopen
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_sent: dict | None = None
        self.last_error: str | None = None

    @property
    def url(self) -> str:
        return self._base_url + REPORT_PATH

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @staticmethod
    def _urlopen(request: urllib.request.Request, timeout: float) -> Any:
        return urllib.request.urlopen(request, timeout=timeout)

    def payload(self) -> dict:
        return self._quota.report_to_core()

    def send(self) -> bool:
        """Send once.  Returns True on acceptance, False on a soft failure."""
        if not self._base_url or not self._key:
            raise CoreReportError("core_url and core_report_key are required")
        body = json.dumps(self.payload(), separators=(",", ":")).encode()
        request = urllib.request.Request(
            self.url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._key}",
            },
        )
        try:
            with self._transport(request, self._timeout) as response:
                status = int(getattr(response, "status", 200))
                if not 200 <= status < 300:
                    self.last_error = f"CORE responded with HTTP {status}"
                    logger.warning("capacity report rejected: %s", self.last_error)
                    return False
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            self.last_error = str(exc)
            logger.warning("capacity report to CORE failed: %s", exc)
            return False
        self.last_error = None
        self.last_sent = self.payload()
        return True

    def start(self, interval_seconds: int) -> None:
        if interval_seconds < MIN_INTERVAL_SECONDS:
            raise ValueError(
                f"report interval must be at least {MIN_INTERVAL_SECONDS} seconds"
            )
        if self.running:
            return
        self._stop.clear()

        def loop() -> None:
            while not self._stop.is_set():
                try:
                    self.send()
                except Exception as exc:  # keep the loop alive across bad configs
                    self.last_error = str(exc)
                    logger.warning("capacity report skipped: %s", exc)
                if self._stop.wait(interval_seconds):
                    break

        self._thread = threading.Thread(
            target=loop, name="rescs-core-report", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        self._thread = None


__all__ = ["CoreReportError", "CoreReporter", "MIN_INTERVAL_SECONDS", "REPORT_PATH"]
