import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { deflateSync } from "node:zlib";
import test from "node:test";
import { launchBrowser as openBrowser, slugFor } from "./browser.mjs";
import { openPhotoChooser } from "./person-menu.mjs";
import { startPreview } from "./preview.mjs";

const adaId = "a".repeat(32);
const graceId = "b".repeat(32);

/** Minimal valid 2-frame animated 1x1 GIF89a (frame 1 red, frame 2 blue). */
const animatedTwoFrameGif = Buffer.from([
  // Header: GIF89a
  0x47, 0x49, 0x46, 0x38, 0x39, 0x61,
  // Logical Screen Descriptor: 1x1, GCT with 2 entries
  0x01, 0x00, 0x01, 0x00, 0x80, 0x00, 0x00,
  // Global Color Table: index 0 = red (225,40,40), index 1 = blue (35,95,225)
  0xe1, 0x28, 0x28, 0x23, 0x5f, 0xe1,
  // NETSCAPE2.0 looping extension
  0x21, 0xff, 0x0b, 0x4e, 0x45, 0x54, 0x53, 0x43, 0x41, 0x50, 0x45, 0x32, 0x2e, 0x30, 0x03, 0x01, 0x00, 0x00, 0x00,
  // Frame 1 GCE (delay 20ms) + Image Descriptor (1x1 color 0 = red)
  0x21, 0xf9, 0x04, 0x00, 0x02, 0x00, 0x00, 0x00, 0x2c, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00, 0x01, 0x00, 0x00, 0x02,
  0x02, 0x44, 0x01, 0x00,
  // Frame 2 GCE (delay 20ms) + Image Descriptor (1x1 color 1 = blue)
  0x21, 0xf9, 0x04, 0x00, 0x02, 0x00, 0x00, 0x00, 0x2c, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00, 0x01, 0x00, 0x00, 0x02,
  0x02, 0x4c, 0x01, 0x00,
  // Trailer
  0x3b,
]);

function crc32(buffer) {
  let crc = 0xffffffff;
  for (const byte of buffer) {
    crc ^= byte;
    for (let bit = 0; bit < 8; bit += 1) {
      crc = (crc >>> 1) ^ (crc & 1 ? 0xedb88320 : 0);
    }
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function pngChunk(type, data) {
  const typeBytes = Buffer.from(type, "ascii");
  const length = Buffer.alloc(4);
  length.writeUInt32BE(data.length, 0);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(Buffer.concat([typeBytes, data])), 0);
  return Buffer.concat([length, typeBytes, data, crc]);
}

/**
 * Create a rectangular RGB PNG with a bright red left half and bright blue right half,
 * so dragging right (revealing left half) vs dragging left (revealing right half) produces
 * measurably distinct cropped images.
 */
function splitLandscapePng(width, height) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 2; // RGB
  const rows = [];
  for (let y = 0; y < height; y += 1) {
    const row = Buffer.alloc(1 + width * 3);
    row[0] = 0;
    for (let x = 0; x < width; x += 1) {
      const leftHalf = x < width / 2;
      row[1 + x * 3] = leftHalf ? 225 : 35;
      row[2 + x * 3] = leftHalf ? 40 : 95;
      row[3 + x * 3] = leftHalf ? 40 : 225;
    }
    rows.push(row);
  }
  const idat = deflateSync(Buffer.concat(rows));
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    pngChunk("IHDR", ihdr),
    pngChunk("IDAT", idat),
    pngChunk("IEND", Buffer.alloc(0)),
  ]);
}

/**
 * Create a PNG with a semi-transparent alpha channel to verify PNG transparency preservation.
 */
function transparentPng(size) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0);
  ihdr.writeUInt32BE(size, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // RGBA
  const rows = [];
  for (let y = 0; y < size; y += 1) {
    const row = Buffer.alloc(1 + size * 4);
    row[0] = 0;
    for (let x = 0; x < size; x += 1) {
      row[1 + x * 4] = 40;
      row[2 + x * 4] = 180;
      row[3 + x * 4] = 120;
      row[4 + x * 4] = x < size / 4 ? 0 : 255;
    }
    rows.push(row);
  }
  const idat = deflateSync(Buffer.concat(rows));
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    pngChunk("IHDR", ihdr),
    pngChunk("IDAT", idat),
    pngChunk("IEND", Buffer.alloc(0)),
  ]);
}

async function decodeImageStats(page, bytes, mimeType) {
  return page.evaluate(
    async ({ raw, type }) => {
      const blob = new globalThis.Blob([new Uint8Array(raw)], { type });
      const url = URL.createObjectURL(blob);
      try {
        const img = new globalThis.Image();
        await new Promise((resolve, reject) => {
          img.onload = resolve;
          img.onerror = reject;
          img.src = url;
        });
        const canvas = document.createElement("canvas");
        canvas.width = img.naturalWidth;
        canvas.height = img.naturalHeight;
        const ctx = canvas.getContext("2d");
        ctx.drawImage(img, 0, 0);
        const pixel = ctx.getImageData(Math.floor(canvas.width / 2), Math.floor(canvas.height / 2), 1, 1).data;
        return {
          width: img.naturalWidth,
          height: img.naturalHeight,
          centerRgb: [pixel[0], pixel[1], pixel[2]],
        };
      } finally {
        URL.revokeObjectURL(url);
      }
    },
    { raw: [...bytes], type: mimeType }
  );
}

test(
  "#2732: person photo crop editor supports circular drag/zoom crop, re-crop existing avatar, cancel, and HEIC fallback",
  { timeout: 60_000 },
  async (t) => {
    const widePng = splitLandscapePng(400, 200);
    const fakeHeic = Buffer.from([
      0x00, 0x00, 0x00, 0x18, 0x66, 0x74, 0x79, 0x70, 0x68, 0x65, 0x69, 0x63, 0x00, 0x00, 0x00, 0x00, 0x6d, 0x69, 0x66,
      0x31, 0x68, 0x65, 0x69, 0x63,
    ]);
    const [url, browser] = await Promise.all([startPreview(t), openBrowser(t)]);
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    let page;
    let delayedAdjustGet = null;
    let delayedAdjustStarted = null;
    try {
      let currentAvatar = null;
      let currentPhotoBytes = null;
      const uploads = [];
      const fetchedSizes = [];

      page = await context.newPage();
      await page.addInitScript(() => {
        globalThis.__GFC_API_TOKEN__ = "test-shell";
        const created = new Set();
        let createCount = 0;
        const origCreate = URL.createObjectURL.bind(URL);
        const origRevoke = URL.revokeObjectURL.bind(URL);
        URL.createObjectURL = (obj) => {
          createCount += 1;
          const out = origCreate(obj);
          created.add(out);
          return out;
        };
        URL.revokeObjectURL = (u) => {
          created.delete(u);
          return origRevoke(u);
        };
        globalThis.__ACTIVE_BLOB_URLS__ = () => [...created];
        globalThis.__BLOB_CREATE_COUNT__ = () => createCount;
      });
      await page.route("**/api/next/settings", (route) =>
        route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
      );
      await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: [] } }));
      await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
      await page.route("**/v1/library?include_unlisted=1", (route) =>
        route.fulfill({
          json: {
            version: "a".repeat(64),
            people: [
              {
                id: adaId,
                name: "Ada Lovelace",
                relationship: "Self",
                folder: "My Genomes/Ada",
                ...(currentAvatar ? { avatar: currentAvatar } : {}),
                files: [],
              },
              {
                id: graceId,
                name: "Grace Hopper",
                folder: "My Genomes/Grace",
                files: [],
              },
            ],
            unassigned: [],
            unlisted: [],
          },
        })
      );
      await page.route(`**/v1/library/people/${adaId}/photo*`, async (route) => {
        const method = route.request().method();
        if (method === "GET") {
          if (!currentAvatar || !currentPhotoBytes) {
            await route.fulfill({ status: 404, json: { error: { code: "not_found", message: "No photo" } } });
            return;
          }
          const sizeParam = new URL(route.request().url()).searchParams.get("size") ?? "full";
          fetchedSizes.push(sizeParam);
          if (sizeParam === "full" && delayedAdjustGet) {
            const gate = delayedAdjustGet;
            const started = delayedAdjustStarted;
            delayedAdjustGet = null;
            delayedAdjustStarted = null;
            started?.resolve();
            await gate.promise;
          }
          await route
            .fulfill({
              status: 200,
              headers: {
                "content-type": currentAvatar.media_type,
                "x-content-type-options": "nosniff",
                etag: `"${currentAvatar.etag}"`,
              },
              body: currentPhotoBytes,
            })
            .catch(() => undefined);
          return;
        }
        if (method === "POST") {
          const body = route.request().postDataBuffer();
          const contentType = route.request().headers()["content-type"] ?? "application/octet-stream";
          assert.ok(body && body.length > 0, "upload sends image bytes");
          uploads.push({ bytes: Buffer.from(body), contentType });
          const isHeic = body.subarray(4, 8).toString("ascii") === "ftyp";
          currentPhotoBytes = Buffer.from(body);
          currentAvatar = {
            path: isHeic ? "person_photo.heic" : contentType === "image/jpeg" ? "person_photo.jpg" : "person_photo.png",
            mtime: 1_760_000_001_000 + uploads.length,
            media_type: isHeic ? "image/heic" : contentType,
            etag: `crop-upload-${uploads.length}`,
            removable: true,
          };
          await route.fulfill({ status: 200, json: { avatar: currentAvatar } });
          return;
        }
        await route.fulfill({ status: 405 });
      });

      const adaUrl = `${url}/next/people/ada-lovelace-${slugFor(adaId)}`;
      await page.goto(adaUrl, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { name: "Ada Lovelace" }).waitFor(); // locator-guard: dynamic — fixture person name

      const choosePhoto = async (file) => (await openPhotoChooser(page)).setFiles(file);
      const dialog = page.locator("dialog.photo-crop-dialog");
      const stage = dialog.locator(".crop-stage");
      const zoomSlider = dialog.getByLabel("Zoom", { exact: true });

      // 0. Oversized (> 20 MiB) photo selection fails immediately without creating a blob URL, decoding, or POSTing.
      const blobCreatesBeforeOversized = await page.evaluate(() => globalThis.__BLOB_CREATE_COUNT__());
      const chooser = await openPhotoChooser(page);
      // Create the oversized file in the page instead of transferring 20 MiB through Playwright.
      await chooser.element().evaluate((input) => {
        const dt = new globalThis.DataTransfer();
        dt.items.add(
          new globalThis.File([new Uint8Array(20 * 1024 * 1024 + 1)], "oversized.png", { type: "image/png" })
        );
        input.files = dt.files;
        input.dispatchEvent(new globalThis.Event("change", { bubbles: true }));
      });
      await page.locator("header.person-heading .person-photo-error[role=alert]").waitFor();
      assert.match(
        (await page.locator("header.person-heading .person-photo-error[role=alert]").textContent()) ?? "",
        /20 MB/
      );
      assert.equal(await dialog.count(), 0, "oversized file must not open the crop dialog");
      assert.equal(uploads.length, 0, "oversized file must not send POST");
      assert.equal(
        await page.evaluate(() => globalThis.__BLOB_CREATE_COUNT__()),
        blobCreatesBeforeOversized,
        "oversized file must not create a preview blob URL"
      );

      // 1. Choosing a rectangular PNG opens the circular crop editor dialog without uploading yet.
      await choosePhoto({ name: "wide.png", mimeType: "image/png", buffer: widePng });
      await dialog.waitFor({ state: "visible" });
      assert.equal(uploads.length, 0, "picking a decodable photo must not upload before Save photo");
      assert.equal(await dialog.getAttribute("aria-modal"), "true");
      assert.equal(await dialog.locator("svg.crop-overlay circle").count(), 3, "circular mask + crisp ring rendered");
      const previewUrlOnOpen = await dialog.locator("img.crop-image").getAttribute("src");
      assert.ok(previewUrlOnOpen?.startsWith("blob:"), "crop dialog previews photo via object URL");

      // 2. Escape and Cancel both abort without uploading and revoke the preview blob URL cleanly.
      await page.keyboard.press("Escape");
      await dialog.waitFor({ state: "hidden" });
      assert.equal(uploads.length, 0, "Escape must not trigger upload");
      const activeUrlsAfterEscape = await page.evaluate(() => globalThis.__ACTIVE_BLOB_URLS__());
      assert.equal(activeUrlsAfterEscape.includes(previewUrlOnOpen), false, "preview blob URL must be revoked");

      await choosePhoto({ name: "wide.png", mimeType: "image/png", buffer: widePng });
      await dialog.waitFor({ state: "visible" });
      const previewUrlCancel = await dialog.locator("img.crop-image").getAttribute("src");
      await dialog.getByRole("button", { name: "Cancel" }).click();
      await dialog.waitFor({ state: "hidden" });
      assert.equal(uploads.length, 0, "Cancel must not trigger upload");
      const activeUrlsAfterCancel = await page.evaluate(() => globalThis.__ACTIVE_BLOB_URLS__());
      assert.equal(activeUrlsAfterCancel.includes(previewUrlCancel), false, "preview blob URL must be revoked");

      // 3. Re-open, pan right (revealing the RED left half of wide.png) + zoom in, then save cropped square.
      await choosePhoto({ name: "wide.png", mimeType: "image/png", buffer: widePng });
      await dialog.waitFor({ state: "visible" });
      const previewUrlSecond = await dialog.locator("img.crop-image").getAttribute("src");

      // Zoom via slider to 2.0x and verify Reset button works, then re-apply zoom + drag.
      await zoomSlider.fill("2");
      await zoomSlider.dispatchEvent("input");
      assert.equal((await dialog.locator(".crop-zoom-readout").textContent())?.trim(), "2.0×");
      await dialog.getByRole("button", { name: "Reset" }).click();
      assert.equal((await dialog.locator(".crop-zoom-readout").textContent())?.trim(), "1.0×");

      // Drag image to the right (+180px) to frame the bright red left half, then zoom to 2.0x.
      const box = await stage.boundingBox();
      assert.ok(box, "crop stage must have a measurable bounding box");
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
      await page.mouse.move(box.x + box.width / 2 + 180, box.y + box.height / 2, { steps: 6 });
      await page.mouse.up();
      await zoomSlider.fill("2");
      await zoomSlider.dispatchEvent("input");

      await dialog.getByRole("button", { name: "Save photo" }).click();
      await dialog.waitFor({ state: "hidden" });
      assert.equal(uploads.length, 1, "Save photo uploads the cropped image");
      assert.equal(
        (await page.evaluate(() => globalThis.__ACTIVE_BLOB_URLS__())).includes(previewUrlSecond),
        false,
        "preview blob URL must be revoked after save"
      );

      // Verify the uploaded image is a valid cropped square showing the red left region (distinct from uncropped 400x200).
      const firstUpload = uploads[0];
      assert.notEqual(Buffer.compare(firstUpload.bytes, widePng), 0, "cropped upload must differ from raw input");
      const firstStats = await decodeImageStats(page, firstUpload.bytes, firstUpload.contentType);
      assert.equal(firstStats.width, firstStats.height, "cropped output must be square");
      assert.ok(firstStats.width > 0 && firstStats.width <= 512, `unexpected cropped width ${firstStats.width}`);
      assert.ok(
        firstStats.centerRgb[0] > 180 && firstStats.centerRgb[2] < 90,
        `expected red crop center pixel, got rgb(${firstStats.centerRgb.join(", ")})`
      );

      // 4. Avatar renders and exposes "Adjust photo" to re-open the crop editor on the saved avatar.
      await page.locator("header.person-heading img.avatar-img.ready").waitFor();
      const adjustButton = page.getByRole("menuitem", { name: "Adjust photo" });
      await page.getByRole("button", { name: "Person settings", exact: true }).click();
      await adjustButton.waitFor();

      // 4a. Delayed-GET regression: navigating A -> B -> A while Adjust photo GET is in-flight must NOT reopen a stale dialog.
      const sidebarAda = page.locator("nav.sidebar a.person-nav", { hasText: "Ada Lovelace" });
      const sidebarGrace = page.locator("nav.sidebar a.person-nav", { hasText: "Grace Hopper" });
      const adjustGate = Promise.withResolvers();
      const adjustStarted = Promise.withResolvers();
      delayedAdjustGet = adjustGate;
      delayedAdjustStarted = adjustStarted;
      await adjustButton.click();
      await adjustStarted.promise;
      assert.equal((await page.locator("header.person-heading .person-busy").textContent()).trim(), "Loading photo…");
      await sidebarGrace.click();
      await page.getByRole("heading", { name: "Grace Hopper" }).waitFor(); // locator-guard: dynamic — fixture person name
      await sidebarAda.click();
      await page.getByRole("heading", { name: "Ada Lovelace" }).waitFor(); // locator-guard: dynamic — fixture person name
      adjustGate.resolve();
      await page.evaluate(
        () =>
          new Promise((resolve) => globalThis.requestAnimationFrame(() => globalThis.requestAnimationFrame(resolve)))
      );
      assert.equal(await dialog.count(), 0, "stale delayed Adjust photo GET after A->B->A must not open crop dialog");

      // 4b. Cancelling restores focus to the persistent Person settings menu trigger.
      await page.getByRole("button", { name: "Person settings", exact: true }).click();
      await adjustButton.waitFor();
      await adjustButton.click();
      await dialog.waitFor({ state: "visible" });
      assert.ok(fetchedSizes.includes("full"), "Adjust photo fetches full-resolution avatar blob");
      await dialog.getByRole("button", { name: "Cancel" }).click();
      await dialog.waitFor({ state: "hidden" });
      await page.waitForFunction(() => document.activeElement?.getAttribute("aria-label") === "Person settings");

      // 4c. Re-open Adjust photo, zoom with mouse wheel (waiting for readout/slider update) and +, pan with keyboard, then save.
      await page.getByRole("button", { name: "Person settings", exact: true }).click();
      await adjustButton.click();
      await dialog.waitFor({ state: "visible" });
      const recropBox = await stage.boundingBox();
      assert.ok(recropBox, "re-crop stage must have a bounding box");
      await page.mouse.move(recropBox.x + recropBox.width / 2, recropBox.y + recropBox.height / 2);
      await page.mouse.wheel(0, -160);
      await page.waitForFunction(() => {
        const readout = document.querySelector("dialog.photo-crop-dialog .crop-zoom-readout");
        const slider = document.querySelector("dialog.photo-crop-dialog .crop-zoom-slider");
        return (
          readout !== null && readout.textContent?.trim() !== "1.0×" && slider !== null && Number(slider.value) > 1
        );
      });
      await dialog.getByRole("button", { name: "Zoom in" }).click();
      await stage.focus();
      await page.keyboard.press("Shift+ArrowLeft");
      await dialog.getByRole("button", { name: "Save photo" }).click();
      await dialog.waitFor({ state: "hidden" });
      assert.equal(uploads.length, 2, "re-cropping existing avatar uploads a new cropped photo");

      // 5. Animated GIF freezes to its first frame (red) for both preview and exported crop.
      await choosePhoto({ name: "animated.gif", mimeType: "image/gif", buffer: animatedTwoFrameGif });
      await dialog.waitFor({ state: "visible" });
      const gifPreviewUrl = await dialog.locator("img.crop-image").getAttribute("src");
      assert.ok(gifPreviewUrl?.startsWith("blob:"), "frozen GIF preview uses blob URL");
      const previewBlobType = await page.evaluate(
        async (u) => (await fetch(u)).blob().then((b) => b.type),
        gifPreviewUrl
      );
      assert.equal(previewBlobType, "image/png", "animated GIF preview is frozen to static PNG first frame");
      await dialog.getByRole("button", { name: "Save photo" }).click();
      await dialog.waitFor({ state: "hidden" });
      assert.equal(uploads.length, 3);
      const gifStats = await decodeImageStats(page, uploads[2].bytes, uploads[2].contentType);
      assert.ok(
        gifStats.centerRgb[0] > 180 && gifStats.centerRgb[2] < 90,
        `expected frozen first-frame red pixel, got rgb(${gifStats.centerRgb.join(", ")})`
      );

      // 6. Transparent PNG preserves PNG alpha output instead of flattening to JPEG.
      await choosePhoto({ name: "alpha.png", mimeType: "image/png", buffer: transparentPng(120) });
      await dialog.waitFor({ state: "visible" });
      await dialog.getByRole("button", { name: "Save photo" }).click();
      await dialog.waitFor({ state: "hidden" });
      assert.equal(uploads.length, 4);
      assert.equal(uploads[3].contentType, "image/png", "transparent PNG stays image/png");

      // 7. Undecodable HEIC falls back cleanly to direct upload without opening the crop dialog.
      await choosePhoto({ name: "iphone.heic", mimeType: "image/heic", buffer: fakeHeic });
      await page.locator("header.person-heading .person-photo-note").waitFor();
      assert.equal(await dialog.count(), 0, "undecodable HEIC must bypass the crop dialog");
      assert.equal(uploads.length, 5, "HEIC fallback uploads directly");
      assert.equal(Buffer.compare(uploads[4].bytes, fakeHeic), 0, "HEIC fallback sends original bytes unmodified");
    } finally {
      delayedAdjustGet?.resolve();
      delayedAdjustStarted?.resolve();
      if (page && !page.isClosed()) await page.close();
      await context.close();
    }
  }
);
