<script lang="ts">
  import { HeartPulse } from "@lucide/svelte";
  import { tick } from "svelte";
  import { healthTasks } from "./health.svelte.ts";
  import { taskText as t } from "./text.ts";

  let { heading = "h3", focusAfter }: { heading?: "h2" | "h3"; focusAfter: string } = $props();
  const id = $props.id();

  async function acknowledge() {
    healthTasks.acknowledge();
    await tick();
    document.getElementById(focusAfter)?.focus();
  }
</script>

<section class="notice health-gate" aria-labelledby={id} data-consent-version={healthTasks.consentVersion}>
  <HeartPulse size={18} aria-hidden="true" />
  <div>
    <svelte:element this={heading} {id} class="health-title">{t.healthTitle}</svelte:element>
    <p>{t.healthBody}</p>
    <p>{t.healthOnce}</p>
    <button type="button" class="ui-button" data-kind="primary" data-size="small" onclick={acknowledge}>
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
  .health-title {
    margin: 0 0 6px;
    font-size: var(--fs-sm, 14px);
  }
  p {
    margin: 0 0 8px;
  }
</style>
