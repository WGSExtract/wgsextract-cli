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
  const { remote, phone } = desktopLocation();
  const phoneSession = $derived(phone?.());
  const local = $derived(!remote());
  const nativeSave = $derived(local && desktopWebview());
  const canView = $derived(!phoneSession || phoneSession.permissions.viewResults);
  const canDownload = $derived(!phoneSession || phoneSession.permissions.downloadResults);
  const actions = $derived<Action[]>([
    ...(local && nativeOpen && (openFirst || nativeSave) ? (["open"] as const) : []),
    ...(nativeSave && !nativeOpen && reveal ? (["reveal"] as const) : []),
    ...(canView && (read || (viewable && !nativeSave)) ? (["view"] as const) : []),
    ...(canDownload ? (["download"] as const) : []),
    ...(local && nativeOpen && !openFirst && !nativeSave ? (["open"] as const) : []),
    ...(local && reveal && (!nativeSave || nativeOpen) ? (["reveal"] as const) : []),
    ...(local && viewer ? (["viewer"] as const) : []),
  ]);
  const extraDownloads = $derived(canDownload ? extra : []);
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
  let errorMessage = $state("");

  function dismiss(event: KeyboardEvent | PointerEvent) {
    if (!details?.open) return;
    if (event instanceof KeyboardEvent) {
      if (event.key !== "Escape") return;
      details.open = false;
      details.querySelector("summary")?.focus();
    } else if (event.target instanceof Node && !details.contains(event.target)) details.open = false;
  }

  async function act(action: Action, opener: HTMLButtonElement, file = { name, target }) {
    if (
      working ||
      (!local && (action === "open" || action === "reveal" || action === "viewer")) ||
      (action === "view" && !canView) ||
      (action === "download" && !canDownload)
    )
      return;
    if (details?.open) {
      details.open = false;
      details.querySelector("summary")?.focus();
    }
    errorMessage = "";
    if (action === "viewer") return viewer?.(primary ?? opener);
    if (action === "view" && read) return read(primary ?? opener);
    const save = action === "download" && nativeSave;
    // Reserve the tab during the user gesture, then navigate after the authenticated request grants access.
    const tab = action === "view" ? window.open("about:blank", "_blank") : null;
    if (action === "view" && !tab) {
      errorMessage = "next.files.actionFailed";
      return;
    }
    if (tab) tab.opener = null;
    working = true;
    try {
      const href = `/api/next/files/${file.target}/${save ? "save" : action}` as const;
      const response = await desktopFetch(href, { method: "POST", headers: { "content-type": "application/json" } });
      if (!response.ok) {
        const body: unknown = await response.json().catch(() => undefined);
        const code = typeof body === "object" && body !== null && "code" in body ? body.code : undefined;
        if (save && response.status === 409 && code === "save_destination_not_file") {
          errorMessage = "next.files.saveNotAFile";
        } else if (
          response.status === 401 &&
          (phoneSession ||
            code === "phone_session_expired" ||
            code === "phone_session_revoked" ||
            code === "phone_session_unauthorized")
        ) {
          errorMessage = "next.files.phoneSessionExpired";
        } else if (response.status === 403 && code === "phone_permission_denied") {
          errorMessage = "next.files.phonePermissionDenied";
        } else {
          errorMessage = "next.files.actionFailed";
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
      if (!errorMessage) errorMessage = "next.files.actionFailed";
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
      <Icon size={15} aria-hidden="true" />{label(action)}
    </button>
  {/if}
  {#if actions.length > 1 || extraDownloads.length}
    <details class="file-overflow" bind:this={details}>
      <summary aria-label={text.fileActions(name)}><Ellipsis size={15} aria-hidden="true" /></summary>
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
        {#each extraDownloads as file (file.target)}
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
  {#if errorMessage}<small role="alert">{message(errorMessage)}</small>{/if}
</span>

<style>
  .artifact-actions {
    display: inline-flex;
    align-items: center;
    gap: var(--sp-1);
    flex-wrap: wrap;
  }
</style>
