<script lang="ts">
  import { Download, ListTodo } from "@lucide/svelte";
  import { initials } from "../library.ts";

  let { people, download }: { people: { id: string; name: string }[]; download: boolean } = $props();
</script>

<span class="job-identity" aria-hidden="true">
  {#if download}<Download size={17} />
  {:else if people.length}
    {#each people.slice(0, 2) as person (person.id)}<span class="job-avatar">{initials(person.name)}</span>{/each}
  {:else}<ListTodo size={17} />{/if}
</span>

<style>
  .job-identity {
    display: flex;
    align-items: center;
    flex: none;
    gap: 2px;
    min-width: 22px;
    color: var(--job-identity-ink, var(--c-text-2));
  }
  .job-avatar {
    display: grid;
    place-items: center;
    width: 22px;
    height: 22px;
    border-radius: 50%;
    background: var(--job-avatar-surface, var(--c-surface-3));
    font-size: 11px;
    font-weight: 650;
  }
</style>
