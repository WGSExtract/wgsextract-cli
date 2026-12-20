<script lang="ts">
  import { untrack, type Snippet } from "svelte";
  import TermLink from "../routes/learn/TermLink.svelte";
  import { Info, Users } from "@lucide/svelte";
  import Avatar from "../components/Avatar.svelte";
  import LibrarySourcePickerDialog from "../components/LibrarySourcePickerDialog.svelte";
  import { findLibrarySourceByPath, type LibrarySourceChoice } from "../components/library-source-picker.ts";
  import { desktopLocation } from "../desktop-location.ts";
  import { useLibraryCatalog, useTaskSourceNavigation } from "../library-catalog-context.ts";
  import { message } from "../locale.ts";
  import type { GenomeFile, Person } from "../library.ts";
  import { fileIssue } from "../routes/library/model.ts";
  import { sourcePath } from "../tools/context.ts";
  import { localPath } from "./operations.ts";
  import SourceSummary from "./SourceSummary.svelte";

  let {
    person,
    people,
    unassigned,
    input = $bindable(),
    accepts,
    acceptsFile,
    hint,
    label = "Made from",
    manualHref,
    regionLabel,
    unavailable,
    onSelectSource,
    children,
    caveat,
  }: {
    person?: Person;
    people?: readonly Person[];
    unassigned?: readonly GenomeFile[];
    input: string;
    accepts: (path: string) => boolean;
    acceptsFile?: (file: GenomeFile) => boolean;
    hint: string;
    label?: string;
    manualHref?: string;
    regionLabel: string;
    unavailable?: string;
    onSelectSource?: (choice: LibrarySourceChoice) => void;
    children?: Snippet;
    caveat?: string;
  } = $props();
  const labelId = $props.id();
  const { remote } = desktopLocation();
  const catalog = useLibraryCatalog();
  const taskNav = useTaskSourceNavigation();

  let pickerOpen = $state(false);
  let appliedUnassigned = "";

  const activePeople = $derived(people ?? catalog.people());
  const activeUnassigned = $derived(unassigned ?? catalog.unassigned());
  const hasLibraryEntries = $derived(activePeople.length > 0 || activeUnassigned.length > 0);
  const canPickFromLibrary = $derived(!remote() && hasLibraryEntries);
  const candidates = $derived(
    (person?.files ?? []).filter(
      (file) => file.path && localPath(file.path) && file.status === "ready" && accepts(file.path)
    )
  );
  const selected = $derived(candidates.find((file) => file.path === input));
  const matchedLibrarySource = $derived(
    !person && input.trim() ? findLibrarySourceByPath(activePeople, activeUnassigned, input) : undefined
  );

  function acceptsLibraryFile(file: GenomeFile) {
    if (acceptsFile) return acceptsFile(file);
    const path = sourcePath(file);
    return Boolean(path && localPath(path) && accepts(path));
  }

  function handleLibrarySelect(choice: LibrarySourceChoice) {
    if (onSelectSource) {
      onSelectSource(choice);
      return;
    }
    if (taskNav) {
      if (choice.person && person && choice.person.id === person.id) {
        input = choice.path;
      }
      taskNav.selectSource(choice);
      return;
    }
    input = choice.path;
  }

  $effect(() => {
    if (person) {
      appliedUnassigned = "";
      return;
    }
    const path = taskNav?.unassignedFilePath();
    if (path && path !== appliedUnassigned && localPath(path) && accepts(path)) {
      appliedUnassigned = path;
      if (untrack(() => input) !== path) input = path;
    }
  });
</script>

<section class="sheet sheet-pad guided-source-card" aria-label={regionLabel}>
  {#if unavailable}<p>{unavailable}</p>{/if}
  {#if person}
    <div class="guided-source-header">
      {#if selected}
        <SourceSummary {person} file={selected} {label} {caveat} />
      {:else}
        <div class="guided-source-person-empty">
          <Avatar {person} size={64} class="guided-source-avatar" />
          <strong>{person.name}</strong>
          {#if caveat}
            <TermLink mode="tooltip" term="depth" definition={caveat}>
              <Info size={16} aria-hidden="true" />
              <span class="visually-hidden">{message("next.coverage.meanDepth")}</span>
            </TermLink>
          {/if}
        </div>
      {/if}
      <div class="guided-source-actions">
        {#if canPickFromLibrary}
          <button
            type="button"
            class="ui-button guided-source-picker-btn"
            data-size="small"
            onclick={() => (pickerOpen = true)}
          >
            <Users size={16} aria-hidden="true" />
            {message("next.ui.guided.sourceField.change-person-or-file")}
          </button>
        {/if}
        {#if manualHref}<a class="ui-button" data-size="small" href={manualHref}>
            {message("next.ui.guided.sourceField.use-a-different-file")}
          </a>{/if}
      </div>
    </div>
    {#if !canPickFromLibrary && (candidates.length > 1 || (!selected && candidates.length))}
      <div class="guided-source-fallback">
        <fieldset class="guided-choices">
          <legend class="visually-hidden">{message("next.ui.guided.sourceField.assigned-files")}</legend>
          {#each candidates as file (file.id)}
            <label class="guided-choice">
              <input
                type="radio"
                name={`${labelId}-source`}
                value={file.path}
                checked={file === selected}
                onchange={() => {
                  if (file.path) input = file.path;
                }}
              />
              <span class="choice-copy">
                <strong>{file.tag} · {file.name}</strong>{#if fileIssue(file)}<small>{fileIssue(file)}</small>{/if}
              </span>
            </label>
          {/each}
        </fieldset>
      </div>
    {/if}
  {:else}
    {#if canPickFromLibrary}
      <div class="guided-source-library-bar">
        <button
          type="button"
          class="ui-button guided-source-picker-btn"
          data-kind={input.trim() ? undefined : "primary"}
          onclick={() => (pickerOpen = true)}
        >
          <Users size={16} aria-hidden="true" />
          {message("next.ui.guided.sourceField.choose-from-library")}
        </button>
        {#if matchedLibrarySource}
          <SourceSummary person={matchedLibrarySource.person} file={matchedLibrarySource.file} {label} {caveat} />
        {/if}
      </div>
    {:else if matchedLibrarySource}
      <div class="guided-source-library-bar">
        <SourceSummary person={matchedLibrarySource.person} file={matchedLibrarySource.file} {label} {caveat} />
      </div>
    {/if}
    <div class="guided-source">
      <label for={`${labelId}-path`}>{label}</label>
      {#if caveat && !matchedLibrarySource}
        <TermLink mode="tooltip" term="depth" definition={caveat}>
          <Info size={16} aria-hidden="true" />
          <span class="visually-hidden">{message("next.coverage.meanDepth")}</span>
        </TermLink>
      {/if}
      <input
        id={`${labelId}-path`}
        type="text"
        bind:value={input}
        placeholder={hint}
        spellcheck="false"
        autocomplete="off"
        aria-invalid={Boolean(input && (!localPath(input) || !accepts(input)))}
      />
    </div>
  {/if}
  {@render children?.()}
</section>

{#if canPickFromLibrary}
  <LibrarySourcePickerDialog
    bind:open={pickerOpen}
    people={activePeople}
    unassigned={activeUnassigned}
    accepts={acceptsLibraryFile}
    selectedPersonId={person?.id ?? matchedLibrarySource?.person?.id}
    selectedPath={input}
    onSelect={handleLibrarySelect}
  />
{/if}
