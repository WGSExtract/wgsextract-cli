<script lang="ts">
  import { onDestroy, onMount, untrack, type Snippet } from "svelte";
  import { formatDate } from "../locale.ts";
  import {
    cachedToolsInventory,
    desktop,
    isLastToolsCheck,
    rememberToolsInventory,
    toolsInventoryChanged,
    type DesktopSettings,
    type Inventory,
  } from "./api.ts";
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
  let inventory = $state<Inventory | undefined>(untrack(cachedToolsInventory));
  let probe: AbortController | undefined;
  const historyRequest = new AbortController();
  onDestroy(() => {
    probe?.abort();
    historyRequest.abort();
  });
  onMount(() => {
    const refresh = () => {
      historyRequest.abort();
      inventory = cachedToolsInventory();
    };
    window.addEventListener(toolsInventoryChanged, refresh);
    if (!auto) {
      void desktop<unknown>("next/tools", { cachedOnly: true }, historyRequest.signal, revision)
        .then((result) => {
          if (!historyRequest.signal.aborted && isLastToolsCheck(result)) inventory = result;
        })
        .catch(() => undefined);
    }
    return () => window.removeEventListener(toolsInventoryChanged, refresh);
  });
  let autoRequested = false;
  $effect(() => {
    if (auto && !autoRequested) {
      autoRequested = true;
      untrack(() => void check());
    }
  });

  export async function check(force = false) {
    historyRequest.abort();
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
    {#if inventory?.checkedAt}
      <p>
        {t.toolsLastChecked(formatDate(new Date(inventory.checkedAt), { dateStyle: "medium", timeStyle: "short" }))}
      </p>
    {/if}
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
