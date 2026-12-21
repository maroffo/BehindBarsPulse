# ABOUTME: Weekly digest generator and pipeline for BehindBarsPulse.
# ABOUTME: Synthesizes daily bulletins into a weekly summary, saves to DB, returns results.

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated, Any

import structlog
from pydantic import BaseModel, Field, StringConstraints, ValidationError
from sqlalchemy import create_engine, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from behind_bars_pulse.ai.prompts import WEEKLY_DIGEST_PROMPT
from behind_bars_pulse.ai.service import AIService
from behind_bars_pulse.config import Settings, get_settings, make_sync_url
from behind_bars_pulse.db.models import Bulletin, Subscriber, WeeklyDigest
from behind_bars_pulse.email.sender import EmailSender
from behind_bars_pulse.models import NewsletterContext
from behind_bars_pulse.narrative.models import NarrativeContext
from behind_bars_pulse.narrative.storage import NarrativeStorage

log = structlog.get_logger()


class NoBulletinsError(ValueError):
    """The selected week contains no daily bulletins."""


class WeeklyDeliveryUncertain(RuntimeError):
    """Sending started or a legacy digest exists. Automatic replay is unsafe."""


_NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_Heading = Annotated[_NonEmpty, Field(max_length=500)]


class _Arc(BaseModel):
    arc_title: _NonEmpty
    summary: _NonEmpty
    article_refs: list[Annotated[int, Field(strict=True, ge=0)]]
    key_developments: list[_NonEmpty] = Field(default_factory=list)
    outlook: str = ""


class _Event(BaseModel):
    event: _NonEmpty
    date: date
    significance: str = ""


class _WeeklyResponse(BaseModel):
    weekly_title: _Heading
    weekly_subtitle: _Heading
    narrative_arcs: list[_Arc] = Field(min_length=1)
    weekly_reflection: _NonEmpty
    upcoming_events: list[_Event]


class WeeklyDigestContent:
    """Content for a weekly digest newsletter."""

    def __init__(
        self,
        weekly_title: str,
        weekly_subtitle: str,
        narrative_arcs: list[dict[str, Any]],
        weekly_reflection: str,
        upcoming_events: list[dict[str, Any]],
    ) -> None:
        self.weekly_title = weekly_title
        self.weekly_subtitle = weekly_subtitle
        self.narrative_arcs = narrative_arcs
        self.weekly_reflection = weekly_reflection
        self.upcoming_events = upcoming_events


class WeeklyDigestGenerator:
    """Generates weekly digest from daily bulletins and narrative context."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.ai_service = AIService(self.settings)
        self.storage = NarrativeStorage(self.settings)

    def generate(
        self,
        bulletins: list[Any],
        reference_date: date | None = None,
    ) -> WeeklyDigestContent:
        """Generate weekly digest content from daily bulletins.

        Args:
            bulletins: List of Bulletin ORM objects from the past week.
            reference_date: End date of the period. Defaults to today.

        Returns:
            WeeklyDigestContent with generated weekly summary.
        """
        reference_date = reference_date or date.today()

        log.info(
            "generating_weekly_digest",
            bulletin_count=len(bulletins),
            reference_date=reference_date.isoformat(),
        )

        if not bulletins:
            raise NoBulletinsError("No bulletins found for weekly digest")

        daily_summaries = self._build_summaries_from_bulletins(bulletins)
        log.info("daily_summaries_loaded", count=len(daily_summaries))

        # Build flat deduplicated article list from all bulletins
        all_articles = _build_article_list(daily_summaries)
        log.info("articles_collected_for_weekly", count=len(all_articles))

        # Load narrative context
        narrative_context = self.storage.load_context()
        log.info(
            "narrative_context_for_weekly",
            stories=len(narrative_context.ongoing_storylines),
            characters=len(narrative_context.key_characters),
        )

        # Generate weekly digest content
        prompt_data = self._build_prompt_data(
            daily_summaries, narrative_context, reference_date, all_articles
        )

        response = self.ai_service._generate(
            prompt=json.dumps(prompt_data, indent=2, ensure_ascii=False),
            system_prompt=WEEKLY_DIGEST_PROMPT,
            response_schema=_WeeklyResponse.model_json_schema(),
            sleep_after=False,
        )

        try:
            parsed = self.ai_service._parse_json_response(response)
            result = _WeeklyResponse.model_validate(parsed)
            arcs = [arc.model_dump() for arc in result.narrative_arcs]
            if any(
                idx >= len(all_articles)
                for arc in result.narrative_arcs
                for idx in arc.article_refs
            ):
                raise ValueError("Unknown article reference")
        except ValueError as exc:
            log.error(
                "weekly_response_invalid",
                error_type=type(exc).__name__,
                response_length=len(response),
                validation_errors=exc.error_count() if isinstance(exc, ValidationError) else None,
            )
            raise

        log.info("weekly_digest_generated")
        return WeeklyDigestContent(
            weekly_title=result.weekly_title,
            weekly_subtitle=result.weekly_subtitle,
            narrative_arcs=_resolve_article_refs(arcs, all_articles),
            weekly_reflection=result.weekly_reflection,
            upcoming_events=[event.model_dump(mode="json") for event in result.upcoming_events],
        )

    def _build_summaries_from_bulletins(
        self,
        bulletins: list[Any],
    ) -> list[dict[str, Any]]:
        """Build daily summary dicts from Bulletin ORM objects.

        Args:
            bulletins: List of Bulletin objects with issue_date, title,
                subtitle, content, press_review fields.

        Returns:
            List of summary dicts sorted by date ascending.
        """
        summaries = []
        for bulletin in bulletins:
            press_categories = []
            if bulletin.press_review:
                for cat in bulletin.press_review:
                    press_categories.append(
                        {
                            "category": cat.get("category", ""),
                            "comment": cat.get("comment", ""),
                            "articles": cat.get("articles", []),
                        }
                    )

            summaries.append(
                {
                    "date": bulletin.issue_date.isoformat(),
                    "title": bulletin.title,
                    "subtitle": bulletin.subtitle or "",
                    "editorial": bulletin.content,
                    "press_review": press_categories,
                }
            )

        return sorted(summaries, key=lambda x: x["date"])

    def _build_prompt_data(
        self,
        daily_summaries: list[dict[str, Any]],
        narrative_context: NarrativeContext,
        reference_date: date,
        all_articles: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Build the prompt data for weekly digest generation.

        Args:
            daily_summaries: List of daily bulletin summaries.
            narrative_context: Current narrative context.
            reference_date: Reference date for the digest.
            all_articles: Flat deduplicated article list with indices.

        Returns:
            Dictionary to be JSON-serialized as prompt.
        """
        # Get top stories by mention count
        top_stories = sorted(
            [s for s in narrative_context.ongoing_storylines if s.status == "active"],
            key=lambda s: s.mention_count,
            reverse=True,
        )[:5]

        # Get upcoming events
        upcoming = [
            f
            for f in narrative_context.get_pending_followups()
            if f.expected_date > reference_date
            and f.expected_date <= reference_date + timedelta(days=14)
        ]

        prompt = {
            "daily_summaries": daily_summaries,
            "narrative_context": {
                "top_stories": [
                    {
                        "topic": s.topic,
                        "summary": s.summary,
                        "mention_count": s.mention_count,
                        "impact_score": s.impact_score,
                        "first_seen": s.first_seen.isoformat(),
                        "last_update": s.last_update.isoformat(),
                    }
                    for s in top_stories
                ],
                "key_characters": [
                    {
                        "name": c.name,
                        "role": c.role,
                        "recent_positions": [
                            {"date": p.date.isoformat(), "stance": p.stance}
                            for p in c.positions[-3:]
                        ],
                    }
                    for c in narrative_context.key_characters[:5]
                ],
                "upcoming_events": [
                    {
                        "event": f.event,
                        "expected_date": f.expected_date.isoformat(),
                    }
                    for f in upcoming
                ],
            },
            "reference_date": reference_date.isoformat(),
        }

        if all_articles:
            prompt["all_articles"] = all_articles

        return prompt

    def build_email_context(
        self,
        content: WeeklyDigestContent,
        week_start: date,
        week_end: date,
    ) -> dict[str, Any]:
        """Build email template context for weekly digest.

        Args:
            content: Generated weekly digest content.
            week_start: Start date of the week.
            week_end: End date of the week.

        Returns:
            Dict with template variables for weekly_digest_template.
        """
        week_str = f"{week_start.strftime('%d.%m')} - {week_end.strftime('%d.%m.%Y')}"
        subject = f"BehindBars - Digest Settimanale - {week_str}"

        return {
            "subject": subject,
            "week_str": week_str,
            "weekly_title": content.weekly_title,
            "weekly_subtitle": content.weekly_subtitle,
            "narrative_arcs": content.narrative_arcs,
            "weekly_reflection": content.weekly_reflection,
            "upcoming_events": content.upcoming_events,
        }

    def build_context(
        self,
        content: WeeklyDigestContent,
        week_start: date,
        week_end: date,
    ) -> NewsletterContext:
        """Build email context for weekly digest.

        Args:
            content: Generated weekly digest content.
            week_start: Start date of the week.
            week_end: End date of the week.

        Returns:
            NewsletterContext suitable for email rendering.
        """
        week_str = f"{week_start.strftime('%d.%m')} - {week_end.strftime('%d.%m.%Y')}"
        subject = f"⚖️⛓️BehindBars - Digest Settimanale - {week_str}"

        # Format narrative arcs as opening
        opening_parts = []
        for arc in content.narrative_arcs:
            opening_parts.append(f"**{arc.get('arc_title', '')}**\n{arc.get('summary', '')}")

        opening = "\n\n".join(opening_parts) if opening_parts else content.weekly_reflection

        # Format upcoming events as part of closing
        closing_parts = [content.weekly_reflection]
        if content.upcoming_events:
            closing_parts.append("\n\n**Eventi in arrivo:**")
            for event in content.upcoming_events:
                closing_parts.append(f"- {event.get('event', '')} ({event.get('date', '')})")

        closing = "\n".join(closing_parts)

        return NewsletterContext(
            subject=subject,
            today_str=week_str,
            newsletter_title=content.weekly_title,
            newsletter_subtitle=content.weekly_subtitle,
            newsletter_opening=opening,
            newsletter_closing=closing,
            press_review=[],  # Weekly digest doesn't have press review categories
        )


def _build_article_list(daily_summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build a flat deduplicated article list from all bulletin summaries.

    Each article gets a sequential index for AI reference. Deduplicates by link URL.

    Returns:
        List of article dicts with idx, title, link, author, source, published_date.
    """
    all_articles: list[dict[str, Any]] = []
    seen_links: set[str] = set()
    for summary in daily_summaries:
        for cat in summary.get("press_review", []):
            for art in cat.get("articles", []):
                link = art.get("link", "")
                if link and link not in seen_links:
                    seen_links.add(link)
                    all_articles.append(
                        {
                            "idx": len(all_articles),
                            "title": art.get("title", ""),
                            "link": link,
                            "author": art.get("author", ""),
                            "source": art.get("source", ""),
                            "published_date": art.get("published_date", ""),
                        }
                    )
    return all_articles


def _resolve_article_refs(
    narrative_arcs: list[dict[str, Any]],
    all_articles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Resolve article_refs indices in narrative arcs to full article objects.

    Replaces each arc's ``article_refs`` (list of ints) with ``articles``
    (list of dicts with title, link, author, source). Invalid indices are skipped.

    Returns:
        The narrative_arcs list with ``articles`` populated and ``article_refs`` removed.
    """
    for arc in narrative_arcs:
        refs = arc.pop("article_refs", [])
        articles = []
        for raw_idx in refs:
            try:
                idx = int(raw_idx)
            except (ValueError, TypeError):
                continue
            if 0 <= idx < len(all_articles):
                art = all_articles[idx]
                articles.append(
                    {
                        "title": art["title"],
                        "link": art["link"],
                        "author": art.get("author", ""),
                        "source": art.get("source", ""),
                    }
                )
        arc["articles"] = articles
    return narrative_arcs


@dataclass
class WeeklyPipelineResult:
    """Result of the weekly digest pipeline."""

    content: WeeklyDigestContent
    email_context: dict[str, Any]
    recipients: list[str]
    week_start: date
    week_end: date


def run_weekly_pipeline(
    reference_date: date,
    settings: Settings | None = None,
) -> WeeklyPipelineResult:
    """Load and generate a digest. Previews never claim a delivery or change the archive."""
    settings = settings or get_settings()
    week_start = reference_date - timedelta(days=settings.weekly_lookback_days - 1)
    engine = create_engine(make_sync_url(settings.database_url))
    try:
        with Session(engine) as session:
            bulletins = list(
                session.scalars(
                    select(Bulletin)
                    .where(Bulletin.issue_date.between(week_start, reference_date))
                    .order_by(Bulletin.issue_date)
                )
            )
            log.info("weekly_data_loaded", bulletins=len(bulletins))
            if not bulletins:
                raise NoBulletinsError("No bulletins found for weekly digest")
            recipients = list(
                session.scalars(
                    select(Subscriber.email)
                    .where(Subscriber.confirmed.is_(True), Subscriber.unsubscribed_at.is_(None))
                    .distinct()
                )
            )
    finally:
        engine.dispose()

    generator = WeeklyDigestGenerator(settings)
    content = generator.generate(bulletins=bulletins, reference_date=reference_date)
    return WeeklyPipelineResult(
        content=content,
        email_context=generator.build_email_context(content, week_start, reference_date),
        recipients=recipients,
        week_start=week_start,
        week_end=reference_date,
    )


def _existing_delivery(status: str) -> str:
    if status == "sent":
        return "already_sent"
    if status == "no_subscribers":
        return status
    # Covers crashes, partial SMTP delivery, lost acknowledgement and pre-migration rows.
    raise WeeklyDeliveryUncertain("Verify delivery before any manual recovery")


def deliver_weekly(reference_date: date, settings: Settings | None = None) -> str:
    """Claim week_end atomically before handing any message to SMTP, for API and CLI."""
    settings = settings or get_settings()
    engine = create_engine(make_sync_url(settings.database_url))
    status_query = select(WeeklyDigest.delivery_status).where(
        WeeklyDigest.week_end == reference_date
    )
    stage = "lookup"
    try:
        with Session(engine) as session:
            status = session.scalar(status_query)
            if status is not None:
                return _existing_delivery(status)

        stage = "generate"
        result = run_weekly_pipeline(reference_date, settings)
        content = result.content
        stage = "save"
        with Session(engine) as session:
            digest_id = session.scalar(
                insert(WeeklyDigest)
                .values(
                    week_start=result.week_start,
                    week_end=result.week_end,
                    title=content.weekly_title,
                    subtitle=content.weekly_subtitle,
                    narrative_arcs=content.narrative_arcs,
                    weekly_reflection=content.weekly_reflection,
                    upcoming_events=content.upcoming_events,
                    delivery_status="sending" if result.recipients else "no_subscribers",
                )
                .on_conflict_do_nothing(index_elements=[WeeklyDigest.week_end])
                .returning(WeeklyDigest.id)
            )
            if digest_id is None:
                return _existing_delivery(session.execute(status_query).scalar_one())
            session.commit()
        log.info("weekly_digest_saved", week_end=reference_date.isoformat(), id=digest_id)
        if not result.recipients:
            return "no_subscribers"

        stage = "send"
        EmailSender(settings).send(
            result.email_context,
            recipients=result.recipients,
            html_template="weekly_digest_template.html",
            txt_template="weekly_digest_template.txt",
        )
        stage = "confirm"
        with Session(engine) as session:
            session.execute(
                update(WeeklyDigest)
                .where(WeeklyDigest.id == digest_id, WeeklyDigest.delivery_status == "sending")
                .values(delivery_status="sent")
                .returning(WeeklyDigest.id)
            ).scalar_one()
            session.commit()
        return "sent"
    except NoBulletinsError:
        raise
    except Exception as exc:
        log.error(
            "weekly_delivery_failed",
            stage=stage,
            error_type=type(exc).__name__,
            week_end=reference_date.isoformat(),
        )
        raise
    finally:
        engine.dispose()
