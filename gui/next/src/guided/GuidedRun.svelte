<script lang="ts">
  import { untrack } from "svelte";
  import { runFolder } from "./ancestry.ts";
  import { isTerminal, readJob, runKey, type AncestryRun } from "./ancestry-jobs.ts";
  import { makeJobId } from "./convert-jobs.ts";
  import { jobLink, offersOperation, RequestError, startOperation, type Parameters } from "./operations.ts";
  import Preflight from "./Preflight.svelte";
  import { usePreflight } from "./preflight.svelte.ts";

  let {
    op,
    params,
    label,
    runs,
  }: {
    op: string;
    params?: Parameters;
    label: string;
    runs: Map<string, AncestryRun>;
  } = $props();
  let operation = $state<"checking" | "ready" | "missing" | "error">("checking");
  let check = $state(0);
  let watchError = $state(false);
  let refreshJob = $state(0);
  const key = $derived(runKey(op, params));
  const run = $derived(runs.get(key));
  const id = $derived(run?.state === "submitted" ? run.id : undefined);
  const job = $derived(run?.state === "submitted" ? run.job : undefined);
  const terminal = $derived(isTerminal(job));
  const locked = $derived(run?.state === "pending" || run?.state === "uncertain" || (Boolean(id) && !terminal));
  let nextId = $state(makeJobId());
  const planned = $derived(
    typeof params?.input === "string"
      ? { ...params, outdir: runFolder(params.input, nextId), network: "off" }
      : undefined
  );
  const preflight = usePreflight(
    () => op,
    () => (operation === "ready" && !locked ? planned : undefined)
  );

  $effect(() => {
    const name = op;
    if (check < 0) return;
    const controller = new AbortController();
    operation = "checking";
    void offersOperation(name, controller.signal)
      .then((offered) => {
        if (!controller.signal.aborted) operation = offered ? "ready" : "missing";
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

  async function submit() {
    if (!planned || locked || operation !== "ready" || !preflight.ready) return;
    const requestKey = key;
    const jobId = nextId;
    const values = planned;
    nextId = makeJobId();
    runs.set(requestKey, { state: "pending" });
    try {
      const id = await startOperation(op, values, jobId);
      runs.set(requestKey, { state: "submitted", id });
    } catch (cause) {
      runs.set(
        requestKey,
        !(cause instanceof RequestError) || cause.status >= 500
          ? { state: "uncertain" }
          : { state: "rejected", pathNotAllowed: cause.code === "path_not_allowed" }
      );
    }
  }
</script>

<div class="guided-run">
  <button
    class="ui-button"
    data-kind="primary"
    type="button"
    disabled={!params || locked || operation !== "ready" || !preflight.ready}
    onclick={submit}
  >
    {run?.state === "pending" ? "Starting…" : terminal ? "Run again" : label}
  </button>
  {#if id}<a href={jobLink(id)}>View job</a>{/if}
  {#if job}<span role="status">{job.status}</span>{/if}
  {#if operation === "checking"}<span role="status">Checking availability…</span>
  {:else if operation === "missing"}<p role="status">This operation isn’t available on this server.</p>
  {:else if operation === "error"}
    <p role="alert">Couldn’t check whether this operation is available.</p>
    <button
      type="button"
      onclick={() => {
        check += 1;
      }}
    >
      Try again
    </button>
  {/if}
  {#if watchError}
    <p role="status">Couldn’t refresh the job status.</p>
    <button
      type="button"
      onclick={() => {
        refreshJob += 1;
      }}
    >
      Refresh status
    </button>
  {/if}
  {#if run?.state === "uncertain"}
    <p role="alert">
      Couldn’t confirm the submission. Check Jobs before starting another run. <a href="#jobs">Open Jobs</a>
    </p>
  {:else if run?.state === "rejected"}
    <p role="alert">
      {run.pathNotAllowed
        ? "The input or output is outside the server’s allowed folders."
        : "The server rejected these settings. Check the source file and options."}
    </p>
  {/if}
</div>
{#if !locked}<Preflight check={preflight} {op} />{/if}
