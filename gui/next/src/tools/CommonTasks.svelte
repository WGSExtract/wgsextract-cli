<script lang="ts">
  import WgseIcon from "../icons/WgseIcon.svelte";
  import type { WgseIconName } from "../icons/wgse-icons.ts";
  import { message } from "../locale.ts";

  let { current, href }: { current?: string; href: (slug: string) => string } = $props();

  const tasks: readonly {
    slug: string;
    label: () => string;
    note: () => string;
    icon: WgseIconName;
  }[] = [
    {
      slug: "microarray",
      label: () => message("next.data.catalog.dna-test-files"),
      note: () => message("next.tools.common.microarrayNote"),
      icon: "microarray",
    },
    {
      slug: "diploid-consensus",
      label: () => message("next.tools.common.dfastaLabel"),
      note: () => message("next.tools.common.dfastaNote"),
      icon: "dfasta",
    },
    {
      slug: "yfull",
      label: () => message("next.data.catalog.yfull-upload"),
      note: () => message("next.tools.common.yfullNote"),
      icon: "yfull-upload",
    },
    {
      slug: "y-haplogroup",
      label: () => message("next.data.catalog.y-haplogroup"),
      note: () => message("next.tools.common.yHaplogroupNote"),
      icon: "haplogroup",
    },
    {
      slug: "mt-haplogroup",
      label: () => message("next.data.catalog.mtdna-haplogroup"),
      note: () => message("next.tools.common.mtHaplogroupNote"),
      icon: "haplogroup",
    },
    {
      slug: "ancestry-proportions",
      label: () => message("next.data.catalog.ancestry-proportions"),
      note: () => message("next.tools.common.ancestryNote"),
      icon: "ancestry",
    },
  ];
</script>

<section class="common-tasks" aria-labelledby="common-tasks-heading">
  <h2 id="common-tasks-heading">{message("next.tools.commonTasks")}</h2>
  <div class="common-grid">
    {#each tasks as task (task.slug)}
      <a class="common-card" href={href(task.slug)} aria-current={current === task.slug ? "page" : undefined}>
        <WgseIcon name={task.icon} size={16} aria-hidden="true" />
        <span>
          <strong>{task.label()}</strong>
          <small>{task.note()}</small>
        </span>
      </a>
    {/each}
  </div>
</section>

<style>
  .common-tasks {
    margin-block: 0 var(--sp-4);
  }
  h2 {
    margin: 0 0 var(--sp-2);
    font-size: var(--fs-xs);
    font-weight: 600;
    color: var(--c-text-3);
  }
  .common-grid {
    display: grid;
    grid-template-columns: repeat(6, minmax(0, 1fr));
    gap: var(--sp-2);
  }
  @container main (max-width: 1020px) {
    .common-grid {
      grid-template-columns: repeat(3, minmax(0, 1fr));
    }
  }
  @container main (max-width: 560px) {
    .common-grid {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }
  .common-card {
    display: flex;
    align-items: flex-start;
    gap: 8px;
    min-width: 0;
    padding: 8px 10px;
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    color: var(--c-text);
    text-decoration: none;
    line-height: 1.3;
  }
  .common-card:hover {
    background: var(--c-surface-2);
    border-color: var(--c-border-strong);
  }
  .common-card[aria-current="page"] {
    background: var(--c-primary-soft);
    border-color: color-mix(in srgb, var(--c-primary) 42%, var(--c-border));
    color: var(--c-primary-soft-text);
  }
  .common-card[aria-current="page"] small {
    color: color-mix(in srgb, var(--c-primary-soft-text) 78%, transparent);
  }
  .common-card :global(svg) {
    flex: none;
    margin-block-start: 2px;
    color: var(--c-text-2);
  }
  .common-card[aria-current="page"] :global(svg) {
    color: currentColor;
  }
  .common-card span {
    min-width: 0;
  }
  .common-card strong {
    display: block;
    font-size: var(--fs-sm);
    font-weight: 600;
    overflow-wrap: anywhere;
  }
  .common-card small {
    display: block;
    margin-block-start: 2px;
    font-size: var(--fs-xs);
    color: var(--c-text-2);
    overflow-wrap: anywhere;
  }
  @media (max-width: 800px), (pointer: coarse) {
    .common-card {
      min-block-size: var(--touch-target);
    }
  }
</style>
