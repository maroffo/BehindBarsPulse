# ABOUTME: Test weekly data loading, preview isolation and durable SMTP claims.
# ABOUTME: SQLite exercises actual unique constraints. All mail and AI are mocked.

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, text

from behind_bars_pulse.newsletter import weekly

DAY = date(2026, 2, 10)


@pytest.fixture
def result():
    content = weekly.WeeklyDigestContent("Title", "Subtitle", [], "Reflection", [])
    return weekly.WeeklyPipelineResult(
        content, {"subject": "Test"}, ["mock@example.invalid"], date(2026, 2, 4), DAY
    )


def test_load_and_preview(mock_settings, result):
    bulletin = SimpleNamespace(issue_date=DAY)
    engine = MagicMock()
    with (
        patch.object(weekly, "create_engine", return_value=engine),
        patch.object(weekly, "Session") as sessions,
        patch.object(weekly, "WeeklyDigestGenerator") as generators,
    ):
        session = sessions.return_value.__enter__.return_value
        session.scalars.side_effect = [[bulletin], result.recipients]
        generator = generators.return_value
        generator.generate.return_value = result.content
        generator.build_email_context.return_value = result.email_context
        assert weekly.run_weekly_pipeline(DAY, mock_settings) == result
        generator.generate.assert_called_once_with(bulletins=[bulletin], reference_date=DAY)
        generator.build_email_context.assert_called_once_with(
            result.content, result.week_start, DAY
        )
        session.commit.assert_not_called()
        engine.dispose.assert_called_once()


def test_no_bulletins_before_ai(mock_settings):
    with (
        patch.object(weekly, "create_engine") as engine,
        patch.object(weekly, "Session") as sessions,
        patch.object(weekly, "WeeklyDigestGenerator") as generators,
        pytest.raises(weekly.NoBulletinsError),
    ):
        sessions.return_value.__enter__.return_value.scalars.return_value = []
        weekly.run_weekly_pipeline(DAY, mock_settings)
    generators.assert_not_called()
    engine.return_value.dispose.assert_called_once()


@pytest.fixture
def delivery(tmp_path, result):
    engine = create_engine(f"sqlite:///{tmp_path}/digest.db")
    with engine.begin() as conn:
        conn.execute(
            text("""CREATE TABLE weekly_digests (
            id INTEGER PRIMARY KEY, week_start DATE, week_end DATE UNIQUE, title TEXT,
            subtitle TEXT, narrative_arcs JSON, weekly_reflection TEXT, upcoming_events JSON,
            created_at TIMESTAMP, delivery_status TEXT NOT NULL DEFAULT 'legacy')""")
        )
    with (
        patch.object(weekly, "create_engine", return_value=engine),
        patch.object(weekly, "run_weekly_pipeline", return_value=result) as generate,
        patch.object(weekly, "EmailSender") as sender,
    ):
        yield engine, generate, sender.return_value.send
    engine.dispose()


def test_sent_week_is_not_replaced_or_resent(delivery, result):
    engine, generate, send = delivery
    assert weekly.deliver_weekly(DAY) == "sent"
    assert weekly.deliver_weekly(DAY) == "already_sent"
    generate.assert_called_once()
    send.assert_called_once_with(
        result.email_context,
        recipients=result.recipients,
        html_template="weekly_digest_template.html",
        txt_template="weekly_digest_template.txt",
    )
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT delivery_status FROM weekly_digests")).scalar_one() == "sent"
        )


def test_failed_send_remains_uncertain(delivery, capsys):
    engine, generate, send = delivery
    send.side_effect = ValueError("private@example.invalid")
    with pytest.raises(ValueError):
        weekly.deliver_weekly(DAY)
    with pytest.raises(weekly.WeeklyDeliveryUncertain):
        weekly.deliver_weekly(DAY)
    send.assert_called_once()
    generate.assert_called_once()
    output = capsys.readouterr().out
    assert "private@" not in output and "stage=send" in output
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT delivery_status FROM weekly_digests")).scalar_one()
            == "sending"
        )


def test_generation_can_recover_before_claim(delivery, result):
    _, generate, send = delivery
    generate.side_effect = [ValueError("generation"), result]
    with pytest.raises(ValueError, match="generation"):
        weekly.deliver_weekly(DAY)
    send.assert_not_called()
    assert weekly.deliver_weekly(DAY) == "sent"
    send.assert_called_once()


def test_concurrent_claim_and_legacy_rows_are_preserved(delivery, result):
    engine, generate, send = delivery

    def race(*_args):
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO weekly_digests (week_end) VALUES (:day)"),
                {"day": DAY.isoformat()},
            )
        return result

    generate.side_effect = race
    for _ in range(2):
        with pytest.raises(weekly.WeeklyDeliveryUncertain):
            weekly.deliver_weekly(DAY)
    generate.assert_called_once()
    send.assert_not_called()


def test_empty_list_never_uses_sender_default(delivery, result):
    _, _, send = delivery
    result.recipients = []
    assert weekly.deliver_weekly(DAY) == "no_subscribers"
    send.assert_not_called()
