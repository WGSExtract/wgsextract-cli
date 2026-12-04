<script lang="ts">
  import { tick } from "svelte";
  import { desktopFetch } from "../desktop-api.ts";
  import { bytes, time } from "../jobs/format.ts";
  import { copyInventory, idleText, type WorkingCopy } from "../working-copies.ts";

  let { labels, revision, savedValues, disabled, removing = $bindable(false) }: {
    labels: Record<string, string>; revision?: string; savedValues: object; disabled: boolean; removing?: boolean;
  } = $props();
  let inventory = $state<ReturnType<typeof copyInventory>>();
  let loading = $state(true);
  let message = $state<"busy" | "removeFailed" | "removed">();
  let controller: AbortController | undefined;
  let refreshButton: HTMLButtonElement;
  const idle = $derived(inventory?.copies.filter((copy) => !copy.in_use) ?? []);
  const locked = $derived(disabled || loading || removing);

  $effect(() => {
    // Re-read after the settings are saved; an unsaved folder is never queried.
    void savedValues;
    controller = new AbortController();
    void load(controller.signal);
    return () => controller?.abort();
  });

  function fetchCopies(url: `/v1/${string}`, signal: AbortSignal, method = "GET") {
    return desktopFetch(url, { signal, method, headers: revision === undefined ? {} : { "x-wgse-workspace-revision": revision } });
  }

  async function load(signal = controller?.signal) {
    if (!signal || signal.aborted) return;
    loading = true;
    try {
      const response = await fetchCopies("/v1/working-copies", signal);
      if (!response.ok) throw new Error();
      const next = copyInventory(await response.json());
      if (!signal.aborted) inventory = next;
    } catch { if (!signal.aborted) inventory = undefined; }
    finally { if (!signal.aborted) loading = false; }
  }

  async function remove(copies: readonly WorkingCopy[], event: MouseEvent) {
    const signal = controller?.signal;
    if (locked || !copies.length || !signal || signal.aborted) return;
    const focused = document.activeElement === event.currentTarget;
    removing = true;
    message = undefined;
    let busy = false;
    let failed = false;
    try {
      for (const { id } of copies) {
        const response = await fetchCopies(`/v1/working-copies/${id}`, signal, "DELETE");
        if (response.status === 409) {
          const error = await response.json().catch(() => undefined);
          if (error?.code === "working_copy_busy") busy = true;
          else { failed = true; break; }
        } else if (!response.ok && response.status !== 404) {
          failed = true;
          break;
        }
      }
    } catch { failed = true; }
    finally {
      if (!signal.aborted) {
        message = failed ? "removeFailed" : busy ? "busy" : "removed";
        await load(signal);
        removing = false;
        await tick();
        if (focused && document.activeElement === document.body) refreshButton?.focus();
      } else removing = false;
    }
  }
</script>

<div class="working-copies" aria-labelledby="working-copies-title" role="group">
  <div class="utility-spread">
    <h3 id="working-copies-title">{labels.inventory}</h3>
    <div class="utility-actions">
      <button bind:this={refreshButton} type="button" class="utility-button" disabled={loading || removing || disabled}
        onclick={() => { message = undefined; void load(); }}>{labels.refresh}</button>
      <button type="button" class="utility-button" disabled={locked || !idle.length}
        onclick={(event) => remove(idle, event)}>{labels.removeAll}</button>
    </div>
  </div>
  <p class="utility-caption">{labels.inventoryHelp}
    {#if inventory}{idleText(labels.expiry, inventory.idleHours)}{/if}
  </p>
  {#if message}
    <p role={message === "removeFailed" ? "alert" : "status"}>{labels[message]}</p>
  {/if}
  {#if loading && !inventory}
    <p role="status">{labels.loading}</p>
  {:else if !inventory}
    <p role="status">{labels.unavailable}</p>
  {:else if inventory.copies.length === 0}
    <p>{labels.empty}</p>
  {:else}
    <ul class="utility-list" aria-busy={loading || removing}>
      {#each inventory.copies as copy (copy.id)}
        <li class="utility-field">
          <span>
            <strong><bdi>{copy.name}</bdi></strong>
            <small>{bytes(copy.bytes)} · {labels.used.replace("%{date}", time(copy.last_used * 1000, true))}</small>
          </span>
          <div class="utility-spread">
            <span>{copy.in_use ? labels.inUse : labels.idle}
              {#if copy.in_use}<small id={`copy-in-use-${copy.id}`}>{labels.inUseReason}</small>{/if}
            </span>
            <button type="button" class="utility-button" disabled={locked || copy.in_use}
              aria-describedby={copy.in_use ? `copy-in-use-${copy.id}` : undefined}
              onclick={(event) => remove([copy], event)}>{labels.remove}</button>
          </div>
        </li>
      {/each}
    </ul>
  {/if}
</div>

<style>
  .working-copies { border-top: 1px solid var(--c-border); padding-top: 12px; }
  h3 { margin: 0; font-size: var(--fs-sm); }
  .utility-caption { margin-top: 8px; }
  li strong { overflow-wrap: anywhere; }
  li div { min-width: 0; }
</style>
