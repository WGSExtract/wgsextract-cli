import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.window = { innerHeight: 900 };
globalThis.document = { querySelector: () => null };

const { loadLocalizedBundleFixture } = await import("./manifest-fixture.mjs");
const { isActionVisible } = await import("../dist/shared/rendering.js");
const { createInitialState, state } = await import("../dist/web/src/client/state.js");
const { runAction } = await import("../dist/web/src/client/operations.js");
const { renderConfirmationDialog, cancelConfirmation, confirmPending } = await import("../dist/web/src/client/view/confirmation.js");

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const wgsExtractBundleRoot = path.join(repoRoot, "examples", "WGSExtract");

const { commandContext } = await import("../dist/web/src/client/model.js");
const bundle = await loadLocalizedBundleFixture("en", repoRoot, wgsExtractBundleRoot);
const page = bundle.manifest.pages.find((candidate) => candidate.sections?.some((section) => section.id === "report-issue"));
const section = page.sections.find((candidate) => candidate.id === "report-issue");
const preview = {
  id: "single-use", local: "first line\n</textarea><script>fixture</script>\nlast line", shortened: true,
  url: "https://github.com/WGSExtract/wgsextract-cli/issues/new?template=bug_report.yml&labels=bug&title=Sample%20A&diagnostics=A%26B%0Ashort",
};

function start(t, failed, paths, open) {
  Object.assign(state, createInitialState(), {
    manifest: bundle.manifest, bundleRootPath: "/bundle", lastResultDocumentPaths: paths,
    checkedOptions: { report_last_failed: failed ? "--last-failed" : "" }, fieldValues: { report_description: "Synthetic" },
  });
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    requests.push([url, JSON.parse(options.body)]);
    return Response.json(url.endsWith("preview") ? preview : { ok: true });
  });
  const context = commandContext();
  const action = section.actions.filter((candidate) => isActionVisible(candidate, context))[Number(open)];
  const run = () => runAction(action, commandContext(), { pageID: page.id, sectionID: section.id, actionID: action.id });
  return { run, requests };
}

for (const open of [false, true]) {
  for (const [failed, paths] of [[false, { last: "/synthetic/last.json" }], [true, { lastFailed: "/synthetic/failed.json" }], [true, {}], [false, {}]]) {
    test(`#3294 ${open ? "open" : "preview"}, failed=${failed}, ${JSON.stringify(paths)}`, async (t) => {
      const { run, requests } = start(t, failed, paths, open);
      for (const mode of ["redacted", "full"]) {
        requests.length = 0;
        await run();
        assert.deepEqual(requests, []);
        const choice = renderConfirmationDialog();
        assert.match(choice, /value="redacted" checked/);
        assert.match(choice, /Full report \(no redaction\)/);
        state.pendingConfirmation.reportMode = mode;
        await confirmPending();
        assert.equal(requests.length, 1);
        assert.equal(requests[0][0], "/api/classic/problem-report/preview");
        assert.equal(requests[0][1].mode, mode);
        assert.equal(requests[0][1].lastFailed, failed);
        assert.equal(requests[0][1].description, "Synthetic");
        const dialog = renderConfirmationDialog();
        assert.match(dialog, /Sample A/);
        assert.match(dialog, /A&amp;B\nshort/);
        assert.match(dialog, /first line/);
        assert.doesNotMatch(dialog, /<script\b/i);
        if (open) {
          assert.match(dialog, /GitHub receives/);
          assert.match(dialog, /Open in Browser/);
          await confirmPending();
          assert.deepEqual(requests[1], ["/api/classic/problem-report/open", { id: preview.id, confirmed: true, mode }]);
          assert.match(renderConfirmationDialog(), /first line/);
          assert.doesNotMatch(renderConfirmationDialog(), /data-confirm-run/);
          cancelConfirmation();
        } else {
          await confirmPending();
          assert.equal(requests.length, 1);
        }
      }
    });
  }
}

test("#528 #3294 cancellation and changed inputs never open an old draft", async (t) => {
  const { run, requests } = start(t, false, {}, true);
  await run();
  cancelConfirmation();
  await confirmPending();
  assert.equal(requests.length, 0);
  await run();
  await confirmPending();
  cancelConfirmation();
  await confirmPending();
  assert.equal(requests.length, 1);
  await run();
  await confirmPending();
  state.fieldValues.report_description = "Changed";
  await confirmPending();
  assert.deepEqual(requests.map(([url]) => url), Array(2).fill("/api/classic/problem-report/preview"));
});

test("#3294 discard a canceled in-flight preview and never open after changing modes or runs", async (t) => {
  const { run, requests } = start(t, true, {}, true);
  await run();
  const loading = confirmPending();
  cancelConfirmation();
  await loading;
  assert.equal(state.pendingConfirmation, null);
  await run();
  const choice = state.pendingConfirmation;
  choice.reportMode = "full";
  await confirmPending();
  choice.reportMode = "redacted";
  await confirmPending();
  cancelConfirmation();
  await run();
  await confirmPending();
  state.checkedOptions.report_last_failed = "";
  await confirmPending();
  assert.deepEqual(requests.map(([url]) => url), Array(3).fill("/api/classic/problem-report/preview"));
});

test("#3294 Advanced settings apply to the reviewed draft, not hidden Basic values", async (t) => {
  const { run, requests } = start(t, false, {}, false);
  Object.assign(state.fieldValues, { report_title: "Fixture", report_log_lines: "0", report_max_url_length: "2048" });
  for (const uiMode of ["basic", "advanced"]) {
    state.uiMode = uiMode;
    await run();
    await confirmPending();
    cancelConfirmation();
  }
  assert.deepEqual(requests.map(([, body]) => [body.title, body.logLines, body.maxUrlLength]), [["", "", ""], ["Fixture", "0", "2048"]]);
});

for (const [status, code, message] of [[503, "report_update_required", /Update WGS Extract/], [413, "report_too_large", /too large/], [503, "diagnostic_unavailable", /unavailable/]]) {
  test(`#3294 preview failure: ${code}`, async (t) => {
    const { run } = start(t, false, {}, true);
    globalThis.fetch.mock.mockImplementation(async () => Response.json({ code }, { status }));
    await run();
    await confirmPending();
    assert.match(renderConfirmationDialog(), message);
    assert.doesNotMatch(renderConfirmationDialog(), /data-confirm-run/);
    assert.equal(globalThis.fetch.mock.callCount(), 1);
  });
}

test("#3294 network block keeps the local preview without retrying", async (t) => {
  const { run } = start(t, false, {}, true);
  await run();
  await confirmPending();
  globalThis.fetch.mock.mockImplementation(async () => Response.json({ code: "network_disallowed" }, { status: 403 }));
  await confirmPending();
  assert.match(renderConfirmationDialog(), /network settings/);
  assert.match(renderConfirmationDialog(), /first line/);
  assert.doesNotMatch(renderConfirmationDialog(), /data-confirm-run/);
  assert.equal(globalThis.fetch.mock.callCount(), 2);
});

test("#3294 report redraw retains selection, focus and scroll for both copy fields", async (t) => {
  const { run } = start(t, false, {}, true);
  const { captureFocus, restoreFocus } = await import("../dist/web/src/client/focus-state.js");
  const { captureKeyedScrollStates, restoreKeyedScrollStates } = await import("../dist/web/src/client/scroll-state.js");
  const previous = Object.fromEntries(["HTMLTextAreaElement", "HTMLElement", "CSS"].map((key) => [key, globalThis[key]]));
  t.after(() => { Object.assign(globalThis, previous); document.activeElement = null; });
  globalThis.CSS = { escape: (s) => s };
  globalThis.HTMLElement = globalThis.HTMLTextAreaElement = class {
    tagName = "TEXTAREA";
    focus() { document.activeElement = this; }
    setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; }
  };
  globalThis.fetch.mock.mockImplementation(async () => Response.json({ ...preview, logStatus: "partial" }));
  await run();
  state.pendingConfirmation.reportMode = "full";
  await confirmPending();
  assert.match(renderConfirmationDialog(), /Partial log/);
  for (const key of ["report-local", "report-outgoing"]) {
    const draw = () => {
      assert.match(renderConfirmationDialog(), new RegExp(`<textarea[^>]*data-scroll-key="${key}"`));
      return Object.assign(new HTMLTextAreaElement(), { dataset: { scrollKey: key }, attributes: [{name: "data-scroll-key", value: key}], value: "fixture" });
    };
    let field = draw();
    const root = { contains: (el) => el === field, querySelectorAll: () => [field], querySelector: (selector) => selector.includes(key) ? field : null };
    field.focus();
    field.setSelectionRange(1, 6);
    field.scrollTop = 120;
    const focus = captureFocus(root);
    const scroll = captureKeyedScrollStates(root);
    field = draw();
    restoreKeyedScrollStates(root, scroll);
    restoreFocus(root, focus);
    assert.equal(document.activeElement, field);
    assert.deepEqual([field.selectionStart, field.selectionEnd, field.scrollTop], [1, 6, 120]);
  }
});
