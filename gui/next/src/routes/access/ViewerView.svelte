<script lang="ts">
  import { message } from "../../locale.ts";
  import { toolTaskHref } from "../../tasks/routes.ts";
  import { isRecord } from "../../json.ts";
  import { onMount } from "svelte";
  import { SvelteSet } from "svelte/reactivity";
  import { TriangleAlert } from "@lucide/svelte";
  import { viewerRequestProblem, localViewerOverlays, type LocalTrack } from "../../../../app/shared/genome-viewer.js";
  import { escapeHTML } from "../../../../app/web/src/client/dom.js";
  import OnlineOnlyDialog from "../../components/OnlineOnlyDialog.svelte";
  import { text } from "../../strings.ts";
  import { learnHref } from "../learn/routes.ts";
  import { accessText } from "./text.ts";
  import { remoteViewerProblemMessage } from "./remote-viewer.ts";
  import {
    approveOnlineOnly,
    resolveViewer,
    viewerFileProblem,
    viewerFormat,
    viewerLabels,
    viewerPost,
    type ViewerEntry,
    type ViewerLabels,
    type ViewerResult,
  } from "./viewer.ts";

  let {
    entry,
    repair,
    theme,
  }: {
    entry: ViewerEntry;
    repair?: () => void;
    theme: "light" | "dark";
  } = $props();
  const t = accessText.viewer;
  const format = $derived(viewerFormat(entry.name));
  const indexHref = $derived(toolTaskHref("sort-index", { op: format === "VCF" ? "vcf/index" : "reads/index" }));
  let frame = $state<HTMLIFrameElement>();
  let frameHeight = $state(420);
  let windowMinHeight = $state(420);
  const viewerHeight = $derived(Math.max(frameHeight, windowMinHeight));
  let result = $state.raw<ViewerResult>();
  let labels = $state.raw<ViewerLabels>();
  let current = true;
  let request = 0;
  let busy = $state(true);
  let controls = $state<{ locus: string; label: string; placeholder: string }>();
  let position = $state("");
  let lastPosition = "";
  let trackVisible = $state(true);
  let trackPending = $state(false);
  let ideogramVisible = $state(true);
  let guide = $state<HTMLHeadingElement>();
  let overlays = $state.raw<LocalTrack[]>([]);
  let overlayInput = $state<HTMLInputElement>();
  let overlayProblem = $state("");
  let iframeVersion = $state(0);
  let reopenedPosition = $state("");
  let onlineDialog = $state<HTMLDialogElement>();
  // Online-only files approved in this view: only the ones a problem named.
  let approvedOnlineOnly: readonly string[] = [];
  const session = $derived(result && "files" in result ? result : undefined);
  const problem = $derived(result && "problem" in result ? result.problem : undefined);
  const problemFile = $derived(result && "fileName" in result ? result.fileName : undefined);
  const problemOnlineOnly = $derived(result && "onlineOnlyPaths" in result ? (result.onlineOnlyPaths ?? []) : []);
  const remoteSession = $derived(entry.source === "remote");
  const revoked = new SvelteSet<string>();

  function revoke(id: string, keepalive = false) {
    if (revoked.has(id)) return;
    revoked.add(id);
    void viewerPost("close", { id }, keepalive).catch(() => {});
  }

  async function load() {
    const attempt = ++request;
    if (session?.id) revoke(session.id);
    result = undefined;
    controls = undefined;
    trackVisible = true;
    trackPending = false;
    ideogramVisible = true;
    busy = true;
    try {
      if (entry.source === "remote" && revoked.has(entry.presentation.id)) {
        result = { problem: "remoteGrantExpired" };
        return;
      }
      labels ??= await viewerLabels();
      if (!current || attempt !== request) {
        if (entry.source === "remote") revoke(entry.presentation.id);
        return;
      }
      const opened = await resolveViewer(approveOnlineOnly(entry, approvedOnlineOnly));
      if (current && attempt === request) result = opened;
      else if ("id" in opened && opened.id) revoke(opened.id);
    } catch (error) {
      if (current && attempt === request) {
        if (entry.source === "remote") revoke(entry.presentation.id);
        result = viewerRequestProblem(error, "libraryUnavailable");
      }
    } finally {
      if (current && attempt === request) busy = false;
    }
  }

  function send(message: object) {
    frame?.contentWindow?.postMessage(message, location.origin);
  }

  function receive(event: MessageEvent<unknown>) {
    if (event.origin !== location.origin || event.source !== frame?.contentWindow || !session) return;
    if (!isRecord(event.data)) return;
    const { type, id, requestID, rsid, path, height, locus, label, placeholder, visible } = event.data;
    if (type === "genomeViewerSetup") {
      window.location.assign("/next/setup");
    } else if (type === "genomeViewerReady") {
      const tracks = session.files.tracks.map((track, index) =>
        index === 0 && entry.context ? { ...track, name: `${escapeHTML(entry.context)} · ${track.name}` } : track
      );
      send({
        type: "genomeViewerLabels",
        ...labels,
        strings: { ...labels?.strings, annotationNotices: t.annotations },
        session: {
          ...session,
          locus: reopenedPosition || session.locus,
          files: { ...session.files, tracks: [...tracks, ...overlays] },
        },
        theme,
      });
    } else if (type === "genomeViewerSize" && typeof height === "number" && Number.isFinite(height)) {
      frameHeight = Math.max(220, Math.min(height + 2, 20_000));
    } else if (
      type === "genomeViewerControls" &&
      typeof locus === "string" &&
      typeof label === "string" &&
      typeof placeholder === "string"
    ) {
      controls = { locus, label, placeholder };
      position = locus;
      lastPosition = locus;
      send({ type: "genomeViewerViewportHeight", height: windowMinHeight });
    } else if (type === "genomeViewerLocus" && typeof locus === "string") {
      position = locus;
      lastPosition = locus;
    } else if (type === "genomeViewerTrack" && typeof visible === "boolean") {
      trackVisible = visible;
      trackPending = false;
    } else if (
      type === "genomeViewerLookupRsid" &&
      session.id &&
      id === session.id &&
      typeof requestID === "string" &&
      typeof rsid === "string"
    ) {
      const reply = (result: unknown) => send({ type: "genomeViewerRsid", requestID, result });
      void viewerPost("rsid", { id, rsid }).then(reply, () => reply({ problem: "rsidIndexInvalid" }));
    } else if (type === "genomeViewerListLibraryTracks" && typeof requestID === "string") {
      const reply = (result: unknown) => send({ type: "genomeViewerLibraryTracks", requestID, result });
      void viewerPost("library-tracks", {}).then(reply, () => reply({ groups: [] }));
    } else if (
      type === "genomeViewerAddTrack" &&
      session.id &&
      id === session.id &&
      typeof requestID === "string" &&
      typeof path === "string"
    ) {
      const reply = (result: unknown) => send({ type: "genomeViewerTrackAdded", requestID, result });
      void viewerPost("add-track", { id, path }).then(reply, (error) =>
        reply(viewerRequestProblem(error, "loadFailed"))
      );
    }
  }

  function search(locus: string) {
    send({ type: "genomeViewerSearch", locus });
  }

  function setOverlays(clear = false) {
    if (!overlayInput || (!controls && !clear)) return;
    overlayProblem = "";
    try {
      const next = clear ? [] : localViewerOverlays(Array.from(overlayInput.files ?? []));
      if (!next.length && !overlays.length) return;
      overlays = next;
      reopenedPosition = lastPosition;
      overlayInput.value = "";
      controls = undefined;
      trackVisible = true;
      trackPending = false;
      ideogramVisible = true;
      iframeVersion++;
    } catch (error) {
      overlayProblem = viewerFileProblem(error, labels?.strings);
    }
  }

  function choosePreset(event: Event & { currentTarget: HTMLSelectElement }) {
    if (event.currentTarget.value === "start" && controls) search(controls.locus);
    if (event.currentTarget.value === "guide") guide?.focus();
    event.currentTarget.value = "";
  }

  $effect(() => {
    send({ type: "genomeViewerTheme", theme });
  });

  onMount(() => {
    const unload = () => {
      current = false;
      const activeId = session?.id ?? (entry.source === "remote" ? entry.presentation.id : undefined);
      if (activeId) revoke(activeId, true);
    };
    const reload = (event: PageTransitionEvent) => {
      if (event.persisted) {
        current = true;
        void load();
      }
    };
    const updateMinHeight = () => {
      windowMinHeight = Math.max(360, window.innerHeight - 210);
      send({ type: "genomeViewerViewportHeight", height: windowMinHeight });
    };
    updateMinHeight();
    window.addEventListener("resize", updateMinHeight);
    window.addEventListener("pagehide", unload);
    window.addEventListener("pageshow", reload);
    void load();
    return () => {
      window.removeEventListener("resize", updateMinHeight);
      window.removeEventListener("pagehide", unload);
      window.removeEventListener("pageshow", reload);
      unload();
    };
  });
</script>

<svelte:window onmessage={receive} />

<section class="scoped-viewer" aria-labelledby="viewer-title">
  <div class="viewer-toolbar">
    <h1 id="viewer-title" title={labels?.strings.limits}>{t.title}</h1>
    {#if session}
      <label class="visually-hidden" for="viewer-preset">{t.presets}</label>
      <select id="viewer-preset" onchange={choosePreset}>
        <option value="" disabled selected>{t.presets}</option>
        <option value="guide">{t.readTitle}</option>
        <option value="start" disabled={!controls}>{t.startPosition}</option>
      </select>
      {#if session.files.tracks.length}<label class="viewer-track" title={entry.name}>
          <input
            type="checkbox"
            bind:checked={trackVisible}
            disabled={!controls || trackPending}
            onchange={(event) => {
              trackPending = true;
              send({ type: "genomeViewerTrack", visible: event.currentTarget.checked });
            }}
          />
          <span class="visually-hidden">{t.showTrack}</span><bdi>{entry.context ?? entry.name}</bdi>
        </label>{/if}
      <form
        class="viewer-search"
        role="search"
        aria-label={t.locus}
        onsubmit={(event) => {
          event.preventDefault();
          search(position);
        }}
      >
        <label class="visually-hidden" for="viewer-locus">{controls?.label ?? t.locus}</label>
        <input
          id="viewer-locus"
          type="search"
          bind:value={position}
          placeholder={controls?.placeholder}
          maxlength="128"
          dir="ltr"
          spellcheck="false"
          autocomplete="off"
          disabled={!controls}
          required
        />
        <button class="quiet" type="submit" disabled={!controls}>{t.go}</button>
        <button
          class="quiet"
          type="button"
          aria-label={t.zoomIn}
          disabled={!controls}
          onclick={() => send({ type: "genomeViewerZoom", direction: "in" })}
        >
          +
        </button>
        <button
          class="quiet"
          type="button"
          aria-label={t.zoomOut}
          disabled={!controls}
          onclick={() => send({ type: "genomeViewerZoom", direction: "out" })}
        >
          −
        </button>
        <button
          class="quiet"
          type="button"
          title={labels?.strings.snapshotTooltip}
          disabled={!controls}
          onclick={() => send({ type: "genomeViewerSnapshot" })}
        >
          {labels?.strings.snapshot ?? message("viewer.snapshot")}
        </button>
        <button
          class="quiet"
          type="button"
          aria-pressed={ideogramVisible}
          title={labels?.strings.ideogramTooltip}
          disabled={!controls}
          onclick={() => {
            ideogramVisible = !ideogramVisible;
            send({ type: "genomeViewerIdeogram", visible: ideogramVisible });
          }}
        >
          {labels?.strings.ideogram ?? message("viewer.ideogram")}
        </button>
      </form>
    {/if}
  </div>
  {#if session && labels && !remoteSession}
    <details class="viewer-options">
      <summary>{labels.strings.nextOverlays}</summary>
      <form
        class="viewer-overlays"
        onsubmit={(event) => {
          event.preventDefault();
          setOverlays();
        }}
      >
        <label>
          {labels.strings.nextOverlayHelp}
          <input type="file" multiple accept=".bed,.bed.gz,.bedgraph,.bw,.bigwig,.tbi,.csi" bind:this={overlayInput} />
        </label>
        <button class="ui-button" type="submit" disabled={!controls}>{labels.strings.nextApplyOverlays}</button>
        {#if overlays.length}
          <button class="ui-button" type="button" onclick={() => setOverlays(true)}>
            {labels.strings.nextClearOverlays}
          </button>
        {/if}
      </form>
      {#if overlayProblem}<p role="alert">{overlayProblem}</p>{/if}
    </details>
  {/if}
  <div class="viewer-context">
    <dl>
      {#if !session && entry.context}<div>
          <dt>{t.person}</dt>
          <dd>{entry.context}</dd>
        </div>{/if}
      {#if !session || session.files.tracks.length}
        <div>
          <dt>{format ?? text.file}</dt>
          <dd class="filename"><bdi>{entry.name}</bdi></dd>
        </div>
      {/if}
      {#if entry.source === "remote"}
        <div>
          <dt>{t.remote.destinationLabel}</dt>
          <dd class="filename"><bdi>{entry.destination}</bdi></dd>
        </div>
      {/if}
      {#if session}<div>
          <dt>{remoteSession ? t.remote.referenceLabel : t.reference}</dt>
          <dd class="filename"><bdi>{session.files.reference.name}</bdi></dd>
        </div>{/if}
    </dl>
    {#if session && entry.source === "remote"}<p>{t.remote.notice(entry.destination)}</p>{/if}
  </div>
  {#if busy}
    <p class="sheet viewer-loading" role="status">{t.loading}</p>
  {:else if problem}
    <div class="notice viewer-problem">
      <TriangleAlert size={18} aria-hidden="true" />
      <div>
        <p role="alert">
          {t.problems[problem as keyof typeof t.problems] ??
            (problem.startsWith("remote") ? remoteViewerProblemMessage(problem) : undefined) ??
            labels?.strings[problem] ??
            t.problems.libraryUnavailable}
        </p>
        <div class="viewer-recovery">
          {#if problem === "trackOnlineOnly" && problemOnlineOnly.length}
            <button class="ui-button" data-size="small" type="button" onclick={() => onlineDialog?.showModal()}>
              {text.downloadAndContinue}
            </button>
          {:else if problem === "indexMissing"}
            {#if repair}<button class="quiet" type="button" onclick={repair}>{t.repair}</button>{/if}
            <a class="ui-button" data-size="small" href={indexHref}>{t.indexTool}</a>
          {:else if problem.startsWith("reference") || problem === "onlineOnlyTooMany"}
            <a class="ui-button" data-size="small" href="/next/references/genomes">{t.references}</a>
          {:else if problem === "trackMissing"}
            <a class="ui-button" data-size="small" href="/next/add">{t.add}</a>
          {:else if problem === "trackDenied"}
            <a class="ui-button" data-size="small" href="/next/settings">{text.settings}</a>
          {:else if problem === "setupRequired" || problem === "cliUpdateRequired"}
            <a class="ui-button" data-size="small" href="/next/setup">{t.openSetup}</a>
          {:else if problem === "headerToolMissing"}
            <a class="ui-button" data-size="small" href="/next/programs">{t.setupTools}</a>
          {:else if problem === "trackChanged" || problem === "unsupportedFile"}
            <a class="ui-button" data-size="small" href="/next/">{t.library}</a>
          {/if}
          {#if !remoteSession}<button class="quiet" type="button" onclick={() => load()}>{t.retry}</button>{/if}
        </div>
      </div>
    </div>
    {#if problem === "trackOnlineOnly" && problemOnlineOnly.length}
      <OnlineOnlyDialog
        bind:dialog={onlineDialog}
        name={problemFile ?? entry.name}
        confirm={() => {
          approvedOnlineOnly = [...approvedOnlineOnly, ...problemOnlineOnly];
          void load();
        }}
      />
    {/if}
  {:else if session && labels}
    {#key iframeVersion}
      <iframe
        class="sheet viewer-canvas"
        bind:this={frame}
        src="/viewer/context"
        title={t.title}
        style:height={`${viewerHeight}px`}
        sandbox="allow-scripts allow-same-origin allow-downloads"
      ></iframe>
    {/key}
  {/if}
  {#if session}
    <section class="sheet sheet-pad viewer-guide" aria-labelledby="viewer-guide-title">
      <h2 id="viewer-guide-title" tabindex="-1" bind:this={guide}>{t.readTitle}</h2>
      <div class="viewer-guide-grid">
        <p>
          {t.read}
          {#if format === "VCF"}<a href={learnHref("variants", "missing")}>{text.variantSourceHelp}</a>{/if}
        </p>
        <p>{t.controls} <a href={learnHref("sequencing", "diagram-read-pileup")}>{t.readsLesson}</a></p>
      </div>
    </section>
  {/if}
</section>

<style>
  .viewer-overlays {
    display: flex;
    flex-wrap: wrap;
    align-items: end;
    gap: 0.6rem;
    margin-block-start: 0.75rem;
  }
  .viewer-overlays label {
    display: grid;
    gap: 0.4rem;
    min-width: 0;
  }
  .viewer-overlays input {
    max-width: 100%;
  }
  .viewer-options {
    border-block-end: 1px solid var(--c-border);
    padding: 10px 0;
    color: var(--c-text-2);
  }
  .viewer-options summary {
    cursor: pointer;
    font-weight: 600;
  }
  .viewer-toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px 14px;
    padding-block-end: 10px;
    border-bottom: 1px solid var(--c-border);
  }
  h1 {
    font-size: 19px;
    margin: 0;
  }
  .viewer-track {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    overflow-wrap: anywhere;
    min-width: 0;
  }
  .viewer-track input {
    flex: none;
    margin: 0;
    accent-color: var(--c-text);
  }
  .viewer-search {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    margin-inline-start: auto;
  }
  .viewer-toolbar select,
  .viewer-search input {
    min-height: var(--v2-h);
    min-width: 0;
    padding: 5px 9px;
    color: var(--c-text);
    background: var(--c-surface);
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
  }
  .viewer-toolbar select {
    width: min(190px, 100%);
  }
  .viewer-search input {
    width: min(185px, 100%);
  }
  .viewer-context,
  .viewer-context dl {
    display: flex;
    flex-wrap: wrap;
    column-gap: 16px;
    row-gap: 4px;
    margin: 0;
  }
  .viewer-context {
    padding-block: 10px;
    font-size: 13px;
  }
  .viewer-context dl div {
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 2px 8px;
    min-width: 0;
  }
  .viewer-context p,
  .viewer-options p,
  .viewer-problem p {
    max-width: none;
    max-inline-size: none;
  }
  .viewer-context p {
    margin: 0;
    line-height: inherit;
  }
  dt {
    color: var(--c-text-2);
  }
  dd {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .viewer-loading {
    padding: 18px;
    max-width: none;
  }
  .viewer-problem {
    margin-block: 0 12px;
    align-items: start;
  }
  .viewer-problem :global(svg) {
    flex: none;
  }
  .viewer-problem p {
    margin-block: 0 8px;
  }
  .viewer-recovery {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }
  .viewer-canvas {
    display: block;
    width: 100%;
  }
  .viewer-guide {
    margin-block: var(--section-gap);
  }
  .viewer-guide h2 {
    font-size: 16px;
    margin: 0 0 10px;
  }
  .viewer-guide-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px 24px;
    align-items: start;
  }
  .viewer-guide p {
    margin: 0;
    max-width: none;
    max-inline-size: none;
  }
  .viewer-guide a {
    color: var(--c-primary);
  }
  @media (max-width: 800px) {
    .viewer-guide-grid {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
