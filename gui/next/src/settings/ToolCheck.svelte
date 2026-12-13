<script lang="ts">
  import { onDestroy, untrack, type Snippet } from "svelte";
  import { desktop, rememberToolsInventory, type DesktopSettings, type Inventory } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  import ToolHealth from "./ToolHealth.svelte";

  let {
    auto = false,
    revision,
    class: className,
    retryPlan,
    children,
  }: {
    auto?: boolean;
    revision?: DesktopSettings["workspaceRevision"];
    class?: string;
    retryPlan?: () => void;
    children: Snippet;
  } = $props();
  let checking = $state(false);
  let inventory = $state<Inventory>();
  let probe: AbortController | undefined;
  onDestroy(() => probe?.abort());
  $effect(() => {
    if (auto && !untrack(() => inventory)) untrack(() => void check());
  });

  export async function check(force = false) {
    probe?.abort();
    const request = (probe = new AbortController());
    checking = true;
    try {
      const result = await desktop<Inventory>(
        "next/tools",
        force ? { diagnostics: true, force: true } : { diagnostics: true },
        request.signal,
        revision
      );
      if (!request.signal.aborted) {
        rememberToolsInventory(result);
        inventory = result;
      }
    } catch {
      if (!request.signal.aborted) inventory = { status: "check_failed" };
    } finally {
      if (probe === request) checking = false;
    }
  }
</script>

<div class={["utility-spread", className]}>
  <div>
    {#if checking}
      <p role="status">{t.checking}</p>
    {:else if inventory?.status === "ok"}
      <ToolHealth tools={inventory.tools} />
    {:else if inventory}
      <p role="alert">{t.checkFailures[inventory.status]}</p>
    {:else}
      <p>{t.toolsUnchecked}</p>
    {/if}
  </div>

  <div class="utility-actions">
    <button
      type="button"
      class="utility-button"
      disabled={checking}
      onclick={() => {
        retryPlan?.();
        void check(Boolean(inventory));
      }}
    >
      {inventory ? t.check : t.checkTools}
    </button>
    {@render children()}
  </div>

  <style>
    p {
      margin: 0;
      font-size: var(--fs-sm);
    }
  </style>
</div>
