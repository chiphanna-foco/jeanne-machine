"""Routes for lease-change approval in Slack (logic in leases/slack_approval.py).

Slack calls (signed with SLACK_SIGNING_SECRET, no other auth):
  POST /slack/events        Events API: url_verification, reaction_added, message
  POST /slack/interactions  Interactivity: the Approve / Request changes buttons

Callers that make proposals (X-Jeanne-Key, like the rest of /api/*):
  POST /api/lease-proposals     {state, title, summary, issue_body, changes?, questions?, test?}
                                Every change must say what it applies by (signing date,
                                lease start date or now): pass `changes`, or write an
                                "Applies by" line per change in issue_body.

Admin (?token=ADMIN_TOKEN; GET, so .github/workflows/admin.yml can call them):
  GET /admin/lease-approval-check     what's configured, what's missing, recent proposals
  GET /admin/lease-proposals/test-post   post a TEST proposal to LEASE_TEST_CHANNEL
  GET /admin/lease-inbox              everything Jeanne posted and what was done with it
                                      (sweep=true re-reads Slack first)
                                      Don't call it through admin.yml: it returns message
                                      text, and this repo's Actions logs are public.
  GET /admin/lease-inbox/test-alert   send Chip a test alert through the real path
  GET /api/lease-inbox                the same list, for callers with X-Jeanne-Key
  POST /api/lease-proposals/{id}/redraft-preview   {reply}: try a reply; posts nothing

Slack needs a 200 within 3 seconds, so the work runs as a background task.
"""

from __future__ import annotations

import difflib
import json
import logging
import urllib.parse

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from typing import Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

from config import settings
from leases.applicability import DATED_VALUES, changes_table, mentions_applies_by
from leases.slack_approval import (
    GitHubAppAuth,
    LeaseApprovalService,
    SlackClient,
    approver_ids,
    build_github_clients,
    github_app_missing,
    issue_labels,
    redraft_with_claude,
    safe_error,
    verify_slack_signature,
)
from storage.database import async_session
from storage.models import LeaseProposal

logger = logging.getLogger(__name__)
router = APIRouter()

_service: LeaseApprovalService | None = None


def get_service() -> LeaseApprovalService:
    global _service
    if _service is None:
        live, test = build_github_clients()
        _service = LeaseApprovalService(async_session, SlackClient(settings.slack_bot_token), live,
                                        github_test=test)
    return _service


async def run_inbox_sweeps() -> None:
    """Started with the API process. Does nothing until the Slack bot is configured."""
    if settings.slack_bot_token:
        await get_service().inbox.run_forever()


def inbox_health() -> dict:
    """For /health. Carries no message text."""
    if not settings.slack_bot_token:
        return {"ok": False, "error": "SLACK_BOT_TOKEN is not set"}
    return get_service().inbox.health()


def _admin_ok(token: str | None) -> bool:
    return not settings.admin_token or token == settings.admin_token


async def _verified_body(request: Request) -> bytes:
    body = await request.body()
    if not settings.slack_signing_secret:
        raise HTTPException(status_code=503, detail="SLACK_SIGNING_SECRET is not set")
    if not verify_slack_signature(settings.slack_signing_secret,
                                  request.headers.get("X-Slack-Request-Timestamp"),
                                  request.headers.get("X-Slack-Signature"), body):
        raise HTTPException(status_code=401, detail="bad Slack signature")
    return body


async def _run(coro, what: str) -> None:
    try:
        result = await coro
        logger.info(f"lease approval {what}: {result}")
    except Exception as e:  # noqa: BLE001 - background task: log and move on
        # No traceback: it can carry text we can't scrub. Type + scrubbed message only.
        logger.error(f"lease approval {what} failed: {type(e).__name__}: {safe_error(e)}")


@router.post("/slack/events")
async def slack_events(request: Request, background: BackgroundTasks):
    if not settings.slack_signing_secret:
        # Setup order: Slack checks this URL when the app is created, before its
        # signing secret can be on Railway. Echoing a challenge is harmless;
        # nothing else is accepted until the secret is set.
        data = json.loads(await request.body() or b"{}")
        if data.get("type") == "url_verification":
            return {"challenge": data.get("challenge")}
    body = await _verified_body(request)
    data = json.loads(body or b"{}")
    if data.get("type") == "url_verification":
        return {"challenge": data.get("challenge")}
    svc = get_service()
    if data.get("type") == "event_callback" and not svc.seen(data.get("event_id")):
        background.add_task(_run, svc.handle_event(data.get("event") or {}), "event")
    return {"ok": True}


@router.post("/slack/interactions")
async def slack_interactions(request: Request, background: BackgroundTasks):
    body = await _verified_body(request)
    form = urllib.parse.parse_qs(body.decode())
    payload = json.loads((form.get("payload") or ["{}"])[0])
    if payload.get("type") == "block_actions":
        background.add_task(_run, get_service().handle_action(payload), "action")
    return JSONResponse({})


class ChangeIn(BaseModel):
    """One change in the batch, for the "which leases" table that leads the issue."""

    clause: str = Field(..., description="Clause or template title, e.g. Flood Disclosure (new)")
    law: str = Field(..., description="Citation, e.g. RCW 59.18.060(13), SSB 6237")
    in_force: str = Field(..., description="When the law took or takes effect, e.g. 2026-06-11")
    applies_by: Literal["signing_date", "lease_start_date", "now"] = Field(
        ..., description="signing_date: leases signed on/after applies_from. lease_start_date: "
                         "leases starting on/after applies_from. now: every lease, existing included")
    applies_from: str | None = Field(
        default=None, description="Required for signing_date / lease_start_date, e.g. 2027-01-01")

    @model_validator(mode="after")
    def _date_when_needed(self):
        if self.applies_by in DATED_VALUES and not (self.applies_from or "").strip():
            raise ValueError(f"{self.clause}: applies_by={self.applies_by} needs applies_from")
        return self


class ProposalIn(BaseModel):
    state: str = Field(..., description="Two-letter state or state name, e.g. WA")
    title: str = Field(..., description="GitHub issue title")
    summary: str = Field(..., description="Short Slack summary: one bullet per change")
    issue_body: str = Field(..., description="Full GitHub issue body, markdown, devs' format")
    changes: list[ChangeIn] = Field(
        default_factory=list,
        description="One entry per change. Rendered as a table at the top of the issue")
    questions: list[str] = Field(default_factory=list, description="Open questions for Jeanne")
    test: bool = Field(default=False, description="Post to LEASE_TEST_CHANNEL; issue goes to the test repo")

    @model_validator(mode="after")
    def _says_what_it_applies_by(self):
        # The devs need this for every change (Djordje, #leasing-team, 2026-12-21).
        if not self.changes and not mentions_applies_by(self.issue_body):
            raise ValueError(
                "say which leases each change applies to: pass `changes` (applies_by = "
                "signing_date, lease_start_date or now), or add an \"Applies by\" line "
                "per change to issue_body")
        return self

    def full_issue_body(self) -> str:
        if not self.changes:
            return self.issue_body
        table = changes_table([c.model_dump() for c in self.changes])
        return f"{table}\n\n{self.issue_body.lstrip()}"


def _missing_config() -> list[str]:
    missing = []
    if not settings.slack_bot_token:
        missing.append("SLACK_BOT_TOKEN")
    if not settings.slack_signing_secret:
        missing.append("SLACK_SIGNING_SECRET")
    if not approver_ids():
        missing.append("LEASE_APPROVER_IDS")
    return missing


async def _post(p: ProposalIn) -> dict:
    missing = _missing_config()
    if missing:
        raise HTTPException(status_code=503, detail=f"not configured: {', '.join(missing)}")
    channel = settings.lease_test_channel if p.test else settings.lease_slack_channel
    if p.test and not channel:
        raise HTTPException(status_code=400, detail="LEASE_TEST_CHANNEL is not set")
    if p.test and channel == settings.lease_slack_channel:
        raise HTTPException(status_code=400, detail="test posts can't go to the live lease channel")
    prop = await get_service().create_and_post(
        state=p.state, title=p.title, summary=p.summary, issue_body=p.full_issue_body(),
        questions=p.questions, channel=channel, is_test=p.test)
    return {"ok": True, "id": prop.id, "channel": prop.slack_channel, "ts": prop.slack_ts,
            "status": prop.status}


@router.post("/api/lease-proposals")
async def create_lease_proposal(p: ProposalIn):
    return await _post(p)


SAMPLE = ProposalIn(
    state="Testland",
    title="[TEST] Testland lease changes (approval flow test, not a real change)",
    summary=("This is a *test* of the lease approval flow. Nothing here is a real change.\n"
             "- *Late Rent*: grace period goes from 3 to 5 days (made-up law)\n"
             "- *NEW Sample Disclosure*: add a one-line disclosure for leases signed from 2027-01-01"),
    questions=["Should tenants keep 30 days' notice, or move to the 20 the (made-up) law allows?"],
    issue_body=(
        "## Testland lease changes (TEST)\n\n"
        "Test of the Slack approval flow. Not a real law; do not build.\n\n"
        "### 1. Late Rent (Testland)\n"
        "- **When it shows:** every Testland lease\n"
        "- **Current wording:** \"Rent is late after 3 days.\"\n"
        "- **New wording:** \"Rent is late after 5 days.\"\n"
        "- **Applies by:** lease start date (leases starting 2027-01-01 or later)\n\n"
        "### 2. NEW Sample Disclosure (Testland)\n"
        "- **When it shows:** every Testland lease\n"
        "- **New wording:** \"This is a sample disclosure.\"\n"
        "- **Applies by:** signing date (leases signed 2027-01-01 or later)\n"
        "- **Builder question:** none\n"),
    changes=[
        ChangeIn(clause="Late Rent", law="Testland Code 1.1 (made up)", in_force="2027-01-01",
                 applies_by="lease_start_date", applies_from="2027-01-01"),
        ChangeIn(clause="Sample Disclosure (new)", law="Testland Code 2.2 (made up)",
                 in_force="2026-07-01", applies_by="signing_date", applies_from="2027-01-01"),
    ],
    test=True,
)


@router.get("/admin/lease-proposals/test-post")
async def lease_test_post(token: str | None = Query(default=None)):
    """Post a made-up TEST proposal to LEASE_TEST_CHANNEL (never the live channel)."""
    if not _admin_ok(token):
        raise HTTPException(status_code=401, detail="bad token")
    return await _post(SAMPLE)


async def _github_check(live=None, test=None) -> dict:
    """Which credentials each repo uses, and (if the app is set) what it can reach.
    Uses the running service's clients (so the cached app token is reused) unless
    clients are passed in. Never returns key or token values."""
    if live is None and test is None:
        svc = get_service()
        live, test = svc.github, svc.github_test
    missing = github_app_missing()
    out: dict = {
        "live_auth": live.kind if live else None,
        "test_auth": test.kind if test else None,
        "app_id": settings.lease_github_app_id or None,
        "app_installation_id": settings.lease_github_app_installation_id or None,
        "app_private_key_set": bool(settings.lease_github_app_private_key.strip()),
        "app_missing": missing if len(missing) < 3 else [],
        "token_set": bool(settings.lease_github_token),
    }
    if live is not None and isinstance(live.auth, GitHubAppAuth):
        key_err = live.auth.key_error()
        if key_err:
            out["app"] = {"ok": False, "error": key_err}
        else:
            try:
                repos = await live.installation_repos()
                out["app"] = {"ok": True, "repos": repos,
                              "issue_repo_reachable": settings.lease_issue_repo in repos}
            except (httpx.HTTPError, RuntimeError, ValueError) as e:
                out["app"] = {"ok": False, "error": safe_error(e, 200)}
    return out


class ReplyIn(BaseModel):
    reply: str


@router.post("/api/lease-proposals/{proposal_id}/redraft-preview")
async def lease_redraft_preview(proposal_id: int, body: ReplyIn):
    """What the redraft step would do with a reply. Changes and posts nothing."""
    async with async_session() as s:
        p = await s.get(LeaseProposal, proposal_id)
    if not p:
        raise HTTPException(status_code=404, detail="no such proposal")
    new = await redraft_with_claude(p, body.reply)
    diff = difflib.unified_diff(p.issue_body.splitlines(), new["issue_body"].splitlines(),
                                "current", "redraft", lineterm="", n=0)
    return {"posted": False, "applies": new["applies"], "answers": new["answers"],
            "questions_still_open": new["questions"], "issue_body_diff": list(diff)}


async def _inbox(limit: int, sweep: bool = False) -> dict:
    out: dict = {}
    if settings.slack_bot_token and sweep:
        out["sweep"] = await get_service().inbox.sweep_once()
    return {**out, "health": inbox_health(), "alerts_go_to": settings.lease_alert_channel or None,
            "messages": await get_service().inbox.recent(limit)}


@router.get("/admin/lease-inbox")
async def lease_inbox_admin(token: str | None = Query(default=None), limit: int = 50,
                            sweep: bool = False):
    if not _admin_ok(token):
        raise HTTPException(status_code=401, detail="bad token")
    return await _inbox(limit, sweep)


@router.get("/admin/lease-inbox/test-alert")
async def lease_test_alert(token: str | None = Query(default=None)):
    """Send Chip a test alert through the same path as the real ones."""
    if not _admin_ok(token):
        raise HTTPException(status_code=401, detail="bad token")
    inbox = get_service().inbox
    await inbox.notice("🧪 Test alert. This is how you'll hear about everything Jeanne posts "
                       "about leases. Nothing happened; ignore this one.")
    unsent = await inbox.flush_alerts()
    if unsent:
        raise HTTPException(status_code=502, detail=f"{unsent} alert(s) could not be sent")
    return {"ok": True, "sent_to": settings.lease_alert_channel}


@router.get("/api/lease-inbox")
async def lease_inbox_api(limit: int = 50):
    return await _inbox(limit)


@router.get("/admin/lease-approval-check")
async def lease_approval_check(token: str | None = Query(default=None), limit: int = 10):
    """Config (never secret values), whether the bot can post, and recent proposals."""
    if not _admin_ok(token):
        raise HTTPException(status_code=401, detail="bad token")
    out: dict = {
        "missing": _missing_config(),
        "dry_run": settings.lease_issue_dry_run,
        "github_token_set": bool(settings.lease_github_token),
        "github": await _github_check(),
        "inbox": inbox_health(),
        "alerts_go_to": settings.lease_alert_channel or None,
        "live_channel": settings.lease_slack_channel,
        "test_channel": settings.lease_test_channel or None,
        "approvers": sorted(approver_ids()),
        "issue_repo": settings.lease_issue_repo,
        "test_issue_repo": settings.lease_test_issue_repo,
        "labels": issue_labels(),
        "project": settings.lease_issue_project or None,
    }
    if settings.slack_bot_token:
        try:
            auth = await SlackClient(settings.slack_bot_token).call("auth.test")
            out["slack_bot"] = {"ok": True, "user": auth.get("user"), "team": auth.get("team")}
        except Exception as e:
            out["slack_bot"] = {"ok": False, "error": safe_error(e, 200)}
    async with async_session() as s:
        rows = (await s.execute(select(LeaseProposal).order_by(LeaseProposal.id.desc())
                                .limit(min(limit, 50)))).scalars().all()
    out["recent"] = [{
        "id": r.id, "state": r.state, "version": r.version, "status": r.status,
        "test": r.is_test, "approved_by": r.approved_by, "approved_via": r.approved_via,
        "issue_url": r.issue_url, "last_error": r.last_error,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]
    return out
