import assert from "node:assert/strict";
import test from "node:test";
import { scrollIntoScrollParent } from "../src/scroll-into-view.ts";

interface FakeStyle {
  overflowY?: string;
  scrollMarginTop?: string;
  scrollMarginBlockStart?: string;
  scrollMarginBottom?: string;
  scrollMarginBlockEnd?: string;
}

interface FakeElementConfig {
  tagName?: string;
  top?: number;
  height?: number;
  scrollTop?: number;
  scrollHeight?: number;
  clientHeight?: number;
  clientTop?: number;
  style?: FakeStyle;
  parentElement?: FakeElement | null;
  withScrollTo?: boolean;
}

interface FakeElement {
  tagName: string;
  parentElement: FakeElement | null;
  ownerDocument: FakeDocument;
  scrollTop: number;
  scrollHeight: number;
  clientHeight: number;
  clientTop: number;
  style: FakeStyle;
  scrollCalls: Array<{ top: number; behavior?: ScrollBehavior }>;
  getBoundingClientRect: () => { top: number; height: number; bottom: number };
  scrollTo?: (options: { top?: number; behavior?: ScrollBehavior }) => void;
}

interface FakeDocument {
  documentElement: FakeElement;
  body: FakeElement;
  defaultView: {
    getComputedStyle: (el: FakeElement) => FakeStyle;
  };
}

function createFakeDom() {
  const styles = new Map<FakeElement, FakeStyle>();
  const doc = {} as FakeDocument;
  doc.defaultView = {
    getComputedStyle: (el: FakeElement) => styles.get(el) ?? el.style,
  };

  function makeElement(config: FakeElementConfig = {}): FakeElement {
    const top = config.top ?? 0;
    const height = config.height ?? 100;
    const style = config.style ?? {};
    const scrollCalls: Array<{ top: number; behavior?: ScrollBehavior }> = [];
    const el: FakeElement = {
      tagName: (config.tagName ?? "DIV").toUpperCase(),
      parentElement: config.parentElement ?? null,
      ownerDocument: doc,
      scrollTop: config.scrollTop ?? 0,
      scrollHeight: config.scrollHeight ?? height,
      clientHeight: config.clientHeight ?? height,
      clientTop: config.clientTop ?? 0,
      style,
      scrollCalls,
      getBoundingClientRect: () => ({ top, height, bottom: top + height }),
    };
    if (config.withScrollTo !== false) {
      el.scrollTo = (options) => {
        const nextTop = options.top ?? 0;
        scrollCalls.push({ top: nextTop, behavior: options.behavior });
        el.scrollTop = nextTop;
      };
    }
    styles.set(el, style);
    return el;
  }

  const html = makeElement({
    tagName: "HTML",
    top: 0,
    height: 800,
    scrollHeight: 2000,
    clientHeight: 800,
    style: { overflowY: "auto" },
  });
  const body = makeElement({
    tagName: "BODY",
    top: 0,
    height: 800,
    scrollHeight: 2000,
    clientHeight: 800,
    style: { overflowY: "auto" },
    parentElement: html,
  });
  doc.documentElement = html;
  doc.body = body;

  return { doc, html, body, makeElement };
}

test("scrollIntoScrollParent handles null and undefined targets safely", () => {
  assert.doesNotThrow(() => scrollIntoScrollParent(null));
  assert.doesNotThrow(() => scrollIntoScrollParent(undefined));
});

test("scrollIntoScrollParent aligns target with block: 'start' and honors scroll-margin-top", () => {
  const { body, html, makeElement } = createFakeDom();
  const main = makeElement({
    tagName: "MAIN",
    top: 48,
    height: 752,
    scrollTop: 120,
    scrollHeight: 2400,
    clientHeight: 752,
    clientTop: 2,
    style: { overflowY: "auto" },
    parentElement: body,
  });
  const section = makeElement({
    tagName: "DETAILS",
    top: 650,
    height: 200,
    style: { scrollMarginTop: "24px" },
    parentElement: main,
  });

  scrollIntoScrollParent(section as unknown as HTMLElement, { block: "start" });

  // targetTopInScroll = 120 + (650 - (48 + 2)) = 720; minus 24px scroll-margin-top = 696
  assert.deepEqual(main.scrollCalls, [{ top: 696, behavior: "auto" }]);
  assert.equal(main.scrollTop, 696);
  assert.equal(body.scrollCalls.length, 0);
  assert.equal(html.scrollCalls.length, 0);
});

test("scrollIntoScrollParent honors scroll-margin-block-start when scrollMarginTop is unset", () => {
  const { body, makeElement } = createFakeDom();
  const main = makeElement({
    tagName: "MAIN",
    top: 0,
    height: 500,
    scrollTop: 0,
    scrollHeight: 1500,
    clientHeight: 500,
    style: { overflowY: "auto" },
    parentElement: body,
  });
  const heading = makeElement({
    tagName: "H2",
    top: 400,
    height: 32,
    style: { scrollMarginBlockStart: "16px" },
    parentElement: main,
  });

  scrollIntoScrollParent(heading as unknown as HTMLElement);

  assert.deepEqual(main.scrollCalls, [{ top: 384, behavior: "auto" }]);
});

test("scrollIntoScrollParent aligns target with block: 'center'", () => {
  const { body, makeElement } = createFakeDom();
  const main = makeElement({
    tagName: "MAIN",
    top: 50,
    height: 600,
    scrollTop: 0,
    scrollHeight: 2000,
    clientHeight: 600,
    style: { overflowY: "auto" },
    parentElement: body,
  });
  const row = makeElement({
    tagName: "TR",
    top: 950,
    height: 40,
    parentElement: main,
  });

  scrollIntoScrollParent(row as unknown as HTMLElement, { block: "center" });

  // targetTopInScroll = 900, height = 40, clientHeight = 600 => 900 - (600 - 40) / 2 = 620
  assert.deepEqual(main.scrollCalls, [{ top: 620, behavior: "auto" }]);
});

test("scrollIntoScrollParent handles block: 'nearest' for visible, above, below, and tall targets", () => {
  const { body, makeElement } = createFakeDom();
  const main = makeElement({
    tagName: "MAIN",
    top: 0,
    height: 400,
    scrollTop: 200,
    scrollHeight: 1600,
    clientHeight: 400,
    style: { overflowY: "auto" },
    parentElement: body,
  });

  // Already fully visible inside [200, 600]: top=100 relative to viewport => 300..380 in scroll coords
  const visible = makeElement({ top: 100, height: 80, parentElement: main });
  scrollIntoScrollParent(visible as unknown as HTMLElement, { block: "nearest", behavior: "smooth" });
  assert.equal(main.scrollCalls.length, 0);

  // Below visible area: top=450 relative to viewport => 650..750 in scroll coords => nextTop = 750 - 400 = 350
  const below = makeElement({ top: 450, height: 100, parentElement: main });
  scrollIntoScrollParent(below as unknown as HTMLElement, { block: "nearest", behavior: "smooth" });
  assert.deepEqual(main.scrollCalls, [{ top: 350, behavior: "smooth" }]);

  // Above visible area: now scrollTop=350; top=-100 relative to viewport => 250..310 => nextTop = 250
  const above = makeElement({ top: -100, height: 60, parentElement: main });
  scrollIntoScrollParent(above as unknown as HTMLElement, { block: "nearest" });
  assert.deepEqual(main.scrollCalls[1], { top: 250, behavior: "auto" });

  // Taller than container and below visible area: scrollTop=250; top=500, height=600 => align top (750)
  const tallBelow = makeElement({ top: 500, height: 600, parentElement: main });
  scrollIntoScrollParent(tallBelow as unknown as HTMLElement, { block: "nearest" });
  assert.deepEqual(main.scrollCalls[2], { top: 750, behavior: "auto" });
});

test("scrollIntoScrollParent matches CSSOM block: 'nearest' semantics for tall targets", () => {
  const { body, makeElement } = createFakeDom();
  const main = makeElement({
    tagName: "MAIN",
    top: 0,
    height: 400,
    scrollTop: 500,
    scrollHeight: 2000,
    clientHeight: 400,
    style: { overflowY: "auto" },
    parentElement: body,
  });

  // Tall target overlapping the top edge: visible 500..900 (clientHeight=400), target 200..800 (height=600).
  // Viewport-relative top = 200 - 500 = -300. Must align bottom => 800 - 400 = 400.
  const tallAboveOverlap = makeElement({ top: -300, height: 600, parentElement: main });
  scrollIntoScrollParent(tallAboveOverlap as unknown as HTMLElement, { block: "nearest" });
  assert.deepEqual(main.scrollCalls, [{ top: 400, behavior: "auto" }]);
  assert.equal(main.scrollTop, 400);

  // Tall target completely above viewport: visible 1000..1400, target 200..800 (height=600) => align bottom (400).
  main.scrollTop = 1000;
  const tallFullyAbove = makeElement({ top: -800, height: 600, parentElement: main });
  scrollIntoScrollParent(tallFullyAbove as unknown as HTMLElement, { block: "nearest" });
  assert.deepEqual(main.scrollCalls[1], { top: 400, behavior: "auto" });

  // Tall target already filling the viewport: visible 400..800, target 200..1000 => do not scroll.
  const tallFilling = makeElement({ top: -200, height: 800, parentElement: main });
  scrollIntoScrollParent(tallFilling as unknown as HTMLElement, { block: "nearest" });
  assert.equal(main.scrollCalls.length, 2);

  // Tall target starting below viewport: visible 400..800, target 950..1550 (height=600) => align top (950).
  const tallFullyBelow = makeElement({ top: 550, height: 600, parentElement: main });
  scrollIntoScrollParent(tallFullyBelow as unknown as HTMLElement, { block: "nearest" });
  assert.deepEqual(main.scrollCalls[2], { top: 950, behavior: "auto" });
  assert.equal(main.scrollTop, 950);

  // Tall target overlapping the bottom edge: visible 950..1350, target 1100..1700 (height=600) => align top (1100).
  const tallBelowOverlap = makeElement({ top: 150, height: 600, parentElement: main });
  scrollIntoScrollParent(tallBelowOverlap as unknown as HTMLElement, { block: "nearest" });
  assert.deepEqual(main.scrollCalls[3], { top: 1100, behavior: "auto" });
  assert.equal(main.scrollTop, 1100);
});

test("scrollIntoScrollParent clamps to [0, scrollHeight - clientHeight] for targets near bottom or top", () => {
  const { body, html, makeElement } = createFakeDom();
  const main = makeElement({
    tagName: "MAIN",
    top: 48,
    height: 752,
    scrollTop: 0,
    scrollHeight: 1600,
    clientHeight: 752,
    style: { overflowY: "auto" },
    parentElement: body,
  });

  // Target near the bottom of Settings (#report-issue case): desired top 1400 > maxScroll 848
  const bottomTarget = makeElement({
    tagName: "DETAILS",
    top: 1448,
    height: 150,
    parentElement: main,
  });
  scrollIntoScrollParent(bottomTarget as unknown as HTMLElement, { block: "start" });
  assert.deepEqual(main.scrollCalls, [{ top: 848, behavior: "auto" }]);
  assert.equal(body.scrollTop, 0);
  assert.equal(html.scrollTop, 0);
  assert.equal(body.scrollCalls.length, 0);
  assert.equal(html.scrollCalls.length, 0);

  // Target near top with large scroll-margin-top clamps to 0
  main.scrollTop = 50;
  const topTarget = makeElement({
    top: 38,
    height: 40,
    style: { scrollMarginTop: "80px" },
    parentElement: main,
  });
  scrollIntoScrollParent(topTarget as unknown as HTMLElement, { block: "start" });
  assert.deepEqual(main.scrollCalls[1], { top: 0, behavior: "auto" });
});

test("scrollIntoScrollParent skips non-overflowing inner wrappers and never scrolls body or html", () => {
  const { body, html, makeElement } = createFakeDom();
  const main = makeElement({
    tagName: "MAIN",
    top: 48,
    height: 600,
    scrollTop: 0,
    scrollHeight: 1800,
    clientHeight: 600,
    style: { overflowY: "auto" },
    parentElement: body,
  });
  // Simulates .table-wrap { overflow-x: auto } where computed overflowY is "auto" but scrollHeight === clientHeight
  const tableWrap = makeElement({
    tagName: "DIV",
    top: 500,
    height: 300,
    scrollHeight: 300,
    clientHeight: 300,
    style: { overflowY: "auto" },
    parentElement: main,
  });
  const row = makeElement({
    tagName: "TR",
    top: 648,
    height: 40,
    parentElement: tableWrap,
  });

  scrollIntoScrollParent(row as unknown as HTMLElement, { block: "start" });
  assert.equal(tableWrap.scrollCalls.length, 0);
  assert.deepEqual(main.scrollCalls, [{ top: 600, behavior: "auto" }]);

  // When NO inner container is scrollable, body and documentElement must NEVER be scrolled
  const staticContainer = makeElement({
    tagName: "DIV",
    top: 0,
    height: 500,
    scrollHeight: 500,
    clientHeight: 500,
    style: { overflowY: "visible" },
    parentElement: body,
  });
  const orphan = makeElement({
    tagName: "SECTION",
    top: 1200,
    height: 100,
    parentElement: staticContainer,
  });

  scrollIntoScrollParent(orphan as unknown as HTMLElement, { block: "start" });
  assert.equal(body.scrollCalls.length, 0);
  assert.equal(html.scrollCalls.length, 0);
  assert.equal(body.scrollTop, 0);
  assert.equal(html.scrollTop, 0);
});

test("scrollIntoScrollParent falls back to container.scrollTop when scrollTo is unavailable", () => {
  const { body, makeElement } = createFakeDom();
  const main = makeElement({
    tagName: "MAIN",
    top: 0,
    height: 500,
    scrollTop: 0,
    scrollHeight: 1500,
    clientHeight: 500,
    style: { overflowY: "auto" },
    parentElement: body,
    withScrollTo: false,
  });
  const target = makeElement({
    top: 420,
    height: 80,
    parentElement: main,
  });

  scrollIntoScrollParent(target as unknown as HTMLElement, { block: "start" });
  assert.equal(main.scrollTop, 420);
});

test("scrollIntoScrollParent scrolls inside dialog and does not leak to main behind a non-scrollable dialog", () => {
  const { body, makeElement } = createFakeDom();
  const main = makeElement({
    tagName: "MAIN",
    top: 0,
    height: 500,
    scrollTop: 0,
    scrollHeight: 1500,
    clientHeight: 500,
    style: { overflowY: "auto" },
    parentElement: body,
  });
  const nonScrollableDialog = makeElement({
    tagName: "DIALOG",
    top: 100,
    height: 300,
    scrollHeight: 300,
    clientHeight: 300,
    style: { overflowY: "hidden" },
    parentElement: main,
  });
  const dialogItem = makeElement({
    top: 250,
    height: 40,
    parentElement: nonScrollableDialog,
  });

  scrollIntoScrollParent(dialogItem as unknown as HTMLElement, { block: "start" });
  assert.equal(main.scrollCalls.length, 0);

  const scrollableDialogBody = makeElement({
    tagName: "DIV",
    top: 100,
    height: 300,
    scrollHeight: 900,
    clientHeight: 300,
    style: { overflowY: "auto" },
    parentElement: nonScrollableDialog,
  });
  const dialogScrollItem = makeElement({
    top: 500,
    height: 40,
    parentElement: scrollableDialogBody,
  });

  scrollIntoScrollParent(dialogScrollItem as unknown as HTMLElement, { block: "start" });
  assert.deepEqual(scrollableDialogBody.scrollCalls, [{ top: 400, behavior: "auto" }]);
  assert.equal(main.scrollCalls.length, 0);
});

test("scrollIntoScrollParent rounds fractional nearest offsets toward full visibility", () => {
  const { body, makeElement } = createFakeDom();
  const main = makeElement({
    top: 453.5625,
    height: 320,
    clientHeight: 318,
    clientTop: 1,
    scrollTop: 258,
    scrollHeight: 739,
    style: { overflowY: "auto" },
    parentElement: body,
  });
  const below = makeElement({ top: 693, height: 180, parentElement: main });
  scrollIntoScrollParent(below as unknown as HTMLElement, { block: "nearest" });
  assert.deepEqual(main.scrollCalls, [{ top: 359, behavior: "auto" }]);
  const above = makeElement({ top: 400, height: 40, parentElement: main });
  scrollIntoScrollParent(above as unknown as HTMLElement, { block: "nearest" });
  assert.deepEqual(main.scrollCalls[1], { top: 304, behavior: "auto" });
});
