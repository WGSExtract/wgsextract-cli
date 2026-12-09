<script lang="ts">
  import { Download, Ellipsis, ExternalLink, Eye, FolderOpen } from "@lucide/svelte";
  import { desktopFetch } from "../desktop-api.ts";
  import { desktopLocation, desktopWebview } from "../desktop-location.ts";
  import { message } from "../locale.ts";
  import { text } from "../strings.ts";

  type Action = "view" | "download" | "open" | "reveal" | "viewer";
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
  } = $props();
  const { remote } = desktopLocation();
  const local = $derived(!remote());
  const nativeSave = $derived(local && desktopWebview());
  const actions = $derived<Action[]>([
    ...(local && nativeOpen && (openFirst || nativeSave) ? (["open"] as const) : []),
    ...(nativeSave && !nativeOpen && reveal ? (["reveal"] as const) : []),
    ...(read || (viewable && !nativeSave) ? (["view"] as const) : []),
    "download",
    ...(local && nativeOpen && !openFirst && !nativeSave ? (["open"] as const) : []),
    ...(local && reveal && (!nativeSave || nativeOpen) ? (["reveal"] as const) : []),
    ...(local && viewer ? (["viewer"] as const) : []),
  ]);
  const icons = { view: Eye, download: Download, open: ExternalLink, reveal: FolderOpen, viewer: Eye };
  const labels = {
    view: "next.files.view",
    download: "next.files.download",
    open: "next.files.open",
    reveal: "next.ui.jobs.resultFiles.show-in-folder",
    viewer: "next.access.viewer.title",
  } as const;
  const label = (action: Action) => (action === "download" ? downloadLabel : undefined) ?? message(labels[action]);
  let details = $state<HTMLDetailsElement>();
  let primary = $state<HTMLButtonElement>();
  let working = $state(false);
  let error = $state(false);
  let conflict = $state(false);

  function dismiss(event: KeyboardEvent | PointerEvent) {
    if (!details?.open) return;
    if (event instanceof KeyboardEvent) {
      if (event.key !== "Escape") return;
      details.open = false;
      details.querySelector("summary")?.focus();
    } else if (event.target instanceof Node && !details.contains(event.target)) details.open = false;
  }

  async function act(action: Action, opener: HTMLButtonElement, file = { name, target }) {
    if (working || (!local && (action === "open" || action === "reveal" || action === "viewer"))) return;
    if (details?.open) {
      details.open = false;
      details.querySelector("summary")?.focus();
    }
    error = conflict = false;
    if (action === "viewer") return viewer?.(primary ?? opener);
    if (action === "view" && read) return read(primary ?? opener);
    const save = action === "download" && nativeSave;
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
        if (save && response.status === 409) {
          const body: unknown = await response.json().catch(() => undefined);
          conflict =
            typeof body === "object" && body !== null && "code" in body && body.code === "save_destination_not_file";
        }
        throw new Error("File action failed");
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
      data-kind="primary"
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
  {#if actions.length > 1 || extra.length}
    <details class="file-overflow" bind:this={details}>
      <summary aria-label={text.fileActions(name)}><Ellipsis size={16} aria-hidden="true" /></summary>
      <div class="file-overflow-menu">
        {#each actions.slice(1) as action (action)}
          <button
            type="button"
            class="ui-button"
            data-size="small"
            disabled={working}
            onclick={(event) => void act(action, event.currentTarget)}
          >
            {label(action)}
          </button>
        {/each}
        {#each extra as file (file.target)}
          <button
            type="button"
            class="ui-button"
            data-size="small"
            disabled={working}
            onclick={(event) => void act("download", event.currentTarget, file)}
          >
            {message("next.files.namedAction", { action: message(labels.download), name: file.name })}
          </button>
        {/each}
      </div>
    </details>
  {/if}
  {#if error}<small role="alert">
      {message(conflict ? "next.files.saveNotAFile" : "next.files.actionFailed")}
    </small>{/if}
</span>

<style>
  .artifact-actions {
    display: inline-flex;
    align-items: center;
    gap: var(--sp-1);
    flex-wrap: wrap;
  }
</style>
