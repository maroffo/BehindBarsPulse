# ABOUTME: Reconcile BehindBars Scheduler slots and batch outcomes from a dedicated log view.
# ABOUTME: The only outputs are redacted incidents and a heartbeat after a complete read.

import json
import os
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import google.auth
from fastapi import FastAPI, Response
from google.auth.transport.requests import AuthorizedSession
from scripts.scheduler_outcome import Slot, classify

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
ROME = ZoneInfo("Europe/Rome")
IDS = {
    "behindbars-prod-collect": "collect",
    "behindbars-prod-generate-batch": "generate-batch",
    "bulletin-daily": "bulletin",
    "behindbars-prod-weekly": "weekly",
}
OK = {"healthy", "recovered", "pending"}


def utc(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def expected(start: datetime, end: datetime):
    # Generate UTC instants to keep the two autumn 02:00 slots distinct.
    current = start.replace(minute=0, second=0, microsecond=0)
    while current <= end:
        if current >= start:
            local = current.astimezone(ROME)
            yield "collect", current
            if local.hour == 10 and not local.minute:
                yield "generate-batch", current
                yield "bulletin", current
            if local.weekday() == 6 and local.hour == 8 and not local.minute:
                yield "weekly", current
        current += timedelta(minutes=30)


def evaluate(entries, start: datetime, now: datetime):
    # Ignore recent events until out-of-order attempts and application logs settle.
    cutoff = now - timedelta(minutes=5)
    attempts = defaultdict(list)
    results = defaultdict(list)
    batches = defaultdict(list)
    seen = set()
    for entry in entries:
        when = utc(entry["timestamp"])
        if when > cutoff:
            continue
        key = (entry["logName"], entry["insertId"], when)
        if key in seen:
            continue
        seen.add(key)
        payload = entry["jsonPayload"]
        labels = entry["resource"]["labels"]
        job = payload.get("job")
        if entry["resource"]["type"] == "cloud_scheduler_job":
            job = IDS.get(labels["job_id"])
            if job:
                attempts[job].append(
                    (
                        when,
                        payload["@type"].split(".")[-1],
                        entry.get("severity") == "ERROR"
                        or payload.get("status") not in (None, "", "OK"),
                    )
                )
        elif payload.get("event") == "scheduled_job_result" and payload.get("scheduled_at"):
            results[job].append((utc(payload["scheduled_at"]), when, payload))
        elif payload.get("event") == "batch_result" and payload.get("batch_id"):
            batches[job, payload["batch_id"]].append((when, payload["outcome"]))

    issues = set()
    completed = set()
    for job, at in expected(start, cutoff):
        end = at + (timedelta(minutes=30) if job == "collect" else timedelta(hours=4))
        evidence = [(time, kind, error) for time, kind, error in attempts[job] if at <= time < end]
        failures = sum(error for _, kind, error in evidence if kind == "AttemptFinished")
        http_ok = any(not error for _, kind, error in evidence if kind == "AttemptFinished")
        rows = sorted(
            ((time, p) for scheduled, time, p in results[job] if at <= scheduled < end),
            key=lambda r: r[0],
        )
        # Each submission has its own output. A later HTTP success can recover a failed attempt.
        submissions = [(when, p) for when, p in rows if p["outcome"] == "submitted"]
        successes = [
            (when, p)
            for when, p in rows
            if p["outcome"] in ("sent", "already_sent", "complete", "no_articles")
        ]
        checks = submissions or successes[-1:] or rows[-1:] or [(at, {})]
        for when, p in checks:
            batch = sorted(batches.get((job, p.get("batch_id")), []))
            outcome = batch[-1][1] if batch else None
            if any(state == "complete" for _, state in batch):
                outcome = "complete"
            state = classify(
                Slot(
                    job=job,
                    age_seconds=int((cutoff - at).total_seconds()),
                    started=bool(evidence),
                    failed_attempts=failures,
                    http_success=http_ok,
                    application=p.get("outcome"),
                    batch=outcome,
                    seconds_since_submission=int((cutoff - when).total_seconds()),
                )
            )
            if state not in OK:
                issues.add((job, at.isoformat(), state))
            if job == "collect" and outcome == "complete" and at >= cutoff - timedelta(days=1):
                completed.add(at)
    if cutoff - start >= timedelta(days=1) and not completed:
        issues.add(("collect", "last_24h", "stale_collection"))
    return sorted(issues)


def entries_since(start: datetime):
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/logging.read"])
    body = {
        "resourceNames": [os.environ["LOG_VIEW"]],
        "filter": f'timestamp >= "{start.isoformat()}"',
        "pageSize": 1000,
    }
    with AuthorizedSession(credentials) as session:
        while True:
            response = session.post(
                "https://logging.googleapis.com/v2/entries:list", json=body, timeout=20
            )
            response.raise_for_status()
            page = response.json()
            yield from page.get("entries", [])
            if not page.get("nextPageToken"):
                break
            body["pageToken"] = page["nextPageToken"]


@app.post("/")
def check():
    now = datetime.now(UTC)
    start = max(utc(os.environ["MONITOR_FROM"]), now - timedelta(days=28))
    try:
        # A reviewed disposition applies to one occurrence only, never to the job.
        resolved = set(json.loads(os.environ.get("RESOLVED_SLOTS", "[]")))
        problems = [
            (job, slot, reason)
            for job, slot, reason in evaluate(entries_since(start), start, now)
            if slot == "last_24h" or f"{job}/{slot}" not in resolved
        ]
    except Exception as exc:
        print(
            json.dumps(
                {"event": "watchdog_failed", "severity": "ERROR", "error_type": type(exc).__name__}
            ),
            flush=True,
        )
        return Response(status_code=503)
    # Bound notification volume even when many collect slots are missing.
    groups = defaultdict(list)
    for job, scheduled, reason in problems:
        groups[job, reason].append(scheduled)
    for (job, reason), slots in groups.items():
        print(
            json.dumps(
                {
                    "event": "watchdog_issue",
                    "job": job,
                    "oldest_slot": min(slots),
                    "count": len(slots),
                    "reason": reason,
                    "severity": "ERROR",
                }
            ),
            flush=True,
        )
    print(json.dumps({"event": "watchdog_heartbeat", "open_slots": len(problems)}), flush=True)
    return {"open_slots": len(problems)}
