<script lang="ts">
  import { Ellipsis } from "@lucide/svelte";
  import type { GenomeFile, Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import FileMetadataMenu from "./FileMetadataMenu.svelte";
  import type { LibraryManage } from "./metadata-text.ts";
  import { fileIssue, sourceFolder } from "./model.ts";

  let {
    files,
    label,
    person,
    manage,
    onManageError,
    review,
    unlist,
  }: {
    files: GenomeFile[];
    label: string;
    person?: Person;
    manage?: LibraryManage;
    onManageError?: (message: string) => void;
    review: (files: GenomeFile[]) => void;
    unlist: (file: GenomeFile) => void;
  } = $props();
  const fixes = $derived(files.filter(fileIssue));
  let details: HTMLDetailsElement;

  function act(callback: () => void) {
    details.open = false;
    details.querySelector("summary")?.focus();
    callback();
  }
  function dismiss(event: PointerEvent | KeyboardEvent) {
    if (!details?.open) return;
    if (event instanceof KeyboardEvent) {
      if (event.key !== "Escape") return;
      details.open = false;
      details.querySelector("summary")?.focus();
    } else if (!details.contains(event.target as Node)) details.open = false;
  }
</script>

<svelte:window onpointerdown={dismiss} onkeydown={dismiss} />

<details class="file-overflow" bind:this={details}>
  <summary aria-label={text.fileActions(label)}><Ellipsis size={15} aria-hidden="true" /></summary>
  <div class="file-overflow-menu">
    {#if person && manage}
      <FileMetadataMenu
        {person}
        {files}
        {manage}
        onDone={() => {
          details.open = false;
          details.querySelector("summary")?.focus();
        }}
        onError={onManageError}
      />
    {/if}
    {#if fixes.length}<button type="button" onclick={() => act(() => review(fixes))}>{text.reviewFix}</button>{/if}
    {#each files as file (file.id)}
      <button
        type="button"
        aria-label={text.unlistNamed(file.name, sourceFolder(file))}
        onclick={() => act(() => unlist(file))}
      >
        {files.length > 1 ? text.unlistNamed(file.name) : text.unlistFileFlow}
      </button>
    {/each}
  </div>
</details>
