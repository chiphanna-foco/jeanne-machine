---
name: jeanne-site-check
description: Check the Jeanne Machine website (tt-policy-tracker/web) in a real browser on this machine, already signed in, with a stand-in API. Use before merging any change to the site, or to screenshot or click through one of its pages.
---

# Check the Jeanne Machine site in a browser

Use this for the Jeanne Machine site instead of `webapp-testing`'s `with_server.py`. The site needs Google sign-in and an API, and the scripts here handle both. `webapp-testing` still has the general advice on finding selectors and waiting for pages. Its Python examples need Python Playwright, which Claude's cloud container lacks (it has the Node version, used here).

## Run the standard check

```bash
npm ci --prefix tt-policy-tracker/web        # once per container
node .claude/skills/jeanne-site-check/scripts/smoke.mjs [screenshot-folder]
```

It takes about 20 seconds, opens every page, tries the feed tabs, a draft approval and the Admin panel, and exits 1 if anything fails. Look at the screenshots too: a page can pass and still look wrong.

## Check the thing you changed

The standard check does not know about your change. Write a short script outside the repo that does what a person would do with it:

```js
import { startLocalSite } from "/absolute/path/to/.claude/skills/jeanne-site-check/scripts/local-site.mjs";

const site = await startLocalSite({ context: { viewport: { width: 390, height: 844 } } });
try {
  await site.page.goto(`${site.url}/laws`);
  await site.page.screenshot({ path: "/tmp/laws-phone.png", fullPage: true });
  console.log(site.apiCalls); // what the page asked the API for
} finally {
  await site.close();
}
```

To test an error or an empty list, pass `respond(method, path, query)` and return `{ status, body }` for the calls you care about. Fall back to `respond` from `fixtures.mjs` for the rest.

If you add a page, add it to `PAGES` in `smoke.mjs`. If you add an API call, add its response to `fixtures.mjs`.

## Rules

- **Never add a sign-in bypass to the app**, not even behind an environment variable. The scripts sign their own session cookie with a random secret made for that run, so the app's sign-in code stays as it is.
- **Never point this at the live API.** Approve, vote and Admin buttons would do the real thing. The scripts set `API_URL` to the stand-in themselves.

## What it does not cover

- The Google sign-in screen itself, and who Google lets in.
- The real API. Responses are made up, so a change to the Python API can break the site while this passes. Compare `fixtures.mjs` with the API when you change a response.
