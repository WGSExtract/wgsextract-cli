import assert from "node:assert/strict";
import test from "node:test";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { launchBrowser as openBrowser, settledBoundingBoxes, slugFor } from "./browser.mjs";
import { choosePersonAction } from "./person-menu.mjs";
import { startPreview } from "./preview.mjs";

const byronId = "1".repeat(32);
const toniId = "2".repeat(32);
const declaredId = "3".repeat(32);
const inconclusiveId = "4".repeat(32);
const raceAId = "5".repeat(32);
const raceBId = "6".repeat(32);

async function withSexDetectApp(
  browser,
  { remote = false, initialPeople, initialJobs = [], failJobsList = false },
  fn
) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  let page;
  const detectRequests = [];
  const jobList = globalThis.structuredClone(initialJobs);
  const jobDetailsById = new Map();
  let libraryVersion = 1;
  let currentPeople = globalThis.structuredClone(initialPeople);
  let releasePendingDetect = null;
  let pendingDetectMode = false;
  let customPostHandler = null;
  let customDetailHandler = null;

  try {
    page = await context.newPage();
    await page.addInitScript(() => {
      globalThis.__GFC_API_TOKEN__ = "test-shell";
    });
    await page.route("**/api/next/settings", (route) =>
      route.fulfill({
        json: {
          remote,
          network: { consent: "accepted", mode: "full", detectedCost: "unconstrained", allowUpdateChecks: false },
          values: {},
        },
      })
    );
    await page.route("**/v1/disks", (route) => route.fulfill({ json: { disks: [] } }));
    await page.route("**/v1/ops", (route) =>
      route.fulfill({
        json: {
          ops: [
            { op: "library/facts/detect-sex", kind: "job", summary: "Detect sample sex" },
            { op: "library/facts/set", kind: "job", summary: "Set sample facts" },
          ],
        },
      })
    );
    await page.route("**/api/next/library*", (route) =>
      route.fulfill({
        json: {
          version: String(libraryVersion).padStart(64, "a"),
          people: currentPeople,
          unassigned: [],
          unlisted: [],
        },
      })
    );
    await page.route("**/v1/library*", (route) =>
      route.fulfill({
        json: {
          version: String(libraryVersion).padStart(64, "a"),
          people: currentPeople,
          unassigned: [],
          unlisted: [],
        },
      })
    );
    await page.route(/\/v1\/jobs\/[^/?]+\/events$/, (route) =>
      route.fulfill({ status: 200, contentType: "text/event-stream", body: "" })
    );
    // Real Go daemon /api/next/jobs?detail=1 returns JobDetail WITHOUT `result`!
    await page.route("**/api/next/jobs?detail=1*", (route) => {
      if (failJobsList) {
        return route.fulfill({ status: 503, json: { error: { code: "unavailable", message: "Jobs unavailable." } } });
      }
      return route.fulfill({ json: { jobs: jobList } });
    });
    await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route(/\/v1\/jobs\/(?!events$)[^/?]+$/, async (route) => {
      const id = decodeURIComponent(new URL(route.request().url()).pathname.split("/").at(-1) ?? "");
      if (customDetailHandler) {
        const handled = await customDetailHandler(route, id, jobDetailsById);
        if (handled) return;
      }
      const detail = jobDetailsById.get(id);
      if (detail) return route.fulfill({ json: detail });
      const found = jobList.find((j) => j.id === id);
      if (found) return route.fulfill({ json: found });
      return route.fulfill({ status: 404, json: { error: { code: "unknown_job", message: "Unknown job." } } });
    });
    await page.route("**/v1/ops/library/facts/detect-sex*", async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      const body = route.request().postDataJSON();
      const jobId = route.request().headers()["x-wgse-job-id"] || `detect-${detectRequests.length + 1}`;
      detectRequests.push({ id: jobId, params: body });

      if (customPostHandler) {
        await customPostHandler(route, {
          id: jobId,
          params: body,
          jobList,
          jobDetailsById,
          applyObserved(targetPath, sex, method, confidence) {
            const evidence = { value: sex, method, confidence, declared: false };
            for (const p of currentPeople) {
              for (const f of p.files) {
                if (f.location === targetPath || f.path === targetPath) {
                  f.observed_sex = evidence;
                  if (!f.sex_evidence?.declared) {
                    f.sex = sex;
                    f.sex_evidence = evidence;
                  }
                  if (!p.sex_evidence?.declared) {
                    p.sex_evidence = evidence;
                  }
                }
              }
            }
            libraryVersion += 1;
          },
        });
        return;
      }

      const targetPath = body?.input ?? "";
      const isInconclusive = targetPath.includes("inconclusive");
      const inferredSex = isInconclusive ? "Unknown" : targetPath.includes("toni") ? "Female" : "Male";
      const method = isInconclusive
        ? "thin evidence in the quick non-PAR depth screen"
        : body?.raw
          ? "microarray sex-chromosome markers"
          : "chrX/chrY depth";
      const confidence = isInconclusive ? "low" : body?.raw ? "medium" : "high";

      // List item intentionally omits `result` (matching real Go daemon JobDetail).
      const listItem = {
        id: jobId,
        op: "library/facts/detect-sex",
        kind: "job",
        status: pendingDetectMode ? "running" : "succeeded",
        created: "2026-04-12T00:00:00+00:00",
        ...(pendingDetectMode ? {} : { finished: "2026-04-12T00:00:01+00:00" }),
        inputs: { paths: [targetPath] },
      };
      jobList.push(listItem);

      const applyEvidence = () => {
        listItem.status = "succeeded";
        listItem.finished = "2026-04-12T00:00:01+00:00";
        const resultPayload = {
          status: "ok",
          metrics: {
            sex: inferredSex,
            sex_method: method,
            sex_confidence: confidence,
            declared: false,
          },
          details: {
            observed: {
              value: inferredSex,
              method,
              confidence,
              declared: false,
            },
          },
        };
        jobDetailsById.set(jobId, { ...listItem, result: resultPayload });
        if (!isInconclusive) {
          const evidence = { value: inferredSex, method, confidence, declared: false };
          for (const p of currentPeople) {
            for (const f of p.files) {
              if (f.location === targetPath || f.path === targetPath) {
                f.observed_sex = evidence;
                if (!f.sex_evidence?.declared) {
                  f.sex = inferredSex;
                  f.sex_evidence = evidence;
                }
                if (!p.sex_evidence?.declared) {
                  p.sex_evidence = evidence;
                }
              }
            }
          }
          libraryVersion += 1;
        }
      };

      if (pendingDetectMode) {
        releasePendingDetect = applyEvidence;
      } else {
        applyEvidence();
      }
      await route.fulfill({ json: { id: jobId } });
    });

    await fn(page, {
      detectRequests,
      setPendingMode(flag) {
        pendingDetectMode = flag;
      },
      setCustomPostHandler(handler) {
        customPostHandler = handler;
      },
      setCustomDetailHandler(handler) {
        customDetailHandler = handler;
      },
      releasePending() {
        if (releasePendingDetect) {
          const fnRelease = releasePendingDetect;
          releasePendingDetect = null;
          fnRelease();
        }
      },
    });
  } finally {
    if (page && !page.isClosed()) {
      await page.close();
    }
    await context.close();
  }
}

test("#2730: auto-detect, manual click, inconclusive detail fetch, sessionStorage reload dedup, disconnected guard, reversed-response safety, declared precedence, and remote hiding", async (t) => {
  const [url, browser] = await Promise.all([startPreview(t), openBrowser(t)]);
  const initialPeople = [
    {
      id: byronId,
      name: "Byron",
      files: [
        {
          id: "a".repeat(64),
          name: "byron.cram",
          kind: "CRAM",
          size_bytes: 20_000_000_000,
          status: "ready",
          location: "/data/byron/byron.cram",
          readiness: { index: "present" },
        },
      ],
    },
    {
      id: toniId,
      name: "Toni",
      sex_evidence: {
        value: "Male",
        method: "chrX/chrY depth",
        confidence: "high",
        declared: false,
      },
      files: [
        {
          id: "b".repeat(64),
          name: "toni_23andme.txt",
          kind: "RAW",
          size_bytes: 15_000_000,
          status: "ready",
          location: "/data/toni/toni_23andme.txt",
          sex: "Male",
          sex_evidence: {
            value: "Male",
            method: "chrX/chrY depth",
            confidence: "high",
            declared: false,
          },
        },
      ],
    },
    {
      id: declaredId,
      name: "Claire",
      sex_evidence: {
        value: "Female",
        method: "declared",
        confidence: "high",
        declared: true,
      },
      files: [
        {
          id: "c".repeat(64),
          name: "claire.bam",
          kind: "BAM",
          size_bytes: 12_000_000_000,
          status: "ready",
          location: "/data/claire/claire.bam",
          readiness: { index: "present" },
          sex: "Female",
          sex_evidence: {
            value: "Female",
            method: "declared",
            confidence: "high",
            declared: true,
          },
        },
      ],
    },
    {
      id: inconclusiveId,
      name: "Inconclusive",
      files: [
        {
          id: "d".repeat(64),
          name: "inconclusive.bam",
          kind: "BAM",
          size_bytes: 500_000,
          status: "ready",
          location: "/data/inconclusive/inconclusive.bam",
          readiness: { index: "present" },
        },
      ],
    },
  ];

  // 1. Auto-detects on Unknown person (Byron), announces progress, updates once finished;
  //    declared precedence (Claire); manual click (Toni); inconclusive detail fetch + sessionStorage reload dedup.
  await withSexDetectApp(browser, { remote: false, initialPeople }, async (page, ctrl) => {
    ctrl.setPendingMode(true);
    await page.goto(`${url}/next/people/${slugFor(byronId)}`);

    const heading = page.locator("header.person-heading");
    const progress = heading.getByRole("status").filter({ hasText: "Determining sample sex…" });
    await progress.waitFor();
    await heading.getByText(/Sex:\s*Unknown/i).waitFor();
    const headingBoxes = () =>
      settledBoundingBoxes(page, [heading, heading.locator(".person-avatar"), heading.locator("h1")]);
    const busyDesktop = await headingBoxes();
    await page.setViewportSize({ width: 390, height: 800 });
    const busyPhone = await headingBoxes();
    assert.equal(await page.locator(".person-sex-value svg").count(), 0);
    await page.getByRole("button", { name: "Person settings", exact: true }).click();
    assert.equal(await page.getByRole("menuitem", { name: "Determine sample sex", exact: true }).isDisabled(), true);
    assert.equal(await page.getByRole("menuitem", { name: "Correct sample sex", exact: true }).count(), 1);
    await page.keyboard.press("Escape");
    assert.equal(ctrl.detectRequests.length, 1);
    assert.deepEqual(ctrl.detectRequests[0].params, { input: "/data/byron/byron.cram" });

    ctrl.releasePending();
    await page.getByText(/Sample sex:\s*Male/i).waitFor({ state: "visible" });
    assert.equal(await page.locator(".person-sex-value .lucide-mars").count(), 1);
    assert.equal(await page.locator(".person-sex-value svg").getAttribute("aria-hidden"), "true");
    await page.getByText("Determining sample sex…").waitFor({ state: "hidden" });
    assert.deepEqual(await headingBoxes(), busyPhone, "Detection should not move the phone heading");
    await page.setViewportSize({ width: 1280, height: 800 });
    assert.deepEqual(await headingBoxes(), busyDesktop, "Detection should not move the desktop heading");
    // Provenance is tucked inside the Sample sex source tooltip, and button switches to Redetermine.
    assert.equal(
      await page
        .locator(".person-sex-fact")
        .getByText(/\(from /i)
        .count(),
      0
    );
    assert.equal(
      await page
        .locator("header.person-heading")
        .getByText(/\(from /i)
        .isVisible(),
      false
    );
    await page.getByRole("button", { name: "Person settings", exact: true }).waitFor({ state: "visible" });
    const byronSourceBtn = page.getByRole("button", { name: "Sample sex source", exact: true });
    await byronSourceBtn.hover();
    const byronTooltip = page.getByRole("tooltip");
    await byronTooltip.waitFor({ state: "visible" });
    assert.match(await byronTooltip.innerText(), /from chrX\/chrY depth/i);
    // WCAG 1.4.13: moving pointer directly from the info icon onto the tooltip keeps it open without clicking.
    const byronTipBox = await byronTooltip.boundingBox();
    assert.ok(byronTipBox, "Expected measurable Sample sex source tooltip box");
    await page.mouse.move(byronTipBox.x + byronTipBox.width / 2, byronTipBox.y + byronTipBox.height / 2);
    await page.waitForTimeout(220);
    assert.equal(await byronTooltip.isVisible(), true, "Moving pointer from info button onto tooltip keeps it open");
    await page.mouse.move(10, 10);
    await byronTooltip.waitFor({ state: "hidden" });

    // 2. Claire (declared Female): NO auto-detection; manual click keeps declared Female authoritative.
    await page.goto(`${url}/next/people/${slugFor(declaredId)}`);
    await page.getByText(/Sample sex:\s*Female/i).waitFor({ state: "visible" });
    assert.equal(await page.locator(".person-sex-value .lucide-venus").count(), 1);
    assert.equal(
      await page
        .locator(".person-sex-fact")
        .getByText(/\(declared\)/i)
        .count(),
      0
    );
    // Declared-only Female uses evidence-neutral front-line copy (never falsely claiming "no Y chromosome detected").
    const claireAncestry = page.getByRole("region", { name: "Ancestry and lineage results", exact: true });
    await claireAncestry
      .getByText("Not applicable for female samples — Y-DNA requires a Y chromosome.", { exact: true })
      .waitFor({ state: "visible" });
    assert.equal(await claireAncestry.getByText(/no Y chromosome detected/i).isVisible(), false);
    const clairePaternalDetails = claireAncestry
      .locator("dl.sheet.lineage > div")
      .nth(1)
      .locator("details.summary-details");
    await clairePaternalDetails.locator("summary").click();
    await clairePaternalDetails
      .getByText(/Sample sex is recorded as female \(declared\)/)
      .waitFor({ state: "visible" });
    assert.doesNotMatch(
      await clairePaternalDetails.innerText(),
      /No Y chromosome detected/i,
      "Declared-only female Details disclosure must not claim a chromosome measurement"
    );

    const claireSourceBtn = page.getByRole("button", { name: "Sample sex source", exact: true });
    await claireSourceBtn.click();
    await page.getByRole("tooltip").getByText("declared", { exact: true }).waitFor({ state: "visible" });
    await page.keyboard.press("Escape");
    assert.equal(ctrl.detectRequests.length, 1);

    ctrl.setPendingMode(false);
    await choosePersonAction(page, "Redetermine sample sex");
    await page.getByText("Determining sample sex…").waitFor({ state: "hidden" });
    assert.equal(await page.locator(".person-sex-details").count(), 0);
    assert.equal(await page.getByText("Sex evidence by file", { exact: true }).count(), 0); // locator-guard: dynamic — #2907 removed disclosure text must remain absent
    assert.equal(ctrl.detectRequests.length, 2);
    await page.getByText(/Sample sex:\s*Female/i).waitFor({ state: "visible" });
    await page.getByRole("button", { name: "Person settings", exact: true }).waitFor({ state: "visible" });

    // 3. Toni (microarray RAW, already Male): manual click uses Redetermine, sends raw: true, and updates to Female.
    await page.goto(`${url}/next/people/${slugFor(toniId)}`);
    await choosePersonAction(page, "Redetermine sample sex");
    await page.getByText(/Sample sex:\s*Female/i).waitFor({ state: "visible" });
    await page.getByRole("button", { name: "Person settings", exact: true }).waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 3);
    assert.deepEqual(ctrl.detectRequests[2].params, { input: "/data/toni/toni_23andme.txt", raw: true });

    // 4. Inconclusive person: auto-detect runs once, reload does NOT re-auto-submit (sessionStorage),
    //    and manual click fetches GET /v1/jobs/<id> to show inconclusive message!
    await page.goto(`${url}/next/people/${slugFor(inconclusiveId)}`);
    await page.getByRole("button", { name: "Person settings", exact: true }).waitFor({ state: "visible" });
    await page.waitForFunction(() =>
      globalThis.sessionStorage.getItem("wgse.next.autoSexDetectAttempts")?.includes("inconclusive.bam")
    );
    assert.equal(ctrl.detectRequests.length, 4);

    await page.reload();
    await page.getByRole("button", { name: "Person settings", exact: true }).waitFor({ state: "visible" });
    await page.waitForTimeout(250);
    assert.equal(ctrl.detectRequests.length, 4);

    await choosePersonAction(page, "Determine sample sex");
    await page.getByText("Sample sex could not be determined from this file.").waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 5);
  });

  // 5. Initial jobs snapshot containing an already-running job prevents duplicate auto-submission!
  await withSexDetectApp(
    browser,
    {
      remote: false,
      initialPeople: [initialPeople[0]],
      initialJobs: [
        {
          id: "existing-running-sex-job",
          op: "library/facts/detect-sex",
          kind: "job",
          status: "running",
          created: "2026-04-12T00:00:00+00:00",
          inputs: { paths: ["/data/byron/byron.cram"] },
        },
      ],
    },
    async (page, ctrl) => {
      await page.goto(`${url}/next/people/${slugFor(byronId)}`);
      await page.getByText("Determining sample sex…").waitFor({ state: "visible" });
      await page.waitForTimeout(250);
      assert.equal(ctrl.detectRequests.length, 0);
    }
  );

  // 6. Disconnected/failed initial jobs snapshot prevents auto-submission!
  await withSexDetectApp(
    browser,
    { remote: false, initialPeople: [initialPeople[0]], failJobsList: true },
    async (page, ctrl) => {
      await page.goto(`${url}/next/people/${slugFor(byronId)}`);
      await page.getByRole("button", { name: "Person settings", exact: true }).waitFor({ state: "visible" });
      await page.waitForTimeout(250);
      assert.equal(ctrl.detectRequests.length, 0);
    }
  );

  // 7. Reversed-response-order race: Run B completes FIRST before Run A's delayed POST resolves —
  //    Run A's late response/failure must NOT overwrite Run B's completed state or messages!
  const racePeople = [
    {
      id: raceAId,
      name: "Race A",
      files: [
        {
          id: "e".repeat(64),
          name: "race_a.cram",
          kind: "CRAM",
          size_bytes: 1_000_000,
          status: "ready",
          location: "/data/race-a/race_a.cram",
          readiness: { index: "present" },
        },
      ],
    },
    {
      id: raceBId,
      name: "Race B",
      files: [
        {
          id: "f".repeat(64),
          name: "race_b.cram",
          kind: "CRAM",
          size_bytes: 1_000_000,
          status: "ready",
          location: "/data/race-b/race_b.cram",
          readiness: { index: "present" },
        },
      ],
    },
  ];
  await withSexDetectApp(browser, { remote: false, initialPeople: racePeople }, async (page, ctrl) => {
    let releaseA;
    const seenA = new Promise((resolve) => {
      ctrl.setCustomPostHandler(async (route, ctx) => {
        if (ctx.params?.input === "/data/race-a/race_a.cram") {
          resolve();
          await new Promise((r) => {
            releaseA = r;
          });
          // Delayed failure for Run A after Run B has already completed!
          await route.fulfill({ status: 500, json: { error: { code: "internal", message: "Late A failure" } } });
          return;
        }
        // Run B completes immediately as Male!
        const item = {
          id: ctx.id,
          op: "library/facts/detect-sex",
          kind: "job",
          status: "succeeded",
          created: "2026-04-12T00:00:00+00:00",
          finished: "2026-04-12T00:00:01+00:00",
          inputs: { paths: ["/data/race-b/race_b.cram"] },
        };
        ctx.jobList.push(item);
        ctx.jobDetailsById.set(ctx.id, {
          ...item,
          result: {
            status: "ok",
            metrics: { sex: "Male", sex_method: "chrX/chrY depth", sex_confidence: "high", declared: false },
            details: { observed: { value: "Male", method: "chrX/chrY depth", confidence: "high", declared: false } },
          },
        });
        ctx.applyObserved("/data/race-b/race_b.cram", "Male", "chrX/chrY depth", "high");
        await route.fulfill({ json: { id: ctx.id } });
      });
    });

    await page.goto(`${url}/next/people/${slugFor(raceAId)}`);
    await seenA;
    await page.getByRole("link", { name: /Race B/i }).click();
    await page.getByRole("heading", { name: "Race B" }).waitFor({ state: "visible" }); // locator-guard: dynamic fixture person name
    await page.getByText(/Sample sex:\s*Male/i).waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 2);

    // Now release Race A's delayed failing response -> must NOT corrupt Race B's state or show any error!
    releaseA();
    await page.waitForTimeout(200);
    await page.getByText(/Sample sex:\s*Male/i).waitFor({ state: "visible" });
    assert.equal(await page.getByText("Late A failure").count(), 0); // locator-guard: dynamic mock error text
    assert.equal(await page.getByText("Determining sample sex…").count(), 0);
  });

  // 8. Same-person manual-A / manual-B terminal-detail race: delay manual A's GET /v1/jobs/<idA>,
  //    run and complete manual B on the SAME person (Toni -> Female), then release A's delayed
  //    detail with Unknown -> B's Female result and clean status MUST remain intact!
  await withSexDetectApp(browser, { remote: false, initialPeople }, async (page, ctrl) => {
    let manualAId = null;
    let releaseDetailA;
    const detailARequested = new Promise((resolve) => {
      ctrl.setCustomDetailHandler(async (route, id, detailsById) => {
        if (id === manualAId) {
          resolve();
          await new Promise((r) => {
            releaseDetailA = r;
          });
          await route.fulfill({
            json: {
              id,
              op: "library/facts/detect-sex",
              kind: "job",
              status: "succeeded",
              result: {
                status: "ok",
                metrics: { sex: "Unknown", sex_method: "thin", sex_confidence: "low", declared: false },
                details: { observed: { value: "Unknown", method: "thin", confidence: "low", declared: false } },
              },
            },
          });
          return true;
        }
        const existing = detailsById.get(id);
        if (existing) {
          await route.fulfill({ json: existing });
          return true;
        }
        return false;
      });
    });

    ctrl.setCustomPostHandler(async (route, ctx) => {
      const isA = !manualAId;
      if (isA) manualAId = ctx.id;
      const item = {
        id: ctx.id,
        op: "library/facts/detect-sex",
        kind: "job",
        status: "succeeded",
        created: "2026-04-12T00:00:00+00:00",
        finished: "2026-04-12T00:00:01+00:00",
        inputs: { paths: [ctx.params?.input] },
      };
      ctx.jobList.push(item);
      if (!isA) {
        ctx.jobDetailsById.set(ctx.id, {
          ...item,
          result: {
            status: "ok",
            metrics: {
              sex: "Female",
              sex_method: "microarray sex-chromosome markers",
              sex_confidence: "medium",
              declared: false,
            },
            details: {
              observed: {
                value: "Female",
                method: "microarray sex-chromosome markers",
                confidence: "medium",
                declared: false,
              },
            },
          },
        });
        ctx.applyObserved(ctx.params?.input, "Female", "microarray sex-chromosome markers", "medium");
      }
      await route.fulfill({ json: { id: ctx.id } });
    });

    await page.goto(`${url}/next/people/${slugFor(toniId)}`);
    // Trigger manual A -> completes in list, detail GET /v1/jobs/<idA> is held open.
    await choosePersonAction(page, "Redetermine sample sex");
    await detailARequested;

    // Trigger manual B on the SAME person -> completes immediately as Female!
    await choosePersonAction(page, "Redetermine sample sex");
    await page.getByText(/Sample sex:\s*Female/i).waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 2);

    // Release manual A's delayed Unknown detail -> await A's specific response + UI flush,
    // and assert it does NOT show an inconclusive message over B!
    const detailAResponse = page.waitForResponse((res) => res.url().endsWith(`/v1/jobs/${manualAId}`));
    releaseDetailA();
    await detailAResponse;
    await page.evaluate(
      () =>
        new Promise((resolve) =>
          globalThis.requestAnimationFrame(() => globalThis.requestAnimationFrame(() => resolve(undefined)))
        )
    );
    await page.getByText(/Sample sex:\s*Female/i).waitFor({ state: "visible" });
    assert.equal(await page.getByText("Sample sex could not be determined from this file.").count(), 0);
  });

  // 9. One top-right menu, with no controls over the avatar or beside the information button.
  await withSexDetectApp(browser, { initialPeople }, async (page) => {
    await page.setViewportSize({ width: 1280, height: 800 });
    await page.goto(`${url}/next/people/${slugFor(toniId)}`);
    const settings = page.getByRole("button", { name: "Person settings", exact: true });
    await settings.waitFor();
    assert.equal(await page.getByRole("menuitem").count(), 0);
    await settings.focus();
    await page.keyboard.press("Enter");
    const detect = page.getByRole("menuitem", { name: "Redetermine sample sex", exact: true });
    const correct = page.getByRole("menuitem", { name: "Correct sample sex", exact: true });
    const edit = page.getByRole("menuitem", { name: "Edit name and details…", exact: true });
    await edit.waitFor();
    // The menu moves focus from its asynchronous details toggle event, after it becomes visible.
    await edit.evaluate(
      (el) =>
        new Promise((resolve) => {
          if (el === document.activeElement) return resolve();
          el.addEventListener("focus", () => resolve(), { once: true });
        })
    );
    assert.equal(await edit.evaluate((el) => el === document.activeElement), true);
    assert.deepEqual(
      await page
        .getByRole("menuitem")
        .allTextContents()
        .then((items) => items.map((item) => item.trim())),
      [
        "Edit name and details…",
        "Choose photo…",
        "Redetermine sample sex",
        "Correct sample sex",
        "Remove from library…",
      ]
    );
    assert.equal(await page.getByRole("menu").getByRole("separator").count(), 3);
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("ArrowDown");
    assert.equal(await detect.evaluate((el) => el === document.activeElement), true);
    await page.keyboard.press("ArrowDown");
    assert.equal(await correct.evaluate((el) => el === document.activeElement), true);
    assert.match(await correct.getAttribute("href"), /op=library%2Ffacts%2Fset/);
    const detectBox = await detect.boundingBox();
    const correctBox = await correct.boundingBox();
    assert.ok(detectBox && correctBox && Math.abs(detectBox.height - correctBox.height) <= 1);
    assert.equal(await correct.evaluate((el) => globalThis.getComputedStyle(el).textDecorationLine), "none");
    await page.keyboard.press("Escape");
    await page.getByRole("menu").waitFor({ state: "hidden" });
    assert.equal(await settings.evaluate((el) => el === document.activeElement), true);
    if (browser.browserType().name() === "chromium") {
      const screenshots = fileURLToPath(new URL("../../../out/ann700/", import.meta.url));
      await mkdir(screenshots, { recursive: true });
      for (const theme of ["light", "dark"]) {
        await page.emulateMedia({ colorScheme: theme });
        await page.screenshot({ path: `${screenshots}sex-${theme}-closed.png` });
        await settings.click();
        await page.getByRole("menu").waitFor();
        await page.screenshot({ path: `${screenshots}sex-${theme}-open.png` });
        await page.keyboard.press("Escape");
      }
    }
    const headerText = await page.locator("header.person-heading").textContent();
    assert.ok(headerText && !headerText.includes("))"), "Sex source must not render double parentheses");

    const source = page.getByRole("button", { name: "Sample sex source", exact: true });
    assert.equal(await settings.getAttribute("title"), "Person settings");
    const heading = page.locator("header.person-heading");
    assert.equal(await heading.getByRole("button").count(), 2, "Only source info and the settings menu remain");
    for (const width of [1280, 560, 390, 360]) {
      await page.setViewportSize({ width, height: 800 });
      const [header, avatar, value, info, action] = await settledBoundingBoxes(page, [
        heading,
        heading.locator(".person-avatar"),
        heading.locator(".person-sex-value"),
        source,
        settings,
      ]);
      const triggerStyle = await settings.evaluate((element) => {
        const style = globalThis.getComputedStyle(element);
        return {
          display: style.display,
          radius: style.borderRadius,
          uiButton: element.classList.contains("ui-button"),
        };
      });
      assert.deepEqual(triggerStyle, { display: "inline-grid", radius: "999px", uiButton: false });
      assert.equal(action.width, width <= 560 ? 44 : 28);
      assert.equal(action.height, width <= 560 ? 44 : 28);
      assert.ok(header.height <= 80, `Heading should stay compact at ${width}px`);
      assert.ok(value.x > avatar.x + avatar.width);
      assert.ok(Math.abs(value.y + value.height / 2 - (info.y + info.height / 2)) < 1);
      assert.ok(info.x >= value.x + value.width && info.x - (value.x + value.width) <= 8);
      assert.ok(Math.abs(action.x + action.width - header.x - header.width) < 1);
      assert.ok(Math.abs(action.y - header.y) < 1);
      assert.ok(action.x >= info.x + info.width);
      await settings.click();
      const menuBox = await page.getByRole("menu").boundingBox();
      assert.ok(menuBox && menuBox.x >= 0 && menuBox.x + menuBox.width <= width);
      assert.ok(Math.abs(menuBox.x + menuBox.width - action.x - action.width) < 1);
      if (width <= 560) {
        assert.ok(action.width >= 44 && action.height >= 44);
        assert.ok(info.width >= 44 && info.height >= 44);
        const heights = await page
          .getByRole("menuitem")
          .evaluateAll((items) => items.map((item) => item.getBoundingClientRect().height));
        assert.ok(heights.length === 5 && heights.every((height) => height >= 44));
      }
      await page.keyboard.press("Escape");
    }
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth
    );
    assert.ok(overflow <= 1, `Person header must not overflow horizontally at 360px (overflow=${overflow}px)`);
  });

  // 10. Read-only remote mode hides "Determine sample sex" and NEVER auto-launches library/facts/detect-sex.
  await withSexDetectApp(browser, { remote: true, initialPeople }, async (page, ctrl) => {
    await page.goto(`${url}/next/people/${slugFor(byronId)}`);
    await page.getByText(/Sex:\s*Unknown/i).waitFor({ state: "visible" });
    assert.equal(await page.getByRole("button", { name: "Person settings", exact: true }).count(), 0);
    assert.equal(ctrl.detectRequests.length, 0);
  });
});
