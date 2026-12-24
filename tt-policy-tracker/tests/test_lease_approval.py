"""Lease-change approval in Slack: who can approve, no double issues, redrafts."""

import asyncio
import hashlib
import hmac
import time

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from config import settings
from leases import slack_approval as sa
from leases.inbox import LeaseInbox
from storage.models import LeaseInbox as InboxRow
from storage.models import LeaseProposal

JEANNE = "U_JEANNE"
OTHER = "U_OTHER"


class FakeSlack:
    def __init__(self):
        self.calls = []
        self._n = 0

    async def call(self, method, **payload):
        self.calls.append((method, payload))
        if method == "chat.postMessage":
            self._n += 1
            ch = payload["channel"]
            return {"ok": True, "channel": "D_DM" if ch.startswith("U") else ch,
                    "ts": f"100.{self._n:04d}"}
        if method == "users.info":
            return {"ok": True, "user": {"profile": {"real_name": "Jeanne Test"}}}
        if method == "chat.getPermalink":
            return {"ok": True, "permalink": "https://slack.example/p1"}
        return {"ok": True}

    def texts(self):
        return [p.get("text", "") for m, p in self.calls if m == "chat.postMessage"]


class FakeGitHub:
    def __init__(self, fail=False):
        self.issues = []
        self.projects = []
        self.fail = fail

    async def create_issue(self, repo, title, body, labels):
        if self.fail:
            raise RuntimeError("HTTP 403 nope")
        self.issues.append((repo, title, body, labels))
        await asyncio.sleep(0)
        return {"html_url": f"https://github.com/{repo}/issues/{len(self.issues)}",
                "number": len(self.issues), "node_id": "I_1"}

    async def add_to_project(self, project, node_id):
        self.projects.append((project, node_id))


@pytest.fixture
async def sm(tmp_path):
    # A file, not :memory:, so concurrent sessions get their own connections.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db")
    async with engine.begin() as conn:
        await conn.run_sync(LeaseProposal.__table__.create)
        await conn.run_sync(InboxRow.__table__.create)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture(autouse=True)
def cfg(monkeypatch):
    monkeypatch.setattr(settings, "lease_approver_ids", JEANNE)
    monkeypatch.setattr(settings, "lease_issue_dry_run", False)
    monkeypatch.setattr(settings, "lease_issue_repo", "turbotenant/main")
    monkeypatch.setattr(settings, "lease_test_issue_repo", "chiphanna-foco/jeanne-machine")
    monkeypatch.setattr(settings, "lease_issue_labels", "Leasing Team")
    monkeypatch.setattr(settings, "lease_issue_project", "turbotenant/22")
    monkeypatch.setattr(settings, "lease_slack_channel", "C_LEASE")
    monkeypatch.setattr(settings, "lease_alert_channel", "U_CHIP")
    monkeypatch.setattr(LeaseInbox, "settle_seconds", 0)


async def _post(svc, test=False, channel="C_LEASE", questions=()):
    return await svc.create_and_post(state="WA", title="WA lease changes", summary="- Late Rent",
                                     issue_body="## Changes\n- **Late Rent**: 5 days",
                                     questions=list(questions), channel=channel, is_test=test)


async def test_post_creates_summary_and_thread_draft(sm):
    slack = FakeSlack()
    svc = sa.LeaseApprovalService(sm, slack, FakeGitHub())
    p = await _post(svc)
    assert p.status == "pending" and p.slack_ts == "100.0001" and p.thread_ts == "100.0001"
    first = slack.calls[0][1]
    assert any(b["type"] == "actions" for b in first["blocks"])
    assert f"<@{JEANNE}>" in str(first["blocks"])
    # full draft is the first thread reply
    assert slack.calls[1][1]["thread_ts"] == "100.0001"
    assert "Full draft" in slack.calls[1][1]["text"]


async def test_button_approval_creates_one_issue_with_labels_and_board(sm):
    slack, gh = FakeSlack(), FakeGitHub()
    svc = sa.LeaseApprovalService(sm, slack, gh)
    p = await _post(svc)
    r = await svc.handle_action({"user": {"id": JEANNE},
                                 "actions": [{"action_id": sa.APPROVE_ACTION, "value": str(p.id)}]})
    assert r == "issue_created"
    repo, title, body, labels = gh.issues[0]
    assert repo == "turbotenant/main" and labels == ["Leasing Team"]
    assert "pending-jeanne-review" not in labels
    assert "Approved by Jeanne Test [in Slack](https://slack.example/p1)" in body
    assert gh.projects == [("turbotenant/22", "I_1")]
    done = await svc._get(p.id)
    assert done.status == "issue_created" and done.approved_via == "button"
    assert any(m == "chat.update" for m, _ in slack.calls)


async def test_click_reaction_and_reply_together_make_only_one_issue(sm):
    gh = FakeGitHub()
    svc = sa.LeaseApprovalService(sm, FakeSlack(), gh)
    p = await _post(svc)
    results = await asyncio.gather(
        svc.approve(p.id, JEANNE, "button"),
        svc.handle_event({"type": "reaction_added", "user": JEANNE, "reaction": "white_check_mark",
                          "item": {"type": "message", "channel": "C_LEASE", "ts": p.slack_ts}}),
        svc.handle_event({"type": "message", "user": JEANNE, "text": "Approved!",
                          "channel": "C_LEASE", "thread_ts": p.thread_ts, "ts": "100.9"}),
    )
    assert len(gh.issues) == 1
    assert results.count("issue_created") == 1


async def test_non_approver_cannot_approve(sm):
    gh = FakeGitHub()
    slack = FakeSlack()
    svc = sa.LeaseApprovalService(sm, slack, gh)
    p = await _post(svc)
    assert await svc.handle_action({"user": {"id": OTHER}, "actions": [
        {"action_id": sa.APPROVE_ACTION, "value": str(p.id)}]}) == "not_approver"
    assert await svc.handle_event({"type": "reaction_added", "user": OTHER,
                                   "reaction": "white_check_mark",
                                   "item": {"type": "message", "channel": "C_LEASE",
                                            "ts": p.slack_ts}}) == "not_approver"
    assert await svc.handle_event({"type": "message", "user": OTHER, "text": "approved",
                                   "channel": "C_LEASE", "thread_ts": p.thread_ts,
                                   "ts": "100.8"}) == "ignored"
    assert gh.issues == [] and (await svc._get(p.id)).status == "pending"
    assert any(m == "chat.postEphemeral" for m, _ in slack.calls)


async def test_other_reactions_and_bot_messages_are_ignored(sm):
    svc = sa.LeaseApprovalService(sm, FakeSlack(), FakeGitHub())
    p = await _post(svc)
    assert await svc.handle_event({"type": "reaction_added", "user": JEANNE, "reaction": "eyes",
                                   "item": {"type": "message", "channel": "C_LEASE",
                                            "ts": p.slack_ts}}) == "ignored"
    assert await svc.handle_event({"type": "message", "bot_id": "B1", "user": JEANNE,
                                   "text": "approved", "channel": "C_LEASE",
                                   "thread_ts": p.thread_ts, "ts": "100.8"}) == "sent_by_app"
    assert (await svc._get(p.id)).status == "pending"


async def test_dry_run_creates_nothing_and_says_what_it_would_do(sm, monkeypatch):
    monkeypatch.setattr(settings, "lease_issue_dry_run", True)
    slack, gh = FakeSlack(), FakeGitHub()
    svc = sa.LeaseApprovalService(sm, slack, gh)
    p = await _post(svc)
    assert await svc.approve(p.id, JEANNE, "button") == "dry_run"
    assert gh.issues == []
    assert any("Would have created" in t and "turbotenant/main" in t for t in slack.texts())


async def test_test_proposals_go_to_test_repo_without_board(sm):
    gh = FakeGitHub()
    svc = sa.LeaseApprovalService(sm, FakeSlack(), gh)
    p = await _post(svc, test=True, channel="U_CHIP")
    assert p.slack_channel == "D_DM"
    await svc.approve(p.id, JEANNE, "reaction")
    assert gh.issues[0][0] == "chiphanna-foco/jeanne-machine"
    assert gh.issues[0][3] == ["lease-approval-test"]
    assert gh.projects == []


async def test_github_failure_leaves_it_open_to_retry(sm):
    slack = FakeSlack()
    svc = sa.LeaseApprovalService(sm, slack, FakeGitHub(fail=True))
    p = await _post(svc)
    assert await svc.approve(p.id, JEANNE, "button") == "github_error"
    after = await svc._get(p.id)
    assert after.status == "pending" and "403" in after.last_error and after.approved_by is None
    assert any("could not be created" in t for t in slack.texts())


async def test_reply_with_changes_redrafts_into_new_version(sm):
    slack, gh = FakeSlack(), FakeGitHub()
    seen = {}

    async def fake_redraft(p, feedback):
        seen["feedback"] = feedback
        return {"title": p.title, "summary": "- Late Rent (keep 30 days)", "questions": [],
                "issue_body": p.issue_body + "\n- Notice: keep 30 days"}

    svc = sa.LeaseApprovalService(sm, slack, gh, redrafter=fake_redraft)
    p = await _post(svc)
    r = await svc.handle_event({"type": "message", "user": JEANNE, "channel": "C_LEASE",
                                "thread_ts": p.thread_ts, "ts": "100.0003",
                                "text": "Keep the 30 days please"})
    assert r == "redrafted" and seen["feedback"] == "Keep the 30 days please"
    assert (await svc._get(p.id)).status == "superseded"
    v2 = await svc._open_in_thread("C_LEASE", p.thread_ts)
    assert v2.version == 2 and v2.parent_id == p.id and v2.questions == []
    # v2 posts in the same thread
    v2_post = [pl for m, pl in slack.calls if m == "chat.postMessage" and pl.get("blocks")][-1]
    assert v2_post["thread_ts"] == p.thread_ts
    # a ✅ on the old version does nothing; approving v2 makes the issue
    assert (await svc.handle_event({"type": "reaction_added", "user": JEANNE,
                                    "reaction": "white_check_mark",
                                    "item": {"type": "message", "channel": "C_LEASE",
                                             "ts": p.slack_ts}})).startswith("not_pending")
    assert await svc.handle_event({"type": "message", "user": JEANNE, "channel": "C_LEASE",
                                   "thread_ts": p.thread_ts, "ts": "200.1",
                                   "text": "approved"}) == "issue_created"
    assert "keep 30 days" in gh.issues[0][2]


async def test_failed_redraft_keeps_version_open(sm):
    async def boom(p, feedback):
        raise RuntimeError("model down")

    svc = sa.LeaseApprovalService(sm, FakeSlack(), FakeGitHub(), redrafter=boom)
    p = await _post(svc)
    assert await svc.request_changes(p.id, JEANNE, "change x") == "redraft_error"
    assert (await svc._get(p.id)).status == "pending"


@pytest.mark.parametrize("text,ok", [
    ("approved", True), ("Approve", True), ("LGTM!", True), ("looks good to me.", True),
    ("approved ✅", True), ("approved but change the late fee", False), ("not approved", False),
    ("", False),
])
def test_approval_text(text, ok):
    assert sa.is_approval_text(text) is ok


def test_signature_check():
    secret, body, ts = "s3cret", b'{"a":1}', str(int(time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    assert sa.verify_slack_signature(secret, ts, sig, body)
    assert not sa.verify_slack_signature(secret, ts, sig, body + b" ")
    assert not sa.verify_slack_signature(secret, str(int(time.time()) - 600), sig, body)
    assert not sa.verify_slack_signature("", ts, sig, body)


def test_long_drafts_are_split_for_slack():
    text = "\n".join(f"line {i} " + "x" * 80 for i in range(200))
    pieces = sa._chunks(text)
    assert len(pieces) > 1 and all(len(c) <= sa.SLACK_SECTION_LIMIT for c in pieces)


def test_seen_drops_slack_retries(sm):
    svc = sa.LeaseApprovalService(None, FakeSlack(), None)
    assert not svc.seen("Ev1") and svc.seen("Ev1") and not svc.seen(None)


def _signed(secret, body: bytes):
    ts = str(int(time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    return {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig,
            "Content-Type": "application/json"}


def test_slack_endpoints_check_signature_and_answer_url_verification(monkeypatch):
    from fastapi.testclient import TestClient

    from api.main import app

    monkeypatch.setattr(settings, "slack_signing_secret", "s3cret")
    client = TestClient(app)
    body = b'{"type":"url_verification","challenge":"abc"}'
    r = client.post("/slack/events", content=body, headers=_signed("s3cret", body))
    assert r.status_code == 200 and r.json() == {"challenge": "abc"}
    r = client.post("/slack/events", content=body, headers=_signed("wrong", body))
    assert r.status_code == 401
    r = client.post("/slack/interactions", content=b"payload=%7B%7D",
                    headers=_signed("wrong", b"payload=%7B%7D"))
    assert r.status_code == 401


def test_test_post_refuses_live_channel(monkeypatch):
    from fastapi.testclient import TestClient

    from api.main import app

    for k, v in {"slack_bot_token": "xoxb-x", "slack_signing_secret": "s", "admin_token": "t",
                 "lease_test_channel": "C0C7N48M0KE", "lease_slack_channel": "C0C7N48M0KE"}.items():
        monkeypatch.setattr(settings, k, v)
    r = TestClient(app).get("/admin/lease-proposals/test-post?token=t")
    assert r.status_code == 400 and "live lease channel" in r.json()["detail"]
