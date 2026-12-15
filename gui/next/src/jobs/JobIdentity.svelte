<script lang="ts">
  import { Download, ListTodo } from "@lucide/svelte";
  import Avatar from "../components/Avatar.svelte";
  import WgseIcon from "../icons/WgseIcon.svelte";
  import type { Person } from "../library.ts";
  import { jobIcon } from "./details.ts";

  let {
    people,
    download,
    op,
  }: {
    people: readonly Pick<Person, "id" | "name" | "avatar">[];
    download: boolean;
    op?: string;
  } = $props();
  const icon = $derived(jobIcon(op));
</script>

<span class="job-identity" aria-hidden="true">
  {#if download}<Download size={16} />
  {:else if people.length}
    {#each people.slice(0, 2) as person (person.id)}<Avatar {person} size={64} class="job-avatar" />{/each}
  {:else if icon}<WgseIcon name={icon} size={16} />
  {:else}<ListTodo size={16} />{/if}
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
  .job-identity :global(.job-avatar) {
    position: relative;
    overflow: hidden;
    width: 22px;
    height: 22px;
    background: var(--job-avatar-surface, var(--c-surface-3));
    color: var(--job-identity-ink, var(--c-text));
    font-size: 11px;
    font-weight: 650;
  }
</style>
