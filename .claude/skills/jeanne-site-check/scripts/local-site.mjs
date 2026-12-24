// Runs the Jeanne Machine site on this machine, signed in, with a stand-in API.
//
// Sign-in: the site runs with a random AUTH_SECRET made for this run, and the
// browser gets a session cookie signed with that secret. The app's own sign-in
// code runs unchanged, and the cookie is useless on the live site, which has a
// different secret. Do not add a sign-in bypass to the app instead.
//
// API: every /backend/* call goes to a stand-in on localhost, so clicking
// Approve or an Admin button here never reaches production.

import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { existsSync } from "node:fs";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { respond as defaultRespond } from "./fixtures.mjs";

const WEB_DIR = resolve(dirname(fileURLToPath(import.meta.url)), "../../../../tt-policy-tracker/web");
const SESSION_COOKIE = "authjs.session-token"; // Auth.js name over plain http
const START_TIMEOUT_MS = 60_000;

const requireHere = createRequire(import.meta.url); // honors NODE_PATH, where the cloud image keeps Playwright
const requireWeb = createRequire(resolve(WEB_DIR, "package.json"));

function loadPlaywright() {
  try {
    return requireHere("playwright");
  } catch {
    throw new Error("Playwright for Node was not found. Claude's cloud container has it; elsewhere install it globally and set NODE_PATH.");
  }
}

function listen(server) {
  return new Promise((ok, fail) => {
    server.once("error", fail);
    server.listen(0, "127.0.0.1", () => ok(server.address().port));
  });
}

async function freePort() {
  const server = createServer();
  const port = await listen(server);
  await new Promise((done) => server.close(done));
  return port;
}

async function startApi(respond) {
  const calls = [];
  const server = createServer((req, res) => {
    const url = new URL(req.url, "http://localhost");
    const answer = respond(req.method, url.pathname, url.searchParams);
    calls.push({ method: req.method, path: url.pathname, query: url.search, known: answer !== undefined });
    req.resume();
    res.writeHead(answer ? (answer.status ?? 200) : 404, { "content-type": "application/json" });
    res.end(JSON.stringify(answer ? answer.body : { error: `No fixture for ${req.method} ${url.pathname}` }));
  });
  const port = await listen(server);
  return { calls, url: `http://127.0.0.1:${port}`, close: () => new Promise((done) => server.close(done)) };
}

async function startWeb(apiUrl, secret) {
  if (!existsSync(resolve(WEB_DIR, "node_modules/next"))) {
    throw new Error(`Site packages are missing. Run: npm ci --prefix ${WEB_DIR}`);
  }
  const port = await freePort();
  let log = "";
  const child = spawn(process.execPath, [requireWeb.resolve("next/dist/bin/next"), "dev", "-H", "127.0.0.1", "-p", String(port)], {
    cwd: WEB_DIR,
    detached: true, // own process group, so close() also stops Next's workers
    stdio: ["ignore", "pipe", "pipe"],
    // Set every value the app reads. These win over .env files and over a real
    // JEANNE_API_KEY in the shell, so a run can't point at production.
    env: {
      ...process.env,
      API_URL: apiUrl,
      NEXT_PUBLIC_API_URL: apiUrl,
      JEANNE_API_KEY: "local-check",
      AUTH_SECRET: secret,
      AUTH_GOOGLE_ID: "local-check",
      AUTH_GOOGLE_SECRET: "local-check",
      AUTH_URL: "",
      NEXTAUTH_URL: "",
      NEXT_TELEMETRY_DISABLED: "1",
    },
  });
  for (const stream of [child.stdout, child.stderr]) stream.on("data", (d) => (log += d));

  const exited = new Promise((done) => child.once("exit", done));
  const close = async () => {
    try {
      process.kill(-child.pid, "SIGTERM");
    } catch {
      // already gone
    }
    await exited;
  };

  const url = `http://localhost:${port}`;
  const deadline = Date.now() + START_TIMEOUT_MS;
  while (Date.now() < deadline && child.exitCode === null) {
    try {
      if ((await fetch(`${url}/signin`)).ok) return { url, close, log: () => log };
    } catch {
      // not listening yet
    }
    await new Promise((r) => setTimeout(r, 300));
  }
  await close();
  throw new Error(`The site did not start.\n${log}`);
}

/**
 * Start the stand-in API, the site and a browser.
 *
 * Options:
 *   respond  answer API calls yourself; fall back to `respond` from fixtures.mjs
 *   email    who is signed in
 *   context  Playwright context options, such as { viewport }
 *
 * Returns { url, page, context, signedOutContext(), apiCalls, serverLog(), close() }.
 */
export async function startLocalSite({ respond = defaultRespond, email = "local-check@turbotenant.com", context: contextOptions = {} } = {}) {
  const { chromium } = loadPlaywright();
  const secret = randomBytes(32).toString("hex");
  const cleanups = [];
  const close = async () => {
    while (cleanups.length) await cleanups.pop()();
  };

  try {
    const api = await startApi(respond);
    cleanups.push(api.close);
    const web = await startWeb(api.url, secret);
    cleanups.push(web.close);
    const browser = await chromium.launch();
    cleanups.push(() => browser.close());

    const { encode } = requireWeb("next-auth/jwt");
    const token = await encode({ token: { email, name: "Local check" }, secret, salt: SESSION_COOKIE });

    const context = await browser.newContext(contextOptions);
    await context.addCookies([{ name: SESSION_COOKIE, value: token, url: web.url, httpOnly: true, sameSite: "Lax" }]);
    // The Admin panel asks for a token in a browser prompt; give it a dummy.
    await context.addInitScript(() => localStorage.setItem("jm_admin_token", "local-check"));

    return {
      url: web.url,
      page: await context.newPage(),
      context,
      signedOutContext: () => browser.newContext(contextOptions),
      apiCalls: api.calls,
      serverLog: web.log,
      close,
    };
  } catch (e) {
    await close();
    throw e;
  }
}
