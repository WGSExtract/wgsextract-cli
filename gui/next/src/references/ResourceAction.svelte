<script lang="ts">
  import { onDestroy, tick } from "svelte";
  import { jobHref } from "../jobs/format.ts";
  import { manageResource, removeReferenceResource, type ResourceSelection } from "./api.ts";
  import type { resourceText } from "./resource-text.ts";
  import { referenceText as t } from "./strings.ts";

  let {
    action,
    label,
    selection,
    disabled = false,
    changed,
    checkLabel,
    buttonLabel,
    variant = "default",
    menuItem = false,
    copy,
  }: {
    action: "remove" | "verify";
    label: string;
    selection: ResourceSelection;
    disabled?: boolean;
    changed: () => void;
    checkLabel?: string;
    buttonLabel?: string;
    variant?: "default" | "quiet";
    menuItem?: boolean;
    copy: ReturnType<typeof resourceText>;
  } = $props();
  const controller = new AbortController();
  onDestroy(() => controller.abort());
  let dialog = $state<HTMLDialogElement>();
  let confirming = $state<ResourceSelection>();
  let busy = $state(false);
  let message = $state("");
  let error = $state("");
  let job = $state<string>();
  const name = $derived(action === "remove" ? copy.remove(label) : (checkLabel ?? copy.verify(label)));

  async function open() {
    if (action === "verify") return run(selection);
    confirming = { ...selection, options: selection.options ? { ...selection.options } : undefined };
    await tick();
    dialog?.showModal();
  }

  async function run(target: ResourceSelection) {
    error = message = "";
    job = undefined;
    busy = true;
    try {
      const result =
        action === "remove"
          ? await removeReferenceResource(target, controller.signal)
          : await manageResource(target, action, controller.signal);
      if (result.job) {
        job = result.job.id;
        message = t.started;
      } else if (result.checked?.status) {
        message = result.checked.status === "verified" ? copy.verified : statusMessage(result.checked.status);
      } else {
        throw new Error(t.checkFailed);
      }
      changed();
    } catch (cause) {
      if (!controller.signal.aborted) error = cause instanceof Error ? cause.message : t.checkFailed;
    } finally {
      busy = false;
    }
  }

  function statusMessage(status: string) {
    if (status === "installed") return copy.installed;
    if (status === "incomplete") return copy.incomplete;
    if (status === "unavailable") return copy.unavailable;
    return copy.missing;
  }
</script>

<button
  class={variant === "quiet" ? (action === "remove" ? "action-quiet action-danger" : "action-quiet") : "utility-button"}
  class:file-overflow-danger={menuItem && action === "remove"}
  role={menuItem ? "menuitem" : undefined}
  type="button"
  disabled={disabled || busy}
  aria-label={name}
  onclick={open}
>
  {buttonLabel ?? name}
</button>
{#if message}<small class="resource-feedback" role="status">
    {message}
    {#if job}<a class="ui-button" data-size="small" href={jobHref(job)}>{copy.result}</a>{/if}
  </small>{/if}
{#if error}<small class="resource-feedback" role="alert">{error}</small>{/if}
{#if action === "remove"}
  <dialog class="job-dialog" bind:this={dialog} aria-label={copy.confirm(label)}>
    {#if confirming}
      {@const target = confirming}
      <h2>{copy.confirm(label)}</h2>
      <p>{copy.impact(target.expected)}</p>
      <div class="job-row job-dialog-actions">
        <button type="button" class="job-button" onclick={() => dialog?.close()}>{copy.keep}</button>
        <button
          type="button"
          class="job-button job-danger"
          onclick={() => {
            dialog?.close();
            void run(target);
          }}
        >
          {copy.remove(label)}
        </button>
      </div>
    {/if}
  </dialog>
{/if}

<style>
  .resource-feedback {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    white-space: nowrap;
  }
  dialog {
    text-align: start;
  }
</style>
