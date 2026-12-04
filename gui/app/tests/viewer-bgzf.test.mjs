import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { ViewerFiles } from "../dist/web/src/server/viewer-files.js";

const root = fileURLToPath(new URL("fixtures/viewer-bgzf/", import.meta.url));
const asset = new URL("../web/vendor/igv/igv.min.js", import.meta.url);
const files = ["single.fa.gz", "multi.fa.gz"].flatMap((name) => [name, `${name}.fai`, `${name}.gzi`])
  .concat("single.cram", "single.cram.crai");
const executablePath = !existsSync(chromium.executablePath()) && process.platform === "linux" && existsSync("/usr/bin/chromium")
  ? "/usr/bin/chromium" : undefined;

test("#2088: the shipped IGV reads the final BGZF FASTA block and draws CRAM reads", {
  skip: !executablePath && !existsSync(chromium.executablePath()) ? "Requires Chromium (provisioned by Linux GUI CI)." : false,
  timeout: 45_000,
}, async (t) => {
  const code = await readFile(asset);
  const viewer = new ViewerFiles();
  const key = "viewer-bgzf-test";
  const grant = await viewer.grant(files.map((name) => path.join(root, name)), [root], key);
  const server = createServer(async (req, res) => {
    if (req.url === "/") {
      res.writeHead(200, { "content-type": "text/html; charset=utf-8" }).end('<!doctype html><div id="viewer"></div><script src="/igv.js"></script>');
    } else if (req.url === "/igv.js") {
      res.writeHead(200, { "content-type": "text/javascript" }).end(code);
    } else {
      try {
        await viewer.serve(req, res, req.url ?? "", [root], key);
      } catch (error) {
        if (!res.headersSent) res.writeHead(error.status ?? 500);
        res.end();
      }
    }
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => {
    server.closeAllConnections();
    return new Promise((resolve) => server.close(resolve));
  });
  const origin = `http://127.0.0.1:${server.address().port}`;
  const browser = await chromium.launch({ executablePath });
  t.after(() => browser.close());
  const context = await browser.newContext({ serviceWorkers: "block" });
  await context.route(/^https?:/, (route) => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
  const url = (name) => grant.urls.get(path.join(root, name));

  async function openFixture(t, name, { local = false, cram = false } = {}) {
    const page = await context.newPage();
    t.after(() => page.close());
    page.setDefaultTimeout(10_000);
    page.on("console", (message) => { if (message.type() === "error") t.diagnostic(message.text()); });
    await page.goto(origin);
    const fasta = `${name}.fa.gz`;
    const sources = [fasta, `${fasta}.fai`, `${fasta}.gzi`];
    const reference = local
      ? await Promise.all(sources.map(async (file) => ({ name: file, bytes: [...await readFile(path.join(root, file))] })))
      : sources.map(url);
    await page.evaluate(async ({ reference, local, track, headers }) => {
      const [fastaURL, indexURL, compressedIndexURL] = local
        ? reference.map(({ name, bytes }) => new File([new Uint8Array(bytes)], name)) : reference;
      window.fixtureViewer = await window.igv.createBrowser(document.querySelector("#viewer"), {
        reference: { id: "local", fastaURL, indexURL, compressedIndexURL, headers, wholeGenomeView: false },
        locus: "chr1:101-200", tracks: [], loadDefaultGenomes: false, showNavigation: false,
      });
      if (track && !await window.fixtureViewer.loadTrack(track)) throw new Error("Could not open the fixture's indexed CRAM.");
    }, {
      reference, local, headers: grant.headers,
      track: cram ? { type: "alignment", format: "cram", name: "Synthetic reads", indexed: true,
        url: url("single.cram"), indexURL: url("single.cram.crai"), headers: grant.headers } : undefined,
    });
    return page;
  }

  const bases = (page, start, end) => page.evaluate(([start, end]) =>
    window.fixtureViewer.genome.getSequence("chr1", start, end), [start, end]);

  await t.test("single-block HTTP FASTA supports the indexed CRAM read popup", async (t) => {
    const page = await openFixture(t, "single", { cram: true });
    assert.equal(await bases(page, 100, 112), "ACGTACGTACGT");
    const canvas = page.locator('[data-track-type="alignment"] canvas');
    const bounds = await canvas.boundingBox();
    assert.ok(bounds?.width);
    // The only read spans the initial locus, in the first row below coverage.
    await canvas.click({ position: { x: bounds.width / 2, y: 60 } });
    await page.locator(".igv-ui-popover").getByText(/fixture-read/).waitFor();
  });

  await t.test("multi-block HTTP FASTA includes a base on the final block boundary and reads the tail", async (t) => {
    const page = await openFixture(t, "multi");
    // This window ends at the first base of the final BGZF block, without triggering IGV's 100 kb prefetch.
    const spanning = await bases(page, 28_801, 128_801);
    assert.equal(spanning?.length, 100_000);
    assert.equal(spanning.slice(-3), "GTG");
    assert.equal(await bases(page, 191_901, 191_914), "TGTGTGTGTGTGT");
  });

  await t.test("a browser File reads the final block without an HTTP range", async (t) => {
    const page = await openFixture(t, "single", { local: true });
    assert.equal(await bases(page, 100, 112), "ACGTACGTACGT");
  });
});
