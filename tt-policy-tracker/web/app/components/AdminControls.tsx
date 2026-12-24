"use client";

import { useEffect, useState } from "react";

// Site access is Google sign-in (middleware.ts). Admin actions still need
// ADMIN_TOKEN, which the Railway /admin/* endpoints check via ?token=. It is
// asked for once, the first time the admin panel is opened, and kept in this
// browser only. The old site password (jm_site_password) was the same token,
// so it is picked up if present.
const ADMIN_TOKEN_KEY = "jm_admin_token";
const LEGACY_PASSWORD_KEY = "jm_site_password";

function readAdminToken(): string {
  try {
    return (
      window.localStorage.getItem(ADMIN_TOKEN_KEY) ||
      window.localStorage.getItem(LEGACY_PASSWORD_KEY) ||
      ""
    );
  } catch {
    return "";
  }
}

function ensureAdminToken(): string {
  let token = readAdminToken();
  if (!token) {
    token = (window.prompt("Admin token (ADMIN_TOKEN) for admin actions:") || "").trim();
    if (token) {
      try {
        window.localStorage.setItem(ADMIN_TOKEN_KEY, token);
      } catch {
        // storage blocked: token lives for this action only
      }
    }
  }
  return token;
}

function clearAdminToken() {
  try {
    window.localStorage.removeItem(ADMIN_TOKEN_KEY);
    window.localStorage.removeItem(LEGACY_PASSWORD_KEY);
  } catch {
    // ignore
  }
}

// All API calls go through the authenticated Vercel proxy.
function backend(path: string): string {
  return `/backend${path}`;
}

interface PipelineStatus {
  running: boolean;
  last_run: string | null;
  last_result: Record<string, unknown> | null;
}

interface DbStats {
  total_raw_documents: number;
  total_enriched_items: number;
  unenriched_remaining: number;
}

interface Action {
  key: string;
  label: string;
  description: string;
  path: string;
  confirmText?: string;
  icon: string;
  // Read-only data endpoints: show the JSON response inline instead of a
  // "started" message, and stay enabled even while a pipeline is running.
  view?: boolean;
  // Asks for one value before running, appended to `path` as `name=value`
  // (commas split into repeated params).
  ask?: { name: string; prompt: string };
}

const ACTIONS: Action[] = [
  {
    key: "ingest",
    label: "Pull New Data",
    description: "Fetch last 30 days from Congress, state legislatures, and federal agencies.",
    path: "/admin/run-pipeline?days_back=30&batch_size=50",
    icon: "🔄",
  },
  {
    key: "enrich",
    label: "Run AI Analysis",
    description: "Run Haiku + Sonnet on un-processed raw documents.",
    path: "/admin/run-enrich?batch_size=50&min_confidence=0.5",
    icon: "🧠",
  },
  {
    key: "refresh-laws",
    label: "Refresh Current Laws",
    description: "Regenerate the jurisdiction × topic law repository.",
    path: "/admin/refresh-laws?min_items=1&max_pairs=50",
    icon: "📚",
  },
  {
    key: "weekly-full",
    label: "Run Full Weekly Pipeline",
    description: "Ingest → enrich → refresh laws → Slack digest (budget-capped). Matches Friday cron.",
    path: "/admin/cron-weekly-full",
    confirmText: "This runs the complete weekly pipeline (ingest + enrich + laws + Slack). Continue?",
    icon: "⚡",
  },
  {
    key: "slack",
    label: "Send Slack Digest",
    description: "Send the compact digest now (covers everything since the last post). Capped at 2 posts/week — if the budget's spent, it's skipped.",
    path: "/admin/send-slack-digest?frequency=weekly",
    icon: "💬",
  },
  {
    key: "slack-budget",
    label: "View Slack Budget",
    description: "This week's digest posts vs. the 2/week cap, and whether real-time per-sweep alerts are on.",
    path: "/admin/slack-budget",
    icon: "🧮",
    view: true,
  },
  {
    key: "drafts",
    label: "Generate Blog Drafts",
    description: "Create AI-written blog drafts from high-impact items.",
    path: "/admin/generate-drafts?min_impact=high&max_drafts=5",
    icon: "✍️",
  },
  {
    key: "drain",
    label: "Drain Enrichment Backlog",
    description: "Clear everything awaiting analysis. A keyword gate skips obvious non-housing docs before Haiku to save cost. Slack-pings when done.",
    path: "/admin/drain-enrich?batch_size=500",
    confirmText: "This clears the entire analysis backlog. A keyword pre-filter avoids Haiku on off-topic docs, but housing docs still cost Haiku calls. Continue?",
    icon: "🚰",
  },
  {
    key: "backfill-wa",
    label: "Backfill Washington",
    description: "Pull all WA bills (180 days) direct from WSL. ~20 min, then enrich.",
    path: "/admin/run-pipeline?days_back=180&state=wa&batch_size=10",
    confirmText: "Pulls every WA bill from the last 180 days direct from WSL (~20 min). Continue?",
    icon: "🏛️",
  },
  {
    key: "refresh-cpi",
    label: "Refresh CPI Data",
    description: "Pull latest CPI-U from BLS for CA + Oregon rent caps. Slack-pings when done.",
    path: "/admin/refresh-cpi",
    icon: "📈",
  },
  {
    key: "effective-alerts",
    label: "Send Effective-Date Alerts",
    description: "Slack a heads-up about items taking effect in the next 90 days. Marks them so they're alerted once.",
    path: "/admin/cron-effective-alerts",
    confirmText: "This sends a Slack message and marks items as alerted. Use the preview button first to see what would go out. Continue?",
    icon: "⏰",
  },
  {
    key: "effective-preview",
    label: "Preview Effective-Date Alerts",
    description: "Dry-run: show items that would be alerted, without sending Slack or marking them.",
    path: "/admin/cron-effective-alerts?dry_run=true",
    icon: "🔍",
    view: true,
  },
  {
    key: "view-cpi",
    label: "View CPI + Rent Caps",
    description: "Current CPI readings and computed CA/OR rent caps.",
    path: "/api/cpi",
    icon: "🧮",
    view: true,
  },
  {
    key: "view-stats",
    label: "View Per-State Counts",
    description: "Raw + enriched document counts by state.",
    path: "/admin/stats-by-state",
    icon: "📊",
    view: true,
  },
  {
    key: "legiscan-usage",
    label: "Check LegiScan Usage",
    description: "LegiScan queries used this month vs. the 10,000 free limit, whether LegiScan is paused, and today's search/bill caches.",
    path: "/admin/legiscan-usage",
    icon: "🧾",
    view: true,
  },
  {
    key: "relevance-audit",
    label: "Check Classifier Strictness",
    description: "Last 7 days: per-source relevant rate, rejected docs that name landlord/tenant terms, and a fresh classifier verdict on 20 of them.",
    path: "/admin/relevance-audit?days=7&recheck=20",
    icon: "🔎",
    view: true,
  },
  {
    key: "wp-mcp-probe",
    label: "Check WordPress MCP",
    description: "Read-only: lists the tools the TurboTenant WordPress MCP offers and their settings. Never calls a tool, so it can't create, edit or publish anything.",
    path: "/admin/wp-mcp-probe",
    icon: "🧩",
    view: true,
  },
  {
    key: "page-fix-draft-result",
    label: "Last Page Fix Draft",
    description: "Result of the last page-fix draft: proposed before/after text, checks, and the link to the WordPress draft copy (never published).",
    path: "/admin/page-fix-draft/result",
    icon: "📝",
    view: true,
  },
  {
    key: "reenrich",
    label: "Re-run Dropped Docs",
    description: "Re-enrich docs a run dropped as unparseable (paste the ids from the red run alert). Shows relevant / irrelevant / why it failed again.",
    path: "/admin/reenrich",
    icon: "♻️",
    view: true,
    ask: { name: "external_id", prompt: "External ids to re-run (comma-separated):" },
  },
  {
    key: "migrate",
    label: "Fix Database Columns",
    description: "Re-run the database column updates and show each step. Use when runs fail with \"column ... does not exist\".",
    path: "/admin/migrate",
    icon: "🧱",
    view: true,
  },
  {
    key: "probe-co-bill",
    label: "Probe OpenStates (CO HB26-1196)",
    description: "Ask OpenStates directly what it has for a state/bill — distinguishes a source-coverage gap from an ingestion miss.",
    path: "/admin/os-probe?state=co&identifier=HB26-1196",
    icon: "🛰️",
    view: true,
  },
  {
    key: "inspect-ca-cpi",
    label: "Inspect CA CPI Source",
    description: "Show the raw text of the CA DIR CCPI PDF (for building the parser).",
    path: "/admin/fetch-probe?url=https://www.dir.ca.gov/oprl/CPI/PresentCCPIchange.PDF",
    icon: "🔍",
    view: true,
  },
  {
    key: "inspect-or-cpi",
    label: "Inspect Oregon CPI Source",
    description: "Show the raw text of the Oregon OEA rent-stabilization page.",
    path: "/admin/fetch-probe?url=https://www.oregon.gov/das/oea/pages/rent-stabilization.aspx",
    icon: "🔍",
    view: true,
  },
  {
    key: "lease-approval-check",
    label: "Check Lease Approval Setup",
    description: "Slack lease approval: what's set and what's missing, whether issues are a dry run, and the latest proposals with their status and issue links.",
    path: "/admin/lease-approval-check",
    icon: "📝",
    view: true,
  },
  {
    key: "lease-inbox",
    label: "Jeanne's Lease Messages",
    description: "Re-reads Slack now, then lists everything Jeanne posted in #legal-lease-updates or to the bot, what the bot did with each message, and when Chip was told.",
    path: "/admin/lease-inbox?sweep=true",
    icon: "💬",
    view: true,
  },
  {
    key: "lease-test-alert",
    label: "Test Jeanne Alert",
    description: "Send Chip a test DM the same way the bot reports what Jeanne posts. Run it after changing LEASE_ALERT_CHANNEL or the Slack app.",
    path: "/admin/lease-inbox/test-alert",
    icon: "🔔",
    view: true,
  },
  {
    key: "lease-test-post",
    label: "Post Test Lease Proposal",
    description: "Post a made-up TEST proposal to the lease test channel (never #legal-lease-updates). Approve it there to test the flow; a test issue goes to jeanne-machine, not turbotenant/main.",
    path: "/admin/lease-proposals/test-post",
    confirmText: "Post a TEST lease proposal to the test channel or DM?",
    icon: "🧪",
    view: true,
  },
];

function formatTimestamp(iso: string | null): string {
  if (!iso) return "never";
  try {
    return new Date(iso).toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
  } catch {
    return iso;
  }
}

function appendToken(path: string, token: string): string {
  if (!token) return path;
  const separator = path.includes("?") ? "&" : "?";
  return `${path}${separator}token=${encodeURIComponent(token)}`;
}

export function AdminControls() {
  const [open, setOpen] = useState(false);
  const [status, setStatus] = useState<PipelineStatus | null>(null);
  const [dbStats, setDbStats] = useState<DbStats | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const fetchStatus = async () => {
    try {
      const resp = await fetch(backend(appendToken("/admin/pipeline-status", readAdminToken())));
      if (resp.ok) {
        const data = await resp.json();
        setStatus(data);
      }
    } catch {
      // ignore
    }
  };

  const fetchDbStats = async () => {
    try {
      const resp = await fetch(backend(appendToken("/admin/db-stats", readAdminToken())));
      if (resp.ok) {
        setDbStats(await resp.json());
      }
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    if (!open) return;
    fetchStatus();
    fetchDbStats();
    const interval = setInterval(() => {
      fetchStatus();
      fetchDbStats();
    }, 4000);
    return () => clearInterval(interval);
  }, [open]);

  const trigger = async (action: Action) => {
    if (action.confirmText && !confirm(action.confirmText)) return;
    const token = ensureAdminToken();
    if (!token) {
      setMessage(`${action.label}: an admin token is needed for this action.`);
      return;
    }
    let path = action.path;
    if (action.ask) {
      const values = (window.prompt(action.ask.prompt) || "")
        .split(",")
        .map((v) => v.trim())
        .filter(Boolean);
      if (!values.length) return;
      const query = values
        .map((v) => `${action.ask!.name}=${encodeURIComponent(v)}`)
        .join("&");
      path = `${path}${path.includes("?") ? "&" : "?"}${query}`;
    }
    setBusy(true);
    setMessage(null);
    try {
      const resp = await fetch(backend(appendToken(path, token)));
      const data = await resp.json();
      if (resp.ok) {
        if (action.view) {
          setMessage(`${action.label}:\n${JSON.stringify(data, null, 2)}`);
        } else {
          setMessage(`${action.label}: ${data.message || "Started"}`);
        }
      } else if (resp.status === 403) {
        clearAdminToken();
        setMessage(`Admin token rejected. Click the action again to enter it.`);
      } else {
        setMessage(`${action.label} failed: ${data.error || resp.statusText}`);
      }
    } catch {
      setMessage(`${action.label} failed: network error`);
    } finally {
      setBusy(false);
      fetchStatus();
      fetchDbStats();
    }
  };

  if (!open) {
    return (
      <button
        onClick={() => {
          ensureAdminToken();
          setOpen(true);
        }}
        aria-label="Open admin controls"
        style={{
          position: "fixed",
          bottom: 20,
          right: 20,
          padding: "10px 18px",
          background: "linear-gradient(135deg, #1e3a8a 0%, #1e40af 100%)",
          color: "#fff",
          border: "none",
          borderRadius: 999,
          fontSize: 13,
          fontWeight: 600,
          cursor: "pointer",
          boxShadow: "0 8px 24px rgba(30,58,138,0.35)",
          zIndex: 40,
          display: "flex",
          alignItems: "center",
          gap: 8,
          transition: "transform 160ms ease",
        }}
        onMouseEnter={(e) => (e.currentTarget.style.transform = "translateY(-2px)")}
        onMouseLeave={(e) => (e.currentTarget.style.transform = "translateY(0)")}
      >
        <span style={{ fontSize: 15 }}>⚙️</span> Admin
      </button>
    );
  }

  const running = status?.running;
  const lastResult = status?.last_result;

  return (
    <div
      style={{
        position: "fixed",
        bottom: 20,
        right: 20,
        width: 380,
        maxHeight: "82vh",
        overflowY: "auto",
        background: "#fff",
        borderRadius: 14,
        boxShadow: "0 20px 50px rgba(15,23,42,0.2), 0 8px 16px rgba(15,23,42,0.08)",
        zIndex: 40,
        padding: 18,
        border: "1px solid var(--color-border)",
      }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 14 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <div
            style={{
              width: 28,
              height: 28,
              borderRadius: 8,
              background: "linear-gradient(135deg, #1e3a8a 0%, #1e40af 100%)",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              color: "#fff",
              fontSize: 14,
            }}
          >
            ⚙️
          </div>
          <h3 style={{ margin: 0, fontSize: 14, fontWeight: 700 }}>Admin Controls</h3>
        </div>
        <button
          onClick={() => setOpen(false)}
          aria-label="Close"
          style={{
            background: "#f1f5f9",
            border: "none",
            width: 28,
            height: 28,
            borderRadius: 8,
            fontSize: 14,
            cursor: "pointer",
            color: "var(--color-text-muted)",
          }}
        >
          ×
        </button>
      </div>

      {/* Status card */}
      <div
        style={{
          background: running ? "linear-gradient(135deg, #fef3c7 0%, #fde68a 100%)" : "#f8fafc",
          borderRadius: 10,
          padding: "10px 14px",
          fontSize: 11,
          marginBottom: 14,
          border: `1px solid ${running ? "#fcd34d" : "var(--color-border)"}`,
        }}
      >
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <span style={{ fontWeight: 700, color: running ? "#92400e" : "var(--color-text-muted)", display: "flex", alignItems: "center", gap: 6 }}>
            {running ? (
              <>
                <span
                  style={{
                    display: "inline-block",
                    width: 8,
                    height: 8,
                    borderRadius: "50%",
                    background: "#d97706",
                    animation: "pulse 1.4s ease-in-out infinite",
                  }}
                />
                Pipeline running...
              </>
            ) : (
              <>
                <span style={{ display: "inline-block", width: 8, height: 8, borderRadius: "50%", background: "#94a3b8" }} />
                Idle
              </>
            )}
          </span>
          <span style={{ fontSize: 10, color: "var(--color-text-subtle)" }}>
            Last: {formatTimestamp(status?.last_run ?? null)}
          </span>
        </div>
        {lastResult && !running && (
          <pre
            style={{
              margin: "8px 0 0 0",
              fontSize: 10,
              lineHeight: 1.4,
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              maxHeight: 100,
              overflowY: "auto",
              fontFamily: "var(--font-mono)",
              background: "rgba(255,255,255,0.6)",
              padding: 8,
              borderRadius: 6,
            }}
          >
            {JSON.stringify(lastResult, null, 2)}
          </pre>
        )}
      </div>

      {/* AI analysis progress */}
      {dbStats && (() => {
        const total = dbStats.total_raw_documents || 0;
        const remaining = dbStats.unenriched_remaining || 0;
        const analyzed = Math.max(total - remaining, 0);
        const pct = total > 0 ? Math.round((analyzed / total) * 100) : 0;
        return (
          <div
            style={{
              background: "#f8fafc",
              borderRadius: 10,
              padding: "10px 14px",
              marginBottom: 14,
              border: "1px solid var(--color-border)",
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", marginBottom: 6 }}>
              <span style={{ fontWeight: 700, fontSize: 11, color: "var(--color-text-muted)" }}>
                AI Analysis Progress
              </span>
              <span style={{ fontSize: 11, fontWeight: 700, color: "var(--color-primary)" }}>{pct}%</span>
            </div>
            <div style={{ height: 8, background: "#e2e8f0", borderRadius: 999, overflow: "hidden" }}>
              <div
                style={{
                  width: `${pct}%`,
                  height: "100%",
                  background: "linear-gradient(135deg, #1e3a8a 0%, #1e40af 100%)",
                  borderRadius: 999,
                  transition: "width 400ms ease",
                }}
              />
            </div>
            <div style={{ display: "flex", justifyContent: "space-between", marginTop: 8, fontSize: 11, color: "var(--color-text-muted)" }}>
              <span>
                <strong style={{ color: "#b45309" }}>{remaining.toLocaleString()}</strong> awaiting analysis
              </span>
              <span>
                {analyzed.toLocaleString()} analyzed · <strong>{(dbStats.total_enriched_items || 0).toLocaleString()}</strong> relevant
              </span>
            </div>
          </div>
        );
      })()}

      {message && (
        <div
          style={{
            background: "#eff6ff",
            border: "1px solid #bfdbfe",
            color: "#1e40af",
            borderRadius: 8,
            padding: "8px 12px",
            fontSize: 12,
            marginBottom: 12,
            lineHeight: 1.5,
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            maxHeight: 240,
            overflowY: "auto",
            fontFamily: message.includes("{") ? "var(--font-mono)" : "inherit",
          }}
        >
          {message}
        </div>
      )}

      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        {ACTIONS.map((action) => (
          <button
            key={action.key}
            onClick={() => trigger(action)}
            disabled={busy || (!!running && !action.view)}
            style={{
              textAlign: "left",
              padding: "10px 12px",
              background: "#fff",
              border: "1px solid var(--color-border)",
              borderRadius: 10,
              cursor: busy || (running && !action.view) ? "not-allowed" : "pointer",
              opacity: busy || (running && !action.view) ? 0.4 : 1,
              display: "flex",
              alignItems: "center",
              gap: 10,
              transition: "background 160ms ease, border-color 160ms ease",
            }}
            onMouseEnter={(e) => {
              if (busy || (running && !action.view)) return;
              e.currentTarget.style.background = "#f8fafc";
              e.currentTarget.style.borderColor = "var(--color-primary)";
            }}
            onMouseLeave={(e) => {
              e.currentTarget.style.background = "#fff";
              e.currentTarget.style.borderColor = "var(--color-border)";
            }}
          >
            <div
              style={{
                width: 32,
                height: 32,
                borderRadius: 8,
                background: "#f1f5f9",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                fontSize: 16,
                flexShrink: 0,
              }}
            >
              {action.icon}
            </div>
            <div style={{ flex: 1, minWidth: 0 }}>
              <div style={{ fontSize: 13, fontWeight: 600, color: "var(--color-text)" }}>{action.label}</div>
              <div style={{ fontSize: 11, color: "var(--color-text-muted)", marginTop: 1, lineHeight: 1.4 }}>
                {action.description}
              </div>
            </div>
          </button>
        ))}
      </div>

      <div style={{ fontSize: 10, color: "var(--color-text-subtle)", marginTop: 14, lineHeight: 1.5, paddingTop: 12, borderTop: "1px solid var(--color-border)" }}>
        Typical flow: <strong>Pull New Data</strong> → wait → <strong>Run AI Analysis</strong> → <strong>Refresh Laws</strong>.
        Or use <strong>Run Full Weekly Pipeline</strong> for everything at once.
      </div>

      <style>{`
        @keyframes pulse {
          0%, 100% { opacity: 1; transform: scale(1); }
          50% { opacity: 0.5; transform: scale(1.2); }
        }
      `}</style>
    </div>
  );
}
