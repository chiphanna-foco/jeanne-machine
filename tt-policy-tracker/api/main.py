"""FastAPI internal API for the TT Policy Tracker."""

import asyncio
import hashlib
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import case, create_engine, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from enrichment.claude_client import EnrichmentAPIError, EnrichmentParseError
from storage.database import async_session, get_session
from storage.models import Base, Jurisdiction, LawSnapshot, PolicyItem, RawDocument, Subscription

logger = logging.getLogger(__name__)

STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}


# Idempotent column-level migrations for changes Base.metadata.create_all
# won't apply to existing tables. Each runs in its own transaction, so one
# failure can't skip the rest (on 2026-10-06 a single swallowed failure left
# raw_document.parse_failures missing and every ingest and enrich query broke).
SCHEMA_MIGRATIONS: list[tuple[str, str]] = [
    ("raw_document.classified_at",
     "ALTER TABLE raw_document ADD COLUMN IF NOT EXISTS classified_at TIMESTAMPTZ"),
    # Backfill: any raw_document that already has a policy_item was
    # successfully classified at some point. Mark it so we don't re-
    # classify it. Rejected docs we never tracked will get one final
    # re-classification pass (and then be permanently marked).
    ("raw_document.classified_at backfill",
     "UPDATE raw_document "
     "SET classified_at = COALESCE(classified_at, CURRENT_TIMESTAMP) "
     "WHERE id IN (SELECT raw_document_id FROM policy_item) "
     "AND classified_at IS NULL"),
    ("policy_item.effective_alert_sent_at",
     "ALTER TABLE policy_item ADD COLUMN IF NOT EXISTS effective_alert_sent_at TIMESTAMPTZ"),
    ("raw_document.parse_failures",
     "ALTER TABLE raw_document ADD COLUMN IF NOT EXISTS parse_failures INTEGER NOT NULL DEFAULT 0"),
    ("policy_item.applies_by",
     "ALTER TABLE policy_item ADD COLUMN IF NOT EXISTS applies_by TEXT"),
    ("lease_proposal.answers",
     "ALTER TABLE lease_proposal ADD COLUMN IF NOT EXISTS answers JSON"),
    ("lease_proposal.held_approval",
     "ALTER TABLE lease_proposal ADD COLUMN IF NOT EXISTS held_approval JSON"),
    ("lease_proposal.status_at",
     "ALTER TABLE lease_proposal ADD COLUMN IF NOT EXISTS status_at TIMESTAMPTZ"),
    # create_all never adds a value to an existing Postgres enum.
    ("content_type help_article",
     "ALTER TYPE content_type ADD VALUE IF NOT EXISTS 'help_article'"),
]

# Result of the last migration pass, reported by /health and /admin/migrate.
_migration_status: dict = {"ok": None, "ran_at": None, "steps": []}


def run_schema_migrations(attempts: int = 3, lock_timeout_s: int = 10) -> dict:
    """Apply SCHEMA_MIGRATIONS, each in its own transaction, and record the result.

    ALTER TABLE needs an exclusive lock, so a step is bounded by lock_timeout
    and retried rather than hanging startup behind a long-running query.
    """
    import time

    global _migration_status
    steps: list[dict] = []
    try:
        sync_engine = create_engine(settings.sync_database_url)
    except Exception as e:
        error = f"{type(e).__name__}: {str(e)[:300]}"
        logger.error(f"Schema migration could not connect: {error}")
        _migration_status = {
            "ok": False,
            "ran_at": datetime.utcnow().isoformat(),
            "steps": [{"step": "create engine", "ok": False, "error": error}],
        }
        return _migration_status
    try:
        plan = [
            ("vector extension", "CREATE EXTENSION IF NOT EXISTS vector"),
            ("create_all", None),
            *SCHEMA_MIGRATIONS,
        ]
        for name, sql in plan:
            error = None
            for attempt in range(1, attempts + 1):
                try:
                    if sql is None:
                        Base.metadata.create_all(sync_engine)
                    else:
                        with sync_engine.begin() as conn:
                            conn.execute(text(f"SET LOCAL lock_timeout = '{lock_timeout_s}s'"))
                            conn.execute(text(sql))
                    error = None
                    break
                except Exception as e:
                    error = f"{type(e).__name__}: {str(e)[:300]}"
                    logger.warning(f"Migration '{name}' attempt {attempt}/{attempts} failed: {error}")
                    if attempt < attempts:
                        time.sleep(2 * attempt)
            steps.append({"step": name, "ok": error is None, **({"error": error} if error else {})})
    finally:
        sync_engine.dispose()
    # The vector extension may be unavailable to this role; only the
    # table/column steps decide whether the schema matches the code.
    ok = all(s["ok"] for s in steps if s["step"] != "vector extension")
    _migration_status = {"ok": ok, "ran_at": datetime.utcnow().isoformat(), "steps": steps}
    if ok:
        logger.info("Database tables ready")
    else:
        logger.error(f"Schema migration incomplete: {[s for s in steps if not s['ok']]}")
    return _migration_status


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Run DB migrations / table creation on startup."""
    if not settings.anthropic_api_key:
        # Not fatal: the dashboard and API still work. Every enrichment call
        # fails fast as an api_error, so the daily run goes red.
        logger.error(
            "ANTHROPIC_API_KEY is not set: enrichment will fail and docs stay queued"
        )
    try:
        run_schema_migrations()
    except Exception as e:
        logger.error(f"Auto-migration on startup failed: {e}")
    # Heartbeats this process's runs into pipeline_run, and resumes a daily
    # run that a redeploy killed in the previous process.
    supervisor = asyncio.create_task(_run_supervisor())
    # Re-reads the lease channel every 5 minutes for anything Slack's events missed.
    lease_sweeps = asyncio.create_task(run_inbox_sweeps())
    yield
    supervisor.cancel()
    lease_sweeps.cancel()


app = FastAPI(
    title="TT Policy Tracker API",
    description="Internal API for the TurboTenant Legislative Policy Tracker",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from api.routes_items_drafts import install_api_key_guard, router as items_drafts_router  # noqa: E402

install_api_key_guard(app)  # X-Jeanne-Key on /api/*; /health and /admin/* unchanged
app.include_router(items_drafts_router)

from api.routes_lease_approval import (  # noqa: E402
    inbox_health,
    router as lease_approval_router,
    run_inbox_sweeps,
)

app.include_router(lease_approval_router)  # /slack/*, /api/lease-proposals, /admin/lease-*


# ── Health ──────────────────────────────────────────────────────────


@app.get("/health")
async def health():
    # Model IDs and the deployed commit are not secret; they answer "which
    # code and which models are live?" without an admin token. The key
    # itself is only reported as present or absent.
    return {
        "status": "ok",
        "service": "jeanne-machine",
        "git_sha": os.environ.get("RAILWAY_GIT_COMMIT_SHA") or "unknown",
        "classifier_model": settings.classifier_model,
        "summarizer_model": settings.summarizer_model,
        "synthesizer_model": settings.law_synth_model,
        "drafter_model": settings.drafter_model,
        "anthropic_key_configured": bool(settings.anthropic_api_key),
        # False means the DB is missing a column the code reads; runs will fail.
        "schema_ok": _migration_status["ok"],
        # ok=false means Jeanne's lease messages may be going unread (leases/inbox.py).
        "lease_inbox": inbox_health(),
    }


@app.get("/")
async def root():
    return {
        "service": "Jeanne Machine API",
        "status": "ok",
        "dashboard": "https://jeanne-machine.vercel.app",
        "docs": "/docs",
    }


# ── Policy Items ────────────────────────────────────────────────────


def _policy_item_dict(item: "PolicyItem") -> dict:
    return {
        "id": item.id,
        "title": item.title,
        "summary": item.summary,
        "impact_score": item.impact_score,
        "impact_reasoning": item.impact_reasoning,
        "action_needed": item.action_needed,
        "topics": item.topic_tags,
        "source_url": item.source_url,
        "effective_date": item.effective_date.isoformat() if item.effective_date else None,
        "applies_by": item.applies_by,
        "published_at": item.published_at.isoformat() if item.published_at else None,
        "discovered_at": item.discovered_at.isoformat() if item.discovered_at else None,
        "jurisdiction_id": item.jurisdiction_id,
    }


# Upper bound on rows scanned when de-duping the full filtered set in Python.
_DEDUPE_SCAN_CAP = 2000


async def _latest_feedback(session: AsyncSession, state: str | None = None) -> dict[str, str]:
    """{bill_key: latest_label} from the append-only item_feedback log.

    Last write per bill_key wins. Optional `state` filters by the CO:/WA:
    prefix the canonical bill key carries.
    """
    from storage.models import ItemFeedback

    rows = (
        await session.execute(
            select(ItemFeedback.bill_key, ItemFeedback.label).order_by(
                ItemFeedback.created_at.asc()
            )
        )
    ).all()
    prefix = f"{state.upper()}:" if state else None
    fb: dict[str, str] = {}
    for bill_key, label in rows:
        if prefix and not bill_key.upper().startswith(prefix):
            continue
        fb[bill_key] = label
    return fb


@app.get("/api/items")
async def list_items(
    topic: str | None = None,
    impact: str | None = None,
    jurisdiction_id: int | None = None,
    state: str | None = None,
    since: str | None = None,
    action_needed: str | None = None,
    sort: str = Query(default="discovered"),
    dedupe: bool = Query(default=True),
    include_dismissed: bool = Query(default=False),
    limit: int = Query(default=50, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
):
    """List policy items with optional filters.

    `action_needed` accepts a single value or comma-separated values, e.g.
    `inform,urgent` to fetch items the classifier flagged as passed laws
    or as needing action now.

    `sort`: "discovered" (default, newest first) or "effective" — what's about
    to become binding: upcoming effective dates soonest-first, then recently
    effective (newest first), then undated watchlist items. NOT a plain date
    ascension — that would surface decade-old laws first.

    `dedupe` (default true): collapse multiple records of the same bill (e.g.
    a bill ingested via both LegiScan and Open States) to one, so the list
    isn't noisy with duplicates. Set false for the raw, un-collapsed list.
    """
    # Both sort modes fetch in discovered order; "effective" is applied in
    # Python below (future-first grouping doesn't map cleanly to one ORDER BY).
    query = select(PolicyItem).order_by(PolicyItem.discovered_at.desc())

    if topic:
        query = query.where(PolicyItem.topic_tags.contains([topic]))
    if impact:
        query = query.where(PolicyItem.impact_score == impact)
    if jurisdiction_id:
        query = query.where(PolicyItem.jurisdiction_id == jurisdiction_id)
    if state:
        query = query.join(Jurisdiction).where(Jurisdiction.state_code == state.upper())
    if since:
        try:
            since_dt = datetime.fromisoformat(since)
            query = query.where(PolicyItem.discovered_at >= since_dt)
        except ValueError:
            pass
    if action_needed:
        needed_list = [s.strip() for s in action_needed.split(",") if s.strip()]
        if len(needed_list) == 1:
            query = query.where(PolicyItem.action_needed == needed_list[0])
        elif needed_list:
            query = query.where(PolicyItem.action_needed.in_(needed_list))

    if dedupe:
        # De-dup needs the whole filtered set, so fetch it (capped), collapse by
        # canonical bill, suppress 👎'd bills, then paginate for a correct total.
        from enrichment.feedback import annotate_and_suppress
        from enrichment.triage import dedupe_items, make_effective_sort_key

        rows = (await session.execute(query.limit(_DEDUPE_SCAN_CAP))).scalars().all()
        all_items = [_policy_item_dict(it) for it in rows]
        deduped, _removed = dedupe_items(all_items)
        fb = await _latest_feedback(session)
        visible = annotate_and_suppress(deduped, fb, include_dismissed)
        if sort == "effective":
            visible.sort(key=make_effective_sort_key(datetime.utcnow()))
        return {
            "total": len(visible),
            "offset": offset,
            "limit": limit,
            "items": visible[offset : offset + limit],
        }

    # Raw, un-collapsed view: show every record (incl. dismissed), tagged with
    # its current label but not suppressed.
    from enrichment.feedback import annotate_and_suppress
    from enrichment.triage import make_effective_sort_key

    total_q = select(func.count()).select_from(query.subquery())
    total = (await session.execute(total_q)).scalar() or 0
    if sort == "effective":
        rows = (await session.execute(query.limit(_DEDUPE_SCAN_CAP))).scalars().all()
        fb = await _latest_feedback(session)
        items = annotate_and_suppress(
            [_policy_item_dict(it) for it in rows], fb, include_dismissed=True
        )
        items.sort(key=make_effective_sort_key(datetime.utcnow()))
        return {"total": total, "offset": offset, "limit": limit,
                "items": items[offset : offset + limit]}
    result = await session.execute(query.offset(offset).limit(limit))
    fb = await _latest_feedback(session)
    items = annotate_and_suppress(
        [_policy_item_dict(it) for it in result.scalars().all()], fb, include_dismissed=True
    )
    return {"total": total, "offset": offset, "limit": limit, "items": items}


@app.get("/api/items/triage")
async def triage_items(
    state: str | None = None,
    horizon_months: int = Query(default=6, ge=1, le=24),
    session: AsyncSession = Depends(get_session),
):
    """Prioritized 'what matters' view: de-duped and bucketed.

    Buckets (from the classifier's action_needed + effective_date horizon):
      - act_now : urgent — enacted or imminent laws to handle soon
      - monitor : active bills worth watching
      - fyi     : dead / postponed / niche — noise you can skim

    Cross-source duplicates of the same bill are collapsed (e.g. a bill seen
    via both LegiScan and Open States), and 👎'd bills are suppressed.
    Optional ?state=co to scope.
    """
    from enrichment.feedback import annotate_and_suppress
    from enrichment.triage import triage

    query = select(PolicyItem).order_by(PolicyItem.discovered_at.desc())
    if state:
        query = query.join(Jurisdiction).where(Jurisdiction.state_code == state.upper())
    rows = (await session.execute(query.limit(_DEDUPE_SCAN_CAP))).scalars().all()
    fb = await _latest_feedback(session, state)
    items = annotate_and_suppress([_policy_item_dict(it) for it in rows], fb)
    return triage(items, datetime.utcnow(), horizon_months)


@app.post("/api/items/{item_id}/feedback")
async def submit_feedback(
    item_id: int,
    label: str,
    note: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    """Record a 👍 / 👎 / 👀 on an item.

    Stored against the item's *canonical bill key* (stable across re-runs),
    not policy_item.id, so a 👎 keeps suppressing the bill after re-ingest.
      POST /api/items/137/feedback?label=down
    """
    from enrichment.triage import canonical_bill_key
    from storage.models import ItemFeedback

    if label not in ("up", "down", "watching"):
        return JSONResponse(
            status_code=400, content={"error": "label must be one of up|down|watching"}
        )
    item = (
        await session.execute(select(PolicyItem).where(PolicyItem.id == item_id))
    ).scalar_one_or_none()
    if item is None:
        return JSONResponse(status_code=404, content={"error": "item not found"})

    bill_key = canonical_bill_key(item.source_url) or f"item:{item_id}"
    session.add(ItemFeedback(bill_key=bill_key, label=label, note=note, item_id=item_id))
    await session.commit()
    return {"ok": True, "bill_key": bill_key, "label": label}


@app.get("/api/feedback/precision")
async def feedback_precision(
    state: str | None = None, session: AsyncSession = Depends(get_session)
):
    """Trust metric: up / (up + down) over the latest label per bill."""
    from collections import Counter

    from enrichment.feedback import precision

    fb = await _latest_feedback(session, state)
    labels = list(fb.values())
    return {
        "precision": precision(labels),
        "counts": dict(Counter(labels)),
        "bills_rated": len(fb),
    }


@app.get("/api/items/{item_id}")
async def get_item(item_id: int, session: AsyncSession = Depends(get_session)):
    """Get a single policy item by ID."""
    result = await session.execute(select(PolicyItem).where(PolicyItem.id == item_id))
    item = result.scalar_one_or_none()
    if not item:
        return {"error": "not found"}, 404

    return {
        "id": item.id,
        "title": item.title,
        "summary": item.summary,
        "full_text": item.full_text,
        "impact_score": item.impact_score,
        "impact_reasoning": item.impact_reasoning,
        "action_needed": item.action_needed,
        "topics": item.topic_tags,
        "source_url": item.source_url,
        "effective_date": item.effective_date.isoformat() if item.effective_date else None,
        "applies_by": item.applies_by,
        "published_at": item.published_at.isoformat() if item.published_at else None,
        "discovered_at": item.discovered_at.isoformat() if item.discovered_at else None,
        "jurisdiction_id": item.jurisdiction_id,
    }


# ── Jurisdictions ───────────────────────────────────────────────────


@app.get("/api/jurisdictions")
async def list_jurisdictions(
    level: str | None = None,
    state: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    """List jurisdictions."""
    query = select(Jurisdiction).order_by(Jurisdiction.level, Jurisdiction.name)
    if level:
        query = query.where(Jurisdiction.level == level)
    if state:
        query = query.where(Jurisdiction.state_code == state.upper())

    result = await session.execute(query)
    jurisdictions = result.scalars().all()

    return {
        "jurisdictions": [
            {
                "id": j.id,
                "name": j.name,
                "level": j.level,
                "state_code": j.state_code,
            }
            for j in jurisdictions
        ]
    }


# ── Subscriptions ──────────────────────────────────────────────────


@app.get("/api/subscriptions")
async def list_subscriptions(session: AsyncSession = Depends(get_session)):
    result = await session.execute(select(Subscription).where(Subscription.active.is_(True)))
    subs = result.scalars().all()
    return {
        "subscriptions": [
            {
                "id": s.id,
                "user_id": s.user_id,
                "email": s.email,
                "frequency": s.frequency,
                "topics": s.topics,
                "jurisdictions": s.jurisdictions,
                "active": s.active,
                "last_sent_at": s.last_sent_at.isoformat() if s.last_sent_at else None,
            }
            for s in subs
        ]
    }


@app.post("/api/subscriptions")
async def create_subscription(
    user_id: str,
    email: str,
    frequency: str = "weekly",
    topics: list[str] | None = None,
    jurisdiction_ids: list[int] | None = None,
    session: AsyncSession = Depends(get_session),
):
    sub = Subscription(
        user_id=user_id,
        email=email,
        frequency=frequency,
        topics=topics,
        jurisdictions=jurisdiction_ids,
        active=True,
    )
    session.add(sub)
    await session.commit()
    return {"id": sub.id, "status": "created"}


# ── Stats ──────────────────────────────────────────────────────────


@app.get("/api/stats")
async def get_stats(session: AsyncSession = Depends(get_session)):
    """Dashboard stats."""
    total_items = (await session.execute(select(func.count(PolicyItem.id)))).scalar() or 0
    high_impact = (
        await session.execute(
            select(func.count(PolicyItem.id)).where(PolicyItem.impact_score == "high")
        )
    ).scalar() or 0
    total_jurisdictions = (
        await session.execute(select(func.count(Jurisdiction.id)))
    ).scalar() or 0

    return {
        "total_items": total_items,
        "high_impact_items": high_impact,
        "total_jurisdictions": total_jurisdictions,
    }


# ── Admin: Pipeline Triggers ──────────────────────────────────────


def _check_admin_token(token: str | None) -> bool:
    """Verify admin token. If no token is configured, allow access (dev mode)."""
    if not settings.admin_token:
        return True
    return token == settings.admin_token


@app.get("/admin/run-pipeline")
async def run_pipeline(
    days_back: int = Query(default=30, le=730),
    batch_size: int = Query(default=50, le=200),
    state: list[str] = Query(default=[]),
    token: str | None = Query(default=None),
):
    """Trigger ingestion + enrichment in one call.

    Usage:
      /admin/run-pipeline?days_back=30&batch_size=50&token=YOUR_TOKEN

    Optional `state` (repeatable): restrict OpenStates ingest to these
    two-letter state codes only and skip the other adapters. Useful for
    targeted backfill without waiting on a full 50-state run.
      /admin/run-pipeline?days_back=365&state=wa&state=ca&token=...
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    states_filter = [s.lower() for s in state] if state else None
    asyncio.create_task(_run_pipeline_task(days_back, batch_size, states_filter))

    return {
        "status": "started",
        "message": (
            f"Pipeline started: ingesting {days_back} days back"
            + (f" (states={states_filter})" if states_filter else "")
            + f", then enriching up to {batch_size} docs. Check /admin/pipeline-status for progress."
        ),
    }


# Simple in-memory status tracking
_pipeline_status = {"running": False, "last_run": None, "last_result": None}
# Last run per kind ("daily", "weekly_full", "search", ...) that THIS process
# ran. _pipeline_status is overwritten by whichever task ran last (the search
# sweep, for one), so the daily cron's verify step reads its own record from
# last_by_kind. Each record is also written to the pipeline_run table (see
# api/run_store.py), which outlives a redeploy: /admin/pipeline-status reads
# the table, and _run_supervisor resumes a daily run a restart killed.
_last_runs: dict[str, dict] = {}
# Live progress of this process's runs, by kind: what a resume needs
# (counters so far, adapters already ingested, phase). Heartbeats save it.
_run_progress: dict[str, dict] = {}
# Identifies this API process as the owner of the runs it heartbeats.
INSTANCE_ID = f"{os.environ.get('RAILWAY_DEPLOYMENT_ID', 'local')[:12]}-{uuid.uuid4().hex[:8]}"
# A daily run is resumed at most this many times; after that it is closed as
# interrupted (red) rather than chasing a crash loop.
MAX_RUN_RESUMES = 2

from api.run_store import HEARTBEAT_SECONDS, RunStore  # noqa: E402

_run_store = RunStore(async_session)


_run_seq = 0


def _start_run(kind: str | None, run_token: str | None = None) -> str | None:
    """Claim the `kind` record for a new run. Returns the run's token."""
    global _run_seq
    if not kind:
        return run_token
    if run_token is None:
        _run_seq += 1
        run_token = f"{datetime.utcnow().isoformat()}#{_run_seq}"
    _last_runs[kind] = {
        "run_token": run_token,
        "running": True,
        "finished_at": None,
        "result": None,
    }
    return run_token


async def _begin_run(
    kind: str | None, run_token: str | None = None, params: dict | None = None
) -> str | None:
    """_start_run, and write the new run to pipeline_run before returning."""
    run_token = _start_run(kind, run_token)
    if kind:
        await _run_store.save(
            kind, run_token, INSTANCE_ID, running=True, params=params, new_run=True
        )
    return run_token


async def _end_run(kind: str | None, run_token: str | None, results: dict) -> None:
    """_finish_run, and write the result to pipeline_run."""
    _finish_run(kind, run_token, results)
    if not kind:
        return
    if (_run_progress.get(kind) or {}).get("run_token") == run_token:
        _run_progress.pop(kind, None)
    await _run_store.save(kind, run_token, INSTANCE_ID, running=False, result=_jsonable(results))


def _jsonable(value):
    """A JSON-safe copy (the live results dict keeps changing under us)."""
    import json

    return json.loads(json.dumps(value, default=str))


async def _heartbeat_runs() -> None:
    """Touch every run this process is running, saving its progress."""
    for kind, rec in list(_last_runs.items()):
        if not rec.get("running"):
            continue
        prog = _run_progress.get(kind)
        if prog and prog.get("run_token") != rec["run_token"]:
            prog = None
        await _run_store.save(
            kind,
            rec["run_token"],
            INSTANCE_ID,
            running=True,
            progress=_jsonable({k: v for k, v in prog.items() if k != "run_token"}) if prog else None,
        )


async def _take_over_stale_runs() -> list[str]:
    """Claim runs whose process died; resume a daily run, close the rest.

    Returns what it did, one line per run, for logs and tests.
    """
    actions = []
    for row in await _run_store.find_stale(INSTANCE_ID):
        if not await _run_store.claim(row, INSTANCE_ID):
            continue
        resumes = (row.resumes or 0) + 1
        params = row.params or {}
        progress = row.progress or {}
        if params.get("task") == "pipeline" and resumes <= MAX_RUN_RESUMES:
            msg = f"{row.kind}: resuming run {row.run_token} (resume {resumes} of {MAX_RUN_RESUMES})"
            logger.warning(f"Restart recovery: {msg}")
            _start_run(row.kind, row.run_token)
            _last_runs[row.kind]["resumes"] = resumes
            asyncio.create_task(
                _run_pipeline_task(
                    days_back=params.get("days_back", 3),
                    batch_size=params.get("batch_size", 300),
                    states_filter=params.get("states_filter"),
                    run_kind=row.kind,
                    run_token=row.run_token,
                    resume={"progress": progress, "resumes": resumes, "started_at": row.started_at},
                )
            )
        else:
            why = (
                f"resumed {MAX_RUN_RESUMES} times already" if params.get("task") == "pipeline"
                else "this kind of run can't resume"
            )
            msg = f"{row.kind}: run {row.run_token} interrupted by an API restart ({why})"
            logger.error(f"Restart recovery: {msg}")
            results = dict(progress.get("results") or {})
            results["interrupted"] = True
            results["errors"] = list(results.get("errors") or []) + [msg]
            await _run_store.save(
                row.kind, row.run_token, INSTANCE_ID, running=False, result=results
            )
        actions.append(msg)
    return actions


async def _run_supervisor() -> None:
    """Background loop for the life of the process: heartbeat, then recover."""
    tick = 0
    while True:
        try:
            await _heartbeat_runs()
            # Recovery every other beat. The first check waits a full beat so
            # a process that just started doesn't race the old one's exit.
            if tick % 2 == 1:
                await _take_over_stale_runs()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # never let the supervisor die
            logger.error(f"Run supervisor: {type(e).__name__}: {e}")
        tick += 1
        await asyncio.sleep(HEARTBEAT_SECONDS)


def _finish_run(kind: str | None, run_token: str | None, results: dict) -> None:
    """Store a run's result, but only if the record still belongs to that run.

    A slow older task must not overwrite a newer run's record.
    """
    if not kind:
        return
    current = _last_runs.get(kind)
    if current is None or current.get("run_token") != run_token:
        logger.warning(f"Run record for {kind} belongs to a newer run; not overwriting")
        return
    _last_runs[kind] = {
        "run_token": run_token,
        "running": False,
        "finished_at": datetime.utcnow().isoformat(),
        "result": results,
    }


@app.get("/admin/pipeline-status")
async def pipeline_status(token: str | None = Query(default=None)):
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})
    # The table has every kind's latest run, including runs that outlived the
    # process that started them. This process's own live records are fresher
    # (heartbeats are 30 s apart), so they win for the same run.
    stored = await _run_store.load_all()
    by_kind = dict(stored or {})
    for kind, rec in _last_runs.items():
        db_rec = by_kind.get(kind)
        # Tokens start with their UTC start time, so they sort by age.
        if db_rec is None or (rec.get("run_token") or "") >= (db_rec.get("run_token") or ""):
            by_kind[kind] = {**(db_rec or {}), **rec}
    return {
        **_pipeline_status,
        "instance": INSTANCE_ID,
        "run_store_ok": stored is not None,
        "last_by_kind": by_kind,
    }


async def _enrich_queue(
    raw_ids: list[int],
    results: dict,
    new_item_ids: list[int] | None = None,
    time_budget_minutes: float | None = None,
) -> None:
    """Enrich each queued doc in its own session, counting outcomes in `results`.

    `results` must carry enrichment.pipeline.new_run_counters() keys. Stops
    early (docs stay queued for the next run) when the Claude API is down,
    or when `time_budget_minutes` runs out.
    """
    import time

    from enrichment.pipeline import api_should_stop, enrich_counted

    deadline = time.monotonic() + time_budget_minutes * 60 if time_budget_minutes else None
    results["queued"] += len(raw_ids)
    for raw_id in raw_ids:
        if api_should_stop(results):
            break
        if deadline is not None and time.monotonic() > deadline:
            results["stopped_for_time"] = True
            logger.warning(
                f"Enrichment time budget ({time_budget_minutes} min) used; "
                "the rest stay queued for the next run"
            )
            break
        try:
            async with async_session() as session:
                raw = await session.get(RawDocument, raw_id)
                if not raw:
                    continue
                item = await enrich_counted(session, raw, results)
                if item and new_item_ids is not None:
                    new_item_ids.append(item.id)
                await session.commit()
        except Exception as e:
            err = f"enrich raw_id={raw_id}: {type(e).__name__}: {str(e)[:300]}"
            logger.error(err)
            results["errors"].append(err)
    results["enriched"] = results["relevant"]


async def _legiscan_seen_change_hashes() -> dict[int, str]:
    """Map {legiscan_bill_id: change_hash} for every bill we've already fetched.

    The legiscan_bill table is the source of truth: it records the hash of
    every getBill, whether or not ingest kept the doc. Older bills fetched
    before that table existed fall back to the hash in their raw doc's
    external_id (``legiscan-{bill_id}-{change_hash}``), newest doc winning.
    """
    from storage.models import LegiScanBill, SourceAdapter

    seen: dict[int, str] = {}
    try:
        async with async_session() as session:
            sids = (
                await session.execute(
                    select(SourceAdapter.id).where(
                        SourceAdapter.name.in_(["legiscan", "legiscan_search"])
                    )
                )
            ).scalars().all()
            if sids:
                rows = await session.execute(
                    select(RawDocument.external_id)
                    .where(
                        RawDocument.source_adapter_id.in_(sids),
                        RawDocument.external_id.like("legiscan-%"),
                    )
                    # Oldest first, so the newest doc's hash wins below.
                    .order_by(RawDocument.fetched_at.asc(), RawDocument.id.asc())
                )
                for ext in rows.scalars().all():
                    bid_str, _, ch = ext[len("legiscan-"):].partition("-")
                    if bid_str.isdigit() and ch:
                        seen[int(bid_str)] = ch
            fetched = await session.execute(
                select(LegiScanBill.bill_id, LegiScanBill.change_hash)
            )
            for bid, ch in fetched.all():
                if ch:
                    seen[bid] = ch
    except Exception as e:
        logger.warning(f"legiscan: could not load seen change_hashes: {e}")
    return seen


async def _legiscan_month_used() -> int:
    """Queries we've counted against LegiScan this UTC calendar month."""
    from storage.models import ApiUsage

    now = datetime.utcnow()
    async with async_session() as session:
        return (
            await session.execute(
                select(ApiUsage.query_count).where(
                    ApiUsage.provider == "legiscan",
                    ApiUsage.year == now.year,
                    ApiUsage.month == now.month,
                )
            )
        ).scalar_one_or_none() or 0


async def _legiscan_budget_remaining() -> int:
    """Queries left this UTC calendar month before our self-imposed ceiling.

    The free key allows 10,000/month (since 2026-10-01); going over blocks all
    bill data until the 1st, and a second key to get around it gets every key
    revoked. We stop at settings.legiscan_effective_budget. When LegiScan
    itself says we're over, _legiscan_after_run marks the month used up, so
    this returns 0 and later runs don't call at all.
    """
    try:
        used = await _legiscan_month_used()
    except Exception as e:
        # Fail open rather than block ingestion; the per-run allowance (budget
        # spread over the days left) and the quota stop still bound spend.
        logger.warning(f"legiscan: could not read monthly budget, assuming full: {e}")
        return settings.legiscan_effective_budget
    return max(0, settings.legiscan_effective_budget - used)


async def _record_legiscan_spend(n: int) -> None:
    """Add ``n`` queries to this UTC month's LegiScan counter (upsert)."""
    if n <= 0:
        return
    await _bump_legiscan_counter(add=n)


async def _bump_legiscan_counter(add: int = 0, at_least: int | None = None) -> None:
    """Add to this month's LegiScan counter, or raise it to ``at_least``."""
    from storage.models import ApiUsage

    now = datetime.utcnow()
    try:
        async with async_session() as session:
            row = (
                await session.execute(
                    select(ApiUsage).where(
                        ApiUsage.provider == "legiscan",
                        ApiUsage.year == now.year,
                        ApiUsage.month == now.month,
                    )
                )
            ).scalar_one_or_none()
            if not row:
                row = ApiUsage(provider="legiscan", year=now.year, month=now.month, query_count=0)
                session.add(row)
            row.query_count = (row.query_count or 0) + add
            if at_least is not None:
                row.query_count = max(row.query_count, at_least)
            await session.commit()
    except Exception as e:
        logger.warning(f"legiscan: could not update the monthly counter (+{add}): {e}")


def _days_left_in_month(now: datetime | None = None) -> int:
    """Days left in this UTC month, today included."""
    import calendar

    now = now or datetime.utcnow()
    return calendar.monthrange(now.year, now.month)[1] - now.day + 1


def _next_month_start(now: datetime | None = None) -> str:
    now = now or datetime.utcnow()
    y, m = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return f"{y:04d}-{m:02d}-01"


async def _legiscan_cached_searches() -> dict[str, list[dict]]:
    """Search results still fresh enough to reuse (see legiscan_search_cache_hours)."""
    from storage.models import LegiScanSearchCache

    cutoff = datetime.utcnow() - timedelta(hours=settings.legiscan_search_cache_hours)
    out: dict[str, list[dict]] = {}
    try:
        async with async_session() as session:
            rows = await session.execute(
                select(LegiScanSearchCache).where(LegiScanSearchCache.fetched_at >= cutoff)
            )
            for row in rows.scalars().all():
                out[row.query] = row.results or []
    except Exception as e:
        logger.warning(f"legiscan: could not load cached searches: {e}")
    return out


def _legiscan_paused(remaining: int) -> dict | None:
    """Status block for a run that skips LegiScan because the month is used up."""
    if remaining > 0:
        return None
    return {
        "status": "paused",
        "reason": "LegiScan monthly query budget used up (or LegiScan said we're over its limit)",
        "resumes": _next_month_start(),
    }


async def _build_legiscan_search_adapter(seen: dict[int, str], remaining: int):
    """Search adapter with today's cached searches and a paced getBill allowance."""
    from adapters.legiscan import getbill_allowance
    from adapters.legiscan_search import LegiScanSearchAdapter

    cached = await _legiscan_cached_searches()
    queries = settings.legiscan_search_queries_list
    to_send = sum(1 for q in queries if q not in cached)
    cap = getbill_allowance(
        remaining, _days_left_in_month(), settings.legiscan_search_max_getbill, reserve=to_send
    )
    return LegiScanSearchAdapter(
        seen_change_hashes=seen,
        budget_remaining=remaining,
        cached_searches=cached,
        max_getbill=cap,
    )


async def _legiscan_after_run(adapter, results: dict) -> None:
    """Persist a LegiScan adapter's spend, fetched hashes and fresh searches.

    Runs whether the fetch succeeded or not. When LegiScan said the key is over
    its monthly limit, marks the month used up (so later runs skip LegiScan
    with no calls until the 1st) and posts one Slack note on that change.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from storage.models import LegiScanBill, LegiScanSearchCache

    used = getattr(adapter, "queries_used", 0) or 0
    await _record_legiscan_spend(used)
    results[f"{adapter.source_name}_queries_used"] = used

    fetched = getattr(adapter, "fetched_hashes", {}) or {}
    fresh = getattr(adapter, "fresh_searches", {}) or {}
    try:
        async with async_session() as session:
            now = datetime.utcnow()
            for bid, ch in fetched.items():
                if not ch:
                    continue
                stmt = pg_insert(LegiScanBill).values(bill_id=bid, change_hash=ch, fetched_at=now)
                await session.execute(stmt.on_conflict_do_update(
                    index_elements=["bill_id"], set_={"change_hash": ch, "fetched_at": now}
                ))
            for q, res in fresh.items():
                stmt = pg_insert(LegiScanSearchCache).values(query=q, results=res, fetched_at=now)
                await session.execute(stmt.on_conflict_do_update(
                    index_elements=["query"], set_={"results": res, "fetched_at": now}
                ))
            await session.commit()
    except Exception as e:
        logger.warning(f"legiscan: could not save the bill/search cache: {e}")

    if not getattr(adapter, "quota_exhausted", False):
        return
    message = adapter.quota_message or "LegiScan monthly limit reached"
    results["legiscan"] = {
        "status": "paused",
        "reason": message,
        "resumes": _next_month_start(),
    }
    # Our own budget guard already left the counter at the ceiling; only an
    # answer from LegiScan needs the counter raised to stop later runs.
    if "monthly limit reached" not in message:
        return
    try:
        before = await _legiscan_month_used()
    except Exception:
        before = 0
    await _bump_legiscan_counter(at_least=settings.legiscan_effective_budget)
    if before < settings.legiscan_effective_budget and settings.slack_webhook_url:
        try:
            from digest.slack import send_to_slack

            text = (
                f"*LegiScan paused until {_next_month_start()}*: {message}. "
                "LegiScan bill searches and details are skipped until then; "
                "Open States and the other sources keep running."
            )
            blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
            await send_to_slack(settings.slack_webhook_url, blocks, fallback_text=text)
        except Exception as e:
            logger.error(f"Slack notice for LegiScan pause failed: {e}")


async def _push_act_now_alerts(new_item_ids: list[int], results: dict) -> None:
    """Slack only what binds landlords within ~3-6 months — capped and compact.

    Policy (TurboTenant, 2026-06-11): alert on urgent/effective-soon items;
    everything else is tracked silently in the dashboard watchlist. The
    per-run cap keeps a backfill from blasting 50 states at the legal team —
    overflow is one footer line and drains across subsequent runs.

    Disabled by default (TurboTenant, 2026-06-13: max ~2 Slack posts/week).
    The 2-hourly search sweep and daily pipeline would otherwise ping on every
    newly-discovered enacted law. When off, items are still ingested, enriched,
    and tracked — the twice-weekly digest carries them. Flip
    ``settings.slack_realtime_alerts`` to re-enable same-day urgent pings.
    """
    if not settings.slack_realtime_alerts:
        results["slack_sent"] = False
        results["slack_realtime_disabled"] = True
        return
    try:
        from digest.slack import build_alert_blocks, send_to_slack
        from enrichment.alerting import alert_sort_key, should_alert
        from enrichment.triage import dedupe_items

        async with async_session() as session:
            rows = await session.execute(
                select(PolicyItem).where(PolicyItem.id.in_(new_item_ids))
            )
            new_items = [_policy_item_dict(it) for it in rows.scalars().all()]

        deduped, _ = dedupe_items(new_items)
        now = datetime.utcnow()
        alertable = sorted(
            (
                it for it in deduped
                if should_alert(
                    it.get("action_needed"),
                    datetime.fromisoformat(it["effective_date"]) if it.get("effective_date") else None,
                    now,
                )
            ),
            key=alert_sort_key,
        )
        tracked = len(deduped) - len(alertable)
        capped = alertable[: settings.slack_max_alert_items]
        overflow = len(alertable) - len(capped)

        results["slack_item_count"] = len(capped)
        results["slack_tracked_quietly"] = tracked + overflow
        if capped:
            blocks = build_alert_blocks(capped, tracked_count=tracked + overflow)
            fallback = (
                f"TT Policy Tracker — {len(capped)} law update"
                f"{'s' if len(capped) != 1 else ''} needing attention"
            )
            ok = await send_to_slack(settings.slack_webhook_url, blocks, fallback_text=fallback)
            results["slack_sent"] = ok
            if not ok:
                results["errors"].append("Slack webhook send failed")
        else:
            # Nothing act-now this run — stay quiet. Silence is a feature.
            results["slack_sent"] = False
    except Exception as e:
        results["errors"].append(f"slack stage: {type(e).__name__}: {str(e)[:300]}")
        logger.error(f"Slack push failed: {e}", exc_info=True)


async def _run_pipeline_task(
    days_back: int,
    batch_size: int,
    states_filter: list[str] | None = None,
    run_kind: str | None = None,
    run_token: str | None = None,
    resume: dict | None = None,
):
    """Background task: ingest from all adapters, then enrich.

    resume: set by _take_over_stale_runs when an API restart killed this run
    in another process. Carries the saved progress: the run keeps its counters,
    skips adapters that finished ingesting, and goes straight to enrichment if
    ingest was done.
    """
    global _pipeline_status
    _pipeline_status = {"running": True, "last_run": datetime.utcnow().isoformat(), "last_result": None}
    if run_token is None:  # cron-daily already claimed its record
        run_token = await _begin_run(
            run_kind,
            params={
                "task": "pipeline", "days_back": days_back,
                "batch_size": batch_size, "states_filter": states_filter,
            },
        )

    from enrichment.pipeline import new_run_counters

    saved = (resume or {}).get("progress") or {}
    results = {"ingested": 0, "enriched": 0, **new_run_counters(), "errors": []}
    results.update(saved.get("results") or {})
    results["errors"] = list(results.get("errors") or [])
    new_item_ids: list[int] = list(saved.get("new_item_ids") or [])
    adapters_done: list[str] = list(saved.get("adapters_done") or [])
    adapters_started: list[str] = list(saved.get("adapters_started") or [])
    phase = saved.get("phase") or "ingest"
    if resume:
        results["resumes"] = resume.get("resumes", 1)
        # api_should_stop() would end enrichment at once if the dead process
        # had stopped for an API outage; this process gets a fresh try.
        results["api_stop_reason"] = None
        results["consecutive_api_errors"] = 0
        results["stopped_for_time"] = False
    progress = {
        "run_token": run_token,
        "phase": phase,
        "adapters_started": adapters_started,
        "adapters_done": adapters_done,
        "new_item_ids": new_item_ids,
        "results": results,
    }
    if run_kind:
        _run_progress[run_kind] = progress

    # Self-heal: if startup left the schema behind the code, every query below
    # fails. Retry the migrations before giving up on the run.
    if _migration_status["ok"] is not True:
        status = await asyncio.to_thread(run_schema_migrations)
        if not status["ok"]:
            results["errors"].extend(
                f"schema migration {s['step']}: {s['error']}" for s in status["steps"] if not s["ok"]
            )

    try:
        # ── Step 1: Ingest ──
        from adapters.bls_cpi import BlsCpiAdapter
        from adapters.congress import CongressAdapter
        from adapters.courtlistener import CourtListenerAdapter
        from adapters.federal_register import FederalRegisterAdapter
        from adapters.legiscan import LegiScanAdapter
        from adapters.legistar import LegistarAdapter
        from adapters.openstates import ALL_STATES, OpenStatesAdapter
        from adapters.wa_leg import WaLegAdapter
        from enrichment.pipeline import ingest_raw_doc

        # States we pull directly from LegiScan (coverage-gap backstop). These
        # are excluded from the Open States sweep below so we don't double-ingest.
        gap_states = settings.legiscan_states_list if settings.legiscan_api_key else []
        # change_hash cache so LegiScan skips getBill on unchanged bills.
        ls_seen = await _legiscan_seen_change_hashes() if settings.legiscan_api_key else {}
        # Monthly budget headroom — passed to whichever LegiScan adapter runs so
        # it stops before our self-imposed ceiling (and thus before LegiScan's
        # hard 30k/month suspend). Only one LegiScan adapter is built per run.
        ls_budget = await _legiscan_budget_remaining() if settings.legiscan_api_key else 0

        since = datetime.utcnow() - timedelta(days=days_back)
        if states_filter:
            states_lower = [s.lower() for s in states_filter]
            adapters = []
            # Direct state adapters first — they don't share rate budgets
            # with Open States and may succeed when OS is throttled.
            if "wa" in states_lower:
                adapters.append(WaLegAdapter())
            # LegiScan for any requested gap state (e.g. CO, where OS search
            # misses on-topic bills like HB26-1196).
            ls_targets = [s for s in states_lower if s in gap_states]
            if ls_targets and ls_budget > 0:
                adapters.append(LegiScanAdapter(states=ls_targets, seen_change_hashes=ls_seen, budget_remaining=ls_budget))
            elif ls_targets:
                results["legiscan"] = _legiscan_paused(ls_budget)
            adapters.append(OpenStatesAdapter(states=states_filter))
        else:
            # Open States sweeps every state EXCEPT the ones LegiScan owns.
            if settings.openstates_scope == "all":
                os_states = [s for s in ALL_STATES if s not in gap_states]
            else:
                os_states = None
            adapters = [
                # rotate=True: each daily sweep fetches only today's bucket of
                # states (with a wider window) so we stay under OpenStates'
                # 250-requests/day cap instead of 429-failing most states.
                OpenStatesAdapter(states=os_states, rotate=True),
                WaLegAdapter(),
                BlsCpiAdapter(),
                CongressAdapter(),
                FederalRegisterAdapter(),
                LegistarAdapter(),
            ]
            # PRIMARY state-bill discovery: LegiScan full-text search, national.
            # Standing queries over their index find bills whose summaries are
            # too thin for us to filter on (the HB26-1196 class of miss). The
            # per-state masterlist adapter remains for targeted ?state= runs.
            # Searches already sent today are reused from the cache, and the
            # getBill allowance is the month's remaining budget spread over the
            # days left. With the month used up, LegiScan is skipped entirely
            # (a status note, not an error) until the 1st.
            if settings.legiscan_api_key and ls_budget > 0:
                adapters.append(await _build_legiscan_search_adapter(ls_seen, ls_budget))
            elif settings.legiscan_api_key:
                results["legiscan"] = _legiscan_paused(ls_budget)
            if settings.courtlistener_api_token:
                adapters.append(CourtListenerAdapter())

        if phase != "ingest":
            adapters = []  # resumed after ingest finished: only enrich is left
        for adapter in adapters:
            name = adapter.source_name
            if name in adapters_done:
                continue
            if resume and name == "openstates" and name in adapters_started:
                # The dead process spent part of today's OpenStates quota
                # (250/day, counted in memory, so this process can't see it).
                # Fetching again could hit the cap; today's bucket of states
                # comes round again in the rotation's next cycle.
                results["skipped_on_resume"] = results.get("skipped_on_resume", []) + [name]
                adapters_done.append(name)
                continue
            adapters_started.append(name)
            try:
                docs = await adapter.fetch_new_items(since)
                logger.info(f"{adapter.source_name}: fetched {len(docs)} docs")
                async with async_session() as session:
                    for doc in docs:
                        raw = await ingest_raw_doc(session, doc)
                        if raw:
                            results["ingested"] += 1
                    await session.commit()
                # Surface per-state stats if the adapter exposes them
                per_state = getattr(adapter, "last_run_stats", None)
                if per_state:
                    key = f"{adapter.source_name}_by_state"
                    results[key] = per_state
                    if getattr(adapter, "quota_exhausted", False):
                        # One line, not one per query/state: every call after
                        # the first "over the limit" answer was skipped.
                        results["errors"].append(
                            f"{adapter.source_name}: stopped, {adapter.quota_message}"
                        )
                        per_state = {}
                    for st, info in per_state.items():
                        if info.get("error"):
                            results["errors"].append(
                                f"{adapter.source_name} {st}: {info['error']}"
                            )
            except Exception as e:
                err = f"{adapter.source_name}: {str(e)}"
                logger.error(err, exc_info=True)
                results["errors"].append(err)
            # Persist this adapter's LegiScan query spend to the monthly counter
            # (runs whether the fetch succeeded or raised, so partial spend is
            # still accounted for).
            if getattr(adapter, "source_name", "") in ("legiscan", "legiscan_search"):
                await _legiscan_after_run(adapter, results)
            adapters_done.append(name)

        # ── Step 2: Enrich ──
        progress["phase"] = "enrich"
        # A resumed run enriches only what is left of its batch.
        enrich_limit = max(batch_size - (results.get("processed") or 0), 0) if resume else batch_size
        if resume:
            results["queued"] = results.get("processed") or 0
        # First fetch the list of raw docs to process (in its own session)
        async with async_session() as session:
            query = (
                select(RawDocument.id)
                .where(RawDocument.classified_at.is_(None))
                .order_by(RawDocument.fetched_at.desc())
                .limit(enrich_limit)
            )
            result = await session.execute(query)
            raw_ids = list(result.scalars().all()) if enrich_limit else []

        # Then enrich each doc in its own session — one failure won't kill the batch.
        # The daily run gets a time budget so it finishes inside the
        # workflow's verify window. A resumed run gets what is left of it,
        # counted from the original start, but at least 15 minutes.
        time_budget = settings.daily_enrich_time_budget_minutes if run_kind == "daily" else None
        if time_budget and resume and resume.get("started_at"):
            started = resume["started_at"]
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            elapsed = (datetime.now(timezone.utc) - started).total_seconds() / 60
            time_budget = max(time_budget - elapsed, 15.0)
        await _enrich_queue(raw_ids, results, new_item_ids, time_budget_minutes=time_budget)

        # ── Step 3: Slack push — act-now items only, capped, compact ──
        if new_item_ids and settings.slack_webhook_url:
            await _push_act_now_alerts(new_item_ids, results)

    except Exception as e:
        results["errors"].append(f"pipeline error: {str(e)}")
        logger.error(f"Pipeline failed: {e}", exc_info=True)

    _pipeline_status = {
        "running": False,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": results,
    }
    await _end_run(run_kind, run_token, results)


@app.get("/admin/run-enrich")
async def run_enrich_only(
    batch_size: int = Query(default=200, le=500),
    min_confidence: float = Query(default=0.5),
    source: str | None = Query(default=None),
    state: str | None = Query(default=None),
    token: str | None = Query(default=None),
):
    """Run enrichment only (no ingestion). Optionally filter the queue.

    Usage:
      /admin/run-enrich?batch_size=200&token=YOUR_TOKEN
      /admin/run-enrich?source=openstates&state=wa&batch_size=200&token=...

    Filters (both optional):
      - source: adapter name (openstates, congress, federal_register,
        legistar, courtlistener)
      - state: two-letter state code (filters raw docs by their
        jurisdiction's state_code)
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    asyncio.create_task(_run_enrich_task(batch_size, min_confidence, source, state))

    return {
        "status": "started",
        "message": (
            f"Enrichment started: batch_size={batch_size}, "
            f"min_confidence={min_confidence}"
            + (f", source={source}" if source else "")
            + (f", state={state.upper()}" if state else "")
            + ". Check /admin/pipeline-status for progress."
        ),
    }


async def _run_enrich_task(
    batch_size: int,
    min_confidence: float,
    source: str | None = None,
    state: str | None = None,
):
    global _pipeline_status
    _pipeline_status = {"running": True, "last_run": datetime.utcnow().isoformat(), "last_result": None}

    from enrichment.pipeline import new_run_counters

    results = {"enriched": 0, **new_run_counters(), "errors": []}

    try:
        from storage.models import SourceAdapter

        # Temporarily override the confidence threshold
        original_threshold = settings.relevance_confidence_threshold
        settings.relevance_confidence_threshold = min_confidence

        async with async_session() as session:
            query = select(RawDocument.id).where(RawDocument.classified_at.is_(None))
            if source:
                query = query.join(
                    SourceAdapter, RawDocument.source_adapter_id == SourceAdapter.id
                ).where(SourceAdapter.name == source)
            if state:
                query = query.join(
                    Jurisdiction, RawDocument.jurisdiction_id == Jurisdiction.id
                ).where(Jurisdiction.state_code == state.upper())
            query = query.order_by(RawDocument.fetched_at.desc()).limit(batch_size)
            result = await session.execute(query)
            raw_ids = list(result.scalars().all())

        logger.info(f"Enrich-only: {len(raw_ids)} docs to process")

        await _enrich_queue(raw_ids, results)

        settings.relevance_confidence_threshold = original_threshold

    except Exception as e:
        results["errors"].append(f"enrich error: {str(e)}")

    _pipeline_status = {
        "running": False,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": results,
    }


@app.get("/admin/drain-enrich")
async def drain_enrich(
    source: str | None = Query(default=None),
    state: str | None = Query(default=None),
    batch_size: int = Query(default=500, le=500),
    max_batches: int = Query(default=100, le=100),
    min_confidence: float = Query(default=0.5),
    prefilter: bool = Query(default=True),
    token: str | None = Query(default=None),
):
    """Run repeated enrichment batches until the queue is empty (or max_batches hit).

    One curl, walks away, comes back. Internally loops `/admin/run-enrich`
    semantics until a batch returns zero docs.

    Usage:
      /admin/drain-enrich?source=wa_leg&state=WA&token=YOUR_TOKEN

    prefilter (default true): run a cheap local keyword check before Haiku.
    Docs that mention no housing keyword are marked classified without an
    API call — slashes cost/time on a big sweep. Set prefilter=false to
    send every doc to Haiku.

    Filters match /admin/run-enrich. Progress via /admin/pipeline-status:
    batches_run, total_enriched, total_irrelevant, total_prefiltered.
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    asyncio.create_task(
        _run_drain_task(source, state, batch_size, max_batches, min_confidence, prefilter)
    )
    return {
        "status": "started",
        "message": (
            f"Drain started: source={source}, state={state}, "
            f"batch_size={batch_size}, max_batches={max_batches}, "
            f"prefilter={prefilter}. Check /admin/pipeline-status for progress."
        ),
    }


async def _run_drain_task(
    source: str | None,
    state: str | None,
    batch_size: int,
    max_batches: int,
    min_confidence: float,
    prefilter: bool = True,
):
    global _pipeline_status
    _pipeline_status = {
        "running": True,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": None,
    }

    from enrichment.pipeline import api_should_stop, enrich_counted, new_run_counters

    totals = {
        "batches_run": 0,
        "total_enriched": 0,
        "total_irrelevant": 0,
        "total_prefiltered": 0,
        **new_run_counters(),
        "errors": [],
        "stopped_reason": None,
    }

    try:
        from datetime import datetime as _dt

        from enrichment.keywords import passes_keyword_prescreen
        from storage.models import SourceAdapter

        original_threshold = settings.relevance_confidence_threshold
        settings.relevance_confidence_threshold = min_confidence

        for batch_num in range(1, max_batches + 1):
            async with async_session() as session:
                query = select(RawDocument.id).where(RawDocument.classified_at.is_(None))
                if source:
                    query = query.join(
                        SourceAdapter, RawDocument.source_adapter_id == SourceAdapter.id
                    ).where(SourceAdapter.name == source)
                if state:
                    query = query.join(
                        Jurisdiction, RawDocument.jurisdiction_id == Jurisdiction.id
                    ).where(Jurisdiction.state_code == state.upper())
                query = query.order_by(RawDocument.fetched_at.desc()).limit(batch_size)
                result = await session.execute(query)
                raw_ids = list(result.scalars().all())

            if not raw_ids:
                totals["stopped_reason"] = "queue empty"
                break

            batch_enriched = 0
            batch_irrelevant = 0
            batch_prefiltered = 0
            api_errors_before = totals["api_errors"]
            totals["queued"] += len(raw_ids)
            for raw_id in raw_ids:
                if api_should_stop(totals):
                    break
                try:
                    async with async_session() as session:
                        raw = await session.get(RawDocument, raw_id)
                        if not raw:
                            continue
                        # Cheap keyword gate: skip Haiku for obviously off-topic
                        # docs by marking them classified without an API call.
                        if prefilter and not passes_keyword_prescreen(raw.raw_text or ""):
                            raw.classified_at = _dt.utcnow()
                            await session.commit()
                            batch_prefiltered += 1
                            continue
                        irrelevant_before = totals["irrelevant"]
                        item = await enrich_counted(session, raw, totals)
                        if item:
                            batch_enriched += 1
                        elif totals["irrelevant"] > irrelevant_before:
                            batch_irrelevant += 1
                        await session.commit()
                except Exception as e:
                    totals["errors"].append(
                        f"batch {batch_num} raw_id={raw_id}: {type(e).__name__}: {str(e)[:200]}"
                    )

            totals["batches_run"] = batch_num
            totals["total_enriched"] += batch_enriched
            totals["total_irrelevant"] += batch_irrelevant
            totals["total_prefiltered"] += batch_prefiltered
            logger.info(
                f"drain batch {batch_num}: enriched={batch_enriched}, "
                f"irrelevant={batch_irrelevant}, prefiltered={batch_prefiltered}"
            )
            # Reflect progress between batches so polling shows live counts
            _pipeline_status["last_result"] = dict(totals)

            # Docs that hit an API error are still queued, so the next batch
            # would pick the same ones again. Stop; the next run retries them.
            if totals["api_errors"] > api_errors_before:
                totals["stopped_reason"] = (
                    f"Claude API errors ({totals['api_stop_reason'] or 'transient'}); "
                    "failed docs stay queued for the next run"
                )
                break

        if totals["stopped_reason"] is None:
            totals["stopped_reason"] = f"max_batches={max_batches} reached"

        settings.relevance_confidence_threshold = original_threshold

    except Exception as e:
        totals["errors"].append(f"drain error: {type(e).__name__}: {str(e)[:300]}")
        logger.error(f"Drain failed: {e}", exc_info=True)

    _pipeline_status = {
        "running": False,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": totals,
    }

    # Slack ping so the user doesn't have to poll pipeline-status
    if settings.slack_webhook_url:
        try:
            from digest.slack import send_to_slack

            filters = []
            if source:
                filters.append(f"source={source}")
            if state:
                filters.append(f"state={state.upper()}")
            filter_str = " ".join(filters) if filters else "no filters"
            err_str = f", {len(totals['errors'])} errors" if totals["errors"] else ""
            api_str = (
                f", {totals['api_errors']} Claude API errors (docs kept for retry)"
                if totals["api_errors"]
                else ""
            )
            parse_str = (
                f", {totals['parse_errors']} unparseable" if totals["parse_errors"] else ""
            )
            text = (
                f"*Drain done* ({filter_str}): "
                f"{totals['total_enriched']} enriched, "
                f"{totals['total_irrelevant']} irrelevant, "
                f"{totals['total_prefiltered']} keyword-skipped, "
                f"{totals['batches_run']} batches{err_str}{api_str}{parse_str}. "
                f"Stopped: {totals['stopped_reason']}."
            )
            blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
            await send_to_slack(settings.slack_webhook_url, blocks, fallback_text=text)
        except Exception as e:
            logger.error(f"Slack notify after drain failed: {e}")


@app.get("/admin/db-stats")
async def db_stats(
    token: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
):
    """Show detailed database counts for debugging."""
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    total_raw = (await session.execute(select(func.count(RawDocument.id)))).scalar() or 0
    total_enriched = (await session.execute(select(func.count(PolicyItem.id)))).scalar() or 0

    # Count un-classified (raw docs the classifier hasn't seen yet)
    unenriched = (await session.execute(
        select(func.count(RawDocument.id)).where(RawDocument.classified_at.is_(None))
    )).scalar() or 0

    # Sample some raw doc titles to see what we're getting
    sample_q = select(RawDocument.external_id, RawDocument.raw_text).order_by(RawDocument.fetched_at.desc()).limit(5)
    sample_result = await session.execute(sample_q)
    samples = [
        {"external_id": r[0], "preview": (r[1] or "")[:200]}
        for r in sample_result.all()
    ]

    return {
        "total_raw_documents": total_raw,
        "total_enriched_items": total_enriched,
        "unenriched_remaining": unenriched,
        "recent_raw_samples": samples,
    }


@app.get("/admin/stats-by-state")
async def stats_by_state(
    token: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
):
    """Per-state document counts (raw + enriched) so we can see coverage at a glance.

    Usage: /admin/stats-by-state?token=YOUR_TOKEN
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    raw_q = (
        select(Jurisdiction.state_code, func.count(RawDocument.id))
        .join(RawDocument, RawDocument.jurisdiction_id == Jurisdiction.id)
        .where(Jurisdiction.state_code.isnot(None))
        .group_by(Jurisdiction.state_code)
    )
    raw_counts = {row[0]: row[1] for row in (await session.execute(raw_q)).all()}

    enriched_q = (
        select(Jurisdiction.state_code, func.count(PolicyItem.id))
        .join(PolicyItem, PolicyItem.jurisdiction_id == Jurisdiction.id)
        .where(Jurisdiction.state_code.isnot(None))
        .group_by(Jurisdiction.state_code)
    )
    enriched_counts = {row[0]: row[1] for row in (await session.execute(enriched_q)).all()}

    states = sorted(set(raw_counts) | set(enriched_counts))
    rows = [
        {
            "state": s,
            "raw": raw_counts.get(s, 0),
            "enriched": enriched_counts.get(s, 0),
        }
        for s in states
    ]
    rows.sort(key=lambda r: r["raw"], reverse=True)
    return {"states": rows}


async def _latest_cpi(session: AsyncSession) -> tuple[list[dict], list[dict]]:
    """Return (readings, rent_caps) from the latest stored CPI per series."""
    from adapters.bls_cpi import CPI_SERIES, compute_rent_caps
    from storage.models import CpiReading

    latest_by_series: dict[str, dict] = {}
    readings_out: list[dict] = []
    for sid in CPI_SERIES:
        row = (
            await session.execute(
                select(CpiReading)
                .where(CpiReading.series_id == sid, CpiReading.period != "M13")
                .order_by(CpiReading.year.desc(), CpiReading.period.desc())
                .limit(1)
            )
        ).scalars().first()
        if not row:
            continue
        prior = (
            await session.execute(
                select(CpiReading).where(
                    CpiReading.series_id == sid,
                    CpiReading.year == row.year - 1,
                    CpiReading.period == row.period,
                )
            )
        ).scalars().first()
        yoy = (
            round((row.value - prior.value) / prior.value * 100, 2)
            if prior and prior.value
            else None
        )
        latest_by_series[sid] = {"value": row.value, "yoy_change_pct": yoy}
        readings_out.append(
            {
                "series_id": sid,
                "area": row.area_name,
                "period": f"{row.period_name or row.period} {row.year}",
                "value": row.value,
                "yoy_change_pct": yoy,
            }
        )
    return readings_out, compute_rent_caps(latest_by_series)


@app.get("/api/cpi")
async def get_cpi(session: AsyncSession = Depends(get_session)):
    """Latest CPI-U readings per series + computed rent caps.

    Structured output for Autopilot to consume. Rent caps are computed from
    the stored CPI readings using each program's documented formula.
    """
    readings, rent_caps = await _latest_cpi(session)
    return {"readings": readings, "rent_caps": rent_caps}


@app.get("/admin/refresh-cpi")
async def refresh_cpi(
    start_year: int = Query(default=0),
    token: str | None = Query(default=None),
):
    """Fetch CPI-U series from BLS, store readings, and ingest as policy docs.

    One curl, walks away, Slack-pings on completion.
    Usage: /admin/refresh-cpi?token=YOUR_TOKEN
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    asyncio.create_task(_run_refresh_cpi_task(start_year))
    return {
        "status": "started",
        "message": "CPI refresh started. Check /admin/pipeline-status or wait for Slack.",
    }


async def _run_refresh_cpi_task(start_year: int):
    global _pipeline_status
    _pipeline_status = {"running": True, "last_run": datetime.utcnow().isoformat(), "last_result": None}

    from adapters.bls_cpi import BlsCpiAdapter
    from enrichment.pipeline import ingest_raw_doc
    from storage.models import CpiReading

    end_year = datetime.utcnow().year
    if not start_year:
        start_year = end_year - 2

    results = {
        "readings_stored": 0,
        "readings_skipped": 0,
        "ingested": 0,
        "by_series": {},
        "errors": [],
    }

    try:
        adapter = BlsCpiAdapter()
        series_map = await adapter.fetch_readings(start_year, end_year)
        results["by_series"] = adapter.last_run_stats

        # Store structured readings (dedup by series_id + year + period)
        async with async_session() as session:
            for readings in series_map.values():
                for r in readings:
                    exists = (
                        await session.execute(
                            select(CpiReading).where(
                                CpiReading.series_id == r["series_id"],
                                CpiReading.year == r["year"],
                                CpiReading.period == r["period"],
                            )
                        )
                    ).scalars().first()
                    if exists:
                        results["readings_skipped"] += 1
                        continue
                    session.add(
                        CpiReading(
                            series_id=r["series_id"],
                            area_name=r["area_name"],
                            year=r["year"],
                            period=r["period"],
                            period_name=r.get("period_name"),
                            value=r["value"],
                        )
                    )
                    results["readings_stored"] += 1
            await session.commit()

        # Build RawDocs from the same fetch (no second BLS call) and ingest
        docs = []
        for readings in series_map.values():
            if not readings:
                continue
            latest = readings[0]
            yoy = BlsCpiAdapter._yoy_change(readings, latest)
            doc = adapter._normalize(latest, yoy)
            if doc:
                docs.append(doc)
        async with async_session() as session:
            for doc in docs:
                raw = await ingest_raw_doc(session, doc)
                if raw:
                    results["ingested"] += 1
            await session.commit()

    except Exception as e:
        results["errors"].append(f"{type(e).__name__}: {str(e)[:300]}")
        logger.error(f"CPI refresh failed: {e}", exc_info=True)

    _pipeline_status = {
        "running": False,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": results,
    }

    if settings.slack_webhook_url:
        try:
            from digest.slack import send_to_slack

            err = f", {len(results['errors'])} errors" if results["errors"] else ""
            text = (
                f"*CPI refresh done*: {results['readings_stored']} new readings stored, "
                f"{results['readings_skipped']} already had, {results['ingested']} ingested{err}. "
                f"See /api/cpi for current rent caps."
            )
            blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
            await send_to_slack(settings.slack_webhook_url, blocks, fallback_text=text)
        except Exception as e:
            logger.error(f"Slack notify after CPI refresh failed: {e}")


@app.get("/admin/fetch-probe")
async def fetch_probe(
    url: str = Query(..., description="URL to fetch (PDF or HTML)"),
    token: str | None = Query(default=None),
):
    """Fetch an arbitrary URL from Railway and return its extracted text.

    Railway has outbound access the Claude sandbox lacks, and sets browser
    headers that get past 403s. Used to inspect the CA DIR CCPI PDF and the
    Oregon OEA rent-increase page before writing parsers for them.

    Usage:
      /admin/fetch-probe?url=https://www.dir.ca.gov/oprl/CPI/PresentCCPIchange.PDF&token=...
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    import httpx

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept": "*/*",
    }
    try:
        async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
    except Exception as e:
        return {"url": url, "error": f"{type(e).__name__}: {str(e)[:300]}"}

    content_type = resp.headers.get("content-type", "")
    is_pdf = "pdf" in content_type.lower() or url.lower().endswith(".pdf")

    out: dict = {
        "url": str(resp.request.url),
        "status": resp.status_code,
        "content_type": content_type,
        "bytes": len(resp.content),
    }

    if resp.status_code != 200:
        out["snippet"] = resp.text[:1000]
        return out

    if is_pdf:
        try:
            import io

            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(resp.content))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
            out["kind"] = "pdf"
            out["pages"] = len(reader.pages)
            out["text"] = text[:6000]
        except Exception as e:
            out["kind"] = "pdf"
            out["error"] = f"PDF parse failed: {type(e).__name__}: {str(e)[:200]}"
    else:
        # Strip tags crudely so we can read the content
        import re

        stripped = re.sub(r"<script.*?</script>", " ", resp.text, flags=re.DOTALL | re.IGNORECASE)
        stripped = re.sub(r"<style.*?</style>", " ", stripped, flags=re.DOTALL | re.IGNORECASE)
        stripped = re.sub(r"<[^>]+>", " ", stripped)
        stripped = re.sub(r"\s+", " ", stripped).strip()
        out["kind"] = "html"
        out["text"] = stripped[:6000]

    return out


@app.get("/admin/wsl-probe")
async def wsl_probe(
    biennium: str = Query(default="2025-26"),
    bill_number: str = Query(default="1217"),
    topical_index: str = Query(default="Housing"),
    token: str | None = Query(default=None),
):
    """Probe WSL Web Services to figure out which call pattern works.

    wa_leg is currently 500'ing on every request — this hits multiple
    endpoint/parameter variants and returns the raw status + response
    snippet for each so we can see exactly what WSL accepts.

    Usage:
      /admin/wsl-probe?token=YOUR_TOKEN
      /admin/wsl-probe?biennium=2025-26&bill_number=1217&topical_index=Housing&token=...
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    import httpx

    base = "https://wslwebservices.leg.wa.gov"
    headers_default = {
        "User-Agent": "jeanne-machine/1.0 (rental policy tracker)",
        "Accept": "application/xml,text/xml,*/*",
    }

    # WSL has multiple .asmx services; the housing/topical index methods could
    # live on any of them. Probe the ones most likely to expose bill/topic
    # discovery methods.
    candidate_services = [
        "LegislationService",
        "LegislationDocumentService",
        "SponsorService",
        "BillSummaryService",
        "AmendmentService",
        "LegislativeCalendarService",
        "CommitteeMeetingService",
        "CommitteeActionService",
        "LegislativeDocumentService",
    ]

    import re

    services_summary = []
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        for svc in candidate_services:
            url = f"{base}/{svc}.asmx"
            try:
                resp = await client.get(url, headers=headers_default)
                # ASMX help page links every method as <a href="...?op=MethodName">
                methods = sorted(set(re.findall(r"\?op=([A-Za-z0-9_]+)", resp.text)))
                services_summary.append(
                    {
                        "service": svc,
                        "url": url,
                        "status": resp.status_code,
                        "method_count": len(methods),
                        "methods": methods,
                    }
                )
            except Exception as e:
                services_summary.append(
                    {
                        "service": svc,
                        "url": url,
                        "status": None,
                        "method_count": 0,
                        "methods": [],
                        "error": f"{type(e).__name__}: {str(e)[:200]}",
                    }
                )

    # Also re-confirm the known-good GetLegislation call still works.
    known_good: dict = {}
    list_call: dict = {}
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            resp = await client.get(
                f"{base}/LegislationService.asmx/GetLegislation",
                params={"biennium": biennium, "billNumber": bill_number},
                headers=headers_default,
            )
            known_good = {
                "status": resp.status_code,
                "snippet": resp.text[:500],
            }
        except Exception as e:
            known_good = {"error": f"{type(e).__name__}: {str(e)[:200]}"}

        # Try the bulk-list method wa_leg uses, with several since-date formats
        # so we can see which one returns non-zero results.
        list_variants = [
            ("sinceDate=2025-01-01", {"biennium": biennium, "sinceDate": "2025-01-01"}),
            ("sinceDate=2024-01-01", {"biennium": biennium, "sinceDate": "2024-01-01"}),
            ("sinceDate=2025-01-01T00:00:00", {"biennium": biennium, "sinceDate": "2025-01-01T00:00:00"}),
            ("SinceDate=2025-01-01 (PascalCase)", {"biennium": biennium, "SinceDate": "2025-01-01"}),
        ]
        list_call = {"variants": []}
        for label, params in list_variants:
            try:
                resp = await client.get(
                    f"{base}/LegislationService.asmx/GetLegislationInfoIntroducedSince",
                    params=params,
                    headers=headers_default,
                )
                list_call["variants"].append(
                    {
                        "label": label,
                        "url": str(resp.request.url),
                        "status": resp.status_code,
                        "snippet": resp.text[:1500],
                    }
                )
            except Exception as e:
                list_call["variants"].append(
                    {
                        "label": label,
                        "status": None,
                        "error": f"{type(e).__name__}: {str(e)[:200]}",
                    }
                )

    return {
        "biennium": biennium,
        "services": services_summary,
        "known_good_GetLegislation": known_good,
        "GetLegislationInfoIntroducedSince": list_call,
    }


@app.get("/admin/backfill-bill")
async def admin_backfill_bill(
    state: str = Query(..., description="Two-letter state code, e.g. wa"),
    identifier: str = Query(..., description="Bill identifier, e.g. HB1217 or SB26-054"),
    token: str | None = Query(default=None),
):
    """Surgical backfill: fetch one specific bill from Open States and ingest it.

    Bypasses the normal time-window and pagination flow. Useful when a known
    bill isn't being picked up by routine ingest.

    Usage:
      /admin/backfill-bill?state=wa&identifier=HB1217&token=YOUR_TOKEN
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    import httpx

    from adapters.openstates import OpenStatesAdapter
    from audit import _find_os_bill
    from enrichment.pipeline import ingest_raw_doc

    async with httpx.AsyncClient(timeout=60.0) as client:
        bill = await _find_os_bill(client, state.lower(), identifier)
    if not bill:
        return {
            "status": "not_found",
            "message": f"Open States has no bill matching {state.upper()}:{identifier}",
        }

    adapter = OpenStatesAdapter()
    doc = adapter._normalize_bill(bill, state.lower())
    if not doc:
        return {"status": "normalize_failed", "bill_id": bill["id"]}

    async with async_session() as session:
        raw = await ingest_raw_doc(session, doc)
        await session.commit()
        if not raw:
            return {
                "status": "duplicate",
                "bill_id": bill["id"],
                "message": "Already in DB (content_hash match)",
            }
        return {
            "status": "ingested",
            "bill_id": bill["id"],
            "raw_document_id": raw.id,
            "title": doc.title,
        }


@app.get("/admin/audit/coverage")
async def admin_audit_coverage(
    state: list[str] = Query(default=[]),
    days_back: int = Query(default=30, ge=1, le=730),
    token: str | None = Query(default=None),
):
    """Compare housing-tagged Open States bills to what's in our DB.

    Usage:
      /admin/audit/coverage?token=YOUR_TOKEN&state=co&state=wa&days_back=90

    With no `state` param, runs against all 50 jurisdictions — slow, may
    exceed Railway's request timeout. Pass one or more `state=XX` for a
    fast targeted run.
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    from adapters.openstates import ALL_STATES
    from audit import coverage

    states = [s.lower() for s in state] if state else ALL_STATES
    return await coverage(states, days_back)


@app.get("/admin/audit/trace")
async def admin_audit_trace(
    bill: list[str] = Query(default=[]),
    rerun_classifier: bool = Query(default=True),
    token: str | None = Query(default=None),
):
    """Trace specific bills through the pipeline.

    Usage:
      /admin/audit/trace?token=YOUR_TOKEN&bill=CO:SB26-054&bill=WA:HB1217

    `rerun_classifier=true` (default) re-runs the Haiku relevance check on
    the stored raw_text when no PolicyItem exists, so you can see what
    verdict it would give now.
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    if not bill:
        return JSONResponse(
            status_code=400,
            content={"error": "Provide at least one bill, e.g. ?bill=CO:SB26-054"},
        )

    from audit import trace

    return await trace(bill, rerun_classifier)


@app.get("/admin/os-probe")
async def admin_os_probe(
    state: str = Query(default="co"),
    identifier: str = Query(default="HB26-1196"),
    token: str | None = Query(default=None),
):
    """Probe OpenStates directly: what does it actually have for this state/bill?

    Distinguishes a *source-coverage gap* (OpenStates doesn't have the bill /
    the current session) from an *ingestion-window miss* (we just never fetched
    it). Returns:
      - whether a q-search finds the specific bill,
      - the 20 most-recently-updated bills for the state (identifier + session
        + updated_at), so you can see if the current session is present at all.

    Usage: /admin/os-probe?state=co&identifier=HB26-1196&token=YOUR_TOKEN
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    import httpx

    from adapters.openstates import BASE_URL, STATE_TO_JURISDICTION

    jid = STATE_TO_JURISDICTION.get(state.lower())
    if not jid:
        return {"error": f"no OCD jurisdiction for state '{state}'"}
    headers = {"X-API-KEY": settings.openstates_api_key, "Accept": "application/json"}
    norm = identifier.replace(" ", "").replace("-", "").lower()

    def slim(b: dict) -> dict:
        return {
            "identifier": b.get("identifier"),
            "session": b.get("session"),
            "updated_at": b.get("updated_at"),
            "latest_action": b.get("latest_action_date"),
            "title": (b.get("title") or "")[:80],
        }

    out: dict = {"state": state.upper(), "identifier": identifier}
    async with httpx.AsyncClient(timeout=60.0) as client:
        # 1) Targeted q-search for the specific bill.
        r1 = await client.get(
            f"{BASE_URL}/bills",
            params={"jurisdiction": jid, "q": identifier, "per_page": 20},
            headers=headers,
        )
        out["q_search_status"] = r1.status_code
        hits = r1.json().get("results", []) if r1.status_code == 200 else []
        out["q_search_identifiers"] = [b.get("identifier") for b in hits]
        out["q_search_match"] = any(
            (b.get("identifier") or "").replace(" ", "").replace("-", "").lower() == norm
            for b in hits
        )
        if not (200 <= r1.status_code < 300):
            out["q_search_error"] = r1.text[:300]

        # 2) Most-recently-updated bills for the state (is the current session here?).
        r2 = await client.get(
            f"{BASE_URL}/bills",
            params={"jurisdiction": jid, "sort": "updated_desc", "per_page": 20},
            headers=headers,
        )
        out["recent_status"] = r2.status_code
        if 200 <= r2.status_code < 300:
            data = r2.json()
            out["recent_total_items"] = data.get("pagination", {}).get("total_items")
            results = data.get("results", [])
            out["recent_bills"] = [slim(b) for b in results]
            out["sessions_seen"] = sorted(
                {b.get("session") for b in results if b.get("session")}
            )
        else:
            out["recent_error"] = r2.text[:300]

    return out


@app.get("/admin/reclassify-housing")
async def reclassify_housing(
    token: str | None = Query(default=None),
    limit: int = Query(default=500, le=2000),
    session: AsyncSession = Depends(get_session),
):
    """Re-run enrichment on docs with a curated housing subject tag that the
    old (pre-override) classifier dropped — i.e. classified, but no PolicyItem.

    Targeted backfill for the subject-override change (the fix for CO
    HB26-1196). Does NOT post to Slack — safe to run without notifying anyone.
    Idempotent: a doc that's now relevant gets a PolicyItem; re-running skips
    docs that already have one.

      GET /admin/reclassify-housing?token=YOUR_TOKEN
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    from enrichment.keywords import has_housing_subject_tag
    from enrichment.pipeline import enrich_document

    have_item = select(PolicyItem.raw_document_id)
    q = (
        select(RawDocument)
        .where(RawDocument.classified_at.is_not(None))
        .where(RawDocument.raw_text.like("%Subjects:%"))
        .where(RawDocument.id.not_in(have_item))
        .limit(limit)
    )
    rows = (await session.execute(q)).scalars().all()

    checked = 0
    resurfaced = 0
    for raw in rows:
        if not has_housing_subject_tag(raw.raw_text or ""):
            continue
        checked += 1
        raw.classified_at = None  # re-open for classification under the override
        try:
            item = await enrich_document(session, raw)
            if item:
                resurfaced += 1
        except Exception as e:
            logger.error(f"reclassify-housing failed for {raw.external_id}: {e}")
    await session.commit()
    return {"candidates_with_subject_tag": checked, "newly_surfaced": resurfaced}


@app.get("/admin/reenrich")
async def admin_reenrich(
    external_id: list[str] = Query(default=[]),
    token: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
):
    """Re-run enrichment on specific raw docs, by external_id (repeatable).

    For docs a run dropped as unparseable (the ids a red daily run lists):
    they were marked classified, so no queue picks them up again. This
    re-opens each one that has no PolicyItem and enriches it now, and says
    per doc whether it became relevant, irrelevant, or failed again (and
    why). Does not post to Slack.

      GET /admin/reenrich?external_id=ocd-bill/...&external_id=ocd-bill/...&token=...
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})
    ids = [i.strip() for raw_ids in external_id for i in raw_ids.split(",") if i.strip()]
    if not ids:
        return JSONResponse(status_code=400, content={"error": "Pass at least one external_id"})
    if len(ids) > 20:
        return JSONResponse(status_code=400, content={"error": "At most 20 external_ids per call"})

    from enrichment.pipeline import enrich_counted, new_run_counters

    out = []
    for ext_id in ids:
        raw = (
            await session.execute(select(RawDocument).where(RawDocument.external_id == ext_id))
        ).scalars().first()
        if raw is None:
            out.append({"external_id": ext_id, "result": "not_found"})
            continue
        item = (
            await session.execute(select(PolicyItem).where(PolicyItem.raw_document_id == raw.id))
        ).scalars().first()
        if item is not None:
            out.append({"external_id": ext_id, "result": "already_enriched", "item_id": item.id})
            continue
        raw.classified_at = None
        raw.parse_failures = 0
        counters = new_run_counters()
        new_item = await enrich_counted(session, raw, counters)
        await session.commit()
        if new_item is not None:
            entry = {"result": "relevant", "item_id": new_item.id, "title": new_item.title}
        elif counters["parse_errors"]:
            entry = {"result": "unparseable", "why": counters["parse_failed_reasons"].get(ext_id)}
        elif counters["api_errors"]:
            entry = {"result": "api_error", "why": counters["api_stop_reason"]}
        else:
            entry = {"result": "irrelevant"}
        out.append({"external_id": ext_id, **entry})
    return {"docs": out}


# Words that make a rejected doc worth a second look: a doc mentioning these
# near the top is plausibly a landlord-tenant bill. Narrower than the keyword
# prescreen, which also matches "housing", "premises" and the like.
_RELEVANCE_AUDIT_RE = re.compile(
    r"\b(landlord|tenan|evict|security deposit|lease|rental|rent control|rent increase)",
    re.IGNORECASE,
)


@app.get("/admin/relevance-audit")
async def relevance_audit(
    days: int = Query(default=7, ge=1, le=60),
    recheck: int = Query(default=0, ge=0, le=30),
    token: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
):
    """Is the classifier rejecting too much? Read-only.

    For docs classified in the last `days`: per source, how many were
    classified and how many became items. Rejected docs whose first 600
    characters name a landlord-tenant term are counted and sampled.
    `recheck=N` re-runs the classifier on N of those (no writes) and shows
    each verdict, to tell a strict classifier from noisy input.

      GET /admin/relevance-audit?days=7&recheck=20&token=...
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    from enrichment.classifier import classify_document
    from storage.models import SourceAdapter

    since = datetime.utcnow() - timedelta(days=days)
    rows = (
        await session.execute(
            select(
                SourceAdapter.name,
                RawDocument.external_id,
                RawDocument.raw_text,
                PolicyItem.id,
            )
            .join(SourceAdapter, SourceAdapter.id == RawDocument.source_adapter_id)
            .outerjoin(PolicyItem, PolicyItem.raw_document_id == RawDocument.id)
            .where(RawDocument.classified_at >= since)
        )
    ).all()

    by_source: dict[str, dict] = {}
    suspects: list[tuple[str, str, str]] = []
    for source, ext_id, raw_text, item_id in rows:
        b = by_source.setdefault(
            source, {"classified": 0, "relevant": 0, "rejected_with_lt_terms": 0}
        )
        b["classified"] += 1
        if item_id is not None:
            b["relevant"] += 1
            continue
        head = (raw_text or "")[:600]
        if _RELEVANCE_AUDIT_RE.search(head):
            b["rejected_with_lt_terms"] += 1
            suspects.append((source, ext_id, raw_text or ""))

    def first_line(t: str) -> str:
        return (t.strip().splitlines() or [""])[0][:160]

    rechecked = []
    for source, ext_id, raw_text in suspects[:recheck]:
        try:
            verdict = await classify_document(raw_text)
            rechecked.append({
                "external_id": ext_id, "source": source, "title": first_line(raw_text),
                "relevant": verdict["relevant"], "confidence": verdict["confidence"],
                "funding_only": verdict["funding_only"],
            })
        except (EnrichmentAPIError, EnrichmentParseError) as e:
            rechecked.append({"external_id": ext_id, "source": source, "error": str(e)[:200]})

    total = sum(b["classified"] for b in by_source.values())
    relevant = sum(b["relevant"] for b in by_source.values())
    return {
        "days": days,
        "classified": total,
        "relevant": relevant,
        "relevant_pct": round(100 * relevant / total, 2) if total else None,
        "relevance_threshold": settings.relevance_confidence_threshold,
        "by_source": dict(sorted(by_source.items(), key=lambda kv: -kv[1]["classified"])),
        "rejected_with_lt_terms": len(suspects),
        "rejected_sample": [
            {"external_id": e, "source": s, "title": first_line(t)} for s, e, t in suspects[:25]
        ],
        "rechecked": rechecked,
    }


@app.get("/admin/legiscan-usage")
async def legiscan_usage(token: str | None = Query(default=None)):
    """LegiScan query spend this month, the budget, and the caches. Read-only.

      GET /admin/legiscan-usage?token=...

    Our counter can lag LegiScan's own count a little (manual probes, calls
    made before a deploy). LegiScan's number is in its over-limit message.
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})
    from adapters.legiscan import getbill_allowance
    from storage.models import LegiScanBill, LegiScanSearchCache

    now = datetime.utcnow()
    out: dict = {
        "month": f"{now.year:04d}-{now.month:02d}",
        "plan_limit": settings.legiscan_plan_limit,
        "budget": settings.legiscan_effective_budget,
        "configured_budget": settings.legiscan_monthly_budget,
        "days_left_in_month": _days_left_in_month(now),
        "search_cache_hours": settings.legiscan_search_cache_hours,
    }
    try:
        used = await _legiscan_month_used()
        remaining = max(0, settings.legiscan_effective_budget - used)
        cached = await _legiscan_cached_searches()
        queries = settings.legiscan_search_queries_list
        to_send = sum(1 for q in queries if q not in cached)
        out.update({
            "used": used,
            "remaining": remaining,
            "paused": _legiscan_paused(remaining),
            "next_run_getbill_allowance": getbill_allowance(
                remaining, _days_left_in_month(now), settings.legiscan_search_max_getbill,
                reserve=to_send,
            ),
            "searches_cached_fresh": len(cached),
            "searches_next_run_will_send": to_send,
        })
        async with async_session() as session:
            out["bills_in_hash_cache"] = (
                await session.execute(select(func.count()).select_from(LegiScanBill))
            ).scalar_one()
            out["bills_fetched_last_24h"] = (
                await session.execute(
                    select(func.count()).select_from(LegiScanBill).where(
                        LegiScanBill.fetched_at >= now - timedelta(hours=24)
                    )
                )
            ).scalar_one()
            out["search_cache"] = [
                {"query": q, "fetched_at": f.isoformat() if f else None, "hits": len(r or [])}
                for q, f, r in (
                    await session.execute(
                        select(
                            LegiScanSearchCache.query,
                            LegiScanSearchCache.fetched_at,
                            LegiScanSearchCache.results,
                        ).order_by(LegiScanSearchCache.query)
                    )
                ).all()
            ]
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e)[:300]}"
    return out


@app.get("/admin/legiscan-trace")
async def legiscan_trace(
    bill_id: int,
    heal: bool = Query(default=False),
    token: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
):
    """Trace a LegiScan bill through the pipeline (audit.py is OpenStates-only).

    Shows every raw doc for the bill (external_id prefix legiscan-{bill_id}),
    its classification state, and any PolicyItem — the ground truth for
    "where did this bill go?".

    `heal=true`: for docs that are STUCK (classified, no PolicyItem), re-run
    enrichment now under current classifier logic. Does not post to Slack.

      GET /admin/legiscan-trace?bill_id=2114530&token=...
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    from enrichment.pipeline import enrich_document

    rows = (
        await session.execute(
            select(RawDocument).where(
                RawDocument.external_id.like(f"legiscan-{bill_id}%")
            )
        )
    ).scalars().all()

    out = []
    for raw in rows:
        item = (
            await session.execute(
                select(PolicyItem).where(PolicyItem.raw_document_id == raw.id)
            )
        ).scalar_one_or_none()
        entry = {
            "raw_id": raw.id,
            "external_id": raw.external_id,
            "classified": raw.classified_at.isoformat() if raw.classified_at else None,
            "has_subjects_line": "Subjects:" in (raw.raw_text or ""),
            "raw_text_head": (raw.raw_text or "")[:300],
            "item_id": item.id if item else None,
            "item_title": item.title if item else None,
            "healed": None,
        }
        if heal and raw.classified_at is not None and item is None:
            raw.classified_at = None
            try:
                new_item = await enrich_document(session, raw)
                entry["healed"] = {
                    "created_item_id": new_item.id if new_item else None,
                    "verdict": "relevant" if new_item else "irrelevant",
                }
            except Exception as e:
                entry["healed"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
        out.append(entry)
    if heal:
        await session.commit()
    return {"bill_id": bill_id, "raw_docs": len(out), "docs": out}


@app.get("/admin/reset-raw")
async def reset_raw_documents(
    token: str | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
):
    """Delete all raw documents and policy items to start fresh.

    Usage: /admin/reset-raw?token=YOUR_TOKEN
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    from storage.models import DigestSend

    await session.execute(text("DELETE FROM digest_send"))
    await session.execute(text("DELETE FROM policy_item"))
    await session.execute(text("DELETE FROM raw_document"))
    await session.commit()

    return {"status": "ok", "message": "All raw documents and policy items deleted. Run the pipeline again to re-ingest."}


# ── Cron: Daily Pipeline ──────────────────────────────────────────


@app.get("/admin/migrate")
async def admin_migrate(token: str | None = Query(default=None)):
    """Re-run the idempotent schema migrations and report each step.

    Startup runs these too; use this when /health shows schema_ok false.
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})
    return await asyncio.to_thread(run_schema_migrations)


@app.get("/admin/cron-daily")
async def cron_daily(token: str | None = Query(default=None)):
    """Cron-friendly endpoint: ingest last 3 days + enrich up to 50 docs.

    Set up a Railway cron service or external cron to hit this daily:
      GET /admin/cron-daily?token=YOUR_TOKEN

    Uses a 3-day lookback (not 1) to catch items published on weekends
    or that appeared late in a feed.
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    # run_token lets the workflow's verify step find THIS run's record in
    # /admin/pipeline-status -> last_by_kind.daily, not yesterday's.
    # Written to pipeline_run before we answer, so a redeploy right after
    # this can't lose the run: the next process resumes it.
    run_token = await _begin_run(
        "daily",
        params={"task": "pipeline", "days_back": 3, "batch_size": 300, "states_filter": None},
    )
    asyncio.create_task(
        _run_pipeline_task(days_back=3, batch_size=300, run_kind="daily", run_token=run_token)
    )
    return {
        "status": "started",
        "run_token": run_token,
        "message": "Daily cron pipeline started (3 days back, 300 enrichment batch).",
    }


async def _run_search_sweep_task():
    """Daily lightweight sweep: LegiScan full-text search only.

    Touches no other source. Runs once a day (cron-search.yml): the free
    LegiScan key allows only 10,000 queries/month. A quiet run costs the 16
    standing searches (cached for the daily pipeline that follows) plus
    getBill only for bills whose change_hash moved. Each run: search → ingest
    → enrich exactly what was ingested → capped act-now Slack push.
    """
    global _pipeline_status
    _pipeline_status = {"running": True, "last_run": datetime.utcnow().isoformat(), "last_result": None}
    run_token = await _begin_run("search")
    from enrichment.pipeline import new_run_counters

    results = {"ingested": 0, "enriched": 0, **new_run_counters(), "errors": []}
    new_item_ids: list[int] = []
    try:
        from enrichment.pipeline import ingest_raw_doc

        ls_budget = await _legiscan_budget_remaining()
        if ls_budget <= 0:
            # Month used up (our ceiling, or LegiScan said we're over): skip
            # with no calls. Not an error; resumes on the 1st.
            results["legiscan"] = _legiscan_paused(ls_budget)
            _pipeline_status = {
                "running": False,
                "last_run": datetime.utcnow().isoformat(),
                "last_result": results,
            }
            await _end_run("search", run_token, results)
            return
        ls_seen = await _legiscan_seen_change_hashes()
        adapter = await _build_legiscan_search_adapter(ls_seen, ls_budget)
        try:
            docs = await adapter.fetch_new_items(datetime.utcnow())
        finally:
            # Persist spend, fetched hashes and searches even if it raised.
            await _legiscan_after_run(adapter, results)
            results["legiscan_queries_used"] = adapter.queries_used
        if adapter.quota_exhausted:
            results["errors"].append(f"legiscan_search: stopped, {adapter.quota_message}")

        new_raw_ids: list[int] = []
        async with async_session() as session:
            for doc in docs:
                raw = await ingest_raw_doc(session, doc)
                if raw:
                    results["ingested"] += 1
                    new_raw_ids.append(raw.id)
            await session.commit()
        results["legiscan_search_stats"] = adapter.last_run_stats.get("_totals", {})

        # Enrich exactly what this sweep ingested — nothing waits for a batch.
        # Docs that hit an API error stay queued; the daily run picks them up.
        await _enrich_queue(new_raw_ids, results, new_item_ids)

        if new_item_ids and settings.slack_webhook_url:
            await _push_act_now_alerts(new_item_ids, results)
    except Exception as e:
        results["errors"].append(f"search sweep error: {str(e)}")
        logger.error(f"Search sweep failed: {e}", exc_info=True)

    _pipeline_status = {
        "running": False,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": results,
    }
    await _end_run("search", run_token, results)


@app.get("/admin/cron-search")
async def cron_search(token: str | None = Query(default=None)):
    """Frequent cron: the LegiScan full-text search sweep (see task above).

      GET /admin/cron-search?token=YOUR_TOKEN

    Safe to call every 1-2 hours. Skips if a pipeline is already running so
    overlapping crons can't pile up.
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})
    if _pipeline_status.get("running"):
        return {"status": "skipped", "message": "A pipeline run is already in progress."}

    asyncio.create_task(_run_search_sweep_task())
    return {"status": "started", "message": "Search sweep started. Progress via /admin/pipeline-status."}


@app.get("/admin/cron-effective-alerts")
async def cron_effective_alerts(
    lookahead_days: int = Query(default=90, ge=1, le=365),
    dry_run: bool = Query(default=False),
    token: str | None = Query(default=None),
):
    """Daily check: Slack a heads-up about items going into effect soon.

    Finds policy items with effective_date within `lookahead_days` from now
    that haven't been alerted yet, sends a single Slack message listing
    them grouped by state, and marks them so we don't re-alert.

    Defaults to a 90-day window — items typically surface 60-90 days out
    on the daily cron pass.

    Usage:
      GET /admin/cron-effective-alerts?token=YOUR_TOKEN
      GET /admin/cron-effective-alerts?lookahead_days=120&dry_run=true&token=...
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    if dry_run:
        # Run synchronously so the preview returns the result inline (no
        # need to round-trip through pipeline-status).
        return await _collect_effective_alert_preview(lookahead_days)

    asyncio.create_task(_run_effective_alerts_task(lookahead_days, dry_run))
    return {
        "status": "started",
        "message": (
            f"Effective-date alert check started (lookahead={lookahead_days}d). "
            "Check /admin/pipeline-status."
        ),
    }


async def _collect_effective_alert_preview(lookahead_days: int) -> dict:
    """Synchronous read-only version used by the dry-run / preview button."""
    now = datetime.utcnow()
    cutoff = now + timedelta(days=lookahead_days)
    async with async_session() as session:
        q = (
            select(PolicyItem, Jurisdiction)
            .join(Jurisdiction, PolicyItem.jurisdiction_id == Jurisdiction.id, isouter=True)
            .where(
                PolicyItem.effective_date.isnot(None),
                PolicyItem.effective_date > now,
                PolicyItem.effective_date <= cutoff,
            )
            .order_by(PolicyItem.effective_date.asc())
        )
        rows = list((await session.execute(q)).all())

    entries = []
    for item, jur in rows:
        days_out = (item.effective_date.replace(tzinfo=None) - now).days
        entries.append({
            "id": item.id,
            "title": item.title,
            "state": (jur.state_code if jur else None),
            "jurisdiction": (jur.name if jur else "?"),
            "effective_date": item.effective_date.date().isoformat(),
            "days_out": days_out,
            "impact_score": item.impact_score,
            "already_alerted": item.effective_alert_sent_at is not None,
            "source_url": item.source_url,
        })
    return {
        "lookahead_days": lookahead_days,
        "total": len(entries),
        "unsent_count": sum(1 for e in entries if not e["already_alerted"]),
        "items": entries,
    }


async def _run_effective_alerts_task(lookahead_days: int, dry_run: bool):
    global _pipeline_status
    _pipeline_status = {
        "running": True,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": None,
    }

    results = {
        "lookahead_days": lookahead_days,
        "dry_run": dry_run,
        "items_alerted": 0,
        "slack_sent": False,
        "items": [],
        "errors": [],
    }

    try:
        now = datetime.utcnow()
        cutoff = now + timedelta(days=lookahead_days)

        async with async_session() as session:
            q = (
                select(PolicyItem, Jurisdiction)
                .join(Jurisdiction, PolicyItem.jurisdiction_id == Jurisdiction.id, isouter=True)
                .where(
                    PolicyItem.effective_date.isnot(None),
                    PolicyItem.effective_date > now,
                    PolicyItem.effective_date <= cutoff,
                )
            )
            if not dry_run:
                q = q.where(PolicyItem.effective_alert_sent_at.is_(None))
            q = q.order_by(PolicyItem.effective_date.asc())
            rows = list((await session.execute(q)).all())

            entries = []
            for item, jur in rows:
                days_out = (item.effective_date.replace(tzinfo=None) - now).days
                entries.append({
                    "id": item.id,
                    "title": item.title,
                    "state": (jur.state_code if jur else None),
                    "jurisdiction": (jur.name if jur else "?"),
                    "effective_date": item.effective_date.date().isoformat(),
                    "days_out": days_out,
                    "impact_score": item.impact_score,
                    "source_url": item.source_url,
                })
            results["items"] = entries
            results["items_alerted"] = len(entries)

            # Send Slack
            if entries and settings.slack_webhook_url:
                try:
                    from digest.slack import send_to_slack

                    blocks = _build_effective_alert_blocks(entries, lookahead_days)
                    fallback = (
                        f"Jeanne: {len(entries)} item"
                        f"{'s' if len(entries) != 1 else ''} taking effect "
                        f"in the next {lookahead_days} days"
                    )
                    ok = await send_to_slack(settings.slack_webhook_url, blocks, fallback_text=fallback)
                    results["slack_sent"] = bool(ok)
                except Exception as e:
                    results["errors"].append(f"slack: {type(e).__name__}: {str(e)[:200]}")
                    logger.error(f"Effective-date Slack send failed: {e}")

            # Mark alerted so we don't re-send. Skipped on dry_run.
            if entries and not dry_run:
                ids = [item.id for item, _ in rows]
                stamp = datetime.utcnow()
                for item, _ in rows:
                    item.effective_alert_sent_at = stamp
                await session.commit()
                logger.info(f"Marked {len(ids)} items as effective-alert-sent.")

    except Exception as e:
        results["errors"].append(f"task: {type(e).__name__}: {str(e)[:300]}")
        logger.error(f"Effective-alert task failed: {e}", exc_info=True)

    _pipeline_status = {
        "running": False,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": results,
    }


def _build_effective_alert_blocks(entries: list[dict], lookahead_days: int) -> list[dict]:
    """Group entries by state and build a Slack block list."""
    by_state: dict[str, list[dict]] = {}
    for e in entries:
        key = e["state"] or e["jurisdiction"] or "—"
        by_state.setdefault(key, []).append(e)

    blocks: list[dict] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"Heads-up: {len(entries)} item{'s' if len(entries) != 1 else ''} taking effect in the next {lookahead_days} days",
            },
        }
    ]
    for state in sorted(by_state.keys()):
        items = by_state[state]
        lines = []
        for e in items:
            link = f"<{e['source_url']}|{e['title']}>" if e.get("source_url") else e["title"]
            impact = e.get("impact_score") or ""
            impact_str = f" · *{impact.upper()}*" if impact else ""
            lines.append(
                f"• {link}\n  _Effective {e['effective_date']} ({e['days_out']} days out){impact_str}_"
            )
        section = {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*{state}*\n" + "\n".join(lines),
            },
        }
        blocks.append(section)
    return blocks


@app.get("/admin/cron-weekly-digest")
async def cron_weekly_digest(token: str | None = Query(default=None)):
    """Cron-friendly endpoint: send weekly digest to all active subscribers.

    Set up a cron to hit this every Monday morning:
      GET /admin/cron-weekly-digest?token=YOUR_TOKEN
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    asyncio.create_task(_run_digest_task("weekly"))
    return {"status": "started", "message": "Weekly digest task started."}


# ── Admin: Slack Digest ────────────────────────────────────────────


@app.get("/admin/send-slack-digest")
async def send_slack_digest(
    frequency: str = Query(default="weekly"),
    days_back: int = Query(default=0, ge=0, le=90),
    token: str | None = Query(default=None),
):
    """Send a digest to the configured Slack webhook.

    Usage: /admin/send-slack-digest?frequency=weekly&token=YOUR_TOKEN

    - frequency: daily|weekly — controls default lookback window
    - days_back: override lookback (e.g. days_back=30 for first send)
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    if not settings.slack_webhook_url:
        return JSONResponse(
            status_code=400,
            content={"error": "SLACK_WEBHOOK_URL not configured. Set it on Railway and redeploy."},
        )

    asyncio.create_task(_run_slack_digest_task(frequency, days_back))
    return {
        "status": "started",
        "message": f"Slack digest ({frequency}) task started. Check /admin/pipeline-status for results.",
    }


@app.get("/admin/cron-weekly-slack")
async def cron_weekly_slack(token: str | None = Query(default=None)):
    """Cron endpoint for weekly Slack digest."""
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})
    if not settings.slack_webhook_url:
        return JSONResponse(status_code=400, content={"error": "SLACK_WEBHOOK_URL not configured"})
    asyncio.create_task(_run_slack_digest_task("weekly", 0))
    return {"status": "started", "message": "Weekly Slack digest task started."}


@app.get("/admin/cron-daily-slack")
async def cron_daily_slack(token: str | None = Query(default=None)):
    """Cron endpoint for daily Slack digest."""
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})
    if not settings.slack_webhook_url:
        return JSONResponse(status_code=400, content={"error": "SLACK_WEBHOOK_URL not configured"})
    asyncio.create_task(_run_slack_digest_task("daily", 0))
    return {"status": "started", "message": "Daily Slack digest task started."}


@app.get("/admin/slack-budget")
async def slack_budget(token: str | None = Query(default=None)):
    """Show this week's Slack digest budget usage and the recent post history.

    Read-only. Confirms the 'max N posts/week' cap at a glance: how many
    digests have gone out this ISO week, the cap, and whether real-time
    per-sweep alerts are on.
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    from digest.slack import digest_posts_this_week
    from storage.models import SlackPost

    async with async_session() as session:
        used = await digest_posts_this_week(session)
        recent = (
            await session.execute(
                select(SlackPost).order_by(SlackPost.posted_at.desc()).limit(10)
            )
        ).scalars().all()

    budget = settings.slack_weekly_post_budget
    return {
        "weekly_post_budget": budget,
        "posts_this_week": used,
        "remaining_this_week": max(budget - used, 0),
        "realtime_alerts_enabled": settings.slack_realtime_alerts,
        "recent_posts": [
            {
                "kind": p.kind,
                "item_count": p.item_count,
                "iso_year": p.iso_year,
                "iso_week": p.iso_week,
                "posted_at": p.posted_at.isoformat() if p.posted_at else None,
            }
            for p in recent
        ],
    }


@app.get("/admin/hub-alerts")
async def hub_alerts(
    days_back: int = Query(default=1, ge=1, le=90),
    min_impact: str = Query(default="med"),
    token: str | None = Query(default=None),
):
    """Producer payload for The Plunger's hub delivery (POST /api/cron/deliver).

    Returns a slack_alerts.json-shaped document: one aggregated policy-radar
    digest alert covering med/high-impact items discovered in the lookback
    window, a standalone alert per action_needed=='urgent' item, and a
    product-change flag per high-impact item whose topics map to a product
    surface (enrichment/product_areas.py) and whose effective date is near.
    The hub dedupes on alert_id, so calling this repeatedly is safe.

    Usage: /admin/hub-alerts?days_back=1&token=YOUR_TOKEN
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    from enrichment.product_areas import FLAG_EFFECTIVE_WINDOW_DAYS, product_impact

    impacts = ["high"] if min_impact == "high" else ["med", "high"]
    since = datetime.utcnow() - timedelta(days=days_back)

    async with async_session() as session:
        result = await session.execute(
            select(PolicyItem)
            .where(PolicyItem.discovered_at >= since)
            .where(PolicyItem.impact_score.in_(impacts))
            .order_by(PolicyItem.impact_score.desc(), PolicyItem.discovered_at.desc())
            .limit(50)
        )
        items = list(result.scalars().all())

        jur_ids = {i.jurisdiction_id for i in items if i.jurisdiction_id}
        jur_names: dict[int, str] = {}
        if jur_ids:
            jres = await session.execute(
                select(Jurisdiction).where(Jurisdiction.id.in_(jur_ids))
            )
            jur_names = {j.id: (j.state_code or j.name) for j in jres.scalars().all()}

    def _line(item: PolicyItem) -> str:
        emoji = {"high": "\U0001f534", "med": "\U0001f7e1"}.get(item.impact_score, "\U0001f7e2")
        jur = jur_names.get(item.jurisdiction_id, "")
        link = f"<{item.source_url}|{item.title}>" if item.source_url else item.title
        eff = (
            f" · effective {item.effective_date.date().isoformat()}"
            if item.effective_date
            else ""
        )
        summary = (item.summary or "")[:300]
        return f"{emoji} *{jur}* {link}{eff}\n_{summary}_"

    today = datetime.utcnow().date().isoformat()
    alerts = []
    if items:
        ids = ",".join(str(i.id) for i in items)
        digest_id = hashlib.sha1(f"policy-digest:{today}:{ids}".encode()).hexdigest()[:12]
        shown = items[:15]
        body = "\n\n".join(_line(i) for i in shown)
        if len(items) > len(shown):
            body += f"\n\n…and {len(items) - len(shown)} more"
        alerts.append(
            {
                "alert_id": digest_id,
                "brand": "policy",
                "kind": "policy_digest",
                "mode": "draft",
                "slack_target": None,
                "severity": "high" if any(i.impact_score == "high" for i in items) else "elevated",
                "subject": f"Policy radar — {len(items)} item{'s' if len(items) != 1 else ''} (last {days_back}d)",
                "body": body,
            }
        )
        for item in items:
            if item.action_needed == "urgent":
                urgent_body = _line(item)
                if item.impact_reasoning:
                    urgent_body += f"\n\n*Why it matters:* {item.impact_reasoning}"
                alerts.append(
                    {
                        "alert_id": hashlib.sha1(f"policy-urgent:{item.id}".encode()).hexdigest()[:12],
                        "brand": "policy",
                        "kind": "policy_urgent",
                        "mode": "draft",
                        "slack_target": None,
                        "severity": "act_now",
                        "subject": f"Urgent policy item: {item.title[:80]}",
                        "body": urgent_body,
                    }
                )

        # Product-change flags: high impact + mapped product surface + near
        # effective date (or explicitly urgent). These are the "this law
        # means the product has to change" alerts, addressed to a DRI.
        flag_horizon = datetime.utcnow() + timedelta(days=FLAG_EFFECTIVE_WINDOW_DAYS)
        for item in items:
            if item.impact_score != "high":
                continue
            impact = product_impact(item.topic_tags)
            if not impact:
                continue
            effective_soon = (
                item.effective_date is not None
                and item.effective_date.replace(tzinfo=None) <= flag_horizon
            )
            if not effective_soon and item.action_needed != "urgent":
                continue
            flag_body = _line(item)
            flag_body += (
                f"\n\n*Product surfaces:* {', '.join(impact['surfaces'])}"
                f"\n*DRI:* {', '.join(impact['dris'])}"
            )
            if item.impact_reasoning:
                flag_body += f"\n*Why:* {item.impact_reasoning}"
            alerts.append(
                {
                    "alert_id": hashlib.sha1(f"product-flag:{item.id}".encode()).hexdigest()[:12],
                    "brand": "policy",
                    "kind": "product_flag",
                    "mode": "draft",
                    "slack_target": None,
                    "severity": "act_now",
                    "subject": f"Product change flag: {item.title[:70]}",
                    "body": flag_body,
                }
            )

    return {
        "generated_at": datetime.utcnow().isoformat(),
        "as_of_date": today,
        "alert_count": len(alerts),
        "alerts": alerts,
    }


async def _run_slack_digest_task(frequency: str, days_back: int):
    """Background task: build and send a digest to Slack, budget-gated.

    Lookback (when days_back is 0): cover everything since the last digest
    post, so the twice-weekly cadence never doubles-up or drops items. Falls
    back to 7 days if we've never posted. The send goes through
    send_digest_within_budget, so the weekly post cap holds no matter how many
    crons fire.
    """
    global _pipeline_status
    _pipeline_status = {"running": True, "last_run": datetime.utcnow().isoformat(), "last_result": None}

    results = {"sent": False, "item_count": 0, "errors": []}

    try:
        from digest.slack import build_slack_digest, send_digest_within_budget
        from storage.models import SlackPost

        async with async_session() as session:
            if days_back > 0:
                lookback = timedelta(days=days_back)
            else:
                last = (
                    await session.execute(
                        select(SlackPost.posted_at)
                        .where(SlackPost.kind == "digest")
                        .order_by(SlackPost.posted_at.desc())
                        .limit(1)
                    )
                ).scalar()
                if last:
                    lookback = datetime.utcnow() - last.replace(tzinfo=None)
                else:
                    lookback = timedelta(days=7)

            blocks, item_ids = await build_slack_digest(session, subscription=None, lookback=lookback)
            results["item_count"] = len(item_ids)

            fallback_text = f"TT Policy Tracker {frequency} digest — {len(item_ids)} items"
            ok, reason = await send_digest_within_budget(
                session,
                settings.slack_webhook_url,
                blocks,
                fallback_text=fallback_text,
                item_count=len(item_ids),
            )
            results["sent"] = ok
            results["reason"] = reason
            if not ok and "budget" not in reason:
                results["errors"].append(reason)

    except Exception as e:
        results["errors"].append(f"slack digest error: {type(e).__name__}: {str(e)[:300]}")
        logger.error(f"Slack digest failed: {e}", exc_info=True)

    _pipeline_status = {
        "running": False,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": results,
    }


# ── Admin: Digest ──────────────────────────────────────────────────


@app.get("/admin/send-digest")
async def send_digest(
    frequency: str = Query(default="weekly"),
    token: str | None = Query(default=None),
):
    """Trigger a digest email for all active subscriptions of the given frequency.

    Usage: /admin/send-digest?frequency=weekly&token=YOUR_TOKEN

    If no subscriptions exist, creates a default one for the configured
    DIGEST_RECIPIENT.
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    if frequency not in ("daily", "weekly"):
        return JSONResponse(status_code=400, content={"error": "frequency must be 'daily' or 'weekly'"})

    asyncio.create_task(_run_digest_task(frequency))
    return {"status": "started", "message": f"Digest ({frequency}) task started. Check /admin/pipeline-status for results."}


async def _run_digest_task(frequency: str):
    """Background task: build and send digests for all matching subscriptions."""
    global _pipeline_status
    _pipeline_status = {"running": True, "last_run": datetime.utcnow().isoformat(), "last_result": None}

    results = {"sent": 0, "skipped": 0, "errors": []}

    try:
        from digest.builder import build_digest
        from digest.sender import send_via_postmark
        from storage.models import DigestSend

        async with async_session() as session:
            query = select(Subscription).where(
                Subscription.active.is_(True),
                Subscription.frequency == frequency,
            )
            result = await session.execute(query)
            subs = result.scalars().all()

            # Auto-create a default subscription if none exist
            if not subs:
                default_sub = Subscription(
                    user_id="admin",
                    email=settings.digest_recipient,
                    frequency=frequency,
                    active=True,
                )
                session.add(default_sub)
                await session.flush()
                subs = [default_sub]
                logger.info(f"Created default {frequency} subscription for {settings.digest_recipient}")

            for sub in subs:
                try:
                    html, item_ids = await build_digest(session, sub)

                    if not item_ids:
                        results["skipped"] += 1
                        logger.info(f"No new items for {sub.email}")
                        continue

                    subject = f"TT Policy Tracker — {frequency.title()} Digest ({len(item_ids)} items)"
                    message_id = await send_via_postmark(sub.email, subject, html)

                    digest_send = DigestSend(
                        subscription_id=sub.id,
                        item_ids=item_ids,
                        message_id=message_id,
                    )
                    session.add(digest_send)
                    sub.last_sent_at = datetime.utcnow()
                    results["sent"] += 1
                    logger.info(f"Digest sent to {sub.email} ({len(item_ids)} items)")

                except Exception as e:
                    err = f"digest for {sub.email}: {str(e)[:300]}"
                    logger.error(err)
                    results["errors"].append(err)

            await session.commit()

    except Exception as e:
        results["errors"].append(f"digest error: {str(e)[:300]}")

    _pipeline_status = {
        "running": False,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": results,
    }


# ── Law Snapshots ──────────────────────────────────────────────────


@app.get("/api/laws")
async def list_laws(
    jurisdiction_id: int | None = None,
    state: str | None = None,
    topic: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    """Browse current law snapshots by jurisdiction and/or topic."""
    query = select(LawSnapshot).order_by(LawSnapshot.jurisdiction_id, LawSnapshot.topic)

    if jurisdiction_id:
        query = query.where(LawSnapshot.jurisdiction_id == jurisdiction_id)
    if topic:
        query = query.where(LawSnapshot.topic == topic)
    if state:
        query = query.join(Jurisdiction).where(Jurisdiction.state_code == state.upper())

    result = await session.execute(query)
    snapshots = result.scalars().all()

    return {
        "snapshots": [
            {
                "id": s.id,
                "jurisdiction_id": s.jurisdiction_id,
                "topic": s.topic,
                "headline": s.headline,
                "summary": s.summary,
                "key_facts": s.key_facts,
                "statutory_references": s.statutory_references,
                "source_item_ids": s.source_item_ids,
                "confidence": s.confidence,
                "caveats": s.caveats,
                "updated_at": s.updated_at.isoformat() if s.updated_at else None,
            }
            for s in snapshots
        ]
    }


@app.get("/api/laws/matrix")
async def laws_matrix(session: AsyncSession = Depends(get_session)):
    """Return a matrix of (jurisdiction × topic) with coverage indicators.

    Used by the dashboard to render a heatmap of which
    jurisdiction+topic pairs have synthesized laws, and how confident.
    """
    from enrichment.law_synthesizer import TOPICS, TOPIC_LABELS

    # Get all jurisdictions that have any policy items
    jur_q = (
        select(Jurisdiction)
        .join(PolicyItem, PolicyItem.jurisdiction_id == Jurisdiction.id)
        .distinct()
        .order_by(Jurisdiction.level, Jurisdiction.name)
    )
    jur_result = await session.execute(jur_q)
    jurisdictions = list(jur_result.scalars().all())

    # Get all snapshots
    snapshot_result = await session.execute(select(LawSnapshot))
    snapshots = list(snapshot_result.scalars().all())
    by_key = {(s.jurisdiction_id, s.topic): s for s in snapshots}

    matrix = []
    for jur in jurisdictions:
        row = {
            "jurisdiction_id": jur.id,
            "jurisdiction_name": jur.name,
            "jurisdiction_level": jur.level,
            "state_code": jur.state_code,
            "topics": {},
        }
        for topic in TOPICS:
            snap = by_key.get((jur.id, topic))
            if snap:
                row["topics"][topic] = {
                    "confidence": snap.confidence,
                    "headline": snap.headline,
                    "snapshot_id": snap.id,
                }
            else:
                row["topics"][topic] = None
        matrix.append(row)

    return {
        "topics": TOPICS,
        "topic_labels": TOPIC_LABELS,
        "jurisdictions": matrix,
    }


@app.get("/api/states")
async def list_states(session: AsyncSession = Depends(get_session)):
    """States that have policy items — index for the per-state guides."""
    item_q = (
        select(Jurisdiction.state_code, func.count(PolicyItem.id))
        .join(PolicyItem, PolicyItem.jurisdiction_id == Jurisdiction.id)
        .where(Jurisdiction.state_code.isnot(None))
        .group_by(Jurisdiction.state_code)
    )
    item_counts = {r[0]: r[1] for r in (await session.execute(item_q)).all()}

    law_q = (
        select(Jurisdiction.state_code, func.count(LawSnapshot.id))
        .join(LawSnapshot, LawSnapshot.jurisdiction_id == Jurisdiction.id)
        .where(Jurisdiction.state_code.isnot(None))
        .group_by(Jurisdiction.state_code)
    )
    law_counts = {r[0]: r[1] for r in (await session.execute(law_q)).all()}

    states = [
        {
            "state_code": code,
            "name": STATE_NAMES.get(code, code),
            "item_count": count,
            "law_topic_count": law_counts.get(code, 0),
        }
        for code, count in item_counts.items()
    ]
    states.sort(key=lambda s: s["item_count"], reverse=True)
    return {"states": states}


@app.get("/api/states/{state}")
async def state_guide(state: str, session: AsyncSession = Depends(get_session)):
    """Per-state renter-protection guide: AI law summaries + top policy items.

    The quick resource: what to know about a state's landlord-tenant laws,
    each item linking out to its official source.
    """
    from enrichment.law_synthesizer import TOPIC_LABELS

    code = state.upper()

    snap_q = (
        select(LawSnapshot)
        .join(Jurisdiction, LawSnapshot.jurisdiction_id == Jurisdiction.id)
        .where(Jurisdiction.state_code == code)
        .order_by(LawSnapshot.topic)
    )
    snapshots = list((await session.execute(snap_q)).scalars().all())

    # Top items: high-impact first, then most recent.
    impact_rank = case(
        (PolicyItem.impact_score == "high", 3),
        (PolicyItem.impact_score == "med", 2),
        (PolicyItem.impact_score == "low", 1),
        else_=0,
    )
    item_q = (
        select(PolicyItem)
        .join(Jurisdiction, PolicyItem.jurisdiction_id == Jurisdiction.id)
        .where(Jurisdiction.state_code == code)
        .order_by(impact_rank.desc(), PolicyItem.discovered_at.desc())
        .limit(25)
    )
    items = list((await session.execute(item_q)).scalars().all())

    # Rent caps tied to CPI (CA AB 1482, OR SB 608/611) for this state, if any.
    _, all_caps = await _latest_cpi(session)
    rent_caps = [c for c in all_caps if c.get("state_code") == code]

    return {
        "state_code": code,
        "name": STATE_NAMES.get(code, code),
        "topic_labels": TOPIC_LABELS,
        "rent_caps": rent_caps,
        "law_snapshots": [
            {
                "id": s.id,
                "topic": s.topic,
                "headline": s.headline,
                "summary": s.summary,
                "key_facts": s.key_facts,
                "statutory_references": s.statutory_references,
                "confidence": s.confidence,
                "caveats": s.caveats,
                "updated_at": s.updated_at.isoformat() if s.updated_at else None,
            }
            for s in snapshots
        ],
        "top_items": [
            {
                "id": it.id,
                "title": it.title,
                "summary": it.summary,
                "impact_score": it.impact_score,
                "action_needed": it.action_needed,
                "topics": it.topic_tags,
                "source_url": it.source_url,
                "effective_date": it.effective_date.isoformat() if it.effective_date else None,
                "discovered_at": it.discovered_at.isoformat() if it.discovered_at else None,
            }
            for it in items
        ],
    }


# ── Admin: Refresh Law Snapshots ──────────────────────────────────


@app.get("/admin/refresh-laws")
async def refresh_laws(
    min_items: int = Query(default=1, ge=1),
    max_pairs: int = Query(default=50, le=500),
    token: str | None = Query(default=None),
):
    """Refresh law snapshots by synthesizing them from current PolicyItems.

    Usage: /admin/refresh-laws?min_items=1&max_pairs=50&token=YOUR_TOKEN

    - min_items: only synthesize for (jurisdiction, topic) pairs with at least N items
    - max_pairs: cap on how many snapshots to refresh in this run (each costs ~$0.01)
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    asyncio.create_task(_run_refresh_laws_task(min_items, max_pairs))
    return {
        "status": "started",
        "message": f"Law snapshot refresh started (min_items={min_items}, max_pairs={max_pairs}).",
    }


async def _run_refresh_laws_task(min_items: int, max_pairs: int):
    """Background task: regenerate law snapshots from current PolicyItems."""
    global _pipeline_status
    _pipeline_status = {"running": True, "last_run": datetime.utcnow().isoformat(), "last_result": None}

    results = {"synthesized": 0, "skipped": 0, "api_errors": 0, "parse_errors": 0, "errors": []}

    try:
        from enrichment.law_synthesizer import (
            find_jurisdiction_topic_pairs_with_items,
            select_pairs_for_refresh,
            synthesize_law_snapshot,
        )

        async with async_session() as session:
            pairs = await find_jurisdiction_topic_pairs_with_items(session, min_items=min_items)

        logger.info(f"Found {len(pairs)} (jurisdiction, topic) pairs to synthesize")

        # Process each in its own session so one failure doesn't block others
        # Same choice as the weekly run: new items first, failed pairs last.
        async with async_session() as session:
            pairs = await select_pairs_for_refresh(session, pairs, max_pairs)

        for jur_id, topic, items in pairs:
            try:
                async with async_session() as session:
                    snapshot = await synthesize_law_snapshot(session, jur_id, topic, items)
                    if snapshot:
                        results["synthesized"] += 1
                    else:
                        results["skipped"] += 1
                    await session.commit()
            except EnrichmentAPIError as e:
                # The old snapshot is left as is; its updated_at stays old.
                results["api_errors"] += 1
                results["errors"].append(f"synthesize jur={jur_id} topic={topic}: {e}")
                if e.definitive:
                    break
            except EnrichmentParseError as e:
                results["parse_errors"] += 1
                results["errors"].append(f"synthesize jur={jur_id} topic={topic}: {e}")
            except Exception as e:
                err = f"synthesize jur={jur_id} topic={topic}: {type(e).__name__}: {str(e)[:200]}"
                logger.error(err)
                results["errors"].append(err)

    except Exception as e:
        results["errors"].append(f"refresh-laws error: {type(e).__name__}: {str(e)[:300]}")
        logger.error(f"Law refresh failed: {e}", exc_info=True)

    _pipeline_status = {
        "running": False,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": results,
    }


# ── Weekly Full Pipeline (Friday EOD Cron) ────────────────────────


@app.get("/admin/cron-weekly-full")
async def cron_weekly_full(token: str | None = Query(default=None)):
    """One-shot weekly pipeline: ingest + enrich + refresh laws + Slack digest.

    Designed to be hit once a week (Friday evening UTC recommended):
      cron: 0 23 * * 5  (23:00 UTC = 5pm MT)

    Full sequence:
      1. Ingest last 7 days from all adapters
      2. Enrich up to 500 new raw documents
      3. Refresh law snapshots for any jurisdiction+topic pairs with activity
      4. Send Slack digest of new items (if SLACK_WEBHOOK_URL set)
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    asyncio.create_task(_run_weekly_full_task())
    return {
        "status": "started",
        "message": "Weekly full pipeline started: ingest → enrich → refresh laws → Slack.",
    }


async def _run_weekly_full_task():
    """Background task: complete end-to-end weekly run."""
    global _pipeline_status
    _pipeline_status = {"running": True, "last_run": datetime.utcnow().isoformat(), "last_result": None}

    run_token = await _begin_run("weekly_full")
    from enrichment.pipeline import new_run_counters

    results = {
        "ingested": 0,
        "enriched": 0,
        **new_run_counters(),
        "laws_synthesized": 0,
        "synth_api_errors": 0,
        "synth_parse_errors": 0,
        "slack_sent": False,
        "slack_item_count": 0,
        "errors": [],
    }

    try:
        # Step 1 + 2: ingest + enrich (reuse existing pipeline)
        from adapters.congress import CongressAdapter
        from adapters.courtlistener import CourtListenerAdapter
        from adapters.federal_register import FederalRegisterAdapter
        from adapters.legistar import LegistarAdapter
        from adapters.openstates import ALL_STATES, OpenStatesAdapter
        from enrichment.pipeline import ingest_raw_doc

        since = datetime.utcnow() - timedelta(days=7)
        os_states = ALL_STATES if settings.openstates_scope == "all" else None
        adapters = [
            # rotate=True so this stays under the OpenStates 250/day cap; the
            # daily cron already cycles all states over its 5-day rotation.
            OpenStatesAdapter(states=os_states, rotate=True),
            CongressAdapter(),
            FederalRegisterAdapter(),
            LegistarAdapter(),
        ]
        if settings.courtlistener_api_token:
            adapters.append(CourtListenerAdapter())

        for adapter in adapters:
            try:
                docs = await adapter.fetch_new_items(since)
                async with async_session() as session:
                    for doc in docs:
                        raw = await ingest_raw_doc(session, doc)
                        if raw:
                            results["ingested"] += 1
                    await session.commit()
            except Exception as e:
                results["errors"].append(f"{adapter.source_name}: {str(e)[:300]}")

        # Enrich the new docs (per-item commit)
        async with async_session() as session:
            query = (
                select(RawDocument.id)
                .where(RawDocument.classified_at.is_(None))
                .order_by(RawDocument.fetched_at.desc())
                .limit(500)
            )
            result = await session.execute(query)
            raw_ids = list(result.scalars().all())

        await _enrich_queue(raw_ids, results)

        # Step 3: refresh law snapshots for pairs with new activity
        try:
            from enrichment.law_synthesizer import (
                find_jurisdiction_topic_pairs_with_items,
                select_pairs_for_refresh,
                synthesize_law_snapshot,
            )

            async with async_session() as session:
                pairs = await find_jurisdiction_topic_pairs_with_items(session, min_items=1)
                # Pairs with new items first, oldest snapshot first, capped at 50.
                pairs = await select_pairs_for_refresh(session, pairs, 50)

            for jur_id, topic, items in pairs:
                try:
                    async with async_session() as session:
                        snap = await synthesize_law_snapshot(session, jur_id, topic, items)
                        if snap:
                            results["laws_synthesized"] += 1
                        await session.commit()
                except EnrichmentAPIError as e:
                    # The old snapshot is left as is; its updated_at stays old.
                    results["synth_api_errors"] += 1
                    results["errors"].append(f"synth {jur_id}/{topic}: {e}")
                    if e.definitive:
                        break
                except EnrichmentParseError as e:
                    results["synth_parse_errors"] += 1
                    results["errors"].append(f"synth {jur_id}/{topic}: {e}")
                except Exception as e:
                    results["errors"].append(f"synth {jur_id}/{topic}: {str(e)[:150]}")
        except Exception as e:
            results["errors"].append(f"law synth stage: {str(e)[:300]}")

        # Step 4: Slack digest — budget-gated, so this Friday run and the
        # twice-weekly digest cron share the weekly post cap (no double-posting).
        if settings.slack_webhook_url:
            try:
                from digest.slack import build_slack_digest, send_digest_within_budget

                async with async_session() as session:
                    blocks, item_ids = await build_slack_digest(
                        session, subscription=None, lookback=timedelta(days=7)
                    )
                    results["slack_item_count"] = len(item_ids)
                    ok, reason = await send_digest_within_budget(
                        session,
                        settings.slack_webhook_url,
                        blocks,
                        fallback_text=f"TT Policy Tracker weekly digest ({len(item_ids)} items)",
                        item_count=len(item_ids),
                    )
                    results["slack_sent"] = ok
                    results["slack_reason"] = reason
            except Exception as e:
                results["errors"].append(f"slack stage: {str(e)[:300]}")

    except Exception as e:
        results["errors"].append(f"weekly pipeline error: {str(e)[:300]}")
        logger.error(f"Weekly pipeline failed: {e}", exc_info=True)

    _pipeline_status = {
        "running": False,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": results,
    }
    await _end_run("weekly_full", run_token, results)


# ── Content Drafts ─────────────────────────────────────────────────

from storage.models import ContentDraft


@app.get("/api/drafts")
async def list_drafts(
    status: str | None = None,
    content_type: str | None = None,
    limit: int = Query(default=50, le=200),
    session: AsyncSession = Depends(get_session),
):
    """List content drafts with optional status/type filters."""
    query = select(ContentDraft).order_by(ContentDraft.generated_at.desc())
    if status:
        query = query.where(ContentDraft.status == status)
    if content_type:
        query = query.where(ContentDraft.content_type == content_type)

    result = await session.execute(query.limit(limit))
    drafts = result.scalars().all()

    return {
        "drafts": [
            {
                "id": d.id,
                "policy_item_id": d.policy_item_id,
                "content_type": d.content_type,
                "title": d.title,
                "body": d.body,
                "seo_description": d.seo_description,
                "suggested_tags": d.suggested_tags,
                "status": d.status,
                "generated_at": d.generated_at.isoformat() if d.generated_at else None,
            }
            for d in drafts
        ]
    }


@app.post("/api/drafts/{draft_id}/status")
async def update_draft_status(
    draft_id: int,
    new_status: str = Query(...),
    session: AsyncSession = Depends(get_session),
):
    """Update a draft's status (approve, reject, publish)."""
    valid = {"draft", "approved", "rejected", "published"}
    if new_status not in valid:
        return JSONResponse(status_code=400, content={"error": f"status must be one of {valid}"})

    draft = await session.get(ContentDraft, draft_id)
    if not draft:
        return JSONResponse(status_code=404, content={"error": "draft not found"})

    draft.status = new_status
    await session.commit()
    return {"id": draft_id, "status": new_status}


@app.get("/admin/generate-drafts")
async def generate_drafts(
    min_impact: str = Query(default="high"),
    max_drafts: int = Query(default=5, le=20),
    token: str | None = Query(default=None),
):
    """Generate blog post drafts from high-impact PolicyItems.

    Usage: /admin/generate-drafts?min_impact=high&max_drafts=5
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    asyncio.create_task(_run_draft_generation(min_impact, max_drafts))
    return {
        "status": "started",
        "message": f"Draft generation started (min_impact={min_impact}, max_drafts={max_drafts}).",
    }


async def _run_draft_generation(min_impact: str, max_drafts: int):
    global _pipeline_status
    _pipeline_status = {"running": True, "last_run": datetime.utcnow().isoformat(), "last_result": None}

    results = {"generated": 0, "api_errors": 0, "parse_errors": 0, "errors": []}

    try:
        from enrichment.content_drafter import generate_drafts_for_high_impact

        async with async_session() as session:
            drafts = await generate_drafts_for_high_impact(
                session, min_impact=min_impact, max_drafts=max_drafts, counters=results
            )
            results["generated"] = len(drafts)
            await session.commit()
    except Exception as e:
        results["errors"].append(f"draft gen error: {type(e).__name__}: {str(e)[:300]}")

    _pipeline_status = {
        "running": False,
        "last_run": datetime.utcnow().isoformat(),
        "last_result": results,
    }


@app.get("/admin/wp-mcp-probe")
async def admin_wp_mcp_probe(
    token: str | None = Query(default=None),
    schemas: bool = Query(default=True),
):
    """READ-ONLY look at the TurboTenant WordPress MCP (WP_MCP_URL / WP_MCP_TOKEN).

    Runs the MCP handshake and lists tools, resources and prompts with their
    descriptions, input schemas and annotations. It NEVER calls a tool
    (no tools/call), so it cannot create, edit or publish anything.

    Usage: /admin/wp-mcp-probe?token=YOUR_TOKEN
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})

    import json as _json

    import httpx

    import re as _re

    url = (settings.wp_mcp_url or "").strip()
    raw = settings.wp_mcp_token or ""
    # Shape of the token, never its value: helps spot paste mistakes.
    shape = {
        "length": len(raw),
        "has_outer_whitespace": raw != raw.strip(),
        "has_quotes": raw.strip()[:1] in "\"'" or raw.strip()[-1:] in "\"'",
        "starts_with_bearer": raw.strip().lower().startswith("bearer"),
        "has_inner_space_or_newline": bool(_re.search(r"\s", raw.strip())),
        "charset": "".join(sorted({("a" if c.isalpha() else "9" if c.isdigit() else c) for c in raw.strip()}))[:20],
    }
    secret = raw.strip().strip("\"'").strip()
    if secret.lower().startswith("bearer "):
        secret = secret[7:].strip()
    shape["normalized_length"] = len(secret)
    out: dict = {"url": url, "token_set": bool(secret), "token_shape": shape}
    if not url or not secret:
        out["error"] = "WP_MCP_URL and/or WP_MCP_TOKEN not set on this service"
        return out

    headers = {
        "Authorization": f"Bearer {secret}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        # turbotenant.com's nginx blocks the default "python-httpx" agent.
        "User-Agent": "jeanne-machine/1.0 (+https://jeanne-machine.vercel.app)",
    }

    def _scrub(text: str) -> str:
        return text.replace(secret, "[REDACTED]") if secret else text

    def _parse(r: httpx.Response):
        body = r.text
        if "text/event-stream" in r.headers.get("content-type", ""):
            msgs = []
            for line in body.splitlines():
                if line.startswith("data:"):
                    try:
                        msgs.append(_json.loads(line[5:].strip()))
                    except ValueError:
                        pass
            return msgs[-1] if msgs else {"raw": _scrub(body[:500])}
        try:
            return r.json()
        except ValueError:
            return {"raw": _scrub(body[:500])}

    # Only these read-only methods are ever sent. tools/call is deliberately absent.
    allowed = {"initialize", "notifications/initialized", "tools/list", "resources/list",
               "resources/templates/list", "prompts/list"}
    req_id = 0

    async with httpx.AsyncClient(timeout=60.0, follow_redirects=False) as client:

        async def rpc(method: str, params: dict | None = None, notify: bool = False):
            nonlocal req_id
            assert method in allowed, method
            msg: dict = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                msg["params"] = params
            if not notify:
                req_id += 1
                msg["id"] = req_id
            r = await client.post(url, headers=headers, json=msg)
            return r, (None if notify else _parse(r))

        r, init = await rpc("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "jeanne-machine-probe", "version": "1"},
        })
        out["initialize_status"] = r.status_code
        sid = r.headers.get("mcp-session-id")
        if sid:
            headers["Mcp-Session-Id"] = sid
        if r.status_code >= 400 or not isinstance(init, dict) or "result" not in init:
            out["initialize_error"] = init
            return out
        res = init["result"]
        out["server_info"] = res.get("serverInfo")
        out["protocol_version"] = res.get("protocolVersion")
        out["capabilities"] = res.get("capabilities")
        out["instructions"] = res.get("instructions")
        await rpc("notifications/initialized", notify=True)

        tools: list = []
        cursor = None
        for _ in range(10):
            r, resp = await rpc("tools/list", {"cursor": cursor} if cursor else {})
            if not isinstance(resp, dict) or "result" not in resp:
                out["tools_list_error"] = {"status": r.status_code, "body": resp}
                break
            tools.extend(resp["result"].get("tools", []))
            cursor = resp["result"].get("nextCursor")
            if not cursor:
                break
        out["tool_count"] = len(tools)
        out["tool_names"] = [t.get("name") for t in tools]
        out["tools"] = [
            {
                "name": t.get("name"),
                "title": t.get("title"),
                "description": t.get("description"),
                "annotations": t.get("annotations"),
                **({"inputSchema": t.get("inputSchema")} if schemas else {}),
            }
            for t in tools
        ]

        for method, key in (("resources/list", "resources"),
                            ("resources/templates/list", "resourceTemplates"),
                            ("prompts/list", "prompts")):
            try:
                r, resp = await rpc(method, {})
                out[key] = resp.get("result", {}).get(key) if isinstance(resp, dict) and "result" in resp else {"status": r.status_code, "body": resp}
            except Exception as e:  # noqa: BLE001
                out[key] = f"{type(e).__name__}: {str(e)[:200]}"

    return _json.loads(_scrub(_json.dumps(out, default=str)))


# ---------------------------------------------------------------------------
# Page fix -> WordPress DRAFT COPY (never published; guard in wordpress/wp_mcp.py)
# ---------------------------------------------------------------------------
_page_fix_last: dict = {"running": False, "report": None}


@app.get("/admin/page-fix-draft")
async def admin_page_fix_draft(
    url: str = Query(..., description="Page URL or path on turbotenant.com"),
    issue: str = Query(..., description="What the new law made wrong or missing"),
    bill: str = Query(..., description="e.g. 'OR SB 1523 (2026)'"),
    source_url: str = Query(..., description="Official bill/law link"),
    section: str = Query(default=""),
    create_copy: bool = Query(default=False, description="false = proposal only, writes nothing"),
    token: str | None = Query(default=None),
):
    """Propose replacement text for one flagged page section, and (create_copy=true)
    put it on a DRAFT COPY of the page in WordPress. The live page is never
    changed and nothing is ever published. Runs in the background (Opus can take
    minutes); read the result at /admin/page-fix-draft/result.
    """
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})
    if _page_fix_last["running"]:
        return {"status": "busy", "message": "A page fix draft is already running."}

    async def _run():
        from wordpress.page_fix_drafter import draft_page_fix, review_alert

        _page_fix_last["running"] = True
        try:
            report = await draft_page_fix(url, issue, bill, source_url, section, create_copy)
            if report.get("applied"):
                report["review_alert"] = review_alert(report)
        except Exception as e:  # noqa: BLE001
            report = {"result": f"crashed: {type(e).__name__}: {str(e)[:300]}"}
        _page_fix_last.update(running=False, report=report)

    asyncio.create_task(_run())
    return {"status": "started", "create_copy": create_copy,
            "message": "Read the result at /admin/page-fix-draft/result in a few minutes."}


@app.get("/admin/page-fix-draft/result")
async def admin_page_fix_draft_result(token: str | None = Query(default=None)):
    """Last page-fix draft run: proposal, validation, draft copy links, alert text."""
    if not _check_admin_token(token):
        return JSONResponse(status_code=403, content={"error": "Invalid admin token"})
    return _page_fix_last


# Page fix drafts for the weekly site law check routine (X-Jeanne-Key).
# The key is checked strictly here even while JEANNE_API_KEY_MODE=warn,
# because this path writes (draft copies only) to turbotenant.com.
_page_fix_jobs: dict[str, dict] = {}
_PAGE_FIX_MAX = 5


def _page_fix_summary(report: dict) -> dict:
    copy = report.get("copy") or {}
    see = copy.get("see_it") or {}
    open_ = see.get("open") if isinstance(see.get("open"), dict) else {}
    proposal = report.get("proposal") or {}
    return {
        "url": report.get("url"),
        "bill": report.get("bill"),
        "result": report.get("result"),
        "draft_created": bool(report.get("applied")),
        "preview_url": open_.get("url"),
        "edit_url": copy.get("edit_link"),
        "copy_status": copy.get("status"),
        "changes": [{"section": a["section"], "before": a["before"], "after": a["after"]}
                    for a in report.get("applied", [])]
                   or [{"section": e.get("section"), "before": e.get("find"), "after": e.get("replace")}
                       for e in proposal.get("edits", [])],
        "needs_human_check": proposal.get("needs_human_check", []),
        "validation_problems": report.get("validation_problems", []),
        "tool_error": report.get("tool_error"),
    }


@app.post("/api/page-fix-drafts")
async def api_page_fix_drafts(request: Request):
    """Start draft copies for up to 5 page fixes. Body:
    {"fixes": [{"url", "issue", "bill", "source_url", "section"?}], "create_copy": true}
    Returns a job_id; poll GET /api/page-fix-drafts/{job_id}. Never publishes."""
    from api.routes_items_drafts import API_KEY_HEADER, _configured_key, _key_matches

    expected = _configured_key()
    if not expected or not _key_matches(request.headers.get(API_KEY_HEADER), expected):
        return JSONResponse(status_code=401, content={"error": "missing or invalid API key"})
    body = await request.json()
    fixes = body.get("fixes") or []
    create_copy = bool(body.get("create_copy", True))
    if not fixes or len(fixes) > _PAGE_FIX_MAX:
        return JSONResponse(status_code=400, content={"error": f"send 1-{_PAGE_FIX_MAX} fixes"})
    for f in fixes:
        missing = [k for k in ("url", "issue", "bill", "source_url") if not f.get(k)]
        if missing:
            return JSONResponse(status_code=400, content={"error": f"fix missing {missing}"})
    if any(j["running"] for j in _page_fix_jobs.values()):
        return JSONResponse(status_code=409, content={"error": "a page fix job is already running"})

    import uuid

    job_id = uuid.uuid4().hex[:12]
    job = {"running": True, "started": datetime.utcnow().isoformat(), "create_copy": create_copy,
           "total": len(fixes), "done": 0, "results": []}
    _page_fix_jobs[job_id] = job

    async def _run():
        from wordpress.page_fix_drafter import draft_page_fix

        for f in fixes:
            try:
                rep = await draft_page_fix(f["url"], f["issue"], f["bill"], f["source_url"],
                                           f.get("section", ""), create_copy)
            except Exception as e:  # noqa: BLE001
                rep = {"url": f["url"], "bill": f["bill"],
                       "result": f"crashed: {type(e).__name__}: {str(e)[:300]}"}
            job["results"].append(_page_fix_summary(rep))
            job["done"] += 1
        job["running"] = False
        job["finished"] = datetime.utcnow().isoformat()

    asyncio.create_task(_run())
    return {"job_id": job_id, "status": "started", "total": len(fixes)}


@app.get("/api/page-fix-drafts/{job_id}")
async def api_page_fix_drafts_status(job_id: str):
    job = _page_fix_jobs.get(job_id)
    if not job:
        return JSONResponse(status_code=404, content={"error": "unknown job (the server may have restarted)"})
    return job
