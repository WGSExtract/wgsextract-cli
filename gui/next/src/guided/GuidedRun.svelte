<script module lang="ts">
  import { SvelteMap } from "svelte/reactivity";

  // Only approved download runs need their random output folder retained across navigation.
  const approvedPlanIds = new SvelteMap<string, string>();
</script>

<script lang="ts">
  import { message } from "../locale.ts";
  import { untrack } from "svelte";
  import FailureNotice from "../jobs/FailureNotice.svelte";
  import type { PublicDownloadTarget } from "../tools/api.ts";
  import type { InputSchema } from "../tools/schema.ts";
  import PublicDataPrompt from "../tools/PublicDataPrompt.svelte";
  import { selectionFor, selectionKey, unresolvedDownload } from "../tools/public-data.ts";
  import { childPath } from "./convert.ts";
  import { isTerminal, readJob, runKey, type AncestryRun } from "./ancestry-jobs.ts";
  import { makeJobId } from "./convert-jobs.ts";
  import { jobLink, operationSchema, RequestError, startOperation, type Parameters } from "./operations.ts";
  import Preflight from "./Preflight.svelte";
  import { usePreflight } from "./preflight.svelte.ts";

  let {
    op,
    params,
    label,
    runs,
    output,
    folderPrefix = "ancestry",
    buttonKind = "primary",
    buttonSize,
  }: {
    op: string;
    params?: Parameters;
    label: string;
    runs: Map<string, AncestryRun>;
    output?: string;
    folderPrefix?: string;
    buttonKind?: "primary" | "secondary";
    buttonSize?: "small";
  } = $props();
  let operation = $state<"checking" | "ready" | "missing" | "error">("checking");
  let schema = $state.raw<InputSchema>();
  let check = $state(0);
  let watchError = $state(false);
  let refreshJob = $state(0);
  const key = $derived(runKey(op, params));
  const run = $derived(runs.get(key));
  const id = $derived(run?.state === "submitted" ? run.id : undefined);
  const job = $derived(run?.state === "submitted" ? run.job : undefined);
  const terminal = $derived(isTerminal(job));
  const locked = $derived(run?.state === "pending" || run?.state === "uncertain" || (Boolean(id) && !terminal));
  let nextId = $derived.by(() => {
    const requestKey = key;
    return untrack(() => approvedPlanIds.get(requestKey)) ?? makeJobId();
  });
  const planned = $derived.by<Parameters | undefined>(() => {
    const properties = schema?.properties;
    if (!properties || typeof params?.input !== "string") return;
    const { outdir, ...options } = params;
    const folder =
      typeof outdir === "string" && outdir.trim() ? childPath(outdir, `${folderPrefix}-${nextId}`) : undefined;
    const values = { ...options, ...(folder ? { outdir: folder } : {}), network: "off" };
    return Object.fromEntries(Object.entries(values).filter(([name]) => Object.hasOwn(properties, name)));
  });
  const downloadTarget = $derived<PublicDownloadTarget>({ kind: "analysis", id: op, label });
  // A returning run must recover independently of whether preflight still needs the download.
  const recovering = $derived(
    Boolean(planned && untrack(() => unresolvedDownload(selectionKey(selectionFor(downloadTarget, planned)))))
  );
  const preflight = usePreflight(
    () => op,
    () => (operation === "ready" && !locked && !recovering ? planned : undefined),
    () => nextId
  );

  $effect(() => {
    const name = op;
    if (check < 0) return;
    const controller = new AbortController();
    operation = "checking";
    schema = undefined;
    void operationSchema(name, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) {
          schema = value;
          operation = value ? "ready" : "missing";
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) operation = "error";
      });
    return () => controller.abort();
  });

  $effect(() => {
    watchError = false;
    if (!id || refreshJob < 0 || untrack(() => terminal)) return;
    const jobId = id;
    const requestKey = key;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const update = async () => {
      try {
        const value = await readJob(jobId, controller.signal);
        if (controller.signal.aborted) return;
        runs.set(requestKey, { state: "submitted", id: jobId, job: value });
        if (!isTerminal(value))
          timer = setTimeout(() => {
            void update();
          }, 2_000);
      } catch {
        if (!controller.signal.aborted) watchError = true;
      }
    };
    void update();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  });

  function resetPlan() {
    approvedPlanIds.delete(key);
    nextId = makeJobId();
  }

  function downloadStarted(jobId: string) {
    resetPlan();
    runs.set(key, { state: "submitted", id: jobId });
  }

  async function submit() {
    if (!planned || locked || recovering || operation !== "ready" || !preflight.ready) return;
    const requestKey = key;
    const jobId = nextId;
    const values = planned;
    resetPlan();
    runs.set(requestKey, { state: "pending" });
    try {
      const id = await startOperation(op, values, jobId);
      runs.set(requestKey, { state: "submitted", id });
    } catch (cause) {
      runs.set(
        requestKey,
        !(cause instanceof RequestError) || cause.status >= 500
          ? { state: "uncertain" }
          : {
              state: "rejected",
              pathNotAllowed: cause.code === "path_not_allowed",
              ...(cause.field ? { field: cause.field } : {}),
              ...(cause.path ? { path: cause.path } : {}),
            }
      );
    }
  }
</script>

{#snippet runButton()}
  <button
    class="ui-button"
    data-kind={buttonKind === "primary" ? "primary" : undefined}
    data-size={buttonSize}
    type="button"
    disabled={!params || locked || recovering || operation !== "ready" || !preflight.ready}
    onclick={submit}
  >
    {run?.state === "pending"
      ? message("next.ui.guided.guidedRun.starting")
      : terminal
        ? message("next.ui.guided.guidedRun.run-again")
        : label}
  </button>
{/snippet}

{#snippet runStatus()}
  {#if id}<a href={jobLink(id)}>{message("next.ui.guided.guidedRun.view-job")}</a>{/if}
  {#if job}<span role="status">{job.status}</span>{/if}
  {#if operation === "checking"}<span role="status">{message("next.ui.guided.guidedRun.checking-availability")}</span>
  {:else if operation === "missing"}<p role="status">
      {message("next.ui.guided.guidedRun.this-operation-isn-t-available-on")}
    </p>
  {:else if operation === "error"}
    <p role="alert">{message("next.ui.guided.guidedRun.couldn-t-check-whether-this-operation")}</p>
    <button
      type="button"
      onclick={() => {
        check += 1;
      }}
    >
      {message("next.ui.guided.guidedRun.try-again")}
    </button>
  {/if}
  {#if watchError}
    <p role="status">{message("next.ui.guided.guidedRun.couldn-t-refresh-the-job-status")}</p>
    <button
      type="button"
      onclick={() => {
        refreshJob += 1;
      }}
    >
      {message("next.ui.guided.guidedRun.refresh-status")}
    </button>
  {/if}
  {#if run?.state === "uncertain"}
    <p role="alert">
      {message("next.ui.guided.guidedRun.couldn-t-confirm-the-submission-check")}
      <a href="/next/jobs">{message("next.ui.guided.guidedRun.open-jobs")}</a>
    </p>
  {:else if run?.state === "rejected"}
    <FailureNotice
      diagnostic={run.pathNotAllowed
        ? {
            code: "path_not_allowed",
            message: message("next.ui.guided.guidedRun.the-input-or-output-is-outside"),
            ...(run.field ? { field: run.field } : {}),
            ...(run.path ? { path: run.path } : {}),
          }
        : undefined}
      fallback={message("next.ui.guided.guidedRun.the-server-rejected-these-settings-check")}
      {op}
      inline
      announce="alert"
      onFolderAllowed={() => preflight.recheck()}
    />
  {/if}
{/snippet}

{#if !output}
  <div class="guided-run">
    {@render runButton()}
    {@render runStatus()}
  </div>
{/if}
{#key key}
  {#if recovering}
    <PublicDataPrompt
      target={downloadTarget}
      params={planned}
      disabled
      onStarted={downloadStarted}
      onRecoveryMissing={resetPlan}
    />
  {:else if !locked}
    <Preflight
      check={preflight}
      {op}
      params={planned}
      origin={{ surface: "guided" }}
      compact={Boolean(output)}
      part={output ? "notices" : "all"}
      disabled={operation !== "ready"}
      onApproving={() => approvedPlanIds.set(key, nextId)}
      onStarted={downloadStarted}
    />
  {/if}
{/key}

{#if output}
  <section class="guided-action sticky-actions" aria-label={label}>
    <div class="guided-action-copy">
      <div class="guided-action-header">
        <strong>{output}</strong>
      </div>
      <div class="guided-action-meta">
        {@render runStatus()}
        {#if !locked && !recovering}
          <Preflight check={preflight} {op} compact part="summary" />
        {/if}
      </div>
    </div>
    {@render runButton()}
  </section>
{/if}
