import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { parseArgs } from "node:util";
import { chromium, webkit } from "playwright";

const { values } = parseArgs({ options: {
    url: { type: "string" }, fixture: { type: "string" }, out: { type: "string" }, chromium: { type: "string" },
    browser: { type: "string", default: "chromium" }, bam: { type: "string" },
} });
if (!values.url || !values.fixture || !values.out || !["chromium", "webkit"].includes(values.browser)) {
    throw new Error("Usage: --url URL --fixture DIR --out DIR [--browser chromium|webkit] [--chromium PATH] [--bam FILE]");
}
const origin = new URL(values.url).origin;
assert.ok(["localhost", "127.0.0.1", "[::1]"].includes(new URL(origin).hostname));
const out = path.resolve(values.out);
await mkdir(out, { recursive: true });
const workspace = path.resolve(values.fixture, "home/wgs-extract-dev");
const fasta = path.join(workspace, "references/genomes/parity-hs38.fa.gz");
const cram = path.join(workspace, "mygenomes/Reginald/reginald-mcdonald.GRCh38.30x.cram");
// The fixture's original BAMs describe different reference dictionaries. Derive a matching BAM from the CRAM.
const bam = values.bam ? path.resolve(values.bam) : path.join(out, "parity-reads & local.bam");
if (!values.bam) {
    execFileSync("samtools", ["view", "-b", "-T", fasta, "-o", bam, cram]);
    execFileSync("samtools", ["index", bam]);
}
const browser = await (values.browser === "webkit" ? webkit : chromium).launch({ executablePath: values.chromium });
const context = await browser.newContext({ viewport: { width: 1400, height: 900 }, colorScheme: "light", serviceWorkers: "block" });
const messages = [];
const byteResponses = [];
const outside = [];
await context.route("**/*", (route) => {
    if (new URL(route.request().url()).origin === origin) return route.continue();
    outside.push(route.request().url());
    return route.abort();
});
const page = await context.newPage();
page.setDefaultTimeout(15_000);
page.on("console", (message) => messages.push({ type: message.type(), text: message.text() }));
page.on("pageerror", (error) => messages.push({ type: "pageerror", text: error.stack }));
page.on("response", (response) => {
    if (!new URL(response.url()).pathname.startsWith("/viewer-data/")) return;
    const headers = response.headers();
    byteResponses.push({ method: response.request().method(), status: response.status(), requestRange: response.request().headers().range,
        contentRange: headers["content-range"], length: headers["content-length"], encoding: headers["content-encoding"] });
});

async function clickRead(viewer) {
    const track = viewer.locator('[data-track-type="alignment"]');
    const canvas = track.locator("canvas");
    const bounds = await canvas.boundingBox();
    assert.ok(bounds?.width, "Alignment canvas must have a visible width.");
    // Both files contain the same single read across the entire initial locus, in IGV's first row below coverage.
    await canvas.click({ position: { x: bounds.width / 2, y: 60 } });
    await viewer.locator(".igv-ui-popover").getByText("Read Name: read1", { exact: true }).waitFor();
    await viewer.locator(".igv-ui-popover > div:first-child > div:last-child").click();
    assert.equal(await viewer.getByText("Error loading track data").count(), 0);
}

try {
    await page.goto(`${origin}/next/#setup`);
    const offline = page.getByRole("button", { name: "Stay offline", exact: true });
    if (await offline.waitFor({ timeout: 3_000 }).then(() => true, () => false)) await offline.click();
    await page.goto(`${origin}/next/#library`);
    await page.getByRole("link", { name: /Reginald/i }).first().click();
    const opener = page.getByRole("button", { name: `Open ${path.basename(cram)} in genome viewer` });
    await opener.click();
    const viewer = page.frameLocator(".scoped-viewer iframe");
    const position = page.getByRole("searchbox", { name: "Position" });
    await position.waitFor();
    const alignmentTrack = viewer.locator('[data-track-type="alignment"]');
    const cramLabel = alignmentTrack.getByText(`Reginald · ${path.basename(cram)}`, { exact: true });
    await cramLabel.waitFor();
    const pileup = page.getByRole("link", { name: "Learn about reads and depth" });
    assert.equal(await pileup.getAttribute("href"), "#learn/sequencing/diagram-read-pileup");
    await clickRead(viewer);
    await page.screenshot({ path: path.join(out, "viewer-cram.png"), fullPage: true, animations: "disabled" });

    await position.fill("chrUnknown:101-200");
    await position.press("Enter");
    await viewer.getByRole("alert").getByText(/Position not found/).waitFor();
    await position.fill("chr1:120-179");
    await position.press("Enter");
    await viewer.getByRole("alert").waitFor({ state: "hidden" });
    await page.getByLabel("Jump to").selectOption("start");
    await page.waitForFunction(() => document.querySelector("#viewer-locus")?.value === "chr1:101-200");

    const track = page.getByRole("checkbox", { name: /Show track for Reginald/ });
    await track.uncheck();
    await viewer.locator('[data-track-type="alignment"]').waitFor({ state: "detached" });
    await track.check();
    await cramLabel.waitFor();
    await clickRead(viewer);
    await page.getByRole("button", { name: "Back to Reginald" }).click();
    assert.equal(await opener.evaluate((button) => button === document.activeElement), true);

    await page.getByRole("link", { name: /Alex/i }).first().click();
    const unindexed = page.getByRole("button", { name: /Open NG1A2B3C4D.bam in genome viewer/ });
    await unindexed.click();
    await page.getByRole("alert").getByText(/has no index/).waitFor();
    await page.getByRole("button", { name: "Review index repair" }).waitFor();
    await page.getByRole("button", { name: "Back to Alex" }).click();
    assert.equal(await unindexed.evaluate((button) => button === document.activeElement), true);

    await page.goto(`${origin}/next/#viewer`);
    await page.getByText("Choose files manually", { exact: true }).click();
    await page.getByLabel(/Local reference FASTA and index/).setInputFiles([fasta, `${fasta}.fai`, `${fasta}.gzi`]);
    await page.getByLabel(/Reads, variants and their indexes/).setInputFiles([bam, `${bam}.bai`]);
    await page.getByLabel("Assembly label (optional)").selectOption("GRCh38 / hg38");
    await page.getByLabel("Position (1-based, inclusive)").fill("chr1:101-200");
    await page.getByRole("button", { name: "Open local files", exact: true }).click();
    await viewer.getByRole("status").getByText(/Local tracks loaded/).waitFor();
    const bamLabel = alignmentTrack.getByText(path.basename(bam), { exact: true });
    await bamLabel.waitFor();
    await clickRead(viewer);
    await page.getByText("Supplemental tracks", { exact: true }).click();
    await page.locator(".scoped-viewer").getByLabel(/Select BED, indexed BED.gz/).setInputFiles({
        name: "parity-region.bed", mimeType: "text/plain", buffer: Buffer.from("chr1\t110\t120\tparity-region\n"),
    });
    await page.getByRole("button", { name: "Apply supplemental tracks" }).click();
    await viewer.locator(".igv-track-label").filter({ hasText: "parity-region.bed" }).waitFor();
    await bamLabel.waitFor();
    await clickRead(viewer);
    await page.screenshot({ path: path.join(out, "viewer-bam.png"), fullPage: true, animations: "disabled" });
    await pileup.click();
    await page.locator("#diagram-read-pileup:focus").waitFor();
    const ranged = byteResponses.filter(({ requestRange }) => requestRange);
    assert.ok(ranged.length, "Scoped CRAM must fetch bytes through the real loopback routes.");
    for (const { status, contentRange, length, encoding } of ranged) {
        assert.equal(status, 206);
        const range = /^bytes (\d+)-(\d+)\/\d+$/.exec(contentRange ?? "");
        assert.ok(range);
        assert.equal(Number(length), Number(range[2]) - Number(range[1]) + 1);
        assert.equal(encoding, undefined);
    }
    assert.deepEqual(outside, []);
    assert.deepEqual(messages.filter(({ type }) => type === "error" || type === "pageerror"), []);
    console.log("CRAM and BAM show read1. Scoped search, track visibility, local overlays and missing-index recovery work without browser errors.");
} finally {
    await writeFile(path.join(out, "proof.json"), JSON.stringify({ messages, byteResponses, outside }, null, 2));
    await browser.close();
}
