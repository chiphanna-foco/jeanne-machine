"""Run records in the database, so a run survives an API restart.

Each background job kind ("daily", "search", "weekly_full") has one
pipeline_run row holding its latest run. The API process that runs it writes
a heartbeat every HEARTBEAT_SECONDS. When a redeploy kills that process, the
heartbeat stops; the next process sees a running row whose heartbeat is older
than STALE_SECONDS, claims it with an atomic UPDATE, and resumes or closes it.

Every call here catches its own errors and logs them: a database hiccup must
never take a pipeline run down with it. The in-memory record in api.main
stays the fallback.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from storage.models import PipelineRun

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 30
# A running row whose heartbeat is older than this belongs to a dead process.
# Railway keeps the old container up until the new one is healthy, so a fresh
# heartbeat during that overlap means "still running elsewhere, leave it".
STALE_SECONDS = 180


def utcnow() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime | None) -> datetime | None:
    # SQLite (tests) hands back naive datetimes; Postgres gives aware ones.
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _iso(dt: datetime | None) -> str | None:
    dt = _aware(dt)
    return dt.isoformat() if dt else None


def row_to_record(row: PipelineRun) -> dict:
    """The shape /admin/pipeline-status has always shown under last_by_kind."""
    return {
        "run_token": row.run_token,
        "running": row.running,
        "started_at": _iso(row.started_at),
        "heartbeat_at": _iso(row.heartbeat_at),
        "finished_at": _iso(row.finished_at),
        "resumes": row.resumes or 0,
        "owner": row.owner,
        "result": row.result,
    }


class RunStore:
    def __init__(self, session_factory):
        self.session_factory = session_factory

    async def save(
        self,
        kind: str,
        run_token: str,
        owner: str,
        *,
        running: bool,
        params: dict | None = None,
        progress: dict | None = None,
        result: dict | None = None,
        new_run: bool = False,
    ) -> bool:
        """Write this process's view of a run. Returns False when not written.

        A process only writes a row it owns. If another process has taken the
        run over (same run_token, other owner) or a newer run replaced it, the
        write is skipped, so a late task can't overwrite the newer state.
        new_run=True claims the row for a new run regardless.
        """
        now = utcnow()
        try:
            async with self.session_factory() as session:
                row = await session.get(PipelineRun, kind)
                if row is None:
                    row = PipelineRun(kind=kind, run_token=run_token, started_at=now, resumes=0)
                    session.add(row)
                elif new_run:
                    row.run_token = run_token
                    row.started_at = now
                    row.finished_at = None
                    row.resumes = 0
                    row.result = None
                    row.progress = None
                    row.params = None
                elif row.run_token != run_token or (row.owner and row.owner != owner):
                    logger.warning(
                        f"pipeline_run {kind}: row belongs to run {row.run_token} "
                        f"(owner {row.owner}); not writing {run_token}"
                    )
                    return False
                row.owner = owner
                row.running = running
                row.heartbeat_at = now
                if params is not None:
                    row.params = params
                if progress is not None:
                    row.progress = progress
                if not running:
                    row.finished_at = now
                    row.result = result
                await session.commit()
                return True
        except Exception as e:
            logger.warning(f"pipeline_run {kind}: could not save run {run_token}: {type(e).__name__}: {e}")
            return False

    async def load_all(self) -> dict[str, dict] | None:
        """{kind: record} for every kind, or None when the DB can't be read."""
        try:
            async with self.session_factory() as session:
                rows = (await session.execute(select(PipelineRun))).scalars().all()
                return {r.kind: row_to_record(r) for r in rows}
        except Exception as e:
            logger.warning(f"pipeline_run: could not load records: {type(e).__name__}: {e}")
            return None

    async def find_stale(self, owner: str) -> list[PipelineRun]:
        """Running rows another process owns whose heartbeat went stale."""
        cutoff = utcnow() - timedelta(seconds=STALE_SECONDS)
        try:
            async with self.session_factory() as session:
                rows = (
                    await session.execute(select(PipelineRun).where(PipelineRun.running.is_(True)))
                ).scalars().all()
                return [
                    r for r in rows
                    if r.owner != owner and (_aware(r.heartbeat_at) or cutoff) <= cutoff
                ]
        except Exception as e:
            logger.warning(f"pipeline_run: could not look for stale runs: {type(e).__name__}: {e}")
            return []

    async def claim(self, row: PipelineRun, owner: str) -> bool:
        """Take over a stale run. Atomic: of two processes, only one wins.

        The UPDATE matches the exact owner and heartbeat we read, so if the
        old process heartbeat again (it was alive after all) or another
        process claimed first, nothing matches and we back off.
        """
        try:
            async with self.session_factory() as session:
                res = await session.execute(
                    update(PipelineRun)
                    .where(
                        PipelineRun.kind == row.kind,
                        PipelineRun.run_token == row.run_token,
                        PipelineRun.running.is_(True),
                        PipelineRun.heartbeat_at == row.heartbeat_at,
                        (PipelineRun.owner == row.owner)
                        if row.owner is not None
                        else PipelineRun.owner.is_(None),
                    )
                    .values(owner=owner, heartbeat_at=utcnow(), resumes=(row.resumes or 0) + 1)
                )
                await session.commit()
                return res.rowcount == 1
        except Exception as e:
            logger.warning(f"pipeline_run {row.kind}: could not claim run {row.run_token}: {type(e).__name__}: {e}")
            return False
