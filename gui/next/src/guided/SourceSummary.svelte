<script lang="ts">
  import { Info } from "@lucide/svelte";
  import TermLink from "../routes/learn/TermLink.svelte";
  import Avatar from "../components/Avatar.svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import { buildName, fileDepth } from "../routes/library/model.ts";
  import { bytes } from "../jobs/format.ts";
  import { message } from "../locale.ts";

  let {
    file,
    person,
    label = "Made from",
    caveat,
  }: {
    file: GenomeFile;
    person?: Pick<Person, "id" | "name" | "avatar">;
    label?: string;
    caveat?: string;
  } = $props();
  const build = $derived(buildName(file.build));
  const mean = $derived(fileDepth(file));
  const facts = $derived(
    [
      build && file.ref && file.ref !== build ? `${build} (${file.ref})` : build || file.ref,
      mean ? message("next.coverage.sourceMean", { depth: mean }) : undefined,
      file.size_gb > 0 ? bytes(file.size_gb * 1e9) : undefined,
    ].filter(Boolean)
  );
</script>

<div class="guided-source-summary" class:with-person={Boolean(person)}>
  {#if person}
    <Avatar {person} size={64} class="guided-source-avatar" />
  {/if}
  <div class="guided-source-summary-body">
    <div class="guided-source-name">
      <span>{label}</span>
      {#if caveat}
        <TermLink mode="tooltip" term="depth" definition={caveat}>
          <Info size={16} aria-hidden="true" />
          <span class="visually-hidden">{message("next.coverage.meanDepth")}</span>
        </TermLink>
      {/if}
      {#if person}<strong class="guided-source-person">{person.name}</strong>{/if}
      <span class="tag" data-kind="plain">{file.tag}</span>
      <code><bdi>{file.name}</bdi></code>
    </div>
    {#if facts.length}
      <ul class="guided-source-facts" role="list">
        {#each facts as fact, index (index)}<li>{fact}</li>{/each}
      </ul>
    {/if}
  </div>
</div>
