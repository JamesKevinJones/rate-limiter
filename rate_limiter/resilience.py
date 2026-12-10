from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from typing import Literal

from rate_limiter import metrics

logger = logging.getLogger(__name__)

State = Literal["closed", "open", "half_open"]


class CircuitBreaker:
  """Failure-rate circuit breaker (ADR-004).

  Opens when at least `failure_rate` of the calls recorded in the last
  `window_seconds` failed, once at least `min_calls` were recorded. While open
  the backend isn't called for `reset_seconds`; then a single trial request
  decides whether it closes again (half-open).

  A rate, not a count of consecutive failures: under concurrency one short
  stall times out every in-flight call at once, which a consecutive count reads
  as an outage. Single event loop only: no locking, state changes happen
  between awaits.

  Below `min_calls` the rate rule can't judge, so a dead backend at low traffic
  would make every request wait out the timeout. There, `consecutive_failures`
  failures in a row also open it (0 disables). At volume the rate rule alone
  decides.
  """

  def __init__(
    self,
    failure_rate: float = 0.5,
    min_calls: int = 20,
    window_seconds: float = 10.0,
    reset_seconds: float = 5.0,
    consecutive_failures: int = 5,
    clock: Callable[[], float] = time.monotonic,
  ) -> None:
    if not 0 < failure_rate <= 1:
      raise ValueError("failure_rate must be in (0, 1]")
    if min_calls < 1:
      raise ValueError("min_calls must be >= 1")
    if window_seconds <= 0:
      raise ValueError("window_seconds must be > 0")
    if consecutive_failures < 0:
      raise ValueError("consecutive_failures must be >= 0")
    self.failure_rate = failure_rate
    self.min_calls = min_calls
    self.window_seconds = window_seconds
    self.reset_seconds = reset_seconds
    self.consecutive_failures = consecutive_failures
    self._clock = clock
    self.state: State = "closed"
    self._calls: deque[tuple[float, bool]] = deque()  # (time, failed)
    self._failures = 0
    self._consecutive = 0
    self._opened_at = 0.0
    self._trial_started_at: float | None = None

  def allow_request(self) -> bool:
    now = self._clock()
    if self.state == "closed":
      return True
    if self.state == "open":
      if now - self._opened_at < self.reset_seconds:
        return False
      self._transition("half_open")
      self._trial_started_at = now
      return True
    # half_open: one trial at a time. A trial that never reported back (cancelled
    # request) is abandoned after reset_seconds so the breaker can't wedge.
    if self._trial_started_at is not None and now - self._trial_started_at < self.reset_seconds:
      return False
    self._trial_started_at = now
    return True

  def record_success(self) -> None:
    if self.state == "open":
      # A request admitted before the breaker opened, finishing late. It says
      # nothing about the backend now; only a half-open trial may close it.
      return
    self._trial_started_at = None
    self._consecutive = 0
    if self.state == "half_open":
      # Recovered: judge from a clean window, not pre-outage failures.
      self._calls.clear()
      self._failures = 0
      self._transition("closed")
    self._record(failed=False)

  def record_failure(self) -> None:
    self._trial_started_at = None
    if self.state == "half_open":
      self._open()
      return
    self._record(failed=True)
    self._consecutive += 1
    if self.state != "closed":
      return
    if len(self._calls) >= self.min_calls:
      if self._failures >= self.failure_rate * len(self._calls):
        self._open()
    elif self.consecutive_failures and self._consecutive >= self.consecutive_failures:
      self._open()

  def _record(self, failed: bool) -> None:
    now = self._clock()
    self._calls.append((now, failed))
    self._failures += failed
    cutoff = now - self.window_seconds
    while self._calls and self._calls[0][0] <= cutoff:
      _, old_failed = self._calls.popleft()
      self._failures -= old_failed

  def _open(self) -> None:
    self._consecutive = 0
    self._opened_at = self._clock()
    self._transition("open")
    metrics.BREAKER_OPENS.inc()

  def _transition(self, state: State) -> None:
    logger.warning(
      "circuit breaker state change",
      extra={
        "fields": {"from": self.state, "to": state, "failures": self._failures, "calls": len(self._calls)}
      },
    )
    self.state = state
    metrics.BREAKER_STATE.set(metrics.BREAKER_STATE_VALUES[state])
