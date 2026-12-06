<script lang="ts">
  import { tick } from "svelte";
  import type { Description } from "./api.ts";
  import { buildDestructivePlan } from "./destructive-confirm.ts";
  import type { Params } from "./schema.ts";

  let {
    operation,
    pending,
    action,
    busy,
    cancel,
    confirm,
  }: {
    operation: Description;
    pending: { params: Params; removalTargets?: readonly string[] } | undefined;
    action?: string;
    busy: boolean;
    cancel: () => void;
    confirm: () => void;
  } = $props();

  const id = $props.id();
  const titleId = `${id}-title`;
  const bodyId = `${id}-body`;
  let dialog = $state<HTMLDialogElement>();
  let cancelButton = $state<HTMLButtonElement>();
  const plan = $derived(
    pending ? buildDestructivePlan(operation, pending.params, action, pending.removalTargets) : undefined
  );

  $effect(() => {
    if (!dialog) return;
    if (plan) {
      if (!dialog.open) {
        dialog.showModal();
        void tick().then(() => cancelButton?.focus());
      }
    } else if (dialog.open) {
      dialog.close();
    }
  });
</script>

<dialog
  class="library-dialog destructive-confirm-dialog"
  bind:this={dialog}
  oncancel={(event) => {
    event.preventDefault();
    cancel();
  }}
  onclose={() => {
    if (pending) cancel();
  }}
  aria-labelledby={titleId}
  aria-describedby={bodyId}
>
  {#if plan}
    <header><h2 id={titleId}>{plan.title}</h2></header>
    <div class="library-dialog-body" id={bodyId}>
      {#if plan.targets.length}
        <dl class="destructive-targets">
          {#each plan.targets as target, index (`${target.label}:${target.value}:${index}`)}
            <dt>{target.label}</dt>
            <dd><code><bdi>{target.value}</bdi></code></dd>
          {/each}
        </dl>
      {/if}
      <p>{plan.lead}</p>
      <ul class="destructive-items" aria-label={plan.itemsLabel}>
        {#each plan.items as item (item)}
          <li>
            {#if plan.codeItems}<code><bdi>{item}</bdi></code>{:else}{item}{/if}
          </li>
        {/each}
      </ul>
      <p class="destructive-note">{plan.note}</p>
    </div>
    <footer>
      <button class="quiet" type="button" bind:this={cancelButton} onclick={cancel}>{plan.cancelLabel}</button>
      <button class="primary danger-action" type="button" disabled={busy} onclick={confirm}>
        {plan.confirmLabel}
      </button>
    </footer>
  {/if}
</dialog>

<style>
  .destructive-targets {
    margin: 0;
  }
  .destructive-targets dt {
    font-weight: var(--fw-semibold);
  }
  .destructive-targets dd {
    margin: var(--sp-1) 0 var(--sp-2);
  }
  .destructive-targets dd:last-child {
    margin-bottom: 0;
  }
  .destructive-targets code,
  .destructive-items code {
    white-space: break-spaces;
    overflow-wrap: anywhere;
  }
  .destructive-items {
    margin: 0;
    padding-inline-start: 1.25rem;
    display: grid;
    gap: var(--sp-1);
  }
  .destructive-note {
    color: var(--c-text-3);
    font-size: var(--fs-sm);
  }
</style>
