"""Thin wrapper around the OpenPineScript Node library.

The Python package only exposes the single-timeframe CLI.  We use the npm
library directly so ``request.security()`` calls can be fed real higher
timeframe candles via ``Session.provideData``.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path

from feeds import Bar, PINE_TIMEFRAMES

log = logging.getLogger(__name__)


class PineError(RuntimeError):
    def __init__(self, message: str, *, details: dict | None = None) -> None:
        super().__init__(message)
        self.details = details or {}


def _candidate_node_paths() -> list[Path]:
    here = Path(__file__).resolve().parent
    candidates: list[Path] = []
    for env_name in ("NODE_BIN", "NODE_PATH"):
        value = os.environ.get(env_name, "").strip()
        if value:
            candidates.append(Path(value))
    which = shutil.which("node")
    if which:
        candidates.append(Path(which))
    # nodejs-wheel-binaries layouts (Windows and Linux).
    for root in (here / ".venv", Path(sys.prefix), Path(sys.base_prefix)):
        for rel in (
            "Lib/site-packages/nodejs_wheel/node.exe",
            "lib/python3.9/site-packages/nodejs_wheel/node",
            "lib/python3.10/site-packages/nodejs_wheel/node",
            "lib/python3.11/site-packages/nodejs_wheel/node",
            "lib/python3.12/site-packages/nodejs_wheel/node",
            "lib/python3.13/site-packages/nodejs_wheel/node",
            "lib/python3.14/site-packages/nodejs_wheel/node",
            "lib64/python3.9/site-packages/nodejs_wheel/node",
            "lib/nodejs_wheel/node",
            "nodejs_wheel/node.exe",
            "nodejs_wheel/node",
            # The Linux wheel keeps the binary under ``bin/``.
            "lib/python3.14/site-packages/nodejs_wheel/bin/node",
            "lib/python3.13/site-packages/nodejs_wheel/bin/node",
            "lib/python3.12/site-packages/nodejs_wheel/bin/node",
            "lib/python3.11/site-packages/nodejs_wheel/bin/node",
            "lib/python3.10/site-packages/nodejs_wheel/bin/node",
            "lib/python3.9/site-packages/nodejs_wheel/bin/node",
            "lib64/python3.14/site-packages/nodejs_wheel/bin/node",
            "lib64/python3.13/site-packages/nodejs_wheel/bin/node",
            "lib64/python3.12/site-packages/nodejs_wheel/bin/node",
            "lib64/python3.11/site-packages/nodejs_wheel/bin/node",
            "lib/nodejs_wheel/bin/node",
            "nodejs_wheel/bin/node",
        ):
            candidates.append(root / rel)
    return candidates


def find_node() -> str:
    for candidate in _candidate_node_paths():
        if candidate.is_file():
            return str(candidate)
    raise PineError(
        "Node.js not found. Install the openpinescript Python package or set NODE_BIN."
    )


class _PineWorker:
    """One warm Node process that reuses a compiled Pine session.

    Compiling this indicator takes 6-16 seconds, while evaluating another
    symbol/timeframe on the same script takes ~2 seconds.  A long-lived
    worker amortises the compile and keeps alert latency low.
    """

    def __init__(self, node_bin: str, js_runner: Path, timeout: float) -> None:
        self.node_bin = node_bin
        self.js_runner = js_runner
        self.timeout = timeout
        self.proc: subprocess.Popen[str] | None = None
        self._responses: queue.Queue[str | None] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=40)
        self._lock = threading.Lock()
        self._start()

    def _start(self) -> None:
        self._responses = queue.Queue()
        self._stderr = deque(maxlen=40)
        proc = subprocess.Popen(
            [self.node_bin, str(self.js_runner)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=str(self.js_runner.parent),
        )
        self.proc = proc
        threading.Thread(
            target=self._read_stdout, args=(proc, self._responses), daemon=True
        ).start()
        threading.Thread(
            target=self._read_stderr, args=(proc, self._stderr), daemon=True
        ).start()

    @staticmethod
    def _read_stdout(
        proc: subprocess.Popen[str], responses: queue.Queue[str | None]
    ) -> None:
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    line = line.strip()
                    if line:
                        responses.put(line)
        finally:
            responses.put(None)

    @staticmethod
    def _read_stderr(proc: subprocess.Popen[str], sink: deque[str]) -> None:
        try:
            if proc.stderr is not None:
                for line in proc.stderr:
                    line = line.rstrip()
                    if line:
                        sink.append(line)
        except (OSError, ValueError):
            pass

    def _stop(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            self._stop()

    def _restart(self) -> None:
        self._stop()
        self._start()

    def request(self, payload: dict) -> dict:
        data = json.dumps(payload)
        with self._lock:
            if self.proc is None or self.proc.poll() is not None:
                self._restart()
            proc = self.proc
            if proc is None or proc.stdin is None:
                raise PineError("Pine worker is not running")
            try:
                proc.stdin.write(data + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                self._stop()
                raise PineError(f"Pine worker write failed: {exc}") from exc

            try:
                raw = self._responses.get(timeout=self.timeout)
            except queue.Empty as exc:
                details = "\n".join(list(self._stderr)[-5:])
                self._stop()
                message = f"Pine worker timed out after {self.timeout:.0f}s"
                if details:
                    message += f": {details[:500]}"
                raise PineError(message) from exc

            if raw is None:
                details = "\n".join(list(self._stderr)[-10:])
                self._stop()
                raise PineError(
                    f"Pine worker exited unexpectedly: {details[:500]}"
                )

            try:
                result = json.loads(raw)
            except json.JSONDecodeError as exc:
                self._stop()
                raise PineError(
                    f"Pine worker returned invalid JSON: {raw[:500]!r}"
                ) from exc

            if not result.get("ok"):
                errors = result.get("errors") or []
                message = "; ".join(
                    str(item.get("message") or item) for item in errors[:3]
                ) or "Pine run failed"
                raise PineError(message, details=result)
            return result


class PineEngine:
    def __init__(
        self,
        js_runner: str | Path,
        *,
        node_bin: str | None = None,
        timeout: float = 120.0,
    ) -> None:
        self.js_runner = Path(js_runner).resolve()
        self.node_bin = node_bin or find_node()
        self.timeout = timeout
        if not self.js_runner.is_file():
            raise PineError(f"JS runner not found: {self.js_runner}")
        self.worker_runner = self.js_runner.with_name("pine_worker.mjs")
        if not self.worker_runner.is_file():
            raise PineError(f"Pine worker not found: {self.worker_runner}")
        self._local = threading.local()
        self._workers: list[_PineWorker] = []
        self._workers_lock = threading.Lock()
        atexit.register(self.close)

    def _worker(self) -> _PineWorker:
        worker = getattr(self._local, "worker", None)
        if worker is None:
            worker = _PineWorker(self.node_bin, self.worker_runner, self.timeout)
            self._local.worker = worker
            with self._workers_lock:
                self._workers.append(worker)
        return worker

    def close(self) -> None:
        with self._workers_lock:
            workers = list(self._workers)
            self._workers.clear()
        for worker in workers:
            worker.close()


    def run(
        self,
        source: str,
        symbol: str,
        chart_timeframe: str,
        primary_bars: list[Bar],
        securities: dict[tuple[str, str], list[Bar]],
        *,
        inputs: dict | None = None,
        tail: int = 3,
        debug: bool = False,
        all_alerts: bool = False,
    ) -> dict:
        if chart_timeframe not in PINE_TIMEFRAMES:
            raise PineError(f"unsupported chart timeframe {chart_timeframe!r}")
        if not primary_bars:
            raise PineError("no primary bars")

        security_payload = []
        for (sec_symbol, sec_tf), bars in securities.items():
            if sec_tf not in PINE_TIMEFRAMES or not bars:
                continue
            security_payload.append({
                "symbol": sec_symbol,
                "resolution": PINE_TIMEFRAMES[sec_tf],
                "candles": [bar.to_pine() for bar in bars],
            })

        payload = {
            "script": source,
            "chart": {
                "symbol": symbol,
                "timeframe": PINE_TIMEFRAMES[chart_timeframe],
            },
            "primary": [bar.to_pine() for bar in primary_bars],
            "securities": security_payload,
            "inputs": inputs or {},
            "tail": max(1, int(tail)),
            "debug": bool(debug),
            "allAlerts": bool(all_alerts),
        }

        return self._worker().request(payload)
