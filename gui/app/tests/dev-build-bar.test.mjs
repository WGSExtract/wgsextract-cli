import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { writeClassicBuildBanner } from "../scripts/build-web-assets.mjs";

const appRoot = fileURLToPath(new URL("..", import.meta.url));
const tscBin = path.join(appRoot, "node_modules", "typescript", "bin", "tsc");
const buildAssetsScript = path.join(appRoot, "scripts", "build-web-assets.mjs");

function createFakeDocument() {
  class FakeElement {
    constructor(tagName) {
      this.tagName = tagName.toUpperCase();
      this.className = "";
      this.dataset = {};
      this.attributes = new Map();
      this.children = [];
      this.parent = null;
      this.title = "";
      this.textContent = "";
    }
    setAttribute(name, value) {
      this.attributes.set(name, String(value));
    }
    getAttribute(name) {
      return this.attributes.get(name) ?? null;
    }
    append(...nodes) {
      for (const node of nodes) {
        node.parent = this;
        this.children.push(node);
      }
    }
    remove() {
      if (!this.parent) return;
      this.parent.children = this.parent.children.filter((child) => child !== this);
      this.parent = null;
    }
  }

  const body = new FakeElement("body");
  const documentElement = new FakeElement("html");
  return {
    body,
    documentElement,
    createElement(tagName) {
      return new FakeElement(tagName);
    },
    querySelector(selector) {
      if (selector === '[data-testid="dev-build-bar"]') {
        return body.children.find((child) => child.dataset.testid === "dev-build-bar") ?? null;
      }
      return null;
    },
  };
}

function buildUntaggedClassicDevDist(t, branch = "topic/classic-dev-bar") {
  const repoDir = mkdtempSync(path.join(os.tmpdir(), "wgse-classic-git-"));
  t.after(() => rmSync(repoDir, { recursive: true, force: true }));
  const cleanGitEnv = {
    ...process.env,
    GIT_CONFIG_NOSYSTEM: "1",
    GIT_AUTHOR_NAME: "Test",
    GIT_AUTHOR_EMAIL: "test@example.invalid",
    GIT_COMMITTER_NAME: "Test",
    GIT_COMMITTER_EMAIL: "test@example.invalid",
  };
  delete cleanGitEnv.GIT_DIR;
  delete cleanGitEnv.GIT_WORK_TREE;
  delete cleanGitEnv.GIT_INDEX_FILE;
  const runFixtureGit = (args) =>
    execFileSync("git", args, { cwd: repoDir, env: cleanGitEnv, encoding: "utf8" }).trim();
  runFixtureGit(["init", "-q", "-b", branch]);
  runFixtureGit(["-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "fixture"]);
  const fixtureSha = runFixtureGit(["rev-parse", "HEAD"]);
  const distDir = buildClassicToTemp(t, {
    GIT_DIR: path.join(repoDir, ".git"),
    GIT_WORK_TREE: repoDir,
    WGSE_RELEASE_BUILD: "0",
    WGSE_DEV_BUILD: "1",
    WGSE_BUILD_BRANCH: branch,
  });
  return { distDir, fixtureSha };
}

function listJsFiles(dir) {
  const results = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) results.push(...listJsFiles(full));
    else if (entry.isFile() && entry.name.endsWith(".js")) results.push(full);
  }
  return results;
}

function buildClassicToTemp(t, env) {
  const distDir = mkdtempSync(path.join(os.tmpdir(), "wgse-classic-dev-bar-"));
  t.after(() => rmSync(distDir, { recursive: true, force: true }));
  execFileSync(process.execPath, [tscBin, "-p", "tsconfig.json", "--outDir", distDir], {
    cwd: appRoot,
    env: { ...process.env, ...env },
    stdio: ["ignore", "pipe", "pipe"],
  });
  execFileSync(
    process.execPath,
    [buildAssetsScript, "--dist-dir", distDir, "--skip-igv", "--skip-styles"],
    {
      cwd: appRoot,
      env: { ...process.env, ...env },
      stdio: ["ignore", "pipe", "pipe"],
    },
  );
  return distDir;
}

test("Classic shared formatter and runtime mount left/right spans with dir=ltr even on RTL documents", async (t) => {
  const { distDir } = buildUntaggedClassicDevDist(t, "topic/dev-bar-split-and-classic");
  const {
    DEV_BUILD_AGE_REFRESH_MS,
    formatDevBuildLabel,
    formatDevBuildLeft,
    formatDevBuildRight,
    formatDevBuildTooltip,
  } = await import(`${pathToFileURL(path.join(distDir, "shared/dev-build-bar.js")).href}?fmt=${Date.now()}`);
  const { mountDevBuildBar } = await import(
    `${pathToFileURL(path.join(distDir, "web/src/client/dev-build-bar-runtime.js")).href}?rt=${Date.now()}`
  );

  const info = {
    branch: "topic/dev-bar-split-and-classic",
    sha: "b1f5241dd0123456789abcdef0123456789abcde",
    shortSha: "b1f5241dd",
    builtAt: "2026-12-15T04:55:00.000Z",
  };
  const nowMs = Date.parse("2026-12-15T07:10:00.000Z");

  assert.equal(formatDevBuildLeft(info), "topic/dev-bar-split-and-classic - b1f5241dd");
  assert.equal(formatDevBuildRight(info, nowMs, "UTC"), "2h 15m ago - 2026-12-15 04:55 UTC");
  assert.equal(
    formatDevBuildLabel(info, nowMs, "UTC"),
    "topic/dev-bar-split-and-classic - b1f5241dd - 2h 15m ago - 2026-12-15 04:55 UTC",
  );
  assert.equal(
    formatDevBuildTooltip(info),
    "topic/dev-bar-split-and-classic @ b1f5241dd0123456789abcdef0123456789abcde (2026-12-15T04:55:00.000Z)",
  );

  const builtAt = "2026-12-15T04:55:00.000Z";
  const builtMs = Date.parse(builtAt);
  const classicInfo = {
    branch: "topic/classic-bar",
    sha: "b1f5241dd0123456789abcdef0123456789abcde",
    shortSha: "b1f5241dd",
    builtAt,
  };
  t.mock.timers.enable({ apis: ["setInterval", "Date"], now: builtMs + 10_000 });

  const doc = createFakeDocument();
  doc.documentElement.setAttribute("dir", "rtl");
  const unmount = mountDevBuildBar(classicInfo, doc);
  try {
    assert.equal(doc.body.children.length, 1);
    const bar = doc.querySelector('[data-testid="dev-build-bar"]');
    assert.ok(bar);
    assert.equal(bar.className, "dev-build-bar");
    assert.equal(bar.getAttribute("dir"), "ltr");
    assert.equal(bar.getAttribute("role"), "status");
    assert.equal(bar.getAttribute("aria-label"), "Development build info");
    assert.equal(bar.title, formatDevBuildTooltip(classicInfo));
    assert.equal(bar.children.length, 2);

    const [left, right] = bar.children;
    assert.equal(left.className, "dev-build-bar-left");
    assert.equal(left.textContent, "topic/classic-bar - b1f5241dd");
    assert.equal(right.className, "dev-build-bar-right");
    assert.match(right.textContent, /^just now - \d{4}-\d{2}-\d{2} \d{2}:\d{2}/);

    t.mock.timers.tick(4 * 60_000);
    assert.match(right.textContent, /^4m ago - \d{4}-\d{2}-\d{2} \d{2}:\d{2}/);

    t.mock.timers.tick((2 * 60 + 15) * 60_000);
    assert.match(right.textContent, /^2h 19m ago - \d{4}-\d{2}-\d{2} \d{2}:\d{2}/);
    assert.equal(DEV_BUILD_AGE_REFRESH_MS, 30_000);
  } finally {
    unmount();
  }
  assert.equal(doc.body.children.length, 0);
});

test("Classic dev build emits split dev-build-bar banner and mounts left/right spans", async (t) => {
  const { distDir, fixtureSha } = buildUntaggedClassicDevDist(t, "topic/classic-dev-bar");

  const bannerUrl = `${pathToFileURL(path.join(distDir, "web/src/client/build-banner.js")).href}?dev=${Date.now()}`;
  const { mountBuildBanner } = await import(bannerUrl);
  const doc = createFakeDocument();
  doc.documentElement.setAttribute("dir", "rtl");
  const unmount = mountBuildBanner(doc);
  try {
    const bar = doc.querySelector('[data-testid="dev-build-bar"]');
    assert.ok(bar, "Expected Classic dev build to mount dev-build-bar");
    assert.equal(bar.getAttribute("dir"), "ltr");
    const [left, right] = bar.children;
    assert.match(left.textContent, /^topic\/classic-dev-bar - [0-9a-f]{7,}$/);
    const shortSha = left.textContent.split(" - ")[1];
    assert.ok(fixtureSha.startsWith(shortSha));
    assert.match(right.textContent, /^.+ - \d{4}-\d{2}-\d{2} \d{2}:\d{2}(?: \S+)?$/);
    assert.ok(bar.title.startsWith(`topic/classic-dev-bar @ ${fixtureSha} (`));
  } finally {
    unmount();
  }
});

test("Classic release build (WGSE_RELEASE_BUILD=1) omits dev-build-bar from emitted JS and mounts nothing", async (t) => {
  const distDir = buildClassicToTemp(t, { WGSE_RELEASE_BUILD: "1" });
  const jsFiles = [
    ...listJsFiles(path.join(distDir, "web", "src", "client")),
    ...listJsFiles(path.join(distDir, "shared")),
  ];
  assert.ok(jsFiles.length > 0, "Expected emitted Classic JS files");

  const forbidden =
    /dev-build-bar|Development build info|formatDevBuildLabel|formatDevBuildLeft|formatDevBuildRight|formatBuildAge|formatBuildDatetime/;
  for (const file of jsFiles) {
    const code = readFileSync(file, "utf8");
    assert.equal(
      forbidden.test(code),
      false,
      `Release Classic JS ${path.relative(distDir, file)} must not contain dev-build-bar code`,
    );
  }

  const bannerUrl = `${pathToFileURL(path.join(distDir, "web/src/client/build-banner.js")).href}?rel=${Date.now()}`;
  const { mountBuildBanner } = await import(bannerUrl);
  const doc = createFakeDocument();
  const unmount = mountBuildBanner(doc);
  unmount();
  assert.equal(doc.body.children.length, 0);
});

test("writeClassicBuildBanner returns null on release-tagged HEAD even with WGSE_DEV_BUILD=1", async (t) => {
  const distDir = mkdtempSync(path.join(os.tmpdir(), "wgse-classic-tag-"));
  t.after(() => rmSync(distDir, { recursive: true, force: true }));
  const taggedGit = (args) =>
    ({
      "tag --points-at HEAD": "v0.17.0",
      "rev-parse HEAD": "a".repeat(40),
      "rev-parse --short HEAD": "aaaaaaa",
      "rev-parse --abbrev-ref HEAD": "HEAD",
    })[args.join(" ")] ?? null;

  const info = await writeClassicBuildBanner({
    distDir,
    env: { WGSE_DEV_BUILD: "1" },
    runGit: taggedGit,
  });
  assert.equal(info, null);
  const bannerCode = readFileSync(path.join(distDir, "web/src/client/build-banner.js"), "utf8");
  assert.doesNotMatch(bannerCode, /dev-build-bar/);
});

test("Classic compiled stylesheet styles the thin yellow bar and reserves 22px bottom space only when present", () => {
  const css = readFileSync(new URL("../web/styles.css", import.meta.url), "utf8");
  assert.match(css, /:root:has\(\[data-testid="dev-build-bar"\]\)\s*\{[^}]*--dev-build-bar-height:\s*22px;/);
  assert.match(css, /\.dev-build-bar\s*\{[^}]*justify-content:\s*space-between;[^}]*background:\s*#facc15;[^}]*color:\s*#1c1917;[^}]*border-top:\s*1px solid #ca8a04;/);
  assert.match(css, /\.dev-build-bar-left\s*\{[^}]*min-width:\s*0;[^}]*overflow:\s*hidden;[^}]*text-overflow:\s*ellipsis;/);
  assert.match(css, /\.dev-build-bar-right\s*\{[^}]*flex-shrink:\s*0;[^}]*white-space:\s*nowrap;/);
  assert.match(css, /body\s*\{[^}]*padding-bottom:\s*var\(--dev-build-bar-height,\s*0px\);/);
  assert.match(css, /\.detail-shell\s*\{[^}]*height:\s*calc\(100vh - var\(--dev-build-bar-height,\s*0px\)\);/);
});
