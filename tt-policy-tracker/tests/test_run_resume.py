"""Run records in pipeline_run, and resuming a daily run after a redeploy."""

import asyncio
import importlib.util
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from api import main
from api.run_store import STALE_SECONDS, utcnow
from config import settings
from storage.models import PipelineRun


async def _age_heartbeat(store, kind, seconds):
    async with store.session_factory() as s:
        row = await s.get(PipelineRun, kind)
        row.heartbeat_at = utcnow() - timedelta(seconds=seconds)
        await s.commit()


async def _row(store, kind):
    async with store.session_factory() as s:
        return await s.get(PipelineRun, kind)


# ── RunStore ──────────────────────────────────────────────────────


async def test_store_writes_only_rows_it_owns(run_store):
    assert await run_store.save("daily", "T1", "A", running=True, params={"task": "pipeline"}, new_run=True)
    # Another process (B) took the run over: A's late writes are refused.
    assert not await run_store.save("daily", "T1", "B", running=True)  # B didn't claim, A owns it
    assert await run_store.save("daily", "T1", "A", running=False, result={"processed": 3})
    rec = (await run_store.load_all())["daily"]
    assert rec["running"] is False and rec["result"] == {"processed": 3} and rec["owner"] == "A"

    # A newer run claims the row; the old run's finish can't overwrite it.
    assert await run_store.save("daily", "T2", "B", running=True, new_run=True)
    assert not await run_store.save("daily", "T1", "A", running=False, result={"processed": 9})
    rec = (await run_store.load_all())["daily"]
    assert rec["run_token"] == "T2" and rec["running"] is True and rec["result"] is None


async def test_only_stale_runs_of_other_processes_are_claimed_once(run_store):
    await run_store.save("daily", "T1", "old", running=True, new_run=True)
    assert await run_store.find_stale("new") == []  # fresh heartbeat: old process still alive
    await _age_heartbeat(run_store, "daily", STALE_SECONDS + 5)
    assert await run_store.find_stale("old") == []  # never your own
    [row] = await run_store.find_stale("new")
    [same_row] = await run_store.find_stale("other")
    assert await run_store.claim(row, "new")
    assert not await run_store.claim(same_row, "other")  # lost the race
    stored = await _row(run_store, "daily")
    assert stored.owner == "new" and stored.resumes == 1


async def test_store_failure_is_logged_not_raised():
    def broken():
        raise RuntimeError("db down")

    from api.run_store import RunStore

    store = RunStore(broken)
    assert await store.save("daily", "T", "A", running=True) is False
    assert await store.load_all() is None
    assert await store.find_stale("A") == []


# ── cron-daily, heartbeats, status ────────────────────────────────


async def test_cron_daily_writes_the_run_to_the_database(run_store, monkeypatch):
    monkeypatch.setattr(settings, "admin_token", "t")

    async def fake_task(**kwargs):
        pass

    monkeypatch.setattr(main, "_run_pipeline_task", fake_task)
    body = await main.cron_daily(token="t")
    row = await _row(run_store, "daily")
    assert row.run_token == body["run_token"] and row.running is True
    assert row.owner == main.INSTANCE_ID
    assert row.params == {"task": "pipeline", "days_back": 3, "batch_size": 300, "states_filter": None}


async def test_heartbeat_saves_progress(run_store):
    token = await main._begin_run("daily", params={"task": "pipeline"})
    main._run_progress["daily"] = {
        "run_token": token, "phase": "enrich", "adapters_done": ["wa_leg"],
        "adapters_started": ["wa_leg"], "new_item_ids": [4], "results": {"processed": 7, "errors": []},
    }
    await main._heartbeat_runs()
    row = await _row(run_store, "daily")
    assert row.progress["phase"] == "enrich" and row.progress["results"]["processed"] == 7
    assert "run_token" not in row.progress


async def test_status_shows_runs_from_a_previous_process(run_store, monkeypatch):
    monkeypatch.setattr(settings, "admin_token", "t")
    await run_store.save("weekly_full", "W1", "old-process", running=False, result={"x": 1}, new_run=True)
    token = await main._begin_run("daily")
    body = await main.pipeline_status(token="t")
    assert body["run_store_ok"] is True
    assert body["last_by_kind"]["weekly_full"]["result"] == {"x": 1}
    assert body["last_by_kind"]["daily"]["run_token"] == token
    assert body["last_by_kind"]["daily"]["running"] is True


# ── Taking over a run a restart killed ────────────────────────────


@pytest.fixture
def captured_tasks(monkeypatch):
    calls = []

    async def fake_task(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(main, "_run_pipeline_task", fake_task)
    return calls


async def test_dead_daily_run_is_resumed_with_its_progress(run_store, captured_tasks):
    params = {"task": "pipeline", "days_back": 3, "batch_size": 300, "states_filter": None}
    await run_store.save("daily", "T1", "old", running=True, params=params, new_run=True)
    await run_store.save("daily", "T1", "old", running=True, progress={"phase": "enrich", "results": {"processed": 120}})
    await _age_heartbeat(run_store, "daily", STALE_SECONDS + 5)

    actions = await main._take_over_stale_runs()
    await asyncio.sleep(0)

    assert len(actions) == 1 and "resuming" in actions[0]
    [call] = captured_tasks
    assert call["run_token"] == "T1" and call["run_kind"] == "daily" and call["batch_size"] == 300
    assert call["resume"]["progress"]["results"] == {"processed": 120}
    assert call["resume"]["resumes"] == 1
    assert main._last_runs["daily"]["running"] is True and main._last_runs["daily"]["resumes"] == 1
    assert (await _row(run_store, "daily")).owner == main.INSTANCE_ID


async def test_a_run_that_cannot_resume_is_closed_as_interrupted(run_store, captured_tasks):
    await run_store.save("search", "S1", "old", running=True, new_run=True)
    await _age_heartbeat(run_store, "search", STALE_SECONDS + 5)
    await main._take_over_stale_runs()
    rec = (await run_store.load_all())["search"]
    assert rec["running"] is False and rec["result"]["interrupted"] is True
    assert captured_tasks == []


async def test_daily_run_stops_resuming_after_the_limit(run_store, captured_tasks):
    await run_store.save("daily", "T1", "old", running=True, params={"task": "pipeline"}, new_run=True)
    async with run_store.session_factory() as s:
        row = await s.get(PipelineRun, "daily")
        row.resumes = main.MAX_RUN_RESUMES
        await s.commit()
    await _age_heartbeat(run_store, "daily", STALE_SECONDS + 5)
    await main._take_over_stale_runs()
    rec = (await run_store.load_all())["daily"]
    assert rec["running"] is False and rec["result"]["interrupted"] is True
    assert captured_tasks == []


# ── The resumed pipeline task ─────────────────────────────────────


class _FakeAdapter:
    fetched: list = []

    def __init__(self, name):
        self.source_name = name

    async def fetch_new_items(self, since):
        _FakeAdapter.fetched.append(self.source_name)
        return []


class _FakeSession:
    def __init__(self, ids):
        self.ids, self.limits = ids, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, query):
        self.limits.append(query._limit_clause.value)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.ids))

    async def commit(self):
        pass


@pytest.fixture
def fake_pipeline(monkeypatch):
    import adapters.bls_cpi
    import adapters.congress
    import adapters.federal_register
    import adapters.legistar
    import adapters.openstates
    import adapters.wa_leg

    _FakeAdapter.fetched = []
    for mod, cls, name in [
        (adapters.openstates, "OpenStatesAdapter", "openstates"),
        (adapters.wa_leg, "WaLegAdapter", "wa_leg"),
        (adapters.bls_cpi, "BlsCpiAdapter", "bls_cpi"),
        (adapters.congress, "CongressAdapter", "congress"),
        (adapters.federal_register, "FederalRegisterAdapter", "federal_register"),
        (adapters.legistar, "LegistarAdapter", "legistar"),
    ]:
        monkeypatch.setattr(mod, cls, lambda *a, _n=name, **k: _FakeAdapter(_n))
    monkeypatch.setattr(settings, "legiscan_api_key", "")
    monkeypatch.setattr(settings, "courtlistener_api_token", "")
    monkeypatch.setattr(settings, "slack_webhook_url", "")
    monkeypatch.setitem(main._migration_status, "ok", True)
    session = _FakeSession([11, 12])
    monkeypatch.setattr(main, "async_session", lambda: session)
    enriched = {}

    async def fake_enrich(raw_ids, results, new_item_ids, time_budget_minutes=None):
        enriched.update(raw_ids=raw_ids, budget=time_budget_minutes)
        results["queued"] += len(raw_ids)
        results["processed"] += len(raw_ids)

    monkeypatch.setattr(main, "_enrich_queue", fake_enrich)
    return SimpleNamespace(session=session, enriched=enriched)


async def test_resume_skips_finished_adapters_and_spent_openstates(run_store, fake_pipeline):
    await main._begin_run("daily", "T1")
    progress = {
        "phase": "ingest",
        "adapters_started": ["openstates", "wa_leg"],
        "adapters_done": ["wa_leg"],
        "results": {"ingested": 5, "errors": ["earlier"]},
    }
    await main._run_pipeline_task(
        days_back=3, batch_size=300, run_kind="daily", run_token="T1",
        resume={"progress": progress, "resumes": 1, "started_at": utcnow()},
    )
    # wa_leg finished before the restart; openstates was mid-fetch (its daily
    # quota is in the dead process's memory), so neither is fetched again.
    assert _FakeAdapter.fetched == ["bls_cpi", "congress", "federal_register", "legistar"]
    rec = (await run_store.load_all())["daily"]
    assert rec["running"] is False
    assert rec["result"]["ingested"] == 5 and rec["result"]["errors"] == ["earlier"]
    assert rec["result"]["skipped_on_resume"] == ["openstates"]
    assert rec["result"]["resumes"] == 1


async def test_resume_after_ingest_only_enriches_the_rest_of_the_batch(run_store, fake_pipeline):
    await main._begin_run("daily", "T1")
    progress = {
        "phase": "enrich",
        "results": {"ingested": 30, "queued": 300, "processed": 100, "relevant": 4,
                    "api_stop_reason": "outage", "errors": []},
        "new_item_ids": [1, 2],
    }
    await main._run_pipeline_task(
        days_back=3, batch_size=300, run_kind="daily", run_token="T1",
        resume={"progress": progress, "resumes": 1, "started_at": utcnow() - timedelta(minutes=70)},
    )
    assert _FakeAdapter.fetched == []
    assert fake_pipeline.session.limits == [200]  # 300 batch, 100 already processed
    assert fake_pipeline.enriched["budget"] == 15.0  # 75-min budget mostly used: floor
    result = (await run_store.load_all())["daily"]["result"]
    assert result["processed"] == 102 and result["queued"] == 102
    assert result["api_stop_reason"] is None  # the new process tries the API again


async def test_fresh_run_records_progress_as_it_goes(run_store, fake_pipeline):
    await main._run_pipeline_task(days_back=3, batch_size=300, run_kind="daily")
    rec = (await run_store.load_all())["daily"]
    assert rec["running"] is False and rec["result"]["processed"] == 2
    assert fake_pipeline.session.limits == [300]
    assert "daily" not in main._run_progress  # cleared at the end


# ── verify_daily.py ───────────────────────────────────────────────


def _load_verify():
    path = Path(__file__).parents[2] / ".github" / "scripts" / "verify_daily.py"
    spec = importlib.util.spec_from_file_location("verify_daily", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_verify_gives_a_resumed_run_more_time():
    verify = _load_verify()
    now = [0.0]

    def sleep(s):
        now[0] += s

    running = {"run_token": "T", "running": True}
    resumed = {**running, "resumes": 1}
    done = {"run_token": "T", "running": False, "resumes": 1, "result": {"processed": 1}}
    # 140 minutes plain, then resumed; finishes at 200 minutes (> 150).
    states = [running] * 140 + [resumed] * 60 + [done]
    it = iter(states)
    result, error = verify.wait_for_run(
        lambda: {"last_by_kind": {"daily": next(it)}}, "T", sleep=sleep, clock=lambda: now[0]
    )
    assert error == "" and result == {"processed": 1}


def test_verify_red_when_the_run_was_interrupted():
    verify = _load_verify()
    problems = verify.failures({"ingested": 3, "processed": 3, "interrupted": True})
    assert any("interrupted" in p for p in problems)
