<script lang="ts">
  import { HeartPulse } from "@lucide/svelte";
  import { healthTasks } from "./health.svelte.ts";
  import { taskText as t } from "./text.ts";

  const id = $props.id();
</script>

<section class="notice health-gate" aria-labelledby={id}>
  <HeartPulse size={18} aria-hidden="true" />
  <div>
    <h3 {id}>{t.healthTitle}</h3>
    <p>{t.healthBody}</p>
    <p>{t.healthOnce}</p>
    <button
      type="button"
      class="ui-button"
      data-kind="primary"
      data-size="small"
      onclick={() => healthTasks.acknowledge()}
    >
      {t.healthAcknowledge}
    </button>
  </div>
</section>

<style>
  .health-gate {
    display: flex;
    gap: 12px;
    align-items: flex-start;
  }
  .health-gate :global(svg) {
    flex: none;
    margin-block-start: 2px;
  }
  h3 {
    margin: 0 0 6px;
    font-size: var(--fs-sm, 14px);
  }
  p {
    margin: 0 0 8px;
  }
</style>
