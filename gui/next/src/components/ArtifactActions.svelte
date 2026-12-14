<script lang="ts">
  import { Download, Ellipsis, ExternalLink, Eye, FolderOpen } from "@lucide/svelte";
  import { tick, type Snippet } from "svelte";
  import PathPicker from "../tools/PathPicker.svelte";
  import type { Location } from "../library-edit.ts";
  import { isRecord } from "../json.ts";
  import { desktopFetch } from "../desktop-api.ts";
  import { desktopLocation, desktopWebview } from "../desktop-location.ts";
  import { message } from "../locale.ts";
  import { text } from "../strings.ts";

  type Action = "view" | "download" | "open" | "reveal" | "viewer" | "save";
  let {
    name,
    target,
    viewable,
    nativeOpen = true,
    openFirst = true,
    reveal = true,
    read,
    viewer,
    extra = [],
    downloadLabel,
    buttonKind = "primary",
    menuLabel,
    extraMenu,
  }: {
    name: string;
    target: string;
    viewable: boolean;
    nativeOpen?: boolean;
    openFirst?: boolean;
    reveal?: boolean;
    read?: (opener: HTMLButtonElement) => void;
    viewer?: (opener: HTMLButtonElement) => void;
    extra?: { name: string; target: string }[];
    downloadLabel?: string;
    buttonKind?: "primary" | "default";
    menuLabel?: string;
    extraMenu?: Snippet<[close: () => void]>;
  } = $props();
  const { remote, installed } = desktopLocation();
  const local = $derived(!remote());
  const nativeSave = $derived(local && desktopWebview());
  const actions = $derived<Action[]>([
    ...(local && nativeOpen && (openFirst || nativeSave) ? (["open"] as const) : []),
    ...(nativeSave && !nativeOpen && reveal ? (["reveal"] as const) : []),
    ...(read || (viewable && !nativeSave) ? (["view"] as const) : []),
    "download",
    ...(installed && local && !nativeSave ? (["save"] as const) : []),
    ...(local && nativeOpen && !openFirst && !nativeSave ? (["open"] as const) : []),
    ...(local && reveal && (!nativeSave || nativeOpen) ? (["reveal"] as const) : []),
    ...(local && viewer ? (["viewer"] as const) : []),
  ]);
  const icons = { view: Eye, download: Download, open: ExternalLink, reveal: FolderOpen, viewer: Eye, save: Download };
  const labels = {
    view: "next.files.view",
    download: "next.files.download",
    open: "next.files.open",
    reveal: "next.ui.jobs.resultFiles.show-in-folder",
    viewer: "next.access.viewer.title",
    save: "next.files.saveAs",
  } as const;
  const label = (action: Action) => (action === "download" ? downloadLabel : undefined) ?? message(labels[action]);
  let details = $state<HTMLDetailsElement>();
  let primary = $state<HTMLButtonElement>();
  let working = $state(false);
  let error = $state(false);
  let conflict = $state<"save_destination_not_file" | "save_destination_exists">();
  let savePicker = $state<{ open: (filename?: string) => void }>();
  let saveFile = $state<{ name: string; target: string }>();

  async function saveToFolder(output: { folder: Location; filename: string }) {
    if (!saveFile || !local || working) return;
    working = true;
    try {
      const response = await desktopFetch(`/api/next/files/${saveFile.target}/save`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(output),
      });
      if (!response.ok) await saveProblem(response);
      await response.body?.cancel();
    } catch {
      error = true;
    } finally {
      working = false;
    }
  }

  async function saveProblem(response: Response) {
    const body: unknown = await response.json().catch(() => undefined);
    if (isRecord(body) && (body.code === "save_destination_not_file" || body.code === "save_destination_exists")) {
      conflict = body.code;
    }
    throw new Error("File save failed");
  }

  function closeMenu() {
    if (!details?.open) return;
    details.open = false;
    details.querySelector("summary")?.focus();
  }

  function dismiss(event: KeyboardEvent | PointerEvent) {
    if (!details?.open) return;
    if (event instanceof KeyboardEvent) {
      if (event.key !== "Escape") return;
      closeMenu();
    } else if (event.target instanceof Node && !details.contains(event.target)) details.open = false;
  }

  async function act(action: Action, opener: HTMLButtonElement, file = { name, target }) {
    if (working || (!local && (action === "open" || action === "reveal" || action === "viewer" || action === "save")))
      return;
    if (details?.open) {
      details.open = false;
      details.querySelector("summary")?.focus();
    }
    error = false;
    conflict = undefined;
    if (action === "viewer") return viewer?.(primary ?? opener);
    if (action === "view" && read) return read(primary ?? opener);
    const save = action === "save" || (action === "download" && nativeSave);
    // Reserve the tab during the user gesture, then navigate after the authenticated request grants access.
    const tab = action === "view" ? window.open("about:blank", "_blank") : null;
    if (action === "view" && !tab) {
      error = true;
      return;
    }
    if (tab) tab.opener = null;
    working = true;
    try {
      const href = `/api/next/files/${file.target}/${save ? "save" : action}` as const;
      const response = await desktopFetch(href, { method: "POST", headers: { "content-type": "application/json" } });
      if (!response.ok) {
        if (save && response.status === 409) await saveProblem(response);
        throw new Error("File action failed");
      }
      if (save) {
        const body: unknown = await response.json();
        if (!isRecord(body) || body.picker !== "browse" || typeof body.filename !== "string") return;
        saveFile = file;
        await tick();
        savePicker?.open(body.filename);
        return;
      }
      if (tab) tab.location.replace(href);
      else if (action === "download" && !save) {
        const anchor = document.createElement("a");
        anchor.href = href;
        anchor.download = file.name;
        document.body.append(anchor);
        anchor.click();
        anchor.remove();
      }
      await response.body?.cancel();
    } catch {
      tab?.close();
      error = true;
    } finally {
      working = false;
    }
  }
</script>

<svelte:window onpointerdown={dismiss} onkeydown={dismiss} />

<span class="artifact-actions" aria-busy={working}>
  {#if actions[0]}
    {@const action = actions[0]}
    {@const Icon = icons[action]}
    <button
      bind:this={primary}
      type="button"
      class="ui-button"
      data-kind={buttonKind === "primary" ? "primary" : undefined}
      data-size="small"
      disabled={working}
      aria-label={downloadLabel && action === "download"
        ? downloadLabel
        : message("next.files.namedAction", { action: label(action), name })}
      onclick={(event) => void act(action, event.currentTarget)}
    >
      <Icon size={16} aria-hidden="true" />{label(action)}
    </button>
  {/if}
  {#if actions.length > 1 || extra.length || extraMenu}
    <details class="file-overflow" bind:this={details}>
      <summary aria-label={menuLabel ?? text.fileActions(name)}><Ellipsis size={16} aria-hidden="true" /></summary>
      <div class="file-overflow-menu">
        {#each actions.slice(1) as action (action)}
          <button type="button" disabled={working} onclick={(event) => void act(action, event.currentTarget)}>
            {label(action)}
          </button>
        {/each}
        {#each extra as file (file.target)}
          <button type="button" disabled={working} onclick={(event) => void act("download", event.currentTarget, file)}>
            {message("next.files.namedAction", { action: message(labels.download), name: file.name })}
          </button>
        {/each}
        {#if (actions.length > 1 || extra.length) && extraMenu}
          <hr class="file-overflow-sep" />
        {/if}
        {#if extraMenu}
          {@render extraMenu(closeMenu)}
        {/if}
      </div>
    </details>
  {/if}
  {#if error}<small role="alert">
      {message(
        conflict === "save_destination_exists"
          ? "next.files.saveExists"
          : conflict
            ? "next.files.saveNotAFile"
            : "next.files.actionFailed"
      )}
    </small>{/if}
</span>

{#if saveFile}
  <PathPicker
    bind:this={savePicker}
    label={saveFile.name}
    showButton={false}
    mode="output"
    disabled={working}
    formats={[]}
    choose={(_path: string, output?: { folder: Location; filename: string }) => {
      if (output) void saveToFolder(output);
    }}
  />
{/if}

<style>
  .artifact-actions {
    display: inline-flex;
    align-items: center;
    gap: var(--sp-1);
    flex-wrap: wrap;
  }
</style>
