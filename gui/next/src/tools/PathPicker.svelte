<script lang="ts">
  import { desktopLocation } from "../desktop-location.ts";
  const { remote } = desktopLocation();
  import { message } from "../locale.ts";
  import { tick } from "svelte";
  import { Folder, FolderOpen, File, ArrowLeft, Users } from "@lucide/svelte";
  import LibrarySourcePickerDialog from "../components/LibrarySourcePickerDialog.svelte";
  import type { LibrarySourceChoice } from "../components/library-source-picker.ts";
  import type { GenomeFile } from "../library.ts";
  import { useLibraryCatalog } from "../library-catalog-context.ts";
  import type { Location } from "../library-edit.ts";
  import AllowFolderShortcut from "../settings/AllowFolderShortcut.svelte";
  import { ApiError, browsePicker, type PickerEntry } from "./api.ts";
  import { sourcePath } from "./context.ts";
  import { installedReferences } from "./installed-references.ts";

  let {
    label,
    buttonText,
    showButton = true,
    allowLibrary = true,
    selectedPath,
    mode,
    disabled,
    reference = false,
    formats,
    matchesPath,
    choose,
    onChooseLibrary,
  }: {
    label: string;
    mode: "file" | "folder" | "file-or-folder" | "output";
    disabled: boolean;
    reference?: boolean;
    buttonText?: string;
    showButton?: boolean;
    allowLibrary?: boolean;
    selectedPath?: string;
    formats: readonly string[];
    matchesPath?: (path: string) => boolean;
    choose: (path: string, output?: { folder: Location; filename: string }) => void;
    onChooseLibrary?: (choice: LibrarySourceChoice) => void;
  } = $props();
  const catalog = useLibraryCatalog();
  let libraryOpen = $state(false);
  let dialog: HTMLDialogElement;
  let active: AbortController | undefined;
  let trail = $state<PickerEntry[]>([]);
  let listing = $state<Awaited<ReturnType<typeof browsePicker>>>();
  let refs = $state<Array<{ path: string; label: string }>>([]);
  let panel = $state<"browse" | "references">("browse");
  let pending = $state(false);
  let error = $state("");
  let name = $state("");
  let openCount = $state(0);
  const browseKinds = ["BAM", "CRAM", "VCF", "GVCF", "FASTQ", "RAW", "CFASTA"];
  const browseFiles = $derived(
    !reference && (mode === "file" || mode === "file-or-folder")
      ? formats.filter((format) => browseKinds.includes(format))
      : []
  );
  const selectFolder = $derived(mode === "folder" || mode === "file-or-folder");
  const enterName = $derived(
    mode === "output" ||
      ((mode === "file" || mode === "file-or-folder") && (!browseFiles.length || browseFiles.length < formats.length))
  );
  const entries = $derived(
    (listing?.entries ?? []).filter(
      ({ kind, absolute }) =>
        kind === "directory" || (browseFiles.includes(kind.toUpperCase()) && (!matchesPath || matchesPath(absolute)))
    )
  );
  const validName = $derived(
    Boolean(name.trim()) && name !== "." && name !== ".." && !/[\\/:*?"<>|\p{Cc}]/u.test(name)
  );

  const acceptedFormats = $derived(new Set(formats.map((format) => format.toUpperCase())));
  const hasLibraryFilter = $derived(acceptedFormats.size > 0 || Boolean(matchesPath));
  const canPickFromLibrary = $derived(
    showButton &&
      allowLibrary &&
      !remote() &&
      !reference &&
      hasLibraryFilter &&
      (mode === "file" || mode === "file-or-folder") &&
      (catalog.people().length > 0 || catalog.unassigned().length > 0)
  );
  const showBrowseButton = $derived(showButton && !remote());

  function acceptsLibraryFile(file: GenomeFile) {
    const path = sourcePath(file);
    if (!path) return false;
    if (acceptedFormats.size > 0 && !acceptedFormats.has(file.tag.toUpperCase())) return false;
    return !matchesPath || matchesPath(path);
  }

  function handleLibrarySelect(choice: LibrarySourceChoice) {
    if (onChooseLibrary) onChooseLibrary(choice);
    else choose(choice.path);
  }

  $effect(() => () => active?.abort());

  function begin() {
    active?.abort();
    active = new AbortController();
    pending = true;
    error = "";
    return active;
  }

  async function load(next: PickerEntry[]) {
    const request = begin();
    trail = next;
    listing = undefined;
    const target: Location | undefined = next.at(-1);
    try {
      listing = await browsePicker(target, request.signal, mode === "output");
    } catch (e) {
      if (!request.signal.aborted)
        error =
          e instanceof ApiError && e.status === 403
            ? message("next.ui.tools.pathPicker.folder-not-allowed")
            : message("next.ui.tools.pathPicker.could-not-browse");
    } finally {
      if (!request.signal.aborted) pending = false;
    }
  }

  async function installed() {
    const request = begin();
    refs = [];
    try {
      const references = await installedReferences(request.signal);
      if (!request.signal.aborted) refs = references;
    } catch {
      if (!request.signal.aborted) error = message("next.ui.tools.pathPicker.could-not-read-references");
    } finally {
      if (!request.signal.aborted) pending = false;
    }
  }

  function changePanel(next: typeof panel) {
    panel = next;
    if (next === "references") void installed();
    else void load(trail);
  }

  export function open(filename = "") {
    openCount += 1;
    trail = [];
    name = filename;
    dialog.showModal();
    changePanel(reference ? "references" : "browse");
  }

  async function descend(entry: PickerEntry) {
    await load([...trail, entry]);
    await tick();
    if (dialog.open) dialog.querySelector<HTMLButtonElement>(".parent")?.focus();
  }

  function dismiss() {
    active?.abort();
  }

  function select(path: string) {
    choose(path);
    dialog.close();
  }

  function useFilename(folder: string) {
    const separator = folder.includes("\\") && !folder.includes("/") ? "\\" : "/";
    const location = trail.at(-1);
    if (!location) return;
    const { root, path } = location;
    choose(`${folder}${folder.endsWith(separator) ? "" : separator}${name}`, {
      folder: { root, path },
      filename: name,
    });
    dialog.close();
  }
</script>

{#if canPickFromLibrary || showBrowseButton}
  <span class="path-picker-actions">
    {#if canPickFromLibrary}
      <button
        type="button"
        class="ui-button"
        {disabled}
        onclick={() => (libraryOpen = true)}
        aria-label={message("next.ui.tools.pathPicker.from-library-for", { field: label })}
      >
        <Users size={16} aria-hidden="true" />{message("next.ui.tools.pathPicker.from-library")}
      </button>
    {/if}
    {#if showBrowseButton}<button
        type="button"
        class="ui-button"
        {disabled}
        onclick={() => open()}
        aria-label={buttonText ??
          (reference
            ? message("next.ui.tools.pathPicker.choose-value1", { value1: label })
            : message("next.ui.tools.pathPicker.browse-for", { field: label }))}
      >
        <FolderOpen size={16} aria-hidden="true" />{buttonText ??
          (reference ? message("next.ui.tools.pathPicker.choose") : message("next.ui.tools.pathPicker.browse"))}
      </button>
    {/if}
  </span>
{/if}
{#if canPickFromLibrary}
  <LibrarySourcePickerDialog
    bind:open={libraryOpen}
    accepts={acceptsLibraryFile}
    allowNeedsFix
    {selectedPath}
    title={message("next.ui.tools.pathPicker.choose-value1", { value1: label.toLowerCase() })}
    onSelect={handleLibrarySelect}
    onBrowseDisk={!remote() ? () => open() : undefined}
  />
{/if}
<dialog
  bind:this={dialog}
  onclose={dismiss}
  aria-label={message("next.ui.tools.pathPicker.choose-value1", { value1: label.toLowerCase() })}
>
  <header>
    <h3>{message("next.ui.tools.pathPicker.choose")} {label.toLowerCase()}</h3>
    <button type="button" class="ui-button" onclick={() => dialog.close()}>
      {message("next.ui.tools.pathPicker.cancel")}
    </button>
  </header>
  {#if reference}
    <div class="picker-tabs" aria-label={message("next.ui.tools.pathPicker.reference-source")}>
      <button
        type="button"
        class="ui-button"
        aria-pressed={panel === "references"}
        onclick={() => changePanel("references")}
      >
        {message("next.ui.tools.pathPicker.installed-references")}
      </button>
      <button type="button" class="ui-button" aria-pressed={panel === "browse"} onclick={() => changePanel("browse")}>
        {message("next.ui.tools.pathPicker.allowed-folders")}
      </button>
    </div>
  {/if}
  {#if panel === "browse"}
    <div class="location">
      {#if trail.length}
        <button type="button" class="ui-button parent" data-size="small" onclick={() => load(trail.slice(0, -1))}>
          <ArrowLeft size={16} aria-hidden="true" />
          {message("next.ui.tools.pathPicker.up")}
        </button>
        <span>{trail.map(({ name }) => name).join(" / ")}</span>
      {:else}
        <strong>{message("next.ui.tools.pathPicker.allowed-folders")}</strong>
      {/if}
    </div>
  {/if}
  {#if pending}<p role="status">
      {message("next.ui.tools.pathPicker.reading-local")}
      {panel === "references"
        ? message("next.ui.tools.pathPicker.references")
        : message("next.ui.tools.pathPicker.folders")}…
    </p>
  {:else if error}<p role="alert">{error}</p>
  {:else if panel === "references"}
    {#if refs.length}
      <ul>
        {#each refs as ref (ref.path)}<li>
            <button type="button" class="entry" onclick={() => select(ref.path)}>{ref.label}</button>
          </li>{/each}
      </ul>
    {:else}<p>
        {message("next.ui.tools.pathPicker.no-local-references-were-reported-browse")}
        <a href="/next/references/genomes" onclick={() => dialog.close()}>
          {message("next.ui.tools.pathPicker.reference-data")}
        </a>.
      </p>{/if}
  {:else}
    {#if entries.length}
      <ul>
        {#each entries as entry (`${entry.root}/${entry.path}`)}
          <li>
            <button
              type="button"
              class="entry"
              onclick={() => (entry.kind === "directory" ? descend(entry) : select(entry.absolute))}
            >
              {#if entry.kind === "directory"}<Folder size={16} aria-hidden="true" />{:else}<File
                  size={16}
                  aria-hidden="true"
                />{/if}
              {entry.name}
            </button>
          </li>
        {/each}
      </ul>
    {:else if !trail.length}
      <p>{message("next.ui.tools.pathPicker.no-folders-have-been-allowed-on")}</p>
    {:else if browseFiles.length}
      <p>{message("next.ui.tools.pathPicker.no-compatible-genome-files-were-listed")}</p>
    {/if}
    {#if listing?.truncated}<p>{message("next.ui.tools.pathPicker.only-part-of-this-folder-was")}</p>{/if}
    {#if listing?.folder && enterName}
      {#if mode !== "output"}<p>
          {message("next.ui.tools.pathPicker.enter-the-file-name-in-this")}
        </p>{/if}
      <div class="destination">
        <label>{message("next.ui.tools.pathPicker.file-name")} <input class="tool-input" bind:value={name} /></label>
        <button
          type="button"
          class="ui-button"
          data-kind="primary"
          disabled={!validName}
          onclick={() => listing?.folder && useFilename(listing.folder)}
        >
          {message("next.ui.tools.pathPicker.use-this-file-name")}
        </button>
      </div>
    {/if}
    {#if listing?.folder && selectFolder}
      <div class="destination">
        <button
          type="button"
          class="ui-button"
          data-kind={enterName ? undefined : "primary"}
          onclick={() => listing?.folder && select(listing.folder)}
        >
          {message("next.ui.tools.pathPicker.use-this-folder")}
        </button>
      </div>
    {/if}
  {/if}
  {#if panel === "browse"}
    {#key openCount}
      <AllowFolderShortcut disabled={pending} onAllowed={() => load([])} />
    {/key}
  {/if}
</dialog>

<style>
  .path-picker-actions {
    display: inline-flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }
  dialog {
    width: min(490px, calc(100vw - 28px));
    max-block-size: min(85dvh, calc(100dvh - var(--dev-build-bar-height, 0px) - 32px));
    padding: 18px;
    color: var(--c-text);
    background: var(--c-surface);
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r-lg);
  }
  dialog::backdrop {
    background: rgb(17 26 46 / 0.48);
  }
  header,
  .picker-tabs,
  .location,
  .destination {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
  }
  header {
    justify-content: space-between;
    margin-bottom: 12px;
  }
  h3 {
    margin: 0;
  }
  .picker-tabs,
  .location {
    margin-bottom: 10px;
  }
  [aria-pressed="true"] {
    color: var(--c-primary-soft-text);
    background: var(--c-primary-soft);
  }
  .location span {
    overflow-wrap: anywhere;
  }
  ul {
    margin: 0;
    padding: 0;
    max-height: 43dvh;
    overflow: auto;
    list-style: none;
  }
  li + li {
    border-top: 1px solid var(--c-border);
  }
  .entry {
    display: flex;
    align-items: center;
    text-align: start;
    gap: 8px;
    width: 100%;
    padding: 8px;
    color: inherit;
    background: transparent;
    border: 0;
    overflow-wrap: anywhere;
  }
  .entry:hover {
    background: var(--c-surface-2);
  }
  .entry:focus-visible {
    outline-offset: -2px;
  }
  .destination {
    justify-content: flex-end;
    margin-top: 12px;
  }
</style>
