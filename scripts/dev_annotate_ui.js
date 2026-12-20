(() => {
  if (window.__WGSE_DEV_ANNOTATE_INIT__) return;
  window.__WGSE_DEV_ANNOTATE_INIT__ = true;
  window.__wgseAnnotateInstalled = true;

  const API_BASE = "/__dev/annotations";
  let picking = false;
  let hoveredEl = null;
  let selectedEl = null;
  let composerOpen = false;
  let queueOpen = false;
  let panelGeneration = 0;
  let resizeBound = false;
  let cachedState = { sink: "auto", target: null, items: [] };

  const STYLE_ID = "wgse-dev-annotate-styles";
  function ensureStyles() {
    if (document.getElementById(STYLE_ID)) return;
    const style = document.createElement("style");
    style.id = STYLE_ID;
    style.textContent = `
      .wgse-ann-layer {
        position: fixed;
        inset: 0;
        width: 100%;
        height: 100%;
        margin: 0;
        padding: 0;
        border: 0;
        background: transparent;
        overflow: visible;
        pointer-events: none;
        z-index: 2147483647;
      }
      .wgse-ann-layer::backdrop { pointer-events: none; }
      .wgse-ann-layer .wgse-ann-panel,
      .wgse-ann-layer .wgse-ann-pick-banner,
      .wgse-ann-layer .wgse-ann-bar-controls { pointer-events: auto; }
      .wgse-ann-layer > .wgse-ann-bar-controls {
        position: fixed;
        bottom: 0;
        left: 0;
        margin: 0;
        padding: 3px 8px;
        background: #facc15;
      }
      .wgse-ann-bar-controls {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        flex-shrink: 0;
        margin-inline: 8px;
      }
      .wgse-ann-bar-btn {
        display: inline-flex;
        align-items: center;
        gap: 4px;
        height: 17px;
        padding: 0 7px;
        border: 1px solid rgba(28, 25, 23, 0.45);
        border-radius: 3px;
        background: rgba(28, 25, 23, 0.12);
        color: #1c1917;
        font: 600 11px/1 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
        cursor: pointer;
        white-space: nowrap;
      }
      .wgse-ann-bar-btn:hover {
        background: rgba(28, 25, 23, 0.24);
      }
      .wgse-ann-bar-btn[data-active="true"] {
        background: #1c1917;
        color: #facc15;
        border-color: #1c1917;
      }
      .wgse-ann-badge {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-width: 14px;
        height: 13px;
        padding: 0 3px;
        border-radius: 999px;
        background: #1c1917;
        color: #facc15;
        font-size: 10px;
        font-weight: 700;
      }
      .wgse-ann-highlight {
        position: fixed;
        z-index: 2147483640;
        pointer-events: none;
        border: 2px solid #facc15;
        background: rgba(250, 204, 21, 0.16);
        box-shadow: 0 0 0 1px rgba(28, 25, 23, 0.85);
        border-radius: 3px;
        display: none;
      }
      .wgse-ann-hover-tag {
        position: fixed;
        z-index: 2147483641;
        pointer-events: none;
        padding: 3px 7px;
        border-radius: 4px;
        background: #1c1917;
        color: #facc15;
        font: 600 11px/1.3 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
        max-width: min(460px, calc(100vw - 16px));
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        box-shadow: 0 4px 14px rgba(0, 0, 0, 0.4);
        display: none;
      }
      .wgse-ann-pick-banner {
        position: fixed;
        top: 10px;
        left: 50%;
        transform: translateX(-50%);
        z-index: 2147483642;
        display: none;
        align-items: center;
        gap: 10px;
        padding: 7px 12px;
        border-radius: 8px;
        background: #1c1917;
        color: #fef9c3;
        border: 1px solid #facc15;
        font: 500 12px/1.3 system-ui, -apple-system, sans-serif;
        box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
      }
      .wgse-ann-pick-banner button {
        padding: 3px 8px;
        border-radius: 4px;
        border: 1px solid rgba(250, 204, 21, 0.6);
        background: transparent;
        color: #facc15;
        font: 600 11px/1.2 system-ui, -apple-system, sans-serif;
        cursor: pointer;
      }
      .wgse-ann-panel {
        position: fixed;
        z-index: 2147483644;
        width: min(440px, calc(100vw - 24px));
        max-height: calc(100vh - 54px);
        overflow-y: auto;
        border-radius: 10px;
        border: 1px solid #44403c;
        background: #1c1917;
        color: #fafaf9;
        box-shadow: 0 16px 40px rgba(0, 0, 0, 0.55);
        font: 13px/1.45 system-ui, -apple-system, sans-serif;
        padding: 14px;
        display: none;
      }
      .wgse-ann-panel h3 {
        margin: 0 0 8px;
        font-size: 14px;
        font-weight: 700;
        color: #facc15;
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
      }
      .wgse-ann-meta {
        padding: 7px 9px;
        border-radius: 6px;
        background: #292524;
        border: 1px solid #44403c;
        margin-bottom: 10px;
        font: 11px/1.4 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
        color: #e7e5e4;
        word-break: break-word;
      }
      .wgse-ann-meta .wgse-ann-muted {
        color: #a8a29e;
      }
      .wgse-ann-target {
        font-size: 11px;
        color: #d6d3d1;
        margin-bottom: 8px;
        display: flex;
        align-items: center;
        gap: 6px;
      }
      .wgse-ann-dot {
        width: 8px;
        height: 8px;
        border-radius: 999px;
        background: #22c55e;
        flex-shrink: 0;
      }
      .wgse-ann-dot[data-online="false"] {
        background: #f59e0b;
      }
      .wgse-ann-panel textarea {
        width: 100%;
        min-height: 88px;
        box-sizing: border-box;
        resize: vertical;
        padding: 8px 10px;
        border-radius: 6px;
        border: 1px solid #57534e;
        background: #0c0a09;
        color: #fafaf9;
        font: 13px/1.45 system-ui, -apple-system, sans-serif;
        margin-bottom: 10px;
      }
      .wgse-ann-panel textarea:focus {
        outline: 2px solid #facc15;
        outline-offset: 1px;
      }
      .wgse-ann-actions {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
      }
      .wgse-ann-actions-right {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
      }
      .wgse-ann-btn {
        padding: 6px 11px;
        border-radius: 6px;
        border: 1px solid #57534e;
        background: #292524;
        color: #fafaf9;
        font: 600 12px/1.2 system-ui, -apple-system, sans-serif;
        cursor: pointer;
      }
      .wgse-ann-btn:hover {
        background: #44403c;
      }
      .wgse-ann-btn[data-primary="true"] {
        background: #facc15;
        border-color: #facc15;
        color: #1c1917;
      }
      .wgse-ann-btn[data-primary="true"]:hover {
        background: #fde047;
      }
      .wgse-ann-btn:disabled {
        opacity: 0.55;
        cursor: wait;
      }
      .wgse-ann-toast {
        position: fixed;
        right: 14px;
        bottom: 34px;
        z-index: 2147483645;
        padding: 8px 12px;
        border-radius: 7px;
        background: #1c1917;
        color: #fef9c3;
        border: 1px solid #facc15;
        font: 500 12px/1.35 system-ui, -apple-system, sans-serif;
        box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
        display: none;
      }
      .wgse-ann-queue-item {
        padding: 8px 9px;
        border-radius: 6px;
        background: #292524;
        border: 1px solid #44403c;
        margin-bottom: 8px;
      }
      .wgse-ann-queue-head {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 6px;
        margin-bottom: 4px;
        font-size: 11px;
        color: #a8a29e;
      }
      .wgse-ann-status {
        padding: 1px 6px;
        border-radius: 999px;
        font-weight: 700;
        font-size: 10px;
        text-transform: uppercase;
      }
      .wgse-ann-status[data-status="sent"] { background: #14532d; color: #bbf7d0; }
      .wgse-ann-status[data-status="queued"] { background: #78350f; color: #fde68a; }
      .wgse-ann-status[data-status="done"] { background: #292524; color: #a8a29e; border: 1px solid #57534e; }
      .wgse-ann-queue-note {
        color: #fafaf9;
        margin: 0 0 5px;
        white-space: pre-wrap;
        word-break: break-word;
      }
      .wgse-ann-queue-sel {
        font: 11px/1.3 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
        color: #d6d3d1;
        margin-bottom: 6px;
        word-break: break-word;
      }
      .wgse-ann-queue-btns {
        display: flex;
        gap: 6px;
      }
      .wgse-ann-queue-btns button {
        padding: 3px 7px;
        font-size: 11px;
      }
    `;
    document.head.appendChild(style);
  }

  let layerEl;
  let highlightEl, hoverTagEl, pickBannerEl, composerEl, queueEl, toastEl, toastTimer;

  const modalStack = [];
  function trackModalOrder(records = []) {
    const isOpenModal = (dialog) => dialog.isConnected && dialog.matches(":modal");
    const promoteModal = (dialog) => {
      if (!isOpenModal(dialog)) return;
      const index = modalStack.indexOf(dialog);
      if (index >= 0) modalStack.splice(index, 1);
      modalStack.push(dialog);
    };
    for (let i = modalStack.length - 1; i >= 0; i -= 1) {
      if (!isOpenModal(modalStack[i])) modalStack.splice(i, 1);
    }
    if (!records.length) {
      for (const dialog of document.querySelectorAll("dialog[open]")) promoteModal(dialog);
      return;
    }
    for (const record of records) {
      if (record.type === "attributes" && record.target instanceof HTMLDialogElement) {
        promoteModal(record.target);
      } else if (record.type === "childList") {
        for (const node of record.addedNodes) {
          if (node instanceof HTMLDialogElement) promoteModal(node);
          else if (node instanceof Element) {
            for (const dialog of node.querySelectorAll("dialog[open]")) promoteModal(dialog);
          }
        }
      }
    }
  }

  // A popover escapes stacking contexts, but must be inside the top modal to escape inertness.
  function syncOverlayLayer(promote = false) {
    if (!layerEl) return;
    const modal = modalStack.at(-1);
    const parent = modal || document.body;
    if (layerEl.parentElement !== parent) {
      parent.appendChild(layerEl);
    }
    if (typeof layerEl.showPopover === "function") {
      if (promote && layerEl.matches(":popover-open")) layerEl.hidePopover();
      if (!layerEl.matches(":popover-open")) layerEl.showPopover();
    }
    const controls = document.querySelector(".wgse-ann-bar-controls");
    const bar = document.querySelector('[data-testid="dev-build-bar"]');
    // The app may already promote its bar into the modal; otherwise promote just our controls.
    const controlsParent = modal && !modal.contains(bar) ? layerEl : bar;
    if (controls && controlsParent && controls.parentElement !== controlsParent) {
      const right = controlsParent.querySelector(".dev-build-bar-right");
      controlsParent.insertBefore(controls, right);
    }
  }
  function ensureOverlay() {
    if (highlightEl) return;
    ensureStyles();

    highlightEl = document.createElement("div");
    highlightEl.className = "wgse-ann-highlight";
    highlightEl.setAttribute("data-wgse-annotate-ui", "1");

    hoverTagEl = document.createElement("div");
    hoverTagEl.className = "wgse-ann-hover-tag";
    hoverTagEl.setAttribute("data-wgse-annotate-ui", "1");

    pickBannerEl = document.createElement("div");
    pickBannerEl.className = "wgse-ann-pick-banner";
    pickBannerEl.setAttribute("data-wgse-annotate-ui", "1");
    const bannerText = document.createElement("span");
    bannerText.textContent = "Click any element to annotate (Esc to cancel)";
    const cancelPickBtn = document.createElement("button");
    cancelPickBtn.type = "button";
    cancelPickBtn.textContent = "Cancel";
    cancelPickBtn.onclick = () => stopPicking();
    pickBannerEl.append(bannerText, cancelPickBtn);

    composerEl = document.createElement("div");
    composerEl.className = "wgse-ann-panel";
    composerEl.setAttribute("data-wgse-annotate-ui", "1");
    composerEl.setAttribute("role", "dialog");
    composerEl.setAttribute("aria-label", "Annotate element");

    queueEl = document.createElement("div");
    queueEl.className = "wgse-ann-panel";
    queueEl.setAttribute("data-wgse-annotate-ui", "1");
    queueEl.setAttribute("role", "dialog");
    queueEl.setAttribute("aria-label", "Annotation queue");

    toastEl = document.createElement("div");
    toastEl.className = "wgse-ann-toast";
    toastEl.setAttribute("data-wgse-annotate-ui", "1");
    toastEl.setAttribute("role", "status");

    layerEl = document.createElement("div");
    layerEl.className = "wgse-ann-layer";
    layerEl.setAttribute("popover", "manual");
    layerEl.setAttribute("data-wgse-annotate-ui", "1");
    layerEl.append(highlightEl, hoverTagEl, pickBannerEl, composerEl, queueEl, toastEl);
    syncOverlayLayer();
  }

  function showToast(msg) {
    ensureOverlay();
    toastEl.textContent = msg;
    toastEl.style.display = "block";
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toastEl.style.display = "none";
    }, 4500);
  }

  function isOwnUi(node) {
    if (!(node instanceof Element)) return false;
    return Boolean(node.closest('[data-wgse-annotate-ui="1"], [data-testid="dev-build-bar"]'));
  }

  function formatTargetSummary(state) {
    const target = state && state.target;
    const sink = (state && state.sink) || "auto";
    if (target) {
      const suffix = target.detail ? `${target.kind} · ${target.detail}` : target.kind;
      return `Active target: ${target.name} (${suffix})`;
    }
    if (sink === "queue") {
      return "Active target: queue only (saves to queue.jsonl)";
    }
    return `Active target: none (${sink}) — will queue for later`;
  }

  function buildSelector(el) {
    if (!el || !(el instanceof Element)) return "";
    if (el.id) return `${el.tagName.toLowerCase()}#${CSS.escape(el.id)}`;
    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && cur !== document.body && cur !== document.documentElement && depth < 5) {
      let seg = cur.tagName.toLowerCase();
      if (cur.id) {
        parts.unshift(`${seg}#${CSS.escape(cur.id)}`);
        break;
      }
      const testid = cur.getAttribute("data-testid");
      if (testid) {
        parts.unshift(`${seg}[data-testid="${testid}"]`);
        break;
      }
      const cls = [...cur.classList]
        .filter((c) => c && !c.startsWith("svelte-"))
        .slice(0, 2);
      if (cls.length) seg += "." + cls.map((c) => CSS.escape(c)).join(".");
      const parent = cur.parentElement;
      if (parent) {
        const same = [...parent.children].filter((c) => c.tagName === cur.tagName);
        if (same.length > 1) {
          seg += `:nth-of-type(${same.indexOf(cur) + 1})`;
        }
      }
      parts.unshift(seg);
      cur = parent;
      depth += 1;
    }
    return parts.join(" > ");
  }

  function captureElementInfo(el) {
    const rect = el.getBoundingClientRect();
    const rawText = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
    const textExcerpt = rawText.length > 240 ? rawText.slice(0, 240) + "…" : rawText;
    const rawHtml = (el.outerHTML || "").replace(/\s+/g, " ").trim();
    const htmlExcerpt = rawHtml.length > 500 ? rawHtml.slice(0, 500) + "…" : rawHtml;
    const devBar = document.querySelector('[data-testid="dev-build-bar"]');
    const buildLeft = devBar?.querySelector(".dev-build-bar-left")?.textContent?.trim() || "";
    const styles = window.getComputedStyle(el);
    return {
      url: window.location.href,
      pathname: window.location.pathname + window.location.search + window.location.hash,
      pageTitle: document.title || "",
      selector: buildSelector(el),
      tagName: el.tagName.toLowerCase(),
      id: el.id || "",
      classes: [...el.classList].filter((c) => !c.startsWith("svelte-")).join(" "),
      role: el.getAttribute("role") || "",
      ariaLabel: el.getAttribute("aria-label") || "",
      textExcerpt,
      htmlExcerpt,
      boundingBox: {
        x: Math.round(rect.left),
        y: Math.round(rect.top),
        width: Math.round(rect.width),
        height: Math.round(rect.height),
      },
      computed: {
        display: styles.display,
        fontSize: styles.fontSize,
        maxWidth: styles.maxWidth,
        width: styles.width,
      },
      viewport: {
        width: window.innerWidth,
        height: window.innerHeight,
      },
      colorScheme:
        document.documentElement.dataset.theme ||
        (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"),
      build: buildLeft,
    };
  }

  function positionHighlight(el) {
    if (!el || !highlightEl) return;
    const r = el.getBoundingClientRect();
    highlightEl.style.display = "block";
    highlightEl.style.left = `${Math.max(0, r.left)}px`;
    highlightEl.style.top = `${Math.max(0, r.top)}px`;
    highlightEl.style.width = `${Math.max(2, r.width)}px`;
    highlightEl.style.height = `${Math.max(2, r.height)}px`;

    const sel = buildSelector(el);
    hoverTagEl.textContent = `${sel} (${Math.round(r.width)}×${Math.round(r.height)})`;
    hoverTagEl.style.display = "block";
    const tagY = r.top > 28 ? r.top - 24 : Math.min(window.innerHeight - 48, r.bottom + 6);
    const tagX = Math.max(8, Math.min(r.left, window.innerWidth - 360));
    hoverTagEl.style.left = `${tagX}px`;
    hoverTagEl.style.top = `${Math.max(8, tagY)}px`;
  }

  function hideHighlight() {
    if (highlightEl) highlightEl.style.display = "none";
    if (hoverTagEl) hoverTagEl.style.display = "none";
  }

  function onPickMove(e) {
    if (!picking) return;
    const el = document.elementFromPoint(e.clientX, e.clientY);
    if (!el || isOwnUi(el)) {
      hoveredEl = null;
      hideHighlight();
      return;
    }
    hoveredEl = el;
    positionHighlight(el);
  }

  function onPickClick(e) {
    if (!picking) return;
    const el = document.elementFromPoint(e.clientX, e.clientY);
    if (!el || isOwnUi(el)) return;
    e.preventDefault();
    e.stopPropagation();
    e.stopImmediatePropagation();
    selectedEl = el;
    stopPicking(true);
    void openComposer(el);
  }

  function onOwnUiEvent(e) {
    if (!(e.target instanceof Element) || !e.target.closest('[data-wgse-annotate-ui="1"]')) {
      if (picking && e.type === "pointerdown") {
        e.preventDefault();
        e.stopImmediatePropagation();
      }
      return;
    }
    // App outside-click handlers must not see annotation interactions, even in capture.
    e.stopImmediatePropagation();
    if (e.type === "click") {
      const button = e.target.closest("button");
      if (button && !button.disabled && button.closest('[data-wgse-annotate-ui="1"]')) {
        e.preventDefault();
        button.onclick?.call(button, e);
      }
    }
  }

  function onGlobalKeyDown(e) {
    if (e.key === "Escape" && (picking || composerOpen || queueOpen)) {
      e.stopImmediatePropagation();
      if (picking) {
        e.preventDefault();
        stopPicking();
      } else if (composerOpen) {
        e.preventDefault();
        closeComposer();
      } else if (queueOpen) {
        e.preventDefault();
        closeQueue();
      }
    } else if (e.altKey && !e.ctrlKey && !e.metaKey && e.key.toLowerCase() === "a") {
      e.preventDefault();
      e.stopImmediatePropagation();
      if (picking) stopPicking();
      else startPicking();
    }
  }

  function updateBarButtons() {
    const annBtn = document.querySelector(".wgse-ann-bar-btn[data-kind='pick']");
    if (annBtn) annBtn.setAttribute("data-active", picking ? "true" : "false");
    const qBtn = document.querySelector(".wgse-ann-bar-btn[data-kind='queue']");
    if (qBtn) {
      qBtn.setAttribute("data-active", queueOpen ? "true" : "false");
      const openCount = (cachedState.items || []).filter((i) => i.status !== "done").length;
      const badge = qBtn.querySelector(".wgse-ann-badge");
      if (badge) {
        badge.textContent = String(openCount);
        badge.style.display = openCount > 0 ? "inline-flex" : "none";
      }
    }
  }

  function startPicking() {
    ensureOverlay();
    syncOverlayLayer(true);
    closeComposer();
    closeQueue();
    picking = true;
    hoveredEl = null;
    pickBannerEl.style.display = "flex";
    document.body.style.cursor = "crosshair";
    window.addEventListener("pointermove", onPickMove, true);
    window.addEventListener("click", onPickClick, true);
    updateBarButtons();
  }

  function stopPicking(keepHighlight = false) {
    picking = false;
    if (pickBannerEl) pickBannerEl.style.display = "none";
    document.body.style.cursor = "";
    window.removeEventListener("pointermove", onPickMove, true);
    window.removeEventListener("click", onPickClick, true);
    if (!keepHighlight) hideHighlight();
    updateBarButtons();
  }

  async function refreshState() {
    try {
      const res = await fetch(API_BASE, { cache: "no-store" });
      if (res.ok) {
        cachedState = await res.json();
      } else {
        cachedState = { ...cachedState, target: null };
      }
    } catch {
      // Clear target on transient network errors so offline mode never uses a stale target.
      cachedState = { ...cachedState, target: null };
    }
    updateBarButtons();
    return cachedState;
  }

  function positionPanel(panel, anchorRect) {
    panel.style.display = "block";
    const pw = panel.offsetWidth || 420;
    const ph = panel.offsetHeight || 300;
    const vw = window.innerWidth;
    const vh = window.innerHeight - 30;
    let left = Math.max(12, Math.min(vw - pw - 12, anchorRect ? anchorRect.left : vw - pw - 16));
    let top = anchorRect ? anchorRect.bottom + 10 : vh - ph - 12;
    if (top + ph > vh) {
      top = anchorRect ? Math.max(12, anchorRect.top - ph - 10) : Math.max(12, vh - ph - 12);
    }
    panel.style.left = `${Math.round(left)}px`;
    panel.style.top = `${Math.round(top)}px`;
  }

  function onWindowResize() {
    if (composerOpen && composerEl && composerEl.style.display !== "none") {
      if (selectedEl && selectedEl.isConnected) {
        positionHighlight(selectedEl);
        positionPanel(composerEl, selectedEl.getBoundingClientRect());
      } else {
        positionPanel(composerEl, null);
      }
    } else if (queueOpen && queueEl && queueEl.style.display !== "none") {
      positionPanel(queueEl, null);
    }
  }

  function syncResizeListener() {
    const active = composerOpen || queueOpen;
    if (active && !resizeBound) {
      window.addEventListener("resize", onWindowResize);
      resizeBound = true;
    } else if (!active && resizeBound) {
      window.removeEventListener("resize", onWindowResize);
      resizeBound = false;
    }
  }

  function closeComposer() {
    panelGeneration += 1;
    composerOpen = false;
    selectedEl = null;
    if (composerEl) composerEl.style.display = "none";
    hideHighlight();
    syncResizeListener();
    updateBarButtons();
  }

  function buildTargetRow(state) {
    const row = document.createElement("div");
    row.className = "wgse-ann-target";
    const dot = document.createElement("span");
    dot.className = "wgse-ann-dot";
    dot.setAttribute("data-online", state.target ? "true" : "false");
    const label = document.createElement("span");
    label.textContent = formatTargetSummary(state);
    row.append(dot, label);
    return row;
  }

  async function openComposer(el) {
    ensureOverlay();
    closeQueue();
    const gen = ++panelGeneration;
    composerOpen = true;
    selectedEl = el;
    syncResizeListener();
    const info = captureElementInfo(el);
    positionHighlight(el);
    const state = await refreshState();
    if (gen !== panelGeneration || !composerOpen) return;

    const primaryMode = state.target ? "execute" : "todo";
    let submitting = false;

    composerEl.replaceChildren();
    const heading = document.createElement("h3");
    const title = document.createElement("span");
    title.textContent = "Annotate element";
    const closeX = document.createElement("button");
    closeX.type = "button";
    closeX.className = "wgse-ann-btn";
    closeX.textContent = "×";
    closeX.setAttribute("aria-label", "Close");
    closeX.style.padding = "2px 7px";
    closeX.onclick = () => closeComposer();
    heading.append(title, closeX);

    const targetRow = buildTargetRow(state);

    const meta = document.createElement("div");
    meta.className = "wgse-ann-meta";
    const line1 = document.createElement("div");
    line1.textContent = info.selector;
    const line2 = document.createElement("div");
    line2.className = "wgse-ann-muted";
    line2.textContent = `${info.pathname} · ${info.boundingBox.width}×${info.boundingBox.height}px @ ${info.viewport.width}×${info.viewport.height}`;
    meta.append(line1, line2);
    if (info.textExcerpt) {
      const line3 = document.createElement("div");
      line3.className = "wgse-ann-muted";
      line3.style.marginTop = "4px";
      line3.textContent = `"${info.textExcerpt.slice(0, 140)}${info.textExcerpt.length > 140 ? "…" : ""}"`;
      meta.appendChild(line3);
    }

    const textarea = document.createElement("textarea");
    textarea.placeholder =
      primaryMode === "execute"
        ? "Describe what to change or fix on this element… (Cmd/Ctrl+Enter to send & execute)"
        : "Describe what to change or fix on this element… (Cmd/Ctrl+Enter to queue prompt)";

    const actions = document.createElement("div");
    actions.className = "wgse-ann-actions";

    const repickBtn = document.createElement("button");
    repickBtn.type = "button";
    repickBtn.className = "wgse-ann-btn";
    repickBtn.textContent = "Re-pick";
    repickBtn.onclick = () => startPicking();

    const rightBtns = document.createElement("div");
    rightBtns.className = "wgse-ann-actions-right";

    const todoBtn = document.createElement("button");
    todoBtn.type = "button";
    todoBtn.className = "wgse-ann-btn";
    todoBtn.textContent = "Save TODO";

    const sendBtn = document.createElement("button");
    sendBtn.type = "button";
    sendBtn.className = "wgse-ann-btn";
    sendBtn.setAttribute("data-primary", "true");
    sendBtn.textContent = primaryMode === "execute" ? "Send & execute" : "Queue prompt";

    async function submit(mode) {
      if (submitting) return;
      const note = textarea.value.trim();
      if (!note) {
        textarea.focus();
        return;
      }
      const submitGen = gen;
      submitting = true;
      sendBtn.disabled = true;
      todoBtn.disabled = true;
      try {
        const res = await fetch(API_BASE, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ ...info, note, mode }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
        if (submitGen === panelGeneration) {
          closeComposer();
        }
        await refreshState();
        if (data.item?.status === "sent") {
          const targetName = data.item.delivered_to_name || data.item.delivered_to || "agent";
          showToast(`Sent to ${targetName}`);
        } else {
          showToast(mode === "todo" ? "Saved to TODO queue" : "Queued (no live target found)");
        }
      } catch (err) {
        if (submitGen === panelGeneration) {
          submitting = false;
          sendBtn.disabled = false;
          todoBtn.disabled = false;
        }
        showToast(`Failed to save annotation: ${err.message || err}`);
      }
    }

    todoBtn.onclick = () => void submit("todo");
    sendBtn.onclick = () => void submit(primaryMode);
    textarea.addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        void submit(primaryMode);
      }
    });

    rightBtns.append(todoBtn, sendBtn);
    actions.append(repickBtn, rightBtns);
    composerEl.append(heading, targetRow, meta, textarea, actions);
    positionPanel(composerEl, el.getBoundingClientRect());
    textarea.focus();
  }

  function closeQueue() {
    panelGeneration += 1;
    queueOpen = false;
    if (queueEl) queueEl.style.display = "none";
    syncResizeListener();
    updateBarButtons();
  }

  async function openQueue() {
    ensureOverlay();
    syncOverlayLayer(true);
    closeComposer();
    stopPicking();
    const gen = ++panelGeneration;
    queueOpen = true;
    syncResizeListener();
    const state = await refreshState();
    if (gen !== panelGeneration || !queueOpen) return;
    const items = (state.items || []).slice().reverse().slice(0, 50);

    queueEl.replaceChildren();
    const heading = document.createElement("h3");
    const title = document.createElement("span");
    title.textContent = `Annotations (${items.length})`;
    const closeX = document.createElement("button");
    closeX.type = "button";
    closeX.className = "wgse-ann-btn";
    closeX.textContent = "×";
    closeX.setAttribute("aria-label", "Close");
    closeX.style.padding = "2px 7px";
    closeX.onclick = () => closeQueue();
    heading.append(title, closeX);

    queueEl.append(heading, buildTargetRow(state));

    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "wgse-ann-meta";
      empty.textContent = "No annotations yet. Click Annotate (or press Alt+A) to pick an element.";
      queueEl.appendChild(empty);
    } else {
      for (const item of items) {
        const card = document.createElement("div");
        card.className = "wgse-ann-queue-item";

        const head = document.createElement("div");
        head.className = "wgse-ann-queue-head";
        const ts = document.createElement("span");
        const timeStr = item.created_at ? new Date(item.created_at).toLocaleTimeString() : "";
        ts.textContent = timeStr ? `${item.id} · ${timeStr}` : String(item.id || "");
        const st = document.createElement("span");
        st.className = "wgse-ann-status";
        st.setAttribute("data-status", item.status || "queued");
        st.textContent = item.status || "queued";
        head.append(ts, st);

        const note = document.createElement("p");
        note.className = "wgse-ann-queue-note";
        note.textContent = item.note || "";

        const sel = document.createElement("div");
        sel.className = "wgse-ann-queue-sel";
        sel.textContent = `${item.pathname || ""} — ${item.selector || ""}`;

        const btns = document.createElement("div");
        btns.className = "wgse-ann-queue-btns";

        if (item.status !== "done") {
          const sendNow = document.createElement("button");
          sendNow.type = "button";
          sendNow.className = "wgse-ann-btn";
          sendNow.setAttribute("data-primary", "true");
          sendNow.textContent = item.status === "sent" ? "Resend" : "Send";
          sendNow.onclick = async () => {
            sendNow.disabled = true;
            const res = await fetch(`${API_BASE}/${encodeURIComponent(item.id)}`, {
              method: "PATCH",
              headers: { "content-type": "application/json" },
              body: JSON.stringify({ action: "send" }),
            });
            if (res.ok) {
              showToast("Delivered to active target");
              void openQueue();
            } else {
              sendNow.disabled = false;
              const d = await res.json().catch(() => ({}));
              showToast(d.error || "No live target available");
            }
          };

          const doneBtn = document.createElement("button");
          doneBtn.type = "button";
          doneBtn.className = "wgse-ann-btn";
          doneBtn.textContent = "Mark done";
          doneBtn.onclick = async () => {
            await fetch(`${API_BASE}/${encodeURIComponent(item.id)}`, {
              method: "PATCH",
              headers: { "content-type": "application/json" },
              body: JSON.stringify({ action: "done" }),
            });
            void openQueue();
          };
          btns.append(sendNow, doneBtn);
        }

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "wgse-ann-btn";
        delBtn.textContent = "Delete";
        delBtn.onclick = async () => {
          await fetch(`${API_BASE}/${encodeURIComponent(item.id)}`, {
            method: "DELETE",
            headers: { "content-type": "application/json" },
          });
          void openQueue();
        };
        btns.appendChild(delBtn);

        card.append(head, note, sel, btns);
        queueEl.appendChild(card);
      }
    }

    positionPanel(queueEl, null);
    updateBarButtons();
  }

  function hideSetupButtons(bar) {
    for (const setupBtn of bar.querySelectorAll('[data-wgse-annotate-setup="1"]')) {
      setupBtn.hidden = true;
      setupBtn.style.display = "none";
    }
  }

  function mountBarButtons() {
    const bar = document.querySelector('[data-testid="dev-build-bar"]');
    if (!bar) return;
    hideSetupButtons(bar);
    if (document.querySelector(".wgse-ann-bar-controls")) return;
    ensureOverlay();

    const controls = document.createElement("span");
    controls.className = "wgse-ann-bar-controls";
    controls.setAttribute("data-wgse-annotate-ui", "1");

    const pickBtn = document.createElement("button");
    pickBtn.type = "button";
    pickBtn.className = "wgse-ann-bar-btn";
    pickBtn.setAttribute("data-kind", "pick");
    pickBtn.title = "Select any page element to annotate (Alt+A)";
    pickBtn.textContent = "Annotate";
    pickBtn.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (picking) stopPicking();
      else startPicking();
    };

    const queueBtn = document.createElement("button");
    queueBtn.type = "button";
    queueBtn.className = "wgse-ann-bar-btn";
    queueBtn.setAttribute("data-kind", "queue");
    queueBtn.title = "View annotation queue";
    const queueLabel = document.createTextNode("Queue ");
    const queueBadge = document.createElement("span");
    queueBadge.className = "wgse-ann-badge";
    queueBadge.style.display = "none";
    queueBadge.textContent = "0";
    queueBtn.append(queueLabel, queueBadge);
    queueBtn.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (queueOpen) closeQueue();
      else void openQueue();
    };

    controls.append(pickBtn, queueBtn);

    const setupBtn = bar.querySelector('[data-wgse-annotate-setup="1"]');
    const right = bar.querySelector(".dev-build-bar-right");
    if (setupBtn && setupBtn.parentNode === bar) bar.insertBefore(controls, setupBtn);
    else if (right) bar.insertBefore(controls, right);
    else bar.appendChild(controls);

    syncOverlayLayer();
    updateBarButtons();
  }

  window.addEventListener("keydown", onGlobalKeyDown, true);
  window.addEventListener("pointerdown", onOwnUiEvent, true);
  window.addEventListener("click", onOwnUiEvent, true);
  trackModalOrder();
  const observer = new MutationObserver((records) => {
    trackModalOrder(records);
    mountBarButtons();
    syncOverlayLayer();
  });
  observer.observe(document.documentElement, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ["open"],
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => {
      mountBarButtons();
      void refreshState();
    });
  } else {
    mountBarButtons();
    void refreshState();
  }
})();
