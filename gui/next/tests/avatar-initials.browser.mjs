import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

async function assertInitialsFit(avatar, expected) {
  // The rendered-size rule updates after ResizeObserver delivers the CSS dimensions.
  const element = await avatar.elementHandle();
  try {
    await avatar
      .page()
      .waitForFunction(({ element, expected }) => element.querySelector(".avatar-initials")?.textContent === expected, {
        element,
        expected,
      });
  } finally {
    await element.dispose();
  }
  assert.equal((await avatar.textContent())?.trim(), expected);
  const metrics = await avatar.evaluate((element) => {
    const initials = element.querySelector(".avatar-initials") ?? element;
    const circle = element.getBoundingClientRect();
    const style = globalThis.getComputedStyle(initials);
    const range = document.createRange();
    range.selectNodeContents(initials);
    const letters = range.getBoundingClientRect();
    // A zero-height inline block exposes the text baseline in document coordinates.
    const baseline = document.createElement("span");
    baseline.style.cssText = "display:inline-block;width:0;height:0;vertical-align:baseline";
    initials.append(baseline);
    const baselineY = baseline.getBoundingClientRect().top;
    baseline.remove();
    const context = document.createElement("canvas").getContext("2d");
    if (!context) throw new Error("Canvas text metrics unavailable");
    // Measure at 10x to avoid integer-pixel rounding in small glyph ink metrics.
    const scale = 10;
    context.font = "1px monospace";
    const fallbackFont = context.font;
    context.font = `${style.fontWeight} ${Number.parseFloat(style.fontSize) * scale}px ${style.fontFamily}`;
    if (context.font === fallbackFont) throw new Error("Canvas font string did not parse");
    const parsedSize = context.font.match(/(?:^|\s)([\d.]+)px(?:\s|\/)/);
    if (!parsedSize || Math.abs(Number(parsedSize[1]) - Number.parseFloat(style.fontSize) * scale) > 0.01) {
      throw new Error(`Canvas font size mismatch: ${context.font}`);
    }
    context.letterSpacing = `${(Number.parseFloat(style.letterSpacing) || 0) * scale}px`;
    const ink = context.measureText(initials.textContent ?? "");
    const centerX = (circle.left + circle.right) / 2;
    const centerY = (circle.top + circle.bottom) / 2;
    const left = letters.left - ink.actualBoundingBoxLeft / scale - centerX;
    const right = letters.left + ink.actualBoundingBoxRight / scale - centerX;
    const top = baselineY - ink.actualBoundingBoxAscent / scale - centerY;
    const bottom = baselineY + ink.actualBoundingBoxDescent / scale - centerY;
    return {
      inkBounds: { left, right, top, bottom },
      cornerRadius: Math.max(...[left, right].flatMap((x) => [top, bottom].map((y) => Math.hypot(x, y)))),
      canvasFont: context.font,
      width: (ink.actualBoundingBoxLeft + ink.actualBoundingBoxRight) / scale,
      height: (ink.actualBoundingBoxAscent + ink.actualBoundingBoxDescent) / scale,
      diameter: circle.width,
      fontSize: Number.parseFloat(style.fontSize),
      glyphs: Number(initials.dataset.glyphs),
      centerOffset: Math.abs((letters.left + letters.right - circle.left - circle.right) / 2),
    };
  });
  assert.equal(metrics.glyphs, Array.from(expected).length);
  const minimumFontSize = metrics.glyphs === 1 ? 10 : 9;
  assert.ok(metrics.fontSize >= minimumFontSize, JSON.stringify(metrics));
  const cornerRadius = metrics.cornerRadius;
  const minimumClearance = metrics.fontSize === minimumFontSize ? 1.5 : 2;
  assert.ok(cornerRadius <= metrics.diameter / 2 - minimumClearance, JSON.stringify(metrics));
  // The readable floor in 22px circles needs more room than the proportional curve.
  if (metrics.fontSize > minimumFontSize) {
    assert.ok(cornerRadius <= 0.36 * metrics.diameter, JSON.stringify(metrics));
  }
  assert.ok(metrics.centerOffset < 1, JSON.stringify(metrics));
  return { ...metrics, clearance: metrics.diameter / 2 - cornerRadius };
}

async function assertNoSmallAvatars(page) {
  const diameters = await page
    .locator(".avatar:visible")
    .evaluateAll((avatars) => avatars.map((avatar) => avatar.getBoundingClientRect().width));
  assert.ok(diameters.length > 0);
  assert.ok(
    diameters.every((diameter) => diameter >= 22),
    JSON.stringify(diameters)
  );
}

test("Avatar initials keep readable geometric clearance in Jobs, person headings, library and failed photos", async (t) => {
  const url = await startPreview(t);
  const browser = await launchBrowser(t);
  const names = ["Morgan Williams", "Wendy Wong", "I", "李", "李 王", "Morgan White", "김 민", "ハ ル"];
  const expected = ["MW", "WW", "I", "李", "李", "MW", "김", "ハ"];
  const people = names.map((name, index) => ({
    id: String(index + 1).repeat(32),
    name,
    ...(index === 5 ? { avatar: { path: "broken.png", mtime: 1, media_type: "image/png", etag: "broken" } } : {}),
    files: [
      {
        id: String(index + 1).repeat(64),
        name: `sample-${index}.bam`,
        location: `/genomes/sample-${index}.bam`,
        kind: "BAM",
        size_bytes: 1_000_000_000,
        status: "ready",
        readiness: { index: "present", coordinate_sorted: true },
      },
    ],
  }));
  const jobs = people.map((person, index) => ({
    id: `job-${index}`,
    op: "qc/coverage",
    status: "running",
    created: "2026-12-10T09:00:00Z",
    inputs: { paths: [person.files[0].location] },
  }));

  for (const colorScheme of ["light", "dark"]) {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, colorScheme });
    t.after(() => page.close());
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
      globalThis.__avatarDecodeErrors = 0;
      document.addEventListener(
        "error",
        (event) => {
          if (event.target instanceof globalThis.HTMLImageElement && event.target.classList.contains("avatar-img")) {
            globalThis.__avatarDecodeErrors += 1;
          }
        },
        true
      );
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({ json: { remote: false, network: { consent: "deferred" }, values: {} } })
    );
    await page.route("**/v1/library?include_unlisted=1", (route) =>
      route.fulfill({ json: { version: "a".repeat(64), people, unassigned: [people[0].files[0]], unlisted: [] } })
    );
    await page.route("**/v1/library/people/*/photo*", (route) =>
      route.fulfill({ contentType: "image/png", body: "invalid image" })
    );
    await page.route("**/api/next/jobs?*", (route) => route.fulfill({ json: { jobs } }));
    await page.route("**/api/next/jobs/*/events", (route) => route.fulfill({ status: 503 }));
    await page.route(/\/api\/next\/jobs\/(?!events(?:\?|$))[^/]+$/, (route) => route.fulfill({ json: jobs[0] }));

    await page.goto(`${url}/next/jobs`);
    const jobAvatars = page.locator('section[aria-label="Running"] .job-avatar');
    await jobAvatars.nth(5).waitFor();
    await page.waitForFunction(() => globalThis.__avatarDecodeErrors > 0 && !document.querySelector(".job-avatar img"));
    for (const [index, text] of expected.entries()) await assertInitialsFit(jobAvatars.nth(index), Array.from(text)[0]);
    await assertNoSmallAvatars(page);

    await page.goto(`${url}/next/people/morgan-williams-${slugFor(people[0].id)}`);
    const headingAvatar = page.locator(".person-heading .person-avatar");
    await headingAvatar.waitFor();
    await assertInitialsFit(headingAvatar, "MW");
    await assertNoSmallAvatars(page);
    // The person heading also has a smaller circle in narrow layouts.
    await page.setViewportSize({ width: 500, height: 900 });
    await assertInitialsFit(headingAvatar, "MW");
    await page.setViewportSize({ width: 1440, height: 1000 });

    await page.goto(`${url}/next/library`);
    const tableAvatars = page.locator("main .person-identity .avatar:visible");
    await tableAvatars.nth(5).waitFor();
    await assertNoSmallAvatars(page);
    const unassignedAvatar = page.locator(".unassigned-header .avatar");
    await unassignedAvatar.waitFor();
    for (const [index, text] of [...expected, "?"].entries()) {
      const avatar =
        text === "?"
          ? unassignedAvatar
          : page
              .locator(".person-summary-row")
              .filter({ has: page.getByRole("link", { name: names[index], exact: true }) })
              .locator(".avatar");
      await assertInitialsFit(avatar, text);
      // Exercise the shared typography at every rendered diameter used in the app.
      // #2907 ann-1aefc2df: under 26 px shows one initial; hosted fonts overflow WW at 24 px.
      for (const diameter of [22, 23, 24, 28, 32, 34, 56, 64]) {
        await avatar.evaluate((element, size) => {
          element.style.inlineSize = `${size}px`;
          element.style.blockSize = `${size}px`;
        }, diameter);
        await t.test(
          `${colorScheme}: ${text} at ${diameter}px${diameter < 26 ? " uses one initial" : ""}`,
          async (caseTest) => {
            const metrics = await assertInitialsFit(avatar, diameter < 26 ? Array.from(text)[0] : text);
            caseTest.diagnostic(JSON.stringify(metrics));
          }
        );
      }
    }
  }
});
