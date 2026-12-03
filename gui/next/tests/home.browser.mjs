import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { once } from "node:events";
import { existsSync } from "node:fs";
import { mkdir, rm, writeFile } from "node:fs/promises";
import { createServer as createHttpServer } from "node:http";
import { createServer } from "node:net";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import test from "node:test";

const root = fileURLToPath(new URL("..", import.meta.url));
const output = fileURLToPath(new URL("../../../out/next-home/", import.meta.url));

async function startPreview(t, args = ["--mock-speed", "10"], credentials = {}) {
  const socket = createServer();
  socket.listen(0, "127.0.0.1");
  await once(socket, "listening");
  const { port } = socket.address();
  await new Promise((resolve, reject) => socket.close((error) => error ? reject(error) : resolve()));

  const url = `http://127.0.0.1:${port}`;
  const child = spawn(process.execPath, ["scripts/dev.mjs", "--port", String(port), ...args], { cwd: root });
  const closed = once(child, "close");
  let logs = "";
  child.stderr.on("data", (chunk) => { logs += chunk; });
  child.stdout.on("data", (chunk) => { logs += chunk; });
  t.after(async () => {
    child.kill();
    await closed;
  });
  for (let attempt = 0; attempt < 100; attempt++) {
    if (child.exitCode !== null) throw new Error(logs);
    const ready = await fetch(`${url}/v1/library`, { headers: credentials }).catch(() => null);
    if (ready?.ok) return url;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`Preview did not start:\n${logs}`);
}

test("Real preview authorizes LAN review without exposing the CLI bearer or mutating jobs", { timeout: 45_000 }, async (t) => {
  const token = randomBytes(32).toString("hex");
  const password = randomBytes(32).toString("hex");
  const credentials = { authorization: `Basic ${Buffer.from(`review:${password}`).toString("base64")}` };
  const fake = createHttpServer((request, response) => {
    if (request.headers.authorization !== `Bearer ${token}`) {
      response.writeHead(401).end();
      return;
    }
    if (request.url === "/v1/jobs/example/events") {
      response.writeHead(200, { "Content-Type": "text/event-stream" }).end('event: status\ndata: {"status":"succeeded"}\n\n');
      return;
    }
    const body = {
      "/v1/": { name: "wgsextract", version: "fixture" },
      "/v1/library": {
        people: [{ id: "p1", name: "Example Sample", files: [
          { id: "f1", name: "fixture.cram", kind: "CRAM", size_bytes: 2e9, status: "ready" },
        ] }],
        unassigned: [],
        truncated: false,
      },
      "/v1/disks": { disks: [{ id: "d1", name: "Fixture disk", free_bytes: 3e9 }] },
    }[request.url];
    if (request.method !== "GET" || !body) {
      response.writeHead(500).end();
      return;
    }
    response.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(body));
  });
  fake.listen(0, "127.0.0.1");
  await once(fake, "listening");
  t.after(() => fake.close());
  const privateDir = `${output}real-${process.pid}`;
  await mkdir(privateDir, { recursive: true, mode: 0o700 });
  t.after(() => rm(privateDir, { recursive: true, force: true }));
  const discovery = `${privateDir}/server.json`;
  const review = `${privateDir}/review.txt`;
  await writeFile(discovery, JSON.stringify({
    url: `http://127.0.0.1:${fake.address().port}/v1`, pid: process.pid, token,
  }), { mode: 0o600 });
  await writeFile(review, password, { mode: 0o600 });
  const url = await startPreview(t, [
    "--api", "real", "--server-json", discovery, "--host", "0.0.0.0",
    "--review-password-file", review,
  ], credentials);

  assert.equal((await fetch(`${url}/next/`)).status, 401);
  assert.equal((await fetch(`${url}/v1/library`)).status, 401);
  assert.equal((await fetch(`${url}/v1/library`, {
    headers: { ...credentials, origin: "http://untrusted.invalid" },
  })).status, 403);
  for (const [path, method] of [["library", "POST"], ["ops", "GET"], ["jobs/example", "DELETE"]]) {
    assert.equal((await fetch(`${url}/v1/${path}`, { method, headers: credentials })).status, 404);
  }
  const events = await fetch(`${url}/v1/jobs/example/events`, { headers: credentials });
  assert.match(await events.text(), /succeeded/);

  const systemChromium = "/usr/bin/chromium";
  const executablePath = !existsSync(chromium.executablePath()) && existsSync(systemChromium) ? systemChromium : undefined;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage({ httpCredentials: { username: "review", password } });
  const exposed = [];
  page.on("request", (request) => { if (JSON.stringify(request.headers()).includes(token)) exposed.push(request.url()); });
  const document = await page.goto(`${url}/next/`);
  assert.ok(!(await document.text()).includes(token));
  await page.getByText("fixture.cram", { exact: true }).waitFor();
  await page.getByText("2 GB", { exact: true }).waitFor();
  assert.deepEqual(exposed, []);
});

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
