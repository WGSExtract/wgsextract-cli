import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, mkdir, realpath, rm } from "node:fs/promises";
import http from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { ensureWgsextractd } from "../scripts/wgsextractd-bin.mjs";

function listen(server) {
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve(typeof addr === "object" && addr ? addr.port : 0);
    });
  });
}

function waitForStartupLine(child) {
  return new Promise((resolve, reject) => {
    let buf = "";
    const timer = setTimeout(() => reject(new Error(`wgsextractd startup timed out; stdout=${buf}`)), 20_000);
    child.stdout.on("data", (chunk) => {
      buf += chunk.toString("utf8");
      const match = /WGS Extract GUI Web UI: (http:\/\/127\.0\.0\.1:\d+\/)/.exec(buf);
      if (match) {
        clearTimeout(timer);
        resolve(match[1]);
      }
    });
    child.once("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`wgsextractd exited early (${code}); stdout=${buf}`));
    });
  });
}

test("#2810 native picker /api/path/pick includes canonicalPath when newRoot is true", async () => {
  const work = await mkdtemp(path.join(tmpdir(), "wgse-2810-"));
  const chosenDir = path.join(work, "chosen-folder");
  const supportDir = path.join(work, "support");
  await mkdir(chosenDir, { recursive: true });
  await mkdir(supportDir, { recursive: true });
  const expectedCanonical = await realpath(chosenDir);

  const token = "a".repeat(64);
  const mockPicker = http.createServer((req, res) => {
    if (!req.url?.startsWith("/pick") || req.headers["x-gfc-token"] !== token) {
      res.writeHead(401, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "unauthorized" }));
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ path: chosenDir, kind: "directory", cancelled: false }));
  });

  let daemon;
  try {
    const pickerPort = await listen(mockPicker);
    const bin = ensureWgsextractd();
    daemon = spawn(bin, [
      "--host", "127.0.0.1",
      "--port", "0",
      "--picker-port", String(pickerPort),
      "--workspace-dir", work,
      "--app-support-dir", supportDir,
    ], {
      env: { ...process.env, GFC_API_TOKEN: token },
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    });

    const baseUrl = await waitForStartupLine(daemon);
    const response = await fetch(new URL("/api/path/pick", baseUrl), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-GFC-Token": token,
      },
      body: JSON.stringify({ kind: "directory", newRoot: true, title: "Add folder" }),
    });
    assert.equal(response.status, 200);
    const payload = await response.json();
    assert.equal(payload.cancelled, false);
    assert.equal(payload.path, chosenDir);
    assert.equal(payload.canonicalPath, expectedCanonical);
  } finally {
    if (daemon && daemon.exitCode === null) {
      daemon.kill("SIGTERM");
    }
    mockPicker.close();
    await rm(work, { recursive: true, force: true });
  }
});
