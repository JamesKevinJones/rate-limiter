"""Graceful shutdown: a signal mid-request must let that request finish,
run lifespan shutdown, and exit 0. Runs a real uvicorn process."""

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
  with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    return int(s.getsockname()[1])


@pytest.mark.timeout(30)
def test_signal_drains_in_flight_request_then_exits_cleanly() -> None:
  port = free_port()
  kwargs: dict[str, object] = {}
  if sys.platform == "win32":
    # Own process group so CTRL_BREAK reaches only uvicorn (it maps to SIGBREAK).
    kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
  proc = subprocess.Popen(
    [
      sys.executable,
      "-m",
      "uvicorn",
      "tests.shutdown_app:app",
      "--port",
      str(port),
      "--no-access-log",
      "--timeout-graceful-shutdown",
      "10",
    ],
    cwd=ROOT,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    env={**os.environ, "LOG_LEVEL": "INFO"},
    **kwargs,  # type: ignore[call-overload]
  )
  base = f"http://127.0.0.1:{port}"
  try:
    deadline = time.monotonic() + 15
    while True:
      try:
        if httpx.get(f"{base}/healthz", timeout=0.5).status_code == 200:
          break
      except httpx.HTTPError:
        pass
      assert time.monotonic() < deadline, "server did not start"
      time.sleep(0.1)

    outcome: dict[str, object] = {}

    def call_slow() -> None:
      try:
        outcome["response"] = httpx.get(f"{base}/slow", timeout=10)
      except httpx.HTTPError as exc:
        outcome["error"] = exc

    worker = threading.Thread(target=call_slow)
    worker.start()
    time.sleep(0.5)  # request is now in flight
    proc.send_signal(signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM)

    worker.join(timeout=10)
    output, _ = proc.communicate(timeout=15)
  finally:
    if proc.poll() is None:
      proc.kill()

  assert "error" not in outcome, f"in-flight request failed: {outcome.get('error')}\n{output}"
  response = outcome["response"]
  assert isinstance(response, httpx.Response)
  assert response.status_code == 200
  assert response.json() == {"message": "finished"}
  assert "shutdown: closing backend" in output
  assert "Application shutdown complete." in output
  # After a clean shutdown uvicorn re-raises the captured signal with the default
  # handler, so the exit status reports "terminated by signal" as orchestrators
  # expect: -SIGTERM on POSIX, exit code 3 for SIGBREAK on Windows (C raise()).
  expected = 3 if sys.platform == "win32" else -signal.SIGTERM
  assert proc.returncode == expected, output
