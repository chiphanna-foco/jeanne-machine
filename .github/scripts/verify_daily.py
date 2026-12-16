#!/usr/bin/env python3
"""Verify one daily pipeline run, from the "Daily pipeline" workflow.

/admin/cron-daily only starts a background task and answers "started", so a
green trigger proves nothing. This polls /admin/pipeline-status until the
record for THIS run (last_by_kind.daily, matched by run_token) is finished,
then exits 1 when the run failed in a way that would otherwise stay quiet.

The repo is public: this prints counters and doc ids only, never the status
body or the errors list (adapter error strings can carry URLs with keys).

Usage: verify_daily.py trigger.json   (env: API_BASE_URL, ADMIN_TOKEN)
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

POLL_SECONDS = 60
TIMEOUT_MINUTES = 150
MAX_READ_FAILURES = 5
# Docs left queued after unparseable output, in one run, that still turn it
# red: one or two is a one-off the next run retries; this many is a pattern.
MAX_PARSE_RETRIES = 5
# A redeploy restarts the API and wipes its in-memory run record (and the run).
# Unenriched docs stay queued, so starting the run again is safe: do it this
# many times before going red. Each restart is printed as a warning.
MAX_RESTARTS = 1
# The API saves each run in its database and, when a redeploy kills one,
# the next API process resumes it (up to 2 times). Each resume adds this many
# minutes to the wait, since the run picks up where it stopped.
RESUME_EXTRA_MINUTES = 75
TRIGGER_ATTEMPTS = 10  # the API can take a few minutes to come back up
COUNT_KEYS = (
    "ingested", "queued", "processed", "relevant", "irrelevant",
    "api_errors", "parse_errors", "parse_retries", "api_stop_reason", "stopped_for_time",
    "resumes", "skipped_on_resume", "interrupted",
)


def failures(result: dict) -> list[str]:
    """Why a finished run should go red. Empty list means OK."""
    out = []
    api_errors = result.get("api_errors") or 0
    parse_errors = result.get("parse_errors") or 0
    parse_retries = result.get("parse_retries") or 0
    queued = result.get("queued") or 0
    processed = result.get("processed") or 0
    ingested = result.get("ingested") or 0
    errors = len(result.get("errors") or [])
    if api_errors:
        out.append(f"{api_errors} Claude API error(s); those docs stay queued for the next run")
    if parse_errors:
        reasons = result.get("parse_failed_reasons") or {}
        ids = ", ".join(
            f"{i} ({reasons[i]})" if i in reasons else i
            for i in (result.get("parse_failed_ids") or [])
        ) or "none recorded"
        out.append(
            f"{parse_errors} doc(s) had unparseable model output 3 runs in a row and were dropped: {ids}"
        )
    if parse_retries >= MAX_PARSE_RETRIES:
        ids = ", ".join(result.get("parse_retry_ids") or []) or "none recorded"
        out.append(
            f"{parse_retries} doc(s) had unparseable model output this run (queued for retry): {ids}"
        )
    if result.get("interrupted"):
        out.append("the run was interrupted by API restarts and could not be resumed")
    if queued and not processed:
        out.append(f"{queued} doc(s) were queued but none was processed")
    if errors and not ingested:
        out.append(f"{errors} ingest/pipeline error(s) and nothing was ingested")
    return out


def summary(result: dict) -> dict:
    counts = {k: result.get(k) for k in COUNT_KEYS}
    counts["errors"] = len(result.get("errors") or [])
    return counts


def find_record(status: dict, run_token: str) -> dict | None:
    rec = (status.get("last_by_kind") or {}).get("daily")
    if rec and rec.get("run_token") == run_token:
        return rec
    return None


RESTARTED = "restarted"


def wait_for_run(fetch, run_token: str, sleep=time.sleep, clock=time.monotonic) -> tuple[dict | None, str]:
    """Poll until this run's record is finished. Returns (result, error).

    error starts with RESTARTED when the daily record is gone entirely, which
    only happens when the API process restarted (the record is in memory).
    """
    start = clock()
    read_failures = 0
    resumes_seen = 0
    while True:
        sleep(POLL_SECONDS)
        try:
            status = fetch()
        except (urllib.error.URLError, OSError, ValueError):
            read_failures += 1
            print(f"pipeline-status read failed ({read_failures} in a row)")
            if read_failures >= MAX_READ_FAILURES:
                return None, f"could not read /admin/pipeline-status {MAX_READ_FAILURES} times in a row"
            continue
        read_failures = 0
        rec = find_record(status, run_token)
        if rec is None:
            # cron-daily writes the record (to the database, too) before it
            # returns, so a missing record means the API restarted and could
            # not read the database either (or is older than that change).
            if not (status.get("last_by_kind") or {}).get("daily"):
                return None, f"{RESTARTED}: no record for daily run {run_token}; the API restarted mid-run (redeploy?)"
            return None, f"daily record belongs to another run, not {run_token}; a second daily run started over this one"
        resumes = rec.get("resumes") or 0
        if resumes > resumes_seen:
            resumes_seen = resumes
            print(f"::warning::daily run {run_token} was resumed after an API restart (resume {resumes})")
        if not rec.get("running"):
            return rec.get("result") or {}, ""
        limit = TIMEOUT_MINUTES + RESUME_EXTRA_MINUTES * resumes_seen
        if clock() - start >= limit * 60:
            return None, f"daily run {run_token} still running after {limit} minutes"


def run_with_restarts(fetch, trigger, run_token: str, sleep=time.sleep, clock=time.monotonic) -> tuple[dict | None, str]:
    """wait_for_run, starting the run again (up to MAX_RESTARTS) when a
    redeploy wiped it. trigger() hits /admin/cron-daily and returns the new
    run_token; it is retried while the API is still coming back up."""
    restarts = 0
    while True:
        result, error = wait_for_run(fetch, run_token, sleep=sleep, clock=clock)
        if not error.startswith(RESTARTED) or restarts >= MAX_RESTARTS:
            return result, error
        restarts += 1
        print(f"::warning::{error}. Starting the daily run again (restart {restarts} of {MAX_RESTARTS}).")
        new_token = None
        for attempt in range(1, TRIGGER_ATTEMPTS + 1):
            try:
                new_token = trigger()
            except (urllib.error.URLError, OSError, ValueError):
                new_token = None
            if new_token:
                break
            print(f"cron-daily re-trigger failed (attempt {attempt} of {TRIGGER_ATTEMPTS})")
            sleep(POLL_SECONDS)
        if not new_token:
            return None, f"{error}; re-triggering /admin/cron-daily failed {TRIGGER_ATTEMPTS} times"
        print(f"restarted as daily run {new_token}")
        run_token = new_token


def main() -> int:
    with open(sys.argv[1]) as fh:
        run_token = json.load(fh).get("run_token")
    if not run_token:
        print("::error::cron-daily returned no run_token (is the deployed API older than this workflow?)")
        return 1

    base = os.environ["API_BASE_URL"].rstrip("/")
    token = os.environ["ADMIN_TOKEN"]
    url = f"{base}/admin/pipeline-status?token={token}"

    def fetch() -> dict:
        with urllib.request.urlopen(url, timeout=30) as resp:
            return json.load(resp)

    def trigger() -> str | None:
        with urllib.request.urlopen(f"{base}/admin/cron-daily?token={token}", timeout=30) as resp:
            return json.load(resp).get("run_token")

    result, error = run_with_restarts(fetch, trigger, run_token)
    if error:
        print(f"::error::{error}")
        return 1

    counts = json.dumps(summary(result))
    print(f"daily run {run_token}: {counts}")
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a") as fh:
            fh.write(f"Daily run `{run_token}`: `{counts}`\n")

    retries = result.get("parse_retries") or 0
    if 0 < retries < MAX_PARSE_RETRIES:
        ids = ", ".join(result.get("parse_retry_ids") or [])
        print(f"::warning::{retries} doc(s) had unparseable output and will be retried next run: {ids}")

    problems = failures(result)
    for p in problems:
        print(f"::error::{p}")
    if problems:
        return 1
    print("Daily run OK.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
