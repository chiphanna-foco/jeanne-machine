"""Guarded client for the TurboTenant WordPress MCP (dev team's tt-wp-mcp plugin).

HARD RULE: Jeanne Machine never publishes to turbotenant.com. The token we
hold CAN publish (service account "AI Content Manager"), so the guard lives
here, in code, not in the token's role:

  * Only the read tools in READ_TOOLS and the two writes in WRITE_TOOLS can be
    called. republish-post, elementor-publish-changes, trash, URL/redirect
    changes, cache purges, preview links, undo, run-ability... are all refused.
  * duplicate-post always creates a status=draft copy.
  * replace-in-post only runs on a copy that THIS client created.
  * `publish`, `status` and `confirm_token` are stripped from every write, so a
    change to anything the public sees can never be confirmed. If the server
    answers confirmation_required we stop: it means the target is live.
"""

from __future__ import annotations

import json
import logging

import httpx

from config import settings

logger = logging.getLogger(__name__)

SITE = "TurboTenant"
PREFIX = "tt-wp-mcp-"
USER_AGENT = "jeanne-machine/1.0 (+https://jeanne-machine.vercel.app)"

READ_TOOLS = {
    "whoami", "get-post", "get-content-rows", "get-post-type-schema",
    "elementor-get-content", "find-in-content", "list-posts", "list-changes",
}
WRITE_TOOLS = {"duplicate-post", "replace-in-post"}
ERROR_CODES = {
    "confirmation_required", "confirmation_invalid", "forbidden", "status_not_allowed",
    "site_required", "wrong_site", "needs_input", "validation_failed", "not_found",
    "approval_pending", "protected_page", "possible_duplicate", "duplicate",
    "would_alter_other_elements", "would_alter_elements", "changed_since",
}
FORBIDDEN_ARGS = {"publish", "status", "confirm_token", "change_request"}


class WPGuardError(Exception):
    """A call the guard refuses. Never caught to retry another way."""


class WPToolError(Exception):
    """The MCP answered with an error (JSON code from the plugin)."""

    def __init__(self, tool: str, payload):
        self.tool = tool
        self.payload = payload
        code = payload.get("code") if isinstance(payload, dict) else None
        self.code = code
        super().__init__(f"{tool}: {code or str(payload)[:300]}")


class WordPressMCP:
    def __init__(self) -> None:
        self.url = (settings.wp_mcp_url or "").strip()
        self._token = (settings.wp_mcp_token or "").strip()
        if not self.url or not self._token:
            raise WPGuardError("WP_MCP_URL / WP_MCP_TOKEN not set")
        self._headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": USER_AGENT,
        }
        self._id = 0
        self._client: httpx.AsyncClient | None = None
        self.copies: set[int] = set()  # draft copies made by this client
        self.log: list[dict] = []  # every call, for the run report

    async def __aenter__(self):
        self._client = httpx.AsyncClient(timeout=120.0, follow_redirects=False)
        await self._rpc("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "jeanne-machine", "version": "1"},
        })
        await self._rpc("notifications/initialized", notify=True)
        return self

    async def __aexit__(self, *exc):
        if self._client:
            await self._client.aclose()

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "[REDACTED]") if self._token else text

    async def _rpc(self, method: str, params: dict | None = None, notify: bool = False):
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self._id += 1
            msg["id"] = self._id
        r = await self._client.post(self.url, headers=self._headers, json=msg)
        sid = r.headers.get("mcp-session-id")
        if sid:
            self._headers["Mcp-Session-Id"] = sid
        if notify:
            return None
        if r.status_code >= 400:
            raise WPToolError(method, {"code": f"http_{r.status_code}", "body": self._scrub(r.text[:300])})
        body = r.text
        if "text/event-stream" in r.headers.get("content-type", ""):
            data = [ln[5:].strip() for ln in body.splitlines() if ln.startswith("data:")]
            body = data[-1] if data else "{}"
        resp = json.loads(body)
        if "error" in resp:
            raise WPToolError(method, resp["error"])
        return resp.get("result")

    async def _call(self, tool: str, args: dict):
        res = await self._rpc("tools/call", {"name": PREFIX + tool, "arguments": args})
        payload = res.get("structuredContent")
        if payload is None:
            text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
            try:
                payload = json.loads(text)
            except ValueError:
                payload = {"text": text}
        self.log.append({"tool": tool, "args": {k: v for k, v in args.items() if k not in ("replace",)},
                         "error": bool(res.get("isError"))})
        code = payload.get("code") if isinstance(payload, dict) else None
        if res.get("isError") or code in ERROR_CODES:
            raise WPToolError(tool, payload)
        return payload

    # ---- reads ---------------------------------------------------------
    async def read(self, tool: str, **args):
        if tool not in READ_TOOLS:
            raise WPGuardError(f"read tool not allowed: {tool}")
        return await self._call(tool, args)

    # ---- the only two writes -------------------------------------------
    async def duplicate_as_draft(self, post_id: int, title: str, dry_run: bool = False) -> dict:
        args = {"id": int(post_id), "title": title, "status": "draft", "site": SITE}
        if dry_run:
            args["dry_run"] = True
        out = await self._call("duplicate-post", args)
        if not dry_run:
            copy_id = _find_int(out, ("copy_id", "id", "post_id"))
            if not copy_id or int(copy_id) == int(post_id):
                raise WPGuardError(f"duplicate-post returned no new copy id: {str(out)[:300]}")
            self.copies.add(int(copy_id))
            out["_copy_id"] = int(copy_id)
        return out

    async def dry_run_replace_on_original(self, post_id: int, version: str, find: str,
                                          replace: str) -> dict:
        """Dry run ONLY (nothing is written): checks the text matches before we
        make a copy, so a failed edit never leaves an empty draft copy behind."""
        args = {"id": int(post_id), "version": version, "find": find, "replace": replace,
                "site": SITE, "dry_run": True}
        return await self._call("replace-in-post", args)

    async def replace_in_copy(self, copy_id: int, version: str, find: str, replace: str,
                              dry_run: bool = False) -> dict:
        if int(copy_id) not in self.copies:
            raise WPGuardError(f"post {copy_id} is not a draft copy made in this run")
        args = {"id": int(copy_id), "version": version, "find": find, "replace": replace, "site": SITE}
        if dry_run:
            args["dry_run"] = True
        assert not (FORBIDDEN_ARGS & args.keys())
        return await self._call("replace-in-post", args)


def _find_int(obj, keys) -> int | None:
    """First integer under one of `keys`, searching nested dicts (post/copy)."""
    if isinstance(obj, dict):
        for k in ("copy", "post", "result"):
            if isinstance(obj.get(k), dict):
                v = _find_int(obj[k], keys)
                if v:
                    return v
        for k in keys:
            v = obj.get(k)
            if isinstance(v, int) or (isinstance(v, str) and v.isdigit()):
                return int(v)
    return None
