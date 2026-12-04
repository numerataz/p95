"""Tests for Run.log() accepting both single (name, value) and dict/mapping inputs."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from p95.run import Run


def _read_metrics(db_path):
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute(
            "SELECT step, name, value, time FROM metrics ORDER BY step, name"
        ).fetchall()


def test_run_log_single_and_dict_metrics(tmp_path):
    with Run(
        project="log-test",
        name="r1",
        mode="local",
        logdir=str(tmp_path),
        capture_git=False,
        capture_system=False,
    ) as run:
        # Single scalar (existing API)
        run.log("loss", 1.5, step=1)
        # Dict with keyword step (W&B-style)
        run.log({"loss": 0.75, "acc": 0.85}, step=2)
        # Dict with positional step
        run.log({"loss": 0.5}, 3)
        # Dict with auto-incremented step & explicit timestamp
        run.log({"loss": 0.25}, timestamp=123456.0)

    rows = _read_metrics(tmp_path / "log-test" / "r1" / "run.db")
    by_step_name = {(step, name): (val, ts) for step, name, val, ts in rows}

    assert by_step_name[(1, "loss")][0] == pytest.approx(1.5)
    assert by_step_name[(2, "loss")][0] == pytest.approx(0.75)
    assert by_step_name[(2, "acc")][0] == pytest.approx(0.85)
    assert by_step_name[(3, "loss")][0] == pytest.approx(0.5)
    assert by_step_name[(4, "loss")][0] == pytest.approx(0.25)
    assert by_step_name[(4, "loss")][1] == pytest.approx(123456.0)


def test_run_log_validation_errors(tmp_path):
    with Run(
        project="log-err",
        name="r1",
        mode="local",
        logdir=str(tmp_path),
        capture_git=False,
        capture_system=False,
    ) as run:
        log_fn: Any = run.log
        with pytest.raises(TypeError, match="missing 1 required positional argument"):
            log_fn("loss")
        with pytest.raises(TypeError, match="does not accept a value argument"):
            log_fn({"loss": 0.5}, 1, step=2)
        with pytest.raises(TypeError, match="does not accept a value argument"):
            log_fn({"loss": 0.5}, "bad")


def test_disabled_run_log_accepts_dict(tmp_path):
    run = Run(
        project="noop-dict",
        mode="local",
        logdir=str(tmp_path),
        enable=False,
    )
    run.log("loss", 1.0, step=1)
    run.log({"loss": 0.5, "acc": 0.9}, step=2)
    run.log({"loss": 0.25}, 3)
    run.complete()
    assert list(tmp_path.iterdir()) == []
