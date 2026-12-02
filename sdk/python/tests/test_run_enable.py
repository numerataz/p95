"""Tests for Run(..., enable=...) ergonomic multi-rank toggle."""

from __future__ import annotations

import sqlite3

import pytest

from p95.run import Run


def test_run_enable_false_yields_none_without_side_effects(tmp_path):
    logdir = tmp_path / "should-not-exist"
    with Run(
        project="invalid-remote-project-name",
        mode="remote",
        logdir=str(logdir),
        enable=False,
    ) as run:
        assert run is None
    assert not logdir.exists()


def test_run_enable_dynamic_bool_for_multi_rank(tmp_path):
    for rank in (0, 1):
        with Run(
            project="multi-rank",
            name="r1",
            mode="local",
            logdir=str(tmp_path),
            capture_git=False,
            capture_system=False,
            enable=(rank == 0),
        ) as run:
            if rank == 0:
                assert run is not None
                run.log_metrics({"loss": 0.5}, step=1)
            else:
                assert run is None

    db_path = tmp_path / "multi-rank" / "r1" / "run.db"
    assert db_path.exists()
    with sqlite3.connect(str(db_path)) as conn:
        rows = dict(
            conn.execute("SELECT name, value FROM metrics WHERE step=1").fetchall()
        )
    assert rows["loss"] == pytest.approx(0.5)


def test_run_enable_false_direct_calls_are_noops(tmp_path):
    run = Run(
        project="noop-test",
        mode="local",
        logdir=str(tmp_path),
        enable=False,
    )
    assert not run
    run.log_config({"lr": 1e-4})
    run.log_metrics({"loss": 1.0}, step=1)
    run.log("acc", 0.9, step=1)
    run.add_tags(["test"])
    assert run.check_intervention() is None
    run.apply_intervention(None)
    run.flush()
    run.complete()
    assert list(tmp_path.iterdir()) == []
