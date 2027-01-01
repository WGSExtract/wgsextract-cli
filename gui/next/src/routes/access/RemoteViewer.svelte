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

  let { open, connecting = $bindable(false) }: { open: OpenViewer; connecting?: boolean } = $props();
  const t = accessText.viewer.remote;
  const locationInfo = desktopLocation();
  const network = $derived(locationInfo.network?.());
  const networkBlocked = $derived(Boolean(network && !networkAllowed(network, "external")));

  let connection = $state<RemoteViewerStatus>({});
  let busy = $state(false);
  let checking = $state(false);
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
  let generation = 0;
  let pending: { id?: string; controller: AbortController } | undefined;
  let statusCheck: AbortController | undefined;

  const plaintext = $derived(isPlaintextHttpDestination(connection.destination));
  const locked = $derived(busy || checking);
  const showOfflineNotice = $derived(networkBlocked || errorNetworkBlocked);

  function cancelPending(keepalive = false) {
    if (!pending) return;
    const current = pending;
    pending = undefined;
    current.controller.abort();
    if (current.id) void viewerPost("close", { id: current.id }, keepalive).catch(() => {});
  }

  function cancelStatusCheck() {
    statusCheck?.abort();
    statusCheck = undefined;
    checking = false;
  }

  function applyConnection(next: RemoteViewerStatus) {
    cancelStatusCheck();
    connection = next;
    confirmed = false;
  }

  async function runAction(
    action: (signal: AbortSignal, requestID: string, isCurrent: () => boolean) => Promise<void>,
    options?: { trackOwner?: boolean; opening?: boolean }
  ) {
    if (busy || !mounted) return;
    const runGeneration = ++generation;
    const isCurrent = () => mounted && generation === runGeneration;
    busy = true;
    connecting = Boolean(options?.opening);
    error = "";
    errorNetworkBlocked = false;
    const controller = new AbortController();
    const requestID = crypto.randomUUID();
    pending = { id: options?.trackOwner ? requestID : undefined, controller };
    try {
      await action(controller.signal, requestID, isCurrent);
    } catch (cause) {
      if (
        !controller.signal.aborted &&
        !(cause instanceof DOMException && cause.name === "AbortError") &&
        isCurrent()
      ) {
        error = remoteViewerProblemMessage(cause instanceof ViewerFileError ? cause.code : "remoteUnavailable");
      }
    } finally {
      if (pending?.controller === controller) pending = undefined;
      if (isCurrent()) {
        busy = false;
        connecting = false;
      }
    }
  }

  // Choosing a configuration doesn't depend on the saved connection, so this check leaves that
  // button usable (#3031). Once an action sets a connection, the check's late answer is out of date.
  // If a newer action failed instead, the answer still applies but leaves that action's error alone.
  async function checkStatus() {
    if (busy || !mounted) return;
    cancelStatusCheck();
    const controller = new AbortController();
    const startGeneration = generation;
    const showProblem = (code: string) => {
      if (generation === startGeneration) error = remoteViewerProblemMessage(code);
    };
    statusCheck = controller;
    checking = true;
    error = "";
    errorNetworkBlocked = false;
    try {
      const result = await remoteViewerStatus(controller.signal);
      if (statusCheck !== controller) return;
      if ("problem" in result) showProblem(result.problem);
      else applyConnection(result);
    } catch (cause) {
      if (statusCheck === controller) showProblem(cause instanceof ViewerFileError ? cause.code : "remoteUnavailable");
    } finally {
      if (statusCheck === controller) cancelStatusCheck();
    }
  }

  function handleToggle(event: ToggleEvent & { currentTarget: HTMLDetailsElement }) {
    if (event.currentTarget.open) void checkStatus();
  }

  function importConfig() {
    void runAction(
      async (signal, requestID, isCurrent) => {
        const result = await remoteViewerImport(requestID, t.chooseConfig, signal);
        if (!isCurrent()) return;
        if ("problem" in result) {
          error = remoteViewerProblemMessage(result.problem);
          return;
        }
        applyConnection(result);
      },
      { trackOwner: true }
    );
  }

  function forgetConfig() {
    void runAction(async (signal, _requestID, isCurrent) => {
      const result = await remoteViewerForget(signal);
      if (!isCurrent()) return;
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
    if (locked || !mounted || networkBlocked || !connection.id || !connection.destination) return;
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
    void runAction(
      async (signal, requestID, isCurrent) => {
        let handedOff = false;
        let closedGrant = false;
        const closeGrant = (id: string, keepalive = false) => {
          closedGrant = true;
          void viewerPost("close", { id }, keepalive).catch(() => {});
        };
        try {
          const result = await remoteViewerOpen(
            { requestID, id: connectionId, path, index, reference, locus, confirmed: true },
            signal
          );
          if (!isCurrent()) {
            if ("files" in result && result.id) closeGrant(result.id, !mounted);
            return;
          }
          if ("problem" in result) {
            error = remoteViewerProblemMessage(result.problem);
            errorNetworkBlocked = Boolean(result.networkBlocked);
            return;
          }
          if ("cancelled" in result) return;
          confirmed = false;
          if (open({ source: "remote", name: remoteTrackName(path), destination, presentation: result }, opener)) {
            handedOff = true;
          } else if (result.id) {
            closeGrant(result.id);
          }
        } finally {
          if (!handedOff && !closedGrant && !signal.aborted) {
            closeGrant(requestID, !mounted);
          }
        }
      },
      { trackOwner: true, opening: true }
    );
  }

  onMount(() => {
    const onPageHide = () => {
      mounted = false;
      generation += 1;
      cancelPending(true);
      cancelStatusCheck();
    };
    const onPageShow = (event: PageTransitionEvent) => {
      if (!event.persisted) return;
      mounted = true;
      generation += 1;
      cancelPending(false);
      cancelStatusCheck();
      busy = false;
      connecting = false;
      error = "";
      errorNetworkBlocked = false;
      confirmed = false;
    };
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("pageshow", onPageShow);
    return () => {
      mounted = false;
      generation += 1;
      window.removeEventListener("pagehide", onPageHide);
      window.removeEventListener("pageshow", onPageShow);
      cancelPending(true);
      cancelStatusCheck();
      connecting = false;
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
        <button class="ui-button" type="button" disabled={locked} onclick={forgetConfig}>{t.forget}</button>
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
            <a class="ui-button" data-size="small" href="/next/settings/network">{t.networkSettings}</a>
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
            disabled={locked}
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
            disabled={locked}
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
            disabled={locked}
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
            disabled={locked}
            bind:value={remoteLocus}
            oninput={clearConsent}
          />
        </label>
        <label class="remote-consent">
          <input type="checkbox" name="remote-consent" required disabled={locked} bind:checked={confirmed} />
          <span>{t.consent}</span>
        </label>
        <div>
          <button
            bind:this={submitButton}
            class="ui-button"
            data-kind="primary"
            type="submit"
            disabled={locked || networkBlocked}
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
    margin-block: 1rem;
  }
  summary {
    padding: 1rem;
    font-weight: 600;
    cursor: pointer;
  }
  summary:focus-visible {
    outline-offset: -2px;
  }
  .remote-body {
    display: grid;
    gap: 0.85rem;
    padding: 0 1rem 1rem;
  }
  .remote-body p {
    margin: 0;
  }
  .remote-help {
    color: var(--c-text-2);
    max-width: none;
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
