import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import { resolveDevBuildInfo } from "../scripts/dev-build-info.mjs";
import { loadDevBuildCatalogues, loadLocaleCatalogue } from "../scripts/locale-catalogues.mjs";
import { injectPreviewFlagsHtml, serializeInlineScriptJson } from "../scripts/preview-html.mjs";
import {
  DEFAULT_ANNOTATE_PROXY_LISTEN,
  DEFAULT_DEV_SERVER_UPSTREAM,
  DEV_ANNOTATE_SETUP_KEYS,
  FALLBACK_ANNOTATE_PROXY_LISTEN,
  devAnnotateSetupText,
  formatBuildAge,
  formatBuildDatetime,
  formatDevAnnotationCommand,
  formatDevAnnotationPrompt,
  formatDevBuildLabel,
  formatDevBuildLeft,
  formatDevBuildLeftTooltip,
  formatDevBuildRight,
  formatDevBuildRightTooltip,
  formatDevBuildTooltip,
  isDevAnnotationEnabled,
  isDialogBackdropClick,
  resolveDevAnnotateSetupLocale,
  resolveDevAnnotationListen,
  resolveDevAnnotationUpstream,
  type DevBuildInfo,
} from "../src/dev-build-bar.ts";

const nextRoot = fileURLToPath(new URL("..", import.meta.url));
const fixedNow = () => new Date("2026-12-15T04:55:12.000Z");

function makeGit(responses: Record<string, string | null>) {
  return (args: string[]) => responses[args.join(" ")] ?? null;
}

test("formatBuildDatetime formats explicit timezones cleanly without 24:00 midnight rollover", () => {
  assert.equal(formatBuildDatetime("2026-12-15T04:55:12Z", "UTC"), "2026-12-15 04:55 UTC");
  assert.equal(formatBuildDatetime("2026-12-15T04:55:12Z", "America/Los_Angeles"), "2026-12-14 20:55 PST");
  assert.equal(formatBuildDatetime("2026-12-15T00:05:00Z", "UTC"), "2026-12-15 00:05 UTC");
  assert.match(formatBuildDatetime("2026-12-15T04:55:12Z", "Asia/Tokyo"), /^2026-12-15 13:55 \S+$/);
  assert.equal(formatBuildDatetime("not-a-timestamp", "UTC"), "unknown");
});

test("formatBuildDatetime defaults to local timezone matching local Date components", () => {
  const iso = "2026-12-15T04:55:12Z";
  const local = new Date(iso);
  const pad = (value: number) => String(value).padStart(2, "0");
  const expectedPrefix = `${String(local.getFullYear()).padStart(4, "0")}-${pad(local.getMonth() + 1)}-${pad(local.getDate())} ${pad(local.getHours())}:${pad(local.getMinutes())}`;
  const formatted = formatBuildDatetime(iso);
  assert.ok(
    formatted === expectedPrefix || formatted.startsWith(`${expectedPrefix} `),
    `Expected local datetime starting with "${expectedPrefix}", got "${formatted}"`
  );
});

test("formatBuildAge covers seconds, minutes, hours, days, future clock skew, and invalid inputs", () => {
  const builtAt = "2026-12-15T04:55:00.000Z";
  const builtMs = Date.parse(builtAt);

  assert.equal(formatBuildAge(builtAt, builtMs - 5 * 60_000), "just now");
  assert.equal(formatBuildAge(builtAt, builtMs), "just now");
  assert.equal(formatBuildAge(builtAt, builtMs + 59_000), "just now");
  assert.equal(formatBuildAge(builtAt, builtMs + 60_000), "1m ago");
  assert.equal(formatBuildAge(builtAt, builtMs + 4 * 60_000 + 59_000), "4m ago");
  assert.equal(formatBuildAge(builtAt, builtMs + 59 * 60_000), "59m ago");
  assert.equal(formatBuildAge(builtAt, builtMs + 60 * 60_000), "1h ago");
  assert.equal(formatBuildAge(builtAt, builtMs + (2 * 60 + 15) * 60_000), "2h 15m ago");
  assert.equal(formatBuildAge(builtAt, builtMs + 24 * 60 * 60_000), "1d ago");
  assert.equal(formatBuildAge(builtAt, builtMs + (3 * 24 + 4) * 60 * 60_000), "3d 4h ago");
  assert.equal(formatBuildAge("invalid", builtMs), "unknown");
  assert.equal(formatBuildAge(builtAt, Number.NaN), "unknown");
});

test("formatDevBuildLeft/Right and tooltip helpers render distinct commit and server deploy ages and datetimes", () => {
  const info: DevBuildInfo = {
    branch: "topic/gui-dev-build-bar",
    sha: "5de7ef49f0123456789abcdef0123456789abcde",
    shortSha: "5de7ef49f",
    commitTime: "2026-12-15T04:55:00.000Z",
    deployTime: "2026-12-15T06:58:00.000Z",
    builtAt: "2026-12-15T06:58:00.000Z",
  };
  const nowMs = Date.parse("2026-12-15T07:10:00.000Z");

  assert.equal(formatDevBuildLeft(info, nowMs), "topic/gui-dev-build-bar - 5de7ef49f · 2h 15m ago");
  assert.equal(
    formatDevBuildLeftTooltip(info, "UTC"),
    "Commit 5de7ef49f (topic/gui-dev-build-bar) — 2026-12-15 04:55 UTC"
  );
  assert.equal(
    formatDevBuildLeftTooltip(info, "America/Los_Angeles"),
    "Commit 5de7ef49f (topic/gui-dev-build-bar) — 2026-12-14 20:55 PST"
  );
  assert.equal(formatDevBuildRight(info, nowMs), "Server deploy 12m ago");
  assert.equal(formatDevBuildRightTooltip(info, "UTC"), "Server deployed 2026-12-15 06:58 UTC");
  assert.equal(formatDevBuildRightTooltip(info, "America/Los_Angeles"), "Server deployed 2026-12-14 22:58 PST");
  assert.equal(
    formatDevBuildLabel(info, nowMs),
    "topic/gui-dev-build-bar - 5de7ef49f · 2h 15m ago - Server deploy 12m ago"
  );
  assert.equal(
    formatDevBuildTooltip(info, "UTC"),
    "Commit 5de7ef49f (topic/gui-dev-build-bar) — 2026-12-15 04:55 UTC | Server deployed 2026-12-15 06:58 UTC"
  );

  const fallbackInfo: DevBuildInfo = {
    branch: "main",
    sha: "913f7ed830123456789abcdef0123456789abcde",
    shortSha: "913f7ed83",
    commitTime: "",
    deployTime: "",
    builtAt: "2026-12-15T06:58:00.000Z",
  };
  assert.equal(formatDevBuildLeft(fallbackInfo, nowMs), "main - 913f7ed83 · 12m ago");
  assert.equal(formatDevBuildLeftTooltip(fallbackInfo, "UTC"), "Commit 913f7ed83 (main) — 2026-12-15 06:58 UTC");
  assert.equal(formatDevBuildRight(fallbackInfo, nowMs), "Server deploy 12m ago");
  assert.equal(formatDevBuildRightTooltip(fallbackInfo, "UTC"), "Server deployed 2026-12-15 06:58 UTC");
});

test("resolveDevBuildInfo disables bar on any release tag pointing at HEAD (even with WGSE_DEV_BUILD=1) and explicit disable flags", () => {
  const fullSha = "a".repeat(40);
  const singleReleaseTagGit = makeGit({
    "tag --points-at HEAD": "v0.17.0",
    "rev-parse HEAD": fullSha,
    "rev-parse --short HEAD": "aaaaaaa",
    "rev-parse --abbrev-ref HEAD": "HEAD",
  });
  const multiTagWithReleaseGit = makeGit({
    "tag --points-at HEAD": "snapshot-2026\nv0.17.0\nrc-note",
    "rev-parse HEAD": fullSha,
    "rev-parse --short HEAD": "aaaaaaa",
    "rev-parse --abbrev-ref HEAD": "HEAD",
  });

  assert.equal(resolveDevBuildInfo({ command: "build", env: {}, runGit: singleReleaseTagGit, now: fixedNow }), null);
  assert.equal(
    resolveDevBuildInfo({ command: "build", env: { WGSE_DEV_BUILD: "1" }, runGit: singleReleaseTagGit, now: fixedNow }),
    null
  );
  assert.equal(
    resolveDevBuildInfo({
      command: "build",
      env: { WGSE_DEV_BUILD: "1" },
      runGit: multiTagWithReleaseGit,
      now: fixedNow,
    }),
    null
  );
  assert.equal(
    resolveDevBuildInfo({ command: "serve", env: { WGSE_DEV_BUILD: "0" }, runGit: singleReleaseTagGit, now: fixedNow }),
    null
  );
  assert.equal(
    resolveDevBuildInfo({
      command: "build",
      env: { WGSE_RELEASE_BUILD: "1", WGSE_DEV_BUILD: "1" },
      runGit: singleReleaseTagGit,
      now: fixedNow,
    }),
    null
  );
});

test("resolveDevBuildInfo populates metadata for dev builds, non-release tags, serve mode, explicit enable, and detached HEAD", () => {
  const fullSha = "5de7ef49f0123456789abcdef0123456789abcde";
  const commitIso = "2026-12-15T03:50:00+00:00";
  const devGit = makeGit({
    "rev-parse HEAD": fullSha,
    "rev-parse --short HEAD": "5de7ef49f",
    "rev-parse --abbrev-ref HEAD": "topic/gui-dev-build-bar",
    "show -s --format=%cI HEAD": commitIso,
  });
  assert.deepEqual(resolveDevBuildInfo({ command: "build", env: {}, runGit: devGit, now: fixedNow }), {
    branch: "topic/gui-dev-build-bar",
    sha: fullSha,
    shortSha: "5de7ef49f",
    commitTime: commitIso,
    deployTime: "2026-12-15T04:55:12.000Z",
    builtAt: "2026-12-15T04:55:12.000Z",
  });

  const nonReleaseTagGit = makeGit({
    "tag --points-at HEAD": "snapshot-2026",
    "rev-parse HEAD": fullSha,
    "rev-parse --short HEAD": "5de7ef49f",
    "rev-parse --abbrev-ref HEAD": "HEAD",
  });
  assert.deepEqual(resolveDevBuildInfo({ command: "build", env: {}, runGit: nonReleaseTagGit, now: fixedNow }), {
    branch: "snapshot-2026",
    sha: fullSha,
    shortSha: "5de7ef49f",
    commitTime: "2026-12-15T04:55:12.000Z",
    deployTime: "2026-12-15T04:55:12.000Z",
    builtAt: "2026-12-15T04:55:12.000Z",
  });

  const detachedGit = makeGit({
    "rev-parse HEAD": fullSha,
    "rev-parse --short HEAD": "5de7ef49f",
    "rev-parse --abbrev-ref HEAD": "HEAD",
    "show -s --format=%cI HEAD": "not-an-iso-timestamp",
  });
  assert.deepEqual(
    resolveDevBuildInfo({
      command: "build",
      env: { WGSE_DEV_BUILD: "1", WGSE_BUILD_BRANCH: "pr-preview" },
      runGit: detachedGit,
      now: fixedNow,
    }),
    {
      branch: "pr-preview",
      sha: fullSha,
      shortSha: "5de7ef49f",
      commitTime: "2026-12-15T04:55:12.000Z",
      deployTime: "2026-12-15T04:55:12.000Z",
      builtAt: "2026-12-15T04:55:12.000Z",
    }
  );
  assert.deepEqual(
    resolveDevBuildInfo({
      command: "build",
      env: { WGSE_DEV_BUILD: "1" },
      runGit: detachedGit,
      now: fixedNow,
    }),
    {
      branch: "detached",
      sha: fullSha,
      shortSha: "5de7ef49f",
      commitTime: "2026-12-15T04:55:12.000Z",
      deployTime: "2026-12-15T04:55:12.000Z",
      builtAt: "2026-12-15T04:55:12.000Z",
    }
  );

  const taggedGit = makeGit({
    "tag --points-at HEAD": "v0.17.0",
    "rev-parse HEAD": fullSha,
    "rev-parse --short HEAD": "5de7ef49f",
    "rev-parse --abbrev-ref HEAD": "HEAD",
    "show -s --format=%cI HEAD": commitIso,
  });
  assert.deepEqual(resolveDevBuildInfo({ command: "serve", env: {}, runGit: taggedGit, now: fixedNow }), {
    branch: "v0.17.0",
    sha: fullSha,
    shortSha: "5de7ef49f",
    commitTime: commitIso,
    deployTime: "2026-12-15T04:55:12.000Z",
    builtAt: "2026-12-15T04:55:12.000Z",
  });

  const noGit = makeGit({});
  assert.equal(resolveDevBuildInfo({ command: "build", env: {}, runGit: noGit, now: fixedNow }), null);
});

test("resolveDevBuildInfo reads real git metadata from this checkout", () => {
  const info = resolveDevBuildInfo({ command: "serve", env: {}, cwd: nextRoot, now: fixedNow });
  assert.ok(info, "Expected dev build info in a git checkout");
  assert.ok(info.branch.length > 0);
  assert.match(info.sha, /^[0-9a-f]{40}$/);
  assert.ok(info.sha.startsWith(info.shortSha));
  assert.ok(Number.isFinite(Date.parse(info.commitTime)), `Invalid commitTime: ${info.commitTime}`);
  assert.notEqual(info.commitTime, info.deployTime, "Expected real git commitTime to differ from fixed deployTime");
  assert.equal(info.deployTime, "2026-12-15T04:55:12.000Z");
  assert.equal(info.builtAt, "2026-12-15T04:55:12.000Z");
});

test("injectPreviewFlagsHtml safely escapes script breakout and preserves String.replace $ patterns literally", () => {
  const hostileBranch = "</script><img src=x>$&$'\u2028\u2029";
  const flags = {
    libraryEdits: false,
    realPreview: false,
    mockGuided: false,
    devBuild: {
      branch: hostileBranch,
      sha: "5de7ef49f0123456789abcdef0123456789abcde",
      shortSha: "5de7ef49f",
      commitTime: "2026-12-15T03:50:00.000Z",
      deployTime: "2026-12-15T04:55:12.000Z",
      builtAt: "2026-12-15T04:55:12.000Z",
    },
  };

  const escaped = serializeInlineScriptJson(flags);
  assert.equal(escaped.includes("</script>"), false);
  assert.equal(escaped.includes("<"), false);
  assert.equal(escaped.includes(">"), false);
  assert.equal(escaped.includes("&"), false);
  assert.equal(escaped.includes("\u2028"), false);
  assert.equal(escaped.includes("\u2029"), false);

  const html = "<!doctype html><html><head><title>App</title></head><body></body></html>";
  const injected = injectPreviewFlagsHtml(html, flags);
  const openParts = injected.split("<script>");
  assert.equal(openParts.length, 2, `Expected exactly one <script> block, got ${openParts.length - 1}`);
  const afterOpen = openParts[1];
  assert.ok(afterOpen !== undefined);
  const closeParts = afterOpen.split("</script>");
  assert.equal(closeParts.length, 2, `Expected exactly one </script> closing tag, got ${closeParts.length - 1}`);
  assert.equal(injected.includes("<img src=x>"), false);

  const sandbox: { __WGSE_PREVIEW_FLAGS__?: unknown; globalThis?: unknown } = {};
  sandbox.globalThis = sandbox;
  const scriptBody = closeParts[0];
  assert.ok(scriptBody);
  vm.runInNewContext(scriptBody, sandbox);
  assert.deepEqual(structuredClone(sandbox.__WGSE_PREVIEW_FLAGS__), flags);
});

test("dev annotation setup helpers resolve upstream, avoid port collisions, and emit portable command and prompt", () => {
  assert.equal(resolveDevAnnotationUpstream("http://127.0.0.1:8787"), "http://127.0.0.1:8787");
  assert.equal(resolveDevAnnotationUpstream("http://localhost:5173/next/"), "http://localhost:5173");
  assert.equal(resolveDevAnnotationUpstream("https://example.test:8443"), "https://example.test:8443");
  assert.equal(resolveDevAnnotationUpstream("null"), DEFAULT_DEV_SERVER_UPSTREAM);
  assert.equal(resolveDevAnnotationUpstream("file:///tmp/index.html"), DEFAULT_DEV_SERVER_UPSTREAM);
  assert.equal(resolveDevAnnotationUpstream(null), DEFAULT_DEV_SERVER_UPSTREAM);
  assert.equal(resolveDevAnnotationUpstream("not-a-url"), DEFAULT_DEV_SERVER_UPSTREAM);

  assert.equal(resolveDevAnnotationListen("http://127.0.0.1:8787"), DEFAULT_ANNOTATE_PROXY_LISTEN);
  assert.equal(resolveDevAnnotationListen("http://127.0.0.1:8781"), FALLBACK_ANNOTATE_PROXY_LISTEN);

  assert.equal(
    formatDevAnnotationCommand("http://127.0.0.1:8787"),
    "pixi run python scripts/dev_annotate_proxy.py serve --upstream http://127.0.0.1:8787 --listen 127.0.0.1:8781"
  );
  assert.equal(
    formatDevAnnotationCommand("http://127.0.0.1:8781"),
    "pixi run python scripts/dev_annotate_proxy.py serve --upstream http://127.0.0.1:8781 --listen 127.0.0.1:8782"
  );

  const prompt = formatDevAnnotationPrompt("http://127.0.0.1:8787");
  assert.match(prompt, /docs\/developer_setup\.md/);
  assert.match(prompt, /scripts\/dev_annotate_proxy\.py/);
  assert.match(prompt, /--upstream http:\/\/127\.0\.0\.1:8787 --listen 127\.0\.0\.1:8781/);
  assert.match(prompt, /http:\/\/127\.0\.0\.1:8781/);
});

test("isDevAnnotationEnabled and isDialogBackdropClick handle markers, globals, and dialog bounds", () => {
  const emptyDoc = { querySelector: () => null, defaultView: null };
  assert.equal(isDevAnnotationEnabled(emptyDoc), false);
  assert.equal(isDevAnnotationEnabled(emptyDoc, { __wgseAnnotateInstalled: true }), true);
  assert.equal(isDevAnnotationEnabled(emptyDoc, { __WGSE_DEV_ANNOTATE_INIT__: true }), true);
  assert.equal(
    isDevAnnotationEnabled({
      querySelector: (selector) => (selector === '[data-wgse-annotate-ui="1"]' ? {} : null),
      defaultView: null,
    }),
    true
  );
  assert.equal(
    isDevAnnotationEnabled({
      querySelector: (selector) => (selector === ".wgse-ann-bar-btn" ? {} : null),
      defaultView: null,
    }),
    true
  );

  const fakeDialog = {
    getBoundingClientRect: () => ({ left: 100, right: 500, top: 80, bottom: 400 }) as DOMRect,
  };
  assert.equal(isDialogBackdropClick(fakeDialog, { target: fakeDialog, clientX: 50, clientY: 120 }), true);
  assert.equal(isDialogBackdropClick(fakeDialog, { target: fakeDialog, clientX: 250, clientY: 200 }), false);
  assert.equal(isDialogBackdropClick(fakeDialog, { target: {}, clientX: 10, clientY: 10 }), false);
});

test("annotation setup text comes from dev-only catalogues in every locale and falls back to English", async () => {
  const catalogues = await loadDevBuildCatalogues();
  const locales = ["en", "de", "fr", "pt-BR"];
  assert.deepEqual(Object.keys(catalogues).sort(), [...locales].sort());
  const keys = Object.values(DEV_ANNOTATE_SETUP_KEYS);
  for (const locale of locales) {
    for (const key of keys) assert.ok(catalogues[locale]?.[key]?.trim(), `${locale} is missing ${key}`);
    // The shipped Next catalogue must not carry dev bar text into release bundles.
    const shipped = await loadLocaleCatalogue(locale);
    assert.deepEqual(
      Object.keys(shipped).filter((key) => key.startsWith("app.devBuild.")),
      [],
      `${locale} shipped catalogue leaks dev bar strings`
    );
  }

  const english = devAnnotateSetupText(catalogues, "en");
  assert.equal(english.buttonLabel, "Set up annotation");
  assert.equal(english.close, "Close");
  const german = devAnnotateSetupText(catalogues, "de");
  assert.deepEqual(
    [german.buttonLabel, german.buttonTitle, german.dialogTitle, german.copied, german.copyFailed, german.close],
    [
      "Annotation einrichten",
      "So richten Sie die Live-Annotation der Browser-Oberfläche ein",
      "Live-Annotation der Oberfläche einrichten",
      "Kopiert",
      "Kopieren fehlgeschlagen – bitte manuell markieren und kopieren",
      "Schließen",
    ]
  );
  for (const locale of ["de", "fr", "pt-BR"]) {
    const localized = devAnnotateSetupText(catalogues, locale);
    for (const field of [
      "buttonLabel",
      "buttonTitle",
      "dialogTitle",
      "intro",
      "promptHeading",
      "commandHeading",
    ] as const) {
      assert.notEqual(localized[field], english[field], `${locale} ${field} is still English`);
    }
  }

  assert.equal(resolveDevAnnotateSetupLocale(catalogues, "pt"), "pt-BR");
  assert.equal(resolveDevAnnotateSetupLocale(catalogues, "fr-CA"), "fr");
  assert.equal(resolveDevAnnotateSetupLocale(catalogues, "DE"), "de");
  assert.equal(resolveDevAnnotateSetupLocale(catalogues, "ja"), "en");
  assert.equal(resolveDevAnnotateSetupLocale(catalogues, null), "en");

  const partial = { en: catalogues.en, de: { [DEV_ANNOTATE_SETUP_KEYS.buttonLabel]: "Annotation einrichten" } };
  assert.equal(devAnnotateSetupText(partial, "de").buttonLabel, "Annotation einrichten");
  assert.equal(devAnnotateSetupText(partial, "de").close, "Close", "Missing translations fall back to English");
  assert.equal(devAnnotateSetupText({}, "de").close, DEV_ANNOTATE_SETUP_KEYS.close);

  // Prompt and command are agent/shell input and never depend on the interface language.
  assert.match(
    formatDevAnnotationPrompt("http://127.0.0.1:8787"),
    /^Set up the WGS Extract browser UI annotation proxy/
  );
});
