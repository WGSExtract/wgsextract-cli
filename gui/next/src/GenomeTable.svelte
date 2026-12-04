<script lang="ts">
  import { diskSize, initials, type GenomeFile, type JobUpdate, type Person } from "./library.ts";
  import { text } from "./strings.ts";
  import { referenceText } from "./references/strings.ts";

  let { people, unassigned, fileNames, progress, unlist }:
    { people: Person[]; unassigned: GenomeFile[]; progress: Record<string, JobUpdate>;
      fileNames: ReadonlyMap<string, string>;
      unlist?: (file: GenomeFile) => void } = $props();

  function relatedNames(ids: string[] | undefined) {
    return (ids ?? []).flatMap((id) => {
      const name = fileNames.get(id);
      return name === undefined ? [] : [name];
    }).join(", ");
  }
</script>

{#snippet rows(files: GenomeFile[])}
  {#each files as file (file.id)}
    {@const update = file.job ? progress[file.job] : undefined}
    {@const sources = relatedNames(file.source_ids)}
    {@const results = relatedNames(file.result_ids)}
    {@const index = file.readiness?.index}
    {@const sorted = file.readiness?.coordinate_sorted}
    <tr>
      <td class="file">
        <span class="tag">{file.tag}</span>
        <span class="filename">{file.name}</span>
        {#if file.folder}<small class="file-detail">{text.inFolder(file.folder)}</small>{/if}
        {#if sources}<small class="file-detail">{text.derivedFrom(sources)}</small>{/if}
        {#if results}<small class="file-detail">{text.derivedResults(results)}</small>{/if}
      </td>
      <td>{[file.build, file.ref].filter(Boolean).join(" · ") || "—"}</td>
      <td class="num">{file.depth != null ? `${file.depth}×` : "—"}</td>
      <td class="num">{diskSize(file.size_gb)}</td>
      <td class="state-cell">
        {#if file.status === "ready" && (index || sorted !== undefined)}
          {#if index}<div>{index === "present" ? text.indexPresent : text.indexMissing}</div>{/if}
          {#if sorted !== undefined}<small class="file-detail">{sorted ? text.coordinateSorted : text.notCoordinateSorted}</small>{/if}
        {:else}
          <div class="status">
            <span class="pip" data-status={file.status}></span>
            {file.status === "ready" ? text.ready : file.status === "needs_fix" ? text.needsFix : (update?.stage || text.beingMade)}
          </div>
        {/if}
        {#if file.status === "being_made"}
          <progress aria-label={text.progress(file.name)} max="1" value={update?.fraction}></progress>
        {/if}
        {#if file.status === "needs_fix" && file.ref}
          <a class="file-detail" href={`#references?genome=${encodeURIComponent(file.ref)}`}>{referenceText.manage}</a>
        {/if}
      </td>
      {#if unlist}
        <td class="num">
          <button type="button" class="quiet" aria-label={text.unlistNamed(file.name, file.location)} onclick={() => unlist?.(file)}>{text.unlistFileFlow}</button>
        </td>
      {/if}
    </tr>
  {/each}
{/snippet}

<!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users can scroll the table on narrow screens.) -->
<div class="sheet" tabindex="0" role="region" aria-label={text.library}>
  <table>
    <thead><tr>
      <th scope="col">{text.file}</th><th scope="col">{text.buildRef}</th>
      <th scope="col" class="num">{text.depth}</th><th scope="col" class="num">{text.size}</th><th scope="col">{text.state}</th>
      {#if unlist}<th scope="col" class="num">{text.actions}</th>{/if}
    </tr></thead>
    {#each people as person (person.id)}
      <tbody>
        <tr><th colspan={unlist ? 6 : 5} scope="rowgroup">
          <div class="person"><span class="avatar" aria-hidden="true">{initials(person.name)}</span>
            <a href={`#person/${encodeURIComponent(person.id)}`}>{person.name}</a>
            {#if person.note}<small>{person.note}</small>{/if}
          </div>
        </th></tr>
        {@render rows(person.files)}
      </tbody>
    {/each}
    {#if unassigned.length}
      <tbody>
        <tr><th colspan={unlist ? 6 : 5} scope="rowgroup">
          <div class="person"><span class="avatar" aria-hidden="true">?</span>{text.unassigned}<small>{text.unassignedHelp}</small></div>
        </th></tr>
        {@render rows(unassigned)}
      </tbody>
    {/if}
  </table>
</div>

<style>
  .file-detail {
    display: block;
    color: var(--c-text-2);
    overflow-wrap: anywhere;
  }
</style>
