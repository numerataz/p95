"""Metrics batching and buffering for efficient network transmission."""

from __future__ import annotations

import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Deque, Optional

if TYPE_CHECKING:
    from p95.client import P95Client


class _DeferredBatch:
    """Shared pinned-host buffer and CUDA event for one device's staged scalars."""

    __slots__ = ("_buf", "_event", "_values")

    def __init__(self, buf: Any, event: Any) -> None:
        self._buf: Any = buf
        self._event: Any = event
        self._values: list[float] | None = None

    def get(self, index: int) -> float:
        if self._values is None:
            if self._event is not None:
                self._event.synchronize()
                self._event = None
            buf = self._buf
            self._buf = None
            self._values = [float(x) for x in buf.tolist()]
        return self._values[index]


class _DeferredScalar:
    """Async CUDA scalar value resolved on the batcher's flush thread."""

    __slots__ = ("_batch", "_index")

    def __init__(self, batch: _DeferredBatch, index: int) -> None:
        self._batch = batch
        self._index = index

    def resolve(self) -> float:
        return self._batch.get(self._index)


def stage_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    """Convert metric values without forcing a CUDA stream synchronization.

    Plain Python numbers and CPU tensors convert immediately to float.
    Scalar CUDA PyTorch tensors are stacked per device, copied non-blocking
    into a pinned host buffer, and resolved lazily when the batcher flushes.
    """
    torch = sys.modules.get("torch")
    if torch is None:
        return {name: float(value) for name, value in metrics.items()}

    tensor_cls = getattr(torch, "Tensor", None)
    staged: dict[str, Any] = {}
    cuda_by_device: dict[Any, list[tuple[str, Any]]] = {}

    for name, value in metrics.items():
        if (
            tensor_cls is not None
            and isinstance(value, tensor_cls)
            and value.is_cuda
            and value.numel() == 1
        ):
            cuda_by_device.setdefault(value.device, []).append((name, value))
        else:
            staged[name] = float(value)

    if cuda_by_device:
        with torch.no_grad():
            for device, items in cuda_by_device.items():
                stacked = torch.stack(
                    [v.detach().reshape(()).to(dtype=torch.float64) for _, v in items]
                )
                buf = torch.empty(len(items), dtype=torch.float64, pin_memory=True)
                buf.copy_(stacked, non_blocking=True)
                event = torch.cuda.current_stream(device).record_event()
                batch = _DeferredBatch(buf, event)
                for idx, (name, _) in enumerate(items):
                    staged[name] = _DeferredScalar(batch, idx)

    return staged


def resolve_metric(value: Any) -> float:
    """Resolve a staged metric (plain float or deferred CUDA scalar) to float."""
    if isinstance(value, _DeferredScalar):
        return value.resolve()
    return float(value)


@dataclass
class MetricPoint:
    """A single metric data point."""

    name: str
    value: Any
    step: int
    timestamp: float


class MetricsBatcher:
    """
    Batches metrics for efficient network transmission.

    Implements:
    - Automatic batching by count (batch_size)
    - Automatic flushing by time (flush_interval)
    - Deferred CUDA scalar resolution off the training thread
    - Thread-safe operation
    - Graceful shutdown
    """

    def __init__(
        self,
        client: "P95Client",
        run_id: str,
        batch_size: int = 100,
        flush_interval: float = 5.0,
    ):
        """
        Initialize the metrics batcher.

        Args:
            client: The API client
            run_id: The run ID
            batch_size: Number of metrics to batch before sending
            flush_interval: Seconds between automatic flushes
        """
        self._client = client
        self._run_id = run_id
        self._batch_size = batch_size
        self._flush_interval = flush_interval

        self._buffer: Deque[MetricPoint] = deque()
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._flush_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Start the background flush thread."""
        self._flush_thread = threading.Thread(
            target=self._flush_loop,
            daemon=True,
            name="p95-metrics-flusher",
        )
        self._flush_thread.start()

    def stop(self) -> None:
        """Stop the background flush thread and flush remaining metrics."""
        self._stop_event.set()
        self._wake_event.set()
        if self._flush_thread:
            self._flush_thread.join(timeout=10)

        # Final flush
        self.flush()

    def add(
        self,
        name: str,
        value: Any,
        step: int,
        timestamp: Optional[float] = None,
    ) -> None:
        """
        Add a metric point to the buffer.

        Args:
            name: Metric name
            value: Metric value (float or deferred scalar)
            step: Step number
            timestamp: Unix timestamp (current time if not provided)
        """
        point = MetricPoint(
            name=name,
            value=value,
            step=step,
            timestamp=timestamp or time.time(),
        )

        flush_sync = False
        with self._lock:
            self._buffer.append(point)

            if len(self._buffer) >= self._batch_size:
                if self._flush_thread is not None and self._flush_thread.is_alive():
                    self._wake_event.set()
                else:
                    flush_sync = True

        if flush_sync:
            self.flush()

    def flush(self) -> None:
        """Force flush all buffered metrics."""
        with self._flush_lock:
            with self._lock:
                if not self._buffer:
                    return
                points = list(self._buffer)
                self._buffer.clear()

            # Resolve any deferred CUDA scalars and send outside self._lock
            # so add() on the training thread never blocks on CUDA or HTTP.
            metrics = [
                {
                    "name": p.name,
                    "value": resolve_metric(p.value),
                    "step": p.step,
                    "timestamp": self._format_timestamp(p.timestamp),
                }
                for p in points
            ]

            try:
                self._client.batch_log_metrics(self._run_id, metrics)
            except Exception as e:
                print(f"Warning: Failed to send metrics: {e}")

    def _flush_loop(self) -> None:
        """Background thread that flushes periodically or when batch_size is hit."""
        while not self._stop_event.is_set():
            self._wake_event.wait(self._flush_interval)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            self.flush()

    @staticmethod
    def _format_timestamp(ts: float) -> str:
        """Format timestamp as ISO 8601 string."""
        from datetime import datetime, timezone

        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()

    @property
    def pending_count(self) -> int:
        """Return the number of pending metrics in the buffer."""
        with self._lock:
            return len(self._buffer)
