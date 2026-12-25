<script lang="ts">
  import { ApiError, estimate, lookupJob, newJobId, start, type Diagnostic, type Estimate } from "./tools/api.ts";
  import FailureNotice from "./jobs/FailureNotice.svelte";
  import { bytes } from "./jobs/format.ts";
  import type { GenomeFile, Person } from "./library.ts";
  import { message } from "./locale.ts";
  import { jobHref } from "./jobs/format.ts";
  import { indexRepair } from "./routes/library/repair-plan.ts";
  import { text } from "./strings.ts";

  let {
    file,
    person,
    primary = false,
    onSubmitted,
  }: { file: GenomeFile; person?: Person; primary?: boolean; onSubmitted?: (id: string) => void } = $props();
  let dialog = $state<HTMLDialogElement>();
  let busy = $state(false);
  let receipt = $state.raw<{ id: string; op: string; uncertain: boolean }>();
  let problem = $state.raw<Partial<Diagnostic>>();
  let report = $state.raw<Estimate>();
  const repair = $derived(indexRepair(file));
  const sortCopy = $derived(repair.kind === "eligible" && repair.op === "vcf/sort");
  const copy = $derived(repair.kind === "eligible" && isCopyOperation(repair.op));
  const staleIndex = $derived(!copy && file.readiness?.index === "stale");

  function isCopyOperation(op: string) {
    return op === "vcf/compress" || op === "vcf/sort";
  }

  async function confirm() {
    if (repair.kind !== "eligible") return;
    problem = undefined;
    report = undefined;
    dialog?.showModal();
    if (!copy) return;
    busy = true;
    try {
      report = await estimate(repair.op, repair.params, AbortSignal.timeout(15_000));
    } catch (error) {
      problem = error instanceof ApiError ? error : { message: text.indexStartFailed };
    } finally {
      busy = false;
    }
  }

  async function submit() {
    if (repair.kind !== "eligible" || busy || receipt) return;
    const { op, params } = repair;
    const signal = AbortSignal.timeout(15_000);
    busy = true;
    problem = undefined;
    try {
      const check = await estimate(op, params, signal);
      report = check;
      if (!check.ready) {
        if (!check.diagnostics.length) problem = { message: text.indexStartFailed };
        return;
      }
      const id = newJobId();
      try {
        receipt = { id: (await start(op, params, id)).id, op, uncertain: false };
      } catch (error) {
        if (error instanceof ApiError && error.status < 500 && error.code !== "job_id_in_use") {
          problem =
            error.code === "workspace_busy" || error.message === "workspaceMoveInProgress"
              ? { message: text.indexWorkspaceBusy }
              : error;
          return;
        }
        const found = await lookupJob(id, signal).catch(() => undefined);
        receipt = { id, op, uncertain: found?.op !== op };
      }
      if (!receipt.uncertain) onSubmitted?.(receipt.id);
      dialog?.close();
    } catch (error) {
      problem = error instanceof ApiError ? error : { message: text.indexStartFailed };
    } finally {
      busy = false;
    }
  }
</script>

{#if receipt}
  {@const submittedCopy = isCopyOperation(receipt.op)}
  <p role="status">
    {receipt.uncertain
      ? submittedCopy
        ? message("next.library.repair.copyUncertain")
        : text.indexUncertain
      : receipt.op === "vcf/sort"
        ? message("next.library.repair.sortQueued")
        : submittedCopy
          ? message("next.library.repair.copyQueued")
          : text.indexSubmitted}
    <a href={jobHref(receipt.id)}>{submittedCopy ? message("next.context.viewJob") : text.viewIndexJob}</a>
  </p>
{:else if file.readiness?.index === "missing" || file.readiness?.index === "stale" || copy}
  {#if repair.kind === "eligible"}
    <button
      class="ui-button"
      data-size="small"
      data-kind={primary ? "primary" : undefined}
      type="button"
      onclick={confirm}
    >
      {sortCopy
        ? message("next.library.repair.reviewSort")
        : copy
          ? message("next.library.repair.reviewCopy")
          : staleIndex
            ? message("next.library.repair.reviewRebuild")
            : text.reviewIndex}
    </button>
    <dialog
      bind:this={dialog}
      class="library-dialog"
      aria-label={sortCopy
        ? message("next.library.repair.confirmSort")
        : copy
          ? message("next.library.repair.confirmCopy")
          : staleIndex
            ? message("next.library.repair.confirmRebuild")
            : text.indexConfirm}
      oncancel={(event) => {
        if (busy) event.preventDefault();
      }}
    >
      <header>
        <h2>
          {sortCopy
            ? message("next.library.repair.confirmSort")
            : copy
              ? message("next.library.repair.confirmCopy")
              : staleIndex
                ? message("next.library.repair.confirmRebuild")
                : text.indexConfirm}
        </h2>
      </header>
      <div class="library-dialog-body">
        <p><strong>{file.name}</strong></p>
        <p>
          {copy
            ? message("next.library.repair.copyResult", { result: repair.creates })
            : staleIndex
              ? message("next.library.repair.rebuildHelp")
              : text.indexHelp}
        </p>
        {#if copy && typeof report?.output_bytes === "number" && report.output_bytes > 0}
          <p>{message("next.library.repair.copySpace", { size: bytes(report.output_bytes) })}</p>
        {/if}
        {#if problem}<FailureNotice
            repairContext={{ person, file }}
            diagnostic={problem}
            inline
            announce="alert"
          />{/if}
        {#each report?.diagnostics ?? [] as diagnostic (diagnostic)}
          <FailureNotice
            {diagnostic}
            repairContext={{ person, file }}
            op={repair.op}
            inline
            kind={diagnostic.severity === "warning" ? "info" : "failed"}
            onFolderAllowed={() => void confirm()}
          />
        {/each}
      </div>
      <footer>
        <button class="quiet" type="button" disabled={busy} onclick={() => dialog?.close()}>{text.cancel}</button>
        <button class="ui-button" data-kind="primary" type="button" disabled={busy} onclick={submit}>
          {busy
            ? text.indexChecking
            : sortCopy
              ? message("next.library.repair.queueSort")
              : copy
                ? message("next.library.repair.queueCopy")
                : staleIndex
                  ? message("next.library.repair.rebuildRun")
                  : text.indexRun}
        </button>
      </footer>
    </dialog>
  {:else}
    <p>{repair.reason}</p>
  {/if}
{/if}
