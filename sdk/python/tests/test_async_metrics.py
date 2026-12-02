"""Tests for deferred non-blocking CUDA scalar metric staging and batching."""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, Callable, Dict, List

import pytest
from p95.client import P95Client
from p95.local import LocalBatcher, LocalWriter
from p95.metrics import MetricsBatcher, _DeferredScalar, resolve_metric, stage_metrics
from p95.run import Run


class _FakeClient(P95Client):
    def __init__(self, handler: Callable[[str, List[Dict[str, Any]]], None]) -> None:
        self._handler = handler

    def batch_log_metrics(self, run_id: str, metrics: List[Dict[str, Any]]) -> None:
        self._handler(run_id, metrics)


class _FakeEvent:
    def __init__(self) -> None:
        self.synced = 0

    def synchronize(self) -> None:
        self.synced += 1


class _FakeTensor:
    def __init__(
        self,
        data,
        *,
        is_cuda: bool = False,
        device: str = "cpu",
        pinned: bool = False,
    ) -> None:
        self._data = list(data) if isinstance(data, list) else [float(data)]
        self.is_cuda = is_cuda
        self.device = device
        self.pinned = pinned
        self.copy_non_blocking: list[bool] = []

    def numel(self) -> int:
        return len(self._data)

    def detach(self) -> _FakeTensor:
        return self

    def reshape(self, _shape) -> _FakeTensor:
        return self

    def to(self, *, dtype=None) -> _FakeTensor:
        return self

    def copy_(self, other: _FakeTensor, non_blocking: bool = False) -> _FakeTensor:
        self._data = list(other._data)
        self.copy_non_blocking.append(non_blocking)
        return self

    def tolist(self) -> list[float]:
        return list(self._data)

    def __float__(self) -> float:
        if self.is_cuda:
            raise AssertionError("CUDA tensor converted synchronously on caller thread")
        if len(self._data) != 1:
            raise RuntimeError("only one element tensors can be converted")
        return float(self._data[0])


def _install_fake_torch(monkeypatch):
    events: list[_FakeEvent] = []
    buffers: list[_FakeTensor] = []

    class _FakeStream:
        def record_event(self) -> _FakeEvent:
            ev = _FakeEvent()
            events.append(ev)
            return ev

    fake_torch = SimpleNamespace(
        Tensor=_FakeTensor,
        float64="float64",
        no_grad=nullcontext,
        stack=lambda xs: _FakeTensor([x._data[0] for x in xs], is_cuda=True),
        empty=lambda n, dtype=None, pin_memory=False: (
            buffers.append(_FakeTensor([0.0] * n, is_cuda=False, pinned=pin_memory))
            or buffers[-1]
        ),
        cuda=SimpleNamespace(current_stream=lambda _dev: _FakeStream()),
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    return fake_torch, events, buffers


def test_stage_metrics_defers_cuda_scalars_without_sync(monkeypatch):
    _, events, buffers = _install_fake_torch(monkeypatch)
    loss = _FakeTensor(0.75, is_cuda=True, device="cuda:0")
    gn = _FakeTensor(1.5, is_cuda=True, device="cuda:0")
    lr = 3e-5

    staged = stage_metrics({"loss": loss, "grad_norm": gn, "lr": lr})

    assert staged["lr"] == pytest.approx(3e-5)
    assert isinstance(staged["loss"], _DeferredScalar)
    assert isinstance(staged["grad_norm"], _DeferredScalar)
    # One shared pinned copy and one CUDA event per device per log_metrics call.
    assert len(events) == 1
    assert events[0].synced == 0
    assert len(buffers) == 1
    assert buffers[0].pinned is True
    assert buffers[0].copy_non_blocking == [True]

    assert resolve_metric(staged["loss"]) == pytest.approx(0.75)
    assert resolve_metric(staged["grad_norm"]) == pytest.approx(1.5)
    assert events[0].synced == 1


def test_run_log_metrics_local_resolves_deferred_scalars_on_flush(
    tmp_path, monkeypatch
):
    _, events, _ = _install_fake_torch(monkeypatch)
    with Run(
        project="async-test",
        name="r1",
        mode="local",
        logdir=str(tmp_path),
        batch_size=10,
        flush_interval=60.0,
        capture_git=False,
        capture_system=False,
    ) as run:
        run.log_metrics(
            {
                "loss": _FakeTensor(0.42, is_cuda=True, device="cuda:0"),
                "grad_norm": _FakeTensor(2.25, is_cuda=True, device="cuda:0"),
            },
            step=1,
        )
        # No CUDA sync occurred during log_metrics.
        assert len(events) == 1
        assert events[0].synced == 0
        run.flush()
        assert events[0].synced == 1
        db_path = tmp_path / "async-test" / "r1" / "run.db"

    conn = sqlite3.connect(str(db_path))
    rows = dict(conn.execute("SELECT name, value FROM metrics WHERE step=1").fetchall())
    conn.close()
    assert rows["loss"] == pytest.approx(0.42)
    assert rows["grad_norm"] == pytest.approx(2.25)


def test_batcher_add_wakes_background_thread_instead_of_blocking_caller(tmp_path):
    writer = LocalWriter(logdir=str(tmp_path), project="nonblock", run_name="r1")
    flush_started = threading.Event()
    allow_finish = threading.Event()
    orig_log = writer.log_metrics

    def slow_log(*args, **kwargs):
        flush_started.set()
        allow_finish.wait(timeout=5.0)
        return orig_log(*args, **kwargs)

    writer.log_metrics = slow_log  # type: ignore[method-assign]
    batcher = LocalBatcher(writer=writer, batch_size=2, flush_interval=60.0)
    batcher.start()
    try:
        t0 = time.monotonic()
        batcher.add("loss", 1.0, step=1)
        batcher.add("loss", 0.5, step=2)  # Hits batch_size=2; must wake, not block.
        assert flush_started.wait(timeout=2.0)
        batcher.add("loss", 0.25, step=3)  # Must not block while background flushes.
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
    finally:
        allow_finish.set()
        batcher.stop()
        writer.close()


def test_metrics_batcher_resolves_deferred_scalars_for_remote_client(monkeypatch):
    _, events, _ = _install_fake_torch(monkeypatch)
    sent = []
    client = _FakeClient(lambda run_id, metrics: sent.append((run_id, metrics)))
    batcher = MetricsBatcher(client=client, run_id="run-1", batch_size=10)
    staged = stage_metrics({"loss": _FakeTensor(0.125, is_cuda=True, device="cuda:0")})
    batcher.add("loss", staged["loss"], step=7, timestamp=1700000000.0)
    assert events[0].synced == 0
    batcher.flush()
    assert events[0].synced == 1
    assert len(sent) == 1
    assert sent[0][0] == "run-1"
    assert sent[0][1][0]["name"] == "loss"
    assert sent[0][1][0]["value"] == pytest.approx(0.125)
    assert sent[0][1][0]["step"] == 7


def test_stage_metrics_groups_by_device_and_converts_cpu_immediately(monkeypatch):
    _, events, buffers = _install_fake_torch(monkeypatch)
    staged = stage_metrics(
        {
            "a": _FakeTensor(1.0, is_cuda=True, device="cuda:0"),
            "b": _FakeTensor(2.0, is_cuda=True, device="cuda:1"),
            "c": _FakeTensor(3.0, is_cuda=False, device="cpu"),
        }
    )
    assert isinstance(staged["a"], _DeferredScalar)
    assert isinstance(staged["b"], _DeferredScalar)
    assert staged["c"] == pytest.approx(3.0)
    assert len(events) == 2
    assert len(buffers) == 2
    assert resolve_metric(staged["a"]) == pytest.approx(1.0)
    assert resolve_metric(staged["b"]) == pytest.approx(2.0)
    assert [e.synced for e in events] == [1, 1]


def test_metrics_batcher_add_wakes_background_thread_nonblocking():
    flush_started = threading.Event()
    allow_finish = threading.Event()
    sent = []

    def slow_send(run_id, metrics):
        flush_started.set()
        allow_finish.wait(timeout=5.0)
        sent.extend(metrics)

    client = _FakeClient(slow_send)
    batcher = MetricsBatcher(
        client=client, run_id="run-nb", batch_size=2, flush_interval=60.0
    )
    batcher.start()
    try:
        t0 = time.monotonic()
        batcher.add("loss", 1.0, step=1)
        batcher.add("loss", 0.5, step=2)
        assert flush_started.wait(timeout=2.0)
        batcher.add("loss", 0.25, step=3)
        assert time.monotonic() - t0 < 0.5
    finally:
        allow_finish.set()
        batcher.stop()

    assert [m["step"] for m in sent] == [1, 2, 3]
