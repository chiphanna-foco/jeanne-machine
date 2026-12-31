"""SQLAlchemy models per §5.3 of the build plan."""

from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Jurisdiction(Base):
    __tablename__ = "jurisdiction"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    level: Mapped[str] = mapped_column(
        Enum("federal", "state", "county", "city", "court", name="jurisdiction_level"),
        nullable=False,
    )
    state_code: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    fips_code: Mapped[str | None] = mapped_column(Text)
    lat: Mapped[float | None] = mapped_column()
    lng: Mapped[float | None] = mapped_column()
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("jurisdiction.id"))

    parent: Mapped["Jurisdiction | None"] = relationship("Jurisdiction", remote_side=[id])
    raw_documents: Mapped[list["RawDocument"]] = relationship(back_populates="jurisdiction")
    policy_items: Mapped[list["PolicyItem"]] = relationship(back_populates="jurisdiction")


class SourceAdapter(Base):
    __tablename__ = "source_adapter"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    raw_documents: Mapped[list["RawDocument"]] = relationship(back_populates="source_adapter")


class RawDocument(Base):
    __tablename__ = "raw_document"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_adapter_id: Mapped[int] = mapped_column(ForeignKey("source_adapter.id"), nullable=False)
    jurisdiction_id: Mapped[int | None] = mapped_column(ForeignKey("jurisdiction.id"))
    external_id: Mapped[str] = mapped_column(Text, nullable=False)
    url: Mapped[str | None] = mapped_column(Text)
    raw_s3_key: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Set by enrichment.pipeline.enrich_document after the classifier runs,
    # regardless of verdict. Used to exclude already-classified docs from
    # the enrichment queue so rejected docs don't get re-processed forever.
    classified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Runs whose model output for this doc stayed unparseable. The doc stays
    # queued until this reaches MAX_PARSE_ATTEMPTS (enrichment.pipeline).
    parse_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    content_hash: Mapped[str | None] = mapped_column(Text)
    raw_text: Mapped[str | None] = mapped_column(Text)

    source_adapter: Mapped["SourceAdapter"] = relationship(back_populates="raw_documents")
    jurisdiction: Mapped["Jurisdiction | None"] = relationship(back_populates="raw_documents")
    policy_item: Mapped["PolicyItem | None"] = relationship(back_populates="raw_document")


class PolicyItem(Base):
    __tablename__ = "policy_item"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    raw_document_id: Mapped[int] = mapped_column(
        ForeignKey("raw_document.id"), nullable=False, unique=True
    )
    jurisdiction_id: Mapped[int | None] = mapped_column(ForeignKey("jurisdiction.id"))
    title: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    full_text: Mapped[str | None] = mapped_column(Text)
    impact_score: Mapped[str] = mapped_column(
        Enum("low", "med", "high", name="impact_score"), nullable=False
    )
    impact_reasoning: Mapped[str | None] = mapped_column(Text)
    action_needed: Mapped[str | None] = mapped_column(
        Enum("inform", "monitor", "urgent", name="action_needed")
    )
    effective_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Which leases the change covers: signing_date | lease_start_date | now |
    # not_stated (leases/applicability.py). Null for items summarized before
    # 2026-12-21.
    applies_by: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Set when we've sent a Slack alert about this item's upcoming
    # effective_date, so we don't re-alert on every daily cron pass.
    effective_alert_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_url: Mapped[str | None] = mapped_column(Text)
    topic_tags: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    embedding = mapped_column(Vector(1536), nullable=True)

    raw_document: Mapped["RawDocument"] = relationship(back_populates="policy_item")
    jurisdiction: Mapped["Jurisdiction | None"] = relationship(back_populates="policy_items")


class Subscription(Base):
    __tablename__ = "subscription"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    frequency: Mapped[str] = mapped_column(
        Enum("daily", "weekly", name="digest_frequency"), nullable=False
    )
    jurisdictions: Mapped[list[int] | None] = mapped_column(ARRAY(Integer))
    topics: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    keywords: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class DigestSend(Base):
    __tablename__ = "digest_send"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        ForeignKey("subscription.id"), nullable=False
    )
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    item_ids: Mapped[list[int] | None] = mapped_column(ARRAY(Integer))
    message_id: Mapped[str | None] = mapped_column(Text)

    subscription: Mapped["Subscription"] = relationship()


class LawSnapshot(Base):
    """Per-jurisdiction, per-topic summary of the current state of law.

    Built by synthesizing all relevant PolicyItems for a (jurisdiction, topic)
    pair using AI. Refreshed weekly when new policy activity is detected.
    """

    __tablename__ = "law_snapshot"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    jurisdiction_id: Mapped[int] = mapped_column(
        ForeignKey("jurisdiction.id"), nullable=False
    )
    topic: Mapped[str] = mapped_column(Text, nullable=False)

    # AI-synthesized narrative describing the current state of law
    summary: Mapped[str] = mapped_column(Text, nullable=False)

    # Short headline for the topic (e.g. "Security deposits capped at 1 month's rent")
    headline: Mapped[str | None] = mapped_column(Text)

    # Key facts as structured list (bullets)
    key_facts: Mapped[list[str] | None] = mapped_column(ARRAY(Text))

    # Statutory/regulatory references mentioned in source items
    statutory_references: Mapped[list[str] | None] = mapped_column(ARRAY(Text))

    # The policy_item ids that fed into this synthesis
    source_item_ids: Mapped[list[int] | None] = mapped_column(ARRAY(Integer))

    # How confident the AI is that this accurately reflects current law
    # ("high" = multiple sources agree, "med" = single strong source,
    #  "low" = limited or conflicting information)
    confidence: Mapped[str] = mapped_column(
        Enum("low", "med", "high", name="law_confidence"), default="med"
    )

    # Warning text (e.g. "Based on recent activity only; does not reflect full statutory history")
    caveats: Mapped[str | None] = mapped_column(Text)

    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    jurisdiction: Mapped["Jurisdiction"] = relationship()


class ContentDraft(Base):
    """Draft blog post, help article or social content about a PolicyItem. Never published from here."""

    __tablename__ = "content_draft"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    policy_item_id: Mapped[int] = mapped_column(
        ForeignKey("policy_item.id"), nullable=False, unique=True
    )
    content_type: Mapped[str] = mapped_column(
        Enum("blog_post", "social_post", "newsletter_blurb", "help_article", name="content_type"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    seo_description: Mapped[str | None] = mapped_column(Text)
    suggested_tags: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    status: Mapped[str] = mapped_column(
        Enum("draft", "approved", "rejected", "published", name="draft_status"),
        default="draft",
    )
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    policy_item: Mapped["PolicyItem"] = relationship()


class CpiReading(Base):
    """A single CPI-U index reading from BLS, used to drive rent-cap math.

    California (AB 1482) and Oregon (SB 608/611) cap allowable rent increases
    at a fixed percentage plus the regional CPI change. We store the raw BLS
    index values here so the rent caps can be recomputed and Autopilot can
    read structured numbers.
    """

    __tablename__ = "cpi_reading"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    series_id: Mapped[str] = mapped_column(Text, nullable=False)
    area_name: Mapped[str] = mapped_column(Text, nullable=False)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    # BLS period code: M01-M12 monthly, M13 = annual average
    period: Mapped[str] = mapped_column(Text, nullable=False)
    period_name: Mapped[str | None] = mapped_column(Text)
    value: Mapped[float] = mapped_column(nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ItemFeedback(Base):
    """A 👍 / 👎 / 👀 signal on a tracked bill.

    Append-only (one row per click) so the history is auditable, like the
    TT-LLM signal_layer feedback log. The latest row per ``bill_key`` wins.

    Keyed on ``bill_key`` — the canonical, source-independent bill identity
    (e.g. ``CO:HB1045:2026`` from enrichment.triage.canonical_bill_key) — NOT
    on policy_item.id. policy_item.id changes every time a bill is
    re-classified (new raw doc → new PolicyItem row), so id-keyed feedback
    would orphan itself on the next pipeline run. bill_key is stable across
    re-runs, so a thumbs-down stays suppressed. item_id is kept only for
    reference/debugging.
    """

    __tablename__ = "item_feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    bill_key: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    # 'up' (relevant/useful) | 'down' (noise — suppress) | 'watching'
    label: Mapped[str] = mapped_column(
        Enum("up", "down", "watching", name="feedback_label"), nullable=False
    )
    note: Mapped[str | None] = mapped_column(Text)
    item_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SlackPost(Base):
    """Ledger of automated digest Slack posts — enforces the weekly post budget.

    The product rule (TurboTenant, 2026-06-13): at most N digest posts per ISO
    week (``settings.slack_weekly_post_budget``, default 2). One row per post.
    Durable so the cap survives container restarts and holds across every path
    that posts (twice-weekly digest cron, weekly-full pipeline, manual trigger).

    ``iso_year``/``iso_week`` are stored denormalized so "how many this week"
    is a trivial indexed count with no date math or timezone edge cases.
    """

    __tablename__ = "slack_post"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # What kind of post this was. Only "digest" is budget-governed today; the
    # column lets us add other categories (e.g. ops acks) without a migration.
    kind: Mapped[str] = mapped_column(Text, nullable=False, default="digest")
    item_count: Mapped[int] = mapped_column(Integer, default=0)
    iso_year: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    iso_week: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    posted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ApiUsage(Base):
    """Monthly query counter for metered upstream APIs — a durable budget guard.

    LegiScan's free key allows 10,000 queries/calendar-month (30,000 until
    2026-10-01) and blocks all bill data on overage (extra keys are forbidden).
    We self-throttle under that ceiling: one row per (provider, year, month)
    holds the running query count, bumped after every sweep, and the LegiScan
    adapters refuse to spend past ``settings.legiscan_effective_budget``. When
    LegiScan says we're over, the count is raised to the ceiling so later runs
    skip LegiScan until the 1st.

    ``year``/``month`` are stored denormalized (UTC) so "this month's spend" is
    a trivial indexed lookup with no date math — same pattern as SlackPost's
    iso_week. Counts every LegiScan op (getMasterList/getBill/getSearchRaw)
    across both adapters and every run path.
    """

    __tablename__ = "api_usage"
    __table_args__ = (
        UniqueConstraint("provider", "year", "month", name="uq_api_usage_period"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    year: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    month: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    query_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )



class LegiScanBill(Base):
    """The change_hash of every LegiScan bill we have fetched with getBill.

    The adapters skip getBill while a bill's current change_hash (from search
    or masterlist) matches the one here. Written for every fetch, whether or
    not ingest keeps the doc: ingest drops a doc whose text is unchanged, and
    before this table existed that left the stored hash stale, so the same
    bills were fetched again every run (~9,500 wasted queries in Nov 2026).
    """

    __tablename__ = "legiscan_bill"

    bill_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    change_hash: Mapped[str] = mapped_column(Text, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class LegiScanSearchCache(Base):
    """Latest getSearchRaw results per standing query.

    Reused for ``settings.legiscan_search_cache_hours`` so the search sweep and
    the daily pipeline don't both pay for the same 16 searches each day.
    ``results`` is a list of {bill_id, change_hash, relevance}.
    """

    __tablename__ = "legiscan_search_cache"

    query: Mapped[str] = mapped_column(Text, primary_key=True)
    results: Mapped[list] = mapped_column(JSON, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PipelineRun(Base):
    """The latest run of each background job kind ("daily", "search", ...).

    Run state used to live only in the API process, so a redeploy (every merge
    to main) wiped an in-flight daily run and its record. This row outlives the
    process: the run heartbeats into it, and after a restart the new process
    finds a running row whose heartbeat went stale, claims it, and resumes the
    run from ``progress`` (or marks it interrupted when it can't resume).

    ``owner`` is the API process (instance id) running it now. ``progress``
    holds what a resume needs: the counters so far, the adapters already
    ingested, and the phase (ingest or enrich). ``result`` is set at the end.
    """

    __tablename__ = "pipeline_run"

    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    run_token: Mapped[str] = mapped_column(Text, nullable=False)
    running: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    owner: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resumes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    params: Mapped[dict | None] = mapped_column(JSON)
    progress: Mapped[dict | None] = mapped_column(JSON)
    result: Mapped[dict | None] = mapped_column(JSON)


class LeaseInbox(Base):
    """Everything a lease approver posts in Slack, and every alert sent to Chip.

    See leases/inbox.py. ``outcome`` NULL = not handled yet; ``alerted_at``
    NULL = Chip not told yet. Both are retried by the sweep.
    """

    __tablename__ = "lease_inbox"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)  # message|edit|reaction|notice|marker
    channel: Mapped[str | None] = mapped_column(Text)
    ts: Mapped[str | None] = mapped_column(Text)
    thread_ts: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source: Mapped[str] = mapped_column(Text, nullable=False)  # event|sweep|bot
    proposal_id: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str | None] = mapped_column(Text)
    alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LeaseProposal(Base):
    """One state's batch of proposed lease changes, waiting on Jeanne in Slack.

    Flow (leases/slack_approval.py): the proposal is posted to Slack with
    Approve / Request changes buttons. An approver's button click, ✅ reaction
    or "approved" reply creates the GitHub issue. Any other reply from an
    approver is treated as requested changes: the draft is rewritten and the
    new version (a new row, ``parent_id`` set) is posted in the same thread,
    and this row becomes ``superseded``.

    ``status`` moves only through atomic compare-and-set updates, so a Slack
    retry or a click plus a reaction can never create two issues:
    pending -> creating -> issue_created | dry_run | pending (on error)
    pending -> redrafting -> superseded | pending (on error)
    """

    __tablename__ = "lease_proposal"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    questions: Mapped[list | None] = mapped_column(JSON)
    issue_body: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("lease_proposal.id"))
    slack_channel: Mapped[str | None] = mapped_column(Text)
    slack_ts: Mapped[str | None] = mapped_column(Text)
    thread_ts: Mapped[str | None] = mapped_column(Text)
    is_test: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Questions already answered: [{"question": ..., "answer": ...}], carried across versions.
    answers: Mapped[list | None] = mapped_column(JSON)
    # An approval that arrived while a message was still being read: {"user", "via"}.
    # It goes ahead only if that message turns out not to change the draft.
    held_approval: Mapped[dict | None] = mapped_column(JSON)
    status_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[str | None] = mapped_column(Text)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_via: Mapped[str | None] = mapped_column(Text)
    issue_url: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
