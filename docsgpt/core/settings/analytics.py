"""Conversation analytics: the tuning knobs of the background sweep that labels stored conversations.

Whether the decision model may label conversations at all is ``DECISION_ANALYTICS_ENABLED`` (decision model
settings); which agents are labelled, and with which topics, is each agent's own setting in the UI.
"""

from __future__ import annotations

import logging

from pydantic import Field, model_validator

from docsgpt.core.settings._shared import SettingsGroup

logger = logging.getLogger(__name__)

# (backfill, retention) pairs already warned about: a process builds Settings more than once (``docsgpt doctor``
# three times), and the same mismatch is one warning.
_WARNED_BACKFILL_CUTS: set[tuple[int, int]] = set()


class AnalyticsSettings(SettingsGroup):
    """How the analytics sweep runs; none of these are shown in the UI."""

    ANALYTICS_QUEUE: str = Field(
        default="analytics",
        description=(
            "Celery queue of the analytics sweep and the docs-gap digest. A sweep waits on decision-model calls for "
            "minutes: a bare prefork worker still consumes the queue and gives up one process to it during a "
            "backlog, `docsgpt worker` on the solo pool (macOS, Windows) leaves it to `docsgpt worker --analytics`, "
            "and a dedicated `-Q analytics -c 1` worker isolates it."
        ),
    )
    ANALYTICS_SWEEP_SECONDS: int = Field(
        default=300,
        ge=60,
        description="Seconds between two analytics sweeps; new labels appear within about two intervals.",
    )
    ANALYTICS_SWEEP_BUDGET_SECONDS: int = Field(
        default=240,
        ge=10,
        description=(
            "Seconds one sweep may spend starting decision-model calls; shorter than the interval, so sweeps do not "
            "queue up. A call started near the end may still run to its background deadline."
        ),
    )
    ANALYTICS_BATCH_STATES: int = Field(
        default=16,
        ge=1,
        le=64,
        description=(
            "States per decision-model call, about four turns: around 60 s of compute on 4 vCPU with "
            "arc53/arc-decide-0.4b-v0.3, within `DECISION_ANALYTICS_TIMEOUT` at the default share. Never more than "
            "DECISION_MAX_BATCH_STATES; below a message's states (up to four), a message is split across calls."
        ),
    )
    ANALYTICS_TURN_SETTLE_SECONDS: int = Field(
        default=60,
        ge=0,
        description="Seconds a message must be unchanged before it is labelled, so a retry or edit finishes first.",
    )
    ANALYTICS_CONVERSATION_IDLE_MINUTES: int = Field(
        default=30,
        ge=1,
        description="Minutes after its last message before a conversation's own labels (goal met, tags) are asked.",
    )
    ANALYTICS_RESOLUTION_WINDOW_HOURS: int = Field(
        default=24,
        ge=1,
        description="Hours of silence after which a conversation's resolution is no longer pending.",
    )
    ANALYTICS_BACKFILL_DAYS: int = Field(
        default=7,
        ge=1,
        description=(
            "Days back the sweep labels, newest first; also how far rows from an older model are relabelled. A value "
            "past ANALYTICS_RETENTION_DAYS is cut to it, with a warning."
        ),
    )
    ANALYTICS_RETENTION_DAYS: int = Field(
        default=90,
        ge=1,
        description=(
            "Days conversation labels are kept, by message time, before the cleanup task removes them; labels are "
            "also deleted with their conversation."
        ),
    )
    ANALYTICS_MAX_TOPICS: int = Field(
        default=15,
        ge=2,
        le=15,
        description=(
            "Most topics that don't overlap an agent's topic question offers: the decision model's 16 options less "
            "'none of these'. The owner's own topics come first; the agent's source folders fill what is left, "
            "largest first."
        ),
    )
    ANALYTICS_MAX_OVERLAPPING_TOPICS: int = Field(
        default=20,
        ge=0,
        le=50,
        description=(
            "Most topics that can overlap per agent; each is one more question per conversation. 0 turns them off."
        ),
    )
    ANALYTICS_FILTER_MIN_PROBABILITY: float = Field(
        default=0.5,
        gt=0.0,
        lt=1.0,
        description=(
            "Probability a label needs for the Logs label filter, its chips and the docs-gap examples. Rates never "
            "use it: they are sums of probabilities."
        ),
    )

    ANALYTICS_DISCOVERY_ENABLED: bool = Field(
        default=True,
        description=(
            "Group each agent's questions into discovered topics in Insights. Requires DECISION_ANALYTICS_ENABLED "
            "and pgvector in the DocsGPT database (migration 0077_discovered_topics). Discovery sends questions "
            "to the embedding model and examples to the agent owner's task model for naming."
        ),
    )
    ANALYTICS_DISCOVERY_MODEL: str = Field(
        default="ibm-granite/granite-embedding-311m-multilingual-r2",
        description=(
            "Embedding model discovery groups questions with, whatever EMBEDDINGS_NAME is: granite is multilingual, "
            "so a question asked in Spanish joins the same topic as one asked in English. The thresholds below are "
            "tuned for it. Loaded on the analytics worker, about 800 MB, only while a run is in progress; with "
            "EMBEDDINGS_BASE_URL set, the remote server must serve this model. Changing it starts every agent's "
            "discovered topics over."
        ),
    )
    ANALYTICS_DISCOVERY_SECONDS: int = Field(
        default=3600,
        ge=300,
        description=(
            "Seconds between two discovery runs. Each run embeds the questions labelled since the last one, puts them "
            "in the agent's existing topics, and regroups the agents due (ANALYTICS_DISCOVERY_REGROUP_DAYS)."
        ),
    )
    ANALYTICS_DISCOVERY_BATCH: int = Field(
        default=2000,
        ge=10,
        description="Most questions one discovery run embeds; a backlog is worked off over the next runs.",
    )
    ANALYTICS_DISCOVERY_REGROUP_DAYS: int = Field(
        default=7,
        ge=1,
        description=(
            "Days between two groupings of an agent's questions. Between them, new questions join the closest "
            "existing topic; a grouping finds the new ones."
        ),
    )
    ANALYTICS_DISCOVERY_WINDOW_DAYS: int = Field(
        default=28,
        ge=7,
        description="Days of questions a grouping reads, newest first, up to ANALYTICS_DISCOVERY_MAX_QUESTIONS.",
    )
    ANALYTICS_DISCOVERY_MAX_QUESTIONS: int = Field(
        default=4000,
        ge=100,
        le=20000,
        description=(
            "Most questions one grouping reads per agent. Memory grows with the square: 4000 questions take about "
            "64 MB for the moment the grouping runs."
        ),
    )
    ANALYTICS_DISCOVERY_MIN_CONVERSATIONS: int = Field(
        default=10,
        ge=2,
        description=(
            "Distinct conversations a group of questions needs before it is a discovered topic, is named and is "
            "shown. Keeps rare questions, which could point at one person, out of the topic list."
        ),
    )
    ANALYTICS_DISCOVERY_SIMILARITY: float = Field(
        default=0.38,
        gt=0.0,
        lt=1.0,
        description=(
            "Cosine similarity two questions need to start a group, after the model's common direction is removed. "
            "Higher makes smaller, tighter topics. Tuned for granite on mixed-language support traffic: questions "
            "about the same thing score about 0.4 to 0.6, unrelated ones about 0.0; at 0.3, neighbouring topics "
            "(API limits and webhooks) merge."
        ),
    )
    ANALYTICS_DISCOVERY_ASSIGN_SIMILARITY: float = Field(
        default=0.4,
        gt=0.0,
        lt=1.0,
        description=(
            "Cosine similarity a question needs to its topic's centre to join it; below, it counts as no topic "
            "until a grouping finds it one."
        ),
    )
    ANALYTICS_DISCOVERY_MATCH_SIMILARITY: float = Field(
        default=0.5,
        gt=0.0,
        lt=1.0,
        description=(
            "Cosine similarity a new grouping's topic needs to an earlier one to keep its id, name and history; "
            "below, it is a new topic."
        ),
    )
    ANALYTICS_TREND_WEEKS: int = Field(
        default=8,
        ge=2,
        le=12,
        description=(
            "Weeks before the last one that a topic's trend compares it with (rising or falling). Must fit in "
            "ANALYTICS_RETENTION_DAYS with the week itself; a longer value is cut to fit, with a warning."
        ),
    )
    ANALYTICS_TREND_MIN_QUESTIONS: int = Field(
        default=10,
        ge=1,
        description=(
            "Questions a topic needs in the week to be rising; to be falling, half as many on average in the weeks "
            "before."
        ),
    )

    @model_validator(mode="after")
    def _trend_within_retention(self) -> "AnalyticsSettings":
        """Cut ANALYTICS_TREND_WEEKS so the week and its baseline fit in ANALYTICS_RETENTION_DAYS.

        A short retention cuts the default quietly; a value the operator set is cut with a warning, once per
        process. A trend reads only the weeks that hold data, so a baseline that still does not fit (retention
        under three weeks) only gives fewer trends.

        Returns:
            These settings, with the trend's weeks no longer than retention allows.
        """
        # Fewer than 2 weeks of baseline is no trend at all (trends.MIN_HISTORY), so 2 stays the floor.
        fit = max(self.ANALYTICS_RETENTION_DAYS // 7 - 1, 2)
        if self.ANALYTICS_TREND_WEEKS > fit:
            cut = ("trend", self.ANALYTICS_TREND_WEEKS, self.ANALYTICS_RETENTION_DAYS)
            if "ANALYTICS_TREND_WEEKS" in self.model_fields_set and cut not in _WARNED_BACKFILL_CUTS:
                _WARNED_BACKFILL_CUTS.add(cut)
                logger.warning(
                    "ANALYTICS_TREND_WEEKS (%d) does not fit in ANALYTICS_RETENTION_DAYS (%d); comparing with %d weeks",
                    self.ANALYTICS_TREND_WEEKS, self.ANALYTICS_RETENTION_DAYS, fit,
                )
            self.ANALYTICS_TREND_WEEKS = fit
        return self

    @model_validator(mode="after")
    def _backfill_within_retention(self) -> "AnalyticsSettings":
        """Cut ANALYTICS_BACKFILL_DAYS to ANALYTICS_RETENTION_DAYS, with a warning, rather than refuse to start.

        Rows past retention are purged, so a longer backfill would label them again on every sweep. The
        mismatch must not stop the API, the worker or the CLI, which load these settings whether analytics is on
        or not. Each mismatch is logged once per process, however often the settings are built.

        Returns:
            These settings, with the backfill no longer than retention.
        """
        if self.ANALYTICS_BACKFILL_DAYS > self.ANALYTICS_RETENTION_DAYS:
            cut = (self.ANALYTICS_BACKFILL_DAYS, self.ANALYTICS_RETENTION_DAYS)
            if cut not in _WARNED_BACKFILL_CUTS:
                _WARNED_BACKFILL_CUTS.add(cut)
                logger.warning(
                    "ANALYTICS_BACKFILL_DAYS (%d) exceeds ANALYTICS_RETENTION_DAYS (%d); labelling %d days back",
                    *cut, self.ANALYTICS_RETENTION_DAYS,
                )
            self.ANALYTICS_BACKFILL_DAYS = self.ANALYTICS_RETENTION_DAYS
        return self
