from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Literal

from rate_limiter import metrics

logger = logging.getLogger(__name__)

State = Literal["closed", "open", "half_open"]


class CircuitBreaker:
  """Stops calling a failing backend for `reset_seconds` after `failure_threshold`
  consecutive failures, then lets a single trial request through (half-open).

  Single event loop only: no locking, state changes happen between awaits.
  """

  def __init__(
    self,
    failure_threshold: int = 5,
    reset_seconds: float = 5.0,
    clock: Callable[[], float] = time.monotonic,
  ) -> None:
    if failure_threshold < 1:
      raise ValueError("failure_threshold must be >= 1")
    self.failure_threshold = failure_threshold
    self.reset_seconds = reset_seconds
    self._clock = clock
    self.state: State = "closed"
    self._failures = 0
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
    self._failures = 0
    self._trial_started_at = None
    if self.state != "closed":
      self._transition("closed")

  def record_failure(self) -> None:
    self._trial_started_at = None
    if self.state == "half_open":
      self._open()
      return
    self._failures += 1
    if self.state == "closed" and self._failures >= self.failure_threshold:
      self._open()

  def _open(self) -> None:
    self._opened_at = self._clock()
    self._transition("open")
    metrics.BREAKER_OPENS.inc()

  def _transition(self, state: State) -> None:
    logger.warning(
      "circuit breaker state change",
      extra={"fields": {"from": self.state, "to": state, "failures": self._failures}},
    )
    self.state = state
    metrics.BREAKER_STATE.set(metrics.BREAKER_STATE_VALUES[state])
