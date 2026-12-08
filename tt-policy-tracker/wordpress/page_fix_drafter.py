"""Turn a flagged turbotenant.com page fix into a WordPress DRAFT COPY.

Flow (never publishes; see wordpress/wp_mcp.py for the guard):
  1. Read the live page (get-post, plus its content rows or Elementor texts).
  2. Opus proposes 1-3 exact find/replace edits for the flagged section only,
     each "find" copied verbatim from the stored page.
  3. We check every "find" occurs in what we read, then duplicate-post makes
     a status=draft copy and replace-in-post applies the edits to the COPY.
  4. Return a review packet: page, before/after, bill + source, copy links.
A person reviews the copy and republishes it themselves.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

from config import settings
from enrichment.claude_client import create_json
from wordpress.wp_mcp import WordPressMCP, WPGuardError, WPToolError

logger = logging.getLogger(__name__)

MAX_EDITS = 3
MAX_FIND = 200
MAX_REPLACE = 2000
MAX_PAGE_CHARS = 120_000

SYSTEM = """You fix one section of a TurboTenant web page so it matches a new law.

You get: the page as stored in WordPress (JSON; text fields may contain HTML),
the flagged problem, the bill, and its official source link.

Return 1-3 edits. Each edit is an exact find/replace on the stored text:
- "find" MUST be copied character for character from one text value in the
  page JSON (same HTML tags, entities, spacing, letter case), 20-200
  characters, and must identify a single place. Prefer a whole sentence or a
  whole list item.
- "replace" is what goes in its place, in the same format (keep the HTML
  structure: if find is inside a <li>, a new bullet is a new <li>...</li>).
  To ADD text, make replace = find + the new text (or new text + find).
- Change only what the law requires. Match the page's voice and formatting.
  Use the bill number and year in the new text, as the page does elsewhere.
- Never invent facts, dates, section numbers or amounts beyond the problem
  description and the bill's official summary. If a detail (exact effective
  date, conditions) is uncertain, keep the wording general and list it under
  needs_human_check.
- Do not touch anything outside the flagged section."""

SCHEMA = {
    "type": "object",
    "properties": {
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "section": {"type": "string"},
                    "find": {"type": "string"},
                    "replace": {"type": "string"},
                    "why": {"type": "string"},
                },
                "required": ["section", "find", "replace", "why"],
                "additionalProperties": False,
            },
        },
        "needs_human_check": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["edits", "needs_human_check", "summary"],
    "additionalProperties": False,
}


def _strings(obj):
    """Every string value in a nested structure."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def _count(texts: list[str], needle: str) -> int:
    return sum(t.count(needle) for t in texts)


async def read_page(wp: WordPressMCP, url: str) -> dict:
    post = await wp.read("get-post", url=url)
    page: dict = {"post": post}
    if post.get("content_rows"):
        page["content_rows"] = await wp.read("get-content-rows", id=post["id"])
    builder = (post.get("builder") or "")
    if isinstance(builder, dict):
        builder = builder.get("name") or builder.get("type") or ""
    if "elementor" in str(builder).lower():
        page["elementor"] = await wp.read("elementor-get-content", id=post["id"])
    return page


async def propose_edits(page: dict, issue: str, bill: str, source_url: str, section: str,
                        retry_note: str = "") -> dict:
    page_json = json.dumps(page, ensure_ascii=False)[:MAX_PAGE_CHARS]
    prompt = (
        f"FLAGGED SECTION: {section or '(see problem)'}\n\n"
        f"PROBLEM:\n{issue}\n\nBILL: {bill}\nOFFICIAL SOURCE: {source_url}\n\n"
        f"PAGE (stored JSON):\n{page_json}"
    )
    if retry_note:
        prompt += (
            "\n\nYOUR PREVIOUS ANSWER FAILED THESE CHECKS:\n" + retry_note +
            "\nCopy each \"find\" character for character from one string value in the page JSON "
            "above (do not add or guess HTML tags). Use a shorter plain-text span if needed."
        )
    return await create_json(
        f"page fix {bill}",
        schema=SCHEMA,
        model=settings.drafter_model,
        max_tokens=16000,
        timeout=600,
        system=SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )


def validate_edits(page: dict, edits: list[dict]) -> list[str]:
    texts = list(_strings(page))
    problems = []
    if not edits:
        problems.append("no edits proposed")
    if len(edits) > MAX_EDITS:
        problems.append(f"{len(edits)} edits (max {MAX_EDITS})")
    for i, e in enumerate(edits, 1):
        f, r = e.get("find", ""), e.get("replace", "")
        if not (1 <= len(f) <= MAX_FIND):
            problems.append(f"edit {i}: find is {len(f)} chars (1-{MAX_FIND})")
        if len(r) > MAX_REPLACE:
            problems.append(f"edit {i}: replace is {len(r)} chars (max {MAX_REPLACE})")
        n = _count(texts, f)
        if n == 0 and len(f) < 30:
            problems.append(f"edit {i}: find text not on the page")
        # n == 0 for a longer find is left to the dry run on the original:
        # get-post can return long fields shortened, so the server's own match
        # is the real test.
        elif n > (4 if len(f) >= 40 else 2):
            # The same sentence is stored in rows, rendered content and FAQ
            # schema; replace-in-post changes every copy, which is what we want.
            # A short find that repeats is too vague.
            problems.append(f"edit {i}: find text appears {n} times; not specific enough")
        if f == r:
            problems.append(f"edit {i}: replace equals find")
    return problems


def _see_it(out) -> dict:
    s = out.get("see_it") if isinstance(out, dict) else None
    return s if isinstance(s, dict) else {}


async def draft_page_fix(url: str, issue: str, bill: str, source_url: str,
                         section: str = "", create_copy: bool = False) -> dict:
    """create_copy=False: read + propose + validate only (writes nothing)."""
    report: dict = {
        "started": datetime.utcnow().isoformat(),
        "url": url, "bill": bill, "source_url": source_url, "section": section,
        "mode": "draft_copy" if create_copy else "proposal_only",
    }
    async with WordPressMCP() as wp:
        try:
            page = await read_page(wp, url)
            post = page["post"]
            report["post"] = {"id": post.get("id"), "title": post.get("title"),
                              "status": post.get("status"), "type": post.get("type") or post.get("post_type"),
                              "has_content_rows": bool(post.get("content_rows")),
                              "builder": post.get("builder")}
            proposal = await propose_edits(page, issue, bill, source_url, section)
            edits = proposal.get("edits", [])
            report["proposal"] = proposal
            problems = validate_edits(page, edits)
            if problems:  # one retry, telling the model what failed
                report["first_try_problems"] = problems
                proposal = await propose_edits(page, issue, bill, source_url, section,
                                               retry_note="\n".join(problems))
                edits = proposal.get("edits", [])
                report["proposal"] = proposal
                problems = validate_edits(page, edits)
            report["validation_problems"] = problems
            if problems or not create_copy:
                report["result"] = "stopped: validation failed" if problems else "proposal only (nothing written)"
                return report

            # Dry-run every edit on the original first (writes nothing), so an
            # edit WordPress can't apply never leaves an empty draft copy behind.
            for i, e in enumerate(edits, 1):
                dry = await wp.dry_run_replace_on_original(post["id"], post.get("version"), e["find"], e["replace"])
                n = dry.get("replacements") if isinstance(dry, dict) else None
                if not isinstance(n, int) or not (1 <= n <= 4):
                    report["validation_problems"] = [f"edit {i}: dry run on the live page found {n} matches"]
                    report["result"] = "stopped: validation failed"
                    return report

            title = f"[DRAFT law fix {bill}] {post.get('title') if isinstance(post.get('title'), str) else url}"
            dup = await wp.duplicate_as_draft(post["id"], title[:180])
            copy_id = dup["_copy_id"]
            report["copy"] = {"id": copy_id, "see_it": _see_it(dup)}

            applied = []
            for e in edits:
                copy_post = await wp.read("get-post", id=copy_id)
                version = copy_post.get("version")
                dry = await wp.replace_in_copy(copy_id, version, e["find"], e["replace"], dry_run=True)
                done = await wp.replace_in_copy(copy_id, version, e["find"], e["replace"])
                applied.append({"section": e["section"], "before": e["find"], "after": e["replace"],
                                "dry_run": dry, "see_it": _see_it(done)})
            report["applied"] = applied
            final = await wp.read("get-post", id=copy_id)
            report["copy"]["status"] = final.get("status")
            report["copy"]["see_it"] = _see_it(applied[-1]) or report["copy"]["see_it"]
            report["copy"]["edit_link"] = final.get("edit_link") or final.get("edit_url")
            if final.get("status") not in ("draft", None):
                report["warning"] = f"copy status is {final.get('status')!r}, expected draft"
            report["result"] = "draft copy created; live page untouched"
        except (WPGuardError, WPToolError) as e:
            report["result"] = f"stopped: {type(e).__name__}: {e}"
            if isinstance(e, WPToolError):
                report["tool_error"] = e.payload
        finally:
            report["calls"] = wp.log
            report["finished"] = datetime.utcnow().isoformat()
    return report


def review_alert(report: dict) -> str:
    """Slack text for #legal-seo-updates (page-fix content only)."""
    copy = report.get("copy") or {}
    see = copy.get("see_it") or {}
    open_link = (see.get("open") or {}).get("url") if isinstance(see.get("open"), dict) else see.get("open")
    lines = [
        f"*Draft ready for review:* {report['post'].get('title')} ({report['url']})",
        f"Law: {report['bill']} | source: {report['source_url']}",
        f"Draft copy (not live): {open_link or copy.get('edit_link') or copy.get('id')}",
        "",
    ]
    for a in report.get("applied", []):
        lines += [f"*{a['section']}*", f"> Before: {a['before']}", f"> After: {a['after']}", ""]
    checks = (report.get("proposal") or {}).get("needs_human_check") or []
    if checks:
        lines.append("*Please check:* " + "; ".join(checks))
    lines.append("Review the copy and republish it yourself if it's right. Jeanne Machine never publishes.")
    return "\n".join(lines)
