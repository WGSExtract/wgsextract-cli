<script lang="ts">
  import { ChevronRight } from "@lucide/svelte";
  import { formText } from "./form-text.ts";
  import type { Recipe } from "./recipe-types.ts";

  let { recipe }: { recipe?: Recipe } = $props();
</script>

<p class="summary">{recipe?.summary ?? formText.configureTheOptionsSupportedByThis}</p>
{#if recipe}
  <details class="tool-disclosure">
    <summary>
      <ChevronRight size={16} aria-hidden="true" />
      {formText.whatIsThisFor}
    </summary>
    <p>
      {recipe.lesson}{#if recipe.topic}
        <a href={`#learn/${recipe.topic}`}>{formText.readTheLesson}</a>{/if}
    </p>
  </details>
{/if}

<style>
  .summary {
    margin: 0 0 10px;
    color: var(--c-text-2);
  }
</style>
