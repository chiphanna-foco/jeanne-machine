"""Nothing Jeanne posts is dropped: recorded, passed to Chip, worked into the draft.

Built around 2026-12-24, when Jeanne answered five questions as a plain channel
message, approved six seconds later, and the bot dropped the answers.
"""

import time

import pytest
from sqlalchemy import select

from config import settings
from leases import slack_approval as sa
from storage.models import LeaseInbox as Row
from storage.models import LeaseProposal
from tests.test_lease_approval import (  # noqa: F401 - fixtures
    JEANNE,
    OTHER,
    FakeGitHub,
    FakeSlack,
    _post,
    cfg,
    sm,
)


class Slack(FakeSlack):
    """FakeSlack with a real channel to read back, and clock-like timestamps."""

    def __init__(self):
        super().__init__()
        self.history, self.replies, self.fail = [], {}, set()
        self.t = time.time() - 1000

    def ts(self):
        self.t += 1
        return f"{self.t:.6f}"

    async def call(self, method, **payload):
        if method in self.fail or (method, payload.get("channel")) in self.fail:
            raise RuntimeError(f"{method} down")
        if method == "conversations.history":
            return {"ok": True, "messages": self.history if payload["channel"] == "C_LEASE" else []}
        if method == "conversations.replies":
            return {"ok": True, "messages": self.replies.get(payload["ts"], [])}
        if method == "conversations.open":
            return {"ok": True, "channel": {"id": "D_JEANNE"}}
        r = await super().call(method, **payload)
        if method == "chat.postMessage":
            r["ts"] = self.ts()
        return r

    def to(self, channel):
        return [p.get("text", "") for m, p in self.calls
                if m in ("chat.postMessage", "chat.postEphemeral") and p["channel"] == channel]

    def say(self, text, thread_ts=None, user=JEANNE, **extra):
        """Jeanne writes in the channel. Returns the event Slack would send."""
        msg = {"type": "message", "user": user, "text": text, "ts": self.ts(), **extra}
        if thread_ts:
            msg["thread_ts"] = thread_ts
            self.replies.setdefault(thread_ts, []).append(msg)
            for m in self.history:
                if m["ts"] == thread_ts:
                    m["latest_reply"] = msg["ts"]
        else:
            self.history.append(msg)
        return {**msg, "channel": "C_LEASE"}


async def answer_all(p, feedback):
    answered = [{"question": q, "answer": "yes"} for q in p.questions or []]
    return {"title": p.title, "summary": p.summary, "questions": [], "answers": answered,
            "issue_body": p.issue_body + f"\n{feedback}"}


async def no_change(p, feedback):
    return {"applies": False, "title": p.title, "summary": p.summary, "questions": p.questions,
            "answers": [], "issue_body": p.issue_body}


@pytest.fixture
async def rig(sm):  # noqa: F811
    slack, gh = Slack(), FakeGitHub()
    svc = sa.LeaseApprovalService(sm, slack, gh, redrafter=answer_all)
    assert (await svc.inbox.sweep_once())["ok"]  # the first-ever read is the baseline
    return svc, slack, gh


def click(p, action=sa.APPROVE_ACTION, user=JEANNE):
    return {"user": {"id": user}, "actions": [{"action_id": action, "value": str(p.id)}]}


async def rows(svc, kind="message"):
    async with svc.sessionmaker() as s:
        return (await s.execute(select(Row).where(Row.kind == kind).order_by(Row.id))).scalars().all()


async def test_december_24_answers_in_the_channel_then_approve(rig):
    svc, slack, gh = rig
    p = await _post(svc, questions=["Keep F?", "14 or 21 days?"])
    ev = slack.say("1. Yes\n2. 21 days")
    # The click lands before Slack delivers the message event. The pre-approval read finds it.
    assert await svc.handle_action(click(p)) == "held_reading"
    assert gh.issues == []
    v2 = await svc._open_in_thread("C_LEASE", p.thread_ts)
    assert v2.version == 2 and v2.questions == [] and len(v2.answers) == 2
    assert "21 days" in v2.issue_body
    # The late event changes nothing: no second redraft, no second alert.
    assert await svc.handle_event(ev) == "redrafted"
    assert (await svc._open_in_thread("C_LEASE", p.thread_ts)).version == 2
    assert sum("21 days" in t for t in slack.to("U_CHIP")) == 1
    # Approving the version with the answers in it makes the issue, answers included.
    assert await svc.handle_action(click(v2)) == "issue_created"
    assert "Questions Jeanne Test answered" in gh.issues[0][2]
    assert any("issue #1" in t for t in slack.to("U_CHIP"))


async def test_open_questions_hold_the_issue(rig):
    svc, slack, gh = rig
    p = await _post(svc, questions=["30 or 20 days?"])
    for go in (svc.approve(p.id, JEANNE, "button"),
               svc.handle_event({"type": "reaction_added", "user": JEANNE,
                                 "reaction": "white_check_mark",
                                 "item": {"type": "message", "channel": "C_LEASE", "ts": p.slack_ts}}),
               svc.handle_event(slack.say("approved", p.thread_ts))):
        assert await go == "held_questions"
    assert gh.issues == [] and (await svc._get(p.id)).status == "pending"
    assert any("30 or 20 days?" in t and "skip" in t for t in slack.to("C_LEASE"))
    assert any("unanswered" in t for t in slack.to("U_CHIP"))


async def test_unrelated_message_does_not_block_an_approval(rig):
    svc, slack, gh = rig
    svc.redrafter = no_change
    p = await _post(svc)
    slack.say("Happy holidays everyone")
    assert await svc.handle_action(click(p)) == "held_reading"
    # Read, found irrelevant, and the approval of that exact version went ahead by itself.
    assert (await svc._get(p.id)).status == "issue_created" and len(gh.issues) == 1
    assert any("Happy holidays" in t for t in slack.to("U_CHIP"))


async def test_failed_redraft_drops_the_held_approval_and_tells_chip(rig):
    svc, slack, gh = rig

    async def boom(p, feedback):
        raise RuntimeError("model down")

    svc.redrafter = boom
    p = await _post(svc)
    slack.say("Change it to 21 days")
    assert await svc.handle_action(click(p)) == "held_reading"
    after = await svc._get(p.id)
    assert gh.issues == [] and after.status == "pending" and after.held_approval is None
    assert any("could not be worked into" in t for t in slack.to("U_CHIP"))


async def test_loose_approval_text_never_approves(rig):
    svc, slack, gh = rig
    p = await _post(svc)
    assert await svc.handle_event(slack.say("Approved!")) == "approval_not_taken"
    assert gh.issues == [] and (await svc._get(p.id)).status == "pending"
    assert any("press ✅ Approve" in t for t in slack.to("C_LEASE"))


async def test_two_open_proposals_asks_which_one(rig):
    svc, slack, _ = rig
    a, b = await _post(svc), await _post(svc)
    assert await svc.handle_event(slack.say("Use 21 days")) == "which_proposal"
    assert {(await svc._get(x.id)).status for x in (a, b)} == {"pending"}
    assert any("reply in the thread" in t for t in slack.to("C_LEASE"))
    # In a proposal's own thread there is nothing to guess.
    assert await svc.handle_event(slack.say("Use 21 days", b.thread_ts)) == "redrafted"
    assert (await svc._get(a.id)).status == "pending"


async def test_message_after_approval_or_with_nothing_open_still_reaches_chip(rig):
    svc, slack, _ = rig
    p = await _post(svc)
    await svc.approve(p.id, JEANNE, "button")
    assert await svc.handle_event(slack.say("A help article", p.thread_ts)) == "after_decision"
    top = slack.say("Unrelated thread")
    assert await svc.handle_event(top) == "no_open_proposal"
    assert await svc.handle_event(slack.say("An in-app note", top["ts"])) == "no_open_proposal"
    for text in ("A help article", "Unrelated thread", "An in-app note"):
        assert any(text in t for t in slack.to("U_CHIP"))


async def test_older_message_is_not_applied_to_a_newer_proposal(rig):
    svc, slack, _ = rig
    ev = slack.say("21 days")
    p = await _post(svc)
    assert await svc.handle_event(ev) == "no_open_proposal"
    assert (await svc._get(p.id)).status == "pending"


async def test_sweep_catches_what_events_missed(rig):
    svc, slack, gh = rig
    svc.redrafter = no_change
    p = await _post(svc)
    slack.history.append({"ts": p.thread_ts, "user": "U_BOT", "bot_id": "B", "text": "post",
                          "reactions": [{"name": "white_check_mark", "users": [JEANNE]}]})
    old = {"ts": f"{time.time() - 60 * 86400:.6f}", "user": OTHER, "text": "old thread"}
    slack.history.append(old)
    slack.say("reply in an old thread", old["ts"])
    assert (await svc.inbox.sweep_once())["ok"]
    assert any("reply in an old thread" in t for t in slack.to("U_CHIP"))
    assert len(gh.issues) == 1  # the missed ✅ counted, once
    n = len(slack.to("U_CHIP"))
    assert (await svc.inbox.sweep_once())["ok"]
    assert len(gh.issues) == 1 and len(slack.to("U_CHIP")) == n


async def test_first_sweep_treats_existing_messages_as_history(sm):  # noqa: F811
    slack = Slack()
    slack.say("from last week")
    svc = sa.LeaseApprovalService(sm, slack, FakeGitHub())
    assert (await svc.inbox.sweep_once())["ok"]
    assert slack.to("U_CHIP") == [] and (await rows(svc))[0].outcome == "baseline"


async def test_failed_alert_is_retried_and_turns_health_red(rig):
    svc, slack, _ = rig
    slack.fail.add(("chat.postMessage", "U_CHIP"))
    await svc.handle_event(slack.say("important"))
    assert (await rows(svc))[0].alerted_at is None
    assert not (await svc.inbox.sweep_once())["ok"]
    slack.fail.clear()
    assert (await svc.inbox.sweep_once())["ok"]
    assert sum("important" in t for t in slack.to("U_CHIP")) == 1


async def test_health_goes_red_when_the_channel_cannot_be_read(rig, monkeypatch):
    svc, slack, _ = rig
    slack.fail.add("conversations.history")
    for _ in range(3):
        assert not (await svc.inbox.sweep_once())["ok"]
    assert sum("failed 3 times" in t for t in slack.to("U_CHIP")) == 1
    assert svc.inbox.health()["ok"]  # a short outage is not an alarm yet
    svc.inbox.last_ok_at -= 3600
    assert not svc.inbox.health()["ok"]


async def test_edits_files_broadcasts_and_bystanders(rig):
    svc, slack, _ = rig
    svc.redrafter = no_change
    ev = slack.say("21 dyas")
    await svc.handle_event(ev)
    changed = {"type": "message", "subtype": "message_changed", "channel": "C_LEASE",
               "message": {**ev, "text": "21 days", "edited": {"user": JEANNE, "ts": slack.ts()}}}
    await svc.handle_event(changed)
    await svc.handle_event(changed)
    assert sum("edited a message" in t for t in slack.to("U_CHIP")) == 1
    assert await svc.handle_event(slack.say(
        "", subtype="file_share", files=[{"name": "redline.docx"}])) == "file_only"
    assert any("redline.docx" in t for t in slack.to("U_CHIP"))
    assert any("can't open attachments" in t for t in slack.to("C_LEASE"))
    p = await _post(svc)
    assert await svc.handle_event(slack.say("see here", p.thread_ts,
                                            subtype="thread_broadcast")) == "no_change"
    assert await svc.handle_event(slack.say("me too", user=OTHER)) == "ignored"
    assert not any("me too" in t for t in slack.to("U_CHIP"))


async def test_several_messages_become_one_redraft(rig):
    svc, slack, _ = rig
    p = await _post(svc)
    a, b = slack.say("1. yes", p.thread_ts), slack.say("2. 21 days", p.thread_ts)
    await svc.inbox.record_message("C_LEASE", a, "event")
    assert await svc.handle_event(b) == "redrafted"
    v2 = await svc._open_in_thread("C_LEASE", p.thread_ts)
    assert v2.version == 2 and "1. yes" in v2.issue_body and "2. 21 days" in v2.issue_body


async def test_restart_in_the_middle_of_a_redraft_recovers(rig):
    svc, slack, _ = rig
    p = await _post(svc)
    await svc.inbox.record_message("C_LEASE", slack.say("21 days", p.thread_ts), "event")
    from datetime import datetime, timedelta, timezone
    long_ago = datetime.now(timezone.utc) - timedelta(hours=1)
    async with svc.sessionmaker() as s:
        (await s.get(LeaseProposal, p.id)).status = "redrafting"
        (await s.get(LeaseProposal, p.id)).status_at = long_ago
        await s.commit()
    assert (await svc.inbox.sweep_once())["ok"]
    assert (await svc._open_in_thread("C_LEASE", p.thread_ts)).version == 2


async def test_slack_failure_while_posting_a_new_version_keeps_the_old_one_open(rig):
    svc, slack, _ = rig
    p = await _post(svc)

    async def then_slack_breaks(p, feedback):
        slack.fail.add(("chat.postMessage", "C_LEASE"))
        return await answer_all(p, feedback)

    svc.redrafter = then_slack_breaks
    assert await svc.handle_event(slack.say("21 days", p.thread_ts)) == "redraft_error"
    assert (await svc._open_in_thread("C_LEASE", p.thread_ts)).id == p.id


def test_an_overlooked_question_stays_open():
    still, answered = sa.settle_questions(
        ["Keep F?", "14 or 21?", "Who owns it?"],
        [{"number": 2, "answer": "21"}, {"number": 9, "answer": "x"}, {"number": 1, "answer": " "}],
        ["Help article or in-app?"])
    assert still == ["Keep F?", "Who owns it?", "Help article or in-app?"]
    assert answered == [{"question": "14 or 21?", "answer": "21"}]


async def test_click_on_a_replaced_version_says_so(rig):
    svc, slack, gh = rig
    p = await _post(svc)
    await svc.handle_event(slack.say("21 days", p.thread_ts))
    assert await svc.handle_action(click(p)) == "not_pending:superseded"
    assert any("version 2" in t for t in slack.to("C_LEASE")) and gh.issues == []


def test_health_and_inbox_endpoints(monkeypatch):
    from fastapi.testclient import TestClient

    from api.main import app

    monkeypatch.setattr(settings, "slack_bot_token", "")
    client = TestClient(app)
    assert client.get("/health").json()["lease_inbox"]["ok"] is False
    monkeypatch.setattr(settings, "admin_token", "t")
    assert client.get("/admin/lease-inbox?token=wrong").status_code == 401


def test_watchdog_reads_lease_inbox_health(monkeypatch):
    import importlib.util
    import io
    import json
    from pathlib import Path

    path = Path(__file__).parents[2] / ".github/scripts/watchdog.py"
    spec = importlib.util.spec_from_file_location("watchdog", path)
    wd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wd)

    def health(value):
        def fake(req, timeout):
            if isinstance(value, Exception):
                raise value
            return io.BytesIO(json.dumps(value).encode())
        monkeypatch.setattr(wd.urllib.request, "urlopen", fake)
        return wd.collect_lease_inbox("https://api.example", attempts=2, wait_s=0)

    assert health({"lease_inbox": {"ok": True}}) == []
    assert "may not be reading" in health({"lease_inbox": {"ok": False}})[0]["detail"]
    assert "may not be reading" in health({"status": "ok"})[0]["detail"]  # the field went missing
    assert "unreachable" in health(OSError("down"))[0]["detail"]


async def test_test_alert_reports_a_failed_send(rig, monkeypatch):
    from fastapi import HTTPException

    from api import routes_lease_approval as routes

    svc, slack, _ = rig
    monkeypatch.setattr(routes, "get_service", lambda: svc)
    monkeypatch.setattr(settings, "admin_token", "t")
    assert (await routes.lease_test_alert(token="t"))["ok"]
    assert any("Test alert" in t for t in slack.to("U_CHIP"))
    slack.fail.add(("chat.postMessage", "U_CHIP"))
    with pytest.raises(HTTPException) as e:
        await routes.lease_test_alert(token="t")
    assert e.value.status_code == 502
