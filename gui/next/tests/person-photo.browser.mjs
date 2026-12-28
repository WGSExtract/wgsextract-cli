import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { deflateSync } from "node:zlib";
import test from "node:test";
import { launchBrowser as openBrowser, slugFor } from "./browser.mjs";
import { openPhotoChooser } from "./person-menu.mjs";
import { startPreview } from "./preview.mjs";

const screenshotDir = fileURLToPath(new URL("../../../out/ann700/", import.meta.url));
const adaId = "a".repeat(32);
const graceId = "b".repeat(32);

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

function solidPng(size, [r, g, b]) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0);
  ihdr.writeUInt32BE(size, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 2; // RGB
  const rows = [];
  for (let y = 0; y < size; y += 1) {
    const row = Buffer.alloc(1 + size * 3);
    row[0] = 0;
    for (let x = 0; x < size; x += 1) {
      const dx = x - size / 2;
      const dy = y - size / 2;
      const highlight = dx * dx + dy * dy < (size * 0.28) ** 2;
      row[1 + x * 3] = highlight ? Math.min(255, r + 50) : r;
      row[2 + x * 3] = highlight ? Math.min(255, g + 50) : g;
      row[3 + x * 3] = highlight ? Math.min(255, b + 50) : b;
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

async function runConcurrent(promises) {
  const results = await Promise.allSettled(promises);
  const errors = results.filter((result) => result.status === "rejected").map((result) => result.reason);
  if (errors.length === 1) throw errors[0];
  if (errors.length > 1) throw new globalThis.AggregateError(errors, "Concurrent browser test flows failed");
  return results.map((result) => result.value);
}

async function withPhotoPage(
  browser,
  { initialAvatar, initialPhotoBytes, failInitialGet = false, failDeleteOnce = false, savedNotSelected = false },
  fn
) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  let page;
  let pendingUploadGate = null;
  let pendingDeleteGate = null;
  let uploadStarted = null;
  let deleteStarted = null;
  const teardownErrors = [];
  let primaryError;
  let hasPrimaryError = false;
  let result;
  try {
    let currentAvatar = initialAvatar ? { ...initialAvatar } : null;
    let currentPhotoBytes = initialPhotoBytes;
    let uploadCalls = 0;
    let deleteCalls = 0;
    let shouldFailDeleteOnce = failDeleteOnce;
    const failedInitialSizes = new Set();
    const requestedSizes = [];

    page = await context.newPage();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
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
              files: [
                {
                  id: "c".repeat(64),
                  name: "ada.cram",
                  kind: "CRAM",
                  size_bytes: 2_000_000_000,
                  status: "ready",
                  build: "GRCh38",
                  depth: 32.4,
                },
              ],
            },
            {
              id: graceId,
              name: "Grace Hopper",
              folder: "My Genomes/Grace",
              files: [
                {
                  id: "d".repeat(64),
                  name: "grace.vcf.gz",
                  kind: "VCF",
                  size_bytes: 500_000_000,
                  status: "ready",
                },
              ],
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
        if (!currentAvatar) {
          await route.fulfill({ status: 404, json: { error: { code: "not_found", message: "No photo" } } });
          return;
        }
        const sizeParam = new URL(route.request().url()).searchParams.get("size") ?? "full";
        requestedSizes.push(sizeParam);
        if (failInitialGet && !failedInitialSizes.has(sizeParam)) {
          failedInitialSizes.add(sizeParam);
          await route.fulfill({ status: 503, json: { error: { code: "busy", message: "Temporary failure" } } });
          return;
        }
        await route.fulfill({
          status: 200,
          headers: {
            "content-type": currentAvatar.media_type,
            "x-content-type-options": "nosniff",
            etag: `"${currentAvatar.etag}"`,
          },
          body: currentPhotoBytes,
        });
        return;
      }
      if (method === "POST") {
        uploadCalls += 1;
        if (pendingUploadGate) {
          const gate = pendingUploadGate;
          pendingUploadGate = null;
          uploadStarted?.resolve();
          await gate.promise;
          await route
            .fulfill({
              status: 500,
              json: { error: { code: "io_error", message: "Upload failed after navigation" } },
            })
            .catch(() => undefined);
          return;
        }
        const body = route.request().postDataBuffer();
        assert.ok(body && body.length > 0, "upload sends image bytes");
        const isHeic = body.subarray(4, 8).toString("ascii") === "ftyp";
        currentPhotoBytes = body;
        currentAvatar = {
          path: isHeic ? "person_photo.heic" : "person_photo.png",
          mtime: 1_760_000_001_000 + uploadCalls,
          media_type: isHeic ? "image/heic" : "image/png",
          etag: `uploaded-${uploadCalls}`,
          removable: true,
        };
        if (savedNotSelected) {
          await route.fulfill({
            status: 409,
            json: { error: { code: "photo_saved_not_selected", message: "Saved but not selected" } },
          });
          return;
        }
        await route.fulfill({ status: 200, json: { avatar: currentAvatar } });
        return;
      }
      if (method === "DELETE") {
        deleteCalls += 1;
        if (pendingDeleteGate) {
          const gate = pendingDeleteGate;
          pendingDeleteGate = null;
          deleteStarted?.resolve();
          await gate.promise;
          await route
            .fulfill({
              status: 500,
              json: { error: { code: "io_error", message: "Delete failed after navigation" } },
            })
            .catch(() => undefined);
          return;
        }
        if (shouldFailDeleteOnce) {
          shouldFailDeleteOnce = false;
          await route.fulfill({
            status: 500,
            json: { error: { code: "io_error", message: "Could not remove person photo" } },
          });
          return;
        }
        currentAvatar = null;
        await route.fulfill({ status: 200, json: { removed: true, avatar: null } });
        return;
      }
      await route.fulfill({ status: 405 });
    });

    result = await fn({
      page,
      requestedSizes,
      getUploadCalls: () => uploadCalls,
      getDeleteCalls: () => deleteCalls,
      armUploadGate: (gate, started) => {
        pendingUploadGate = gate;
        uploadStarted = started;
      },
      armDeleteGate: (gate, started) => {
        pendingDeleteGate = gate;
        deleteStarted = started;
      },
    });
  } catch (error) {
    primaryError = error;
    hasPrimaryError = true;
  } finally {
    pendingUploadGate?.resolve();
    pendingDeleteGate?.resolve();
    uploadStarted?.resolve();
    deleteStarted?.resolve();
    if (page && !page.isClosed()) {
      try {
        await page.close();
      } catch (error) {
        teardownErrors.push(error);
      }
    }
    try {
      await context.close();
    } catch (error) {
      teardownErrors.push(error);
    }
  }
  if (hasPrimaryError) {
    if (teardownErrors.length > 0) {
      throw new globalThis.AggregateError(
        [primaryError, ...teardownErrors],
        "Person photo page failed during teardown"
      );
    }
    throw primaryError;
  }
  if (teardownErrors.length === 1) throw teardownErrors[0];
  if (teardownErrors.length > 1) {
    throw new globalThis.AggregateError(teardownErrors, "Person photo page teardown failed");
  }
  return result;
}

test(
  "#2191: person photos render in sidebar and person page with upload, remove, and HEIC fallback",
  { timeout: 60_000 },
  async (t) => {
    const initialPng = solidPng(48, [34, 118, 165]);
    const largeUploadedPng = solidPng(320, [48, 152, 108]);
    const fakeHeic = Buffer.from([
      0x00, 0x00, 0x00, 0x18, 0x66, 0x74, 0x79, 0x70, 0x68, 0x65, 0x69, 0x63, 0x00, 0x00, 0x00, 0x00, 0x6d, 0x69, 0x66,
      0x31, 0x68, 0x65, 0x69, 0x63,
    ]);
    const [url, browser] = await runConcurrent([startPreview(t), openBrowser(t)]);

    const initialFolderAvatar = {
      path: "Ada.png",
      mtime: 1_760_000_000_000,
      media_type: "image/png",
      etag: "initial-etag",
      removable: false,
    };
    const removableAvatar = {
      path: "person_photo.png",
      mtime: 1_760_000_001_001,
      media_type: "image/png",
      etag: "uploaded-1",
      removable: true,
    };
    const adaUrl = `${url}/next/people/ada-lovelace-${slugFor(adaId)}`;

    await runConcurrent([
      // 1. Main photo lifecycle: initial 503 recovery, upload + thumbnail sizing, Library views, screenshot, failed + succeeded DELETE.
      withPhotoPage(
        browser,
        {
          initialAvatar: initialFolderAvatar,
          initialPhotoBytes: initialPng,
          failInitialGet: true,
          failDeleteOnce: true,
        },
        async ({ page, requestedSizes, getUploadCalls, getDeleteCalls }) => {
          await page.goto(adaUrl, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { name: "Ada Lovelace" }).waitFor(); // locator-guard: dynamic — fixture person name

          // First GET fails transiently (503) -> shows initials without locking out recovery.
          const sidebarAda = page.locator("nav.sidebar a.person-nav", { hasText: "Ada Lovelace" });
          const sidebarGrace = page.locator("nav.sidebar a.person-nav", { hasText: "Grace Hopper" });
          const headerImg = page.locator("header.person-heading img.avatar-img.ready");
          const sidebarImg = sidebarAda.locator("img.avatar-img.ready");
          assert.equal((await page.locator("header.person-heading .avatar").textContent())?.trim(), "AL");
          assert.equal(await page.locator("header.person-heading .person-photo-note").count(), 0);

          // Navigating away and back re-renders the same avatar version on the same Avatar instance -> recovers and loads image.
          await sidebarGrace.click();
          await page.getByRole("heading", { name: "Grace Hopper" }).waitFor(); // locator-guard: dynamic — fixture person name
          await sidebarAda.click();
          await page.getByRole("heading", { name: "Ada Lovelace" }).waitFor(); // locator-guard: dynamic — fixture person name
          await headerImg.waitFor();
          assert.equal(await headerImg.evaluate((img) => img.naturalWidth > 0), true);

          // #2907 ann-1aefc2df: avatars under 24 px show one initial, including sidebar photo fallbacks.
          assert.equal((await sidebarGrace.locator(".avatar").textContent())?.trim(), "G");
          assert.equal(await sidebarGrace.locator("img").count(), 0);

          // Non-uploaded folder photo shows Choose photo… but NOT Remove photo.
          const settings = page.getByRole("button", { name: "Person settings", exact: true });
          await settings.waitFor();
          assert.equal(await settings.getAttribute("aria-haspopup"), "menu");
          assert.equal(await settings.getAttribute("aria-expanded"), "false");
          assert.equal(await page.getByRole("menu").count(), 0);
          await settings.focus();
          await page.keyboard.press("Enter");
          const editItem = page.getByRole("menuitem", { name: "Edit name and details…", exact: true });
          const chooseItem = page.getByRole("menuitem", { name: "Choose photo…", exact: true });
          await chooseItem.waitFor();
          await page.waitForFunction(
            () => document.querySelector(".action-menu > summary")?.getAttribute("aria-expanded") === "true"
          );
          assert.equal(await settings.getAttribute("aria-expanded"), "true");
          assert.equal(await editItem.evaluate((el) => el === document.activeElement), true);

          // ArrowDown on an already-open trigger must keep the menu open, even with no enabled items.
          await page.getByRole("menuitem").evaluateAll((items) => items.forEach((item) => (item.disabled = true)));
          await settings.focus();
          await page.keyboard.press("ArrowDown");
          assert.equal(await settings.evaluate((el) => el.closest("details").open), true);
          await page.getByRole("menuitem").evaluateAll((items) => items.forEach((item) => (item.disabled = false)));
          await page.keyboard.press("ArrowDown");
          assert.equal(await editItem.evaluate((el) => el === document.activeElement), true);
          await page.keyboard.press("ArrowDown");
          assert.equal(await chooseItem.evaluate((el) => el === document.activeElement), true);
          await page.keyboard.press("ArrowDown");
          assert.equal(
            await page.getByRole("menuitem", { name: "Adjust photo" }).evaluate((el) => el === document.activeElement),
            true
          );
          await page.keyboard.press("Home");
          assert.equal(await editItem.evaluate((el) => el === document.activeElement), true);
          assert.equal(await page.getByRole("menuitem", { name: "Adjust photo" }).count(), 1);
          assert.equal(await page.getByRole("menuitem", { name: "Remove photo" }).count(), 0);
          await page.keyboard.press("Escape");
          await page.getByRole("menu").waitFor({ state: "hidden" });
          // Native details visibility changes before its toggle event updates Svelte state and focus.
          await page.waitForFunction(
            () => document.querySelector(".action-menu > summary")?.getAttribute("aria-expanded") === "false"
          );
          assert.equal(await settings.evaluate((el) => el.closest("details").open), false);
          assert.equal(await settings.evaluate((el) => el === document.activeElement), true);
          assert.equal(await settings.getAttribute("aria-expanded"), "false");
          await page.keyboard.press("Space");
          await chooseItem.waitFor();
          await page.waitForFunction(
            () => document.querySelector(".action-menu > summary")?.getAttribute("aria-expanded") === "true"
          );
          assert.equal(await settings.evaluate((el) => el.closest("details").open), true);
          assert.equal(await editItem.evaluate((el) => el === document.activeElement), true);
          await page.mouse.click(1200, 750);
          await page.getByRole("menu").waitFor({ state: "hidden" });
          await page.waitForFunction(
            () => document.querySelector(".action-menu > summary")?.getAttribute("aria-expanded") === "false"
          );
          assert.equal(await settings.evaluate((el) => el.closest("details").open), false);
          assert.equal(await settings.getAttribute("aria-expanded"), "false");
          await settings.focus();
          await page.keyboard.press("ArrowDown");
          await chooseItem.waitFor();
          await page.waitForFunction(
            () => document.querySelector(".action-menu > summary")?.getAttribute("aria-expanded") === "true"
          );
          assert.equal(await settings.evaluate((el) => el.closest("details").open), true);
          assert.equal(await editItem.evaluate((el) => el === document.activeElement), true);
          await page.keyboard.press("Tab");
          await page.getByRole("menu").waitFor({ state: "hidden" });
          assert.equal(await page.evaluate(() => document.activeElement?.closest('[role="menu"]') === null), true);
          const chooser = await openPhotoChooser(page);
          assert.equal(await page.getByRole("menuitem", { name: "Remove photo" }).count(), 0);

          // Upload a large 320x320 photo -> opens crop dialog, Save photo sends POST, updates avatar, reveals Remove photo,
          // and requests 64 px (sidebar) and 256 px (header) thumbnails bounded by canvas fallback.
          await chooser.setFiles({
            name: "portrait.png",
            mimeType: "image/png",
            buffer: largeUploadedPng,
          });
          await page.getByRole("button", { name: "Save photo" }).click();
          await settings.click();
          await page.getByRole("menuitem", { name: "Remove photo" }).waitFor();
          await page.keyboard.press("Escape");
          assert.equal(getUploadCalls(), 1);
          await headerImg.waitFor();
          await sidebarImg.waitFor();
          assert.ok(requestedSizes.includes("64"), "sidebar avatar requests size=64");
          assert.ok(requestedSizes.includes("256"), "header avatar requests size=256");
          assert.equal(await sidebarImg.evaluate((img) => img.naturalWidth <= 64 && img.naturalHeight <= 64), true);
          assert.equal(await headerImg.evaluate((img) => img.naturalWidth <= 256 && img.naturalHeight <= 256), true);

          // Library summary rows and All files headers render Avatar photos for Ada and initials for Grace.
          await page.locator('nav.sidebar a.nav[href="/next/"]').click();
          const adaSummaryRow = page.locator("tr.person-summary-row", { hasText: "Ada Lovelace" });
          const graceSummaryRow = page.locator("tr.person-summary-row", { hasText: "Grace Hopper" });
          await adaSummaryRow.locator("img.avatar-img.ready").waitFor();
          assert.equal(
            await adaSummaryRow.locator("img.avatar-img.ready").evaluate((img) => img.naturalWidth > 0),
            true
          );
          assert.equal((await graceSummaryRow.locator(".avatar").textContent())?.trim(), "GH");
          assert.equal(await graceSummaryRow.locator("img").count(), 0);
          await page.getByText("All files", { exact: true }).click();
          await page.locator("tr.person-row", { hasText: "Ada Lovelace" }).locator("img.avatar-img.ready").waitFor();
          assert.equal(
            (await page.locator("tr.person-row", { hasText: "Grace Hopper" }).locator(".avatar").textContent())?.trim(),
            "GH"
          );
          await sidebarAda.click();
          await page.getByRole("heading", { name: "Ada Lovelace" }).waitFor(); // locator-guard: dynamic — fixture person name
          await headerImg.waitFor();

          if (browser.browserType().name() === "chromium") {
            await mkdir(screenshotDir, { recursive: true });
            for (const theme of ["light", "dark"]) {
              await page.emulateMedia({ colorScheme: theme });
              await page.screenshot({
                path: `${screenshotDir}photo-${theme}-closed.png`,
                fullPage: false,
                animations: "disabled",
              });
              await settings.click();
              await page.getByRole("menu").waitFor();
              await page.screenshot({ path: `${screenshotDir}photo-${theme}-open.png`, fullPage: false });
              await page.keyboard.press("Escape");
            }
            await page.setViewportSize({ width: 390, height: 844 });
            await settings.click();
            const menuBox = await page.getByRole("menu").boundingBox();
            assert.ok(menuBox && menuBox.x >= 0 && menuBox.x + menuBox.width <= 390);
            await page.screenshot({ path: `${screenshotDir}photo-narrow-open.png`, fullPage: false });
            await page.keyboard.press("Escape");
            await page.setViewportSize({ width: 1280, height: 800 });
          }

          // Failed DELETE surfaces the removal-error alert and keeps the photo visible.
          await settings.click();
          await page.getByRole("menuitem", { name: "Remove photo" }).click();
          await page.locator("header.person-heading .person-photo-error[role=alert]").waitFor();
          assert.equal(getDeleteCalls(), 1);
          assert.equal(await headerImg.count(), 1);

          // Retry remove photo -> succeeds, restores fallback initials, hides Remove photo.
          await settings.click();
          await page.getByRole("menuitem", { name: "Remove photo" }).click();
          await page.waitForFunction(() => !document.querySelector("header.person-heading img"));
          assert.equal(getDeleteCalls(), 2);
          await settings.click();
          assert.equal(await page.getByRole("menuitem", { name: "Remove photo" }).count(), 0);
          assert.equal((await page.locator("header.person-heading .avatar").textContent())?.trim(), "AL");
          // #2907 ann-1aefc2df: the 22 px sidebar avatar shows one initial; the heading keeps its pair.
          assert.equal((await sidebarAda.locator(".avatar").textContent())?.trim(), "A");
          assert.equal(await page.getByRole("menuitem", { name: "Adjust photo" }).count(), 0);
          await page.keyboard.press("Escape");

          // HEIC upload that cannot be decoded falls back to initials and shows a clear note.
          const heicChooser = await openPhotoChooser(page);
          await heicChooser.setFiles({
            name: "iphone.heic",
            mimeType: "image/heic",
            buffer: fakeHeic,
          });
          await page.locator("header.person-heading .person-photo-note").waitFor();
          assert.match(
            (await page.locator("header.person-heading .person-photo-note").textContent()) ?? "",
            /HEIC\/HEIF/
          );
          assert.equal((await page.locator("header.person-heading .avatar").textContent())?.trim(), "AL");
        }
      ),

      // 2. Navigating to another person while an upload or removal is pending must not disable the new person or leak Ada's error.
      withPhotoPage(
        browser,
        { initialAvatar: removableAvatar, initialPhotoBytes: largeUploadedPng },
        async ({ page, getDeleteCalls, armUploadGate, armDeleteGate }) => {
          await page.goto(adaUrl, { waitUntil: "domcontentloaded" });
          await page.getByRole("heading", { name: "Ada Lovelace" }).waitFor(); // locator-guard: dynamic — fixture person name
          const sidebarAda = page.locator("nav.sidebar a.person-nav", { hasText: "Ada Lovelace" });
          const sidebarGrace = page.locator("nav.sidebar a.person-nav", { hasText: "Grace Hopper" });

          const photoStatus = page.locator("header.person-heading .person-busy");
          const settings = page.getByRole("button", { name: "Person settings", exact: true });
          async function assertPhotoBusy(label) {
            assert.equal(await photoStatus.getAttribute("role"), "status");
            assert.equal(await photoStatus.getAttribute("title"), null);
            const wrapper = await page.locator("header.person-heading .person-photo").boundingBox();
            const avatar = await page.locator("header.person-heading .person-avatar").boundingBox();
            assert.ok(Math.abs(wrapper.height - avatar.height) < 1, "Photo wrapper must fit the avatar");
            assert.equal((await photoStatus.textContent()).trim(), label);
            assert.equal(await page.locator("header.person-heading .person-photo-busy").isVisible(), true);
            assert.equal(await photoStatus.locator("svg").count(), 0, "Photo work must not show a sex-row hourglass");
            await mkdir(new URL("../../../out/2907h/", import.meta.url), { recursive: true });
            await page.screenshot({
              path: fileURLToPath(
                new URL(
                  `../../../out/2907h/photo-${label.startsWith("Saving") ? "saving" : "removing"}-busy.png`,
                  import.meta.url
                )
              ),
              animations: "disabled",
            });
            await settings.click();
            assert.equal(await page.getByRole("menuitem", { name: label, exact: true }).isDisabled(), true);
            assert.equal(
              await page.getByRole("menuitem", { name: "Edit name and details…", exact: true }).isEnabled(),
              true
            );
            await page.keyboard.press("Escape");
          }
          async function assertPhotoAvailable() {
            assert.equal(await settings.getAttribute("aria-disabled"), "false");
            assert.equal((await photoStatus.textContent()).trim(), "");
            assert.equal(await page.locator("header.person-heading .person-photo-busy").count(), 0);
            await settings.click();
            assert.equal(await page.getByRole("menuitem", { name: "Choose photo…", exact: true }).isEnabled(), true);
            await page.keyboard.press("Escape");
          }
          const uploadGate = Promise.withResolvers();
          const uploadStarted = Promise.withResolvers();
          armUploadGate(uploadGate, uploadStarted);
          try {
            // Undecodable HEIC uploads directly without opening the modal crop dialog, allowing navigation mid-upload.
            const heicChooser = await openPhotoChooser(page);
            await heicChooser.setFiles({
              name: "slow-fail.heic",
              mimeType: "image/heic",
              buffer: fakeHeic,
            });
            await uploadStarted.promise;
            await assertPhotoBusy("Saving photo…");
            await sidebarGrace.click();
            await page.getByRole("heading", { name: "Grace Hopper" }).waitFor(); // locator-guard: dynamic — fixture person name
            await assertPhotoAvailable();
            const uploadFailureDone = page.waitForResponse(
              (res) => res.url().includes(`/v1/library/people/${adaId}/photo`) && res.request().method() === "POST"
            );
            void uploadFailureDone.catch(() => undefined);
            uploadGate.resolve();
            await (await uploadFailureDone).finished();
            await page.evaluate(
              () =>
                new Promise((resolve) =>
                  globalThis.requestAnimationFrame(() => globalThis.requestAnimationFrame(resolve))
                )
            );
            assert.equal(await page.locator("header.person-heading .person-photo-error[role=alert]").count(), 0);
          } finally {
            uploadGate.resolve();
          }

          await sidebarAda.click();
          await page.getByRole("heading", { name: "Ada Lovelace" }).waitFor(); // locator-guard: dynamic — fixture person name
          const deleteGate = Promise.withResolvers();
          const deleteStarted = Promise.withResolvers();
          armDeleteGate(deleteGate, deleteStarted);
          try {
            await settings.click();
            await page.getByRole("menuitem", { name: "Remove photo" }).click();
            await deleteStarted.promise;
            await assertPhotoBusy("Removing photo…");
            await sidebarGrace.click();
            await page.getByRole("heading", { name: "Grace Hopper" }).waitFor(); // locator-guard: dynamic — fixture person name
            await assertPhotoAvailable();
            const deleteFailureDone = page.waitForResponse(
              (res) => res.url().includes(`/v1/library/people/${adaId}/photo`) && res.request().method() === "DELETE"
            );
            void deleteFailureDone.catch(() => undefined);
            deleteGate.resolve();
            await (await deleteFailureDone).finished();
            await page.evaluate(
              () =>
                new Promise((resolve) =>
                  globalThis.requestAnimationFrame(() => globalThis.requestAnimationFrame(resolve))
                )
            );
            assert.equal(getDeleteCalls(), 1);
            assert.equal(await page.locator("header.person-heading .person-photo-error[role=alert]").count(), 0);
          } finally {
            deleteGate.resolve();
          }

          // Return to Ada and retry remove photo -> must not be stuck in "Removing photo…", succeeds and restores initials.
          await sidebarAda.click();
          await page.getByRole("heading", { name: "Ada Lovelace" }).waitFor(); // locator-guard: dynamic — fixture person name
          await settings.click();
          await page.getByRole("menuitem", { name: "Remove photo" }).click();
          await page.waitForFunction(() => !document.querySelector("header.person-heading img"));
          assert.equal(getDeleteCalls(), 2);
          await settings.click();
          assert.equal(await page.getByRole("menuitem", { name: "Remove photo" }).count(), 0);
          assert.equal((await page.locator("header.person-heading .avatar").textContent())?.trim(), "AL");
          // #2907 ann-1aefc2df: the 22 px sidebar avatar shows one initial; the heading keeps its pair.
          assert.equal((await sidebarAda.locator(".avatar").textContent())?.trim(), "A");
          assert.equal(await page.getByRole("menuitem", { name: "Adjust photo" }).count(), 0);
          await page.keyboard.press("Escape");
        }
      ),
    ]);
  }
);

test("#2995: saved but unselected uploads explain the result and refresh the Library", async (t) => {
  const [url, browser] = await runConcurrent([startPreview(t), openBrowser(t)]);
  for (const crop of [false, true]) {
    await withPhotoPage(browser, { savedNotSelected: true }, async ({ page, getUploadCalls }) => {
      await page.goto(`${url}/next/people/ada-lovelace-${slugFor(adaId)}`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { name: "Ada Lovelace" }).waitFor(); // locator-guard: dynamic — fixture person name
      const chooser = await openPhotoChooser(page);
      const refreshGate = Promise.withResolvers();
      t.after(() => refreshGate.resolve());
      await page.route("**/v1/library?include_unlisted=1", async (route) => {
        await refreshGate.promise;
        await route.fallback();
      });
      const refreshed = page.waitForRequest("**/v1/library?include_unlisted=1");
      await chooser.setFiles(
        crop
          ? {
              name: "portrait.png",
              mimeType: "image/png",
              buffer: solidPng(48, [34, 118, 165]),
            }
          : {
              name: "portrait.heic",
              mimeType: "image/heic",
              buffer: Buffer.from("0000ftypheic0000"),
            }
      );
      if (crop) await page.getByRole("button", { name: "Save photo", exact: true }).click();
      await page
        .getByText("The photo was saved, but could not be selected.", {
          exact: false,
        })
        .waitFor();
      await refreshed;
      refreshGate.resolve();
      // The new removable avatar comes only from the refreshed Library response.
      // Waiting for the request alone can pass before that response clears the warning.
      await page.getByRole("button", { name: "Person settings", exact: true }).click();
      await page.getByRole("menuitem", { name: "Remove photo", exact: true }).waitFor();
      await page.keyboard.press("Escape");
      assert.equal(
        await page.getByText("The photo was saved, but could not be selected.", { exact: false }).isVisible(),
        true
      );
      assert.equal(getUploadCalls(), 1);
      assert.equal(await page.getByRole("dialog").count(), 0);
      assert.equal(await page.getByText("Could not save that photo. Try another image.").count(), 0);
    });
  }
});
