<script lang="ts">
  import { ArrowDown, ArrowUp } from "@lucide/svelte";
  import { message } from "../locale.ts";
  import { moveValue } from "./ordered-values.ts";

  let {
    values,
    label = (value: string) => value,
    disabled,
    change,
  }: {
    values: string[];
    label?: (value: string) => string;
    disabled: boolean;
    change: (values: string[]) => void;
  } = $props();
</script>

{#if values.length > 1}
  <ol aria-label={message("next.recipe.processingOrder")}>
    {#each values as value, index (index)}
      <li>
        <span>{label(value)}</span>
        <div class="reorder">
          <button
            type="button"
            class="ui-button"
            data-size="small"
            disabled={disabled || index === 0}
            aria-label={message("next.recipe.moveEarlier", { name: label(value) })}
            onclick={() => change(moveValue(values, index, -1))}
          >
            <ArrowUp size={16} aria-hidden="true" />
          </button>
          <button
            type="button"
            class="ui-button"
            data-size="small"
            disabled={disabled || index === values.length - 1}
            aria-label={message("next.recipe.moveLater", { name: label(value) })}
            onclick={() => change(moveValue(values, index, 1))}
          >
            <ArrowDown size={16} aria-hidden="true" />
          </button>
        </div>
      </li>
    {/each}
  </ol>
{/if}

<style>
  ol {
    margin: var(--sp-2) 0 0;
    padding-inline-start: 22px;
  }
  li {
    padding: 3px 0;
  }
  li + li {
    border-top: 1px solid var(--c-border);
  }
  .reorder {
    display: inline-flex;
    gap: 4px;
    margin-inline-start: 8px;
  }
</style>
