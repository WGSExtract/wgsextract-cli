<script lang="ts">
  import { message } from "../../locale.ts";
  import { Link2 } from "@lucide/svelte";
  import { getContext } from "svelte";
  import { learnHref, lessonPage } from "./routes.ts";

  let { anchor, title, level = 2 }: { anchor: string; title: string; level?: 2 | 3 } = $props();
  const page = getContext<() => string>(lessonPage);
</script>

<div class="section-heading">
  <svelte:element this={`h${level}`}>{title}</svelte:element>
  <a
    class="v2-link section-link"
    href={learnHref(page(), anchor)}
    aria-label={message("next.ui.routes.sectionHeading.jump-to-title", { title: title })}
  >
    <Link2 size={16} aria-hidden="true" />
  </a>
</div>

<style>
  .section-heading {
    display: flex;
    align-items: baseline;
    gap: 4px;
  }
  .section-link {
    display: inline-flex;
    flex: none;
    padding: 3px;
    vertical-align: middle;
    color: var(--c-text-3);
    opacity: 0;
  }
  .section-heading:hover .section-link,
  .section-link:focus-visible {
    opacity: 1;
  }
  @media (pointer: coarse) {
    .section-link {
      opacity: 1;
    }
  }
  .section-link:is(:hover, :focus-visible) {
    color: var(--c-primary);
  }
</style>
