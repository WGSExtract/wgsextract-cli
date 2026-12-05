<script lang="ts">
  import { ChevronRight } from "@lucide/svelte";
  import { formText } from "./form-text.ts";
  import { toolLearnHref } from "./learn-links.ts";
  import type { Recipe } from "./recipe-types.ts";

  let { slug, recipe }: { slug: string; recipe?: Recipe } = $props();
  const lessonHref = $derived(toolLearnHref(slug, recipe?.topic));
</script>

<p class="summary">{recipe?.summary ?? formText.configureTheOptionsSupportedByThis}</p>
{#if recipe || lessonHref}
  <details class="tool-disclosure">
    <summary>
      <ChevronRight size={16} aria-hidden="true" />
      {formText.whatIsThisFor}
    </summary>
    {#if recipe}<p>{recipe.lesson}</p>{/if}
    {#if lessonHref}<p><a href={lessonHref}>{formText.readTheLesson}</a></p>{/if}
  </details>
{/if}

<style>
  .summary {
    margin: 0 0 10px;
    color: var(--c-text-2);
  }
</style>
