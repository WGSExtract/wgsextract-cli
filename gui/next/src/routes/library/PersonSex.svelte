<script lang="ts">
  import { onDestroy } from "svelte";
  import { Hourglass, Info } from "@lucide/svelte";
  import { message } from "../../locale.ts";
  import { sexSource, type SexEvidence } from "../../sample-sex.ts";
  import SexValue from "../../components/SexValue.svelte";
  import { sexIconName } from "../../components/sex-icon.ts";

  let {
    fact,
    busyStatus,
    busy,
    statusMessage,
    errorMessage,
  }: {
    fact?: SexEvidence;
    busyStatus: string;
    busy: boolean;
    statusMessage: string;
    errorMessage: string;
  } = $props();

  const instanceId = $props.id();
  const sourceTooltipId = `${instanceId}-sex-source`;
  const sexValue = $derived(fact?.value ?? "Unknown");
  const sourceText = $derived(sexSource(fact));
  let sourceWrap = $state<HTMLSpanElement>();
  let sourceTrigger = $state<HTMLButtonElement>();
  let sourceTooltip = $state<HTMLSpanElement>();
  let sourceHovered = $state(false);
  let sourceTooltipHovered = $state(false);
  let sourceFocused = $state(false);
  let sourcePinned = $state(false);
  let sourceDismissed = $state(false);
  let sourcePointerDown = false;
  let sourceLeaveTimer: ReturnType<typeof setTimeout> | null = null;
  const HOVER_LEAVE_GRACE_MS = 150;
  const sourceVisible = $derived(
    (sourcePinned || sourceHovered || sourceTooltipHovered || sourceFocused) && !sourceDismissed
  );

  function clearSourceLeaveTimer() {
    if (sourceLeaveTimer !== null) {
      clearTimeout(sourceLeaveTimer);
      sourceLeaveTimer = null;
    }
  }

  function scheduleSourceHoverClose() {
    clearSourceLeaveTimer();
    sourceLeaveTimer = setTimeout(() => {
      sourceLeaveTimer = null;
      if (!sourceTooltipHovered) {
        sourceHovered = false;
        if (!sourcePinned && !sourceFocused) sourceDismissed = false;
      }
    }, HOVER_LEAVE_GRACE_MS);
  }

  function positionSourceTooltip() {
    if (!sourceTrigger || !sourceTooltip) return;
    const rect = sourceTrigger.getBoundingClientRect();
    const barHeight = __WGSE_DEV_BUILD__
      ? Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--dev-build-bar-height")) || 0
      : 0;
    const margin = 8;
    const availableBottom = window.innerHeight - barHeight - margin;
    const maxHeight = Math.max(48, availableBottom - margin);
    sourceTooltip.style.maxBlockSize = `${maxHeight}px`;
    const { offsetWidth, offsetHeight } = sourceTooltip;
    const viewportWidth = document.documentElement.clientWidth;
    const left = Math.max(margin, Math.min(rect.left, viewportWidth - offsetWidth - margin));
    // Anchor flush against the trigger so moving the pointer onto the tooltip never crosses a gap.
    const top = rect.bottom + offsetHeight <= availableBottom ? rect.bottom : rect.top - offsetHeight;
    sourceTooltip.style.left = `${left}px`;
    sourceTooltip.style.top = `${Math.max(margin, Math.min(top, availableBottom - offsetHeight))}px`;
  }

  function toggleSourceTooltip() {
    clearSourceLeaveTimer();
    sourcePointerDown = false;
    if (sourcePinned || sourceFocused) {
      sourcePinned = false;
      sourceHovered = false;
      sourceTooltipHovered = false;
      sourceFocused = false;
      sourceDismissed = true;
    } else {
      sourcePinned = true;
      sourceDismissed = false;
    }
  }

  $effect(() => {
    if (!sourceVisible || !sourceTooltip) return;
    positionSourceTooltip();
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        clearSourceLeaveTimer();
        sourcePinned = false;
        sourceFocused = false;
        sourceDismissed = true;
      }
    }
    function onOutsidePointerDown(event: PointerEvent) {
      const target = event.target;
      if (target instanceof Node && sourceWrap && !sourceWrap.contains(target)) {
        clearSourceLeaveTimer();
        sourcePinned = false;
        sourceHovered = false;
        sourceTooltipHovered = false;
        sourceFocused = false;
        sourceDismissed = false;
      }
    }
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("pointerdown", onOutsidePointerDown, true);
    window.addEventListener("resize", positionSourceTooltip);
    window.addEventListener("scroll", positionSourceTooltip, true);
    return () => {
      clearSourceLeaveTimer();
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("pointerdown", onOutsidePointerDown, true);
      window.removeEventListener("resize", positionSourceTooltip);
      window.removeEventListener("scroll", positionSourceTooltip, true);
    };
  });

  onDestroy(clearSourceLeaveTimer);
</script>

<div class="person-sex">
  <p class="person-sex-fact">
    <span class="person-sex-reading">
      {#if sexIconName(sexValue)}
        <span class="visually-hidden">{message("next.ui.routes.personSex.sample-sex")}</span>
      {:else}
        <span>{message("next.ui.routes.personSex.sex-label")}</span>
      {/if}
      <span class="person-sex-value"><SexValue value={sexValue} /></span>
    </span>
    <span
      class="person-sex-source-wrap"
      role="presentation"
      bind:this={sourceWrap}
      onpointerenter={(event) => {
        if (event.pointerType === "touch") return;
        clearSourceLeaveTimer();
        sourceHovered = true;
        sourceDismissed = false;
      }}
      onpointerleave={(event) => {
        if (event.pointerType === "touch") return;
        scheduleSourceHoverClose();
      }}
    >
      <button
        type="button"
        class="person-sex-info"
        aria-label={message("next.ui.routes.personSex.sex-evidence-source")}
        aria-expanded={sourceVisible}
        aria-describedby={sourceVisible ? sourceTooltipId : undefined}
        bind:this={sourceTrigger}
        onpointerdown={() => {
          sourcePointerDown = true;
        }}
        onfocus={() => {
          if (!sourcePointerDown) {
            sourceFocused = true;
            sourceDismissed = false;
          }
          sourcePointerDown = false;
        }}
        onblur={() => {
          sourceFocused = false;
          sourcePinned = false;
          if (!sourceHovered && !sourceTooltipHovered) sourceDismissed = false;
          sourcePointerDown = false;
        }}
        onclick={toggleSourceTooltip}
      >
        <Info size={16} aria-hidden="true" />
      </button>
      {#if sourceVisible}
        <span
          class="person-sex-tooltip"
          role="tooltip"
          id={sourceTooltipId}
          bind:this={sourceTooltip}
          onpointerenter={(event) => {
            if (event.pointerType === "touch") return;
            clearSourceLeaveTimer();
            sourceTooltipHovered = true;
          }}
          onpointerleave={(event) => {
            if (event.pointerType === "touch") return;
            sourceTooltipHovered = false;
            scheduleSourceHoverClose();
          }}
        >
          {sourceText}
        </span>
      {/if}
    </span>
    <span class="person-busy" role="status" title={busy ? busyStatus : undefined}>
      {#if busy}<Hourglass size={16} aria-hidden="true" />{/if}
      <span class="visually-hidden">{busyStatus}</span>
    </span>
  </p>
  {#if statusMessage}
    <p class="person-sex-note" role="status">{statusMessage}</p>
  {/if}
  {#if errorMessage}
    <p class="person-sex-error" role="alert">{errorMessage}</p>
  {/if}
</div>

<style>
  .person-sex {
    font-size: var(--fs-sm, 13px);
  }
  .person-busy {
    display: inline-flex;
    flex: 0 0 16px;
    color: var(--c-text-2);
  }
  .person-sex-fact,
  .person-sex-reading {
    display: flex;
    align-items: center;
    gap: var(--sp-1);
    min-inline-size: 0;
  }
  .person-sex-fact {
    margin: 0;
    line-height: 1.45;
  }
  .person-sex-reading {
    flex-wrap: wrap;
    overflow-wrap: anywhere;
  }
  .person-sex-value {
    display: inline-flex;
  }
  .person-sex-source-wrap {
    position: relative;
    display: inline-flex;
    align-items: center;
  }
  .person-sex-info {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    inline-size: calc(var(--v2-h) - 6px);
    block-size: calc(var(--v2-h) - 6px);
    padding: 0;
    border: 0;
    border-radius: var(--r-pill, 999px);
    background: transparent;
    color: var(--c-text-2, var(--muted, #5c6370));
    cursor: pointer;
    line-height: 1;
  }
  .person-sex-info:hover,
  .person-sex-info:focus-visible {
    color: var(--c-text);
    background: var(--c-surface-2);
  }
  .person-sex-tooltip {
    position: fixed;
    z-index: 30;
    box-sizing: border-box;
    width: max-content;
    max-width: min(34ch, calc(100vw - 16px));
    padding: 6px 10px;
    border: 1px solid var(--c-border-strong);
    border-radius: var(--v2-r);
    background: var(--c-surface);
    color: var(--c-text);
    box-shadow: var(--shadow-2);
    font-size: var(--fs-xs, 12px);
    font-weight: 400;
    line-height: 1.4;
    overflow-wrap: anywhere;
    overflow-y: auto;
  }
  @media (max-width: 800px), (pointer: coarse) {
    .person-sex-info {
      min-inline-size: var(--touch-target);
      min-block-size: var(--touch-target);
    }
  }
  .person-sex-note {
    color: var(--c-text-2, var(--muted, #5c6370));
  }
  .person-sex-note,
  .person-sex-error {
    margin: 4px 0 0;
  }
  .person-sex-error {
    color: var(--c-danger, var(--danger, #b42318));
  }
</style>
