<script lang="ts">
  import type { Person } from "../../library.ts";
  import { readDiagnostics } from "./read-diagnostics.ts";
  let { person }: { person: Person } = $props();
</script>

{#each readDiagnostics(person) as note (note)}
  <p class="read-diagnostic">{note}</p>
{/each}

<style>
  .read-diagnostic {
    margin-block: 0.5rem;
    font-size: 0.875rem;
    font-weight: normal;
    overflow-wrap: anywhere;
  }
</style>
