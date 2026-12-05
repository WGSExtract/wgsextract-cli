<script lang="ts">
  import { ChevronRight, ExternalLink as ExternalIcon } from "@lucide/svelte";
  import ExternalLink from "./ExternalLink.svelte";
  import glossary from "./content/glossary.json";
  import { learnHref } from "./routes.ts";
  import { text } from "./text.ts";

  type Entry = {
    term: string;
    full?: string;
    aliases: string[];
    short: string;
    more: string;
    learn: string;
    link?: string;
  };
  let {
    anchor,
    showReturn,
    query = $bindable(""),
  }: { anchor?: string; showReturn: boolean; query?: string } = $props();
  const terms = Object.entries<Entry>(glossary)
    .sort(([, a], [, b]) => a.term.localeCompare(b.term, "en", { sensitivity: "base" }))
    .map(([id, entry]) => ({
      id,
      ...entry,
      letter: entry.term.charAt(0).toUpperCase(),
      searchText: [entry.term, entry.full, entry.short, entry.more, ...entry.aliases].join(" ").toLowerCase(),
    }));
  const letters = terms.filter(({ letter }, index) => !index || terms[index - 1].letter !== letter);
  const shown = $derived(terms.filter((term) => term.searchText.includes(query.trim().toLowerCase())));

  function source(href: string) {
    const { hostname } = new URL(href);
    if (["h600.org", "wiki.h600.org", "www.h600.org"].includes(hostname)) return text.h600;
    if (hostname === "samtools.github.io") return text.format;
    if (hostname === "www.ncbi.nlm.nih.gov") return text.ncbi;
    return text.external;
  }
</script>

<section class="v2-section v2-glossary" id="learn-glossary" tabindex="-1" aria-labelledby="glossary-title">
  <div class="v2-section__head">
    <h2 id="glossary-title">{text.glossary}</h2>
    {#if showReturn}<a class="v2-link v2-small" href={learnHref()}>{text.backToLessons}</a>{/if}
  </div>
  <p class="v2-muted">
    Search any acronym or term below; dotted-underlined words in the lessons open these same entries.
  </p>
  <div class="learn-glossary-body">
    <input
      class="learn-search"
      type="search"
      bind:value={query}
      placeholder={text.searchExample}
      aria-label={text.search}
      aria-controls="learn-entries"
    />
    <p class="v2-small v2-muted" role="status">{text.count(shown.length, terms.length)}</p>
    {#if anchor && !Object.hasOwn(glossary, anchor)}
      <p>{text.unknownTerm}</p>
    {/if}
    {#if !query.trim()}
      <nav class="v2-glossary__letters" aria-label={text.letters}>
        {#each letters as { letter, id } (letter)}
          <a class="v2-link" href={learnHref("glossary", id)}>{letter}</a>
        {/each}
      </nav>
    {/if}
    <div id="learn-entries">
      {#each shown as entry (entry.id)}
        <article
          id={`term-${entry.id}`}
          tabindex="-1"
          class:target={entry.id === anchor}
          aria-labelledby={`term-title-${entry.id}`}
        >
          <h3 id={`term-title-${entry.id}`}>
            <a class="v2-link" href={learnHref("glossary", entry.id)}>{entry.term}</a>{entry.full
              ? ` · ${entry.full}`
              : ""}
          </h3>
          <p>{entry.short}</p>
          <p>{entry.more}</p>
          <p class="v2-glossary__links v2-small">
            <a class="v2-link" href={entry.learn}>{text.readLesson}<ChevronRight size={14} aria-hidden="true" /></a>
            {#if entry.link}
              <ExternalLink href={entry.link}>
                {source(entry.link)}
                <ExternalIcon size={13} aria-hidden="true" />
              </ExternalLink>
            {/if}
          </p>
        </article>
      {/each}
    </div>
  </div>
</section>
