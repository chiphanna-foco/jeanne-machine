"""Sonnet-based summarizer — Stage 3 of the enrichment pipeline.

Produces structured summaries with title, impact score, topics, and
action-needed classification. Uses tool-use / structured output for
reliable JSON extraction.
"""

import logging

from config import settings
from enrichment.classifier import TOPICS
from enrichment.claude_client import create_json
from leases.applicability import SCANNER_VALUES, normalize as normalize_applies_by

logger = logging.getLogger(__name__)

SUMMARIZER_SYSTEM_PROMPT = """You are a legislative analyst for TurboTenant's rental housing policy tracker. The audience is TurboTenant's legal team and its customers: small, self-managing landlords with 1-5 rental properties.

Given a government document (bill, regulation, meeting minutes, or court ruling), produce a structured analysis.

Guidelines:
- Title: ≤90 characters, action-oriented (e.g. "Colorado Proposes 60-Day Security Deposit Return Requirement")
- Summary: 1-2 SHORT sentences in plain English. Name the jurisdiction and the specific change. The reader is busy — no filler.
- Impact score: "low" = minor procedural change, "med" = material change to landlord obligations in some jurisdictions, "high" = significant new restriction or requirement affecting many landlords.
- Impact reasoning: One sentence explaining why this matters to a SMALL landlord (1-5 units). If the law sets an applicability threshold — e.g. exempts owner-occupied buildings or applies only to landlords above N units — say so here explicitly, since that determines whether TurboTenant's customers are even covered.
- Topics: One or more from this fixed list:
  landlord_tenant_law, security_deposit, eviction, source_of_income,
  rental_registration, screening_restrictions, application_fee_limit,
  rent_control, habitability, fair_housing
- Action needed — this drives whether the legal team gets pinged, so apply the time-horizon rule strictly:
  - "urgent" = ALREADY BINDING or imminent: enacted/signed/adopted, or an effective date within ~6 months. Legal must look at this now.
  - "monitor" = actively moving (passed a chamber, on the governor's desk) AND could bind landlords within ~6 months if it passes.
  - "inform" = everything early-stage or speculative: just introduced, in committee, dead/postponed/vetoed, or — even if it eventually passed — there would still be 6+ months to react. Do NOT mark these urgent; they are watchlist items, not alerts.
- Effective date: ISO date if mentioned, otherwise null.
- Applies by: which leases the change covers. TurboTenant's developers build a different check for each, so read the applicability language closely and do not guess:
  - "signing_date" = applies to leases entered into, signed, executed or renewed on or after a date (e.g. "only apply to leases entered into after December 31, 2026").
  - "lease_start_date" = applies to tenancies that begin or commence on or after a date.
  - "now" = applies to all tenancies from the effective date, existing leases included. Use this when the law changes landlord-tenant rules and has no clause limiting it to new leases.
  - "not_stated" = the text doesn't settle it, or the document doesn't change lease terms or tenancies at all.

Respond with ONLY valid JSON (no markdown):
{
  "title": "...",
  "summary": "...",
  "impact_score": "low|med|high",
  "impact_reasoning": "...",
  "topics": ["..."],
  "action_needed": "inform|monitor|urgent",
  "effective_date": "YYYY-MM-DD or null",
  "applies_by": "signing_date|lease_start_date|now|not_stated"
}"""


SUMMARIZER_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "impact_score": {"type": "string", "enum": ["low", "med", "high"]},
        "impact_reasoning": {"type": "string"},
        "topics": {"type": "array", "items": {"type": "string", "enum": TOPICS}},
        "action_needed": {"type": "string", "enum": ["inform", "monitor", "urgent"]},
        "effective_date": {"anyOf": [{"type": "string", "format": "date"}, {"type": "null"}]},
        "applies_by": {"type": "string", "enum": SCANNER_VALUES},
    },
    "required": [
        "title", "summary", "impact_score", "impact_reasoning",
        "topics", "action_needed", "effective_date", "applies_by",
    ],
    "additionalProperties": False,
}


async def summarize_document(text: str, max_chars: int = 15000) -> dict:
    """Produce a structured summary of a policy document.

    Returns dict with title, summary, impact_score, impact_reasoning,
    topics, action_needed, effective_date, applies_by.

    Raises EnrichmentAPIError (no answer; retry the doc later) or
    EnrichmentParseError (unparseable twice).
    """
    truncated = text[:max_chars]

    result = await create_json(
        "summarizer",
        schema=SUMMARIZER_SCHEMA,
        model=settings.summarizer_model,
        # Was 600: long answers were cut off at max_tokens and dropped as
        # unparseable (daily run 36631928623, one doc).
        max_tokens=settings.summarizer_max_tokens,
        # Sonnet 5.5 thinks by default; between_tools turns it off for this
        # single-shot JSON call. No other field may sit beside it.
        thinking={"type": "between_tools"},
        output_config={"effort": settings.summarizer_effort},
        system=SUMMARIZER_SYSTEM_PROMPT,
        messages=[
            {
                "role": "user",
                "content": f"Analyze this document:\n\n{truncated}",
            }
        ],
    )

    # Validate and normalize
    valid_scores = {"low", "med", "high"}
    valid_actions = {"inform", "monitor", "urgent"}

    return {
        "title": str(result.get("title", ""))[:90],
        "summary": str(result.get("summary", "")),
        "impact_score": result.get("impact_score", "low")
        if result.get("impact_score") in valid_scores
        else "low",
        "impact_reasoning": str(result.get("impact_reasoning", "")),
        "topics": result.get("topics", []),
        "action_needed": result.get("action_needed", "inform")
        if result.get("action_needed") in valid_actions
        else "inform",
        "effective_date": result.get("effective_date"),
        "applies_by": normalize_applies_by(result.get("applies_by")),
    }
