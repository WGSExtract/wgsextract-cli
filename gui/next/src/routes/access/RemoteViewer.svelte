<script lang="ts">
  import { TriangleAlert } from "@lucide/svelte";
  import { onMount } from "svelte";
  import { localViewerLocus, ViewerFileError } from "../../../../app/shared/genome-viewer.js";
  import { networkAllowed } from "../../../../app/shared/network-settings.js";
  import { desktopLocation } from "../../desktop-location.ts";
  import { accessText } from "./text.ts";
  import {
    isPlaintextHttpDestination,
    remoteTrackName,
    remoteViewerForget,
    remoteViewerImport,
    remoteViewerOpen,
    remoteViewerProblemMessage,
    remoteViewerStatus,
    type RemoteViewerStatus,
  } from "./remote-viewer.ts";
  import { viewerPost, type OpenViewer } from "./viewer.ts";

  let { open }: { open: OpenViewer } = $props();
  const t = accessText.viewer.remote;
  const locationInfo = desktopLocation();
  const network = $derived(locationInfo.network?.());
  const networkBlocked = $derived(Boolean(network && !networkAllowed(network, "external")));

  let connection = $state<RemoteViewerStatus>({});
  let busy = $state(false);
  let connecting = $state(false);
  let error = $state("");
  let errorNetworkBlocked = $state(false);
  let remotePath = $state("");
  let remoteIndex = $state("");
  let remoteReference = $state("");
  let remoteLocus = $state("");
  let confirmed = $state(false);
  let form = $state<HTMLFormElement>();
  let submitButton = $state<HTMLButtonElement>();

  let mounted = true;
  let pending: { id?: string; controller: AbortController } | undefined;

  const plaintext = $derived(isPlaintextHttpDestination(connection.destination));
  const showOfflineNotice = $derived(networkBlocked || errorNetworkBlocked);

  function cancelPending(keepalive = false) {
    if (!pending) return;
    const current = pending;
    pending = undefined;
    current.controller.abort();
    if (current.id) void viewerPost("close", { id: current.id }, keepalive).catch(() => {});
  }

  function applyConnection(next: RemoteViewerStatus) {
    connection = next;
    confirmed = false;
  }

  async function runAction(action: (signal: AbortSignal, requestID: string) => Promise<void>, trackOwner = false) {
    if (busy || !mounted) return;
    busy = true;
    error = "";
    errorNetworkBlocked = false;
    const controller = new AbortController();
    const requestID = crypto.randomUUID();
    pending = { id: trackOwner ? requestID : undefined, controller };
    try {
      await action(controller.signal, requestID);
    } catch (cause) {
      if (!(cause instanceof DOMException && cause.name === "AbortError") && mounted) {
        error = remoteViewerProblemMessage(cause instanceof ViewerFileError ? cause.code : "remoteUnavailable");
      }
    } finally {
      if (pending?.controller === controller) pending = undefined;
      if (mounted) {
        busy = false;
        connecting = false;
      }
    }
  }

  function handleToggle(event: ToggleEvent & { currentTarget: HTMLDetailsElement }) {
    if (!event.currentTarget.open) return;
    void runAction(async (signal) => {
      const result = await remoteViewerStatus(signal);
      if (!mounted) return;
      if ("problem" in result) {
        error = remoteViewerProblemMessage(result.problem);
        return;
      }
      applyConnection(result);
    });
  }

  function importConfig() {
    void runAction(async (signal, requestID) => {
      const result = await remoteViewerImport(requestID, t.chooseConfig, signal);
      if (!mounted) return;
      if ("problem" in result) {
        error = remoteViewerProblemMessage(result.problem);
        return;
      }
      applyConnection(result);
    }, true);
  }

  function forgetConfig() {
    void runAction(async (signal) => {
      const result = await remoteViewerForget(signal);
      if (!mounted) return;
      if ("problem" in result) {
        error = remoteViewerProblemMessage(result.problem);
        return;
      }
      applyConnection({});
    });
  }

  function clearConsent() {
    confirmed = false;
  }

  function submitRemote(event: SubmitEvent) {
    event.preventDefault();
    if (busy || networkBlocked || !connection.id || !connection.destination) return;
    if (!form?.reportValidity()) return;
    if (!confirmed) {
      error = t.consentRequired;
      return;
    }
    const opener = event.submitter instanceof HTMLElement ? event.submitter : submitButton;
    if (!opener) return;
    let locus: string;
    try {
      locus = localViewerLocus(remoteLocus);
    } catch (cause) {
      error = remoteViewerProblemMessage(cause instanceof ViewerFileError ? cause.code : "invalidLocus");
      return;
    }
    const connectionId = connection.id;
    const destination = connection.destination;
    const path = remotePath;
    const index = remoteIndex;
    const reference = remoteReference;
    connecting = true;
    void runAction(async (signal, requestID) => {
      const result = await remoteViewerOpen(
        { requestID, id: connectionId, path, index, reference, locus, confirmed: true },
        signal
      );
      if (!mounted) {
        if ("files" in result && result.id) void viewerPost("close", { id: result.id }, true).catch(() => {});
        return;
      }
      if ("problem" in result) {
        error = remoteViewerProblemMessage(result.problem);
        errorNetworkBlocked = Boolean(result.networkBlocked);
        return;
      }
      if ("cancelled" in result) return;
      confirmed = false;
      open({ source: "remote", name: remoteTrackName(path), destination, presentation: result }, opener);
    }, true);
  }

  onMount(() => {
    const onPageHide = () => {
      mounted = false;
      cancelPending(true);
    };
    window.addEventListener("pagehide", onPageHide);
    return () => {
      mounted = false;
      window.removeEventListener("pagehide", onPageHide);
      cancelPending(true);
    };
  });
</script>

<details class="sheet remote-viewer" ontoggle={handleToggle}>
  <summary>{t.title}</summary>
  <div class="remote-body">
    <p class="remote-help">{t.help}</p>
    <div class="remote-actions">
      <button class="ui-button" type="button" disabled={busy} onclick={importConfig}>{t.chooseConfig}</button>
      {#if connection.id}
        <button class="ui-button" type="button" disabled={busy} onclick={forgetConfig}>{t.forget}</button>
      {/if}
    </div>
    <p class="remote-destination" role="status" dir="auto">
      {connection.destination ? t.destination(connection.destination) : t.notConfigured}
    </p>
    {#if plaintext}
      <aside class="notice" role="note">
        <TriangleAlert size={16} aria-hidden="true" />
        <div><span>{t.plaintext}</span></div>
      </aside>
    {/if}
    {#if connection.id && connection.destination}
      {#if showOfflineNotice}
        <aside class="notice" role={errorNetworkBlocked ? "alert" : "status"}>
          <TriangleAlert size={16} aria-hidden="true" />
          <div class="remote-offline">
            <span>{t.offline}</span>
            <a class="ui-button" data-size="small" href="#settings/network">{t.networkSettings}</a>
          </div>
        </aside>
      {/if}
      <form bind:this={form} onsubmit={submitRemote}>
        <label>
          {t.path}
          <input
            name="remote-path"
            type="text"
            dir="ltr"
            autocomplete="off"
            spellcheck="false"
            maxlength="4096"
            required
            disabled={busy}
            bind:value={remotePath}
            oninput={clearConsent}
          />
        </label>
        <label>
          {t.index}
          <input
            name="remote-index"
            type="text"
            dir="ltr"
            autocomplete="off"
            spellcheck="false"
            maxlength="4096"
            required
            disabled={busy}
            bind:value={remoteIndex}
            oninput={clearConsent}
          />
        </label>
        <label>
          {t.reference}
          <input
            name="remote-reference"
            type="text"
            dir="ltr"
            autocomplete="off"
            spellcheck="false"
            maxlength="4096"
            required
            disabled={busy}
            aria-describedby="remote-reference-help"
            bind:value={remoteReference}
            oninput={clearConsent}
          />
          <small id="remote-reference-help">{t.referenceHelp}</small>
        </label>
        <label>
          {t.locus}
          <input
            name="remote-locus"
            type="text"
            dir="ltr"
            autocomplete="off"
            spellcheck="false"
            placeholder="chr1:1000-2000"
            maxlength="128"
            required
            disabled={busy}
            bind:value={remoteLocus}
            oninput={clearConsent}
          />
        </label>
        <label class="remote-consent">
          <input type="checkbox" name="remote-consent" required disabled={busy} bind:checked={confirmed} />
          <span>{t.consent}</span>
        </label>
        <div>
          <button
            bind:this={submitButton}
            class="ui-button"
            data-kind="primary"
            type="submit"
            disabled={busy || networkBlocked}
          >
            {t.open}
          </button>
        </div>
      </form>
    {/if}
    {#if connecting}<p role="status">{t.connecting}</p>{/if}
    {#if error && !errorNetworkBlocked}<p role="alert">{error}</p>{/if}
  </div>
</details>

<style>
  .remote-viewer {
    padding: 1rem;
    margin-block: 1rem;
  }
  summary {
    font-weight: 600;
    cursor: pointer;
  }
  .remote-body {
    display: grid;
    gap: 0.85rem;
    margin-block-start: 1rem;
  }
  .remote-body p {
    margin: 0;
  }
  .remote-help {
    color: var(--c-text-2);
    max-width: 68ch;
  }
  .remote-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
  }
  .remote-destination {
    font-weight: 500;
    overflow-wrap: anywhere;
  }
  .remote-offline {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.6rem;
  }
  form {
    display: grid;
    gap: 0.85rem;
  }
  label {
    display: grid;
    gap: 0.35rem;
  }
  input[type="text"] {
    max-inline-size: 100%;
  }
  small {
    color: var(--c-text-3);
  }
  .remote-consent {
    display: flex;
    align-items: flex-start;
    gap: 0.5rem;
  }
  .remote-consent input {
    margin-top: 0.2rem;
    flex: none;
  }
  .notice {
    margin-bottom: 0;
  }
</style>
