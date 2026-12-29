#!/usr/bin/env node
/**
 * Fast multi-viewport layout + performance + API-waterfall audit for the New UI (/next/).
 *
 * Usage:
 *   npm run audit:ui -- --url http://127.0.0.1:8788
 *   npm run audit:ui -- --url http://127.0.0.1:8788 --widths 320,402,820,1440 --json ../../out/ui-audit.json
 */
import fs from "node:fs";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { chromium } from "playwright";
import { auditLibrary, painted } from "./audit-library.mjs";

function parseArgs(argv) {
  const opts = {
    url: "http://127.0.0.1:8788",
    widths: [320, 375, 402, 740, 820],
    perfWidth: 402,
    routes: null,
    json: null,
    warnOnly: false,
    apiBurstLimit: 12,
    library: false,
    slowApiMs: 250,
  };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--url" && argv[i + 1]) opts.url = argv[++i].replace(/\/$/, "");
    else if (arg === "--widths") {
      const widths = argv[++i]?.split(",").map((n) => Number(n.trim())) ?? [];
      if (!widths.length || widths.some((n) => !Number.isSafeInteger(n) || n < 240)) {
        throw new Error("--widths requires comma-separated integers of at least 240 pixels");
      }
      opts.widths = widths;
    } else if (arg === "--perf-width" && argv[i + 1]) opts.perfWidth = Number(argv[++i]);
    else if (arg === "--routes" && argv[i + 1])
      opts.routes = argv[++i]
        .split(",")
        .map((r) => r.trim())
        .filter(Boolean);
    else if (arg === "--json" && argv[i + 1]) opts.json = argv[++i];
    else if (arg === "--library") opts.library = true;
    else if (arg === "--warn-only") opts.warnOnly = true;
    else if (arg === "--help" || arg === "-h") {
      console.log(
        "Usage: node scripts/audit-ui.mjs [--url http://127.0.0.1:8788] [--widths 320,375,402,740,820] [--routes /next/,...] [--json path] [--warn-only] [--library]"
      );
      process.exit(0);
    }
  }
  return opts;
}

const DEFAULT_ROUTES = [
  "/next/",
  "/next/tasks",
  "/next/jobs",
  "/next/viewer",
  "/next/references/genomes",
  "/next/references/data",
  "/next/programs",
  "/next/learn",
  "/next/settings",
];

function normalizeApiPath(rawPath) {
  return rawPath.replace(/\?source=[^&]+/, "?source=<PATH>").replace(/\/[0-9a-f-]{12,}/gi, "/<ID>");
}

async function discoverPersonRoute(browser, baseUrl) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  try {
    await page.goto(`${baseUrl}/next/`, { waitUntil: "networkidle", timeout: 15_000 });
    await page.waitForTimeout(250);
    return await page.evaluate(() => {
      const link = globalThis.document.querySelector('a[href^="/next/people/"], a[href^="/next/person/"]');
      return link?.getAttribute("href") ?? null;
    });
  } catch {
    return null;
  } finally {
    await page.close();
  }
}

async function auditPerfAndApis(browser, baseUrl, routes, width, slowApiMs, apiBurstLimit, measureLibrary = false) {
  const reports = [];
  for (const route of routes) {
    const ctx = await browser.newContext({ viewport: { width, height: 874 } });
    const page = await ctx.newPage();
    const cdp = await ctx.newCDPSession(page);
    await cdp.send("Performance.enable");

    const apiCalls = [];
    const pageErrors = [];
    const reqStart = new Map();
    page.on("pageerror", (err) => pageErrors.push(String(err)));
    page.on("request", (req) => reqStart.set(req, performance.now()));
    page.on("response", (res) => {
      const req = res.request();
      const ms = Math.round(performance.now() - (reqStart.get(req) ?? performance.now()));
      const url = new URL(res.url());
      if (url.pathname.startsWith("/v1/") || url.pathname.startsWith("/api/")) {
        apiCalls.push({
          path: url.pathname + url.search,
          pattern: normalizeApiPath(url.pathname + url.search),
          status: res.status(),
          ms,
        });
      }
    });

    await page.addInitScript(() => {
      globalThis.__auditLongTasks = [];
      try {
        new globalThis.PerformanceObserver((list) => {
          for (const entry of list.getEntries()) {
            globalThis.__auditLongTasks.push({ dur: Math.round(entry.duration), start: Math.round(entry.startTime) });
          }
        }).observe({ type: "longtask", buffered: true });
      } catch {
        // Longtask observer unavailable.
      }
    });

    const t0 = performance.now();
    const response = await page.goto(`${baseUrl}${route}`, { waitUntil: "domcontentloaded", timeout: 20_000 });
    if (!response || response.status() >= 400) {
      throw new Error(`Navigation to ${route} failed (${response ? response.status() : "no response"})`);
    }
    await page.locator('#app[data-state="ready"]').waitFor({ timeout: 10_000 });
    let firstDataRenderMs;
    if (measureLibrary && route === "/next/") {
      await page.getByRole("table", { name: "Library", exact: true }).waitFor();
      await painted(page);
      firstDataRenderMs = performance.now() - t0;
    }
    await page.waitForTimeout(300);
    const wallMs = Math.round(performance.now() - t0 - 300);

    const domMetrics = await page.evaluate(() => {
      const paints = Object.fromEntries(
        globalThis.performance.getEntriesByType("paint").map((p) => [p.name, Math.round(p.startTime)])
      );
      return {
        domNodes: globalThis.document.querySelectorAll("*").length,
        fcpMs: paints["first-contentful-paint"] || 0,
        longTasks: globalThis.__auditLongTasks || [],
      };
    });

    const cdpRaw = await cdp.send("Performance.getMetrics");
    const cdpMap = Object.fromEntries(cdpRaw.metrics.map((m) => [m.name, m.value]));
    const scriptMs = Math.round((cdpMap.ScriptDuration || 0) * 1000);
    const layoutMs = Math.round((cdpMap.LayoutDuration || 0) * 1000);
    const heapMB = Math.round(((cdpMap.JSHeapUsedSize || 0) / 1048576) * 10) / 10;

    const exactCounts = new Map();
    const patternCounts = new Map();
    for (const c of apiCalls) {
      exactCounts.set(c.path, (exactCounts.get(c.path) || 0) + 1);
      patternCounts.set(c.pattern, (patternCounts.get(c.pattern) || 0) + 1);
    }
    const duplicates = [...exactCounts.entries()].filter(([, n]) => n > 1);
    const nPlusOne = [...patternCounts.entries()].filter(([, n]) => n >= apiBurstLimit);
    const slowApis = apiCalls.filter((c) => c.ms >= slowApiMs);
    const failedApis = apiCalls.filter((c) => c.status >= 400);

    reports.push({
      route,
      wallMs,
      fcpMs: domMetrics.fcpMs,
      scriptMs,
      layoutMs,
      heapMB,
      domNodes: domMetrics.domNodes,
      longTasks: domMetrics.longTasks,
      apiCount: apiCalls.length,
      duplicates,
      nPlusOne,
      slowApis,
      failedApis,
      pageErrors,
      ...(firstDataRenderMs !== undefined
        ? { library: await auditLibrary(browser, page, cdp, firstDataRenderMs) }
        : {}),
    });
    await ctx.close();
  }
  return reports;
}

async function auditLayoutWidths(browser, baseUrl, routes, widths) {
  const layoutIssues = [];
  for (const width of widths) {
    const page = await browser.newPage({ viewport: { width, height: 874 } });
    for (const route of routes) {
      const response = await page.goto(`${baseUrl}${route}`, { waitUntil: "domcontentloaded", timeout: 15_000 });
      if (!response || response.status() >= 400) {
        throw new Error(
          `Layout audit navigation to ${route} at ${width}px failed (${response ? response.status() : "no response"})`
        );
      }
      await page.locator('#app[data-state="ready"]').waitFor({ timeout: 10_000 });
      await page.waitForTimeout(150);
      const found = await page.evaluate(() => {
        const vw = globalThis.innerWidth;
        const overflow = globalThis.document.documentElement.scrollWidth - vw;
        const squished = [];
        for (const el of globalThis.document.querySelectorAll(
          "p, span, strong, li, a, button, td, th, h1, h2, h3, label, small"
        )) {
          const st = globalThis.getComputedStyle(el);
          if (st.display === "none" || st.visibility === "hidden" || Number(st.opacity) === 0) continue;
          const closedDetails = el.closest("details:not([open])");
          if (closedDetails && !el.closest("summary")) continue;
          const r = el.getBoundingClientRect();
          if (r.width === 0 || r.height === 0) continue;
          const txt = (el.textContent || "").trim();
          if (txt.length >= 16 && r.width < 40 && r.height > 80) {
            squished.push({
              tag: el.tagName.toLowerCase(),
              cls: String(el.className || "").slice(0, 40),
              w: Math.round(r.width),
              h: Math.round(r.height),
              text: txt.slice(0, 50),
            });
          }
        }
        return { overflow: overflow > 2 ? Math.round(overflow) : 0, squished: squished.slice(0, 6) };
      });
      if (found.overflow || found.squished.length) {
        layoutIssues.push({ width, route, ...found });
      }
    }
    await page.close();
  }
  return layoutIssues;
}

const opts = parseArgs(process.argv.slice(2));
const browser = await chromium.launch({ headless: true });
try {
  const routes = opts.routes ? [...opts.routes] : [...DEFAULT_ROUTES];
  if (!opts.routes) {
    const personRoute = await discoverPersonRoute(browser, opts.url);
    if (personRoute) routes.splice(1, 0, personRoute);
  }

  const perf = await auditPerfAndApis(
    browser,
    opts.url,
    routes,
    opts.perfWidth,
    opts.slowApiMs,
    opts.apiBurstLimit,
    opts.library
  );
  const layoutIssues = await auditLayoutWidths(browser, opts.url, routes, opts.widths);

  console.log("=== PERF & API AUDIT ===");
  for (const r of perf) {
    console.log(
      `${r.route.padEnd(28)} wall=${String(r.wallMs).padStart(4)}ms fcp=${String(r.fcpMs).padStart(3)}ms js=${String(r.scriptMs).padStart(3)}ms dom=${String(r.domNodes).padStart(4)} heap=${String(r.heapMB).padStart(4)}MB apis=${String(r.apiCount).padStart(2)} LT=${r.longTasks.length}`
    );
    if (r.duplicates.length) console.log(`  DUP_API: ${r.duplicates.map(([k, n]) => `${k} x${n}`).join(", ")}`);
    if (r.nPlusOne.length) console.log(`  N+1_API: ${r.nPlusOne.map(([k, n]) => `${k} x${n}`).join(", ")}`);
    for (const s of r.slowApis) console.log(`  SLOW_API: ${s.ms}ms ${s.path}`);
    for (const e of r.failedApis) console.log(`  HTTP_${e.status}: ${e.path}`);
    for (const pe of r.pageErrors) console.log(`  PAGE_ERROR: ${pe}`);
  }

  console.log("\n=== RESPONSIVE LAYOUT AUDIT ===");
  if (!layoutIssues.length) {
    console.log(
      `ALL CLEAN across ${opts.widths.length} widths (${opts.widths.join(", ")}px) x ${routes.length} routes.`
    );
  } else {
    for (const issue of layoutIssues) {
      console.log(
        `ISSUE ${issue.width}px ${issue.route}: overflow=${issue.overflow}px squished=${issue.squished.length}`
      );
      for (const s of issue.squished) console.log(`  ${s.tag}.${s.cls} ${s.w}x${s.h} "${s.text}"`);
    }
  }

  const summary = { url: opts.url, widths: opts.widths, routes, perf, layoutIssues };
  if (opts.json) {
    fs.mkdirSync(path.dirname(path.resolve(opts.json)), { recursive: true });
    fs.writeFileSync(opts.json, JSON.stringify(summary, null, 2));
  }

  const hardFailures =
    layoutIssues.length +
    perf.reduce((sum, r) => sum + r.duplicates.length + r.nPlusOne.length + r.pageErrors.length, 0);
  if (hardFailures > 0 && !opts.warnOnly) process.exitCode = 1;
} finally {
  await browser.close();
}
