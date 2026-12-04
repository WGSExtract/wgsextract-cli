<script lang="ts">
  import { onMount } from "svelte";
  import { Search } from "@lucide/svelte";
  import ToolForm from "./ToolForm.svelte";
  import type { Library } from "../library.ts";
  import { readOperations, type Operation } from "./api.ts";
  import { catalog } from "./catalog.ts";
  import { referenceText } from "../references/strings.ts";

  let { route, library, onSubmitted }: { route: string; library?: Library; onSubmitted?: (id: string) => void } = $props();
  const [initial] = catalog;
  const groupOrder = ["Align", "Extract", "Call variants", "Annotate", "Lineage", "Quality", "Files", "Long reads", "Reports"];
  let operations = $state<Operation[]>();
  let failure = $state(false);
  let search = $state("");
  const scope = new AbortController();
  const slug = $derived(route.split("?")[0].split("/")[1]);
  const tool = $derived(slug ? catalog.find((item) => item.slug === slug) : initial);
  const available = $derived(new Map(operations?.map((op) => [op.op, op])));
  const offered = $derived(tool?.ops.filter((op) => available.has(op)) ?? []);
  const query = $derived(new URLSearchParams(route.split("?")[1]));
  const preferred = $derived(query.get("op"));
  const person = $derived(query.get("person"));
  const file = $derived(query.get("file"));
  const selected = $derived(preferred === null ? offered[0] : offered.find((name) => name === preferred));
  const filtered = $derived(catalog.filter((item) =>
    [item.label, item.group, item.keywords ?? "", ...item.ops].some((value) => value.toLowerCase().includes(search.trim().toLowerCase()))));

  async function load() {
    failure = false;
    try { operations = (await readOperations(scope.signal)).ops; }
    catch { if (!scope.signal.aborted) failure = true; }
  }

  onMount(() => {
    void load();
    return () => scope.abort();
  });
</script>

<header class="heading">
  <div>
    <h1>All tools</h1>
    <p>Every operation WGS Extract can run, with all of its options. The common ones are also on each person’s page; this is where to find the rest.</p>
  </div>
  <a href="#references/examples">{referenceText.examplesLink}</a>
</header>

<div class="catalog-layout">
  <nav aria-label="Tool catalog">
    <label class="search"><Search size={16} aria-hidden="true" />
      <input type="search" aria-label="Find a tool" placeholder="Find a tool…" bind:value={search}>
    </label>
    {#if !filtered.length}<p>No tools match this search.</p>{/if}
    {#each groupOrder as group (group)}
      {@const links = filtered.filter((item) => item.group === group)}
      {#if links.length}
        <h2>{group}</h2>
        <ul>
          {#each links as item (item.slug)}
            <li><a href={`#tools/${item.slug}`} aria-current={tool?.slug === item.slug ? "page" : undefined}>{item.label}</a></li>
          {/each}
        </ul>
      {/if}
    {/each}
  </nav>
  <article>
    {#if tool}
      <h2>{tool.label}</h2>
      {#if failure}
        <p role="alert">Could not reach the operation catalog.</p>
        <button type="button" onclick={load}>Try again</button>
      {:else if !operations}
        <p role="status">Loading the operation catalog…</p>
      {:else if !selected}
        <p>This tool is not available on the connected server. Use Classic or update the server.</p>
        {#if offered.length}<a href={`#tools/${tool.slug}`}>Choose an available operation</a>{/if}
      {:else}
        {#if tool.ops.length > 1}
          <label class="operation">Operation
            <select value={selected} onchange={(event) => {
              location.hash = `tools/${tool.slug}?op=${encodeURIComponent(event.currentTarget.value)}`;
            }}>
              {#each tool.ops as op (op)}
                <option value={op} disabled={!available.has(op)}>{op}{available.has(op) ? "" : " (not available)"}</option>
              {/each}
            </select>
          </label>
        {/if}
        {#key `${route}/${selected}`}<ToolForm op={selected} {library} {person} {file} {onSubmitted} />{/key}
      {/if}
    {:else}
      <h2>Tool not found</h2>
      <p>Choose an operation from the catalog.</p>
    {/if}
  </article>
</div>

<style>
  .catalog-layout { display: grid; grid-template-columns: minmax(185px, 220px) minmax(0, 1fr); align-items: start; gap: 18px; }
  nav, article { background: var(--c-surface); border: 1px solid var(--c-border); border-radius: var(--v2-r); }
  nav { padding: 10px; max-height: calc(100dvh - 166px); overflow: auto; position: sticky; top: 10px; }
  .search { display: flex; align-items: center; gap: 6px; border: 1px solid var(--c-border-strong); border-radius: var(--v2-r); padding-inline: 8px; }
  .search :focus-visible { outline-offset: -2px; }
  input { flex: 1; min-width: 0; min-height: var(--v2-h); color: var(--c-text); font: inherit; border: 0; background: transparent; }
  nav h2 { font-size: 12px; color: var(--c-text-3); padding: 0 8px; margin: 14px 0 4px; }
  ul { list-style: none; margin: 0; padding: 0; }
  li a { display: block; padding: 5px 8px; border-radius: var(--v2-r); text-decoration: none; }
  li a:hover { background: var(--c-surface-2); }
  li a[aria-current="page"] { color: var(--c-primary-soft-text); background: var(--c-primary-soft); font-weight: 650; }
  article { padding: 16px; }
  article h2 { margin: 0 0 8px; letter-spacing: -.02em; }
  .operation { display: flex; gap: 8px; align-items: center; font-weight: 600; margin-bottom: 12px; }
  .operation select { min-width: 0; max-width: 100%; }
  @media (max-width: 750px) {
    .catalog-layout { grid-template-columns: minmax(0, 1fr); }
    nav { position: static; max-height: 230px; }
  }
</style>
