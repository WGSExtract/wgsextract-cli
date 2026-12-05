<script lang="ts">
  import { ApiError, estimate, lookupJob, newJobId, start } from "./tools/api.ts";
  import type { GenomeFile } from "./library.ts";
  import { indexRepair } from "./routes/library/repair-plan.ts";
  import { text } from "./strings.ts";

  let { file, onSubmitted }: { file: GenomeFile; onSubmitted?: (id: string) => void } = $props();
  let dialog = $state<HTMLDialogElement>();
  let busy = $state(false);
  let job = $state("");
  let uncertain = $state(false);
  let problem = $state("");
  const repair = $derived(indexRepair(file));
  const copy = $derived(repair.kind === "eligible" && repair.op === "vcf/bgzf");

  function confirm() {
    problem = "";
    dialog?.showModal();
  }

  async function submit() {
    if (repair.kind !== "eligible" || busy || job) return;
    const { op, params } = repair;
    const signal = AbortSignal.timeout(15_000);
    busy = true;
    problem = "";
    try {
      const check = await estimate(op, params, signal);
      if (!check.ready) {
        problem = check.diagnostics.map(({ message }) => message).join(" ") || text.indexStartFailed;
        return;
      }
      const id = newJobId();
      try {
        job = (await start(op, params, id)).id;
      } catch (error) {
        if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") {
          problem =
            error.code === "workspace_busy" || error.message === "workspaceMoveInProgress"
              ? text.indexWorkspaceBusy
              : error.message;
          return;
        }
        const found = await lookupJob(id, signal).catch(() => undefined);
        uncertain = found?.op !== op;
        job = id;
      }
      if (!uncertain) onSubmitted?.(job);
      dialog?.close();
    } catch {
      problem = text.indexStartFailed;
    } finally {
      busy = false;
    }
  }
</script>

{#if job}
  <p role="status">
    {uncertain
      ? copy
        ? "Copy submission unconfirmed."
        : text.indexUncertain
      : copy
        ? "Copy and index queued."
        : text.indexSubmitted} <a href={`#jobs/${encodeURIComponent(job)}`}>{copy ? "View job" : text.viewIndexJob}</a>
  </p>
{:else if file.readiness?.index === "missing" || copy}
  {#if repair.kind === "eligible"}
    <button class="quiet" type="button" onclick={confirm}>{copy ? "Review compressed copy…" : text.reviewIndex}</button>
    <dialog
      bind:this={dialog}
      class="library-dialog"
      aria-label={copy ? "Make a compressed copy?" : text.indexConfirm}
      oncancel={(event) => {
        if (busy) event.preventDefault();
      }}
    >
      <header><h2>{copy ? "Make a compressed copy?" : text.indexConfirm}</h2></header>
      <div class="library-dialog-body">
        <p><strong>{file.name}</strong></p>
        <p>{copy ? `This creates ${repair.creates}. The original isn't changed or uploaded.` : text.indexHelp}</p>
        {#if problem}<p role="alert" class="library-edit-error">{problem}</p>{/if}
      </div>
      <footer>
        <button class="quiet" type="button" disabled={busy} onclick={() => dialog?.close()}>{text.cancel}</button>
        <button class="primary" type="button" disabled={busy} onclick={submit}>
          {busy ? text.indexChecking : copy ? "Make copy and index" : text.indexRun}
        </button>
      </footer>
    </dialog>
  {:else}
    <p>{repair.reason}</p>
  {/if}
{/if}
