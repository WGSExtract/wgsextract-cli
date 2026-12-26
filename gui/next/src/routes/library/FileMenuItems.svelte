<script lang="ts">
  import type { GenomeFile, Person } from "../../library.ts";
  import { message } from "../../locale.ts";
  import { text } from "../../strings.ts";
  import FileMetadataMenu from "./FileMetadataMenu.svelte";
  import type { LibraryManage } from "./metadata-text.ts";
  import { fileIssue, isGeneratedFile, sourceFolder } from "./model.ts";

  let {
    files,
    person,
    manage,
    onManageError,
    review,
    unlist,
    toggleOrigin,
    moveFile,
    onAct,
    onDone,
  }: {
    files: GenomeFile[];
    person?: Person;
    manage?: LibraryManage;
    onManageError?: (message: string) => void;
    review?: (files: GenomeFile[]) => void;
    unlist: (file: GenomeFile) => void;
    toggleOrigin?: (file: GenomeFile) => void;
    moveFile?: (file: GenomeFile) => void;
    onAct: (callback: () => void) => void;
    onDone: () => void;
  } = $props();
  const fixes = $derived(files.filter(fileIssue));
</script>

{#if person && manage}
  <FileMetadataMenu {person} {files} {manage} {onDone} onError={onManageError} />
{/if}
{#if review && fixes.length}<button type="button" onclick={() => onAct(() => review?.(fixes))}>
    {text.reviewFix}
  </button>{/if}
{#each files as file (file.id)}
  {#if toggleOrigin && !(person && manage)}
    {@const originLabel = isGeneratedFile(file)
      ? message("next.files.markLabOriginal")
      : message("next.files.markGenerated")}
    <button type="button" onclick={() => onAct(() => toggleOrigin(file))}>
      {files.length > 1 ? `${originLabel} (${file.name})` : originLabel}
    </button>
  {/if}
  {#if moveFile}
    {@const moveLabel = message("next.files.movePerson")}
    <button type="button" onclick={() => onAct(() => moveFile(file))}>
      {files.length > 1 ? `${moveLabel} (${file.name})` : moveLabel}
    </button>
  {/if}
  <button
    type="button"
    class="file-overflow-danger"
    title={message("next.shell.unlistFileTooltip")}
    aria-label={text.unlistNamed(file.name, sourceFolder(file))}
    onclick={() => onAct(() => unlist(file))}
  >
    {files.length > 1 ? text.unlistNamed(file.name) : text.unlistFileFlow}
  </button>
{/each}
