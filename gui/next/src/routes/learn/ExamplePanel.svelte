<script lang="ts">
  import { getContext, type Snippet } from "svelte";
  import SectionHeading from "./SectionHeading.svelte";
  import { exampleDisclosures, type ExampleDisclosures } from "./routes.ts";

  let {
    id,
    title,
    note,
    disclosure,
    children,
    actions,
  }: {
    id: string;
    title: string;
    note: string;
    disclosure: string;
    children: Snippet;
    actions?: Snippet;
  } = $props();
  const examples = getContext<ExampleDisclosures>(exampleDisclosures);
</script>

<section class="v2-sheet v2-sheet__pad learn-example" {id} tabindex="-1" aria-label={title}>
  <SectionHeading anchor={id} {title} level={3} />
  <p>{note}</p>
  {@render actions?.()}
  <details open={examples.isOpen(id)} ontoggle={(event) => examples.setOpen(id, event.currentTarget.open)}>
    <summary>{disclosure}</summary>
    {@render children()}
  </details>
</section>

<style>
  .learn-example {
    display: grid;
    gap: 8px;
  }
  details {
    padding-block: 2px;
  }
  summary {
    max-width: fit-content;
    padding-block: 4px;
    color: var(--c-primary);
    cursor: pointer;
    font-weight: 600;
  }
  summary:hover {
    text-decoration: underline;
  }
  details :global(dl) {
    margin: 8px 0 0;
    max-width: 62ch;
  }
  details :global(dt) {
    font-weight: 650;
  }
  details :global(dd) {
    margin: 2px 0 0;
  }
  details :global(dd + dt) {
    border-block-start: 1px solid var(--c-border);
    margin-block-start: 8px;
    padding-block-start: 8px;
  }
</style>
