// Made-up API responses for the local site. Shapes follow what the pages in
// tt-policy-tracker/web/app read; update them when an API response changes.

const item = (id, over) => ({
  id,
  title: `Sample bill ${id}: security deposit deadline`,
  summary: "Sample summary. Landlords would have 21 days to return a deposit.",
  impact_score: "high",
  impact_reasoning: "Changes a deadline most landlords rely on.",
  action_needed: "urgent",
  topics: ["security_deposit"],
  source_url: "https://example.com/bill",
  effective_date: "2027-01-01",
  applies_by: "signing_date",
  published_at: "2026-12-01T00:00:00Z",
  discovered_at: "2026-12-02T00:00:00Z",
  jurisdiction_id: 1,
  feedback: null,
  ...over,
});

const ITEMS = [
  item(1),
  item(2, { title: "Sample bill 2: eviction notice period", impact_score: "med", action_needed: "monitor", topics: ["eviction"], applies_by: null }),
  item(3, { title: "Sample bill 3: study committee", impact_score: "low", action_needed: "inform", topics: null, effective_date: null, applies_by: null }),
];

const DRAFT = {
  id: 11,
  policy_item_id: 1,
  content_type: "blog_post",
  title: "Sample draft: new deposit deadline",
  body: [
    "Sample draft body with **bold text** and a [sample link](https://example.com/law).",
    "## Sample heading",
    "1. First step",
    "2. Second step",
    "",
    "| Before | After |",
    "| --- | --- |",
    "| 14 days | 21 days |",
  ].join("\n"),
  seo_description: "Sample description.",
  suggested_tags: ["deposits"],
  status: "draft",
  generated_at: "2026-12-03T00:00:00Z",
};

const SNAPSHOT = {
  id: 21,
  jurisdiction_id: 1,
  topic: "security_deposit",
  headline: "Sample law: return deposits within 21 days",
  summary: "Sample law summary.",
  key_facts: ["21 days to return a deposit"],
  statutory_references: ["Sample Code 1.23"],
  source_item_ids: [1],
  confidence: "high",
  caveats: null,
  updated_at: "2026-12-04T00:00:00Z",
};

const LABELS = { security_deposit: "Security Deposit", eviction: "Eviction" };

/**
 * Answer one API call. Returns { status?, body }, or undefined when there is
 * no fixture for it, which the smoke check reports as a failure.
 */
export function respond(method, path, query) {
  if (method === "GET") {
    if (path === "/api/items") {
      const action = query.get("action_needed");
      const items = ITEMS.filter((i) => !action || i.action_needed === action);
      return { body: { total: items.length, offset: 0, limit: 50, items } };
    }
    if (path === "/api/stats") {
      return { body: { total_items: 3, high_impact_items: 1, total_jurisdictions: 1 } };
    }
    if (path === "/api/states") {
      return { body: { states: [{ state_code: "WA", name: "Washington", item_count: 3, law_topic_count: 1 }] } };
    }
    if (path === "/api/states/WA") {
      return {
        body: { state_code: "WA", name: "Washington", topic_labels: LABELS, rent_caps: [], law_snapshots: [SNAPSHOT], top_items: ITEMS },
      };
    }
    if (path === "/api/laws/matrix") {
      return {
        body: {
          topics: Object.keys(LABELS),
          topic_labels: LABELS,
          jurisdictions: [
            {
              jurisdiction_id: 1,
              jurisdiction_name: "Washington",
              jurisdiction_level: "state",
              state_code: "WA",
              topics: {
                security_deposit: { confidence: "high", headline: SNAPSHOT.headline, snapshot_id: SNAPSHOT.id },
                eviction: null,
              },
            },
          ],
        },
      };
    }
    if (path === "/api/laws") return { body: { snapshots: [SNAPSHOT] } };
    if (path === "/api/drafts") {
      const status = query.get("status");
      return { body: { drafts: !status || status === DRAFT.status ? [DRAFT] : [] } };
    }
    if (path === "/admin/pipeline-status") return { body: { running: false, last_run: null, last_result: null } };
    if (path === "/admin/db-stats") {
      return { body: { total_raw_documents: 3, total_enriched_items: 3, unenriched_remaining: 0 } };
    }
  }
  if (method === "POST") {
    if (/^\/api\/items\/\d+\/feedback$/.test(path)) return { body: { ok: true } };
    if (/^\/api\/items\/\d+\/drafts$/.test(path)) return { body: { status: "exists", draft: { id: DRAFT.id } } };
    if (/^\/api\/drafts\/\d+\/status$/.test(path)) return { body: { ok: true } };
  }
  return undefined;
}
