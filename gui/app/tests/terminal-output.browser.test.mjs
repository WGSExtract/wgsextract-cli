import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import http from "node:http";
import test from "node:test";
import { chromium } from "playwright";

const executablePath = process.platform === "linux" && existsSync("/usr/bin/chromium")
  ? "/usr/bin/chromium" : chromium.executablePath();

test("#3159 item 74: live terminal DOM bounds output without newlines", {
  timeout: 30000, skip: !existsSync(executablePath) ? "Requires installed Chromium." : false,
}, async (t) => {
  const server = http.createServer(async (req, res) => {
    if (req.url === "/") {
      // Match jobs-and-terminal.css so Chromium doesn't paint a single million-character-wide line.
      res.end('<div class="terminal-log" data-terminal-log-id="run">' +
        '<pre style="white-space: pre-wrap; overflow-wrap: anywhere"><span class="terminal-tail"></span></pre></div>');
      return;
    }
    try {
      const body = await readFile(new URL(`../dist${req.url}`, import.meta.url));
      res.setHeader("Content-Type", "text/javascript");
      res.end(body);
    } catch { res.writeHead(404).end(); }
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  const result = await page.evaluate(async () => {
    const { state } = await import("/web/src/client/state.js");
    const { appendTerminalOutput } = await import("/web/src/client/terminal-output.js");
    state.terminalEntries = [{ id: "run", kind: "command", title: "Run", body: "" }];
    for (let i = 0; i < 12; i++) {
      appendTerminalOutput("run", "x".repeat(100000));
      await new Promise(requestAnimationFrame);
    }
    appendTerminalOutput("run", "END");
    await new Promise(requestAnimationFrame);
    const pre = document.querySelector("pre");
    return { length: pre.textContent.length, tail: pre.querySelector(".terminal-tail").textContent.slice(-3),
      notices: pre.querySelectorAll(".terminal-notice").length };
  });
  assert.ok(result.length <= 1000000, `rendered ${result.length} characters`);
  assert.equal(result.tail, "END");
  assert.equal(result.notices, 1);
});
