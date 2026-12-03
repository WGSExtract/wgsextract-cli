<script lang="ts">
  import { diskSize, initials, type GenomeFile, type JobUpdate, type Person } from "./library.ts";
  import { text } from "./strings.ts";

  let { people, unassigned, progress, unlist }:
    { people: Person[]; unassigned: GenomeFile[]; progress: Record<string, JobUpdate>;
      unlist?: (file: GenomeFile) => void } = $props();
</script>

{#snippet rows(files: GenomeFile[])}
  {#each files as file (file.id)}
    {@const update = file.job ? progress[file.job] : undefined}
    <tr>
      <td class="file">
        <span class="tag">{file.tag}</span>
        <span class="filename">{file.name}</span>
      </td>
      <td>{[file.build, file.ref].filter(Boolean).join(" · ") || "—"}</td>
      <td class="num">{file.depth != null ? `${file.depth}×` : "—"}</td>
      <td class="num">{diskSize(file.size_gb)}</td>
      <td class="state-cell">
        <div class="status">
          <span class="pip" data-status={file.status}></span>
          {file.status === "ready" ? text.ready : file.status === "needs_fix" ? text.needsFix : (update?.stage || text.beingMade)}
        </div>
        {#if file.status === "being_made"}
          <progress aria-label={text.progress(file.name)} max="1" value={update?.fraction}></progress>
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
