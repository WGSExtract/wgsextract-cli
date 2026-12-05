<script lang="ts">
  import type { Snippet } from "svelte";
  import { Clock3, Info, TriangleAlert, WifiOff } from "@lucide/svelte";
  import StateSpinner from "./StateSpinner.svelte";

  let {
    kind,
    title,
    description,
    icon,
    actions,
    announce,
    recovering = false,
    inline = false,
  }: {
    kind: "failed" | "interrupted" | "delayed" | "info";
    title: string;
    description?: Snippet;
    icon?: Snippet;
    actions?: Snippet;
    announce?: "alert" | "status";
    recovering?: boolean;
    inline?: boolean;
  } = $props();
</script>

<div class="state-notice" class:inline data-kind={kind} role={announce}>
  <span class="state-icon" aria-hidden="true">
    {#if icon}{@render icon()}
    {:else if kind === "delayed"}<WifiOff size={19} />
    {:else if kind === "interrupted"}<Clock3 size={19} />
    {:else if kind === "failed"}<TriangleAlert size={19} />
    {:else}<Info size={19} />{/if}
  </span>
  <div class="state-copy">
    <strong>{title}</strong>
    {#if description}<div>{@render description()}</div>{/if}
  </div>
  {#if recovering}<StateSpinner />{/if}
  {#if actions}<div class="state-actions">{@render actions()}</div>{/if}
</div>

<style>
  .state-notice {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px 12px;
    padding: 12px 14px;
    border: 1px solid var(--c-border);
    border-radius: var(--v2-r);
    background: var(--c-surface);
  }
  .state-notice[data-kind="failed"] {
    --state-accent: var(--c-danger);
    --state-soft: var(--c-danger-soft);
  }
  .state-notice:is([data-kind="interrupted"], [data-kind="delayed"]) {
    --state-accent: var(--c-warn);
    --state-soft: var(--c-warn-soft);
  }
  .state-notice:not([data-kind="info"]) {
    border-color: color-mix(in srgb, var(--state-accent) 42%, var(--c-border));
    background: color-mix(in srgb, var(--state-soft) 42%, var(--c-surface));
  }
  .state-notice.inline {
    padding: 0;
    border: 0;
    background: transparent;
  }
  .inline .state-icon {
    display: none;
  }
  .inline .state-copy {
    flex-basis: 100%;
  }
  .inline .state-copy strong {
    font-size: var(--fs-sm);
    font-weight: 400;
    color: var(--c-text-2);
  }
  .state-icon {
    display: flex;
    color: var(--state-accent, var(--c-text-3));
  }
  .state-copy {
    flex: 1 1 15rem;
    min-width: 0;
  }
  .state-copy div {
    margin-top: 2px;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .state-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
</style>
