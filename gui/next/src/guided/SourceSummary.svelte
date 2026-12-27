<script lang="ts">
  import SourceCaveat from "./SourceCaveat.svelte";
  import Avatar from "../components/Avatar.svelte";
  import type { GenomeFile, Person } from "../library.ts";
  import { buildName, fileDepth } from "../routes/library/model.ts";
  import { bytes } from "../jobs/format.ts";
  import { message } from "../locale.ts";

  let {
    file,
    person,
    label: labelProp,
    caveat,
  }: {
    file: GenomeFile;
    person?: Pick<Person, "id" | "name" | "avatar">;
    label?: string;
    caveat?: string;
  } = $props();
  const label = $derived(labelProp ?? message("next.context.madeFrom"));
  const build = $derived(buildName(file.build));
  const mean = $derived(fileDepth(file));
  const reference = $derived(build && file.ref && file.ref !== build ? `${build} (${file.ref})` : build || file.ref);
</script>

<div class="guided-source-summary" class:with-person={Boolean(person)}>
  {#if person}
    <Avatar {person} size={64} class="guided-source-avatar" />
  {/if}
  <div class="guided-source-summary-body">
    <div class="guided-source-name">
      <span>{label}</span>
      {#if person}<strong class="guided-source-person">{person.name}</strong>{/if}
      <span class="tag" data-kind="plain">{file.tag}</span>
      <code><bdi>{file.name}</bdi></code>
    </div>
    {#if reference || mean || caveat || file.size_gb > 0}
      <ul class="guided-source-facts" role="list">
        {#if reference}<li>{reference}</li>{/if}
        {#if mean || caveat}
          <li class="guided-source-depth">
            {#if mean}{message("next.coverage.sourceMean", { depth: mean })}{/if}
            {#if caveat}<SourceCaveat {caveat} />{/if}
          </li>
        {/if}
        {#if file.size_gb > 0}<li>{bytes(file.size_gb * 1e9)}</li>{/if}
      </ul>
    {/if}
  </div>
</div>
