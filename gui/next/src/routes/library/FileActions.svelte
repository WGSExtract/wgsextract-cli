<script lang="ts">
  import { Ellipsis } from "@lucide/svelte";
  import type { GenomeFile, Person } from "../../library.ts";
  import { text } from "../../strings.ts";
  import FileMenuItems from "./FileMenuItems.svelte";
  import type { LibraryManage } from "./metadata-text.ts";

  let {
    files,
    label,
    person,
    manage,
    onManageError,
    review,
    unlist,
    toggleOrigin,
    moveFile,
  }: {
    files: GenomeFile[];
    label: string;
    person?: Person;
    manage?: LibraryManage;
    onManageError?: (message: string) => void;
    review?: (files: GenomeFile[]) => void;
    unlist: (file: GenomeFile) => void;
    toggleOrigin?: (file: GenomeFile) => void;
    moveFile?: (file: GenomeFile) => void;
  } = $props();
  let details: HTMLDetailsElement;

  function close() {
    details.open = false;
    details.querySelector("summary")?.focus();
  }
  function act(callback: () => void) {
    close();
    callback();
  }
  function dismiss(event: PointerEvent | KeyboardEvent) {
    if (!details?.open) return;
    if (event instanceof KeyboardEvent) {
      if (event.key !== "Escape") return;
      close();
    } else if (!details.contains(event.target as Node)) details.open = false;
  }
</script>

<svelte:window onpointerdown={dismiss} onkeydown={dismiss} />

<details class="file-overflow" bind:this={details}>
  <summary aria-label={text.fileActions(label)}><Ellipsis size={16} aria-hidden="true" /></summary>
  <div class="file-overflow-menu">
    <FileMenuItems
      {files}
      {person}
      {manage}
      {onManageError}
      {review}
      {unlist}
      {toggleOrigin}
      {moveFile}
      onAct={act}
      onDone={close}
    />
  </div>
</details>
