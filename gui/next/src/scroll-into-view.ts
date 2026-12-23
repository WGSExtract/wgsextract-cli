export interface ScrollIntoScrollParentOptions {
  block?: "start" | "center" | "nearest";
  behavior?: ScrollBehavior;
}

type StyleLike = Partial<
  Pick<
    CSSStyleDeclaration,
    "overflowY" | "scrollMarginTop" | "scrollMarginBlockStart" | "scrollMarginBottom" | "scrollMarginBlockEnd"
  >
>;

function getComputedStyleSafe(element: HTMLElement): StyleLike | null {
  const view =
    element.ownerDocument?.defaultView ?? (typeof globalThis.getComputedStyle === "function" ? globalThis : null);
  if (view && typeof view.getComputedStyle === "function") {
    return view.getComputedStyle(element);
  }
  return element.style ?? null;
}

function parsePx(value: string | undefined): number {
  if (!value) return 0;
  const parsed = Number.parseFloat(value);
  return Number.isFinite(parsed) ? parsed : 0;
}

function scrollMarginStart(style: StyleLike | null): number {
  if (!style) return 0;
  const top = parsePx(style.scrollMarginTop);
  if (top !== 0) return top;
  return parsePx(style.scrollMarginBlockStart);
}

function scrollMarginEnd(style: StyleLike | null): number {
  if (!style) return 0;
  const bottom = parsePx(style.scrollMarginBottom);
  if (bottom !== 0) return bottom;
  return parsePx(style.scrollMarginBlockEnd);
}

function isDocumentRoot(element: HTMLElement, doc: Document | null | undefined): boolean {
  if (doc && (element === doc.body || element === doc.documentElement)) return true;
  const tag = element.tagName ? element.tagName.toUpperCase() : "";
  return tag === "BODY" || tag === "HTML";
}

function isVerticalScrollContainer(element: HTMLElement): boolean {
  if (element.scrollHeight <= element.clientHeight) return false;
  const style = getComputedStyleSafe(element);
  const overflowY = style?.overflowY;
  if (overflowY === "auto" || overflowY === "scroll" || overflowY === "overlay") return true;
  if (!overflowY) {
    const tag = element.tagName ? element.tagName.toUpperCase() : "";
    return tag === "MAIN" || tag === "DIALOG";
  }
  return false;
}

function findScrollParent(target: HTMLElement): HTMLElement | null {
  const doc = target.ownerDocument ?? (typeof document !== "undefined" ? document : null);
  let ancestor: HTMLElement | null = target.parentElement;
  while (ancestor && !isDocumentRoot(ancestor, doc)) {
    if (isVerticalScrollContainer(ancestor)) return ancestor;
    if (ancestor.tagName && ancestor.tagName.toUpperCase() === "DIALOG") return null;
    ancestor = ancestor.parentElement;
  }
  return null;
}

/**
 * Scrolls the nearest scrollable ancestor container (never `document.body`,
 * `document.documentElement`, or `window`) to reveal `target`.
 */
export function scrollIntoScrollParent(
  target: HTMLElement | null | undefined,
  options?: ScrollIntoScrollParentOptions
): void {
  if (!target) return;
  const container = findScrollParent(target);
  if (!container) return;

  const block = options?.block ?? "start";
  const behavior = options?.behavior ?? "auto";
  const containerRect = container.getBoundingClientRect();
  const targetRect = target.getBoundingClientRect();
  const clientHeight = container.clientHeight > 0 ? container.clientHeight : containerRect.height;
  const clientTop = container.clientTop || 0;
  const currentScrollTop = container.scrollTop;
  const maxScroll = Math.max(0, container.scrollHeight - clientHeight);

  const targetStyle = getComputedStyleSafe(target);
  const marginTop = scrollMarginStart(targetStyle);
  const marginBottom = scrollMarginEnd(targetStyle);

  const targetTopInScroll = currentScrollTop + (targetRect.top - (containerRect.top + clientTop));
  const targetBottomInScroll = targetTopInScroll + targetRect.height;
  const effectiveTop = targetTopInScroll - marginTop;
  const effectiveBottom = targetBottomInScroll + marginBottom;

  const effectiveHeight = effectiveBottom - effectiveTop;

  let desiredTop: number;
  if (block === "center") {
    desiredTop = effectiveTop - (clientHeight - effectiveHeight) / 2;
  } else if (block === "nearest") {
    const visibleTop = currentScrollTop;
    const visibleBottom = currentScrollTop + clientHeight;
    if (
      (effectiveTop >= visibleTop && effectiveBottom <= visibleBottom) ||
      (effectiveTop <= visibleTop && effectiveBottom >= visibleBottom)
    ) {
      return;
    }
    if (effectiveTop < visibleTop) {
      desiredTop = effectiveHeight <= clientHeight ? effectiveTop : effectiveBottom - clientHeight;
    } else {
      desiredTop = effectiveHeight <= clientHeight ? effectiveBottom - clientHeight : effectiveTop;
    }
  } else {
    desiredTop = effectiveTop;
  }

  // Scroll offsets may be rounded to whole CSS pixels. Round toward the target
  // so a fractional layout edge cannot leave the revealed content clipped.
  if (block === "nearest") {
    desiredTop = desiredTop > currentScrollTop ? Math.ceil(desiredTop) : Math.floor(desiredTop);
  }
  const nextTop = Math.max(0, Math.min(maxScroll, desiredTop));
  if (typeof container.scrollTo === "function") {
    container.scrollTo({ top: nextTop, behavior });
  } else {
    container.scrollTop = nextTop;
  }
}
