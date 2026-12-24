"""Central configuration via pydantic-settings. Reads from env vars / .env file."""

import os
import re

from pydantic_settings import BaseSettings, SettingsConfigDict


def _normalize_database_url(url: str) -> str:
    """Convert DATABASE_URL to asyncpg format for SQLAlchemy.

    Railway provides DATABASE_URL as postgresql://... but SQLAlchemy async
    needs postgresql+asyncpg://...  Also handles postgres:// (legacy Heroku style).
    """
    url = re.sub(r"^postgres(ql)?://", "postgresql+asyncpg://", url)
    return url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # API keys
    openstates_api_key: str = ""
    congress_api_key: str = ""
    anthropic_api_key: str = ""
    postmark_token: str = ""

    # Slack — set SLACK_WEBHOOK_URL to an incoming webhook URL for Slack digests
    slack_webhook_url: str = ""
    # Max act-now items per Slack alert; overflow is summarized in one footer
    # line and lives in the dashboard. Keeps a backfill from blasting 50 states
    # at once at the legal team.
    slack_max_alert_items: int = 8
    # Hard cap on automated DIGEST posts per ISO week, enforced durably via the
    # slack_post ledger (digest.slack.send_digest_within_budget). The product
    # rule (TurboTenant, 2026-06-13): at most 2 Slack posts a week — anything
    # beyond is noise. Every cron path and manual digest trigger shares this
    # budget, so they can't collectively exceed it.
    slack_weekly_post_budget: int = 2
    # Real-time per-sweep "act now" Slack pings. OFF by default: the 2-hourly
    # search sweep and daily pipeline would otherwise ping on every newly-
    # discovered enacted law (the national-search backfill makes that ~13/day).
    # Items are still ingested/enriched/tracked; the twice-weekly digest carries
    # them. Flip to true only if same-day urgent pings are wanted again.
    slack_realtime_alerts: bool = False

    # TurboTenant WordPress MCP (dev team's tt-wp-mcp plugin). Used ONLY to
    # stage proposed page fixes as drafts for human review. Never publish.
    wp_mcp_url: str = ""
    wp_mcp_token: str = ""

    # CourtListener — free API token from courtlistener.com
    courtlistener_api_token: str = ""

    # BLS — optional registration key from data.bls.gov (raises daily query
    # limit from 25 to 500). Works without a key at the lower limit.
    bls_api_key: str = ""

    # LegiScan — free public API key from legiscan.com/legiscan. The free
    # limit dropped from 30,000 to 10,000 queries/month on 2026-10-01. Covers all 50 states + DC +
    # Congress via one key. Used as the coverage-gap backstop for states whose
    # bills don't surface through Open States (e.g. Colorado / HB26-1196) and,
    # longer-term, as the primary low-quota multi-state source.
    legiscan_api_key: str = ""
    # Two-letter states pulled directly from LegiScan each run, comma-separated.
    # These are EXCLUDED from the Open States sweep to avoid double-ingesting.
    # Starts with the documented Open States gap (CO); expand as gaps are found.
    legiscan_states: str = "CO"

    # LegiScan full-text SEARCH discovery (recall-first primary path).
    # Comma-separated standing queries run nationally (state=ALL) each sweep;
    # empty string = use the defaults in adapters/legiscan_search.py.
    legiscan_search_queries: str = ""
    # Drop search hits below this LegiScan relevance score (0-100).
    legiscan_search_min_relevance: int = 50
    # Per-run cap on getBill detail fetches; overflow is logged and picked up
    # next run (its change_hash stays unfetched). The real per-run allowance is
    # usually lower: what is left of the month's budget / days left in month.
    legiscan_search_max_getbill: int = 300
    # Reuse a standing query's search results for this long. The search sweep
    # (06:15 UTC) and the daily pipeline (10:37 UTC) both run the search
    # adapter; with this, only the first of them each day sends the searches.
    legiscan_search_cache_hours: int = 20
    # LegiScan's hard monthly limit for our key (free tier: 10,000 since
    # 2026-10-01). Going over blocks all bill data until the 1st, and a second
    # free key to get around it gets every key revoked.
    legiscan_plan_limit: int = 10000
    # Self-imposed monthly query ceiling. Counts every LegiScan op across both
    # adapters in the api_usage table; resets each calendar month. The value
    # actually used is legiscan_effective_budget (never above 85% of the plan
    # limit, even if an old env var still says 27000).
    legiscan_monthly_budget: int = 8000

    # Open States scope — "phase0" (OH + CO only) or "all" (all 50 states)
    openstates_scope: str = "all"

    # Open States free tier caps at 250 requests/DAY (separate from the ~10/min
    # limit). The daily 50-state sweep would blow that, so we (a) stop before a
    # budget and (b) rotate states across days. Leave headroom below 250 for
    # manual backfills / probes.
    openstates_daily_request_budget: int = 220
    # Daily sweep rotates ALL_STATES across this many buckets — ~10 states/day
    # on a 5-day cycle keeps each run well under the daily budget.
    openstates_rotation_buckets: int = 5
    # Each rotated state is fetched with this lookback so the 5-day cycle has
    # generous overlap and a state down for a few days still catches up.
    openstates_rotation_window_days: int = 14

    # Database — Railway sets DATABASE_URL; we normalize it for asyncpg
    database_url: str = "postgresql+asyncpg://tracker:tracker@localhost:5432/policy_tracker"

    # S3
    s3_bucket: str = "tt-policy-tracker-raw"

    # Digest
    digest_recipient: str = "chip.hanna@gmail.com"
    digest_from_email: str = "policy-tracker@turbotenant.com"

    # AI models. Each stage has its own setting, so an env var (e.g.
    # LAW_SYNTH_MODEL) can move one stage without moving the others.
    classifier_model: str = "claude-haiku-4-5-20251001"
    # Sonnet 5.5: thinking is ON by default. `between_tools` turns it off
    # (allowed only at effort high or lower); `disabled` and budget_tokens
    # return 400, and so does any non-default temperature/top_p/top_k.
    summarizer_model: str = "claude-sonnet-5-5"
    summarizer_effort: str = "medium"
    # Was 600. Raised so the JSON answer cannot be cut short.
    summarizer_max_tokens: int = 2000
    # Opus 5.6: thinking cannot be disabled; effort is the only control
    # (default medium). Thinking tokens bill as output and count against
    # max_tokens, so max_tokens is set well above the visible answer size.
    law_synth_model: str = "claude-opus-5-6"
    law_synth_effort: str = "high"
    law_synth_max_tokens: int = 16000
    drafter_model: str = "claude-opus-5-6"
    drafter_effort: str = "high"
    drafter_max_tokens: int = 16000

    # Enrichment thresholds
    relevance_confidence_threshold: float = 0.6

    # Claude client limits. One hung call waits at most timeout x (retries+1)
    # = 6 min; 5 failed docs in a row stop the run.
    anthropic_timeout_seconds: float = 120.0
    anthropic_max_retries: int = 2
    # The daily run stops enriching after this long (the rest stay queued),
    # so ingest + enrich finish inside the workflow's 150-minute verify window.
    daily_enrich_time_budget_minutes: float = 75.0

    # Server
    port: int = 8000

    # CORS — set CORS_ORIGINS to a comma-separated list of allowed origins
    cors_origins: str = "http://localhost:3000"

    # Admin token for triggering pipelines via the API (set a random string)
    admin_token: str = ""

    # Lease-change approval in Slack (leases/slack_approval.py, docs/lease-approval.md).
    # A dedicated Slack app ("Jeanne Machine"): bot token + signing secret.
    slack_bot_token: str = ""
    slack_signing_secret: str = ""
    # Where real proposals are posted, and where test posts go (a channel or a
    # user id, which means a DM from the bot). Test posts are refused in the
    # live lease channel so a test can never ping Jeanne.
    lease_slack_channel: str = "C0C7N48M0KE"  # #legal-lease-updates
    lease_test_channel: str = ""
    # Slack user ids whose click / ✅ / reply counts. Comma-separated. Empty = nobody.
    lease_approver_ids: str = ""
    # Who is told about everything an approver posts, every approval and every
    # failure (leases/inbox.py). A user id means a DM from the bot. Default: Chip.
    lease_alert_channel: str = "U0645F5KJCQ"
    # Where approved proposals become issues. Issue creation is a DRY RUN until
    # LEASE_ISSUE_DRY_RUN=false: the thread says what would have been created.
    lease_issue_repo: str = "turbotenant/main"
    lease_issue_labels: str = "Leasing Team"
    lease_issue_project: str = "turbotenant/22"  # org/number of the Projects board; "" = skip
    lease_issue_dry_run: bool = True
    # GitHub App (preferred for lease_issue_repo): the server signs a JWT with the
    # app's private key and swaps it for a 1-hour installation token, refreshed
    # automatically. All three must be set to use it. The private key is the
    # whole .pem text; literal "\n" sequences are accepted. Set from Chip's Mac only.
    lease_github_app_id: str = ""
    lease_github_app_installation_id: str = ""
    lease_github_app_private_key: str = ""
    # Fixed fine-grained token. Fallback for lease_issue_repo when the app isn't
    # set, and what test issues in lease_test_issue_repo use when the app is set
    # (the app is installed on turbotenant/main only). Set from Chip's Mac only.
    lease_github_token: str = ""
    # Test proposals go to this repo instead, so a test never touches turbotenant/main.
    lease_test_issue_repo: str = "chiphanna-foco/jeanne-machine"

    @property
    def async_database_url(self) -> str:
        return _normalize_database_url(self.database_url)

    @property
    def sync_database_url(self) -> str:
        """For Alembic and table creation (sync driver).

        Names psycopg2 explicitly: SQLAlchemy 2.1 maps a bare postgresql://
        to psycopg (v3), which isn't installed, so startup migrations failed.
        """
        url = self.database_url
        url = re.sub(r"^postgres(ql)?(\+\w+)?://", "postgresql+psycopg2://", url)
        return url

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def legiscan_states_list(self) -> list[str]:
        """Lowercase two-letter states LegiScan handles directly (gap states)."""
        return [s.strip().lower() for s in self.legiscan_states.split(",") if s.strip()]

    @property
    def legiscan_effective_budget(self) -> int:
        """Monthly LegiScan ceiling we enforce: the configured budget, clamped
        to 85% of the plan limit so manual runs and probes keep headroom."""
        return max(0, min(self.legiscan_monthly_budget, int(self.legiscan_plan_limit * 0.85)))

    @property
    def legiscan_search_queries_list(self) -> list[str]:
        """Standing search queries; falls back to the adapter's default set."""
        custom = [q.strip() for q in self.legiscan_search_queries.split(",") if q.strip()]
        if custom:
            return custom
        from adapters.legiscan_search import DEFAULT_QUERIES

        return list(DEFAULT_QUERIES)


settings = Settings()
