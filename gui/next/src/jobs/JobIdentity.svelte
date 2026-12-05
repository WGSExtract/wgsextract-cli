<script lang="ts">
  import { Download, ListTodo } from "@lucide/svelte";
  import { initials } from "../library.ts";

  let { person, download }: { person?: string; download: boolean } = $props();
</script>

<span class="job-identity" aria-hidden="true">
  {#if download}<Download size={17} />
  {:else if person}<span class="job-avatar">{initials(person)}</span>
  {:else}<ListTodo size={17} />{/if}
</span>

<style>
  .job-identity {
    display: grid;
    place-items: center;
    flex: none;
    width: 22px;
    color: var(--c-text-2);
  }
  .job-avatar {
    display: grid;
    place-items: center;
    width: 22px;
    height: 22px;
    border-radius: 50%;
    background: var(--c-surface-3);
    font-size: 11px;
    font-weight: 650;
  }
</style>
