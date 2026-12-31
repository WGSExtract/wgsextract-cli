import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import test from "node:test";
import { chromium, errors } from "playwright";
import { hideAlignmentTrack } from "../scripts/viewer-parity-track.mjs";

const executablePath = process.platform === "linux" && !existsSync(chromium.executablePath())
    ? "/usr/bin/chromium" : chromium.executablePath();

test("#2205 scoped parity requires the alignment viewport to disappear, not detach", {
    skip: !existsSync(executablePath) && "Requires installed Chromium.",
}, async (t) => {
    const browser = await chromium.launch({ executablePath });
    t.after(() => browser.close());
    const page = await browser.newPage();
    page.setDefaultTimeout(3_000);
    await page.setContent(`
        <input type="checkbox" checked>
        <iframe srcdoc='<div data-track-type="alignment"><canvas></canvas></div>'></iframe>
    `);
    const track = page.getByRole("checkbox");
    const viewport = page.frameLocator("iframe").locator('[data-track-type="alignment"]');
    await viewport.waitFor();
    await track.evaluate((checkbox) => {
        const view = document.querySelector("iframe").contentDocument.querySelector('[data-track-type="alignment"]');
        checkbox.onchange = () => { view.style.display = checkbox.checked ? "" : "none"; };
    });
    await hideAlignmentTrack(track, viewport);
    assert.equal(await viewport.count(), 1);
    assert.equal(await viewport.isVisible(), false);
    await track.check();
    await viewport.waitFor();

    // A checkbox change alone is not proof that the reads disappeared.
    await track.evaluate((checkbox) => { checkbox.onchange = null; });
    page.setDefaultTimeout(1_000);
    await assert.rejects(hideAlignmentTrack(track, viewport), errors.TimeoutError);
    assert.equal(await track.isChecked(), false);
    assert.equal(await viewport.isVisible(), true);
});
