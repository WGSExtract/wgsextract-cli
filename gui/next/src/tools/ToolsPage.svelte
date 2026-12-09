<script lang="ts">
  import { message } from "../locale.ts";
  import { onMount, tick } from "svelte";
  import { MediaQuery } from "svelte/reactivity";
  import {
    ArrowRightLeft,
    ArrowUpDown,
    ChevronDown,
    File,
    Folder,
    HeartPulse,
    ListChecks,
    Pill,
    Search,
    ShieldCheck,
    Table2,
    Wrench,
  } from "@lucide/svelte";
  import WgseIcon from "../icons/WgseIcon.svelte";
  import { toolGroupIcon, toolIcon } from "../icons/wgse-icons.ts";
  import ToolForm from "./ToolForm.svelte";
  import CommonTasks from "./CommonTasks.svelte";
  import JobReceipt from "./JobReceipt.svelte";
  import { readOperations, type Operation } from "./api.ts";
  import { catalog, groupOrder, linksInGroup, operationLabels, toolGroup } from "./catalog.ts";
  import { recipeFor, scoresOp } from "./recipes.ts";
  import { libraryChoices, sourceFormats } from "./context.ts";
  import type { Library } from "../library.ts";
  import type { Job, JobsApi } from "../jobs/api.ts";
  import { operationLabel } from "../jobs/details.ts";
  import { referenceText } from "../references/strings.ts";
  import type { BatchPlan } from "../batch/plan.ts";
  import type { createBatchRun } from "../batch/run.svelte.ts";
  import CallerMatrix from "../caller-batch/CallerMatrix.svelte";
  import { entrySlugs } from "../caller-batch/matrix.ts";
  import ModeChooser from "./ModeChooser.svelte";
  import { compactRecipes } from "./compatibility.ts";
  import GenePage from "./gene/GenePage.svelte";
  import type { OpenViewer } from "../routes/access/viewer.ts";
  import { toolHrefFor } from "../routes/library/model.ts";
  import { navigate, parseRoute, routeFileKeys } from "../router.ts";
  import { buildKeyMap, resolveBySlug, resolveJobRoute, resolveManyBySlug } from "../slugs.ts";
  import { text } from "../strings.ts";
  import "./tools.css";
  // Stack the catalog above the form when the page is narrow, or when the
  // drawer navigation leaves a wide but touch-sized screen.
  const drawerLayout = new MediaQuery("(max-width: 800px)");
  let layoutWidth = $state(0);
  const stacked = $derived(drawerLayout.current || (layoutWidth > 0 && layoutWidth <= 720));

  let {
    route,
    library,
    jobsApi,
    jobs,
    jobsReady = true,
    onSubmitted,
    openViewer,
    batch,
    confirmBatch,
  }: {
    route: string;
    library?: Library;
    jobsApi: JobsApi;
    jobs?: ReadonlyMap<string, Job>;
    jobsReady?: boolean;
    onSubmitted?: (id: string) => void;
    openViewer?: OpenViewer;
    batch: ReturnType<typeof createBatchRun>;
    confirmBatch: (plan: BatchPlan, opener: HTMLElement) => void;
  } = $props();
  const [initial] = catalog;
  let operations = $state<Operation[]>();
  let failure = $state(false);
  let search = $state("");
  let expanded = $state(false);
  let list: HTMLDivElement;
  const scope = new AbortController();
  const parsed = $derived(parseRoute(route));
  const slug = $derived(parsed.toolSlug);
  const tool = $derived(slug ? catalog.find((item) => item.slug === slug) : initial);
  const available = $derived(new Map(operations?.map((op) => [op.op, op])));
  const toolOps = $derived(tool?.slug === "scores" ? [scoresOp, ...tool.ops] : (tool?.ops ?? []));
  const offered = $derived(toolOps.filter((op) => available.has(op)));
  const query = $derived(parsed.query);
  const preferred = $derived(query.get("op"));
  const personSlug = $derived(parsed.toolPersonSlug);
  const fileSlug = $derived(parsed.toolFileSlug);
  const personLookup = $derived(
    personSlug && personSlug !== "unassigned"
      ? resolveBySlug(library?.people ?? [], personSlug)
      : ({ status: "empty" } as const)
  );
  const personObj = $derived(personLookup.status === "matched" ? personLookup.item : undefined);
  const person = $derived(personObj?.id ?? (personSlug && personSlug !== "unassigned" ? personSlug : null));
  const allFiles = $derived(library ? [...library.people.flatMap((entry) => entry.files), ...library.unassigned] : []);
  const fileKeys = $derived.by(() => {
    const shared = routeFileKeys();
    if (allFiles.every((entry) => shared.has(entry.id))) return shared;
    return buildKeyMap(
      allFiles.map((entry) => entry.id),
      shared
    );
  });
  const fileLookup = $derived(
    fileSlug
      ? personSlug === "unassigned"
        ? resolveBySlug(library?.unassigned ?? [], fileSlug, fileKeys)
        : personObj
          ? resolveBySlug(personObj.files, fileSlug, fileKeys)
          : ({ status: "empty" } as const)
      : ({ status: "empty" } as const)
  );
  const fileObj = $derived(fileLookup.status === "matched" ? fileLookup.item : undefined);
  const file = $derived(fileObj?.id ?? fileSlug ?? null);
  const sourceLookups = $derived.by(() => {
    if (!query.has("source")) return undefined;
    return resolveManyBySlug(allFiles, query.getAll("source").filter(Boolean), fileKeys);
  });
  const linkedFiles = $derived(
    sourceLookups?.map(({ item, lookup }) => (lookup.status === "matched" ? lookup.item.id : item))
  );
  const linkAmbiguous = $derived(
    library !== undefined &&
      (personLookup.status === "ambiguous" ||
        fileLookup.status === "ambiguous" ||
        Boolean(sourceLookups?.some(({ lookup }) => lookup.status === "ambiguous")))
  );
  const receiptSlug = $derived(query.get("receipt"));
  const receiptLookup = $derived(resolveJobRoute(receiptSlug, jobs?.values() ?? [], jobsReady));
  const receiptAmbiguous = $derived(receiptLookup.status === "ambiguous");
  const receipt = $derived(receiptLookup.status === "matched" ? receiptLookup.id : null);
  const receiptResolving = $derived(receiptLookup.status === "resolving");
  const matrixEntry = $derived(tool && entrySlugs.has(tool.slug));
  const matrixMode = $derived(matrixEntry && query.get("callers") === "several");
  const librarySource = $derived(libraryChoices(library, person).find((item) => item.file.id === file));
  const inspection = $derived(
    tool?.slug === "file-info" && librarySource
      ? offered.find((op) => sourceFormats(op, "input").includes(librarySource.file.tag.toUpperCase()))
      : undefined
  );
  const selected = $derived(
    preferred === null ? (inspection ?? offered[0]) : offered.find((name) => name === preferred)
  );
  const filtered = $derived(
    catalog.filter((item) =>
      [item.label, toolGroup(item.group), item.group, item.keywords ?? "", ...item.ops].some((value) =>
        value.toLowerCase().includes(search.trim().toLowerCase())
      )
    )
  );

  async function load() {
    failure = false;
    try {
      operations = (await readOperations(scope.signal)).ops;
    } catch {
      if (!scope.signal.aborted) failure = true;
    }
  }

  onMount(() => {
    void load();
    return () => scope.abort();
  });

  function toolRoute(targetSlug: string, op?: string, matrix = false) {
    return toolHrefFor(targetSlug, {
      person: personObj,
      personSegment: personObj || personSlug === "unassigned" ? undefined : personSlug,
      file: fileObj,
      fileSegment: fileObj ? undefined : fileSlug,
      op,
      callers: matrix ? "several" : undefined,
    });
  }

  const lucideGroupIcons: Record<string, typeof File> = {
    Files: Folder,
    Reports: ListChecks,
  };
  const lucideToolIcons: Record<string, typeof File> = {
    "convert-format": ArrowRightLeft,
    "sort-index": ArrowUpDown,
    "repair-ftdna": Wrench,
    "sign-verify": ShieldCheck,
    contamination: ShieldCheck,
    clinvar: HeartPulse,
    pharmacogenomics: Pill,
    pharmgkb: Pill,
    "variant-table": Table2,
    multiqc: ListChecks,
    "batch-file": ListChecks,
    "panel-audit": ListChecks,
  };

  function lucideIconForTool(slug: string) {
    return lucideToolIcons[slug] ?? File;
  }

  $effect(() => {
    const current = tool?.slug;
    if (!current) return;
    void tick().then(() => {
      const active = list?.querySelector<HTMLAnchorElement>('[aria-current="page"]');
      if (!active || !list.clientHeight) return;
      const box = list.getBoundingClientRect();
      const item = active.getBoundingClientRect();
      if (item.top < box.top || item.bottom > box.bottom) {
        const group = active.closest("ul")?.previousElementSibling?.getBoundingClientRect();
        const top = group && item.bottom - group.top <= list.clientHeight ? group.top : item.top;
        list.scrollTop += top - box.top;
      }
    });
  });
</script>

{#snippet catalogIcon(wgse: ReturnType<typeof toolIcon>, Fallback: typeof File, size = 16)}
  {#if wgse}
    <WgseIcon name={wgse} {size} aria-hidden="true" />
  {:else}
    <Fallback {size} aria-hidden="true" />
  {/if}
{/snippet}

<header class="heading">
  <div>
    <h1>{message("next.ui.tools.toolsPage.all-tools")}</h1>
    <p>
      {message("next.ui.tools.toolsPage.every-operation-wgs-extract-can-run")}
    </p>
  </div>
</header>

<CommonTasks current={tool?.slug} href={(nextSlug: string) => toolRoute(nextSlug)} />

<div class="catalog-layout" class:stacked bind:clientWidth={layoutWidth}>
  <nav aria-label={message("next.ui.tools.toolsPage.tool-catalog")} class:expanded>
    <button
      type="button"
      class="ui-button catalog-toggle"
      aria-expanded={expanded}
      aria-controls="tool-catalog"
      onclick={() => (expanded = !expanded)}
    >
      <span>
        {message("next.ui.tools.toolsPage.tool")}
        <strong>{tool?.label ?? message("next.ui.tools.toolsPage.none-selected")}</strong>
      </span>
      {message("next.ui.tools.toolsPage.change")}
      <ChevronDown size={16} aria-hidden="true" />
    </button>
    <div id="tool-catalog">
      <label class="search">
        <Search size={16} aria-hidden="true" />
        <input
          type="search"
          aria-label={message("next.ui.tools.toolsPage.find-a-tool")}
          placeholder={message("next.ui.tools.toolsPage.filter-tools")}
          bind:value={search}
        />
      </label>
      <div class="catalog-links" bind:this={list}>
        {#if !filtered.length}<p>{message("next.ui.tools.toolsPage.no-tools-match-this-search")}</p>{/if}
        {#each groupOrder as group (group)}
          {@const links = linksInGroup(group, filtered)}
          {#if links.length}
            <h2 class:current={tool?.group === group}>
              {@render catalogIcon(toolGroupIcon(group), lucideGroupIcons[group] ?? Folder)}
              <span>{toolGroup(group)}</span>
            </h2>
            <ul>
              {#each links as item (item.slug)}
                <li>
                  <a
                    href={toolRoute(item.slug)}
                    aria-current={tool?.slug === item.slug ? "page" : undefined}
                    onclick={() => {
                      expanded = false;
                      search = "";
                    }}
                  >
                    {@render catalogIcon(toolIcon(item.slug), lucideIconForTool(item.slug))}
                    <span>{item.label}</span>
                  </a>
                </li>
              {/each}
            </ul>
          {/if}
        {/each}
        <a class="ui-button example-link" data-size="small" href="/next/references/examples">
          {referenceText.examplesLink}
        </a>
      </div>
    </div>
  </nav>
  <article>
    {#if tool}
      <h2 class="tool-heading">
        {@render catalogIcon(toolIcon(tool.slug), lucideIconForTool(tool.slug), 18)}
        <span>{tool.label}</span>
      </h2>
      {#if linkAmbiguous}
        <p role="alert">{text.linkAmbiguous}</p>
        <a class="back" href={`/next/tools/${tool.slug}`}>
          {message("next.ui.tools.toolsPage.back-to-tool-options")}
        </a>
      {:else if tool.slug === "gene" && openViewer && receiptSlug === null && (!preferred || preferred === "info/gene")}
        {#if (!personSlug && !fileSlug) || library !== undefined}
          {#key `${route}:${person ?? ""}:${file ?? ""}`}<GenePage {library} {person} {file} {openViewer} />{/key}
        {:else}
          <p role="status">{message("next.ui.tools.toolsPage.loading-the-operation-catalog")}</p>
        {/if}
      {:else if failure}
        <p role="alert">{message("next.ui.tools.toolsPage.could-not-reach-the-operation-catalog")}</p>
        <button type="button" class="ui-button" onclick={load}>{message("next.ui.tools.toolsPage.try-again")}</button>
      {:else if !operations || receiptResolving}
        <p role="status">{message("next.ui.tools.toolsPage.loading-the-operation-catalog")}</p>
      {:else if receiptAmbiguous}
        <a class="back" href={toolRoute(tool.slug, selected)}>
          {message("next.ui.tools.toolsPage.back-to-tool-options")}
        </a>
        <p role="alert">{text.jobAmbiguous}</p>
      {:else if matrixMode && receipt === null}
        <a class="back" href={toolRoute(tool.slug, selected)}>{message("next.callers.back")}</a>
        {#key route}
          <CallerMatrix {route} {available} {library} {person} {file} {batch} confirm={confirmBatch} />
        {/key}
      {:else if !selected}
        <p>
          {preferred
            ? message("next.ui.tools.toolsPage.the-connected-server-does-not-offer", { preferred: preferred })
            : message("next.ui.tools.toolsPage.the-connected-server-does-not-offer-2", {
                value1: tool.ops.join(" or "),
              })}
        </p>
        {#if offered.length}<a class="ui-button" data-size="small" href={toolRoute(tool.slug)}>
            {message("next.ui.tools.toolsPage.choose-an-available-operation")}
          </a>
        {:else}<p>{message("next.ui.tools.toolsPage.try-classic-or-update-the-cli")}</p>{/if}
      {:else if receipt !== null}
        <a class="back" href={toolRoute(tool.slug, selected)}>
          {message("next.ui.tools.toolsPage.back-to-tool-options")}
        </a>
        {#if /^[A-Za-z0-9-]{1,64}$/.test(receipt)}
          {#key route}<JobReceipt id={receipt} op={selected} api={jobsApi} {openViewer} reader />{/key}
        {:else}<p role="alert">{message("next.ui.tools.toolsPage.this-is-not-a-valid-job")}</p>{/if}
      {:else}
        {#if matrixEntry}
          <a class="ui-button" href={toolRoute(tool.slug, selected, true)}>{message("next.callers.mode")}</a>
        {/if}
        {#if toolOps.length > 1}
          <div class="operation">
            <ModeChooser
              segmented={compactRecipes.has(selected)}
              label={tool.slug === "scores"
                ? message("next.recipe.annotationMode")
                : tool.slug === "convert-format" || tool.slug === "mtdna"
                  ? message("next.recipe.outputMode")
                  : message("next.recipe.operation")}
              value={selected}
              options={toolOps.map((op) => ({
                value: op,
                label:
                  tool?.slug === "scores" && op === scoresOp
                    ? message("next.recipe.combineScores")
                    : (operationLabels[op] ?? recipeFor(op, tool?.slug ?? "")?.action ?? operationLabel(op)),
                disabled: !available.has(op),
              }))}
              change={(op: string) => {
                if (tool) navigate(toolRoute(tool.slug, op));
              }}
            />
          </div>
        {/if}
        {#key `${route}/${selected}`}
          <ToolForm
            op={selected}
            slug={tool.slug}
            {library}
            {jobsApi}
            {person}
            {file}
            {linkedFiles}
            repair={query.get("repair")}
            {onSubmitted}
          />
        {/key}
      {/if}
    {:else}
      <h2>{message("next.ui.tools.toolsPage.tool-not-found")}</h2>
      <p>{message("next.ui.tools.toolsPage.choose-an-operation-from-the-catalog")}</p>
    {/if}
  </article>
</div>

<style>
  .catalog-layout {
    --tool-catalog-width: 214px;
    --tool-gap: clamp(20px, 3vw, 38px);
    display: grid;
    grid-template-columns: var(--tool-catalog-width) minmax(0, 1fr);
    align-items: start;
    gap: var(--tool-gap);
  }
  nav {
    position: sticky;
    inset-block-start: var(--sp-3);
  }
  .catalog-links {
    margin-block-start: var(--sp-2);
    max-block-size: calc(100dvh - 230px);
    overflow: auto;
    scrollbar-gutter: stable;
  }
  .catalog-toggle {
    display: none;
  }
  .search {
    display: flex;
    align-items: center;
    gap: 6px;
    background: var(--c-surface);
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
    padding-inline: 8px;
  }
  .search :focus-visible {
    outline-offset: -2px;
  }
  input {
    flex: 1;
    min-width: 0;
    min-height: var(--v2-h);
    color: var(--c-text);
    font: inherit;
    border: 0;
    background: transparent;
  }
  nav h2 {
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: var(--fs-xs);
    color: var(--c-text-3);
    margin: var(--sp-3) 0 var(--sp-1);
  }
  nav h2 :global(svg) {
    flex: none;
  }
  nav h2.current {
    color: var(--c-primary);
  }
  ul {
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .example-link {
    margin: 14px 0;
    align-self: start;
  }
  li a {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 5px 10px;
    border-radius: var(--v2-r);
    text-decoration: none;
    color: var(--c-text-2);
  }
  li a :global(svg) {
    flex: none;
  }
  li a span {
    min-width: 0;
  }
  li a:focus-visible {
    outline-offset: -2px;
  }
  li a:hover {
    background: var(--c-surface-2);
  }
  li a[aria-current="page"] {
    color: var(--c-primary-soft-text);
    background: var(--c-primary-soft);
    font-weight: 650;
  }
  article {
    min-width: 0;
  }
  article h2 {
    margin: 0 0 var(--section-heading-gap);
    font-size: var(--subheading-size);
    line-height: var(--heading-leading);
  }
  article h2.tool-heading {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  article h2.tool-heading :global(svg) {
    flex: none;
  }
  .operation {
    display: flex;
    gap: 8px;
    align-items: center;
    font-weight: 600;
    margin-bottom: 12px;
  }
  .catalog-layout.stacked {
    grid-template-columns: minmax(0, 1fr);
  }
  .stacked nav {
    position: static;
  }
  .stacked .catalog-toggle {
    display: flex;
    width: 100%;
  }
  .stacked .catalog-toggle span {
    margin-inline-end: auto;
    text-align: start;
  }
  .stacked nav:not(.expanded) #tool-catalog {
    display: none;
  }
  .stacked #tool-catalog {
    margin-top: 8px;
  }
  .stacked .catalog-links {
    max-block-size: 245px;
  }
  @media (max-width: 800px), (pointer: coarse) {
    li a {
      display: flex;
      align-items: center;
      min-block-size: var(--touch-target);
    }
  }
</style>
