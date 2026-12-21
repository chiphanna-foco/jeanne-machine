"""Which leases a law change applies to: by signing date, by lease start date, or now.

The TurboTenant devs (Djordje, #leasing-team, 2026-12-21) asked that every lease
law change say this, because it decides which check they build:

- ``signing_date``: the law covers leases *entered into* (signed, executed,
  renewed) on or after a date. Example: WA flood disclosure, RCW 59.18.060(13),
  "only apply to leases entered into after December 31, 2026".
- ``lease_start_date``: the law covers tenancies that *begin* (commence) on or
  after a date.
- ``now``: the law covers every tenancy from its effective date, existing
  leases included. Most landlord-tenant rules work this way.
- ``not_stated``: the text doesn't say (scanner only). A lease change issue must
  not go out with this; a person decides first.

A signing-date law is not safely handled by a lease start date check: a lease
signed after the date can start before it (a renewal, a late-signed lease), and
that lease would miss the change.
"""

from __future__ import annotations

SIGNING_DATE = "signing_date"
LEASE_START_DATE = "lease_start_date"
NOW = "now"
NOT_STATED = "not_stated"

# What the scanner (summarizer) may answer.
SCANNER_VALUES = [SIGNING_DATE, LEASE_START_DATE, NOW, NOT_STATED]
# What a lease change issue may carry: the devs need a real answer.
ISSUE_VALUES = [SIGNING_DATE, LEASE_START_DATE, NOW]
# Values that need a date to be useful.
DATED_VALUES = {SIGNING_DATE, LEASE_START_DATE}

LABELS = {
    SIGNING_DATE: "Signing date",
    LEASE_START_DATE: "Lease start date",
    NOW: "Now (all leases, existing included)",
    NOT_STATED: "Not stated",
}


def label(value: str | None, date: str | None = None) -> str:
    """Human wording, e.g. "Signing date: leases signed on or after 2027-01-01"."""
    if value == SIGNING_DATE and date:
        return f"Signing date: leases signed on or after {date}"
    if value == LEASE_START_DATE and date:
        return f"Lease start date: leases starting on or after {date}"
    return LABELS.get(value or NOT_STATED, LABELS[NOT_STATED])


def normalize(value: object) -> str:
    """Scanner output -> one of SCANNER_VALUES (anything unexpected is not_stated)."""
    v = str(value or "").strip().lower()
    return v if v in SCANNER_VALUES else NOT_STATED


def changes_table(changes: list[dict]) -> str:
    """Markdown table that leads a lease change issue: one row per change."""
    lines = [
        "## Which leases each change applies to",
        "",
        "| # | Clause | Law | In force | Applies by |",
        "|---|---|---|---|---|",
    ]
    for i, c in enumerate(changes, 1):
        cells = [str(i), c.get("clause", ""), c.get("law", ""), c.get("in_force", ""),
                 label(c.get("applies_by"), c.get("applies_from"))]
        lines.append("| " + " | ".join(s.replace("|", "\\|").replace("\n", " ") for s in cells) + " |")
    lines += [
        "",
        "_Signing date_ = leases signed on or after the date. _Lease start date_ = leases "
        "starting on or after the date. _Now_ = every lease, existing ones included.",
    ]
    return "\n".join(lines)


def mentions_applies_by(issue_body: str) -> bool:
    return "applies by" in (issue_body or "").lower()
