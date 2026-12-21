# ABOUTME: Synthetic examples for the Monitoring policy handoff.
# ABOUTME: Keep expected slots independent even if a later job succeeds.

import pytest
from scripts.scheduler_outcome import Slot, classify


@pytest.mark.parametrize(
    ("slot", "expected"),
    [
        (Slot("weekly", 60, failed_attempts=1), "pending"),
        (Slot("weekly", 68, failed_attempts=1, http_success=True, application="sent"), "recovered"),
        (Slot("weekly", 600, http_success=True, application="already_sent"), "healthy"),
        (Slot("weekly", 600, failed_attempts=4, application="no_bulletins"), "retries_exhausted"),
        (Slot("weekly", 600, http_success=True, application="no_bulletins"), "application_failed"),
        (
            Slot("weekly", 600, http_success=True, application="no_subscribers"),
            "application_failed",
        ),
        (Slot("weekly", 600), "missing_start"),
        (Slot("collect", 3600, started=True), "missing_ack"),
        (Slot("bulletin", 3600, http_success=True), "missing_result"),
        (
            Slot(
                "generate-batch",
                900,
                http_success=True,
                application="submitted",
                batch="invalid_output",
            ),
            "batch_failed",
        ),
        (
            Slot(
                "collect",
                900,
                http_success=True,
                application="submitted",
                batch="failed",
                seconds_since_submission=800,
            ),
            "pending",
        ),
        (
            Slot("collect", 1800, http_success=True, application="submitted", batch="complete"),
            "healthy",
        ),
        (
            Slot(
                "collect",
                4200,
                http_success=True,
                application="submitted",
                seconds_since_submission=3900,
            ),
            "missing_batch_result",
        ),
    ],
)
def test_slot(slot, expected):
    assert classify(slot) == expected
