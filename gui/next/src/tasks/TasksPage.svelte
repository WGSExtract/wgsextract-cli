<script lang="ts">
  import type { Snippet } from "svelte";
  import { ChevronRight, Search, Users } from "@lucide/svelte";
  import Avatar from "../components/Avatar.svelte";
  import type { Person } from "../library.ts";
  import { text } from "../strings.ts";
  import TaskIcon from "./TaskIcon.svelte";
  import { taskIconFor } from "./icons.ts";
  import HealthGate from "./HealthGate.svelte";
  import { healthTasks } from "./health.svelte.ts";
  import { personTaskHref } from "./person.ts";
  import { taskFits, taskGroupName, taskGroups, tasks, tasksInGroup, type TaskDefinition } from "./registry.ts";
  import { taskHref, tasksHref } from "./routes.ts";
  import { taskSearchText } from "./task-tools.ts";
  import { taskText as t } from "./text.ts";

  let { person, batchTasks }: { person?: Person; batchTasks?: Snippet } = $props();
  let search = $state("");
  const kinds = $derived(person?.files.map(({ tag }) => tag) ?? []);
  const scoped = $derived(person ? tasks.filter((entry) => taskFits(entry, kinds)) : tasks);
  const term = $derived(search.trim().toLocaleLowerCase());
  const shown = $derived(term ? scoped.filter((entry) => taskSearchText(entry).includes(term)) : scoped);
  const href = (entry: TaskDefinition) => (person ? personTaskHref(entry, person, person.files) : taskHref(entry.id));
</script>

<header class="heading">
  <div>
    <div class="tasks-heading-title">
      {#if person}<Avatar {person} size={64} class="tasks-avatar" />{/if}
      <h1>{person ? t.forPerson(person.name) : text.allTools}</h1>
    </div>
    <p>{person ? t.personIntro : t.intro}</p>
  </div>
</header>

{@render batchTasks?.()}

<label class="task-search">
  <Search size={16} aria-hidden="true" />
  <input type="search" aria-label={t.search} placeholder={t.searchPlaceholder} bind:value={search} />
</label>

{#if !scoped.length}
  <p role="status">{t.noPersonTasks}</p>
{:else if term && !shown.length}
  <p role="status">{t.noMatch}</p>
{/if}

{#each taskGroups as group (group)}
  {@const list = tasksInGroup(group, shown)}
  {#if list.length}
    {@const visible = healthTasks.acknowledged ? list : list.filter((entry) => !entry.health)}
    {@const gated = !healthTasks.acknowledged && list.some((entry) => entry.health)}
    <section class="task-group" aria-labelledby={`task-group-${group}`}>
      <h2 id={`task-group-${group}`} tabindex="-1">{taskGroupName(group)}</h2>
      {#if visible.length}
        <ul class="sheet sheet-rows task-list">
          {#each visible as entry (entry.id)}
            <li>
              <a class="sheet-row task-row" href={href(entry)}>
                <span class="task-copy">
                  <TaskIcon icon={taskIconFor(entry.id)} />
                  <span>
                    <strong>{entry.name}</strong>
                    <small>{entry.about}</small>
                  </span>
                </span>
                <span class="task-kinds">
                  {#if entry.multiPerson}<span class="people">
                      <Users size={16} aria-hidden="true" />{t.severalPeople}
                    </span>{/if}
                  {#if entry.kinds.length}<span>{t.uses(entry.kinds)}</span>{/if}
                </span>
                <ChevronRight size={16} aria-hidden="true" />
              </a>
            </li>
          {/each}
        </ul>
      {/if}
      {#if gated}
        <HealthGate focusAfter={`task-group-${group}`} />
      {/if}
    </section>
  {/if}
{/each}

{#if person && scoped.length < tasks.length}
  <p class="task-others">
    {#if scoped.length}{t.otherTasks(tasks.length - scoped.length)}{/if}
    <a href={tasksHref()}>{t.showAll}</a>
  </p>
{/if}

<style>
  .tasks-heading-title {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .tasks-heading-title :global(.tasks-avatar) {
    width: 28px;
    height: 28px;
    font-weight: 650;
  }
  .task-search {
    display: flex;
    align-items: center;
    gap: 6px;
    max-inline-size: 560px;
    margin-block: 0 var(--section-gap);
    background: var(--c-surface);
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
    padding-inline: 8px;
  }
  .task-search :focus-visible {
    outline-offset: -2px;
  }
  input {
    flex: 1;
    min-width: 0;
    min-height: var(--v2-h);
    color: var(--c-text);
    font: inherit;
    border: 0;
    background: transparent;
  }
  .task-group {
    margin-block: 0 var(--section-gap);
  }
  h2 {
    margin: 0 0 var(--section-heading-gap);
    font-size: var(--section-heading-size);
    line-height: var(--heading-leading);
  }
  .task-list {
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .task-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto auto;
    align-items: center;
    gap: 6px 14px;
    text-decoration: none;
    color: inherit;
  }
  .task-row:hover {
    background: var(--c-surface-2);
  }
  .task-row:focus-visible {
    outline-offset: -2px;
  }
  .task-copy {
    display: grid;
    grid-template-columns: 16px minmax(0, 1fr);
    align-items: start;
    gap: 14px;
  }
  .task-copy small {
    display: block;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
    margin-block-start: 2px;
  }
  .task-kinds {
    display: flex;
    flex-wrap: wrap;
    justify-content: end;
    gap: 6px;
    color: var(--c-text-3);
    font-size: var(--fs-xs);
  }
  .task-kinds .people {
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }
  .task-others {
    color: var(--c-text-2);
  }
  @container main (min-width: 900px) {
    .task-list {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: var(--sp-3);
      border: 0;
      border-radius: 0;
      background: transparent;
    }
    .task-list > li {
      display: flex;
      border-block-start: 0;
    }
    .task-list .task-row {
      flex: 1;
      grid-template-columns: minmax(0, 1fr) auto;
      grid-template-rows: 1fr auto;
      align-items: start;
      align-content: space-between;
      gap: var(--sp-2) var(--sp-3);
      padding: var(--sp-4);
      border: 1px solid var(--c-border);
      border-radius: var(--v2-r-lg);
      background: var(--c-surface);
    }
    .task-list .task-row:hover {
      border-color: var(--c-border-strong);
      background: var(--c-surface-2);
    }
    .task-list .task-kinds {
      grid-column: 1;
      grid-row: 2;
      padding-inline-start: 30px;
      justify-content: start;
    }
    .task-list .task-row > :global(svg) {
      grid-column: 2;
      grid-row: 1 / span 2;
      align-self: center;
    }
  }
  @media (max-width: 640px) {
    .task-row {
      grid-template-columns: minmax(0, 1fr) auto;
    }
    .task-kinds {
      grid-column: 1;
      grid-row: 2;
      padding-inline-start: 30px;
      justify-content: start;
    }
    .task-row > :global(svg) {
      grid-column: 2;
      grid-row: 1 / span 2;
    }
  }
</style>
