<script lang="ts">
  import type { Person } from "../library.ts";
  import { localPath } from "./operations.ts";

  let { person, input = $bindable(), accepts, hint, assignedOnly = false }: {
    person?: Person; input: string; accepts: (path: string) => boolean; hint: string; assignedOnly?: boolean;
  } = $props();
  const labelId = $props.id();
  const candidates = $derived((person?.files ?? []).filter((file) => file.path && localPath(file.path) && file.status === "ready" && accepts(file.path)));
</script>

<div class="guided-source">
  {#if candidates.length}
    <label for={`${labelId}-file`}>Made from</label>
    <select id={`${labelId}-file`} value={candidates.some((file) => file.path === input) ? input : ""}
      onchange={(event) => { input = event.currentTarget.value; }}>
      {#if !assignedOnly}<option value="">Enter a local file path</option>{/if}
      {#if assignedOnly && !candidates.some((file) => file.path === input)}<option value="" disabled>Choose an assigned file</option>{/if}
      {#each candidates as file (file.id)}
        <option value={file.path}>{file.tag} · {file.name}</option>
      {/each}
    </select>
  {/if}
  {#if !assignedOnly && !candidates.some((file) => file.path === input)}
    <label for={`${labelId}-path`}>{candidates.length ? "Local file path" : "Made from"}</label>
    <input id={`${labelId}-path`} type="text" bind:value={input} placeholder={hint} spellcheck="false" autocomplete="off">
  {/if}
</div>
