"""Lease-change proposals: post to Slack, Jeanne approves, a GitHub issue is made.

How it works
------------
1. A proposal (one state's batch of lease changes, plus any questions for
   Jeanne) is created through POST /api/lease-proposals. It is posted to Slack:
   a short summary with Approve / Request changes buttons, and the full issue
   draft as the first reply in its thread.
2. Only Slack users in LEASE_APPROVER_IDS count. Any one of these approves:
   the Approve button, a ✅ / ✔️ / ☑️ reaction on the summary post, or a thread
   reply that is just "approved" (or "approve", "lgtm", "looks good", "ship it").
3. Any other thread reply from an approver is a change request or an answer to
   a question: Claude rewrites the draft with it and posts the new version in
   the same thread, with its own buttons. The old version is marked replaced.
4. Approval creates the issue in LEASE_ISSUE_REPO with LEASE_ISSUE_LABELS, adds
   it to the LEASE_ISSUE_PROJECT board, and posts the link in the thread.
   While LEASE_ISSUE_DRY_RUN is true (the default) it only says what it would
   have created. Test proposals always go to LEASE_TEST_ISSUE_REPO.

Every state change is a compare-and-set on lease_proposal.status, so a Slack
retry, or a click plus a reaction, can never make two issues.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config import settings
from storage.models import LeaseProposal

logger = logging.getLogger(__name__)

APPROVE_ACTION = "lease_approve"
CHANGES_ACTION = "lease_request_changes"
APPROVE_REACTIONS = {"white_check_mark", "heavy_check_mark", "ballot_box_with_check"}
_APPROVE_TEXT = re.compile(
    r"^\s*(approved?|approve it|lgtm|looks good( to me)?|ship it)\s*[.!]*\s*"
    r"(:white_check_mark:|:heavy_check_mark:|✅|✔️|👍)?\s*$",
    re.IGNORECASE,
)
SLACK_SECTION_LIMIT = 2900  # Slack's section text cap is 3000 chars
SLACK_API = "https://slack.com/api"
GITHUB_API = "https://api.github.com"


# ── Settings helpers ────────────────────────────────────────────────


def approver_ids() -> set[str]:
    return {u.strip() for u in settings.lease_approver_ids.split(",") if u.strip()}


def issue_labels() -> list[str]:
    return [lbl.strip() for lbl in settings.lease_issue_labels.split(",") if lbl.strip()]


def target_repo(proposal: LeaseProposal) -> str:
    return settings.lease_test_issue_repo if proposal.is_test else settings.lease_issue_repo


def is_approval_text(text: str) -> bool:
    return bool(_APPROVE_TEXT.match(text or ""))


def verify_slack_signature(
    signing_secret: str, timestamp: str | None, signature: str | None, body: bytes,
    now: float | None = None,
) -> bool:
    """Slack's v0 request signature, with a 5-minute replay window."""
    if not signing_secret or not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs((now or time.time()) - ts) > 60 * 5:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(signing_secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


# ── Slack message building (pure) ───────────────────────────────────


def _chunks(text: str, limit: int = SLACK_SECTION_LIMIT) -> list[str]:
    """Split text on line breaks into pieces Slack will accept."""
    out: list[str] = []
    cur = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) > limit:
            out.append(cur)
            cur = ""
        cur += line
    if cur.strip():
        out.append(cur)
    return out


def md_to_mrkdwn(text: str) -> str:
    """Enough GitHub markdown -> Slack mrkdwn for a readable draft."""
    text = re.sub(r"^#{1,6}\s*(.+)$", r"*\1*", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"<\2|\1>", text)
    text = re.sub(r"^(\s*)[-*] ", r"\1• ", text, flags=re.MULTILINE)
    return text


def proposal_blocks(p: LeaseProposal, approvers: set[str]) -> list[dict]:
    """The summary post: what changes, any questions, and the buttons."""
    prefix = "🧪 TEST · " if p.is_test else ""
    version = f" (version {p.version})" if p.version > 1 else ""
    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text",
                                    "text": f"{prefix}{p.state} lease changes{version}"[:150]}},
    ]
    for piece in _chunks(md_to_mrkdwn(p.summary)):
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": piece}})
    if p.questions:
        qs = "\n".join(f"{i}. {q}" for i, q in enumerate(p.questions, 1))
        for piece in _chunks(f"*Questions for you*\n{qs}"):
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": piece}})
    blocks.append({"type": "actions", "block_id": f"lease_{p.id}", "elements": [
        {"type": "button", "action_id": APPROVE_ACTION, "value": str(p.id), "style": "primary",
         "text": {"type": "plain_text", "text": "✅ Approve: create the issue"},
         "confirm": {"title": {"type": "plain_text", "text": "Create the GitHub issue?"},
                     "text": {"type": "mrkdwn",
                              "text": "The devs will see it on the Leasing Team board."},
                     "confirm": {"type": "plain_text", "text": "Approve"},
                     "deny": {"type": "plain_text", "text": "Not yet"}}},
        {"type": "button", "action_id": CHANGES_ACTION, "value": str(p.id),
         "text": {"type": "plain_text", "text": "✏️ Request changes"}},
    ]})
    who = " or ".join(f"<@{u}>" for u in sorted(approvers)) or "nobody yet (LEASE_APPROVER_IDS is empty)"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": (
        f"Full draft is in the thread. Approve with the button, a ✅ reaction or a reply "
        f"saying \"approved\". Reply with any change or answer and I'll redraft. "
        f"Only {who} can approve.")}]})
    return blocks


def closed_blocks(p: LeaseProposal, note: str) -> list[dict]:
    """The summary post after it's decided: same text, buttons replaced by a note."""
    blocks = [b for b in proposal_blocks(p, set()) if b["type"] not in ("actions", "context")]
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": note}]})
    return blocks


def draft_reply_chunks(p: LeaseProposal) -> list[str]:
    return _chunks(f"*Full draft of the GitHub issue*: {p.title}\n\n{md_to_mrkdwn(p.issue_body)}")


def issue_body_with_footer(p: LeaseProposal, permalink: str | None,
                           approver_name: str = "Jeanne") -> str:
    when = (p.approved_at or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    where = f"[in Slack]({permalink})" if permalink else "in Slack"
    body = p.issue_body.rstrip()
    if p.questions:
        body += "\n\n## Open questions at approval\n" + "\n".join(f"- {q}" for q in p.questions)
    return (f"{body}\n\n---\nApproved by {approver_name} {where} on {when} "
            f"(version {p.version}). Drafted by Jeanne Machine.\n"
            f"<!-- lease-proposal:{p.id} -->\n")


# ── Slack + GitHub clients (thin, so tests can fake them) ───────────


class SlackClient:
    def __init__(self, token: str):
        self.token = token

    async def call(self, method: str, **payload: Any) -> dict:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.post(f"{SLACK_API}/{method}", json=payload,
                                  headers={"Authorization": f"Bearer {self.token}"})
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"Slack {method} failed: {data.get('error')}")
        return data


# ── Safe error text ─────────────────────────────────────────────────
# Error text ends up in Slack thread notes, lease_proposal.last_error, logs and
# the setup check. It is built from status codes and fixed hints only, never
# from response bodies, and is scrubbed once more before it leaves the process.

_SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*-----.*?(-----END [A-Z ]*-----|$)", re.DOTALL),
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})"),
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"),  # JWT
    re.compile(r"\bxox[a-z]-[A-Za-z0-9-]+"),  # Slack tokens
    re.compile(r"(?i)\b(bearer|token)\s+[A-Za-z0-9._~+/=-]{8,}"),
]


def _configured_secrets() -> list[str]:
    vals = [settings.lease_github_token, settings.slack_bot_token,
            settings.slack_signing_secret, settings.anthropic_api_key]
    key = normalize_private_key(settings.lease_github_app_private_key)
    vals += [line for line in key.splitlines() if len(line) >= 16]
    return [v for v in vals if v and len(v) >= 8]


def safe_error(e: BaseException | str, limit: int = 300) -> str:
    """Exception text with tokens, keys and JWTs removed, then truncated."""
    text = str(e)
    for secret in _configured_secrets():
        text = text.replace(secret, "[redacted]")
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[redacted]", text)
    return text[:limit]


_HTTP_HINTS = {
    401: "bad or expired credentials",
    403: "forbidden: missing permission, org approval, or rate limit",
    404: "not found, or these credentials can't see it",
    422: "rejected as invalid (for example a label that doesn't exist)",
}


def github_http_error(what: str, r: httpx.Response, extra_hint: str = "") -> RuntimeError:
    """Status code, a fixed hint and GitHub's request id. Never the response body."""
    code = r.status_code
    hint = _HTTP_HINTS.get(code) or ("GitHub server error" if code >= 500 else "unexpected response")
    req = re.sub(r"[^A-Za-z0-9:]", "", r.headers.get("x-github-request-id", ""))[:64]
    return RuntimeError(f"{what}: HTTP {code} ({hint}{extra_hint})"
                        f"{f' [GitHub request {req}]' if req else ''}")


def graphql_error_types(errors: Any) -> str:
    """Just the error type codes (NOT_FOUND, FORBIDDEN, ...), never the messages."""
    types = set()
    for err in errors if isinstance(errors, list) else []:
        t = err.get("type") if isinstance(err, dict) else None
        types.add(re.sub(r"[^A-Z_]", "", str(t))[:40] if t else "ERROR")
    return ", ".join(sorted(types)) or "unknown"


class StaticToken:
    """A fixed token (fine-grained personal token)."""

    kind = "token"

    def __init__(self, token: str):
        self._token = token

    async def token(self) -> str:
        return self._token

    def invalidate(self) -> None:  # a fixed token can't be refreshed
        pass


def normalize_private_key(pem: str) -> str:
    """Railway values often arrive with literal \\n instead of line breaks."""
    pem = (pem or "").strip().strip('"').strip("'")
    if "\\n" in pem and "\n" not in pem:
        pem = pem.replace("\\n", "\n")
    return pem


class GitHubAppAuth:
    """GitHub App installation tokens: sign a JWT with the app's private key,
    swap it for a 1-hour installation token, and refresh it 5 minutes early.
    The token is kept in memory only and never logged."""

    kind = "app"
    REFRESH_MARGIN = 300  # seconds before expiry to mint a new token
    JWT_LIFETIME = 540  # GitHub allows at most 10 minutes

    def __init__(self, app_id: str, installation_id: str, private_key: str, *,
                 api: str = GITHUB_API, clock=time.time,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.app_id = str(app_id).strip()
        self.installation_id = str(installation_id).strip()
        self._private_key = normalize_private_key(private_key)
        self.api = api
        self.clock = clock
        self._transport = transport
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    def app_jwt(self) -> str:
        """A 9-minute app JWT. Errors are RuntimeErrors that never contain key text,
        because approve() copies error messages into Slack and last_error."""
        try:
            import jwt  # PyJWT[crypto]
        except ImportError:
            raise RuntimeError("GitHub App sign-in needs PyJWT[crypto], which is not "
                               "installed") from None
        now = int(self.clock())
        # iat 60s in the past absorbs clock drift, as GitHub recommends.
        claims = {"iat": now - 60, "exp": now + self.JWT_LIFETIME, "iss": self.app_id}
        try:
            return jwt.encode(claims, self._private_key, algorithm="RS256")
        except (jwt.PyJWTError, ValueError, TypeError) as e:
            raise RuntimeError("LEASE_GITHUB_APP_PRIVATE_KEY can't sign an RS256 JWT "
                               f"({type(e).__name__})") from None

    def key_error(self) -> str | None:
        """None if the private key can sign; otherwise a short reason (no key text)."""
        try:
            self.app_jwt()
            return None
        except RuntimeError as e:
            return str(e)

    def _fresh(self) -> bool:
        return bool(self._token) and self.clock() < self._expires_at - self.REFRESH_MARGIN

    async def token(self) -> str:
        if self._fresh():
            return self._token  # type: ignore[return-value]
        async with self._lock:
            if self._fresh():  # another caller refreshed while we waited
                return self._token  # type: ignore[return-value]
            headers = {"Authorization": f"Bearer {self.app_jwt()}",
                       "Accept": "application/vnd.github+json",
                       "X-GitHub-Api-Version": "2022-11-28"}
            url = f"{self.api}/app/installations/{self.installation_id}/access_tokens"
            async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
                r = await client.post(url, headers=headers)
            if r.status_code >= 300:
                raise github_http_error("GitHub App token request failed", r)
            try:
                data = r.json()
                token = data["token"]
                expires_at = datetime.fromisoformat(data["expires_at"]).timestamp()
            except (ValueError, KeyError, TypeError):
                raise RuntimeError("GitHub App token response had no token/expires_at") from None
            self._token, self._expires_at = token, expires_at
            return token

    def invalidate(self) -> None:
        self._token = None
        self._expires_at = 0.0


class GitHubClient:
    """Issues + Projects calls. Auth is a fixed token or a GitHub App;
    `GitHubClient("tok")` keeps working as before."""

    def __init__(self, token: str | None = None, *, auth: StaticToken | GitHubAppAuth | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.auth = auth or StaticToken(token or "")
        self._transport = transport

    @property
    def kind(self) -> str:
        return self.auth.kind

    async def _headers(self) -> dict:
        return {"Authorization": f"Bearer {await self.auth.token()}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

    async def _post(self, client: httpx.AsyncClient, url: str, payload: dict) -> httpx.Response:
        """POST; on a 401 drop the cached app token and try once more.
        A 401 means nothing was created, so the retry can't make a duplicate."""
        r = await client.post(url, headers=await self._headers(), json=payload)
        if r.status_code == 401 and self.auth.kind == "app":
            self.auth.invalidate()
            r = await client.post(url, headers=await self._headers(), json=payload)
        return r

    async def create_issue(self, repo: str, title: str, body: str, labels: list[str]) -> dict:
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            r = await self._post(client, f"{GITHUB_API}/repos/{repo}/issues",
                                 {"title": title, "body": body, "labels": labels})
        if r.status_code >= 300:
            hint = ""
            if r.status_code == 404 and self.auth.kind == "app":
                hint = "; is the GitHub App installed on this repo?"
            raise github_http_error(f"GitHub issue create in {repo} failed", r, hint)
        return r.json()

    async def add_to_project(self, project: str, issue_node_id: str) -> None:
        org, _, number = project.partition("/")
        q = ("query($org:String!,$n:Int!){organization(login:$org){projectV2(number:$n){id}}}")
        m = ("mutation($p:ID!,$c:ID!){addProjectV2ItemById(input:{projectId:$p,contentId:$c})"
             "{item{id}}}")
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            r = await self._post(client, f"{GITHUB_API}/graphql",
                                 {"query": q, "variables": {"org": org, "n": int(number)}})
            if r.status_code >= 300:
                raise github_http_error(f"project {project} lookup failed", r)
            data = r.json()
            pid = (((data.get("data") or {}).get("organization") or {}).get("projectV2") or {}).get("id")
            if not pid:
                raise RuntimeError(f"project {project} not found or not visible "
                                   f"(GraphQL: {graphql_error_types(data.get('errors'))})")
            r = await self._post(client, f"{GITHUB_API}/graphql",
                                 {"query": m, "variables": {"p": pid, "c": issue_node_id}})
            if r.status_code >= 300:
                raise github_http_error("add to project failed", r)
            data = r.json()
            if data.get("errors"):
                raise RuntimeError("add to project failed "
                                   f"(GraphQL: {graphql_error_types(data['errors'])})")

    async def installation_repos(self) -> list[str]:
        """Repos a GitHub App installation can reach (read-only; for the setup check)."""
        async with httpx.AsyncClient(timeout=30.0, transport=self._transport) as client:
            r = await client.get(f"{GITHUB_API}/installation/repositories?per_page=100",
                                 headers=await self._headers())
        if r.status_code >= 300:
            raise github_http_error("listing the app's repos failed", r)
        return [repo["full_name"] for repo in r.json().get("repositories", [])]


_APP_SETTINGS = {
    "LEASE_GITHUB_APP_ID": "lease_github_app_id",
    "LEASE_GITHUB_APP_INSTALLATION_ID": "lease_github_app_installation_id",
    "LEASE_GITHUB_APP_PRIVATE_KEY": "lease_github_app_private_key",
}


def github_app_missing() -> list[str]:
    """Which of the three app settings are empty (all three = app not in use)."""
    return [env for env, attr in _APP_SETTINGS.items() if not getattr(settings, attr).strip()]


def build_github_clients() -> tuple[GitHubClient | None, GitHubClient | None]:
    """(live, test) clients.

    Live issues (LEASE_ISSUE_REPO) use the GitHub App when all three app
    settings are set, else LEASE_GITHUB_TOKEN. Test issues
    (LEASE_TEST_ISSUE_REPO) use LEASE_GITHUB_TOKEN when it is set, because the
    app is installed on turbotenant/main only; else they fall back to the live
    client. None means no credentials: approvals behave like a dry run.
    """
    token = GitHubClient(settings.lease_github_token) if settings.lease_github_token else None
    app = None
    missing = github_app_missing()
    if not missing:
        app = GitHubClient(auth=GitHubAppAuth(settings.lease_github_app_id,
                                              settings.lease_github_app_installation_id,
                                              settings.lease_github_app_private_key))
    elif len(missing) < len(_APP_SETTINGS):
        logger.warning("GitHub App partly configured, not used; missing %s", ", ".join(missing))
    live = app or token
    test = token or live
    return live, test


# ── The service ─────────────────────────────────────────────────────


class LeaseApprovalService:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession],
                 slack: SlackClient, github: GitHubClient | None, redrafter=None,
                 *, github_test: GitHubClient | None = None):
        self.sessionmaker = sessionmaker
        self.slack = slack
        self.github = github
        # Test proposals go to LEASE_TEST_ISSUE_REPO, which may need other credentials.
        self.github_test = github_test if github_test is not None else github
        self.redrafter = redrafter or redraft_with_claude
        self._seen_events: dict[str, float] = {}

    # -- storage helpers

    async def _get(self, proposal_id: int) -> LeaseProposal | None:
        async with self.sessionmaker() as s:
            return await s.get(LeaseProposal, proposal_id)

    async def _by_message(self, channel: str, ts: str) -> LeaseProposal | None:
        async with self.sessionmaker() as s:
            return (await s.execute(select(LeaseProposal).where(
                LeaseProposal.slack_channel == channel, LeaseProposal.slack_ts == ts))).scalar_one_or_none()

    async def _open_in_thread(self, channel: str, thread_ts: str) -> LeaseProposal | None:
        """The newest version in a thread that is still waiting (pending)."""
        async with self.sessionmaker() as s:
            return (await s.execute(
                select(LeaseProposal).where(LeaseProposal.slack_channel == channel,
                                            LeaseProposal.thread_ts == thread_ts,
                                            LeaseProposal.status == "pending")
                .order_by(LeaseProposal.version.desc()).limit(1))).scalar_one_or_none()

    async def _claim(self, proposal_id: int, from_status: str, to_status: str, **values) -> bool:
        """Atomic compare-and-set. True only for the one caller that wins."""
        async with self.sessionmaker() as s:
            res = await s.execute(update(LeaseProposal)
                                  .where(LeaseProposal.id == proposal_id,
                                         LeaseProposal.status == from_status)
                                  .values(status=to_status, **values))
            await s.commit()
            return res.rowcount == 1

    async def _set(self, proposal_id: int, **values) -> None:
        async with self.sessionmaker() as s:
            await s.execute(update(LeaseProposal).where(LeaseProposal.id == proposal_id).values(**values))
            await s.commit()

    def seen(self, event_id: str | None) -> bool:
        """Drop Slack's retries of an event we already took."""
        if not event_id:
            return False
        now = time.time()
        for k in [k for k, t in self._seen_events.items() if now - t > 3600]:
            del self._seen_events[k]
        if event_id in self._seen_events:
            return True
        self._seen_events[event_id] = now
        return False

    # -- posting

    async def create_and_post(self, *, state: str, title: str, summary: str, issue_body: str,
                              questions: list[str] | None, channel: str, is_test: bool,
                              thread_ts: str | None = None, version: int = 1,
                              parent_id: int | None = None) -> LeaseProposal:
        async with self.sessionmaker() as s:
            p = LeaseProposal(state=state, title=title, summary=summary, issue_body=issue_body,
                              questions=questions or [], status="posting", version=version,
                              parent_id=parent_id, is_test=is_test, slack_channel=channel)
            s.add(p)
            await s.commit()
            await s.refresh(p)
        try:
            msg = await self.slack.call(
                "chat.postMessage", channel=channel, thread_ts=thread_ts,
                text=f"{'TEST: ' if is_test else ''}{state} lease changes ready for approval",
                blocks=proposal_blocks(p, approver_ids()), unfurl_links=False)
            real_channel, ts = msg["channel"], msg["ts"]
            root = thread_ts or ts
            for piece in draft_reply_chunks(p):
                await self.slack.call("chat.postMessage", channel=real_channel, thread_ts=root,
                                      text=piece, unfurl_links=False)
        except Exception as e:
            await self._set(p.id, status="post_failed", last_error=safe_error(e, 500))
            raise
        await self._set(p.id, status="pending", slack_channel=real_channel, slack_ts=ts,
                        thread_ts=root)
        return await self._get(p.id)

    async def _thread_note(self, p: LeaseProposal, text: str) -> None:
        try:
            await self.slack.call("chat.postMessage", channel=p.slack_channel,
                                  thread_ts=p.thread_ts, text=text, unfurl_links=False)
        except Exception as e:
            logger.error(f"lease proposal {p.id}: thread note failed: {safe_error(e)}")

    async def _close_post(self, p: LeaseProposal, note: str) -> None:
        try:
            await self.slack.call("chat.update", channel=p.slack_channel, ts=p.slack_ts,
                                  text=f"{p.state} lease changes: {note}",
                                  blocks=closed_blocks(p, note))
        except Exception as e:
            logger.error(f"lease proposal {p.id}: closing the post failed: {safe_error(e)}")

    async def _user_name(self, user: str) -> str:
        try:
            data = await self.slack.call("users.info", user=user)
            prof = (data.get("user") or {}).get("profile") or {}
            return prof.get("real_name") or prof.get("display_name") or user
        except Exception:
            return user

    async def _permalink(self, p: LeaseProposal) -> str | None:
        try:
            data = await self.slack.call("chat.getPermalink", channel=p.slack_channel,
                                         message_ts=p.slack_ts)
            return data.get("permalink")
        except Exception:
            return None

    # -- approval

    async def approve(self, proposal_id: int, user: str, via: str) -> str:
        """Approve a pending proposal. Returns what happened, for logs and tests."""
        if user not in approver_ids():
            return "not_approver"
        now = datetime.now(timezone.utc)
        if not await self._claim(proposal_id, "pending", "creating",
                                 approved_by=user, approved_at=now, approved_via=via):
            p = await self._get(proposal_id)
            return f"not_pending:{p.status if p else 'missing'}"
        p = await self._get(proposal_id)
        repo = target_repo(p)
        labels = ["lease-approval-test"] if p.is_test else issue_labels()
        project = settings.lease_issue_project if not p.is_test else ""
        body = issue_body_with_footer(p, await self._permalink(p), await self._user_name(user))

        github = self.github_test if p.is_test else self.github
        if settings.lease_issue_dry_run or github is None:
            await self._set(p.id, status="dry_run")
            note = f"✅ Approved by <@{user}> (dry run: no issue created)"
            await self._close_post(p, note)
            how = ("Turn this on with LEASE_ISSUE_DRY_RUN=false on Railway."
                   if settings.lease_issue_dry_run else
                   "No GitHub credentials are set (GitHub App or LEASE_GITHUB_TOKEN).")
            await self._thread_note(p, (
                f"{note}.\nWould have created *{p.title}* in `{repo}` with labels "
                f"{', '.join(f'`{lbl}`' for lbl in labels) or 'none'}"
                f"{f' on board `{project}`' if project else ''}. {how}"))
            return "dry_run"

        try:
            issue = await github.create_issue(repo, p.title, body, labels)
        except Exception as e:
            await self._set(p.id, status="pending", last_error=safe_error(e, 500),
                            approved_by=None, approved_at=None, approved_via=None)
            await self._thread_note(p, (
                f"⚠️ Approved by <@{user}>, but the GitHub issue could not be created: "
                f"{safe_error(e)}\nNothing was made. Approve again to retry."))
            return "github_error"

        url = issue.get("html_url")
        await self._set(p.id, status="issue_created", issue_url=url, last_error=None)
        board_note = ""
        if project:
            try:
                await github.add_to_project(project, issue["node_id"])
                board_note = f" It's on board `{project}`."
            except Exception as e:
                await self._set(p.id, last_error=f"project: {safe_error(e, 400)}")
                board_note = (f" ⚠️ It could not be added to board `{project}` ({safe_error(e, 200)}); "
                              f"add it from the issue's Projects menu.")
        note = f"✅ Approved by <@{user}> → <{url}|issue #{issue.get('number')}>"
        await self._close_post(p, note)
        await self._thread_note(p, f"{note}.{board_note}")
        return "issue_created"

    # -- changes

    async def request_changes(self, proposal_id: int, user: str, feedback: str) -> str:
        if user not in approver_ids():
            return "not_approver"
        if not await self._claim(proposal_id, "pending", "redrafting"):
            p = await self._get(proposal_id)
            return f"not_pending:{p.status if p else 'missing'}"
        p = await self._get(proposal_id)
        await self._thread_note(p, "✏️ Got it. Redrafting with your note; the new version will "
                                   "show up here in a minute or two.")
        try:
            new = await self.redrafter(p, feedback)
        except Exception as e:
            await self._set(p.id, status="pending", last_error=f"redraft: {safe_error(e, 400)}")
            await self._thread_note(p, f"⚠️ The redraft failed ({safe_error(e, 200)}). This version "
                                       f"is still open; reply again or approve it as is.")
            return "redraft_error"
        await self._set(p.id, status="superseded")
        await self._close_post(p, f"Replaced by version {p.version + 1} below, after <@{user}>'s note.")
        await self.create_and_post(
            state=p.state, title=new.get("title") or p.title, summary=new["summary"],
            issue_body=new["issue_body"], questions=new.get("questions") or [],
            channel=p.slack_channel, is_test=p.is_test, thread_ts=p.thread_ts,
            version=p.version + 1, parent_id=p.id)
        return "redrafted"

    # -- Slack inputs

    async def handle_event(self, event: dict) -> str:
        etype = event.get("type")
        if etype == "reaction_added":
            item = event.get("item") or {}
            if event.get("reaction") not in APPROVE_REACTIONS or item.get("type") != "message":
                return "ignored"
            p = await self._by_message(item.get("channel"), item.get("ts"))
            if not p:
                return "ignored"
            return await self.approve(p.id, event.get("user"), via="reaction")
        if etype == "message":
            if event.get("bot_id") or event.get("subtype"):
                return "ignored"
            thread_ts = event.get("thread_ts")
            if not thread_ts or event.get("user") not in approver_ids():
                return "ignored"
            p = await self._open_in_thread(event.get("channel"), thread_ts)
            if not p:
                return "ignored"
            text = event.get("text") or ""
            if is_approval_text(text):
                return await self.approve(p.id, event["user"], via="reply")
            return await self.request_changes(p.id, event["user"], text)
        return "ignored"

    async def handle_action(self, payload: dict) -> str:
        user = (payload.get("user") or {}).get("id")
        results = []
        for action in payload.get("actions") or []:
            try:
                pid = int(action.get("value"))
            except (TypeError, ValueError):
                continue
            if action.get("action_id") == APPROVE_ACTION:
                result = await self.approve(pid, user, via="button")
            elif action.get("action_id") == CHANGES_ACTION:
                result = "changes_prompted" if user in approver_ids() else "not_approver"
                p = await self._get(pid)
                if p:
                    text = ("Reply in this thread with what to change, or with your answers. "
                            "I'll redraft and post the new version here."
                            if user in approver_ids() else
                            "Only the lease approvers can request changes on this one.")
                    try:
                        await self.slack.call("chat.postEphemeral", channel=p.slack_channel,
                                              user=user, thread_ts=p.thread_ts, text=text)
                    except Exception as e:
                        logger.error(f"ephemeral failed: {safe_error(e)}")
            else:
                continue
            if result == "not_approver":
                p = await self._get(pid)
                if p and action.get("action_id") == APPROVE_ACTION:
                    try:
                        await self.slack.call("chat.postEphemeral", channel=p.slack_channel,
                                              user=user, text="Only the lease approvers can approve this.")
                    except Exception:
                        pass
            results.append(result)
        return ",".join(results) or "ignored"


# ── Redraft with Claude ─────────────────────────────────────────────

REDRAFT_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "questions": {"type": "array", "items": {"type": "string"}},
        "issue_body": {"type": "string"},
    },
    "required": ["title", "summary", "questions", "issue_body"],
    "additionalProperties": False,
}


async def redraft_with_claude(p: LeaseProposal, feedback: str) -> dict:
    from enrichment.claude_client import create_json

    prompt = (
        "You maintain a draft GitHub issue that asks TurboTenant developers to change one "
        "state's residential lease. Jeanne, the legal reviewer, replied to the draft in Slack. "
        "Apply her reply exactly: make the changes she asks for, and fold her answers to the "
        "open questions into the draft, then remove those questions. Keep every part she did "
        "not touch word for word, including the issue's format and headings. Do not invent "
        "legal content. If her reply leaves something unclear, keep it as a question. Every "
        "change must keep saying which leases it applies to (\"Applies by\": signing date, "
        "lease start date, or now for every lease); if her reply changes that, update both the "
        "change and the \"Which leases each change applies to\" table.\n\n"
        f"<title>{p.title}</title>\n<summary>{p.summary}</summary>\n"
        f"<questions>{json.dumps(p.questions or [])}</questions>\n"
        f"<issue_body>{p.issue_body}</issue_body>\n\n"
        f"<jeanne_reply>{feedback}</jeanne_reply>\n\n"
        "Return the updated title, summary (short, for Slack), questions (still open) and "
        "issue_body (GitHub markdown)."
    )
    return await create_json(
        "lease_redraft", schema=REDRAFT_SCHEMA, model=settings.drafter_model,
        max_tokens=settings.drafter_max_tokens,
        # Opus can think for minutes; the client-wide 120 s is sized for Haiku and Sonnet.
        timeout=600,
        messages=[{"role": "user", "content": prompt}],
    )
