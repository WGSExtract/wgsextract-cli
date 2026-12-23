<script lang="ts">
  import { message } from "../../locale.ts";
  import { onMount } from "svelte";
  import { SvelteMap, SvelteSet } from "svelte/reactivity";
  import AddIndex from "../../AddIndex.svelte";
  import type { JobsApi } from "../../jobs/api.ts";
  import FailureNotice from "../../jobs/FailureNotice.svelte";
  import type { GenomeFile, Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import { toolTaskHref } from "../../tasks/routes.ts";
  import { estimate, type Diagnostic } from "../../tools/api.ts";
  import { repairTarget } from "../../tools/context.ts";
  import InlineRepairAction from "../../tools/InlineRepairAction.svelte";
  import { canInlineRepair, repairKey, type VerifyRepairOutcome } from "../../tools/inline-repair.ts";
  import { fileIssue, isAlignment, isVariant } from "./model.ts";
  import { fixReviewRepairs, possibleSources, showReviewAddIndex, verifyIndexRepair } from "./repair-plan.ts";

  let {
    files,
    canEdit,
    api,
    close,
    submitted,
    unlist,
    failure,
    owner,
    reserved,
    checked,
  }: {
    files: GenomeFile[];
    canEdit: boolean;
    api?: JobsApi;
    close: () => void;
    submitted: (id: string) => void;
    unlist?: (file: GenomeFile) => void;
    failure: (file: GenomeFile) => string | undefined;
    owner: (id: string) => Person | undefined;
    reserved: (id: string) => boolean;
    checked: () => void;
  } = $props();
  let dialog: HTMLDialogElement;
  let hide: GenomeFile | undefined;
  const checking = new SvelteSet<string>();
  const diagnoses = new SvelteMap<string, Partial<Diagnostic>>();
  const verifyFailures = new SvelteMap<string, string>();
  const verifyNotes = new SvelteMap<string, string>();

  function handleVerified(fileId: string, outcome: VerifyRepairOutcome) {
    verifyFailures.delete(fileId);
    if (outcome.refreshed === false) {
      verifyNotes.set(fileId, outcome.note || message("next.library.repair.verifyReadonly"));
    } else {
      verifyNotes.delete(fileId);
    }
    checked();
  }

  function handleVerifyCancelled(fileId: string) {
    verifyFailures.delete(fileId);
  }

  function handleVerifyFailed(fileId: string, detail?: string) {
    verifyNotes.delete(fileId);
    verifyFailures.set(fileId, detail || message("next.library.repair.verifyFailed"));
  }

  async function checkVariants(signal: AbortSignal) {
    const pending = files.filter((file) => file.location && file.readiness?.variant_check_pending);
    for (const { id } of pending) checking.add(id);
    for (const { id, location } of pending) {
      if (signal.aborted || !location) break;
      try {
        const report = await estimate(
          "vcf/index",
          { input: location },
          AbortSignal.any([signal, AbortSignal.timeout(45_000)])
        );
        const problem = report.diagnostics.find(
          ({ code }) => code === "variant_truncated" || code === "variant_eof_missing"
        );
        if (problem) diagnoses.set(id, problem);
      } catch {
        if (!signal.aborted) diagnoses.set(id, { message: message("next.library.repair.endCheckIncomplete") });
      } finally {
        checking.delete(id);
      }
    }
    if (pending.length && !signal.aborted) checked();
  }

  onMount(() => {
    dialog.showModal();
    const scope = new AbortController();
    if (canEdit) void checkVariants(scope.signal);
    return () => scope.abort();
  });
</script>

<dialog
  class="library-dialog"
  bind:this={dialog}
  aria-labelledby="fix-title"
  onclose={() => {
    close();
    if (hide) unlist?.(hide);
  }}
>
  <header><h2 id="fix-title">{text.reviewFix}</h2></header>
  <div class="library-dialog-body">
    <ul class="fix-list">
      {#each files as file (file.id)}
        {@const fileOwner = owner(file.id)}
        {@const sources = possibleSources(file, fileOwner?.name)}
        {@const showAddIndex = showReviewAddIndex(file)}
        {@const verifyRepair = verifyIndexRepair(file)}
        {@const verifyFailure = verifyFailures.get(file.id)}
        {@const verifyNote = verifyNotes.get(file.id)}
        {@const issueMessage = file.readiness?.variant_problem ?? file.readiness?.index_blocker ?? fileIssue(file)}
        {@const resolved = !issueMessage && !diagnoses.has(file.id)}
        {@const directRepairs = fixReviewRepairs(file)}
        {@const repairOrigin = fileOwner
          ? { surface: "library" as const, people: [fileOwner.name] }
          : { surface: "library" as const }}
        {@const showBlockerTool =
          !showAddIndex &&
          directRepairs.length === 0 &&
          Boolean(file.readiness?.index_blocker) &&
          !file.readiness?.variant_problem &&
          (isAlignment(file) || isVariant(file))}
        <li>
          <strong class="filename">{file.name}</strong>
          {#if resolved}
            <p class="verify-status" role="status">{message("next.library.repair.verifyValid")}</p>
          {:else}
            <FailureNotice
              inline
              repairContext={{ person: fileOwner, file }}
              diagnostic={diagnoses.get(file.id) ?? {
                message: issueMessage,
              }}
            />
            {#if verifyRepair && !verifyFailure && !verifyNote}
              <p class="verify-hint">{message("next.library.repair.staleIndexHint")}</p>
            {/if}
            {#if verifyNote}
              <p class="verify-status" role="status">{verifyNote}</p>
            {/if}
            {#if verifyFailure}
              <FailureNotice inline announce="alert" diagnostic={{ message: verifyFailure }} />
            {/if}
          {/if}
          {#if checking.has(file.id)}<p role="status">
              {message("next.ui.routes.fixReview.checking-the-last-record-locally")}
            </p>{/if}
          {#if failure(file)}<FailureNotice inline diagnostic={{ message: failure(file) }} />{/if}
          {#if reserved(file.id)}<p>{message("next.ui.routes.fixReview.an-earlier-index-submission-is-still")}</p>{/if}
          {#if sources}
            <p>{sources}</p>
          {/if}
          <div class="fix-actions">
            {#if canEdit && !reserved(file.id)}
              {#each directRepairs as repair (repairKey(repair))}
                {@const action = repairTarget({ repair }, "", { person: fileOwner, file })}
                {#if canInlineRepair(repair)}
                  <InlineRepairAction {repair} origin={repairOrigin} primary onSubmitted={submitted} />
                {/if}
                {#if action}
                  <a
                    class="ui-button"
                    data-size="small"
                    href={action.href}
                    onclick={() => {
                      action.remember?.();
                      dialog.close();
                    }}
                  >
                    {action.label}
                  </a>
                {/if}
              {/each}
              {#if verifyRepair && !resolved && !verifyFailure}
                <InlineRepairAction
                  repair={verifyRepair}
                  {api}
                  origin={repairOrigin}
                  primary
                  onSubmitted={submitted}
                  onVerified={(outcome: VerifyRepairOutcome) => handleVerified(file.id, outcome)}
                  onCancelled={() => handleVerifyCancelled(file.id)}
                  onFailed={(detail: string | undefined) => handleVerifyFailed(file.id, detail)}
                />
              {/if}
              {#if showAddIndex && !resolved}
                <AddIndex {file} person={fileOwner} primary={Boolean(verifyFailure)} onSubmitted={submitted} />
              {/if}
              {#if file.readiness?.fastq_uncompressed}
                <a
                  class="ui-button"
                  data-size="small"
                  href={toolTaskHref("merge-fastq", { op: "reads/merge", person: fileOwner, file })}
                  onclick={() => dialog.close()}
                >
                  {message("next.data.file-catalog.merge-fastq-files")}
                </a>
                <a
                  class="ui-button"
                  data-size="small"
                  href={toolTaskHref("align", { op: "reads/align", person: fileOwner, file })}
                  onclick={() => dialog.close()}
                >
                  {message("next.data.catalog.align-fastq")}
                </a>
              {/if}
              {#if showBlockerTool}
                <a
                  class="ui-button"
                  data-size="small"
                  href={toolTaskHref("sort-index", {
                    op: isVariant(file) ? "vcf/sort" : "reads/sort",
                    person: fileOwner,
                    file,
                  })}
                  onclick={() => dialog.close()}
                >
                  {message("next.data.catalog.sort-index")}
                </a>
              {/if}
            {/if}
            {#if unlist && (sources || file.readiness?.variant_problem || file.readiness?.fastq_uncompressed || file.readiness?.index_blocker || (!showAddIndex && directRepairs.length === 0))}
              <button
                type="button"
                class="ui-button"
                data-size="small"
                onclick={() => {
                  hide = file;
                  dialog.close();
                }}
              >
                {message("next.ui.routes.fixReview.hide-from-library")}
              </button>
            {/if}
          </div>
        </li>
      {/each}
    </ul>
  </div>
  <footer><button class="quiet" type="button" onclick={() => dialog.close()}>{text.close}</button></footer>
</dialog>

<style>
  .fix-list {
    list-style: none;
    margin: 0;
    padding: 0;
  }
  li + li {
    border-top: 1px solid var(--c-border);
    padding-top: 12px;
    margin-top: 12px;
  }
  p {
    margin: 4px 0 8px;
  }
  .verify-hint,
  .verify-status {
    color: var(--c-text-2);
    font-size: var(--fs-xs);
    line-height: 1.4;
  }
  .fix-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    margin-block-start: 6px;
  }
  .fix-actions:empty {
    display: none;
  }
</style>
