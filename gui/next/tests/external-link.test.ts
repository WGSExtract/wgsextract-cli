import assert from "node:assert/strict";
import test from "node:test";
import { resolveExternalLinkAction } from "../src/routes/learn/external-link-mode.ts";

test("resolveExternalLinkAction opens static links in browser tab and sample-derived links via /api/next/docs/link over Tailscale/LAN", () => {
  // Tailscale / LAN interactive session: token present, remote()=false, localDesktop()=false
  assert.equal(
    resolveExternalLinkAction({ sampleDerived: false, hasToken: true, remote: false, localDesktop: false }),
    "window_open"
  );
  assert.equal(
    resolveExternalLinkAction({ sampleDerived: true, hasToken: true, remote: false, localDesktop: false }),
    "docs_link_tab"
  );
});

test("resolveExternalLinkAction keeps host /api/docs/open on installed local desktop and handles preview/remote modes", () => {
  // Local desktop session (loopback / Tauri): token present, localDesktop()=true
  assert.equal(
    resolveExternalLinkAction({ sampleDerived: false, hasToken: true, remote: false, localDesktop: true }),
    "docs_open_host"
  );
  assert.equal(
    resolveExternalLinkAction({ sampleDerived: true, hasToken: true, remote: false, localDesktop: true }),
    "docs_open_host"
  );
  // Read-only remote viewer session
  assert.equal(
    resolveExternalLinkAction({ sampleDerived: false, hasToken: false, remote: true, localDesktop: false }),
    "window_open"
  );
  assert.equal(
    resolveExternalLinkAction({ sampleDerived: true, hasToken: false, remote: true, localDesktop: false }),
    "docs_link_tab"
  );
  // Browser preview without token
  assert.equal(
    resolveExternalLinkAction({ sampleDerived: false, hasToken: false, remote: false, localDesktop: true }),
    "window_open"
  );
  assert.equal(
    resolveExternalLinkAction({ sampleDerived: true, hasToken: false, remote: false, localDesktop: true }),
    "preview_unavailable"
  );
});
