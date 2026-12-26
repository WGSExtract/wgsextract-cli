<script lang="ts">
  import { onDestroy } from "svelte";
  import ResourceRemovalDialog from "./ResourceRemovalDialog.svelte";
  import type { ResourceActionFeedback, ResourceRemovalConfirmation } from "./resource-action.ts";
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
    close,
    onFeedback,
    onConfirm,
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
    close?: () => void;
    onFeedback?: (feedback: ResourceActionFeedback) => void;
    onConfirm?: (confirmation: ResourceRemovalConfirmation) => void;
    copy: ReturnType<typeof resourceText>;
  } = $props();
  const controller = new AbortController();
  onDestroy(() => controller.abort());
  let confirming = $state<ResourceRemovalConfirmation>();
  let busy = $state(false);
  let message = $state("");
  let error = $state("");
  let job = $state<string>();
  const name = $derived(action === "remove" ? copy.remove(label) : (checkLabel ?? copy.verify(label)));

  async function open() {
    close?.();
    if (action === "verify") return run(selection);
    const target = { ...selection, options: selection.options ? { ...selection.options } : undefined };
    const confirmation = { label, selection: target, run: () => void run(target) };
    if (onConfirm) onConfirm(confirmation);
    else confirming = confirmation;
  }

  async function run(target: ResourceSelection) {
    error = "";
    message = action === "remove" ? t.removing : t.checking;
    job = undefined;
    busy = true;
    onFeedback?.({ message, error, job });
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
      message = "";
      if (!controller.signal.aborted) error = cause instanceof Error ? cause.message : t.checkFailed;
    } finally {
      busy = false;
      onFeedback?.({ message, error, job });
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
  class={variant === "quiet"
    ? action === "remove"
      ? "action-quiet action-danger"
      : "action-quiet"
    : action === "remove"
      ? "utility-button action-danger"
      : "utility-button"}
  class:file-overflow-danger={menuItem && action === "remove"}
  role={menuItem ? "menuitem" : undefined}
  type="button"
  disabled={disabled || busy}
  aria-label={name}
  onclick={open}
>
  {buttonLabel ?? name}
</button>
{#if !onFeedback && message}<small class="resource-feedback" role="status">
    {message}
    {#if job}<a class="ui-button" data-size="small" href={jobHref(job)}>{copy.result}</a>{/if}
  </small>{/if}
{#if !onFeedback && error}<small class="resource-feedback" role="alert">{error}</small>{/if}
{#if action === "remove" && !onConfirm}
  <ResourceRemovalDialog confirmation={confirming} {copy} onClose={() => (confirming = undefined)} />
{/if}

<style>
  .resource-feedback {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    white-space: nowrap;
  }
</style>
