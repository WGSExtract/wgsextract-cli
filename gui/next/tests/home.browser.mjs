import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { createServer } from "node:net";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";

const root = fileURLToPath(new URL("..", import.meta.url));
const output = fileURLToPath(new URL("../../../out/next-home/", import.meta.url));

async function startPreview(t, options = []) {
  const socket = createServer();
  socket.listen(0, "127.0.0.1");
  await once(socket, "listening");
  const { port } = socket.address();
  await new Promise((resolve, reject) => socket.close((error) => error ? reject(error) : resolve()));

  const url = `http://127.0.0.1:${port}`;
  const child = spawn(process.execPath, ["scripts/dev.mjs", "--port", String(port), "--mock-speed", "10", ...options], { cwd: root });
  const closed = once(child, "close");
  let logs = "";
  child.stderr.on("data", (chunk) => { logs += chunk; });
  child.stdout.on("data", (chunk) => { logs += chunk; });
  t.after(async () => {
    child.kill();
    await closed;
  });

  test("#1998: tool preflight does not start a job and blocks Start until a successful check", { timeout: 45_000 }, async (t) => {
    const url = await startPreview(t, ["--mock-tool-jobs"]);
    const systemChromium = "/usr/bin/chromium";
    const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
    const browser = await chromium.launch({ executablePath });
    t.after(() => browser.close());
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
    let submissions = 0;
    let allowed = false;
    page.on("request", (request) => {
      if (request.method() === "POST" && request.url().endsWith("/v1/ops/realign")) submissions++;
    });
    await page.route("**/v1/estimate", (route) => route.fulfill({ json: {
      ready: allowed,
      diagnostics: allowed ? [] : [{ code: "missing_reference", message: "Reference unavailable." }],
      steps: ["Extract reads", "Align", "Sort and index"],
      output_bytes: 4096, temp_bytes: null, memory_bytes: null, download_bytes: 0,
      uncertainty: ["Temporary storage depends on the selected aligner."],
    } }));
    await page.goto(`${url}/next/#tools`);
    const catalog = page.getByRole("navigation", { name: "Tool catalog" });
    await catalog.getByRole("link", { name: "Sort & index" }).waitFor();
    await page.getByLabel("Find a tool").fill("bwa");
    assert.equal(await catalog.getByRole("link", { name: "Sort & index" }).count(), 0);
    await page.getByLabel("Find a tool").clear();
    const toolOutput = fileURLToPath(new URL("../../../out/w3/", import.meta.url));
    await mkdir(toolOutput, { recursive: true });
    const input = page.getByRole("textbox", { name: /^Input(?: file)? \(required\)$/i });
    await input.fill("/example/reads.bam");
    await page.getByRole("button", { name: "Check inputs" }).click();
    await page.getByText("Reference unavailable.").waitFor();
    assert.equal(await page.getByRole("button", { name: "Start" }).isDisabled(), true);
    assert.equal(submissions, 0);
    allowed = true;
    await page.getByRole("button", { name: "Check again" }).click();
    await page.getByText(/Preflight checks passed/).waitFor();
    await page.screenshot({ path: `${toolOutput}/tool-light.png`, animations: "disabled" });
    await page.getByLabel("Color theme").selectOption("dark");
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    await page.screenshot({ path: `${toolOutput}/tool-dark.png`, animations: "disabled" });
    await page.getByRole("button", { name: "Start" }).click();
    const job = page.getByRole("link", { name: "View job" });
    await job.waitFor();
    assert.match(await job.getAttribute("href"), /^#jobs\/[^/]+$/);
    assert.equal(submissions, 1);
  });
  for (let attempt = 0; attempt < 100; attempt++) {
    if (child.exitCode !== null) throw new Error(logs);
    const ready = await fetch(`${url}/v1/library`).catch(() => null);
    if (ready?.ok) return url;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`Preview did not start:\n${logs}`);
}

test("Home shows the v2 library, updates measured progress, and renders both themes", { timeout: 45_000 }, async (t) => {
  const url = await startPreview(t);
  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
  const outbound = [];
  page.on("request", (request) => { if (!request.url().startsWith(`${url}/`)) outbound.push(request.url()); });

  await page.route("**/v1/library", (route) => route.abort(), { times: 1 });
  await page.goto(`${url}/next/`);
  await page.getByRole("alert").waitFor();
  await page.getByRole("button", { name: "Try again" }).click();
  await page.getByRole("table").getByText("Not assigned").waitFor();
  assert.match(await page.locator("main").textContent(), /GRCh38 · hs38/);

  const progress = page.getByRole("progressbar");
  await page.locator("progress[value]").waitFor();
  const initial = Number(await progress.getAttribute("value"));
  await page.waitForFunction((previous) => Number(document.querySelector("progress")?.value) > previous, initial);

  await mkdir(output, { recursive: true });
  await page.screenshot({ path: `${output}/home-light.png`, animations: "disabled" });
  await page.getByLabel("Color theme").selectOption("dark");
  await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
  await page.screenshot({ path: `${output}/home-dark.png`, animations: "disabled" });

  const person = page.getByRole("navigation").getByRole("link", { name: /gordon/i });
  await person.focus();
  await page.keyboard.press("Enter");
  await page.getByRole("heading", { name: /gordon/i }).waitFor();
  assert.equal(await page.getByRole("table").getByText("Not assigned").count(), 0);
  assert.deepEqual(outbound, []);
  assert.equal((await fetch(`${url}/v1/mock/state`)).status, 404);
  assert.equal((await fetch(`${url}/v1/library`, { method: "POST" })).status, 404);
});
