<script lang="ts">
  import { onMount } from "svelte";
  import { ChevronLeft, TriangleAlert } from "@lucide/svelte";
  import { text } from "../../strings.ts";
  import { accessText } from "./text.ts";
  import { resolveViewer, viewerFormat, viewerLabels, viewerPost, type ViewerEntry, type ViewerLabels, type ViewerResult } from "./viewer.ts";

  let { entry, back, returnName, repair, theme }: {
    entry: ViewerEntry; back: () => void; returnName?: string; repair?: () => void; theme: "light" | "dark";
  } = $props();
  const t = accessText.viewer;
  const format = $derived(viewerFormat(entry.name));
  const indexHref = $derived(`#tools/sort-index?op=${format === "VCF" ? "vcf" : "bam"}%2Findex`);
  let frame = $state<HTMLIFrameElement>();
  let frameHeight = $state(420);
  let returnButton: HTMLButtonElement;
  let result = $state.raw<ViewerResult>();
  let labels = $state.raw<ViewerLabels>();
  let current = true;
  let request = 0;
  let busy = $state(true);
  const session = $derived(result && "id" in result ? result : undefined);
  const problem = $derived(result && "problem" in result ? result.problem : undefined);

  function revoke(id: string, keepalive = false) {
    void viewerPost("close", { id }, keepalive).catch(() => {});
  }

  async function load() {
    const attempt = ++request;
    if (session) revoke(session.id);
    result = undefined;
    busy = true;
    try {
      labels ??= await viewerLabels();
      if (!current || attempt !== request) return;
      const opened = await resolveViewer(entry);
      if (current && attempt === request) result = opened;
      else if ("id" in opened) revoke(opened.id);
    } catch {
      if (current && attempt === request) result = { problem: "libraryUnavailable" };
    } finally {
      if (current && attempt === request) busy = false;
    }
  }

  function send(message: object) {
    frame?.contentWindow?.postMessage(message, location.origin);
  }

  function receive(event: MessageEvent) {
    if (event.origin !== location.origin || event.source !== frame?.contentWindow || !session) return;
    const { type, id, requestID, rsid, height } = event.data ?? {};
    if (type === "genomeViewerReady") {
      send({ type: "genomeViewerLabels", ...labels, strings: { ...labels?.strings, annotationNotices: t.annotations }, session, theme });
    } else if (type === "genomeViewerSize" && Number.isFinite(height)) {
      frameHeight = Math.max(220, Math.min(height + 2, 20_000));
    } else if (type === "genomeViewerLookupRsid" && id === session.id && typeof requestID === "string" && typeof rsid === "string") {
      const reply = (result: unknown) => send({ type: "genomeViewerRsid", requestID, result });
      void viewerPost("rsid", { id, rsid }).then(reply, () => reply({ problem: "rsidIndexInvalid" }));
    }
  }

  $effect(() => { send({ type: "genomeViewerTheme", theme }); });

  onMount(() => {
    const unload = () => {
      current = false;
      if (session) revoke(session.id, true);
    };
    const reload = (event: PageTransitionEvent) => {
      if (event.persisted) { current = true; void load(); }
    };
    window.addEventListener("pagehide", unload);
    window.addEventListener("pageshow", reload);
    returnButton.focus({ preventScroll: true });
    void load();
    return () => {
      window.removeEventListener("pagehide", unload);
      window.removeEventListener("pageshow", reload);
      unload();
    };
  });
</script>

<svelte:window onmessage={receive} />

<section class="scoped-viewer" aria-labelledby="viewer-title">
  <div class="viewer-toolbar">
    <button class="quiet" type="button" bind:this={returnButton} onclick={back}><ChevronLeft size={16} aria-hidden="true" />
      {returnName ? t.backTo(returnName) : entry.source === "result" ? t.backToResult : t.back}
    </button>
    <h1 id="viewer-title">{t.title}</h1>
  </div>
  <dl class="viewer-context">
    {#if entry.context}<div><dt>{t.person}</dt><dd>{entry.context}</dd></div>{/if}
    <div><dt>{format ?? text.file}</dt><dd class="filename">{entry.name}</dd></div>
    {#if session}<div><dt>{t.reference}</dt><dd class="filename">{session.files.reference.name}</dd></div>{/if}
  </dl>
  {#if busy}
    <p class="sheet viewer-loading" role="status">{t.loading}</p>
  {:else if problem}
    <div class="notice viewer-problem">
      <TriangleAlert size={18} aria-hidden="true" />
      <div>
        <p role="alert">{t.problems[problem as keyof typeof t.problems] ?? t.problems.libraryUnavailable}</p>
        <div class="viewer-recovery">
          {#if problem === "indexMissing"}
            {#if repair}<button class="quiet" type="button" onclick={repair}>{t.repair}</button>{/if}
            <a class="quiet" href={indexHref}>{t.indexTool}</a>
          {:else if problem.startsWith("reference")}
            <a class="quiet" href="#references">{t.references}</a>
          {:else if problem === "trackMissing"}
            <a class="quiet" href="#add">{t.add}</a>
          {:else if problem === "trackDenied"}
            <a class="quiet" href="#settings">{text.settings}</a>
          {:else if problem === "headerToolMissing"}
            <a class="quiet" href="#install">{t.setupTools}</a>
          {:else if problem === "trackChanged" || problem === "unsupportedFile"}
            <a class="quiet" href="#library">{t.library}</a>
          {/if}
          <button class="quiet" type="button" onclick={load}>{t.retry}</button>
        </div>
      </div>
    </div>
  {:else if session && labels}
    <p class="viewer-local">{t.local}</p>
    <iframe class="sheet viewer-canvas" bind:this={frame} src="/viewer/context" title={t.title} style:height={`${frameHeight}px`}
      sandbox="allow-scripts allow-same-origin"></iframe>
  {/if}
  <details class="viewer-guide">
    <summary>{t.readTitle}</summary>
    <p>{t.read}</p>
    <p>{t.controls}</p>
  </details>
</section>

<style>
  .viewer-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; }
  h1 { font-size: 19px; }
  .viewer-context { display: flex; flex-wrap: wrap; column-gap: 22px; row-gap: 4px; padding-block: 9px; margin-block: 10px 0; border-block: 1px solid var(--c-border); }
  .viewer-context div { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 8px; min-width: 0; }
  dt, .viewer-local { color: var(--c-text-2); font-size: 12px; }
  dd { margin: 0; overflow-wrap: anywhere; }
  .viewer-loading { padding: 18px; max-width: none; }
  .viewer-problem { margin-block: 12px; align-items: start; }
  .viewer-problem :global(svg) { flex: none; }
  .viewer-problem p { margin-block: 0 8px; }
  .viewer-recovery { display: flex; flex-wrap: wrap; gap: 6px; }
  .viewer-canvas { display: block; width: 100%; }
  .viewer-guide { margin-block: 12px; border-bottom: 1px solid var(--c-border); padding-block: 8px; }
  .viewer-guide summary { cursor: pointer; font-weight: 600; }
</style>
