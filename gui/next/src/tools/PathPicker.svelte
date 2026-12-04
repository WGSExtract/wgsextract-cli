<script lang="ts">
  import { tick } from "svelte";
  import { Folder, FolderOpen, File, ArrowLeft } from "@lucide/svelte";
  import type { Location } from "../library-edit.ts";
  import { ApiError, browsePicker, type PickerEntry } from "./api.ts";
  import { readReferences } from "../references/api.ts";

  let { label, mode, disabled, reference = false, formats, choose }: {
    label: string; mode: "file" | "folder" | "file-or-folder" | "output"; disabled: boolean;
    reference?: boolean; formats: readonly string[]; choose: (path: string) => void;
  } = $props();
  let dialog: HTMLDialogElement;
  let active: AbortController | undefined;
  let trail = $state<PickerEntry[]>([]);
  let listing = $state<Awaited<ReturnType<typeof browsePicker>>>();
  let refs = $state<Array<{ path: string; label: string }>>([]);
  let panel = $state<"browse" | "references">("browse");
  let pending = $state(false);
  let error = $state("");
  let name = $state("");
  const entries = $derived((listing?.entries ?? []).filter(({ kind, name }) => kind === "directory"
    || ((mode === "file" || mode === "file-or-folder") && (reference ? /\.(?:fa|fasta|fna)(?:\.gz)?$/i.test(name)
      : !formats.length || formats.includes(kind.toUpperCase())))));
  const validName = $derived(Boolean(name.trim()) && name !== "." && name !== ".." && !/[\\/:*?"<>|\p{Cc}]/u.test(name));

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
    try { listing = await browsePicker(target, request.signal); }
    catch (e) {
      if (!request.signal.aborted) error = e instanceof ApiError && e.status === 403
        ? "That folder is no longer allowed. Go back and choose another folder."
        : "Could not browse this folder. Browsing requires the installed app and an allowed folder.";
    } finally { if (!request.signal.aborted) pending = false; }
  }

  async function installed() {
    const request = begin();
    refs = [];
    try {
      const { status, listing } = await readReferences(request.signal);
      const catalog = new Map(listing.genomes.map((item) => [item.file, item]));
      refs = status.genomes.flatMap((item) => {
        const path = "path" in item && typeof item.path === "string" ? item.path : undefined;
        const build = catalog.get(item.name)?.build;
        return path ? [{ path, label: `${item.name}${build ? ` · ${build}` : ""}${item.configured ? " · Default" : ""}` }] : [];
      });
    } catch { if (!request.signal.aborted) error = "Could not read the installed references."; }
    finally { if (!request.signal.aborted) pending = false; }
  }

  function changePanel(next: typeof panel) {
    panel = next;
    if (next === "references") void installed();
    else void load(trail);
  }

  function open() {
    trail = [];
    name = "";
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

  function useFolder(folder: string) {
    const separator = folder.includes("\\") && !folder.includes("/") ? "\\" : "/";
    select(mode === "output" ? `${folder}${folder.endsWith(separator) ? "" : separator}${name}` : folder);
  }
</script>

<button type="button" class="tool-button" {disabled} onclick={open} aria-label={`${reference ? "Choose" : "Browse for"} ${label}`}>
  <FolderOpen size={16} aria-hidden="true" />{reference ? "Choose" : "Browse"}
</button>
<dialog bind:this={dialog} onclose={dismiss} aria-label={`Choose ${label.toLowerCase()}`}>
  <header><h3>Choose {label.toLowerCase()}</h3><button type="button" class="tool-button" onclick={() => dialog.close()}>Cancel</button></header>
  {#if reference}
    <div class="picker-tabs" aria-label="Reference source">
      <button type="button" class="tool-button" aria-pressed={panel === "references"} onclick={() => changePanel("references")}>Installed references</button>
      <button type="button" class="tool-button" aria-pressed={panel === "browse"} onclick={() => changePanel("browse")}>Allowed folders</button>
    </div>
  {/if}
  {#if panel === "browse"}
    <div class="location">
      {#if trail.length}
        <button type="button" class="tool-button parent" onclick={() => load(trail.slice(0, -1))}><ArrowLeft size={15} aria-hidden="true" /> Up</button>
        <span>{trail.map(({ name }) => name).join(" / ")}</span>
      {:else}
        <strong>Allowed folders</strong>
      {/if}
    </div>
  {/if}
  {#if pending}<p role="status">Reading local {panel === "references" ? "references" : "folders"}…</p>
  {:else if error}<p role="alert">{error}</p>
  {:else if panel === "references"}
    {#if refs.length}
      <ul>{#each refs as ref (ref.path)}<li><button type="button" class="entry" onclick={() => select(ref.path)}>{ref.label}</button></li>{/each}</ul>
    {:else}<p>No local references were reported. Browse an allowed folder or review <a href="#references" onclick={() => dialog.close()}>Reference data</a>.</p>{/if}
  {:else}
    {#if entries.length}
      <ul>
        {#each entries as entry (`${entry.root}/${entry.path}`)}
          <li><button type="button" class="entry" onclick={() => entry.kind === "directory" ? descend(entry) : select(entry.absolute)}>
            {#if entry.kind === "directory"}<Folder size={16} aria-hidden="true" />{:else}<File size={16} aria-hidden="true" />{/if}
            {entry.name}
          </button></li>
        {/each}
      </ul>
    {:else}
      <p>{trail.length ? "No matching files listed. You can enter the absolute path instead." : "No folders have been allowed on this server."}</p>
    {/if}
    {#if listing?.truncated}<p>Only part of this folder was listed. Choose a narrower folder or enter the path.</p>{/if}
    {#if listing?.folder && mode !== "file"}
      <div class="destination">
        {#if mode === "output"}<label>File name <input class="tool-input" bind:value={name} /></label>{/if}
        <button type="button" class="primary" disabled={mode === "output" && !validName}
          onclick={() => listing?.folder && useFolder(listing.folder)}>{mode === "output" ? "Use this file name" : "Use this folder"}</button>
      </div>
    {/if}
  {/if}
</dialog>

<style>
  dialog { width: min(490px, calc(100vw - 28px)); max-height: 85dvh; padding: 18px; color: var(--c-text); background: var(--c-surface); border: 1px solid var(--c-border-strong); border-radius: var(--v2-r-lg); }
  dialog::backdrop { background: rgb(17 26 46 / .48); }
  header, .picker-tabs, .location, .destination { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
  header { justify-content: space-between; margin-bottom: 12px; }
  h3 { margin: 0; }
  .picker-tabs, .location { margin-bottom: 10px; }
  [aria-pressed="true"] { color: var(--c-primary-soft-text); background: var(--c-primary-soft); }
  .location span { overflow-wrap: anywhere; }
  ul { margin: 0; padding: 0; max-height: 43dvh; overflow: auto; list-style: none; }
  li + li { border-top: 1px solid var(--c-border); }
  .entry { display: flex; align-items: center; text-align: start; gap: 8px; width: 100%; padding: 8px; color: inherit; background: transparent; border: 0; overflow-wrap: anywhere; }
  .entry:hover { background: var(--c-surface-2); }
  .entry:focus-visible { outline-offset: -2px; }
  .destination { justify-content: flex-end; margin-top: 12px; }
</style>
