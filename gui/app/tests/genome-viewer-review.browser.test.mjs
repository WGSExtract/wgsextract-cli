import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir, readFile } from "node:fs/promises";
import http from "node:http";
import test from "node:test";
import { chromium } from "playwright";
import { parseTomlStrings } from "../dist/shared/localization.js";

const executablePath = process.platform === "linux" && existsSync("/usr/bin/chromium") ? "/usr/bin/chromium" : chromium.executablePath();
const output = new URL("../../../out/3159/viewer-review/", import.meta.url);
const locales = ["en", "de", "fr", "pt-BR"];
const localeByName = new Map(locales.map(locale => [locale, locale]));

async function fixture(t) {
  const tables = {};
  for (const locale of locales) {
    const table = parseTomlStrings(await readFile(new URL(`../../resources/BuiltinStrings/strings.${locale}.toml`, import.meta.url), "utf8"));
    tables[locale] = { ...Object.fromEntries(Object.entries(table).filter(([key]) => key.startsWith("viewer.")).map(([key, value]) => [key.slice(7), value])), annotationNotices: table["next.access.viewer.annotations"] };
  }
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://localhost");
    try {
      if (url.pathname === "/") {
        const locale = localeByName.get(url.searchParams.get("locale"));
        if (!locale) {
          res.writeHead(400, { "Content-Type": "text/plain; charset=utf-8" }).end("Unsupported viewer test locale");
          return;
        }
        const labels = { type: "genomeViewerLabels", locale, direction: "ltr", strings: tables[locale], session: {
          id: "fixture", locus: "chr1:200-400", files: {
            reference: { id: "local", name: "reference.fa" }, tracks: [],
            genes: { features: [], notices: [{ code: "geneMapMissing", fileName: "genes_hg38.tsv" }] },
            transcripts: { notices: [{ code: "transcriptsMissing", fileName: "transcripts_hg38.bed.gz", command: "wgsextract reference-data install transcripts" }] },
            rsids: { available: false, notices: [{ code: "rsidMissing", fileName: "dbsnp_hg38.tsv", build: "hg38" }] },
            cytobands: { features: [], notices: [{ code: "cytobandMissing", fileName: "cytobands_hg38.tsv" }] },
          },
        } };
        res.setHeader("Content-Type", "text/html; charset=utf-8");
        res.end(`<style>body{margin:0}iframe{border:0;width:100%;height:1100px}</style><iframe src="/viewer/context"></iframe><script>
          window.addEventListener('message', event => {
            if(event.data.type === 'genomeViewerReady') event.source.postMessage(${JSON.stringify(labels)}, location.origin);
            if(event.data.type === 'genomeViewerSize') document.querySelector('iframe').style.height = event.data.height + 'px';
          });</script>`);
        return;
      }
      if (url.pathname === "/launcher" || url.pathname === "/viewer") {
        res.setHeader("Content-Type", "text/html; charset=utf-8");
        res.end('<div id="app"><button data-genome-viewer-open>Viewer</button></div>');
        return;
      }
      if (url.pathname === "/vendor/igv/igv.min.js") {
        // Only annotation-notice layout is under test; genomic decoding is not needed.
        res.setHeader("Content-Type", "text/javascript");
        res.end('window.igv = { createBrowser: async () => ({ genome: {}, on() {}, search: async () => true, trackViews: [] }), removeBrowser() {} };');
        return;
      }
      const file = url.pathname === "/viewer/context" ? "web/viewer.html"
        : url.pathname.startsWith("/client/") ? `dist/web/src${url.pathname}`
        : url.pathname.startsWith("/shared/") ? `dist${url.pathname}`
        : `web${url.pathname}`;
      res.setHeader("Content-Type", file.endsWith(".css") ? "text/css" : file.endsWith(".html") ? "text/html; charset=utf-8" : "text/javascript");
      res.end(await readFile(new URL(`../${file}`, import.meta.url)));
    } catch { res.writeHead(404).end(); }
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  return { browser, origin: `http://127.0.0.1:${server.address().port}` };
}

const options = { timeout: 60_000, skip: !existsSync(executablePath) ? "Requires installed Chromium." : false };
test("#3159 real scoped viewer notices wrap without button affordances in every locale", options, async t => {
  const { browser, origin } = await fixture(t);
  await mkdir(output, { recursive: true });
  for (const locale of ["en", "de", "fr", "pt-BR"]) for (const width of [360, 1024]) {
    await t.test(`${locale} at ${width}px`, async () => {
      const page = await browser.newPage({ viewport: { width, height: 1100 } });
      try {
        const errors = [];
        page.on("pageerror", error => errors.push(error.message));
        await page.goto(`${origin}/?locale=${locale}`);
        const frame = page.frameLocator("iframe");
        await frame.locator("[data-viewer-notices] summary").click();
        const bar = frame.locator("[data-viewer-resources]");
        await bar.locator("span").first().waitFor();
        await page.waitForFunction(() => {
          const frame = document.querySelector("iframe");
          return frame.getBoundingClientRect().height >= frame.contentDocument.querySelector("#genome-viewer").getBoundingClientRect().height;
        });
        await page.screenshot({ path: new URL(`notices-${locale}-${width}.png`, output).pathname, fullPage: true });
        const metrics = await bar.evaluate(el => ({
          viewport: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth,
          wrap: getComputedStyle(el).flexWrap,
          notices: [...el.children].map(child => ({ text: child.textContent, width: child.getBoundingClientRect().width,
            whiteSpace: getComputedStyle(child).whiteSpace, cursor: getComputedStyle(child).cursor, background: getComputedStyle(child).backgroundColor })),
        }));
        assert.equal(metrics.notices.length, 4);
        assert.ok(metrics.scroll <= metrics.viewport, JSON.stringify(metrics));
        assert.equal(metrics.wrap, "wrap");
        for (const notice of metrics.notices) {
          assert.ok(notice.width <= metrics.viewport, JSON.stringify(notice));
          assert.equal(notice.whiteSpace, "normal");
          assert.notEqual(notice.cursor, "pointer");
        }
        await bar.locator("span").first().hover();
        assert.equal(await bar.locator("span").first().evaluate(el => getComputedStyle(el).backgroundColor), metrics.notices[0].background);
        assert.deepEqual(errors, []);
      } finally { await page.close(); }
    });
  }
});

test("#3159 launcher acknowledges an install before its API response settles", options, async t => {
  const { browser, origin } = await fixture(t);
  const page = await browser.newPage();
  const requested = Promise.withResolvers();
  const release = Promise.withResolvers();
  t.after(() => release.resolve());
  await page.route("**/api/viewer/install", async route => {
    requested.resolve();
    await release.promise;
    await route.fulfill({ json: { ok: true } });
  });
  await page.goto(`${origin}/launcher`);
  await page.evaluate(async () => {
    const { openGenomeViewer } = await import("/client/genome-viewer-launcher.js");
    openGenomeViewer("en", {}, document.querySelector("button"));
  });
  const frame = page.frameLocator("iframe");
  await frame.locator("#app").waitFor();
  await frame.locator("#app").evaluate(() => {
    window.installReplies = [];
    window.addEventListener("message", event => window.installReplies.push(event.data));
    parent.postMessage({ type: "genomeViewerInstallResource", requestID: "install-regression", resource: "dbsnp", build: "hg38" }, location.origin);
  });
  await requested.promise;
  const child = page.frames().find(candidate => candidate !== page.mainFrame());
  try {
    await child.waitForFunction(() => window.installReplies.some(reply => reply.type === "genomeViewerInstallAccepted"), null, { timeout: 3000 });
    assert.deepEqual(await child.evaluate(() => window.installReplies), [{ type: "genomeViewerInstallAccepted", requestID: "install-regression" }]);
  } finally {
    release.resolve();
    await child.waitForFunction(() => window.installReplies.some(reply => reply.type === "genomeViewerInstallResult"));
    await page.evaluate(async () => (await import("/client/genome-viewer-launcher.js")).closeGenomeViewer());
  }
});

test("#3176 viewer fixture rejects a script-closing locale", options, async t => {
  const { browser, origin } = await fixture(t);
  const page = await browser.newPage();
  const locale = "</script><script>globalThis.localeInjected=true</script>";
  const response = await page.goto(`${origin}/?locale=${encodeURIComponent(locale)}`);
  assert.equal(await page.evaluate(() => globalThis.localeInjected === true), false);
  assert.equal(response.status(), 400);
  assert.equal(await response.text(), "Unsupported viewer test locale");
});
