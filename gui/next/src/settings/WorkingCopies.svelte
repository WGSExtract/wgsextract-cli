<script lang="ts">
  import { tick } from "svelte";
  import { desktopFetch, desktopJson } from "../desktop-api.ts";
  import { bytes, time } from "../jobs/format.ts";
  import { activeLocale, formatNumber } from "../locale.ts";
  import { copyInventory, idleText, type WorkingCopy } from "../working-copies.ts";

  let {
    labels,
    revision,
    savedValues,
    disabled,
    removing = $bindable(false),
  }: {
    labels: Record<string, string>;
    revision?: string;
    savedValues: object;
    disabled: boolean;
    removing?: boolean;
  } = $props();
  let inventory = $state<ReturnType<typeof copyInventory>>();
  let loading = $state(true);
  let outcome = $state<{ failed: boolean; kept: number }>();
  let selection = $state<readonly WorkingCopy[]>();
  let controller: AbortController | undefined;
  let refreshButton: HTMLButtonElement;
  let confirmation: HTMLDialogElement;
  let keepButton: HTMLButtonElement;
  let opener: HTMLButtonElement | undefined;
  const idle = $derived(inventory?.copies.filter((copy) => !copy.in_use) ?? []);
  const locked = $derived(disabled || loading || removing);
  const selectionSummary = $derived(
    selection
      ? (
          (new Intl.PluralRules(activeLocale()).select(selection.length) === "one"
            ? labels.confirmCountOne
            : labels.confirmCountMany) ?? ""
        )
          .replace("%{count}", formatNumber(selection.length))
          .replace("%{size}", bytes(selection.reduce((total, copy) => total + copy.bytes, 0)))
      : ""
  );

  $effect(() => {
    // Re-read after the settings are saved; an unsaved folder is never queried.
    void savedValues;
    controller = new AbortController();
    void load(controller.signal);
    return () => controller?.abort();
  });

  function fetchCopies(url: `/v1/${string}`, signal: AbortSignal, method = "GET") {
    return desktopFetch(url, {
      signal,
      method,
      headers: revision === undefined ? {} : { "x-wgse-workspace-revision": revision },
    });
  }

  async function load(signal = controller?.signal) {
    if (!signal || signal.aborted) return;
    loading = true;
    try {
      const response = await fetchCopies("/v1/working-copies", signal);
      if (!response.ok) throw new Error();
      const next = copyInventory(await desktopJson(response));
      if (!signal.aborted) inventory = next;
    } catch {
      if (!signal.aborted) inventory = undefined;
    } finally {
      if (!signal.aborted) loading = false;
    }
  }

  async function confirmRemove(copies: readonly WorkingCopy[], event: MouseEvent) {
    if (locked || selection || !copies.length) return;
    opener = event.currentTarget instanceof HTMLButtonElement ? event.currentTarget : undefined;
    selection = copies;
    await tick();
    confirmation.showModal();
    keepButton.focus();
  }

  function closeConfirmation() {
    confirmation.close();
    selection = undefined;
    if (!removing) opener?.focus();
    opener = undefined;
  }

  async function remove() {
    const copies = selection;
    const signal = controller?.signal;
    if (locked || !copies?.length || !signal || signal.aborted) return;
    const trigger = opener;
    removing = true;
    outcome = undefined;
    closeConfirmation();
    let kept = 0;
    let failed = false;
    try {
      for (const { id } of copies) {
        const response = await fetchCopies(`/v1/working-copies/${id}`, signal, "DELETE");
        if (response.status === 409) {
          const problem = (await response.json().catch(() => undefined)) as { error?: { code?: string } } | undefined;
          if (problem?.error?.code === "working_copy_busy") kept++;
          else {
            failed = true;
            break;
          }
        } else if (!response.ok && response.status !== 404) {
          failed = true;
          break;
        }
      }
    } catch {
      failed = true;
    } finally {
      if (!signal.aborted) {
        outcome = { failed, kept };
        await load(signal);
        removing = false;
        await tick();
        if (document.activeElement === document.body || document.activeElement === trigger) {
          if (trigger?.isConnected && !trigger.disabled) trigger.focus();
          else refreshButton?.focus();
        }
      } else removing = false;
    }
  }
</script>

<div class="working-copies" aria-labelledby="working-copies-title" role="group">
  <div class="utility-spread">
    <h3 id="working-copies-title">{labels.inventory}</h3>
    <div class="utility-actions">
      <button
        bind:this={refreshButton}
        type="button"
        class="utility-button"
        disabled={loading || removing || disabled}
        onclick={() => {
          outcome = undefined;
          void load();
        }}
      >
        {labels.refresh}
      </button>
      <button
        type="button"
        class="utility-button"
        disabled={locked || !idle.length}
        onclick={(event) => confirmRemove(idle, event)}
      >
        {labels.removeAll}
      </button>
    </div>
  </div>
  <p class="utility-caption">
    {labels.inventoryHelp}
    {#if inventory && labels.expiry}{idleText(labels.expiry, inventory.idleHours)}{/if}
  </p>
  {#if outcome?.failed}<p role="alert">{labels.removeFailed}</p>{/if}
  {#if outcome?.kept}
    <p role="status">
      {(
        (new Intl.PluralRules(activeLocale()).select(outcome.kept) === "one" ? labels.keptOne : labels.keptMany) ?? ""
      ).replace("%{count}", formatNumber(outcome.kept))}
    </p>
  {:else if outcome && !outcome.failed}
    <p role="status">{labels.removed}</p>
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
            <small>
              {bytes(copy.bytes)} · {(labels.used ?? "").replace("%{date}", time(copy.last_used * 1000, true))}
            </small>
          </span>
          <div class="utility-spread">
            <span>
              {copy.in_use ? labels.inUse : labels.idle}
              {#if copy.in_use}<small id={`copy-in-use-${copy.id}`}>{labels.inUseReason}</small>{/if}
            </span>
            <button
              type="button"
              class="utility-button"
              disabled={locked || copy.in_use}
              aria-describedby={copy.in_use ? `copy-in-use-${copy.id}` : undefined}
              onclick={(event) => confirmRemove([copy], event)}
            >
              {labels.remove}
            </button>
          </div>
        </li>
      {/each}
    </ul>
  {/if}
</div>

<dialog
  class="library-dialog"
  bind:this={confirmation}
  oncancel={(event) => {
    event.preventDefault();
    closeConfirmation();
  }}
  aria-labelledby="copy-confirm-title"
  aria-describedby="copy-confirm-help"
>
  <header><h2 id="copy-confirm-title">{labels.confirmTitle}</h2></header>
  <div class="library-dialog-body" id="copy-confirm-help">
    {#if selection?.length === 1 && selection[0]}<p><strong><bdi>{selection[0].name}</bdi></strong></p>{/if}
    <p>{selectionSummary}</p>
    <p>{labels.confirmHelp}</p>
  </div>
  <footer>
    <button class="quiet" type="button" bind:this={keepButton} onclick={closeConfirmation}>{labels.keep}</button>
    <button class="primary danger-action" type="button" disabled={locked} onclick={remove}>{labels.remove}</button>
  </footer>
</dialog>

<style>
  .working-copies {
    border-top: 1px solid var(--c-border);
    padding-top: 12px;
  }
  h3 {
    margin: 0;
    font-size: var(--fs-sm);
  }
  .utility-caption {
    margin-top: 8px;
  }
  li strong {
    overflow-wrap: anywhere;
  }
  li div {
    min-width: 0;
  }
</style>
