"""Every lease law change says what it applies by: signing date, lease start date, or now."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from api.main import SCHEMA_MIGRATIONS
from api.routes_lease_approval import SAMPLE, ChangeIn, ProposalIn
from config import settings
from enrichment import claude_client, summarizer
from leases import applicability as ap

FLOOD = dict(clause="Flood Disclosure (new)", law="RCW 59.18.060(13), SSB 6237",
             in_force="2026-06-11", applies_by="signing_date", applies_from="2027-01-01")
TERM = dict(clause="Term", law="RCW 59.18.650", in_force="2021-05-10", applies_by="now")


def _proposal(**kw):
    base = dict(state="WA", title="WA lease changes", summary="- Flood",
                issue_body="## 1. Flood Disclosure\nNew clause.")
    return ProposalIn(**{**base, **kw})


def test_labels():
    assert ap.label("signing_date", "2027-01-01") == \
        "Signing date: leases signed on or after 2027-01-01"
    assert ap.label("lease_start_date", "2027-01-01") == \
        "Lease start date: leases starting on or after 2027-01-01"
    assert ap.label("now").startswith("Now")
    assert ap.label(None) == "Not stated"


@pytest.mark.parametrize("raw,want", [
    ("signing_date", "signing_date"), ("NOW", "now"), (" lease_start_date ", "lease_start_date"),
    ("whenever", "not_stated"), (None, "not_stated"),
])
def test_normalize(raw, want):
    assert ap.normalize(raw) == want


def test_proposal_without_applies_by_is_refused():
    with pytest.raises(ValidationError, match="Applies by"):
        _proposal()


def test_proposal_with_applies_by_line_in_body_is_accepted():
    p = _proposal(issue_body="## 1. Flood\n**Applies by:** signing date, from 2027-01-01")
    assert p.full_issue_body() == p.issue_body


def test_dated_values_need_a_date():
    with pytest.raises(ValidationError, match="needs applies_from"):
        ChangeIn(**{**FLOOD, "applies_from": None})
    ChangeIn(**TERM)  # "now" needs no date


def test_issue_value_cannot_be_not_stated():
    with pytest.raises(ValidationError):
        ChangeIn(**{**TERM, "applies_by": "not_stated"})


def test_changes_table_leads_the_issue():
    p = _proposal(changes=[TERM, FLOOD])
    body = p.full_issue_body()
    assert body.startswith("## Which leases each change applies to")
    assert "| 1 | Term | RCW 59.18.650 | 2021-05-10 | Now (all leases, existing included) |" in body
    assert "| 2 | Flood Disclosure (new) | RCW 59.18.060(13), SSB 6237 | 2026-06-11 | " \
           "Signing date: leases signed on or after 2027-01-01 |" in body
    assert body.endswith("## 1. Flood Disclosure\nNew clause.")


def test_pipes_in_cells_do_not_break_the_table():
    body = ap.changes_table([{**TERM, "clause": "Term | Renewal"}])
    assert "Term \\| Renewal" in body


def test_sample_test_proposal_is_valid():
    assert SAMPLE.full_issue_body().startswith("## Which leases each change applies to")


def test_migration_adds_the_column():
    assert any("policy_item.applies_by" == name for name, _ in SCHEMA_MIGRATIONS)


def _reply(payload):
    return SimpleNamespace(stop_reason="end_turn",
                           content=[SimpleNamespace(type="text", text=json.dumps(payload))])


@pytest.mark.parametrize("given,want", [("signing_date", "signing_date"), ("bogus", "not_stated")])
async def test_summarizer_returns_applies_by(monkeypatch, given, want):
    payload = {"title": "t", "summary": "s", "impact_score": "high", "impact_reasoning": "r",
               "topics": ["landlord_tenant_law"], "action_needed": "urgent",
               "effective_date": "2026-06-11", "applies_by": given}
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key-not-real")
    client = MagicMock()
    client.messages.create = AsyncMock(return_value=_reply(payload))
    monkeypatch.setattr(claude_client.anthropic, "AsyncAnthropic", lambda **kw: client)
    result = await summarizer.summarize_document("doc")
    assert result["applies_by"] == want
    assert "applies_by" in summarizer.SUMMARIZER_SCHEMA["required"]
    assert summarizer.SUMMARIZER_SCHEMA["properties"]["applies_by"]["enum"] == ap.SCANNER_VALUES
