import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser as openBrowser, slugFor } from "./browser.mjs";
import { startPreview } from "./preview.mjs";

const byronId = "1".repeat(32);
const toniId = "2".repeat(32);
const declaredId = "3".repeat(32);

async function withSexDetectApp(browser, { remote = false, initialPeople }, fn) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page = await context.newPage();
  const detectRequests = [];
  const jobs = [];
  let libraryVersion = 1;
  let currentPeople = globalThis.structuredClone(initialPeople);
  let releasePendingDetect = null;
  let pendingDetectMode = false;

  try {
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
    await page.route("**/api/next/jobs?detail=1*", (route) => route.fulfill({ json: { jobs } }));
    await page.route("**/v1/jobs?source=*", (route) => route.fulfill({ json: { jobs: [] } }));
    await page.route(/\/v1\/jobs\/[^/?]+$/, (route) => {
      const id = decodeURIComponent(new URL(route.request().url()).pathname.split("/").at(-1) ?? "");
      const found = jobs.find((j) => j.id === id);
      if (found) return route.fulfill({ json: found });
      return route.fulfill({ status: 404, json: { error: { code: "unknown_job", message: "Unknown job." } } });
    });
    await page.route("**/v1/ops/sample/detect-sex*", async (route) => {
      const body = route.request().postDataJSON();
      const jobId = route.request().headers()["x-wgse-job-id"] || `detect-${detectRequests.length + 1}`;
      detectRequests.push({ id: jobId, params: body });

      const targetPath = body?.input;
      const inferredSex = targetPath?.includes("toni") ? "Female" : "Male";
      const method = body?.raw ? "microarray sex-chromosome markers" : "chrX/chrY depth";
      const confidence = body?.raw ? "medium" : "high";

      const job = {
        id: jobId,
        op: "sample/detect-sex",
        kind: "job",
        status: pendingDetectMode ? "running" : "succeeded",
        created: "2026-04-12T00:00:00+00:00",
        finished: pendingDetectMode ? undefined : "2026-04-12T00:00:01+00:00",
        inputs: { paths: [targetPath] },
        result: pendingDetectMode
          ? null
          : {
              status: "ok",
              metrics: {
                sex: inferredSex,
                sex_method: method,
                sex_confidence: confidence,
                declared: false,
              },
            },
      };
      jobs.push(job);

      const applyEvidence = () => {
        job.status = "succeeded";
        job.finished = "2026-04-12T00:00:01+00:00";
        job.result = {
          status: "ok",
          metrics: {
            sex: inferredSex,
            sex_method: method,
            sex_confidence: confidence,
            declared: false,
          },
        };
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
      releasePending() {
        if (releasePendingDetect) {
          const fnRelease = releasePendingDetect;
          releasePendingDetect = null;
          fnRelease();
        }
      },
    });
  } finally {
    await context.close();
  }
}

test("#2730: automatic background sex detection, manual Determine sample sex click, declared precedence, and remote hiding", async (t) => {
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
  ];

  // 1. Auto-detects on Unknown person (Byron), shows inline status while running, updates once finished, deduplicates on revisit.
  await withSexDetectApp(browser, { remote: false, initialPeople }, async (page, ctrl) => {
    ctrl.setPendingMode(true);
    await page.goto(`${url}/next/people/${slugFor(byronId)}`);

    await page.getByText("Determining sample sex…").waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 1);
    assert.deepEqual(ctrl.detectRequests[0].params, { input: "/data/byron/byron.cram" });

    ctrl.releasePending();
    await page.getByText(/Sample sex:\s*Male/i).waitFor({ state: "visible" });
    await page.getByText("Determining sample sex…").waitFor({ state: "hidden" });

    // 2. Navigate to Claire (declared Female) -> NO auto-detection runs, manual declaration stays authoritative!
    await page.goto(`${url}/next/people/${slugFor(declaredId)}`);
    await page.getByText(/Sample sex:\s*Female \(declared\)/i).waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 1);

    // Even if user clicks "Determine sample sex" on Claire, observed Male is recorded while declared Female STILL wins!
    ctrl.setPendingMode(false);
    await page.getByRole("button", { name: "Determine sample sex" }).click();
    await page.getByText(/Sex evidence by file/i).waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 2);
    await page.getByText(/Sample sex:\s*Female \(declared\)/i).waitFor({ state: "visible" });

    // 3. Navigate to Toni (microarray RAW) and explicitly click "Determine sample sex" -> sends raw: true and updates!
    await page.goto(`${url}/next/people/${slugFor(toniId)}`);
    await page.getByRole("button", { name: "Determine sample sex" }).click();
    await page.getByText(/Sample sex:\s*Female/i).waitFor({ state: "visible" });
    assert.equal(ctrl.detectRequests.length, 3);
    assert.deepEqual(ctrl.detectRequests[2].params, { input: "/data/toni/toni_23andme.txt", raw: true });
  });

  // 4. Read-only remote mode hides "Determine sample sex" and NEVER auto-launches sample/detect-sex.
  await withSexDetectApp(browser, { remote: true, initialPeople }, async (page, ctrl) => {
    await page.goto(`${url}/next/people/${slugFor(byronId)}`);
    await page.getByText(/Sample sex:\s*Unknown/i).waitFor({ state: "visible" });
    assert.equal(await page.getByRole("button", { name: "Determine sample sex" }).count(), 0);
    assert.equal(ctrl.detectRequests.length, 0);
  });
});
