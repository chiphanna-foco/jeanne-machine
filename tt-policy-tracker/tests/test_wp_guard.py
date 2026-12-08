import asyncio

import pytest

from config import settings


@pytest.fixture
def wp(monkeypatch):
    monkeypatch.setattr(settings, "wp_mcp_url", "https://example.invalid/mcp")
    monkeypatch.setattr(settings, "wp_mcp_token", "tok")
    from wordpress.wp_mcp import WordPressMCP

    c = WordPressMCP()
    calls = []

    async def fake_call(tool, args):
        calls.append((tool, args))
        return {"copy": {"id": 99}} if tool == "duplicate-post" else {"ok": True}

    c._call = fake_call
    c.calls = calls
    return c


def test_publish_tools_refused(wp):
    from wordpress.wp_mcp import WPGuardError

    for tool in ("republish-post", "elementor-publish-changes", "trash-post", "purge-site-cache",
                 "update-post", "create-preview-link", "run-ability"):
        with pytest.raises(WPGuardError):
            asyncio.run(wp.read(tool, id=1))


def test_duplicate_forces_draft_and_tracks_copy(wp):
    out = asyncio.run(wp.duplicate_as_draft(5, "t"))
    tool, args = wp.calls[0]
    assert tool == "duplicate-post" and args["status"] == "draft" and "confirm_token" not in args
    assert out["_copy_id"] == 99 and 99 in wp.copies


def test_replace_only_on_own_copy(wp):
    from wordpress.wp_mcp import WPGuardError

    with pytest.raises(WPGuardError):
        asyncio.run(wp.replace_in_copy(5, "v", "a", "b"))
    asyncio.run(wp.duplicate_as_draft(5, "t"))
    asyncio.run(wp.replace_in_copy(99, "v", "a", "b"))
    tool, args = wp.calls[-1]
    assert tool == "replace-in-post" and args["id"] == 99
    assert not ({"publish", "status", "confirm_token"} & args.keys())


def test_validate_edits():
    from wordpress.page_fix_drafter import validate_edits

    page = {"post": {"content": "<li>Grace period: 4 days.</li>"}}
    assert validate_edits(page, [{"find": "<li>Grace period: 4 days.</li>", "replace": "x"}]) == []
    assert validate_edits(page, [{"find": "not there at all", "replace": "x"}])


def test_page_fix_summary_uses_applied_or_proposal():
    from api.main import _page_fix_summary

    rep = {"url": "/x/", "bill": "B", "result": "ok",
           "proposal": {"edits": [{"section": "S", "find": "a", "replace": "b"}], "needs_human_check": ["c"]},
           "copy": {"edit_link": "E", "status": "draft", "see_it": {"open": {"url": "P"}}},
           "applied": [{"section": "S", "before": "a", "after": "b"}]}
    s = _page_fix_summary(rep)
    assert s["draft_created"] and s["preview_url"] == "P" and s["edit_url"] == "E"
    assert s["changes"] == [{"section": "S", "before": "a", "after": "b"}]


def test_dry_run_on_original_is_always_dry(wp):
    asyncio.run(wp.dry_run_replace_on_original(5, "v", "a", "b"))
    tool, args = wp.calls[-1]
    assert tool == "replace-in-post" and args["dry_run"] is True and args["id"] == 5
    assert "confirm_token" not in args
