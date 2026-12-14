import assert from "node:assert/strict";
import test from "node:test";
import { JobRequestError, type Job, type JobsApi } from "../src/jobs/api.ts";
import { readDownloadConsent } from "../src/jobs/consent.ts";
import { downloadReference, ReferenceRequestError } from "../src/references/api.ts";
import type { Diagnostic, PublicDownloadTarget } from "../src/tools/api.ts";
import {
  blocksDownloadAndRun,
  checkPendingDownload,
  cleanAnalysisParams,
  downloadTarget,
  forgetUnresolvedDownload,
  rememberUnresolvedDownload,
  selectionFor,
  selectionKey,
  unresolvedDownload,
  waitForDownload,
} from "../src/tools/public-data.ts";
import {
  expectFulfilled,
  expectRejected,
  exploreSchedules,
  installControlledTimers,
  installDesktopGlobals,
} from "./schedule.ts";

test("#2202: downloadTarget accepts only missing-data diagnostics with valid targets", () => {
  assert.equal(downloadTarget(undefined), undefined);
  assert.equal(
    downloadTarget({
      code: "tool_missing",
      download: { kind: "resource", id: "clinvar", label: "NCBI ClinVar" },
    }),
    undefined
  );
  assert.deepEqual(
    downloadTarget({
      code: "analysis_data_missing",
      download: { kind: "resource", id: "phylop", label: "UCSC phyloP", options: { build: "hg38" } },
    }),
    { kind: "resource", id: "phylop", label: "UCSC phyloP", options: { build: "hg38" } }
  );
  assert.deepEqual(
    downloadTarget({
      code: "public_data_missing",
      download: { kind: "analysis", id: "health/pgs", label: "Polygenic score data" },
    }),
    { kind: "analysis", id: "health/pgs", label: "Polygenic score data" }
  );
});

test("#2463: only errors covered by the selected analysis can be bypassed for download and run", () => {
  const analysis: PublicDownloadTarget = { kind: "analysis", id: "microarray", label: "LiftOver chains" };
  const resource: PublicDownloadTarget = { kind: "resource", id: "aadr", label: "AADR metadata" };
  const missing = (download: PublicDownloadTarget): Diagnostic => ({
    code: "analysis_data_missing",
    severity: "error",
    message: "Missing public data",
    download,
  });
  const unsorted: Diagnostic = { code: "alignment_not_coordinate_sorted", severity: "error", message: "Sort first" };
  const sameAnalysis = missing({ ...analysis, label: "Other chains" });
  const differentAnalysis = missing({ ...analysis, id: "microarray/liftover" });
  assert.equal(
    blocksDownloadAndRun(analysis, [missing(analysis), sameAnalysis, { ...unsorted, severity: "warning" }]),
    false
  );
  assert.equal(blocksDownloadAndRun(analysis, [sameAnalysis, differentAnalysis]), true);
  assert.equal(blocksDownloadAndRun(analysis, [sameAnalysis, missing(resource)]), true);
  assert.equal(blocksDownloadAndRun(analysis, [sameAnalysis, unsorted]), true);
  assert.equal(blocksDownloadAndRun(resource, [sameAnalysis, unsorted]), false);
});

test("#2177: selectionFor strips network flags from analysis params and keeps resource options", () => {
  assert.deepEqual(
    cleanAnalysisParams({
      input: "/allowed/sample.vcf",
      build: "GRCh37",
      trait: "height",
      network: "full",
      download: true,
      allow_large_download: true,
    }),
    { input: "/allowed/sample.vcf", build: "GRCh37", trait: "height" }
  );
  assert.deepEqual(
    selectionFor(
      { kind: "analysis", id: "health/pgs", label: "Polygenic score data" },
      { input: "/allowed/sample.vcf", build: "GRCh37", trait: "height", network: "off", download: false }
    ),
    {
      kind: "analysis",
      id: "health/pgs",
      label: "Polygenic score data",
      options: { input: "/allowed/sample.vcf", build: "GRCh37", trait: "height" },
    }
  );
  assert.deepEqual(selectionFor({ kind: "resource", id: "phylop", label: "UCSC phyloP", options: { build: "hg38" } }), {
    kind: "resource",
    id: "phylop",
    label: "UCSC phyloP",
    options: { build: "hg38" },
  });
});

test("#2202: readDownloadConsent parses optional licences alongside hosts, files, folders and size", () => {
  const full = readDownloadConsent({
    mode: "full",
    approval: "ticket-1",
    origins: ["https://ftp.ncbi.nlm.nih.gov"],
    files: ["clinvar_hg38.vcf.gz"],
    folders: ["/library/downloads"],
    downloadBytes: 201601306,
    licences: ["NCBI molecular data: unrestricted redistribution"],
  });
  assert.deepEqual(full, {
    mode: "full",
    approval: "ticket-1",
    origins: ["https://ftp.ncbi.nlm.nih.gov"],
    files: ["clinvar_hg38.vcf.gz"],
    folders: ["/library/downloads"],
    downloadBytes: 201601306,
    licences: ["NCBI molecular data: unrestricted redistribution"],
  });
  const blocked = readDownloadConsent({
    mode: "blocked",
    origins: ["https://www.pgscatalog.org"],
    files: ["PGS000297.json"],
    folders: ["/out/pgs_catalog"],
    licences: ["PGS obtained from the Catalog should be cited appropriately"],
  });
  assert.equal(blocked?.mode, "blocked");
  assert.equal(blocked?.approval, undefined);
  assert.deepEqual(blocked?.licences, ["PGS obtained from the Catalog should be cited appropriately"]);
});

test("#2202: waitForDownload polls until terminal status", async () => {
  const statuses = ["queued", "running", "succeeded"];
  let calls = 0;
  const api = {
    get: (id: string) =>
      Promise.resolve({
        id,
        op: "ref/clinvar",
        status: statuses[Math.min(calls++, statuses.length - 1)],
        created: "2026-01-01",
      } as Job),
  } as unknown as JobsApi;
  const outcome = await waitForDownload(api, "dl-1", AbortSignal.timeout(5_000), 5);
  assert.equal(outcome, "succeeded");
  assert.equal(calls, 3);
});

test("#2224: checkPendingDownload distinguishes found, confirmed missing, and uncertain lookups", async () => {
  const signal = AbortSignal.timeout(5_000);
  const foundApi = {
    get: (id: string) => Promise.resolve({ id, op: "health/pgs", status: "running", created: "2026-01-01" } as Job),
  } as unknown as JobsApi;
  assert.deepEqual(await checkPendingDownload("approval-1", signal, foundApi), {
    kind: "found",
    job: { id: "approval-1", op: "health/pgs", status: "running", created: "2026-01-01" },
  });

  const missingApi = {
    get: () => Promise.reject(new JobRequestError(404, "unknown_job", undefined, "Not found")),
  } as unknown as JobsApi;
  assert.deepEqual(await checkPendingDownload("approval-1", signal, missingApi), { kind: "missing" });

  const submittingApi = {
    get: () =>
      Promise.reject(new JobRequestError(409, "job_submitting", undefined, "Job submission is still in progress.")),
  } as unknown as JobsApi;
  assert.deepEqual(await checkPendingDownload("approval-1", signal, submittingApi), { kind: "uncertain" });

  const outageApi = {
    get: () => Promise.reject(new JobRequestError(503, "busy", undefined, "Unavailable")),
  } as unknown as JobsApi;
  assert.deepEqual(await checkPendingDownload("approval-1", signal, outageApi), { kind: "uncertain" });

  const proxyNotFoundApi = {
    get: () => Promise.reject(new JobRequestError(404, undefined, undefined, "Proxy 404")),
  } as unknown as JobsApi;
  assert.deepEqual(await checkPendingDownload("approval-1", signal, proxyNotFoundApi), { kind: "uncertain" });

  const networkApi = {
    get: () => Promise.reject(new TypeError("Failed to fetch")),
  } as unknown as JobsApi;
  assert.deepEqual(await checkPendingDownload("approval-1", signal, networkApi), { kind: "uncertain" });

  const mismatchedApi = {
    get: () => Promise.resolve({ id: "other-id", op: "health/pgs", status: "running", created: "2026-01-01" } as Job),
  } as unknown as JobsApi;
  assert.deepEqual(await checkPendingDownload("approval-1", signal, mismatchedApi), { kind: "uncertain" });
});

test("#2224: ReferenceRequestError carries optional machine error code", () => {
  const err = new ReferenceRequestError(409, "Cannot review.", "analysis_download_unavailable");
  assert.equal(err.status, 409);
  assert.equal(err.message, "Cannot review.");
  assert.equal(err.code, "analysis_download_unavailable");
});

test("#2224: selectionKey recovers a pending ancestry download after its label changes", () => {
  const target = { kind: "analysis", id: "ancestry/admixture", label: "HGDP+1KG ancestry reference" } as const;
  const params = { input: "/allowed/sample.vcf", paint: "/allowed/painting.tsv" };
  const key = selectionKey(selectionFor(target, params));
  const relabelled = {
    ...selectionFor(
      { ...target, label: "HGDP+1KG regional ancestry reference" },
      {
        paint: params.paint,
        input: params.input,
      }
    ),
    note: "Only painting data is missing",
  };

  rememberUnresolvedDownload(key, "approval-ancestry");
  try {
    assert.equal(unresolvedDownload(selectionKey(relabelled)), "approval-ancestry");
    assert.notEqual(selectionKey(selectionFor(target, { input: params.input })), key);
  } finally {
    forgetUnresolvedDownload(key, "approval-ancestry");
  }
});

test("#2224: an unresolved download outlives its prompt until its own job resolves it", () => {
  const target = { kind: "analysis", id: "health/pgs", label: "Polygenic score data" } as const;
  const key = selectionKey(selectionFor(target, { input: "/allowed/sample.vcf", build: "GRCh38", network: "off" }));
  // Network flags don't change the selection a recreated prompt looks up.
  assert.equal(key, selectionKey(selectionFor(target, { input: "/allowed/sample.vcf", build: "GRCh38" })));
  assert.notEqual(key, selectionKey(selectionFor(target, { input: "/allowed/other.vcf", build: "GRCh38" })));
  assert.equal(unresolvedDownload(key), undefined);

  rememberUnresolvedDownload(key, "approval-1");
  assert.equal(unresolvedDownload(key), "approval-1");
  // Another job's resolution leaves this one's recovery in place.
  forgetUnresolvedDownload(key, "approval-2");
  assert.equal(unresolvedDownload(key), "approval-1");
  forgetUnresolvedDownload(key, "approval-1");
  assert.equal(unresolvedDownload(key), undefined);
});

test("#2224: approved downloadReference launch, checkPendingDownload recovery, and waitForDownload abort interleave safely", async (t) => {
  const timers = installControlledTimers(t);
  let fetchImpl: typeof globalThis.fetch = () => Promise.resolve(new Response(null, { status: 404 }));
  installDesktopGlobals(t, () => fetchImpl);

  const selection = selectionFor(
    { kind: "resource", id: "clinvar", label: "NCBI ClinVar", options: { build: "hg38" } },
    undefined
  );
  const key = selectionKey(selection);
  t.after(() => forgetUnresolvedDownload(key, "approval-race"));

  // Scenario 1: approved POST launch racing with pending lookup (missing -> 409 job_submitting -> found) and unrelated forget.
  const recoverySchedules = await exploreSchedules(({ hold }) => {
    forgetUnresolvedDownload(key, "approval-race");
    rememberUnresolvedDownload(key, "approval-race");
    let serverState: "missing" | "submitting" | "running" = "missing";
    let launching = true;

    fetchImpl = async () => {
      serverState = "submitting";
      await hold("launch:commit");
      serverState = "running";
      await hold("launch:reply");
      return Response.json({ uncertain: true });
    };

    const api = {
      get: async (id: string) => {
        await hold("lookup:reply");
        if (serverState === "missing") throw new JobRequestError(404, "unknown_job", undefined, "Not found");
        if (serverState === "submitting") {
          throw new JobRequestError(409, "job_submitting", undefined, "Still submitting");
        }
        return { id, op: "ref/clinvar", status: "running", created: "2026-01-01" } as Job;
      },
    } as unknown as JobsApi;

    return {
      operations: {
        launch: async () => {
          try {
            return await downloadReference(selection, "approval-race", undefined);
          } finally {
            launching = false;
          }
        },
        recover: async () => {
          const wasLaunching = launching;
          const result = await checkPendingDownload("approval-race", new AbortController().signal, api);
          if (result.kind === "missing" && !wasLaunching) {
            forgetUnresolvedDownload(key, "approval-race");
          }
          return { wasLaunching, result };
        },
        otherDone: () => {
          forgetUnresolvedDownload(key, "other-approval");
        },
      },
      check(outcomes) {
        assert.deepEqual(expectFulfilled(outcomes.launch), { kind: "uncertain" });
        expectFulfilled(outcomes.recover);
        // Recovery must never clear an unresolved download while launch committed or was still in flight.
        assert.equal(unresolvedDownload(key), "approval-race");
      },
    };
  });
  assert.ok(recoverySchedules > 1);

  // Scenario 2: waitForDownload polling loop racing with caller abort right as api.get resolves to terminal status.
  const waitSchedules = await exploreSchedules(({ hold }) => {
    timers.clearAll();
    const waitController = new AbortController();
    let polls = 0;
    const api = {
      get: async (id: string) => {
        const n = ++polls;
        await hold(`poll:${n}`);
        return {
          id,
          op: "ref/clinvar",
          status: n === 1 ? "running" : "succeeded",
          created: "2026-01-01",
        } as Job;
      },
    } as unknown as JobsApi;

    return {
      operations: {
        wait: () => waitForDownload(api, "dl-race", waitController.signal, 100),
        tick: () => {
          timers.fireAll();
        },
        abort: () => {
          waitController.abort();
        },
      },
      check(outcomes, trace) {
        const abortIdx = trace.indexOf("abort:start");
        const poll2Idx = trace.indexOf("poll:2");
        if (poll2Idx === -1 || abortIdx < poll2Idx) {
          expectRejected(
            outcomes.wait,
            "waitForDownload must reject with AbortError when aborted before terminal poll settles"
          );
        }
        assert.equal(timers.pending().length, 0, "waitForDownload must clear its pause timer on abort or exit");
      },
    };
  });
  assert.ok(waitSchedules > 1);
});
