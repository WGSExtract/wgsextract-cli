import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser as openBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const byronId = "1".repeat(32);
const toniId = "2".repeat(32);
const declaredId = "3".repeat(32);
const inconclusiveId = "4".repeat(32);
const raceAId = "5".repeat(32);
const raceBId = "6".repeat(32);

async function withSexDetectApp(browser, { remote = false, initialPeople, initialJobs = [] }, fn) {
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
            { op: "sample/detect-sex", kind: "job", summary: "Detect sample sex" },
            { op: "sample/set", kind: "job", summary: "Set sample facts" },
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
    await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs: jobList } }));
    await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route(/\/v1\/jobs\/[^/?]+$/, (route) => {
      const id = decodeURIComponent(new URL(route.request().url()).pathname.split("/").at(-1) ?? "");
      const detail = jobDetailsById.get(id);
      if (detail) return route.fulfill({ json: detail });
      const found = jobList.find((j) => j.id === id);
      if (found) return route.fulfill({ json: found });
      return route.fulfill({ status: 404, json: { error: { code: "unknown_job", message: "Unknown job." } } });
    });
    await page.route("**/v1/ops/sample/detect-sex*", async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      const body = route.request().postDataJSON();
      const jobId = route.request().headers()["x-wgse-job-id"] || `detect-${detectRequests.length + 1}`;
      detectRequests.push({ id: jobId, params: body });

      if (customPostHandler) {
        await customPostHandler(route, { id: jobId, params: body, jobList, jobDetailsById });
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
        op: "sample/detect-sex",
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

test("#2730: auto-detect, manual click, inconclusive detail fetch, sessionStorage reload dedup, reversed-response safety, declared precedence, and remote hiding", async (t) => {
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
        },
      ],
    },
  ];

  // 1. Auto-detects on Unknown person (Byron), shows inline status, updates once finished;
  //    declared precedence (Claire); manual click (Toni); inconclusive detail fetch + sessionStorage reload dedup.
  await withSexDetectApp(browser, { remote: false, initialPeople }, async (page, ctrl) => {
    ctrl.setPendingMode(true);
    await page.goto(`${url}/next/people/${slugFor(byronId)}`);

    await page.getByText("Determining sample sex…").waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 1);
    assert.deepEqual(ctrl.detectRequests[0].params, { input: "/data/byron/byron.cram" });

    ctrl.releasePending();
    await page.getByText(/Sample sex:\s*Male/i).waitFor({ state: "visible" });
    await page.getByText("Determining sample sex…").waitFor({ state: "hidden" });

    // 2. Claire (declared Female): NO auto-detection; manual click keeps declared Female authoritative.
    await page.goto(`${url}/next/people/${slugFor(declaredId)}`);
    await page.getByText(/Sample sex:\s*Female \(declared\)/i).waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 1);

    ctrl.setPendingMode(false);
    await page.getByRole("button", { name: "Determine sample sex" }).click();
    await page.getByText(/Sex evidence by file/i).waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 2);
    await page.getByText(/Sample sex:\s*Female \(declared\)/i).waitFor({ state: "visible" });

    // 3. Toni (microarray RAW): manual click sends raw: true and updates to Female.
    await page.goto(`${url}/next/people/${slugFor(toniId)}`);
    await page.getByRole("button", { name: "Determine sample sex" }).click();
    await page.getByText(/Sample sex:\s*Female/i).waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 3);
    assert.deepEqual(ctrl.detectRequests[2].params, { input: "/data/toni/toni_23andme.txt", raw: true });

    // 4. Inconclusive person: auto-detect runs once, stays silent, reload does NOT re-auto-submit (sessionStorage),
    //    and manual click fetches GET /v1/jobs/<id> to show inconclusive message even though list omits `result`!
    await page.goto(`${url}/next/people/${slugFor(inconclusiveId)}`);
    await page.getByRole("button", { name: "Determine sample sex" }).waitFor({ state: "visible" });
    await page.waitForFunction(() =>
      globalThis.sessionStorage.getItem("wgse.next.autoSexDetectAttempts")?.includes("inconclusive.bam")
    );
    assert.equal(ctrl.detectRequests.length, 4);

    await page.reload();
    await page.getByRole("button", { name: "Determine sample sex" }).waitFor({ state: "visible" });
    // Wait a tick to ensure no duplicate auto-submission fires after reload.
    await page.waitForTimeout(250);
    assert.equal(ctrl.detectRequests.length, 4);

    await page.getByRole("button", { name: "Determine sample sex" }).click();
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
          op: "sample/detect-sex",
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

  // 6. Reversed-response-order race: Person A's late POST response must NOT overwrite Person B's active run!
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
        },
      ],
    },
  ];
  await withSexDetectApp(browser, { remote: false, initialPeople: racePeople }, async (page, ctrl) => {
    let releaseA;
    let releaseB;
    const seenA = new Promise((resolve) => {
      ctrl.setCustomPostHandler(async (route, ctx) => {
        if (ctx.params?.input === "/data/race-a/race_a.cram") {
          resolve();
          await new Promise((r) => {
            releaseA = r;
          });
          ctx.jobList.push({
            id: ctx.id,
            op: "sample/detect-sex",
            kind: "job",
            status: "running",
            created: "2026-04-12T00:00:00+00:00",
            inputs: { paths: ["/data/race-a/race_a.cram"] },
          });
          await route.fulfill({ json: { id: ctx.id } });
          return;
        }
        await new Promise((r) => {
          releaseB = r;
        });
        ctx.jobList.push({
          id: ctx.id,
          op: "sample/detect-sex",
          kind: "job",
          status: "running",
          created: "2026-04-12T00:00:00+00:00",
          inputs: { paths: ["/data/race-b/race_b.cram"] },
        });
        await route.fulfill({ json: { id: ctx.id } });
      });
    });

    await page.goto(`${url}/next/people/${slugFor(raceAId)}`);
    await seenA;
    // Navigate via sidebar link to Race B while Race A's POST is still in flight (same mounted PersonSex!).
    await page.getByRole("link", { name: /Race B/i }).click();
    await page.getByRole("heading", { name: "Race B" }).waitFor({ state: "visible" }); // locator-guard: dynamic fixture person name
    await page.waitForFunction(() => Boolean(document.body.innerText.includes("Determining sample sex…")));
    assert.equal(ctrl.detectRequests.length, 2);

    // Resolve Race A's late response FIRST while Race B is still in flight -> Race B must stay busy!
    releaseA();
    await page.waitForTimeout(150);
    await page.getByText("Determining sample sex…").waitFor({ state: "visible" });
    assert.equal(await page.getByRole("button", { name: "Determine sample sex" }).isDisabled(), true);

    releaseB();
  });

  // 7. Read-only remote mode hides "Determine sample sex" and NEVER auto-launches sample/detect-sex.
  await withSexDetectApp(browser, { remote: true, initialPeople }, async (page, ctrl) => {
    await page.goto(`${url}/next/people/${slugFor(byronId)}`);
    await page.getByText(/Sample sex:\s*Unknown/i).waitFor({ state: "visible" });
    assert.equal(await page.getByRole("button", { name: "Determine sample sex" }).count(), 0);
    assert.equal(ctrl.detectRequests.length, 0);
  });
});
