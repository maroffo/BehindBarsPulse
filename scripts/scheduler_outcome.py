# ABOUTME: Offline reference for the external Monitoring policy owner.
# ABOUTME: Classify one expected BehindBars slot from correlated evidence. No cloud I/O.

from dataclasses import dataclass

# Four HTTP attempts, exponential backoff and five minutes of ingestion slack.
# These are operational deadlines, not guarantees on Scheduler delivery time.
HTTP_BUDGET = {
    "collect": 4 * 600 + 30 + 60 + 120 + 300,
    "generate-batch": 4 * 120 + 60 + 120 + 240 + 300,
    "bulletin": 4 * 600 + 60 + 120 + 240 + 300,
    "weekly": 4 * 1800 + 60 + 120 + 240 + 300,
}
SUCCESS = {
    "weekly": {"sent", "already_sent"},
    "bulletin": {"complete"},
    "collect": {"complete", "no_articles"},
    "generate-batch": set(),
}


@dataclass(frozen=True)
class Slot:
    """One expected occurrence, including slots for which no log was found."""

    job: str
    age_seconds: int
    started: bool = False
    failed_attempts: int = 0
    http_success: bool = False
    application: str | None = None
    batch: str | None = None
    seconds_since_submission: int = 0


def classify(slot: Slot) -> str:
    """Return pending, healthy, recovered, or an actionable reason."""
    budget = HTTP_BUDGET[slot.job]
    if not slot.http_success:
        if slot.failed_attempts >= 4:
            return "retries_exhausted"
        if not (slot.started or slot.failed_attempts or slot.application):
            return "missing_start" if slot.age_seconds >= 600 else "pending"
        return "missing_ack" if slot.age_seconds >= budget else "pending"

    if slot.application == "submitted" and slot.job in {"collect", "generate-batch"}:
        if slot.batch in {"invalid_output", "partial", "vertex_failed"}:
            return "batch_failed"
        if slot.batch != "complete":
            if slot.seconds_since_submission >= 3600:
                return "batch_failed" if slot.batch == "failed" else "missing_batch_result"
            return "pending"
    elif slot.application is None:
        # A late application log must not turn a successful HTTP call into a page.
        return "missing_result" if slot.age_seconds >= budget else "pending"
    elif slot.application not in SUCCESS[slot.job]:
        return "application_failed"

    return "recovered" if slot.failed_attempts else "healthy"
