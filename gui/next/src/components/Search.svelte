<script lang="ts">
  import { Search, X } from "@lucide/svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import { navigate } from "../router.ts";
  import { catalog } from "../tools/catalog.ts";
  import { compatibleFile } from "../tools/context.ts";
  import { accessText } from "../routes/access/text.ts";
  import { text } from "../strings.ts";
  import { personHref, toolHrefFor } from "../routes/library/model.ts";

  let { people, unassigned, canAdd }: { people: Person[]; unassigned: GenomeFile[]; canAdd: boolean } = $props();
  let dialog: HTMLDialogElement;
  let query = $state("");
  const mac = /Mac|iPhone|iPad/.test(navigator.platform);
  const fileInfoOps = catalog.find(({ slug }) => slug === "file-info")?.ops ?? [];
  const staticPages = $derived(
    [
      [text.library, "/next/"],
      [text.jobs, "/next/jobs"],
      [text.allTools, "/next/tools"],
      [accessText.viewer.title, "/next/viewer"],
      [text.referenceGenomes, "/next/references/genomes"],
      [text.references, "/next/references/data"],
      [text.programTools, "/next/tools/programs"],
      [text.learn, "/next/learn"],
      [accessText.phone.title, "/next/phone"],
      [text.settings, "/next/settings"],
      ...(canAdd ? [[text.add, "/next/add"]] : []),
    ].map(([name, href]) => ({ key: href, name, href, detail: undefined as string | undefined }))
  );

  function matchesTerm(term: string, name: string, detail?: string, keywords?: string): boolean {
    return `${name} ${detail ?? ""} ${keywords ?? ""}`.toLocaleLowerCase().includes(term);
  }

  function fileHref(file: GenomeFile, person?: Person): string {
    const inspect = fileInfoOps.some((op) => compatibleFile(file, op, "input"));
    return inspect ? toolHrefFor("file-info", { person, file }) : person ? personHref(person) : "/next/";
  }

  const results = $derived.by(() => {
    const limit = 30;
    const term = query.trim().toLocaleLowerCase();
    const shown: { key: string; name: string; detail?: string; href: string }[] = [];
    if (!term) {
      for (const person of people) {
        if (shown.length >= limit) return shown;
        shown.push({
          key: `person:${person.id}`,
          name: person.name,
          detail: person.relationship,
          href: personHref(person),
        });
      }
      for (const page of staticPages) {
        if (shown.length >= limit) return shown;
        shown.push(page);
      }
      return shown;
    }
    for (const person of people) {
      if (shown.length >= limit) return shown;
      if (matchesTerm(term, person.name, person.relationship)) {
        shown.push({
          key: `person:${person.id}`,
          name: person.name,
          detail: person.relationship,
          href: personHref(person),
        });
      }
    }
    for (const page of staticPages) {
      if (shown.length >= limit) return shown;
      if (matchesTerm(term, page.name, page.detail)) shown.push(page);
    }
    for (const person of people) {
      for (const file of person.files) {
        if (shown.length >= limit) return shown;
        if (matchesTerm(term, file.name, person.name)) {
          shown.push({ key: `file:${file.id}`, name: file.name, detail: person.name, href: fileHref(file, person) });
        }
      }
    }
    for (const file of unassigned) {
      if (shown.length >= limit) return shown;
      const detail = text.unassigned;
      if (matchesTerm(term, file.name, detail)) {
        shown.push({ key: `file:${file.id}`, name: file.name, detail, href: fileHref(file) });
      }
    }
    for (const { slug, label, group, keywords } of catalog) {
      if (shown.length >= limit) return shown;
      if (matchesTerm(term, label, group, keywords)) {
        shown.push({ key: `tool:${slug}`, name: label, detail: group, href: `/next/tools/${slug}` });
      }
    }
    return shown;
  });

  function open() {
    if (dialog.open) return;
    query = "";
    dialog.showModal();
  }

  function shortcut(event: KeyboardEvent) {
    if (
      (event.metaKey || event.ctrlKey) &&
      event.key.toLowerCase() === "k" &&
      !document.querySelector("dialog[open]")
    ) {
      event.preventDefault();
      open();
    }
  }

  function moveResult(event: KeyboardEvent & { currentTarget: HTMLAnchorElement }) {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    const current = event.currentTarget.parentElement;
    const sibling = event.key === "ArrowDown" ? current?.nextElementSibling : current?.previousElementSibling;
    (sibling?.querySelector("a") ?? (event.key === "ArrowUp" ? dialog.querySelector("input") : null))?.focus();
  }
</script>

<svelte:window onkeydown={shortcut} />
<button
  type="button"
  class="search-trigger"
  title={text.searchLabel}
  aria-label={text.search}
  aria-haspopup="dialog"
  aria-keyshortcuts="Meta+K Control+K"
  onclick={open}
>
  <Search size={16} aria-hidden="true" /><span>{text.search}</span><kbd>{mac ? "⌘K" : "Ctrl K"}</kbd>
</button>
<dialog class="library-dialog search-dialog" aria-label={text.searchLabel} bind:this={dialog}>
  <div class="search-field">
    <Search size={17} aria-hidden="true" />
    <!-- svelte-ignore a11y_autofocus (The user explicitly opened the search palette.) -->
    <input
      autofocus
      type="search"
      aria-label={text.searchLabel}
      placeholder={text.searchLabel}
      bind:value={query}
      onkeydown={(event) => {
        if (event.key === "Enter" && results[0]) {
          navigate(results[0].href);
          dialog.close();
        }
        if (event.key === "ArrowDown" && results.length) {
          event.preventDefault();
          dialog.querySelector<HTMLAnchorElement>("li a")?.focus();
        }
      }}
    />
    <button class="quiet" type="button" aria-label={text.close} onclick={() => dialog.close()}>
      <X size={16} aria-hidden="true" />
    </button>
  </div>
  {#if results.length}
    <ul class="search-results">
      {#each results as result (result.key)}
        <li>
          <a href={result.href} onkeydown={moveResult} onclick={() => dialog.close()}>
            {result.name}{#if result.detail}<small>{result.detail}</small>{/if}
          </a>
        </li>
      {/each}
    </ul>
  {:else}
    <p class="search-empty" role="status">{text.noSearchResults}</p>
  {/if}
</dialog>

<style>
  .search-trigger,
  .search-field {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .search-trigger {
    flex: 0 1 280px;
    min-width: max-content;
    height: 30px;
    border: 1px solid var(--c-border);
    background: var(--c-surface);
    color: var(--c-text-3);
    padding: 0 8px;
    border-radius: 7px;
    text-align: start;
    cursor: pointer;
  }
  .search-trigger:hover {
    border-color: var(--c-border-strong);
  }
  kbd {
    font: 11px var(--font-mono);
    margin-inline-start: auto;
    padding: 2px 4px;
    border: 1px solid var(--c-border-strong);
    border-radius: 4px;
  }
  .search-dialog {
    margin-block-start: min(20vh, 160px);
  }
  .search-field {
    padding: 9px 14px;
    border-bottom: 1px solid var(--c-border);
  }
  input {
    flex: 1;
    min-inline-size: 0;
    border: 0;
    background: transparent;
    color: var(--c-text);
    font: inherit;
    padding: 5px;
  }
  .search-results {
    list-style: none;
    margin: 0;
    padding: 6px;
    max-block-size: 45vh;
    overflow-y: auto;
  }
  .search-results a {
    display: flex;
    align-items: baseline;
    gap: 8px;
    padding: 6px 12px;
    color: var(--c-text);
    border-radius: var(--v2-r);
    text-decoration: none;
  }
  .search-results a:hover,
  .search-results a:focus-visible {
    background: var(--c-surface-2);
  }
  .search-results small {
    color: var(--c-text-3);
  }
  .search-empty {
    padding-inline: 14px;
  }
  @media (max-width: 800px) {
    .search-trigger {
      flex: none;
      justify-content: center;
      inline-size: var(--touch-target);
      block-size: var(--touch-target);
    }
    .search-trigger span,
    kbd {
      display: none;
    }
    .search-dialog {
      margin-block-start: calc(env(safe-area-inset-top) + var(--sp-3));
    }
    .search-results a {
      align-items: center;
      min-block-size: var(--touch-target);
      overflow-wrap: anywhere;
    }
  }
</style>
