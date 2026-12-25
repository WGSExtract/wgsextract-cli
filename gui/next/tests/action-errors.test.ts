import assert from "node:assert/strict";
import test from "node:test";
import {
  describeJobActionError,
  describeLogLoadError,
  formatJobErrorSummary,
  formatTechnicalMeta,
} from "../src/jobs/action-errors.ts";
import { createJobsApi, JobRequestError, type Job } from "../src/jobs/api.ts";
import { routeHref } from "../src/router.ts";

test("describeJobActionError preserves friendly translations for known job action codes", () => {
  const pathErr = describeJobActionError(
    new JobRequestError(403, "path_not_allowed", undefined, "Folder /tmp/unlisted is outside allowed roots."),
    { fallback: "Fallback" }
  );
  assert.equal(pathErr.title, "WGS Extract can’t open a file outside your allowed folders.");
  assert.equal(pathErr.detail, "Folder /tmp/unlisted is outside allowed roots.");
  assert.equal(pathErr.recoverable, "settings");
  assert.equal(pathErr.code, "path_not_allowed");
  assert.equal(pathErr.status, 403);

  const originalTool = describeJobActionError(new JobRequestError(409, "job_rerun_original_tool"), {
    fallback: "Fallback",
  });
  assert.equal(originalTool.title, "Open the original tool to review and authorize this job again.");

  const unavailable = describeJobActionError(new JobRequestError(503, "job_server_unavailable"), {
    fallback: "Fallback",
  });
  assert.match(unavailable.title, /can’t run jobs right now/);
  assert.equal(unavailable.recoverable, "retry");

  const active = describeJobActionError(new JobRequestError(409, "job_active"), { fallback: "Fallback" });
  assert.equal(active.title, "Active jobs can’t be removed from history. Stop them first.");

  const useType = describeJobActionError(
    new JobRequestError(403, "use_type_disallowed", undefined, "Not allowed under the selected intended use."),
    { fallback: "Fallback" }
  );
  assert.equal(useType.title, "Not allowed under the selected intended use.");
  assert.equal(useType.recoverable, "settings");

  const notWritable = describeJobActionError(
    new JobRequestError(400, "output_not_writable", undefined, "The chosen output path is a file, not a directory."),
    { fallback: "Fallback" }
  );
  assert.match(notWritable.detail ?? "", /is a file, not a directory/);
  assert.match(notWritable.detail ?? "", /Choose an output folder/);
  assert.equal(notWritable.recoverable, "settings");
});

test("createJobsApi decodes both flat {error, code} and nested {error: {message, code}} error envelopes", async (t) => {
  const originalFetch = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  const api = createJobsApi(false, () => "token-123");

  globalThis.fetch = () =>
    Promise.resolve(
      new Response(JSON.stringify({ error: "This job has already finished.", code: "finished" }), {
        status: 409,
        headers: { "content-type": "application/json" },
      })
    );
  await assert.rejects(
    () => api.cancel("job-1"),
    (err: unknown) =>
      err instanceof JobRequestError &&
      err.status === 409 &&
      err.code === "finished" &&
      err.message === "This job has already finished."
  );

  globalThis.fetch = () =>
    Promise.resolve(
      new Response(JSON.stringify({ error: { code: "usage", message: "Missing required parameter(s): input." } }), {
        status: 400,
        headers: { "content-type": "application/json" },
      })
    );
  await assert.rejects(
    () => api.get("job-1", new AbortController().signal),
    (err: unknown) =>
      err instanceof JobRequestError &&
      err.status === 400 &&
      err.code === "usage" &&
      err.message === "Missing required parameter(s): input."
  );
});

test("describeJobActionError handles 401, 404, 409, 400/422, and real server messages", () => {
  const unauth = describeJobActionError(new JobRequestError(401, "unauthorized"), { fallback: "Fallback" });
  assert.equal(unauth.title, "Your session refreshed — reload the page to reconnect.");
  assert.equal(unauth.recoverable, "reload");

  const missing = describeJobActionError(new JobRequestError(404, "unknown_job"), { fallback: "Fallback" });
  assert.equal(missing.title, "This job is no longer in history — the list has been refreshed.");

  const conflict = describeJobActionError(
    new JobRequestError(409, "already_stopped", undefined, "Job already stopped before cancel arrived."),
    { fallback: "Fallback" }
  );
  assert.equal(conflict.title, "Job already stopped before cancel arrived.");
  assert.equal(conflict.code, "already_stopped");

  const finishedConflict = describeJobActionError(new JobRequestError(409, "finished"), { fallback: "Fallback" });
  assert.equal(finishedConflict.title, "This job has already finished.");

  const preferredFallback = describeJobActionError(
    new JobRequestError(409, "file_changed", undefined, "Receipt checksum mismatch."),
    { fallback: "This file or receipt changed. Refresh the result before trying again.", preferFallbackTitle: true }
  );
  assert.match(preferredFallback.title, /receipt changed/);
  assert.equal(preferredFallback.detail, "Receipt checksum mismatch.");

  const validation = describeJobActionError(
    new JobRequestError(400, "usage", undefined, "Missing required parameter(s): input."),
    { fallback: "Fallback" }
  );
  assert.equal(validation.title, "Missing required parameter(s): input.");
  assert.equal(validation.code, "usage");
  assert.equal(validation.status, 400);

  const unprocessable = describeJobActionError(
    new JobRequestError(422, "invalid_params", undefined, "Reference FASTA is required for CRAM."),
    { fallback: "Fallback" }
  );
  assert.equal(unprocessable.title, "Reference FASTA is required for CRAM.");

  const genericServer = describeJobActionError(new JobRequestError(500), {
    fallback: "Action failed.",
    actionLabel: "Stop job",
  });
  assert.equal(genericServer.title, "Stop job: Action failed.");
  assert.equal(genericServer.status, 500);

  const network = describeJobActionError(new TypeError("Failed to fetch"), { fallback: "Action failed." });
  assert.equal(network.title, "Action failed.");
  assert.equal(network.detail, "Failed to fetch");
  assert.equal(network.recoverable, "retry");
});

test("describeLogLoadError distinguishes 404, 401, 503/network, and server errors", () => {
  assert.deepEqual(describeLogLoadError(new JobRequestError(404, "unknown_job")), {
    message: "The log file is no longer available for this job.",
  });
  assert.deepEqual(describeLogLoadError(new JobRequestError(401, "unauthorized")), {
    message: "Your session refreshed — reload the page to load the job log.",
    recoverable: "reload",
  });
  assert.deepEqual(describeLogLoadError(new JobRequestError(503, "job_server_unavailable")), {
    message: "Couldn’t reach the app to load the job log. Wait a moment and try again.",
    recoverable: "retry",
  });
  assert.deepEqual(describeLogLoadError(new TypeError("Failed to fetch")), {
    message: "Couldn’t reach the app to load the job log. Wait a moment and try again.",
    recoverable: "retry",
  });
  assert.deepEqual(describeLogLoadError(new JobRequestError(500, "io_error", undefined, "Disk read error.")), {
    message: "Disk read error.",
    recoverable: "retry",
  });
});

test("formatTechnicalMeta and formatJobErrorSummary format concise diagnostics", () => {
  assert.equal(formatTechnicalMeta({ status: 400, code: "usage" }), "HTTP 400 · usage");
  assert.equal(formatTechnicalMeta({ code: "usage" }), "usage");
  assert.equal(formatTechnicalMeta({ status: 500 }), "HTTP 500");
  assert.equal(formatTechnicalMeta({}), undefined);

  const failed: Job = {
    id: "j1",
    op: "reads/sort",
    status: "failed",
    created: "2026-12-15T00:00:00Z",
    error: { code: "usage", message: "Missing required parameter(s): input." },
  };
  assert.equal(formatJobErrorSummary(failed), "Missing required parameter(s): input. (usage)");

  const ok: Job = {
    id: "j2",
    op: "reads/sort",
    status: "succeeded",
    created: "2026-12-15T00:00:00Z",
  };
  assert.equal(formatJobErrorSummary(ok), undefined);
  assert.equal(routeHref("/next/jobs/abc-1#log"), "/next/jobs/abc-1#log");
  assert.equal(routeHref("/next/jobs/abc-1?view=full#log"), "/next/jobs/abc-1?view=full#log");
});

test("#3007 rerun and job-card repair advice stays localized and links Setup", async () => {
  const { recoveryLink } = await import("../src/jobs/details.ts");
  const { activeLocale, setLocale, message } = await import("../src/locale.ts");
  const previous = activeLocale();
  try {
    setLocale("fr");
    const raw = "Run Setup again to repair the saved WGS Extract environment.";
    const error = describeJobActionError(new JobRequestError(503, "setup_required", undefined, raw), {
      fallback: "Fallback",
    });
    assert.equal(error.title, message("app.nextSetup.failed"));
    assert.equal(error.detail, undefined);
    assert.equal(recoveryLink(error.code)?.href, "/next/setup");
    const summary = formatJobErrorSummary({ status: "failed", error: { code: "setup_required", message: raw } });
    assert.ok(summary?.startsWith(message("app.nextSetup.failed")));
    assert.ok(!summary?.includes(raw));
  } finally {
    setLocale(previous);
  }
});
