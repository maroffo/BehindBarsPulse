# ABOUTME: Exercise the standalone function locally with stubbed cloud SDKs.
# ABOUTME: Verify correlated outcomes, immutable inputs and sanitized failures.

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from behind_bars_pulse.ai.batch import BatchInferenceService
from behind_bars_pulse.newsletter.generator import NewsletterGenerator


@pytest.fixture
def function(monkeypatch):
    monkeypatch.delenv("GCS_BUCKET", raising=False)
    spec = importlib.util.spec_from_file_location(
        "batch_function", Path(__file__).resolve().parents[1] / "functions/process-batch/main.py"
    )
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(
        sys.modules,
        {
            "functions_framework": SimpleNamespace(cloud_event=lambda f: f),
            "cloudevents.http": MagicMock(),
            "google.cloud.secretmanager": MagicMock(),
            "vertexai.language_models": MagicMock(),
        },
    ):
        spec.loader.exec_module(mod)
    return mod


def output(batch_id, collect=False):
    prefix = "collect/" if collect else ""
    return SimpleNamespace(
        data={
            "bucket": "test",
            "name": f"batch_jobs/{prefix}2026-03-08/{batch_id}/output/part.jsonl",
        }
    )


def row(name, value):
    return {
        "custom_id": name,
        "response": {"candidates": [{"content": {"parts": [{"text": value}]}}]},
    }


def test_daily_batch_limit(mock_settings, sample_enriched_articles):
    service = BatchInferenceService(mock_settings)
    requests = service.build_newsletter_batch(sample_enriched_articles, [])
    for request in requests:
        cfg = service._build_jsonl_request(request)["request"]["generationConfig"]
        assert cfg["maxOutputTokens"] == 32768
        assert cfg["responseSchema"]
    mock_settings.previous_issues_dir.mkdir()
    for i in range(9):
        (mock_settings.previous_issues_dir / f"{i}.txt").write_text(str(i))
    assert NewsletterGenerator(mock_settings).read_previous_issues(limit=7) == list("2345678")


def test_collector_batch_reads_own_artifacts(function, mock_settings, sample_article, capsys):
    mock_settings.gcs_bucket = "test"
    service = BatchInferenceService(mock_settings)
    assert service.batch_id != BatchInferenceService(mock_settings).batch_id
    event = output(service.batch_id, True)
    with patch.object(service, "_storage_client", MagicMock()):
        uri = service.upload_collector_artifacts(
            {"sample": sample_article}, function.extract_issue_date_from_path(event.data["name"])
        )
    with (
        patch.object(
            function, "download_batch_results", return_value=[row("enrich_article_abc", "{}")]
        ),
        patch.object(function, "download_raw_articles", return_value={}) as raw,
    ):
        function.process_batch_results(event)
    assert uri == f"gs://test/{raw.call_args.args[1]}/raw_articles.json"
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["batch_id"] == service.batch_id
    assert result["outcome"] == "invalid_output"


def test_invalid_newsletter_does_not_publish(function, capsys):
    with (
        patch.object(
            function,
            "download_batch_results",
            return_value=[row("newsletter_content", '{"title":"sensitive')],
        ),
        patch.object(function, "get_db_session") as db,
    ):
        function.process_batch_results(output("a" * 32))
        db.assert_not_called()
    logs = capsys.readouterr().out
    assert "sensitive" not in logs
    assert json.loads(logs.splitlines()[-1])["outcome"] == "invalid_output"


def test_complete_after_commit(function, capsys):
    rows = [
        row(
            "newsletter_content",
            json.dumps(dict.fromkeys(["title", "subtitle", "opening", "closing"], "mock")),
        ),
        row("press_review", "[{}]"),
    ]
    with (
        patch.object(function, "download_batch_results", return_value=rows),
        patch.object(function, "get_db_session") as db,
    ):
        function.process_batch_results(output("b" * 32))
        db.return_value.commit.assert_called_once()
        assert db.return_value.add.call_args.args[0].created_at is not None
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["outcome"] == "complete"


def test_eventarc_retry_does_not_leak_error(function, capsys):
    with (
        patch.object(function, "download_batch_results", side_effect=RuntimeError("sensitive")),
        pytest.raises(RuntimeError, match="Batch processing failed"),
    ):
        function.process_batch_results(output("c" * 32))
    logs = capsys.readouterr().out
    assert "sensitive" not in logs
    assert json.loads(logs.splitlines()[-1])["outcome"] == "failed"


def test_max_tokens_rejected_even_when_first_part_parses(function):
    result = row("newsletter_content", "{}")
    result["response"]["candidates"][0]["finishReason"] = "MAX_TOKENS"
    assert function.extract_text_from_result(result) is None


def test_legacy_output_prefix_can_drain(function):
    event = SimpleNamespace(
        data={"bucket": "test", "name": "batch_jobs/collect/2026-03-08/output/part.jsonl"}
    )
    with (
        patch.object(
            function, "download_batch_results", return_value=[row("enrich_article_abc", "{}")]
        ),
        patch.object(function, "download_raw_articles", return_value={}) as raw,
    ):
        function.process_batch_results(event)
    raw.assert_called_once_with("test", "batch_jobs/collect/2026-03-08")
