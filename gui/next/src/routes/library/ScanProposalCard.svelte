<script lang="ts">
  import { X } from "@lucide/svelte";
  import { bytes } from "../../jobs/format.ts";
  import type { Person } from "../../library.ts";
  import { message } from "../../locale.ts";
  import { text } from "../../strings.ts";
  import { pendingProposalFiles, proposalFileSummary, scanFileKey, type ProposalDraft } from "./scan-model.ts";

  let {
    draft,
    people,
    busy,
    dismiss,
  }: {
    draft: ProposalDraft;
    people: Person[];
    busy: boolean;
    dismiss: () => void;
  } = $props();

  const pending = $derived(pendingProposalFiles(draft));
  const actionable = $derived(pending.length > 0 && !draft.uncertain);
  const matchedExisting = $derived(
    draft.proposal.existing_person_id && people.find((person) => person.id === draft.proposal.existing_person_id)
  );
</script>

<li class="proposal-card">
  <div class="proposal-top">
    <label class="proposal-check">
      <input
        type="checkbox"
        bind:checked={draft.selected}
        disabled={!actionable || busy}
        aria-label={message("next.library.scan.selectProposal", { name: draft.proposal.name })}
      />
      <strong>{draft.proposal.name}</strong>
    </label>
    <span class="tag">
      {draft.proposal.kind === "microarray"
        ? message("next.library.scan.kindMicroarray")
        : message("next.library.scan.kindGenome")}
    </span>
    <span class="proposal-meta">
      {[draft.proposal.folder, proposalFileSummary(draft.proposal.files)].filter(Boolean).join(" · ")}
    </span>
    <button
      type="button"
      class="ui-button proposal-dismiss"
      data-kind="quiet"
      data-size="small"
      disabled={busy}
      onclick={dismiss}
    >
      <X size={16} aria-hidden="true" />{message("next.library.scan.dismiss")}
    </button>
  </div>

  {#if matchedExisting}
    <p class="proposal-hint">{message("next.library.scan.matchesPerson")}</p>
  {/if}

  {#if pending.length > 0}
    <div class="proposal-assign">
      <label>
        {text.whoseFile}
        <select bind:value={draft.personId} disabled={busy}>
          <option value="">{text.newPerson}</option>
          {#each people as person (person.id)}<option value={person.id}>{person.name}</option>{/each}
        </select>
      </label>
      {#if !draft.personId}
        <label>
          {text.personName}
          <input bind:value={draft.name} maxlength="120" required disabled={busy} />
        </label>
      {/if}
    </div>
  {:else if !draft.importedKeys.length}
    <p class="proposal-hint">{message("next.library.scan.allInLibrary")}</p>
  {/if}

  <details class="proposal-files" open={draft.proposal.files.length <= 6}>
    <summary>{message("next.library.scan.filesHeading", { count: draft.proposal.files.length })}</summary>
    <ul>
      {#each draft.proposal.files as file (scanFileKey(file))}
        {@const wasImported = draft.importedKeys.includes(scanFileKey(file))}
        <li>
          <span class="tag">{file.kind === "RAW" ? "MICROARRAY" : file.kind}</span>
          <span class="filename">{file.name}</span>
          <span class="proposal-file-meta">
            {[file.build, file.vendor, bytes(file.size_bytes)].filter(Boolean).join(" · ")}
          </span>
          {#if wasImported}
            <span class="proposal-badge added">{message("next.library.scan.addedBadge")}</span>
          {:else if file.unlisted}
            <span class="proposal-badge">{message("next.library.scan.unlistedFile")}</span>
          {:else if file.in_library}
            <span class="proposal-badge">{message("next.library.scan.alreadyInLibrary")}</span>
          {/if}
        </li>
      {/each}
    </ul>
  </details>

  {#if draft.uncertain}<p role="alert" class="library-edit-error">{text.addUncertain}</p>{/if}
  {#if draft.error}<p role="alert" class="library-edit-error">{draft.error}</p>{/if}
</li>

<style>
  .proposal-card {
    padding: 0.85rem 1rem;
    overflow-wrap: anywhere;
  }
  .proposal-top,
  .proposal-assign {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.5rem 0.75rem;
  }
  .proposal-check {
    display: inline-flex;
    align-items: center;
    gap: 0.5rem;
    cursor: pointer;
  }
  .proposal-dismiss {
    margin-inline-start: auto;
  }
  .proposal-meta,
  .proposal-hint,
  .proposal-file-meta {
    color: var(--c-text-2);
    font-size: 0.875rem;
    margin: 0.2rem 0 0;
    overflow-wrap: anywhere;
  }
  .proposal-assign {
    align-items: end;
    margin-block: 0.65rem 0.35rem;
  }
  .proposal-assign label {
    display: grid;
    gap: 0.25rem;
    max-inline-size: 100%;
  }
  .proposal-assign select,
  .proposal-assign input {
    inline-size: min(100%, 16rem);
    min-block-size: var(--v2-h);
  }
  .proposal-assign input {
    padding: 4px 8px;
    background: var(--c-surface);
    color: var(--c-text);
    border: 1px solid var(--c-border-strong);
    border-radius: var(--r-sm);
    font: inherit;
  }
  .proposal-files {
    margin-block-start: 0.5rem;
    font-size: 0.875rem;
  }
  .proposal-files summary {
    cursor: pointer;
    color: var(--c-text-2);
  }
  .proposal-files ul {
    list-style: none;
    padding: 0;
    margin: 0.4rem 0 0;
    display: grid;
    gap: 0.3rem;
  }
  .proposal-files li {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.4rem 0.6rem;
  }
  .proposal-badge {
    font-size: 0.75rem;
    color: var(--c-text-2);
    border: 1px solid var(--c-border);
    border-radius: var(--r-sm);
    padding: 0.05rem 0.4rem;
  }
  .proposal-badge.added {
    color: var(--c-ok, var(--c-text));
    border-color: currentColor;
  }
</style>
