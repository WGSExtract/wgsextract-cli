<script lang="ts">
  import { onMount, tick } from "svelte";
  import { SvelteMap } from "svelte/reactivity";
  import { RotateCcw, X, ZoomIn, ZoomOut } from "@lucide/svelte";
  import { formatNumber, message } from "../../locale.ts";
  import { text } from "../../strings.ts";
  import {
    computeDisplayRect,
    CROP_CIRCLE_RATIO,
    INITIAL_CROP_STATE,
    isDefaultCrop,
    MAX_CROP_ZOOM,
    MIN_CROP_ZOOM,
    panCrop,
    pinchCrop,
    renderCroppedPhotoFile,
    rescaleCropState,
    zoomCropAt,
    type CropPoint,
    type CropState,
    type DecodedCropPhoto,
  } from "./photo-crop.ts";

  const DEFAULT_STAGE_SIZE = 320;
  const CIRCLE_RADIUS_PCT = (CROP_CIRCLE_RATIO * 100) / 2;
  const BUTTON_ZOOM_STEP = 0.25;
  const KEY_PAN_STEP = 10;
  const KEY_PAN_SHIFT_STEP = 30;

  let {
    photo,
    personName,
    returnFocusTo,
    onSave,
    onCancel,
    formatError,
  }: {
    photo: DecodedCropPhoto;
    personName: string;
    returnFocusTo?: HTMLElement;
    onSave: (file: File, signal: AbortSignal) => Promise<void>;
    onCancel: () => void;
    formatError?: (error: unknown) => string;
  } = $props();

  const uid = $props.id();
  const titleId = `${uid}-title`;
  const hintId = `${uid}-hint`;
  const maskId = `${uid}-mask`;

  const scope = new AbortController();
  let dialog = $state<HTMLDialogElement>();
  let stageEl = $state<HTMLDivElement>();
  let opener: HTMLElement | undefined;

  let stageSize = $state(DEFAULT_STAGE_SIZE);
  let cropState = $state<CropState>({ ...INITIAL_CROP_STATE });
  let dragging = $state(false);
  let saving = $state(false);
  let error = $state("");

  const activePointers = new SvelteMap<number, CropPoint>();
  let prevPinchDistance: number | null = null;
  let prevPinchMidpoint: CropPoint | null = null;

  const imageDims = $derived({ width: photo.width, height: photo.height });
  const cropDiameter = $derived(stageSize * CROP_CIRCLE_RATIO);
  const display = $derived(computeDisplayRect(imageDims, stageSize, cropDiameter, cropState));
  const zoomReadout = $derived(
    `${formatNumber(cropState.zoom, { minimumFractionDigits: 1, maximumFractionDigits: 1 })}×`
  );
  const canZoomOut = $derived(!saving && cropState.zoom > MIN_CROP_ZOOM + 1e-4);
  const canZoomIn = $derived(!saving && cropState.zoom < MAX_CROP_ZOOM - 1e-4);
  const canReset = $derived(!saving && !isDefaultCrop(cropState));

  function updateStageMeasurement(nextSize: number) {
    if (!Number.isFinite(nextSize) || nextSize <= 0 || nextSize === stageSize) return;
    const prevDiameter = stageSize * CROP_CIRCLE_RATIO;
    const nextDiameter = nextSize * CROP_CIRCLE_RATIO;
    stageSize = nextSize;
    cropState = rescaleCropState(cropState, prevDiameter, nextDiameter, imageDims);
  }

  function restoreOpenerFocus(target: HTMLElement | undefined) {
    if (!target) return;
    void tick().then(() => {
      if (!target.isConnected) return;
      if (target instanceof HTMLButtonElement && target.disabled) return;
      if (target.hasAttribute("disabled")) return;
      target.focus();
    });
  }

  onMount(() => {
    opener = returnFocusTo ?? (document.activeElement instanceof HTMLElement ? document.activeElement : undefined);
    if (dialog && !dialog.open) {
      dialog.showModal();
    }
    if (stageEl) {
      const initialWidth = stageEl.getBoundingClientRect().width || stageEl.clientWidth;
      if (initialWidth > 0) updateStageMeasurement(initialWidth);
    }
    const observer =
      typeof ResizeObserver !== "undefined" && stageEl
        ? new ResizeObserver((entries) => {
            const width = entries[0]?.contentRect.width;
            if (width && width > 0) updateStageMeasurement(width);
          })
        : null;
    if (observer && stageEl) observer.observe(stageEl);

    void tick().then(() => {
      if (dialog?.open) stageEl?.focus({ preventScroll: true });
    });

    return () => {
      observer?.disconnect();
      scope.abort();
      photo.revoke();
      if (dialog?.open) dialog.close();
      restoreOpenerFocus(opener);
    };
  });

  $effect(() => {
    const el = stageEl;
    if (!el) return;
    const handleWheel = (event: WheelEvent) => {
      event.preventDefault();
      if (saving) return;
      const rect = el.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      const lineFactor = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? rect.height : 1;
      const rawDelta = Math.max(-240, Math.min(240, event.deltaY * lineFactor));
      if (rawDelta === 0) return;
      const factor = Math.exp(-rawDelta * 0.0025);
      const focal: CropPoint = {
        x: event.clientX - (rect.left + rect.width / 2),
        y: event.clientY - (rect.top + rect.height / 2),
      };
      cropState = zoomCropAt(cropState, cropState.zoom * factor, focal, imageDims, cropDiameter);
    };
    el.addEventListener("wheel", handleWheel, { passive: false });
    return () => {
      el.removeEventListener("wheel", handleWheel);
    };
  });

  function dismiss() {
    if (saving) return;
    if (dialog?.open) dialog.close();
    onCancel();
  }

  function handleBackdropClick(event: MouseEvent) {
    if (event.target === dialog && !saving) dismiss();
  }

  function pointerPair(): [CropPoint, CropPoint] | null {
    if (activePointers.size < 2) return null;
    const iterator = activePointers.values();
    const first = iterator.next().value;
    const second = iterator.next().value;
    return first && second ? [first, second] : null;
  }

  function distanceBetween(a: CropPoint, b: CropPoint): number {
    return Math.hypot(b.x - a.x, b.y - a.y);
  }

  function midpointBetween(a: CropPoint, b: CropPoint): CropPoint {
    return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
  }

  function handlePointerDown(event: PointerEvent & { currentTarget: HTMLDivElement }) {
    if (saving) return;
    if (event.pointerType === "mouse" && event.button !== 0) return;
    event.currentTarget.focus({ preventScroll: true });
    event.currentTarget.setPointerCapture(event.pointerId);
    activePointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    dragging = true;
    const pair = pointerPair();
    if (pair) {
      prevPinchDistance = distanceBetween(pair[0], pair[1]);
      prevPinchMidpoint = midpointBetween(pair[0], pair[1]);
    } else {
      prevPinchDistance = null;
      prevPinchMidpoint = null;
    }
  }

  function handlePointerMove(event: PointerEvent & { currentTarget: HTMLDivElement }) {
    if (saving) return;
    const previous = activePointers.get(event.pointerId);
    if (!previous) return;
    const nextPoint: CropPoint = { x: event.clientX, y: event.clientY };
    activePointers.set(event.pointerId, nextPoint);

    if (activePointers.size === 1) {
      const dx = nextPoint.x - previous.x;
      const dy = nextPoint.y - previous.y;
      if (dx !== 0 || dy !== 0) {
        cropState = panCrop(cropState, dx, dy, imageDims, cropDiameter);
      }
      return;
    }

    const pair = pointerPair();
    if (!pair) return;
    const dist = distanceBetween(pair[0], pair[1]);
    const mid = midpointBetween(pair[0], pair[1]);
    if (prevPinchMidpoint && prevPinchDistance && prevPinchDistance > 0 && dist > 0) {
      const rect = event.currentTarget.getBoundingClientRect();
      const centerX = rect.left + rect.width / 2;
      const centerY = rect.top + rect.height / 2;
      cropState = pinchCrop(
        cropState,
        { x: prevPinchMidpoint.x - centerX, y: prevPinchMidpoint.y - centerY },
        { x: mid.x - centerX, y: mid.y - centerY },
        prevPinchDistance,
        dist,
        imageDims,
        cropDiameter
      );
    }
    prevPinchDistance = dist;
    prevPinchMidpoint = mid;
  }

  function handlePointerEnd(event: PointerEvent & { currentTarget: HTMLDivElement }) {
    if (!activePointers.has(event.pointerId)) return;
    activePointers.delete(event.pointerId);
    try {
      if (event.currentTarget.hasPointerCapture(event.pointerId)) {
        event.currentTarget.releasePointerCapture(event.pointerId);
      }
    } catch {
      // Ignore release errors when the pointer was already lost or cancelled.
    }
    const pair = pointerPair();
    if (pair) {
      prevPinchDistance = distanceBetween(pair[0], pair[1]);
      prevPinchMidpoint = midpointBetween(pair[0], pair[1]);
    } else {
      prevPinchDistance = null;
      prevPinchMidpoint = null;
    }
    dragging = activePointers.size > 0;
  }

  function handleStageKeyDown(event: KeyboardEvent) {
    if (saving) return;
    const step = event.shiftKey ? KEY_PAN_SHIFT_STEP : KEY_PAN_STEP;
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      cropState = panCrop(cropState, -step, 0, imageDims, cropDiameter);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      cropState = panCrop(cropState, step, 0, imageDims, cropDiameter);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      cropState = panCrop(cropState, 0, -step, imageDims, cropDiameter);
    } else if (event.key === "ArrowDown") {
      event.preventDefault();
      cropState = panCrop(cropState, 0, step, imageDims, cropDiameter);
    } else if (event.key === "+" || event.key === "=") {
      event.preventDefault();
      stepZoom(BUTTON_ZOOM_STEP);
    } else if (event.key === "-" || event.key === "_") {
      event.preventDefault();
      stepZoom(-BUTTON_ZOOM_STEP);
    } else if (event.key === "0") {
      event.preventDefault();
      resetCrop();
    }
  }

  function setZoomFromCenter(nextZoom: number) {
    cropState = zoomCropAt(cropState, nextZoom, { x: 0, y: 0 }, imageDims, cropDiameter);
  }

  function stepZoom(delta: number) {
    setZoomFromCenter(Math.round((cropState.zoom + delta) * 100) / 100);
  }

  function resetCrop() {
    cropState = { ...INITIAL_CROP_STATE };
  }

  async function handleSave() {
    if (saving) return;
    saving = true;
    error = "";
    try {
      const croppedFile = await renderCroppedPhotoFile(photo, cropDiameter, cropState);
      if (scope.signal.aborted) return;
      await onSave(croppedFile, scope.signal);
    } catch (reason) {
      if (scope.signal.aborted) return;
      error = formatError ? formatError(reason) : message("next.personPhoto.saveFailed");
      saving = false;
    }
  }
</script>

<dialog
  bind:this={dialog}
  class="photo-crop-dialog"
  aria-modal="true"
  aria-labelledby={titleId}
  aria-describedby={hintId}
  aria-busy={saving}
  oncancel={(event) => {
    event.preventDefault();
    if (!saving) dismiss();
  }}
  onclick={handleBackdropClick}
>
  <header class="crop-header">
    <div class="crop-header-text">
      <h2 id={titleId}>{message("next.personPhoto.adjust")}</h2>
      <p class="crop-person-name"><bdi>{personName}</bdi></p>
    </div>
    <button
      type="button"
      class="ui-button"
      data-kind="quiet"
      data-size="small"
      aria-label={text.close}
      disabled={saving}
      onclick={dismiss}
    >
      <X size={16} aria-hidden="true" />
    </button>
  </header>

  <div class="crop-body">
    <p id={hintId} class="crop-hint">{message("next.personPhoto.cropInstructions")}</p>

    <!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions (2D crop stage handles pointer drag and keyboard arrow panning.) -->
    <div
      bind:this={stageEl}
      class="crop-stage"
      class:dragging
      tabindex="0"
      role="application"
      aria-label={message("next.personPhoto.cropStageLabel")}
      onpointerdown={handlePointerDown}
      onpointermove={handlePointerMove}
      onpointerup={handlePointerEnd}
      onpointercancel={handlePointerEnd}
      onkeydown={handleStageKeyDown}
    >
      <img
        class="crop-image"
        src={photo.objectUrl}
        alt=""
        draggable={false}
        style="width: {display.width}px; height: {display.height}px; transform: translate3d({display.left}px, {display.top}px, 0);"
      />
      <svg class="crop-overlay" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
        <defs>
          <mask id={maskId}>
            <rect width="100" height="100" fill="white" />
            <circle cx="50" cy="50" r={CIRCLE_RADIUS_PCT} fill="black" />
          </mask>
        </defs>
        <rect width="100" height="100" fill="rgb(10 15 28 / 0.62)" mask={`url(#${maskId})`} />
        <circle
          cx="50"
          cy="50"
          r={CIRCLE_RADIUS_PCT + 0.35}
          fill="none"
          stroke="rgb(0 0 0 / 0.35)"
          stroke-width="0.6"
        />
        <circle
          cx="50"
          cy="50"
          r={CIRCLE_RADIUS_PCT}
          fill="none"
          stroke="rgb(255 255 255 / 0.94)"
          stroke-width="0.65"
        />
      </svg>
    </div>

    <div class="crop-zoom-row">
      <button
        type="button"
        class="ui-button"
        data-kind="quiet"
        data-size="small"
        aria-label={message("next.personPhoto.zoomOut")}
        disabled={!canZoomOut}
        onclick={() => stepZoom(-BUTTON_ZOOM_STEP)}
      >
        <ZoomOut size={16} aria-hidden="true" />
      </button>
      <input
        class="crop-zoom-slider"
        type="range"
        min={MIN_CROP_ZOOM}
        max={MAX_CROP_ZOOM}
        step="0.01"
        value={cropState.zoom}
        aria-label={message("next.personPhoto.zoom")}
        aria-valuetext={zoomReadout}
        disabled={saving}
        oninput={(event) => setZoomFromCenter(Number(event.currentTarget.value))}
      />
      <button
        type="button"
        class="ui-button"
        data-kind="quiet"
        data-size="small"
        aria-label={message("next.personPhoto.zoomIn")}
        disabled={!canZoomIn}
        onclick={() => stepZoom(BUTTON_ZOOM_STEP)}
      >
        <ZoomIn size={16} aria-hidden="true" />
      </button>
      <span class="crop-zoom-readout" aria-hidden="true">{zoomReadout}</span>
    </div>

    {#if error}
      <p class="crop-error" role="alert">{error}</p>
    {/if}
  </div>

  <footer class="crop-footer">
    <button
      type="button"
      class="ui-button push-start"
      data-kind="quiet"
      data-size="small"
      disabled={!canReset}
      onclick={resetCrop}
    >
      <RotateCcw size={16} aria-hidden="true" />
      {message("next.personPhoto.resetCrop")}
    </button>
    <button type="button" class="ui-button" disabled={saving} onclick={dismiss}>
      {text.cancel}
    </button>
    <button type="button" class="ui-button" data-kind="primary" disabled={saving} onclick={handleSave}>
      {saving ? message("next.personPhoto.uploading") : message("next.personPhoto.save")}
    </button>
  </footer>
</dialog>

<style>
  .photo-crop-dialog {
    width: min(440px, calc(100% - var(--sp-6)));
    max-block-size: calc(100dvh - var(--dev-build-bar-height, 0px) - 32px);
    padding: 0;
    border: 1px solid var(--c-border);
    border-radius: var(--r-lg);
    background: var(--c-surface);
    color: var(--c-text);
    box-shadow: var(--shadow-2);
    overflow: hidden;
  }
  .photo-crop-dialog[open] {
    display: flex;
    flex-direction: column;
  }
  .photo-crop-dialog::backdrop {
    background: var(--c-overlay);
  }
  .crop-header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--sp-3);
    padding: var(--sp-4) var(--sp-5);
    border-bottom: 1px solid var(--c-border);
  }
  .crop-header-text {
    min-width: 0;
    display: grid;
    gap: 2px;
  }
  .crop-header h2 {
    margin: 0;
    font-size: var(--fs-xl);
    line-height: var(--lh-tight);
  }
  .crop-person-name {
    margin: 0;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
    overflow-wrap: anywhere;
  }
  .crop-body {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    padding: var(--sp-4) var(--sp-5);
    display: grid;
    justify-items: center;
    gap: var(--sp-3);
  }
  .crop-hint {
    margin: 0;
    width: 100%;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
  }
  .crop-stage {
    position: relative;
    width: min(320px, 100%);
    aspect-ratio: 1;
    overflow: hidden;
    border-radius: var(--r-md);
    box-shadow: 0 0 0 1px var(--c-border-strong);
    background-color: #101522;
    background-image:
      linear-gradient(45deg, rgb(255 255 255 / 0.06) 25%, transparent 25%),
      linear-gradient(-45deg, rgb(255 255 255 / 0.06) 25%, transparent 25%),
      linear-gradient(45deg, transparent 75%, rgb(255 255 255 / 0.06) 75%),
      linear-gradient(-45deg, transparent 75%, rgb(255 255 255 / 0.06) 75%);
    background-size: 16px 16px;
    background-position:
      0 0,
      0 8px,
      8px -8px,
      -8px 0;
    touch-action: none;
    user-select: none;
    -webkit-user-select: none;
    cursor: grab;
  }
  .crop-stage.dragging {
    cursor: grabbing;
  }
  .crop-stage:focus-visible {
    outline: 2px solid var(--c-focus);
    outline-offset: 2px;
  }
  .crop-image {
    position: absolute;
    top: 0;
    left: 0;
    max-width: none;
    max-height: none;
    pointer-events: none;
    user-select: none;
    -webkit-user-select: none;
    will-change: transform;
  }
  .crop-overlay {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    pointer-events: none;
  }
  .crop-zoom-row {
    width: min(320px, 100%);
    display: flex;
    align-items: center;
    gap: var(--sp-2);
  }
  .crop-zoom-slider {
    flex: 1;
    min-width: 0;
    accent-color: var(--c-primary);
    cursor: pointer;
  }
  .crop-zoom-readout {
    min-width: 3.2em;
    text-align: end;
    color: var(--c-text-2);
    font-size: var(--fs-sm);
    font-variant-numeric: tabular-nums;
  }
  .crop-error {
    margin: 0;
    width: 100%;
    color: var(--c-danger);
    font-size: var(--fs-sm);
  }
  .crop-footer {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: flex-end;
    gap: var(--sp-2);
    padding: var(--sp-3) var(--sp-5);
    border-top: 1px solid var(--c-border);
  }
  .crop-footer .push-start {
    margin-inline-end: auto;
  }
  @media (max-width: 520px) {
    .crop-header,
    .crop-body,
    .crop-footer {
      padding-inline: var(--sp-4);
    }
  }
</style>
