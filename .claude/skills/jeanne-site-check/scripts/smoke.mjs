// Opens every page of the local site in a real browser and reports problems.
// Usage: node smoke.mjs [screenshot-folder]
// Exits 1 if any check fails.

import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { startLocalSite } from "./local-site.mjs";

const shots = process.argv[2] || "/tmp/jeanne-site-check";
mkdirSync(shots, { recursive: true });

// `expect` must come from fixture data. The footer is on every page, so text in it
// (such as "Washington") proves nothing.
const PAGES = [
  { name: "feed", path: "/", expect: "Sample bill 1" },
  { name: "states", path: "/states", expect: "tracked item" },
  { name: "state-guide", path: "/states/WA", expect: "Sample law" },
  { name: "laws", path: "/laws", expect: "Security Deposit" },
  { name: "drafts", path: "/drafts", expect: "Sample draft" },
];

let failed = 0;
async function check(name, run) {
  try {
    await run();
    console.log(`ok    ${name}`);
  } catch (e) {
    failed++;
    console.log(`FAIL  ${name}: ${e.message.split("\n")[0]}`);
  }
}
const must = (ok, message) => {
  if (!ok) throw new Error(message);
};

const site = await startLocalSite();
try {
  const { page, url, apiCalls } = site;
  page.setDefaultTimeout(15_000);
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("console", (m) => m.type() === "error" && errors.push(m.text()));

  await check("signed out: pages go to /signin, API calls get 401", async () => {
    const context = await site.signedOutContext();
    const visitor = await context.newPage();
    await visitor.goto(url);
    must(new URL(visitor.url()).pathname === "/signin", `landed on ${visitor.url()}`);
    const api = await context.request.get(`${url}/backend/api/items`);
    must(api.status() === 401, `API answered ${api.status()}`);
    await context.close();
  });

  for (const { name, path, expect } of PAGES) {
    await check(`page ${path}`, async () => {
      errors.length = 0;
      await page.goto(url + path);
      await page.getByText(expect).first().waitFor();
      await page.waitForLoadState("networkidle");
      await page.screenshot({ path: join(shots, `${name}.png`), fullPage: true });
      must(!errors.length, `browser errors: ${errors.join(" | ")}`);
    });
  }

  await check("feed tabs filter the list", async () => {
    await page.goto(url);
    await page.getByRole("tab", { name: "Monitor" }).click();
    await page.getByText("Sample bill 2").waitFor();
    must((await page.getByText("Sample bill 1").count()) === 0, "Act Now item still showing");
  });

  await check("a draft opens and Approve is sent", async () => {
    await page.goto(`${url}/drafts`);
    await page.getByRole("button", { name: /Sample draft/ }).click();
    const body = page.locator(".draft-body");
    await body.getByRole("heading", { name: "Sample heading" }).waitFor();
    must((await body.locator("ol > li").count()) === 2, "numbered list is not formatted");
    must((await body.getByRole("cell", { name: "21 days" }).count()) === 1, "table is not formatted");
    must((await body.getByRole("link", { name: "sample link" }).getAttribute("href")) === "https://example.com/law", "link is not formatted");
    await page.screenshot({ path: join(shots, "draft-open.png") });
    await page.getByRole("button", { name: "Approve", exact: true }).click();
    await page.getByRole("button", { name: "Mark Published" }).waitFor();
    must(
      apiCalls.some((c) => c.method === "POST" && c.path === "/api/drafts/11/status" && c.query === "?new_status=approved"),
      "no approve call reached the API",
    );
  });

  await check("Admin panel opens", async () => {
    await page.goto(url);
    await page.getByRole("button", { name: "Open admin controls" }).click();
    await page.getByText("Pull New Data").first().waitFor();
    await page.screenshot({ path: join(shots, "admin.png") });
  });

  await check("every API call has a fixture", async () => {
    const missing = [...new Set(apiCalls.filter((c) => !c.known).map((c) => `${c.method} ${c.path}`))];
    must(!missing.length, `add to fixtures.mjs: ${missing.join(", ")}`);
  });
} finally {
  await site.close();
}

console.log(`\nScreenshots: ${shots}`);
console.log(failed ? `${failed} check(s) failed` : "All checks passed");
process.exitCode = failed ? 1 : 0;
