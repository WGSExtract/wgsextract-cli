import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { loadDevBuildCatalogues, writeClassicBuildBanner } from "../scripts/build-web-assets.mjs";

const appRoot = fileURLToPath(new URL("..", import.meta.url));
const tscBin = path.join(appRoot, "node_modules", "typescript", "bin", "tsc");
const buildAssetsScript = path.join(appRoot, "scripts", "build-web-assets.mjs");

function createFakeDocument({ origin = "http://127.0.0.1:8787", clipboardTexts = null, annotateInstalled = false } = {}) {
  const observers = new Set();

  function notifyObservers(target) {
    for (const observer of observers) {
      if (observer.matchesTarget(target)) {
        observer.callback([]);
      }
    }
  }

  class FakeMutationObserver {
    constructor(callback) {
      this.callback = callback;
      this.targets = [];
    }
    observe(target) {
      this.targets.push(target);
      observers.add(this);
    }
    disconnect() {
      this.targets = [];
      observers.delete(this);
    }
    matchesTarget(node) {
      let cur = node;
      while (cur) {
        if (this.targets.includes(cur)) return true;
        cur = cur.parent;
      }
      return false;
    }
  }

  class FakeElement {
    constructor(tagName, ownerDoc) {
      this.tagName = tagName.toUpperCase();
      this.ownerDoc = ownerDoc;
      this.className = "";
      this.dataset = {};
      this.attributes = new Map();
      this.listeners = new Map();
      this.children = [];
      this.parent = null;
      this.title = "";
      this.textContent = "";
      this.value = "";
      this.style = {};
      this.hidden = false;
      this.open = false;
      this.type = "";
      this.id = "";
    }
    get parentNode() {
      return this.parent;
    }
    get isConnected() {
      let cur = this;
      while (cur) {
        if (cur === this.ownerDoc.body || cur === this.ownerDoc.documentElement) return true;
        cur = cur.parent;
      }
      return false;
    }
    setAttribute(name, value) {
      this.attributes.set(name, String(value));
      notifyObservers(this);
    }
    getAttribute(name) {
      return this.attributes.get(name) ?? null;
    }
    removeAttribute(name) {
      this.attributes.delete(name);
      notifyObservers(this);
    }
    addEventListener(type, fn) {
      const list = this.listeners.get(type) ?? [];
      list.push(fn);
      this.listeners.set(type, list);
    }
    dispatchEvent(event) {
      const list = this.listeners.get(event.type) ?? [];
      for (const fn of list) fn(event);
      return true;
    }
    click() {
      this.dispatchEvent({ type: "click", target: this, clientX: 0, clientY: 0, stopPropagation() {} });
    }
    focus() {
      this.ownerDoc.activeElement = this;
    }
    select() {}
    showModal() {
      this.open = true;
      this.setAttribute("open", "");
    }
    close() {
      if (!this.open) return;
      this.open = false;
      this.removeAttribute("open");
      this.dispatchEvent({ type: "close", target: this });
    }
    getBoundingClientRect() {
      return { left: 100, right: 500, top: 80, bottom: 400, width: 400, height: 320 };
    }
    append(...nodes) {
      for (const node of nodes) {
        if (node.parent) node.remove();
        node.parent = this;
        this.children.push(node);
      }
      notifyObservers(this);
    }
    insertBefore(node, reference) {
      if (node.parent) node.remove();
      const idx = reference ? this.children.indexOf(reference) : -1;
      node.parent = this;
      if (idx >= 0) this.children.splice(idx, 0, node);
      else this.children.push(node);
      notifyObservers(this);
      return node;
    }
    remove() {
      if (!this.parent) return;
      const prevParent = this.parent;
      prevParent.children = prevParent.children.filter((child) => child !== this);
      this.parent = null;
      notifyObservers(prevParent);
    }
  }

  function walk(root, predicate) {
    for (const child of root.children) {
      if (predicate(child)) return child;
      const found = walk(child, predicate);
      if (found) return found;
    }
    return null;
  }

  function matchesSimpleSelector(el, selector) {
    if (selector.startsWith(".")) {
      const cls = selector.slice(1);
      return el.className.split(/\s+/).includes(cls);
    }
    const testIdMatch = selector.match(/^\[data-testid="([^"]+)"\]$/);
    if (testIdMatch) return el.dataset.testid === testIdMatch[1];
    const attrMatch = selector.match(/^\[([^=\]]+)="([^"]+)"\]$/);
    if (attrMatch) return el.getAttribute(attrMatch[1]) === attrMatch[2];
    return false;
  }

  const visibilityEvents = new EventTarget();
  const doc = {
    hidden: false,
    addEventListener: visibilityEvents.addEventListener.bind(visibilityEvents),
    removeEventListener: visibilityEvents.removeEventListener.bind(visibilityEvents),
    dispatchEvent: visibilityEvents.dispatchEvent.bind(visibilityEvents),
    body: null,
    documentElement: null,
    activeElement: null,
    defaultView: null,
    createElement(tagName) {
      return new FakeElement(tagName, doc);
    },
    querySelector(selector) {
      return walk(doc.body, (el) => matchesSimpleSelector(el, selector));
    },
    execCommand() {
      return false;
    },
  };
  doc.body = new FakeElement("body", doc);
  doc.documentElement = new FakeElement("html", doc);
  doc.defaultView = {
    location: { origin },
    MutationObserver: FakeMutationObserver,
    ...(annotateInstalled ? { __wgseAnnotateInstalled: true } : {}),
    navigator: clipboardTexts
      ? {
          clipboard: {
            async writeText(text) {
              clipboardTexts.push(text);
            },
          },
        }
      : {},
  };
  return doc;
}

function buildUntaggedClassicDevDist(
  t,
  branch = "topic/classic-dev-bar",
  commitDateIso = new Date(Date.now() - 65 * 60_000).toISOString(),
) {
  const repoDir = mkdtempSync(path.join(os.tmpdir(), "wgse-classic-git-"));
  t.after(() => rmSync(repoDir, { recursive: true, force: true }));
  const cleanGitEnv = {
    ...process.env,
    GIT_CONFIG_NOSYSTEM: "1",
    GIT_AUTHOR_NAME: "Test",
    GIT_AUTHOR_EMAIL: "test@example.invalid",
    GIT_COMMITTER_NAME: "Test",
    GIT_COMMITTER_EMAIL: "test@example.invalid",
    GIT_AUTHOR_DATE: commitDateIso,
    GIT_COMMITTER_DATE: commitDateIso,
  };
  delete cleanGitEnv.GIT_DIR;
  delete cleanGitEnv.GIT_WORK_TREE;
  delete cleanGitEnv.GIT_INDEX_FILE;
  const runFixtureGit = (args) =>
    execFileSync("git", args, { cwd: repoDir, env: cleanGitEnv, encoding: "utf8" }).trim();
  runFixtureGit(["init", "-q", "-b", branch]);
  runFixtureGit(["-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "fixture"]);
  const fixtureSha = runFixtureGit(["rev-parse", "HEAD"]);
  const fixtureCommitTime = runFixtureGit(["show", "-s", "--format=%cI", "HEAD"]);
  const distDir = buildClassicToTemp(t, {
    GIT_DIR: path.join(repoDir, ".git"),
    GIT_WORK_TREE: repoDir,
    WGSE_RELEASE_BUILD: "0",
    WGSE_DEV_BUILD: "1",
    WGSE_BUILD_BRANCH: branch,
  });
  return { distDir, fixtureSha, fixtureCommitTime };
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

test("Classic shared formatter and runtime mount left/right spans with commit/deploy ages, tooltips, and dir=ltr", async (t) => {
  const { distDir } = buildUntaggedClassicDevDist(t, "topic/dev-bar-split-and-classic");
  const {
    DEV_BUILD_AGE_REFRESH_MS,
    formatDevBuildLabel,
    formatDevBuildLeft,
    formatDevBuildLeftTooltip,
    formatDevBuildRight,
    formatDevBuildRightTooltip,
    formatDevBuildTooltip,
  } = await import(`${pathToFileURL(path.join(distDir, "shared/dev-build-bar.js")).href}?fmt=${Date.now()}`);
  const { mountDevBuildBar } = await import(
    `${pathToFileURL(path.join(distDir, "web/src/client/dev-build-bar-runtime.js")).href}?rt=${Date.now()}`
  );

  const info = {
    branch: "topic/dev-bar-split-and-classic",
    sha: "b1f5241dd0123456789abcdef0123456789abcde",
    shortSha: "b1f5241dd",
    commitTime: "2026-12-15T04:55:00.000Z",
    deployTime: "2026-12-15T06:58:00.000Z",
    builtAt: "2026-12-15T06:58:00.000Z",
  };
  const nowMs = Date.parse("2026-12-15T07:10:00.000Z");

  assert.equal(formatDevBuildLeft(info, nowMs), "topic/dev-bar-split-and-classic - b1f5241dd · 2h 15m ago");
  assert.equal(
    formatDevBuildLeftTooltip(info, "UTC"),
    "Commit b1f5241dd (topic/dev-bar-split-and-classic) — 2026-12-15 04:55 UTC",
  );
  assert.equal(formatDevBuildRight(info, nowMs), "Server deploy 12m ago");
  assert.equal(formatDevBuildRightTooltip(info, "UTC"), "Server deployed 2026-12-15 06:58 UTC");
  assert.equal(
    formatDevBuildLabel(info, nowMs),
    "topic/dev-bar-split-and-classic - b1f5241dd · 2h 15m ago - Server deploy 12m ago",
  );
  assert.equal(
    formatDevBuildTooltip(info, "UTC"),
    "Commit b1f5241dd (topic/dev-bar-split-and-classic) — 2026-12-15 04:55 UTC | Server deployed 2026-12-15 06:58 UTC",
  );

  const commitTime = "2026-12-15T04:55:00.000Z";
  const deployTime = "2026-12-15T06:00:00.000Z";
  const deployMs = Date.parse(deployTime);
  const classicInfo = {
    branch: "topic/classic-bar",
    sha: "b1f5241dd0123456789abcdef0123456789abcde",
    shortSha: "b1f5241dd",
    commitTime,
    deployTime,
    builtAt: deployTime,
  };
  const catalogues = await loadDevBuildCatalogues(distDir);
  t.mock.timers.enable({ apis: ["setInterval", "Date"], now: deployMs + 10_000 });

  const copiedTexts = [];
  const doc = createFakeDocument({ origin: "http://127.0.0.1:8787", clipboardTexts: copiedTexts });
  doc.documentElement.setAttribute("dir", "rtl");
  const unmount = mountDevBuildBar(classicInfo, catalogues, doc);
  try {
    assert.equal(doc.body.children.length, 1);
    const bar = doc.querySelector('[data-testid="dev-build-bar"]');
    assert.ok(bar);
    assert.equal(bar.className, "dev-build-bar");
    assert.equal(bar.getAttribute("dir"), "ltr");
    assert.equal(bar.getAttribute("role"), "status");
    assert.equal(bar.getAttribute("aria-label"), "Development build info");
    assert.equal(bar.dataset.commitSha, classicInfo.sha);
    assert.equal(bar.dataset.commitTime, commitTime);
    assert.equal(bar.dataset.deployTime, deployTime);
    assert.equal(bar.children.length, 3);

    const [left, setupBtn, right] = bar.children;
    assert.equal(left.className, "dev-build-bar-left");
    assert.equal(left.textContent, "topic/classic-bar - b1f5241dd · 1h 5m ago");
    assert.equal(left.title, formatDevBuildLeftTooltip(classicInfo));
    assert.equal(setupBtn.className, "dev-build-bar-annotate-setup");
    assert.equal(setupBtn.getAttribute("data-wgse-annotate-setup"), "1");
    assert.equal(setupBtn.textContent, "Set up annotation");
    assert.equal(right.className, "dev-build-bar-right");
    assert.equal(right.textContent, "Server deploy just now");
    assert.equal(right.title, formatDevBuildRightTooltip(classicInfo));

    // Clicking Set up annotation opens the accessible setup modal dialog with copyable prompt & command.
    setupBtn.click();
    const dialog = doc.querySelector('[data-testid="dev-annotate-setup-dialog"]');
    assert.ok(dialog && dialog.open, "Expected Set up annotation click to open modal dialog");
    const promptEl = doc.querySelector('[data-testid="dev-annotate-setup-prompt"]');
    const commandEl = doc.querySelector('[data-testid="dev-annotate-setup-command"]');
    const promptText = promptEl?.children[0]?.textContent ?? "";
    const commandText = commandEl?.children[0]?.textContent ?? "";
    assert.match(promptText, /docs\/developer_setup\.md/);
    assert.match(promptText, /scripts\/dev_annotate_proxy\.py/);
    assert.match(promptText, /http:\/\/127\.0\.0\.1:8787/);
    assert.equal(
      commandText,
      "pixi run python scripts/dev_annotate_proxy.py serve --upstream http://127.0.0.1:8787 --listen 127.0.0.1:8781",
    );

    // Clicking Copy prompt copies the prompt cleanly and displays Copied feedback.
    const copyPromptBtn = doc.querySelector('[data-testid="dev-annotate-copy-prompt"]');
    assert.ok(copyPromptBtn);
    copyPromptBtn.click();
    await Promise.resolve();
    assert.equal(copiedTexts.at(-1), promptText);

    // Closing dialog (Escape / Close / backdrop) closes and restores focus to Set up annotation button.
    dialog.dispatchEvent({ type: "click", target: dialog, clientX: 10, clientY: 10 });
    assert.equal(dialog.open, false);
    assert.equal(doc.activeElement, setupBtn);

    // Re-open dialog, then inject live Annotate & Queue buttons -> setup button disappears and dialog closes!
    setupBtn.click();
    assert.equal(dialog.open, true);
    const liveControls = doc.createElement("span");
    liveControls.className = "wgse-ann-bar-controls";
    liveControls.setAttribute("data-wgse-annotate-ui", "1");
    const livePickBtn = doc.createElement("button");
    livePickBtn.className = "wgse-ann-bar-btn";
    livePickBtn.textContent = "Annotate";
    liveControls.append(livePickBtn);
    bar.insertBefore(liveControls, right);

    assert.equal(doc.querySelector('[data-wgse-annotate-setup="1"]'), null);
    assert.equal(dialog.open, false);

    t.mock.timers.tick(4 * 60_000);
    assert.equal(left.textContent, "topic/classic-bar - b1f5241dd · 1h 9m ago");
    assert.equal(right.textContent, "Server deploy 4m ago");

    t.mock.timers.tick((2 * 60 + 15) * 60_000);
    assert.equal(left.textContent, "topic/classic-bar - b1f5241dd · 3h 24m ago");
    assert.equal(right.textContent, "Server deploy 2h 19m ago");
    assert.equal(DEV_BUILD_AGE_REFRESH_MS, 30_000);
  } finally {
    unmount();
  }
  assert.equal(doc.body.children.length, 0);

  // If annotation is already installed via window.__wgseAnnotateInstalled, setup button never mounts.
  const preInstalledDoc = createFakeDocument({ annotateInstalled: true });
  const unmountPre = mountDevBuildBar(classicInfo, catalogues, preInstalledDoc);
  try {
    assert.equal(preInstalledDoc.querySelector('[data-wgse-annotate-setup="1"]'), null);
  } finally {
    unmountPre();
  }
});

test("Classic dev build emits split dev-build-bar banner and mounts left/right spans", async (t) => {
  const { distDir, fixtureSha, fixtureCommitTime } = buildUntaggedClassicDevDist(t, "topic/classic-dev-bar");
  const { formatBuildDatetime } = await import(
    `${pathToFileURL(path.join(distDir, "shared/dev-build-bar.js")).href}?fmt2=${Date.now()}`
  );

  const bannerUrl = `${pathToFileURL(path.join(distDir, "web/src/client/build-banner.js")).href}?dev=${Date.now()}`;
  const { mountBuildBanner } = await import(bannerUrl);
  const doc = createFakeDocument();
  doc.documentElement.setAttribute("dir", "rtl");
  const unmount = mountBuildBanner(doc);
  try {
    const bar = doc.querySelector('[data-testid="dev-build-bar"]');
    assert.ok(bar, "Expected Classic dev build to mount dev-build-bar");
    assert.equal(bar.getAttribute("dir"), "ltr");
    assert.equal(bar.dataset.commitSha, fixtureSha);
    assert.equal(bar.dataset.commitTime, fixtureCommitTime);
    assert.ok(bar.dataset.deployTime);
    assert.notEqual(bar.dataset.deployTime, fixtureCommitTime);
    const [left, setupBtn, right] = bar.children;
    assert.equal(setupBtn.getAttribute("data-wgse-annotate-setup"), "1");
    const leftMatch = left.textContent.match(/^topic\/classic-dev-bar - ([0-9a-f]{7,}) · (.+)$/);
    assert.ok(leftMatch, `Unexpected left text: ${left.textContent}`);
    const [, shortSha] = leftMatch;
    assert.ok(fixtureSha.startsWith(shortSha));
    assert.equal(
      left.title,
      `Commit ${shortSha} (topic/classic-dev-bar) — ${formatBuildDatetime(fixtureCommitTime)}`,
    );
    assert.match(right.textContent, /^Server deploy .+$/);
    assert.equal(right.title, `Server deployed ${formatBuildDatetime(bar.dataset.deployTime)}`);
  } finally {
    unmount();
  }
});

test("Classic dev banner localizes annotation setup text from <html lang> and relocalizes on language change", async (t) => {
  const { distDir } = buildUntaggedClassicDevDist(t, "topic/classic-dev-bar-i18n");
  const bannerUrl = `${pathToFileURL(path.join(distDir, "web/src/client/build-banner.js")).href}?i18n=${Date.now()}`;
  const { mountBuildBanner } = await import(bannerUrl);
  const doc = createFakeDocument();
  doc.documentElement.setAttribute("lang", "de");
  const unmount = mountBuildBanner(doc);
  const setupBtn = doc.querySelector('[data-wgse-annotate-setup="1"]');
  try {
    assert.ok(setupBtn);
    assert.equal(setupBtn.textContent, "Annotation einrichten");
    assert.equal(setupBtn.title, "So richten Sie die Live-Annotation der Browser-Oberfläche ein");

    setupBtn.click();
    const dialog = doc.querySelector('[data-testid="dev-annotate-setup-dialog"]');
    assert.ok(dialog?.open);
    const [heading, closeX] = doc.querySelector(".dev-annotate-setup-header").children;
    const intro = doc.querySelector(".dev-annotate-setup-intro");
    const copyPromptBtn = doc.querySelector('[data-testid="dev-annotate-copy-prompt"]');
    const copyCommandBtn = doc.querySelector('[data-testid="dev-annotate-copy-command"]');
    const feedback = doc.querySelector(".dev-annotate-setup-feedback");
    const footerClose = doc.querySelector(".dev-annotate-setup-footer").children[0];
    const promptText = doc.querySelector('[data-testid="dev-annotate-setup-prompt"]').children[0].textContent;
    const commandText = doc.querySelector('[data-testid="dev-annotate-setup-command"]').children[0].textContent;
    assert.equal(heading.textContent, "Live-Annotation der Oberfläche einrichten");
    assert.equal(closeX.getAttribute("aria-label"), "Schließen");
    assert.match(intro.textContent, /^Klicken Sie auf ein beliebiges Element \(Alt\+A\)/);
    assert.equal(copyPromptBtn.textContent, "Prompt kopieren");
    assert.equal(copyCommandBtn.textContent, "Befehl kopieren");
    assert.equal(footerClose.textContent, "Schließen");
    assert.match(promptText, /^Set up the WGS Extract browser UI annotation proxy for my running dev server\./);
    assert.equal(
      commandText,
      "pixi run python scripts/dev_annotate_proxy.py serve --upstream http://127.0.0.1:8787 --listen 127.0.0.1:8781",
    );

    // No clipboard API and a refusing execCommand produce the localized failure feedback.
    copyPromptBtn.click();
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(feedback.dataset.state, "failed");
    assert.equal(feedback.textContent, "Kopieren fehlgeschlagen – bitte manuell markieren und kopieren");

    // Classic re-renders <html lang> after a language change; the open dialog follows without rebuilding.
    doc.documentElement.setAttribute("lang", "pt-BR");
    assert.equal(setupBtn.textContent, "Configurar anotação");
    assert.equal(heading.textContent, "Configurar anotação ao vivo da interface");
    assert.equal(closeX.getAttribute("aria-label"), "Fechar");
    assert.equal(footerClose.textContent, "Fechar");
    assert.equal(feedback.textContent, "Falha ao copiar — selecione e copie manualmente");
    assert.equal(doc.querySelector('[data-testid="dev-annotate-setup-prompt"]').children[0].textContent, promptText);
    assert.equal(doc.querySelector('[data-testid="dev-annotate-setup-command"]').children[0].textContent, commandText);

    // Unsupported languages fall back to English.
    doc.documentElement.setAttribute("lang", "ja");
    assert.equal(setupBtn.textContent, "Set up annotation");
    assert.equal(footerClose.textContent, "Close");
  } finally {
    unmount();
  }
  assert.equal(doc.body.children.length, 0);
  doc.documentElement.setAttribute("lang", "fr");
  assert.equal(setupBtn.textContent, "Set up annotation", "Expected teardown to stop relocalizing");
});

test("Classic release build (WGSE_RELEASE_BUILD=1) omits dev-build-bar from emitted JS and mounts nothing", async (t) => {
  const distDir = buildClassicToTemp(t, { WGSE_RELEASE_BUILD: "1" });
  const jsFiles = [
    ...listJsFiles(path.join(distDir, "web", "src", "client")),
    ...listJsFiles(path.join(distDir, "shared")),
  ];
  assert.ok(jsFiles.length > 0, "Expected emitted Classic JS files");

  const forbidden =
    /dev-build-bar|Development build info|Server deploy|formatDevBuildLabel|formatDevBuildLeft|formatDevBuildRight|formatBuildAge|formatBuildDatetime|Set up annotation|Annotation einrichten|app\.devBuild\.|dev_annotate_proxy|wgse-annotate-setup/;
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
  assert.match(css, /\.dev-build-bar-annotate-setup\s*\{[^}]*height:\s*17px;[^}]*cursor:\s*pointer;/);
  assert.match(css, /\.dev-annotate-setup-dialog\s*\{[^}]*background:\s*var\(--panel\);/);
  assert.match(css, /body\s*\{[^}]*padding-bottom:\s*var\(--dev-build-bar-height,\s*0px\);/);
  assert.match(css, /\.detail-shell\s*\{[^}]*height:\s*calc\(100vh - var\(--dev-build-bar-height,\s*0px\)\);/);
});


test("#2914 development build ages stop their clock while hidden and catch up on return", async (t) => {
  const { distDir } = buildUntaggedClassicDevDist(t, "topic/display-clock");
  const { mountDevBuildBar } = await import(pathToFileURL(path.join(distDir, "web/src/client/dev-build-bar-runtime.js")).href);
  const info = {
    branch: "topic/display-clock", sha: "123456789abcdef", shortSha: "123456789",
    commitTime: "2026-01-01T00:00:00.000Z", deployTime: "2026-01-01T00:00:00.000Z",
    builtAt: "2026-01-01T00:00:00.000Z",
  };
  t.mock.timers.enable({ apis: ["Date", "setInterval"], now: Date.parse(info.commitTime) });
  let wakeups = 0;
  const interval = globalThis.setInterval;
  t.mock.method(globalThis, "setInterval", (callback, delay) => interval(() => { wakeups++; callback(); }, delay));
  const doc = createFakeDocument();
  doc.hidden = true;
  const unmount = mountDevBuildBar(info, {}, doc);
  const right = doc.querySelector(".dev-build-bar-right");
  const initial = right.textContent;
  t.mock.timers.tick(120000);
  assert.equal(wakeups, 0, "mounting hidden starts no display clock");
  assert.equal(right.textContent, initial);
  doc.hidden = false;
  doc.dispatchEvent(new Event("visibilitychange"));
  assert.equal(right.textContent, "Server deploy 2m ago");
  t.mock.timers.tick(30000);
  assert.equal(wakeups, 1);
  doc.hidden = true;
  doc.dispatchEvent(new Event("visibilitychange"));
  t.mock.timers.tick(120000);
  assert.equal(wakeups, 1, "hiding clears, rather than merely skips, the timer");
  unmount();
  doc.hidden = false;
  doc.dispatchEvent(new Event("visibilitychange"));
  t.mock.timers.tick(120000);
  assert.equal(wakeups, 1, "unmount removes the visibility listener");
});
