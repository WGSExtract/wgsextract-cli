<script lang="ts">
  import { Search, X } from "@lucide/svelte";
  import type { Person } from "../../library.ts";
  import { accessText } from "../access/text.ts";
  import { text } from "../../strings.ts";
  import { personHref } from "./model.ts";

  let { people, canAdd }: { people: Person[]; canAdd: boolean } = $props();
  let dialog: HTMLDialogElement;
  let query = $state("");
  const mac = /Mac|iPhone|iPad/.test(navigator.platform);
  const entries = $derived([
    ...people.map((person) => ({ name: person.name, detail: person.relationship, href: personHref(person.id) })),
    ...[
      [text.library, "#library"], [text.jobs, "#jobs"], [text.allTools, "#tools"],
      [text.references, "#references"], [accessText.viewer.title, "#viewer"], [text.learn, "#learn"],
      [accessText.phone.title, "#phone"], [text.settings, "#settings"], ...(canAdd ? [[text.add, "#add"]] : []),
    ].map(([name, href]) => ({ name, href, detail: undefined })),
  ]);
  const results = $derived(entries.filter(({ name, detail }) =>
    `${name} ${detail ?? ""}`.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase())).slice(0, 30));

  function open() {
    if (dialog.open) return;
    query = "";
    dialog.showModal();
  }

  function shortcut(event: KeyboardEvent) {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      open();
    }
  }
</script>

<svelte:window onkeydown={shortcut} />
<button type="button" class="search-trigger" aria-keyshortcuts="Meta+K Control+K" onclick={open}>
  <Search size={16} aria-hidden="true" />{text.search}<kbd>{mac ? "⌘K" : "Ctrl K"}</kbd>
</button>
<dialog class="library-dialog search-dialog" aria-label={text.searchLabel} bind:this={dialog}>
  <div class="search-field">
    <Search size={17} aria-hidden="true" />
    <!-- svelte-ignore a11y_autofocus (The user explicitly opened the search palette.) -->
    <input autofocus type="search" aria-label={text.searchLabel} placeholder={text.searchLabel} bind:value={query}
      onkeydown={(event) => {
        if (event.key === "Enter" && results[0]) { location.hash = results[0].href; dialog.close(); }
        if (event.key === "ArrowDown") dialog.querySelector<HTMLAnchorElement>("li a")?.focus();
      }} />
    <button class="quiet" type="button" aria-label={text.close} onclick={() => dialog.close()}><X size={16} aria-hidden="true" /></button>
  </div>
  {#if results.length}
    <ul class="search-results">
      {#each results as result (result.href)}
        <li><a href={result.href} onclick={() => dialog.close()}>{result.name}{#if result.detail}<small>{result.detail}</small>{/if}</a></li>
      {/each}
    </ul>
  {:else}
    <p class="search-empty" role="status">{text.noSearchResults}</p>
  {/if}
</dialog>

<style>
  .search-trigger, .search-field { display: flex; align-items: center; gap: 8px; }
  .search-trigger { width: min(280px, 42vw); min-height: 30px; border: 1px solid var(--c-border); background: var(--c-surface); color: var(--c-text-3); padding: 3px 8px; border-radius: var(--v2-r); text-align: start; cursor: pointer; }
  .search-trigger:hover { border-color: var(--c-border-strong); }
  kbd { font: 11px var(--font-mono); margin-inline-start: auto; padding: 2px 4px; border: 1px solid var(--c-border-strong); border-radius: 4px; }
  .search-dialog { margin-block-start: min(20vh, 160px); }
  .search-field { padding: 9px 14px; border-bottom: 1px solid var(--c-border); }
  input { flex: 1; min-inline-size: 0; border: 0; background: transparent; color: var(--c-text); font: inherit; padding: 5px; }
  .search-results { list-style: none; margin: 0; padding: 6px; max-block-size: 45vh; overflow-y: auto; }
  .search-results a { display: flex; align-items: baseline; gap: 8px; padding: 6px 12px; color: var(--c-text); border-radius: var(--v2-r); text-decoration: none; }
  .search-results a:hover, .search-results a:focus-visible { background: var(--c-surface-2); }
  .search-results small { color: var(--c-text-3); }
  .search-empty { padding-inline: 14px; }
</style>
