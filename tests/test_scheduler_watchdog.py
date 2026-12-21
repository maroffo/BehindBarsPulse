# ABOUTME: Reconciliation against synthetic Cloud Logging entries and the Rome calendar.
# ABOUTME: The same job can have concurrent batches and delayed Scheduler logs.

import json
from datetime import timedelta
from unittest.mock import patch

from scripts.scheduler_watchdog import check, evaluate, expected, utc

START = utc("2026-12-21T14:00:00Z")


def event(seconds, kind, **payload):
    scheduler = kind.startswith("Attempt")
    resource = "cloud_scheduler_job" if scheduler else "cloud_run_revision"
    body = {"job": "collect", **payload}
    if scheduler:
        body["@type"] = f"google.cloud.scheduler.logging.{kind}"
    else:
        body["event"] = kind
    return {
        "timestamp": (START + timedelta(seconds=seconds)).isoformat(),
        "resource": {"type": resource, "labels": {"job_id": "behindbars-prod-collect"}},
        "jsonPayload": body,
        "insertId": str(seconds),
        "logName": kind,
    }


def test_transient_recovered_with_reordered_entries_and_duplicates():
    failed = event(7, "AttemptFinished", status="UNAVAILABLE")
    rows = [
        event(75, "AttemptFinished"),
        failed,
        failed,
        event(68, "AttemptStarted"),
        event(
            74,
            "scheduled_job_result",
            scheduled_at=START.isoformat(),
            outcome="submitted",
            batch_id="a",
        ),
        event(83, "batch_result", outcome="complete", batch_id="a"),
    ]
    assert not evaluate(rows, START, START + timedelta(minutes=25))


def test_exhausted_does_not_count_duplicate_entries():
    rows = [event(i, "AttemptFinished", status="UNAVAILABLE") for i in [3, 45, 106, 237]]
    now = START + timedelta(minutes=20)
    assert not evaluate([*rows[:3], rows[2]], START, now)
    assert evaluate(rows, START, now) == [("collect", START.isoformat(), "retries_exhausted")]


def test_batch_terminal_failure_and_recovery_and_missing_next_slot():
    rows = [
        event(15, "AttemptFinished"),
        event(
            14,
            "scheduled_job_result",
            scheduled_at=START.isoformat(),
            outcome="submitted",
            batch_id="a",
        ),
        event(40, "batch_result", batch_id="a", outcome="invalid_output"),
        event(50, "batch_result", batch_id="b", outcome="complete"),
    ]
    assert evaluate(rows, START, START + timedelta(minutes=15))[0][2] == "batch_failed"
    rows.append(event(55, "batch_result", batch_id="a", outcome="complete"))
    assert evaluate(rows, START, START + timedelta(minutes=50)) == [
        ("collect", (START + timedelta(minutes=30)).isoformat(), "missing_start")
    ]


def test_rome_sunday_across_dst():
    for day, hour in [("2026-03-29", 6), ("2026-10-25", 7)]:
        midnight = utc(day + "T00:00:00Z")
        slots = list(expected(midnight, midnight + timedelta(hours=12)))
        assert [at.hour for job, at in slots if job == "weekly"] == [hour]
        assert len({at for job, at in slots if job == "collect"}) == 25


def test_read_failure_never_heartbeats(monkeypatch, capsys):
    monkeypatch.setenv("MONITOR_FROM", START.isoformat())
    with patch("scripts.scheduler_watchdog.entries_since", side_effect=RuntimeError("private")):
        assert check().status_code == 503
    line = capsys.readouterr().out
    assert "private" not in line
    assert json.loads(line)["event"] == "watchdog_failed"
