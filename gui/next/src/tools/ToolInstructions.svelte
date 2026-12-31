<script lang="ts">
  import { ChevronRight } from "@lucide/svelte";
  import ExternalLink from "../routes/learn/ExternalLink.svelte";
  import { formText } from "./form-text.ts";
  import { toolLearnHref } from "./learn-links.ts";
  import type { Recipe } from "./recipe-types.ts";

  let { slug, recipe, displayedIntroduction }: { slug: string; recipe?: Recipe; displayedIntroduction?: string } =
    $props();
  const lessonHref = $derived(toolLearnHref(slug, recipe?.topic));
  const additionalLesson = $derived(recipe?.lesson && recipe.lesson !== recipe.summary ? recipe.lesson : undefined);
</script>

{#if recipe?.summary && recipe.summary !== displayedIntroduction}<p class="summary">{recipe.summary}</p>{/if}
{#if recipe?.externalLink}
  <p class="external-guide">
    {#if recipe.externalLink.intro}{recipe.externalLink.intro}
    {/if}
    <ExternalLink href={recipe.externalLink.href}>{recipe.externalLink.label}</ExternalLink>
  </p>
{/if}
{#if additionalLesson}
  <details class="tool-disclosure">
    <summary>
      <ChevronRight size={16} aria-hidden="true" />
      {formText.whatIsThisFor}
    </summary>
    <p>{additionalLesson}</p>
    {#if lessonHref}<p><a href={lessonHref}>{formText.readTheLesson}</a></p>{/if}
  </details>
{:else if lessonHref}
  <p><a href={lessonHref}>{formText.readTheLesson}</a></p>
{/if}

<style>
  .summary {
    margin: 0 0 10px;
    color: var(--c-text-2);
  }
  .external-guide {
    margin: 0 0 10px;
    font-size: 13px;
    color: var(--c-text-2);
  }
</style>
