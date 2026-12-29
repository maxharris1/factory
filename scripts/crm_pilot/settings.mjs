// Disposable CRM fixture only. Restrict navigation and API calls to loopback.
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const origin = "http://127.0.0.1:5175";
const api = "http://127.0.0.1:54341";
const width = Number(process.argv[2]);
assert([390, 1280].includes(width));
assert.equal(process.env.FACTORY_LANE_SLOT, "0");
assert.equal(process.env.VITE_SUPABASE_URL, api);
assert.equal(process.env.PLAYWRIGHT_BASE_URL, origin);

const require = createRequire(process.cwd() + "/package.json");
const { chromium, expect } = require("@playwright/test");
const { createClient } = require("@supabase/supabase-js");
let fixture = "";
for await (const part of process.stdin) {
  fixture += part;
  assert(fixture.length < 4096);
}
const { approver, ordinary, password } = JSON.parse(fixture);
assert(approver.email.endsWith("@example.invalid") && ordinary.email.endsWith("@example.invalid"));
const client = createClient(api, process.env.VITE_SB_PUBLISHABLE_KEY, {
  auth: { persistSession: false, autoRefreshToken: false },
});
const browser = await chromium.launch({ headless: true });
async function login(user) {
  const context = await browser.newContext({
    viewport: { width, height: width === 390 ? 844 : 800 },
    serviceWorkers: "block", locale: "en-US",
  });
  await context.route("**/*", r =>
    [api, origin].includes(new URL(r.request().url()).origin) ? r.continue() : r.abort());
  const page = await context.newPage();
  page.setDefaultTimeout(16000);
  await page.goto(origin);
  await page.getByLabel("Email").fill(user.email);
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.waitForURL(url => !url.hash.includes("login"));
  await page.goto(origin + "/#/settings");
  await page.locator("#google-connections").waitFor();
  return page;
}

const row = (page, account = "sales") => page.locator("#google-connections li")
  .filter({ hasText: account + "@example.invalid" });
const visible = (box, text) => box.getByText(text, { exact: true }).first().waitFor();
const button = (box, name) => box.getByRole("button", { name });
async function inspect(page, status) {
  await visible(row(page), status);
  await visible(row(page, "events"), "Not connected");
  assert.equal(new URL(page.url()).search, "");
  assert.equal(new URL(page.url()).hash, "#/settings");
  const section = page.locator("#google-connections");
  assert(!/credentialRef|SYNTH-TEST|access_token|refresh_token|googleapis\.com\/auth/i.test(await section.innerText()));
  for (const source of ["Gmail sync", "Calendar sync"]) {
    const label = row(page).locator("dt").filter({ hasText: source });
    await visible(label.locator(".."), "Not synced yet");
  }
  if (status === "Connected") {
    for (const label of ["Gmail read-only", "Calendar read-only"]) await visible(row(page), label);
  }
  // Inspect the rendered region, retaining no page content outside this VM.
  assert((await section.screenshot()).length > 0);
}

async function read(status) {
  const { error, data } = await client.functions.invoke("google-connect", { method: "GET" });
  assert(!error);
  assert(!/credentialRef|SYNTH-TEST|access_token|refresh_token/i.test(JSON.stringify(data)));
  const account = name => data.data.connections.find(c => c.accountEmail === name + "@example.invalid");
  assert.equal(account("events").status, "not_connected");
  const sales = account("sales");
  assert.equal(sales.status, status);
  const scopes = status === "connected" ? ["calendar", "gmail"] : [];
  assert.deepEqual([...sales.scopes].sort(), scopes.map(s => "https://www.googleapis.com/auth/" + s + ".readonly"));
}

try {
  assert(!(await client.auth.signInWithPassword({ email: ordinary.email, password })).error);
  await read("not_connected");
  const page = await login(approver);
  await exercise(page);
} finally {
  await browser.close();
}

async function exercise(page) {
  try {
    const sales = row(page);
    await inspect(page, "Not connected");
    const connect = button(sales, /^Connect /i);
    await connect.focus();
    await page.keyboard.press("Enter");
    await inspect(page, "Connected");
    await button(sales, /^Reconnect /i).waitFor();
    await button(sales, /^Disconnect /i).waitFor();
    await page.reload();
    await inspect(page, "Connected");
    await read("connected");
    const member = await login(ordinary);
    await inspect(member, "Connected");
    await expect(button(member.locator("#google-connections"), /^(Connect|Reconnect|Disconnect)/i)).toHaveCount(0);
    await button(sales, /^Disconnect /i).click();
    await visible(sales, "Disconnected");
    await page.reload();
    await inspect(page, "Disconnected");
    await button(sales, /^Reconnect /i).waitFor();
    await expect(button(sales, /^Disconnect /i)).toHaveCount(0);
    await read("disconnected");
  } catch (err) {
    if (err.name === "AssertionError" || err.name === "TimeoutError") process.exitCode = 7;
    else throw err;
  }
}
