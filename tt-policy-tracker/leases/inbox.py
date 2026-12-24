"""Everything an approver (Jeanne) posts about leases: recorded, acted on, passed to Chip.

Why this exists: on 2026-12-24 Jeanne answered five questions as a plain channel
message and approved six seconds later. The bot only read replies inside the
proposal's thread, so the answers were dropped without a word.

The rule now is that nothing an approver posts is ever dropped silently:

1. Record. Every message, edit, file and reaction becomes a lease_inbox row
   before anything is done with it. Slack events write rows within seconds. A
   sweep every few minutes re-reads the channel, its threads and the bot's DMs
   with approvers, and adds whatever the events missed (a redeploy, a dropped
   delivery). ``key`` is unique, so the two can overlap freely.
2. Tell Chip. Every row is sent to LEASE_ALERT_CHANNEL. ``alerted_at`` is set
   only after Slack accepts it, so a failed alert is retried by the next sweep.
3. Act. ``drain`` works through rows with no ``outcome``. A crash part-way
   leaves the row open, and the next sweep picks it up.

Health is on /health (``lease_inbox``), which the GitHub watchdog reads hourly.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from config import settings
from storage.models import LeaseInbox as Row
from storage.models import LeaseProposal

logger = logging.getLogger(__name__)

SWEEP_SECONDS = 300
# /health turns red when no sweep has succeeded for this long.
SWEEP_STALE_SECONDS = 1200
PARENT_DAYS = 90  # how far back to look for threads
MESSAGE_DAYS = 14  # how far back a missed message is still picked up
# A proposal can sit in a working status this long before it counts as crashed.
# Longer than the redraft's own 10-minute timeout.
STUCK_SECONDS = 1800
MAX_PAGES = 20
OPEN = ("pending", "redrafting")
# Slack subtypes that are still a person writing something. Everything else
# (joins, topic changes, bot posts) is not a message from them.
HUMAN_SUBTYPES = {None, "", "file_share", "thread_broadcast", "me_message"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def watched(channel: str | None) -> bool:
    """The live lease channel, the test channel, and DMs with the bot."""
    return bool(channel) and (
        channel in (settings.lease_slack_channel, settings.lease_test_channel)
        or channel.startswith("D"))


class LeaseInbox:
    # Jeanne often sends an answer as several messages. Wait this long after the
    # first so they go into one redraft.
    settle_seconds = 10.0

    def __init__(self, svc):
        self.svc = svc  # LeaseApprovalService
        self._lock = asyncio.Lock()  # one drain at a time
        self._alert_lock = asyncio.Lock()
        self._names: dict[str, str] = {}
        self.started_at = time.time()
        self.last_ok_at: float | None = None
        self.last_error: str | None = None
        self.fail_streak = 0

    # ── Recording ───────────────────────────────────────────────────

    async def _insert(self, **values) -> bool:
        """True if this is a new row, False if the key was already recorded."""
        async with self.svc.sessionmaker() as s:
            if (await s.execute(select(Row.id).where(Row.key == values["key"]))).first():
                return False
            s.add(Row(**values))
            try:
                await s.commit()
            except IntegrityError:  # the event and the sweep raced
                return False
        return True

    async def record_message(self, channel: str, msg: dict, source: str,
                             baseline: bool = False) -> str | None:
        """Record one Slack message. Returns its key, or None if it isn't an approver's."""
        from leases.slack_approval import approver_ids

        user, ts = msg.get("user"), msg.get("ts")
        if (user not in approver_ids() or not ts or not watched(channel)
                or msg.get("subtype") not in HUMAN_SUBTYPES):
            return None
        text = (msg.get("text") or "").strip()
        files = [f.get("name") or "a file" for f in msg.get("files") or []]
        if files:
            text = f"{text}\n[attached: {', '.join(files)}]".strip()
        edited = (msg.get("edited") or {}).get("ts")
        key = f"m:{channel}:{ts}"
        kind = "message"
        if edited:
            async with self.svc.sessionmaker() as s:
                texts = (await s.execute(select(Row.text).where(
                    Row.channel == channel, Row.ts == ts, Row.kind.in_(("message", "edit")))
                    .order_by(Row.id))).scalars().all()
            if texts and texts[-1] == text:
                return None  # already have this wording
            if texts:
                key, kind = f"{key}:e{edited}", "edit"
        outcome = "baseline" if baseline else None
        if not baseline and msg.get("bot_id"):
            outcome = "sent_by_app"  # an app wrote it in their name: show Chip, never act on it
        elif not baseline and files and not (msg.get("text") or "").strip():
            outcome = "file_only"
        new = await self._insert(
            key=key, kind=kind, channel=channel, ts=ts, thread_ts=msg.get("thread_ts"),
            user_id=user, text=text, source=source, outcome=outcome,
            alerted_at=_now() if baseline else None)
        if new and outcome == "file_only":
            await self._reply(channel, msg.get("thread_ts") or ts,
                              "I can't open attachments. Please paste the changes as text, "
                              "and I'll put them in the draft. Chip has been told about the file.")
        return key

    async def record_reaction(self, channel: str, ts: str, user: str, name: str, source: str,
                              baseline: bool = False) -> bool:
        from leases.slack_approval import approver_ids

        if user not in approver_ids() or not watched(channel):
            return False
        return await self._insert(
            key=f"r:{channel}:{ts}:{user}:{name}", kind="reaction", channel=channel, ts=ts,
            user_id=user, text=f":{name}:", source=source,
            outcome="baseline" if baseline else "reaction",
            alerted_at=_now() if baseline else None)

    async def notice(self, text: str, *, is_test: bool = False) -> None:
        """Queue a line for Chip and try to send it now. The sweep retries it if that fails."""
        await self._insert(key=f"n:{uuid.uuid4().hex}", kind="notice", source="bot", outcome="notice",
                           text=f"🧪 TEST · {text}" if is_test else text)
        await self.flush_alerts()

    # ── Telling Chip ────────────────────────────────────────────────

    async def _name(self, user: str) -> str:
        if user not in self._names:
            name = await self.svc._user_name(user)
            if name == user:
                return user  # lookup failed; try again next time
            self._names[user] = name
        return self._names[user]

    async def _link(self, channel: str, ts: str) -> str:
        try:
            data = await self.svc.slack.call("chat.getPermalink", channel=channel, message_ts=ts)
            return data["permalink"]
        except Exception:
            return f"https://slack.com/archives/{channel}/p{ts.replace('.', '')}"

    async def _alert_text(self, row: Row) -> str:
        if row.kind == "notice":
            return row.text
        where = ("in a DM with the bot" if row.channel.startswith("D")
                 else f"in <#{row.channel}>")
        who, link = await self._name(row.user_id), await self._link(row.channel, row.ts)
        if row.kind == "reaction":
            return f"*{who}* reacted {row.text} {where}. <{link}|Open the message>"
        body = row.text if len(row.text) <= 2500 else row.text[:2500] + " …"
        quote = "\n".join(f"> {line}" for line in body.splitlines()) or "> (no text)"
        verb = "edited a message" if row.kind == "edit" else (
            "replied in a thread" if row.thread_ts and row.thread_ts != row.ts else "posted")
        return f"💬 *{who}* {verb} {where}. <{link}|Open it>\n{quote}"

    async def flush_alerts(self) -> int:
        """Send every row Chip hasn't been told about. Returns how many are still unsent."""
        from leases.slack_approval import safe_error

        unsent = 0
        async with self._alert_lock:
            async with self.svc.sessionmaker() as s:
                rows = (await s.execute(select(Row).where(Row.alerted_at.is_(None))
                                        .order_by(Row.id).limit(50))).scalars().all()
            for row in rows:
                if row.user_id != settings.lease_alert_channel:  # don't echo Chip to Chip
                    if not settings.lease_alert_channel:
                        unsent += 1
                        continue
                    try:
                        await self.svc.slack.call(
                            "chat.postMessage", channel=settings.lease_alert_channel,
                            text=await self._alert_text(row), unfurl_links=False)
                    except Exception as e:
                        unsent += 1
                        logger.error(f"lease inbox: alert for row {row.id} failed: {safe_error(e)}")
                        continue
                async with self.svc.sessionmaker() as s:
                    await s.execute(update(Row).where(Row.id == row.id).values(alerted_at=_now()))
                    await s.commit()
        return unsent

    # ── Acting on messages ──────────────────────────────────────────

    async def _unhandled(self) -> list[Row]:
        async with self.svc.sessionmaker() as s:
            rows = (await s.execute(select(Row).where(Row.outcome.is_(None)))).scalars().all()
        return sorted(rows, key=lambda r: (float(r.ts), r.id))

    async def _finish(self, row: Row, outcome: str, proposal_id: int | None = None) -> bool:
        """Close a row. True only for the caller that closed it, so notes go out once."""
        async with self.svc.sessionmaker() as s:
            res = await s.execute(update(Row).where(Row.id == row.id, Row.outcome.is_(None))
                                  .values(outcome=outcome, proposal_id=proposal_id))
            await s.commit()
            return res.rowcount == 1

    async def outcome(self, key: str) -> str | None:
        async with self.svc.sessionmaker() as s:
            return (await s.execute(select(Row.outcome).where(Row.key == key))).scalar_one_or_none()

    async def _targets(self, row: Row) -> tuple[list[LeaseProposal], bool, bool]:
        """(open proposals this message could be about, in the proposal's own thread?,
        already decided?). Loose messages only match proposals posted before them."""
        async with self.svc.sessionmaker() as s:
            if row.thread_ts:
                in_thread = (await s.execute(select(LeaseProposal).where(
                    LeaseProposal.slack_channel == row.channel,
                    LeaseProposal.thread_ts == row.thread_ts)
                    .order_by(LeaseProposal.version.desc()))).scalars().all()
                if in_thread:
                    live = [p for p in in_thread if p.status in OPEN]
                    return live[:1], True, not live
            open_ = (await s.execute(select(LeaseProposal).where(
                LeaseProposal.status.in_(OPEN))
                .order_by(LeaseProposal.version.desc()))).scalars().all()
        here = [p for p in open_ if p.slack_channel == row.channel]
        if not here and row.channel.startswith("D"):
            here = [p for p in open_ if p.slack_channel == settings.lease_slack_channel]
        newest: dict[str, LeaseProposal] = {}
        for p in here:
            if p.thread_ts and float(p.thread_ts) < float(row.ts):
                newest.setdefault(p.thread_ts, p)
        return list(newest.values()), False, False

    async def unread_for(self, proposal: LeaseProposal) -> list[Row]:
        """Messages about this proposal that haven't been worked into it yet."""
        from leases.slack_approval import is_approval_text

        out = []
        for row in await self._unhandled():
            if is_approval_text(row.text):
                continue
            targets, _, _ = await self._targets(row)
            if len(targets) == 1 and targets[0].thread_ts == proposal.thread_ts:
                out.append(row)
        return out

    async def _reply(self, channel: str, thread_ts: str, text: str) -> None:
        from leases.slack_approval import safe_error

        try:
            await self.svc.slack.call("chat.postMessage", channel=channel, thread_ts=thread_ts,
                                      text=text, unfurl_links=False)
        except Exception as e:
            logger.error(f"lease inbox: reply failed: {safe_error(e)}")

    async def drain(self) -> None:
        """Work through everything not yet handled, oldest first."""
        async with self._lock:
            for _ in range(100):  # a bound, not a target: each pass closes at least one row
                rows = await self._unhandled()
                if not rows or not await self._handle(rows[0]):
                    return
            logger.error("lease inbox: drain stopped after 100 passes")

    async def _handle(self, row: Row) -> bool:
        """Handle one row (plus others for the same draft). False = stop, retry next sweep."""
        from leases.slack_approval import is_approval_text

        targets, own_thread, decided = await self._targets(row)
        where = row.thread_ts or row.ts
        if not targets:
            return await self._finish(row, "after_decision" if decided else "no_open_proposal")
        if len(targets) > 1:
            if await self._finish(row, "which_proposal"):
                links = "\n".join([f"• <{await self._link(p.slack_channel, p.slack_ts)}|"
                                   f"{p.state} lease changes>" for p in targets])
                await self._reply(row.channel, where, (
                    f"More than one proposal is open, so I haven't used this yet. "
                    f"Please reply in the thread of the one you mean:\n{links}"))
                await self.notice("⚠️ That message could be about any of "
                                  f"{', '.join(p.state for p in targets)}, so the bot asked which "
                                  "one and has not used it.")
            return True
        p = targets[0]

        if is_approval_text(row.text):
            # Only a plain reply in the proposal's own thread approves, and only the
            # version that was there when it was written.
            if own_thread and row.kind == "message" and float(p.slack_ts) < float(row.ts):
                result = await self.svc.approve(p.id, row.user_id, via="reply")
                return await self._finish(row, result, p.id)
            if await self._finish(row, "approval_not_taken", p.id):
                link = await self._link(p.slack_channel, p.slack_ts)
                await self._reply(row.channel, where, (
                    f"To approve {p.state}, please press ✅ Approve on "
                    f"<{link}|version {p.version}>. Nothing has been created yet."))
                await self.notice(f"⚠️ {p.state}: that read like an approval but wasn't on the "
                                  "current version, so nothing was created. The bot asked for the "
                                  "Approve button.", is_test=p.is_test)
            return True

        if self.settle_seconds:
            await asyncio.sleep(self.settle_seconds)
        batch = await self.unread_for(p)
        if not batch:
            return True  # another process took it
        result = await self.svc.request_changes(
            p.id, row.user_id, "\n\n".join(
                f"(Edit of an earlier message) {r.text}" if r.kind == "edit" else r.text
                for r in batch), loose=not own_thread)
        if result.startswith("not_pending"):
            return False  # being redrafted elsewhere, or stuck; the sweep comes back to it
        for r in batch:
            await self._finish(r, result, p.id)
        if result == "redrafted" and not own_thread:
            new = await self.svc._open_in_thread(p.slack_channel, p.thread_ts)
            if new:
                link = await self._link(new.slack_channel, new.slack_ts)
                await self._reply(row.channel, where, (
                    f"Thanks. I put this in the {p.state} draft: <{link}|version {new.version}>."))
        await self.svc.resume_held(p.id)
        return True

    # ── The sweep ───────────────────────────────────────────────────

    async def _pages(self, method: str, **params) -> list[dict]:
        out: list[dict] = []
        cursor = None
        for _ in range(MAX_PAGES):
            data = await self.svc.slack.call(method, limit=200,
                                             **params, **({"cursor": cursor} if cursor else {}))
            out += data.get("messages") or []
            cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return out
        raise RuntimeError(f"{method}: more than {MAX_PAGES} pages")

    async def sync(self, channel: str) -> list[tuple[str, str, str]]:
        """Read the channel and its threads; record whatever is missing.
        Returns new reactions as (ts, user, name)."""
        now = time.time()
        cutoff = now - MESSAGE_DAYS * 86400
        marker = f"baseline:{channel}"
        async with self.svc.sessionmaker() as s:
            baseline = not (await s.execute(select(Row.id).where(Row.key == marker))).first()
            threads = set((await s.execute(select(LeaseProposal.thread_ts).where(
                LeaseProposal.slack_channel == channel, LeaseProposal.status.in_(OPEN),
                LeaseProposal.thread_ts.is_not(None)))).scalars().all())
        found = {m["ts"]: m for m in await self._pages(
            "conversations.history", channel=channel,
            oldest=f"{now - PARENT_DAYS * 86400:.6f}") if m.get("ts")}
        threads |= {m["ts"] for m in found.values() if float(m.get("latest_reply") or 0) >= cutoff}
        for parent in sorted(threads):
            for m in await self._pages("conversations.replies", channel=channel, ts=parent):
                if m.get("ts"):
                    found[m["ts"]] = m
        new_reactions = []
        for ts in sorted(found, key=float):
            m = found[ts]
            touched = max(float(ts), float((m.get("edited") or {}).get("ts") or 0))
            if touched >= cutoff:
                await self.record_message(channel, m, "sweep", baseline=baseline)
            for r in m.get("reactions") or []:
                for user in r.get("users") or []:
                    if await self.record_reaction(channel, ts, user, r.get("name", ""), "sweep",
                                                  baseline=baseline) and not baseline:
                        new_reactions.append((ts, user, r.get("name", "")))
        if baseline:
            # First ever read: what's already there is history, not news.
            await self._insert(key=marker, kind="marker", source="sweep", outcome="marker",
                               text=f"{len(found)} messages read", alerted_at=_now())
        return new_reactions

    async def _recover_stuck(self) -> None:
        """Reopen proposals left in a working status by a restart."""
        limit = _now() - timedelta(seconds=STUCK_SECONDS)
        async with self.svc.sessionmaker() as s:
            rows = (await s.execute(select(LeaseProposal).where(
                LeaseProposal.status.in_(("redrafting", "creating", "posting"))))).scalars().all()
            superseded = set((await s.execute(select(LeaseProposal.parent_id).where(
                LeaseProposal.parent_id.is_not(None),
                LeaseProposal.status.not_in(("posting", "post_failed"))))).scalars().all())
        for p in rows:
            if _aware(p.status_at or p.created_at) > limit:
                continue
            if p.status == "redrafting":
                await self.svc._claim(p.id, "redrafting",
                                      "superseded" if p.id in superseded else "pending")
            elif p.status == "posting":
                if await self.svc._claim(p.id, "posting", "post_failed") and not p.parent_id:
                    await self.notice(f"⚠️ {p.state}: a restart interrupted posting proposal "
                                      f"{p.id}. It needs to be posted again.", is_test=p.is_test)
            elif await self.svc._claim(p.id, "creating", "create_unknown"):
                # Retrying could make a second issue, so a person has to look.
                await self.notice(f"🔴 {p.state}: a restart interrupted creating the GitHub issue "
                                  f"for proposal {p.id}. Check whether *{p.title}* exists before "
                                  "doing anything else.", is_test=p.is_test)

    async def sweep(self) -> dict:
        """Catch up on everything. Raises if the lease channel can't be read."""
        from leases.slack_approval import APPROVE_REACTIONS, approver_ids

        dm_errors = 0
        channels = [settings.lease_slack_channel]
        for user in sorted(approver_ids()):
            try:
                data = await self.svc.slack.call("conversations.open", users=user)
                channels.append(data["channel"]["id"])
            except Exception:
                dm_errors += 1
        for channel in channels:
            for ts, user, name in await self.sync(channel):
                p = await self.svc._by_message(channel, ts)
                if p and name in APPROVE_REACTIONS:
                    await self.svc.approve(p.id, user, via="reaction")
        await self._recover_stuck()
        async with self.svc.sessionmaker() as s:
            held = (await s.execute(select(LeaseProposal).where(
                LeaseProposal.status == "pending"))).scalars().all()
        # Before the drain, so Chip hears about a message even if a redraft hangs.
        await self.flush_alerts()
        await self.drain()
        for p in held:
            if p.held_approval:
                await self.svc.resume_held(p.id)
        return {"channels_read": len(channels), "dm_errors": dm_errors,
                "alerts_unsent": await self.flush_alerts()}

    async def sweep_once(self) -> dict:
        """One sweep with its result recorded for /health."""
        from leases.slack_approval import safe_error

        try:
            await self.flush_alerts()  # first, so a failed read can't hold back an alert
            result = await self.sweep()
            if result["alerts_unsent"]:
                raise RuntimeError(f"{result['alerts_unsent']} alerts to Chip could not be sent")
        except Exception as e:
            self.fail_streak += 1
            self.last_error = f"{type(e).__name__}: {safe_error(e, 200)}"
            logger.error(f"lease inbox sweep failed ({self.fail_streak}x): {self.last_error}")
            if self.fail_streak == 3:
                try:
                    await self.notice("🔴 The check that catches Jeanne's missed messages has "
                                      f"failed 3 times in a row: {self.last_error}")
                except Exception:  # the database may be what's down; /health still says so
                    pass
            return {"ok": False, "error": self.last_error}
        self.last_ok_at, self.last_error, self.fail_streak = time.time(), None, 0
        return {"ok": True, **result}

    async def run_forever(self) -> None:
        while True:
            await self.sweep_once()
            await asyncio.sleep(SWEEP_SECONDS)

    def health(self) -> dict:
        since = time.time() - (self.last_ok_at or self.started_at)
        return {"ok": since < SWEEP_STALE_SECONDS,
                "last_sweep_at": (datetime.fromtimestamp(self.last_ok_at, timezone.utc)
                                  .isoformat(timespec="seconds") if self.last_ok_at else None),
                "failed_sweeps_in_a_row": self.fail_streak}

    async def recent(self, limit: int = 50) -> list[dict]:
        async with self.svc.sessionmaker() as s:
            rows = (await s.execute(select(Row).where(Row.kind != "marker")
                                    .order_by(Row.id.desc()).limit(min(limit, 200)))).scalars().all()
        return [{"kind": r.kind, "channel": r.channel, "ts": r.ts, "thread_ts": r.thread_ts,
                 "user": r.user_id, "text": r.text, "seen_by": r.source, "outcome": r.outcome,
                 "proposal_id": r.proposal_id,
                 "recorded_at": r.created_at.isoformat() if r.created_at else None,
                 "chip_told_at": r.alerted_at.isoformat() if r.alerted_at else None} for r in rows]
