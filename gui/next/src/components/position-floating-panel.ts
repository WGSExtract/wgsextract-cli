/** Keep help panels inside the viewport, above the development build bar. */
export function positionFloatingPanel(trigger: HTMLElement, panel: HTMLElement) {
  const rect = trigger.getBoundingClientRect();
  const margin = 8;
  const barHeight = __WGSE_DEV_BUILD__
    ? Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--dev-build-bar-height")) || 0
    : 0;
  const bottom = window.innerHeight - barHeight - margin;
  panel.style.maxBlockSize = `${Math.max(48, bottom - margin)}px`;
  const left = Math.max(margin, Math.min(rect.left, document.documentElement.clientWidth - panel.offsetWidth - margin));
  const top = rect.bottom + panel.offsetHeight <= bottom ? rect.bottom : rect.top - panel.offsetHeight;
  panel.style.left = `${left}px`;
  panel.style.top = `${Math.max(margin, Math.min(top, bottom - panel.offsetHeight))}px`;
}
