<script lang="ts">
  import { message } from "../locale.ts";
  import { onMount, tick } from "svelte";
  import { SvelteURLSearchParams } from "svelte/reactivity";
  import { ArrowRight, Search } from "@lucide/svelte";
  import { desktopLocation } from "../desktop-location.ts";
  import { ApiError, readArtifact } from "./api.ts";
  import { formatValue, humanKey } from "./result-values.ts";

  type Variants = { rows: Record<string, unknown>[]; next_cursor?: string | null; disclaimer?: unknown };
  type Report = Record<string, unknown> & { sections?: Record<string, { status?: unknown; summary?: unknown }> };
  let { id, kind }: { id: string; kind: "report" | "variants" } = $props();
  const { remote } = desktopLocation();
  let variants = $state<Variants>();
  let report = $state<Report>();
  let section = $state<Report>();
  let selected = $state("");
  let sectionHeading = $state<HTMLHeadingElement>();
  let loading = $state(false);
  let error = $state("");
  let filter = $state("gene");
  let term = $state("");
  let applied = new URLSearchParams();
  const scope = new AbortController();
  const preferred = ["chrom", "pos", "ref", "alt", "rsid", "gene", "genotype", "clinvar_significance"];
  const noticeKeys = ["disclaimer", "advisory", "note", "unassessed_variant_classes", "error", "warnings"];
  const separateKeys = ["path", "sample", "generated", ...noticeKeys];
  const columns = $derived.by(() => {
    const keys = [...new Set(variants?.rows.flatMap(Object.keys) ?? [])];
    return [...preferred.filter((key) => keys.includes(key)), ...keys.filter((key) => !preferred.includes(key))];
  });

  onMount(() => {
    void load(new URLSearchParams());
    return () => scope.abort();
  });

  async function load(query: URLSearchParams) {
    if (loading) return;
    loading = true;
    error = "";
    try {
      if (kind === "variants") variants = await readArtifact<Variants>(id, kind, query, scope.signal, remote());
      else if (query.size) section = await readArtifact<Report>(id, kind, query, scope.signal, remote());
      else report = await readArtifact<Report>(id, kind, query, scope.signal, remote());
    } catch (e) {
      if (!scope.signal.aborted)
        error = e instanceof ApiError ? e.message : message("next.ui.tools.artifactReader.could-not-read");
    } finally {
      loading = false;
    }
  }

  function search(event: SubmitEvent) {
    event.preventDefault();
    applied = new URLSearchParams(term.trim() ? { [filter]: term.trim() } : {});
    variants = undefined;
    void load(applied);
  }

  function next(cursor: string) {
    const query = new SvelteURLSearchParams(applied);
    query.set("cursor", cursor);
    void load(query);
  }

  async function openSection(key: string) {
    selected = key;
    section = undefined;
    await load(new URLSearchParams({ section: key }));
    await tick();
    sectionHeading?.focus();
  }

  function noticeText(key: string, value: unknown) {
    if (key === "warnings" && value && typeof value === "object" && "message" in value) {
      return formatValue(value.message);
    }
    if (key === "unassessed_variant_classes" && value && typeof value === "object") {
      return message("next.ui.tools.artifactReader.not-assessed-classes", {
        classes: Object.values(value).map(formatValue).join(" "),
      });
    }
    return key === "error"
      ? message("next.ui.tools.artifactReader.failed-value", { value: formatValue(value) })
      : formatValue(value);
  }
</script>

<section
  class="reader"
  aria-label={kind === "variants"
    ? message("next.ui.tools.artifactReader.search-saved-variants")
    : message("next.ui.tools.artifactReader.read-saved-report")}
>
  <h3>
    {kind === "variants"
      ? message("next.ui.tools.artifactReader.search-saved-variants")
      : message("next.ui.tools.artifactReader.read-saved-report")}
  </h3>
  {#if kind === "variants"}
    <form class="filters" onsubmit={search}>
      <label>
        {message("next.ui.tools.artifactReader.filter-by")}
        <select class="tool-input" bind:value={filter} disabled={loading}>
          <option value="gene">{message("next.ui.tools.artifactReader.gene")}</option><option value="rsid">
            {message("next.ui.tools.artifactReader.rsid")}
          </option><option value="region">{message("next.ui.tools.artifactReader.region")}</option>
          <option value="clinvar">{message("next.ui.tools.artifactReader.clinvar-significance")}</option>
        </select>
      </label>
      <label>
        {message("next.ui.tools.artifactReader.search-value")}
        <input class="tool-input" bind:value={term} disabled={loading} />
      </label>
      <button class="ui-button" type="submit" disabled={loading}>
        <Search size={16} aria-hidden="true" />
        {message("next.ui.tools.artifactReader.search")}
      </button>
    </form>
  {/if}
  {#if loading}<p role="status">{message("next.ui.tools.artifactReader.reading-saved-artifact")}</p>{/if}
  {#if error}<p role="alert">{error}</p>{/if}
  {#if kind === "variants" && variants}
    {#if variants.disclaimer}<p>{formatValue(variants.disclaimer)}</p>{/if}
    {#if variants.rows.length}
      <!-- svelte-ignore a11y_no_noninteractive_tabindex (the wide table needs keyboard scrolling) -->
      <div
        class="sheet table-scroll"
        tabindex="0"
        role="region"
        aria-label={message("next.ui.tools.artifactReader.variant-rows")}
      >
        <table class="data-table">
          <thead>
            <tr>
              {#each columns as key (key)}<th scope="col">{humanKey(key)}</th>{/each}
            </tr>
          </thead>
          <tbody>
            {#each variants.rows as row, index (index)}
              <tr>
                {#each columns as key (key)}<td>{formatValue(row[key])}</td>{/each}
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    {:else}<p>{message("next.ui.tools.artifactReader.no-variants-match-these-filters")}</p>{/if}
    <div class="reader-actions">
      {#if variants.next_cursor}
        <button
          class="ui-button"
          type="button"
          disabled={loading}
          onclick={() => variants?.next_cursor && next(variants.next_cursor)}
        >
          {message("next.ui.tools.artifactReader.next-page")}
          <ArrowRight size={16} aria-hidden="true" />
        </button>
      {/if}
    </div>
  {:else if report}
    {#if report.disclaimer}<p>{formatValue(report.disclaimer)}</p>{/if}
    {#if report.sections && Object.keys(report.sections).length}
      <div class="sheet sections">
        {#each Object.entries(report.sections) as [key, value] (key)}
          <button
            type="button"
            class="section"
            disabled={loading}
            aria-pressed={selected === key}
            onclick={() => openSection(key)}
          >
            <span><strong>{humanKey(key)}</strong><small>{formatValue(value.summary)}</small></span>
            <span>
              {typeof value.status === "string"
                ? humanKey(value.status)
                : message("next.ui.tools.artifactReader.unknown")}
            </span>
          </button>
        {/each}
      </div>
    {:else}<p>{message("next.ui.tools.artifactReader.no-sections-were-reported")}</p>{/if}
    {#if section}
      <h4 tabindex="-1" bind:this={sectionHeading}>{humanKey(selected)}</h4>
      {#each noticeKeys as key (key)}
        {@const value = section[key]}
        {@const notices = Array.isArray(value) ? value : value ? [value] : []}
        {#each notices as notice, index (index)}
          <p class="notice">{noticeText(key, notice)}</p>
        {/each}
      {/each}
      {#each Object.entries(section).filter(([key]) => !separateKeys.includes(key)) as [key, value] (key)}
        <div class="finding">
          <strong>{humanKey(key)}</strong>
          {#if Array.isArray(value)}
            {#if value.length}<ul>
                {#each value as item, index (index)}<li>{formatValue(item)}</li>{/each}
              </ul>
            {:else}<p>{message("next.ui.tools.artifactReader.none-reported")}</p>{/if}
          {:else}<p>{formatValue(value)}</p>{/if}
        </div>
      {/each}
    {/if}
  {/if}
</section>

<style>
  .reader {
    margin-top: 16px;
    border-top: 1px solid var(--c-border);
    padding-top: 12px;
  }
  h3 {
    margin: 0 0 10px;
  }
  .filters {
    display: flex;
    align-items: end;
    gap: 8px;
    flex-wrap: wrap;
    margin-bottom: 12px;
  }
  .filters label {
    display: grid;
    gap: 3px;
    font-size: 13px;
  }
  .reader-actions {
    margin-top: 8px;
  }
  th,
  td {
    white-space: nowrap;
  }
  .section {
    display: flex;
    justify-content: space-between;
    gap: 12px;
    width: 100%;
    padding: 9px 12px;
    border: 0;
    background: transparent;
    color: var(--c-text);
    text-align: start;
    overflow-wrap: anywhere;
  }
  .section + .section,
  .finding + .finding {
    border-top: 1px solid var(--c-border);
  }
  .section:hover {
    background: var(--c-surface-2);
  }
  .section[aria-pressed="true"] {
    background: var(--c-primary-soft);
    color: var(--c-primary-soft-text);
  }
  .section:focus-visible {
    outline-offset: -2px;
  }
  .section small {
    display: block;
    color: var(--c-text-2);
  }
  .finding {
    padding: 8px 0;
    overflow-wrap: anywhere;
  }
  .finding p,
  .finding ul {
    margin: 3px 0;
  }
</style>
