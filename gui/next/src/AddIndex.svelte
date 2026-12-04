<script lang="ts">
  import { ApiError, estimate, lookupJob, newJobId, start } from "./tools/api.ts";
  import type { GenomeFile } from "./library.ts";
  import { text } from "./strings.ts";

  let { file, onSubmitted }: { file: GenomeFile; onSubmitted?: (id: string) => void } = $props();
  let dialog = $state<HTMLDialogElement>();
  let busy = $state(false);
  let job = $state("");
  let uncertain = $state(false);
  let problem = $state("");
  const operation = $derived(file.tag === "BAM" || file.tag === "CRAM"
    ? file.readiness?.coordinate_sorted === true ? "bam/index" : null
    : ["VCF", "gVCF"].includes(file.tag) ? "vcf/index" : null);

  function confirm() {
    problem = "";
    dialog?.showModal();
  }

  async function submit() {
    if (!file.location || !operation || busy || job) return;
    const op = operation;
    const params = { input: file.location };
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
          problem = error.code === "workspace_busy" || error.message === "workspaceMoveInProgress"
            ? text.indexWorkspaceBusy : error.message;
          return;
        }
        const found = await lookupJob(id, signal).catch(() => undefined);
        uncertain = found?.op !== op;
        job = id;
      }
      if (!uncertain) onSubmitted?.(job);
      dialog?.close();
    } catch { problem = text.indexStartFailed; }
    finally { busy = false; }
  }
</script>

{#if job}
  <p role="status">{uncertain ? text.indexUncertain : text.indexSubmitted} <a href={`#jobs/${encodeURIComponent(job)}`}>{text.viewIndexJob}</a></p>
{:else if file.readiness?.index === "missing"}
  {#if file.location && operation}
    <button class="quiet" type="button" onclick={confirm}>{text.reviewIndex}</button>
    <dialog bind:this={dialog} class="library-dialog" aria-label={text.indexConfirm}
      oncancel={(event) => { if (busy) event.preventDefault(); }}>
      <header><h2>{text.indexConfirm}</h2></header>
      <div class="library-dialog-body">
        <p><strong>{file.name}</strong></p>
        <p>{text.indexHelp}</p>
        {#if problem}<p role="alert" class="library-edit-error">{problem}</p>{/if}
      </div>
      <footer>
        <button class="quiet" type="button" disabled={busy} onclick={() => dialog?.close()}>{text.cancel}</button>
        <button class="primary" type="button" disabled={busy} onclick={submit}>{busy ? text.indexChecking : text.indexRun}</button>
      </footer>
    </dialog>
  {:else}
    <p>{text.addIndexNeedsSort}</p>
  {/if}
{/if}
