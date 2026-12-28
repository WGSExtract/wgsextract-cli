import assert from "node:assert/strict";
import test from "node:test";

globalThis.sessionStorage = undefined;
const storage = new Map();
globalThis.localStorage = {
  getItem(key) {
    return storage.get(key) ?? null;
  },
  setItem(key, value) {
    storage.set(key, String(value));
  },
};
globalThis.window = { innerHeight: 900 };

const { createInitialState, state } = await import("../dist/web/src/client/state.js");
const { appendTerminal, closeTerminalTab, renderTerminalPane, terminalTextDirection } = await import("../dist/web/src/client/terminal.js");

test("#1975 Basic opens for the first job only and counts multiple running jobs when collapsed", async () => {
  const { applyUIModeTerminalVisibility, setTerminalVisible } = await import("../dist/web/src/client/terminal-visibility.js");
  Object.assign(state, createInitialState(), {
    labels: { terminalMainTabTitle: "Jobs", terminalRunningCountFormat: "%{title} · %{count} running" },
  });
  applyUIModeTerminalVisibility();
  appendTerminal("command", "Coverage");
  assert.match(renderTerminalPane(), /class="terminal-log"/);

  setTerminalVisible(false);
  appendTerminal("command", "Sort");
  appendTerminal("command", "Queued job", "", "", { waitingForStream: true });
  assert.match(renderTerminalPane(), /Jobs · 2 running/);
  assert.doesNotMatch(renderTerminalPane(), /class="terminal-log"/);
  closeTerminalTab(2);
  assert.match(renderTerminalPane(), /Jobs · 2 running/);
  state.jobHistory.find((job) => job.title === "Sort").kind = "success";
  assert.match(renderTerminalPane(), /Jobs · 1 running/);
});

test("#1975 the collapsed Jobs count retains a long-running job after newer jobs fill history", () => {
  Object.assign(state, createInitialState(), {
    labels: { terminalMainTabTitle: "Jobs", terminalRunningCountFormat: "%{title} · %{count} running" },
  });
  appendTerminal("command", "Coverage");
  for (let index = 0; index < 205; index++) {
    appendTerminal("command", `Quick job ${index}`);
    state.jobHistory.at(-1).kind = "success";
  }
  state.isTerminalVisible = false;
  assert.match(renderTerminalPane(), /Jobs · 1 running/);
});

test("terminal copy feedback renders only after copying", () => {
  Object.assign(state, createInitialState(), {
    labels: {
      terminalCommandOutputLabel: "Command output",
      terminalCopyTextLabel: "Copy terminal text",
      terminalCopiedTextLabel: "Copied!",
      terminalMainTabTitle: "Main",
      terminalCloseTabLabelFormat: "Close %{title}",
    },
  });

  let html = renderTerminalPane();
  assert.doesNotMatch(html, /Copied!/);
  assert.match(html, /class="bi bi-copy"/);
  assert.doesNotMatch(html, /class="bi bi-clipboard"/);

  state.terminalCopyFeedback = true;
  html = renderTerminalPane();
  assert.match(html, /Copied!/);
  assert.match(html, /role="status"/);
});

test("Basic starts with the Jobs pane collapsed; Advanced reopens it as it was last left", async () => {
  const { applyUIModeTerminalVisibility, setTerminalVisible } = await import("../dist/web/src/client/terminal-visibility.js");
  storage.clear();
  Object.assign(state, createInitialState());

  state.uiMode = "basic";
  applyUIModeTerminalVisibility();
  assert.equal(state.isTerminalVisible, false);

  state.uiMode = "advanced";
  applyUIModeTerminalVisibility();
  assert.equal(state.isTerminalVisible, true);
  setTerminalVisible(false);

  // Expanding it in Basic doesn't change what Advanced remembers.
  state.uiMode = "basic";
  applyUIModeTerminalVisibility();
  setTerminalVisible(true);

  Object.assign(state, createInitialState(), { uiMode: "advanced" });
  applyUIModeTerminalVisibility();
  assert.equal(state.isTerminalVisible, false);
});

test("review regression: the Jobs list renders a start time when the UI locale is a bundle code like pt_BR", async () => {
  const { renderJobsList } = await import("../dist/web/src/client/jobs-list.js");
  Object.assign(state, createInitialState(), { localizationCode: "pt_BR" });
  const startedAt = new Date(2026, 10, 12, 12, 0, 0);
  state.jobHistory = [{ id: "j", kind: "success", title: "Sort", body: "", startedAt: startedAt.getTime() }];

  assert.ok(renderJobsList(undefined).includes(`<time datetime="${startedAt.toISOString()}">`));
  assert.match(renderJobsList(undefined), /<time[^>]*>[^<]*12\/11\/2026/);

  state.localizationCode = "not a locale!";
  assert.match(renderJobsList(undefined), /<time datetime="[^"]+">[^<]+</);
});

test("the Jobs list checks rows, checks them all from its header, and Delete removes them", async () => {
  const { deleteCheckedJobs, renderJobsList, setAllJobsChecked, setJobChecked } = await import("../dist/web/src/client/jobs-list.js");
  Object.assign(state, createInitialState(), { labels: { jobsColumnActionsLabel: "Actions", jobsDeleteActionLabel: "Delete" } });
  state.jobHistory = [
    { id: "done", kind: "success", title: "Sort", body: "", historyJobID: "saved-sort" },
    { id: "running", kind: "command", title: "Index", body: "" },
  ];
  state.terminalEntries = [...state.jobHistory];
  state.savedJobHistory = [
    { id: "saved-sort", kind: "success", title: "Sort", warningCount: 0 },
    { id: "old", kind: "failed", title: "Old run", warningCount: 0 },
  ];

  let html = renderJobsList(undefined);
  assert.match(html, /data-jobs-select-all/);
  assert.match(html, /data-job-check="live:running"[^>]*disabled/);
  assert.match(html, /data-jobs-delete\s+disabled/);

  setAllJobsChecked(true);
  assert.deepEqual([...state.checkedJobs].sort(), ["live:done", "saved:old", "saved:saved-sort"]);
  html = renderJobsList(undefined);
  assert.match(html, /data-jobs-select-all[^>]*checked/);
  assert.doesNotMatch(html, /data-jobs-delete\s+disabled/);

  setAllJobsChecked(false);
  setJobChecked("live:done", true);
  const posts = [];
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    posts.push([url, JSON.parse(init.body)]);
    return new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } });
  };
  try {
    await deleteCheckedJobs();
  }
  finally {
    globalThis.fetch = realFetch;
  }
  assert.deepEqual(state.jobHistory.map((job) => job.id), ["running"]);
  assert.deepEqual(state.terminalEntries.map((job) => job.id), ["running"]);
  assert.deepEqual(state.savedJobHistory.map((job) => job.id), ["old"]);
  assert.equal(state.checkedJobs.size, 0);
  assert.deepEqual(posts.map(([url, body]) => [url, body.state]), [["/api/state/save", { removedJobIDs: ["saved-sort"] }]]);
});

test("the Jobs list shows the Actions column only while a row has an action", async () => {
  const { renderJobsList } = await import("../dist/web/src/client/jobs-list.js");
  Object.assign(state, createInitialState(), { labels: { jobsColumnActionsLabel: "Actions" } });
  state.jobHistory = [{ id: "done", kind: "success", title: "Sort", body: "" }];
  assert.doesNotMatch(renderJobsList(undefined), />Actions</);
});

test("collapsing the pane builds no output, and a reload in the same mode keeps it as the user left it", async () => {
  const { applyUIModeTerminalVisibilityIfChanged, setTerminalVisible } = await import("../dist/web/src/client/terminal-visibility.js");
  Object.assign(state, createInitialState(), { uiMode: "basic" });
  state.terminalEntries = [{ id: "main", kind: "main", title: "Jobs", body: "" }, { id: "big", kind: "success", title: "Run", body: "secret-output" }];
  state.activeTerminalIndex = 1;

  applyUIModeTerminalVisibilityIfChanged();
  assert.equal(state.isTerminalVisible, false);
  assert.doesNotMatch(renderTerminalPane(), /secret-output/);

  setTerminalVisible(true);
  applyUIModeTerminalVisibilityIfChanged();
  assert.equal(state.isTerminalVisible, true);
  assert.match(renderTerminalPane(), /secret-output/);

  // Review regression: loading a bundle saved in Advanced reapplies Advanced's choice.
  storage.set("wgsextractGui.advancedJobsPaneExpanded", "false");
  state.uiMode = "advanced";
  applyUIModeTerminalVisibilityIfChanged();
  assert.equal(state.isTerminalVisible, false);
});

test("terminal log direction follows manifest instead of UI locale", () => {
  Object.assign(state, createInitialState(), {
    isTerminalVisible: true,
    manifest: { terminalTextDirection: "ltr" },
    labels: {
      layoutDirection: "rtl",
      terminalCommandOutputLabel: "Command output",
      terminalCopyTextLabel: "Copy terminal text",
      terminalCopiedTextLabel: "Copied!",
      terminalMainTabTitle: "Main",
      terminalCloseTabLabelFormat: "Close %{title}",
    },
  });

  assert.equal(terminalTextDirection(), "ltr");
  assert.match(renderTerminalPane(), /class="terminal-log"[^>]*dir="ltr"/);

  state.manifest = { terminalTextDirection: "rtl" };

  assert.equal(terminalTextDirection(), "rtl");
  assert.match(renderTerminalPane(), /class="terminal-log"[^>]*dir="rtl"/);
});

test("terminal text renders as line-aligned chunks that reproduce the output exactly", async () => {
  const { renderTerminalText } = await import("../dist/web/src/client/terminal-output.js");
  const body = `${"0123456789".repeat(5000)}\n`.repeat(3) + "partial line";

  const html = renderTerminalText({ id: "t", kind: "command", title: "Run", body, truncated: true });
  const spans = [...html.matchAll(/<span class="(terminal-[a-z]+)">([^<]*)<\/span>/g)];

  assert.equal(spans[0][1], "terminal-notice");
  assert.ok(spans.filter(([, kind]) => kind === "terminal-chunk").length > 1);
  assert.ok(spans.filter(([, kind]) => kind === "terminal-chunk").every(([, , text]) => text.endsWith("\n")));
  assert.deepEqual(spans.at(-1).slice(1), ["terminal-tail", "partial line"]);
  assert.equal(spans.slice(1).map(([, , text]) => text).join(""), body);
});

test("streamed terminal output caps scrollback and marks the tab truncated", async () => {
  const { appendTerminalOutput } = await import("../dist/web/src/client/terminal-output.js");
  Object.assign(state, createInitialState(), { labels: { terminalMainTabTitle: "Main" } });
  state.terminalEntries = [{ id: "run", kind: "command", title: "Run", body: "" }];

  for (let index = 0; index < 120; index += 1) {
    appendTerminalOutput("run", `${String(index).padStart(9, "0")}${"x".repeat(9_990)}\n`);
  }

  const [entry] = state.terminalEntries;
  assert.equal(entry.truncated, true);
  assert.ok(entry.body.length <= 1_000_000);
  assert.ok(entry.body.endsWith(`${"000000119"}${"x".repeat(9_990)}\n`));
});

test("#2791 Jobs list renders saved history with ISO string timestamps without throwing", async () => {
  const { renderJobsList } = await import("../dist/web/src/client/jobs-list.js");
  Object.assign(state, createInitialState(), {
    labels: {
      terminalMainTabTitle: "Jobs",
      jobsHistoryLabel: "Run history",
      jobsStatusSucceededLabel: "Succeeded",
    },
    savedJobHistory: [
      {
        id: "iso-job",
        title: "Basic info",
        kind: "success",
        startedAt: "2026-12-17T06:39:28.402Z",
        finishedAt: "2026-12-17T06:39:29.156Z",
        warningCount: 0,
      },
    ],
  });

  const html = renderJobsList({ id: "main", kind: "main", title: "Jobs", body: "", command: "main" });
  assert.match(html, /Basic info/);
  assert.match(html, /2026-12-17T06:39:28\.402Z/);
});

test("#3159 terminal sessions are isolated by bundle and workspace paths", async (t) => {
  const { saveSessionTerminalState, restoreSessionTerminalState } = await import("../dist/web/src/client/terminal.js");
  const entries = new Map();
  t.mock.property(globalThis, "sessionStorage", { getItem: key => entries.get(key), setItem: (key, value) => entries.set(key, value), removeItem: key => entries.delete(key) });
  const reset = (bundleRootPath, usersWorkspacePath) => Object.assign(state, createInitialState(), {
    manifest: { id: "same-bundle", pages: [] }, bundleRootPath, usersWorkspacePath,
  });
  reset("/bundle/a", "/workspace/a");
  state.jobHistory = [{ id: "job-a", kind: "success", title: "Workspace A", body: "private output" }];
  saveSessionTerminalState();
  for (const paths of [["/bundle/b", "/workspace/a"], ["/bundle/a", "/workspace/b"]]) {
    reset(...paths);
    restoreSessionTerminalState();
    assert.deepEqual(state.jobHistory, []);
  }
  reset("/bundle/a", "/workspace/a");
  restoreSessionTerminalState();
  assert.equal(state.jobHistory[0].body, "private output");
  reset("/bundle/a", "/workspace/a");
  entries.clear();
  const legacyKey = "wgsextractGui.sessionTerminal:same-bundle::";
  entries.set(legacyKey, JSON.stringify({ jobHistory: [{ id: "legacy", kind: "success", body: "unknown workspace" }] }));
  restoreSessionTerminalState();
  assert.deepEqual(state.jobHistory, []);
  assert.equal(entries.has(legacyKey), false);
});
