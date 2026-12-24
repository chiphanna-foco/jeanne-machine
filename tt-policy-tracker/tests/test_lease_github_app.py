"""GitHub App sign-in for lease approvals.

Offline only: a throwaway RSA key generated per test run, httpx.MockTransport
in place of api.github.com, fake Slack. No real credentials, no network.
"""

import asyncio
import json

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from api import routes_lease_approval as routes
from config import settings
from leases import slack_approval as sa
from storage.models import LeaseInbox, LeaseProposal
from tests.test_lease_approval import JEANNE, FakeGitHub, FakeSlack

APP_ID = "123456"
INSTALLATION_ID = "987654"


@pytest.fixture(scope="module")
def keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM,
                            serialization.PrivateFormat.TraditionalOpenSSL,  # GitHub's .pem format
                            serialization.NoEncryption()).decode()
    return pem, key.public_key()


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _iso(ts: float) -> str:
    from datetime import UTC, datetime
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHubAPI:
    """Just enough of api.github.com, recording every request."""

    def __init__(self, clock, public_key=None, issue_status=None):
        self.clock = clock
        self.public_key = public_key
        self.requests: list[httpx.Request] = []
        self.minted = 0
        self.issue_status = list(issue_status or [])  # statuses to return first, then 201

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        auth = request.headers.get("Authorization", "")
        path = request.url.path
        if path == f"/app/installations/{INSTALLATION_ID}/access_tokens":
            assert request.method == "POST"
            # Signature must verify; times are checked in the claims test (fake clock).
            claims = jwt.decode(auth.removeprefix("Bearer "), self.public_key,
                                algorithms=["RS256"],
                                options={"verify_exp": False, "verify_iat": False,
                                         "verify_nbf": False})
            assert claims["iss"] == APP_ID
            self.minted += 1
            return httpx.Response(201, json={"token": f"ghs_fake{self.minted}",
                                             "expires_at": _iso(self.clock() + 3600)})
        assert auth.startswith("Bearer ghs_fake"), "API calls must use the installation token"
        if path.endswith("/issues"):
            status = self.issue_status.pop(0) if self.issue_status else 201
            if status != 201:
                return httpx.Response(status, json={"message": "nope"})
            body = json.loads(request.content)
            return httpx.Response(201, json={"html_url": "https://github.com/x/y/issues/7",
                                             "number": 7, "node_id": "I_7",
                                             "title": body["title"]})
        if path == "/graphql":
            q = json.loads(request.content)["query"]
            if q.startswith("query"):
                return httpx.Response(200, json={"data": {"organization": {
                    "projectV2": {"id": "PVT_22"}}}})
            return httpx.Response(200, json={"data": {"addProjectV2ItemById": {
                "item": {"id": "PVTI_1"}}}})
        if path == "/installation/repositories":
            return httpx.Response(200, json={"repositories": [{"full_name": "turbotenant/main"}]})
        return httpx.Response(404)


def _app(keypair, clock=None, api=None):
    clock = clock or Clock()
    api = api or FakeGitHubAPI(clock, keypair[1])
    transport = httpx.MockTransport(api.handler)
    auth = sa.GitHubAppAuth(APP_ID, INSTALLATION_ID, keypair[0], clock=clock, transport=transport)
    return sa.GitHubClient(auth=auth, transport=transport), auth, api, clock


# ── the JWT and the installation token ──────────────────────────────


def test_app_jwt_is_rs256_with_github_claims(keypair):
    _, auth, _, clock = _app(keypair)
    token = auth.app_jwt()
    assert jwt.get_unverified_header(token)["alg"] == "RS256"
    claims = jwt.decode(token, keypair[1], algorithms=["RS256"],
                        options={"verify_exp": False, "verify_iat": False})
    assert claims["iss"] == APP_ID
    assert claims["iat"] == int(clock()) - 60  # back-dated for clock drift
    assert claims["exp"] - claims["iat"] <= 600  # GitHub's 10-minute cap


async def test_token_is_minted_once_then_cached(keypair):
    _, auth, api, _ = _app(keypair)
    assert await auth.token() == "ghs_fake1"
    assert await auth.token() == "ghs_fake1"
    assert api.minted == 1


async def test_token_refreshes_five_minutes_before_expiry(keypair):
    _, auth, api, clock = _app(keypair)
    await auth.token()
    clock.t += 3600 - 301  # still more than 5 min left
    assert await auth.token() == "ghs_fake1"
    clock.t += 2  # now inside the 5-minute margin
    assert await auth.token() == "ghs_fake2"
    assert api.minted == 2


async def test_concurrent_callers_share_one_mint(keypair):
    _, auth, api, _ = _app(keypair)
    tokens = await asyncio.gather(*(auth.token() for _ in range(5)))
    assert set(tokens) == {"ghs_fake1"} and api.minted == 1


async def test_mint_failure_raises_without_the_key(keypair):
    def deny(request):
        return httpx.Response(401, json={"message": "A JSON web token could not be decoded"})

    auth = sa.GitHubAppAuth(APP_ID, INSTALLATION_ID, keypair[0],
                            transport=httpx.MockTransport(deny))
    with pytest.raises(RuntimeError) as e:
        await auth.token()
    assert "HTTP 401" in str(e.value)
    assert "PRIVATE KEY" not in str(e.value)


def test_escaped_newlines_in_the_key_are_accepted(keypair):
    escaped = keypair[0].strip().replace("\n", "\\n")
    auth = sa.GitHubAppAuth(APP_ID, INSTALLATION_ID, f'"{escaped}"')
    assert auth.key_error() is None


def test_bad_key_is_reported_without_echoing_it():
    auth = sa.GitHubAppAuth(APP_ID, INSTALLATION_ID, "not-a-real-key-SENTINEL")
    err = auth.key_error()
    assert err and "SENTINEL" not in err and "PRIVATE_KEY" in err


def test_missing_pyjwt_is_named_not_blamed_on_the_key(monkeypatch, keypair):
    import sys
    monkeypatch.setitem(sys.modules, "jwt", None)  # makes `import jwt` fail
    err = sa.GitHubAppAuth(APP_ID, INSTALLATION_ID, keypair[0]).key_error()
    assert err and "PyJWT" in err


async def test_malformed_token_response_is_a_clean_error(keypair):
    transport = httpx.MockTransport(lambda r: httpx.Response(201, json={"oops": True}))
    auth = sa.GitHubAppAuth(APP_ID, INSTALLATION_ID, keypair[0], transport=transport)
    with pytest.raises(RuntimeError, match="no token/expires_at"):
        await auth.token()
    assert auth._token is None  # nothing half-cached


# ── GitHubClient on app auth ────────────────────────────────────────


async def test_issue_and_board_use_the_installation_token(keypair):
    gh, _, api, _ = _app(keypair)
    issue = await gh.create_issue("turbotenant/main", "WA lease changes", "body", ["Leasing Team"])
    await gh.add_to_project("turbotenant/22", issue["node_id"])
    assert gh.kind == "app" and api.minted == 1
    issue_req = next(r for r in api.requests if r.url.path.endswith("/issues"))
    assert issue_req.url.path == "/repos/turbotenant/main/issues"
    assert json.loads(issue_req.content)["labels"] == ["Leasing Team"]
    assert sum(r.url.path == "/graphql" for r in api.requests) == 2


async def test_a_401_refreshes_the_token_and_retries_once(keypair):
    clock = Clock()
    api = FakeGitHubAPI(clock, keypair[1], issue_status=[401])
    gh, _, _, _ = _app(keypair, clock, api)
    issue = await gh.create_issue("turbotenant/main", "t", "b", [])
    assert issue["number"] == 7
    assert api.minted == 2
    assert sum(r.url.path.endswith("/issues") for r in api.requests) == 2


async def test_two_401s_give_up_and_report(keypair):
    clock = Clock()
    api = FakeGitHubAPI(clock, keypair[1], issue_status=[401, 401])
    gh, _, _, _ = _app(keypair, clock, api)
    with pytest.raises(RuntimeError, match="HTTP 401"):
        await gh.create_issue("turbotenant/main", "t", "b", [])
    assert sum(r.url.path.endswith("/issues") for r in api.requests) == 2  # no third try


async def test_404_hints_that_the_app_is_not_installed(keypair):
    clock = Clock()
    api = FakeGitHubAPI(clock, keypair[1], issue_status=[404])
    gh, _, _, _ = _app(keypair, clock, api)
    with pytest.raises(RuntimeError, match="installed on this repo"):
        await gh.create_issue("chiphanna-foco/jeanne-machine", "t", "b", [])


async def test_fixed_token_path_is_unchanged():
    seen = []

    def handler(request):
        seen.append(request.headers["Authorization"])
        return httpx.Response(201, json={"html_url": "u", "number": 1, "node_id": "I"})

    gh = sa.GitHubClient("github_pat_FAKE", transport=httpx.MockTransport(handler))
    await gh.create_issue("chiphanna-foco/jeanne-machine", "t", "b", [])
    assert gh.kind == "token" and seen == ["Bearer github_pat_FAKE"]


# ── which credentials each repo gets ────────────────────────────────


@pytest.fixture
def creds(monkeypatch, keypair):
    def set_(app=True, token=True, partial=False):
        monkeypatch.setattr(settings, "lease_github_app_id", APP_ID if app or partial else "")
        monkeypatch.setattr(settings, "lease_github_app_installation_id",
                            INSTALLATION_ID if app else "")
        monkeypatch.setattr(settings, "lease_github_app_private_key", keypair[0] if app else "")
        monkeypatch.setattr(settings, "lease_github_token", "github_pat_FAKE" if token else "")
    return set_


def test_app_for_live_issues_token_for_test_issues(creds):
    creds(app=True, token=True)
    live, test = sa.build_github_clients()
    assert live.kind == "app" and test.kind == "token"


def test_app_only_serves_both(creds):
    creds(app=True, token=False)
    live, test = sa.build_github_clients()
    assert live.kind == "app" and test is live


def test_token_only_is_the_old_behavior(creds):
    creds(app=False, token=True)
    live, test = sa.build_github_clients()
    assert live.kind == "token" and test is live


def test_partly_set_app_is_ignored(creds):
    creds(app=False, token=True, partial=True)
    assert sa.github_app_missing() == ["LEASE_GITHUB_APP_INSTALLATION_ID",
                                       "LEASE_GITHUB_APP_PRIVATE_KEY"]
    live, _ = sa.build_github_clients()
    assert live.kind == "token"


def test_no_credentials_means_no_client(creds):
    creds(app=False, token=False)
    assert sa.build_github_clients() == (None, None)


# ── the approval flow with two clients ──────────────────────────────


@pytest.fixture
async def sm():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(LeaseProposal.__table__.create)
        await conn.run_sync(LeaseInbox.__table__.create)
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


async def _post(svc, test):
    return await svc.create_and_post(state="WA", title="WA lease changes", summary="- Late Rent",
                                     issue_body="## Changes", questions=[], channel="C_LEASE",
                                     is_test=test)


async def test_live_proposal_uses_live_client_test_uses_test_client(sm):
    live, test = FakeGitHub(), FakeGitHub()
    svc = sa.LeaseApprovalService(sm, FakeSlack(), live, github_test=test)
    p_live, p_test = await _post(svc, False), await _post(svc, True)
    assert await svc.approve(p_live.id, JEANNE, "button") == "issue_created"
    assert await svc.approve(p_test.id, JEANNE, "button") == "issue_created"
    assert [i[0] for i in live.issues] == ["turbotenant/main"]
    assert [i[0] for i in test.issues] == ["chiphanna-foco/jeanne-machine"]
    assert live.projects and not test.projects  # test issues never touch the board


async def test_dry_run_on_makes_no_github_calls_even_with_the_app(sm, monkeypatch, keypair):
    monkeypatch.setattr(settings, "lease_issue_dry_run", True)
    gh, _, api, _ = _app(keypair)
    slack = FakeSlack()
    svc = sa.LeaseApprovalService(sm, slack, gh)
    p = await _post(svc, False)
    assert await svc.approve(p.id, JEANNE, "button") == "dry_run"
    assert api.requests == []  # not even a token mint
    assert any("LEASE_ISSUE_DRY_RUN=false" in t for t in slack.texts())


async def test_no_credentials_says_so_instead_of_blaming_dry_run(sm):
    slack = FakeSlack()
    svc = sa.LeaseApprovalService(sm, slack, None)
    p = await _post(svc, False)
    assert await svc.approve(p.id, JEANNE, "button") == "dry_run"
    assert any("No GitHub credentials are set" in t for t in slack.texts())


async def test_full_approval_through_the_app_client(sm, keypair):
    gh, _, api, _ = _app(keypair)
    slack = FakeSlack()
    svc = sa.LeaseApprovalService(sm, slack, gh)
    p = await _post(svc, False)
    assert await svc.approve(p.id, JEANNE, "button") == "issue_created"
    assert api.minted == 1
    assert any("issue #7" in t and "board `turbotenant/22`" in t for t in slack.texts())


# ── the setup check never shows secrets ─────────────────────────────


async def test_setup_check_reports_auth_without_secrets(creds, keypair):
    creds(app=False, token=True, partial=True)
    out = await routes._github_check(*sa.build_github_clients())
    assert out["live_auth"] == "token" and out["test_auth"] == "token"
    assert out["app_missing"] == ["LEASE_GITHUB_APP_INSTALLATION_ID",
                                  "LEASE_GITHUB_APP_PRIVATE_KEY"]
    assert "github_pat_FAKE" not in json.dumps(out)


async def test_setup_check_flags_a_bad_key_before_any_network(monkeypatch, creds):
    creds(app=True, token=False)
    monkeypatch.setattr(settings, "lease_github_app_private_key", "garbage-SENTINEL")
    # key_error short-circuits: no HTTP call is made
    out = await routes._github_check(*sa.build_github_clients())
    assert out["live_auth"] == "app" and out["app"]["ok"] is False
    assert out["app_private_key_set"] is True
    assert "SENTINEL" not in json.dumps(out)


async def test_bad_key_at_approval_reopens_without_leaking(sm, monkeypatch):
    calls = []
    transport = httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(500))
    auth = sa.GitHubAppAuth(APP_ID, INSTALLATION_ID, "bad-key-SENTINEL", transport=transport)
    slack = FakeSlack()
    svc = sa.LeaseApprovalService(sm, slack, sa.GitHubClient(auth=auth, transport=transport))
    p = await _post(svc, False)
    assert await svc.approve(p.id, JEANNE, "button") == "github_error"
    assert calls == []  # failed before any request
    p2 = await svc._get(p.id)
    assert p2.status == "pending" and "SENTINEL" not in (p2.last_error or "")
    assert not any("SENTINEL" in t for t in slack.texts())


async def test_setup_check_lists_what_the_app_can_reach(creds, keypair):
    creds(app=True, token=True)
    gh, _, api, _ = _app(keypair)
    token_client = sa.GitHubClient("github_pat_FAKE")
    out = await routes._github_check(gh, token_client)
    assert out["app"] == {"ok": True, "repos": ["turbotenant/main"],
                          "issue_repo_reachable": True}
    assert out["live_auth"] == "app" and out["test_auth"] == "token"
    dumped = json.dumps(out)
    assert "ghs_fake" not in dumped and "PRIVATE KEY" not in dumped
    assert not any(r.url.path.endswith("/issues") for r in api.requests)  # read-only


# ── diagnostics never echo secrets ──────────────────────────────────

ECHO_TOKEN = "ghs_ECHOEDtoken1234567890abcdef"
ECHO_PAT = "github_pat_ECHOED_1234567890abcdefXYZ"
ECHO_JWT = "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxIn0.c2lnbmF0dXJl"
ECHO_BODY = "SECRET-ISSUE-BODY-TEXT"


def _echo_response(status):
    """A hostile/buggy response that echoes credentials and the issue body."""
    body = (f"Bearer {ECHO_TOKEN} {ECHO_PAT} {ECHO_JWT} {ECHO_BODY} "
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEecho\n-----END RSA PRIVATE KEY-----")
    return httpx.Response(status, text=body, headers={"x-github-request-id": "AB12:34CD"})


def _assert_clean(text):
    for leaked in (ECHO_TOKEN, ECHO_PAT, ECHO_JWT, ECHO_BODY, "MIIEecho", "PRIVATE KEY-----"):
        assert leaked not in text, f"leaked {leaked!r} in {text!r}"


@pytest.mark.parametrize("status", [401, 403, 404, 422, 500])
async def test_issue_create_errors_carry_status_not_body(status):
    gh = sa.GitHubClient("github_pat_FAKE",
                         transport=httpx.MockTransport(lambda r: _echo_response(status)))
    with pytest.raises(RuntimeError) as e:
        await gh.create_issue("turbotenant/main", "t", ECHO_BODY, [])
    _assert_clean(str(e.value))
    assert f"HTTP {status}" in str(e.value) and "AB12:34CD" in str(e.value)


async def test_token_mint_error_carries_status_not_body(keypair):
    auth = sa.GitHubAppAuth(APP_ID, INSTALLATION_ID, keypair[0],
                            transport=httpx.MockTransport(lambda r: _echo_response(401)))
    with pytest.raises(RuntimeError) as e:
        await auth.token()
    _assert_clean(str(e.value))
    assert "HTTP 401" in str(e.value)


async def test_graphql_errors_give_types_not_messages():
    def handler(request):
        return httpx.Response(200, json={"errors": [
            {"type": "FORBIDDEN", "message": f"token {ECHO_TOKEN} {ECHO_BODY}"}]})

    gh = sa.GitHubClient("github_pat_FAKE", transport=httpx.MockTransport(handler))
    with pytest.raises(RuntimeError) as e:
        await gh.add_to_project("turbotenant/22", "I_1")
    _assert_clean(str(e.value))
    assert "FORBIDDEN" in str(e.value)


def test_safe_error_scrubs_patterns_and_configured_values(monkeypatch, keypair):
    monkeypatch.setattr(settings, "lease_github_token", "plain-config-secret-value")
    monkeypatch.setattr(settings, "lease_github_app_private_key", keypair[0])
    key_line = keypair[0].splitlines()[1]
    raw = (f"boom {ECHO_TOKEN} {ECHO_PAT} {ECHO_JWT} xoxb-123-456-abc plain-config-secret-value "
           f"{key_line} Bearer abcdefghijkl")
    out = sa.safe_error(RuntimeError(raw), 1000)
    _assert_clean(out)
    for leaked in ("xoxb-123", "plain-config-secret-value", key_line, "abcdefghijkl"):
        assert leaked not in out
    assert out.startswith("boom")


async def test_slack_notice_and_last_error_stay_clean_on_echoing_github(sm):
    class EchoingGitHub(FakeGitHub):
        async def create_issue(self, repo, title, body, labels):
            raise RuntimeError(f"weird failure {ECHO_TOKEN} {ECHO_JWT}")

    slack = FakeSlack()
    svc = sa.LeaseApprovalService(sm, slack, EchoingGitHub())
    p = await _post(svc, False)
    assert await svc.approve(p.id, JEANNE, "button") == "github_error"
    p2 = await svc._get(p.id)
    _assert_clean(p2.last_error or "")
    for t in slack.texts():
        _assert_clean(t)
    assert any("could not be created" in t for t in slack.texts())  # notice still sent


async def test_board_failure_notice_is_clean_and_issue_flow_intact(sm):
    class BoardEcho(FakeGitHub):
        async def add_to_project(self, project, node_id):
            raise RuntimeError(f"board said {ECHO_TOKEN}")

    slack, gh = FakeSlack(), BoardEcho()
    svc = sa.LeaseApprovalService(sm, slack, gh)
    p = await _post(svc, False)
    assert await svc.approve(p.id, JEANNE, "button") == "issue_created"
    assert gh.issues  # the approved issue still carries its real body
    for t in slack.texts():
        _assert_clean(t)


async def test_background_task_logs_are_clean(caplog):
    async def boom():
        raise RuntimeError(f"fail {ECHO_TOKEN} {ECHO_JWT}")

    with caplog.at_level("ERROR"):
        await routes._run(boom(), "test")
    _assert_clean(caplog.text)
    assert "RuntimeError" in caplog.text
