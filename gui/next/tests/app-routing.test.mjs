import assert from "node:assert/strict";
import test from "node:test";
import { exploreSchedules } from "../../app/tests/support/schedule.mjs";
import { createStateSaver } from "../src/app-routing.ts";
import { invalidateDesktopManifest, readDesktopManifest } from "../src/desktop-api.ts";
import { saveDesktopState, saveUIPreference } from "../src/settings/api.ts";

test("#2187: createStateSaver binds queued theme and linkNames choices to selection-time generation across 412/500 errors", async (t) => {
  globalThis.window = { __GFC_API_TOKEN__: "test-api-token" };
  globalThis.document = { querySelector: () => null };
  globalThis.location = new URL("http://127.0.0.1:4173/");
  t.after(() => {
    delete globalThis.window;
    delete globalThis.document;
    delete globalThis.location;
    invalidateDesktopManifest();
  });
  let fetch;
  t.mock.method(globalThis, "fetch", (...args) => fetch(...args));

  const schedules = await exploreSchedules(({ hold }) => {
    let generation = 1;
    const persistState = createStateSaver(false, () => generation, t.signal);
    const requested = [];
    const selected = [];
    let inFlight = 0;
    let maxInFlight = 0;
    let lightReplyReleased = false;
    const requestedBeforeLightReply = [];
    const choose = (key, patch) => {
      selected.push([key, generation]);
      persistState(patch);
    };
    fetch = async (input, { body }) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.pathname : input.url;
      assert.equal(url, "/api/state/save");
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      try {
        const { bundleGeneration, state } = JSON.parse(body);
        const key = "colorTheme" in state ? `theme:${state.colorTheme}` : `links:${state.useNamesInLinks}`;
        requested.push([key, bundleGeneration]);
        if (!lightReplyReleased) requestedBeforeLightReply.push(key);
        if (key === "theme:light") {
          await hold("light:reply");
          lightReplyReleased = true;
        } else if (key === "links:true") {
          await hold("links:reply");
          // Transient 500 must not poison subsequent saves in the queue.
          return globalThis.Response.json({ error: "transient" }, { status: 500 });
        }
        return bundleGeneration === generation
          ? globalThis.Response.json({})
          : globalThis.Response.json({}, { status: 412 });
      } finally {
        inFlight -= 1;
      }
    };
    choose("theme:light", { colorTheme: "light" });
    return {
      operations: {
        chooseLinkNames: () => choose("links:true", { useNamesInLinks: true }),
        chooseDark: () => choose("theme:dark", { colorTheme: "dark" }),
        refreshSettings: () => {
          generation = 2;
        },
      },
      check() {
        assert.equal(maxInFlight, 1, "state saves must stay strictly serialized");
        assert.deepEqual(requestedBeforeLightReply, ["theme:light"], "queued saves must wait for light reply");
        assert.deepEqual(requested, selected, "every save must carry its selection-time generation in FIFO order");
      },
    };
  });
  assert.ok(schedules > 1);
});

test("#2256: saveDesktopState invalidates cached readDesktopManifest and saveUIPreference serializes across failures", async (t) => {
  globalThis.window = { __GFC_API_TOKEN__: "test-api-token" };
  globalThis.document = { querySelector: () => null };
  globalThis.location = new URL("http://127.0.0.1:4173/");
  t.after(() => {
    delete globalThis.window;
    delete globalThis.document;
    delete globalThis.location;
    invalidateDesktopManifest();
  });
  let fetch;
  t.mock.method(globalThis, "fetch", (...args) => fetch(...args));

  // Manifest invalidation on 200 and 412 across all interleavings of read1, save, read2.
  for (const saveStatus of [200, 412]) {
    const schedules = await exploreSchedules(({ hold }) => {
      invalidateDesktopManifest();
      let manifestCalls = 0;
      let serverGen = 1;
      fetch = async (input) => {
        const url = typeof input === "string" ? input : input instanceof URL ? input.pathname : input.url;
        if (url.endsWith("/api/manifest")) {
          const call = ++manifestCalls;
          const snapshotGen = serverGen;
          await hold(`manifest:${call}`);
          return globalThis.Response.json({ bundleGeneration: snapshotGen });
        }
        assert.equal(url, "/api/state/save");
        await hold("save:reply");
        serverGen = 2;
        return globalThis.Response.json({}, { status: saveStatus });
      };
      return {
        operations: {
          read1: () => readDesktopManifest(t.signal),
          save: () => saveDesktopState({ colorTheme: "dark" }, 1, t.signal),
          read2: () => readDesktopManifest(t.signal),
        },
        check(outcomes, trace) {
          assert.equal(outcomes.read1.status, "fulfilled");
          assert.equal(outcomes.read2.status, "fulfilled");
          assert.equal(outcomes.save.status, saveStatus === 200 ? "fulfilled" : "rejected");
          const saveDoneBeforeRead2 = trace.indexOf("save:reply") < trace.indexOf("read2:start");
          if (saveDoneBeforeRead2) {
            assert.equal(
              outcomes.read2.value.bundleGeneration,
              2,
              "readDesktopManifest after save invalidation must fetch fresh generation"
            );
          }
        },
      };
    });
    assert.ok(schedules > 1);
  }

  // saveUIPreference serializes concurrent toggles even when the first write rejects.
  const uiSchedules = await exploreSchedules(({ hold }) => {
    const sent = [];
    let inFlight = 0;
    let maxInFlight = 0;
    fetch = async (input, { body }) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.pathname : input.url;
      assert.equal(url, "/api/ui-preference");
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      try {
        const { ui } = JSON.parse(body);
        sent.push(ui);
        await hold(`ui:${sent.length}`);
        return sent.length === 1
          ? globalThis.Response.json({ error: "busy" }, { status: 500 })
          : globalThis.Response.json({});
      } finally {
        inFlight -= 1;
      }
    };
    return {
      operations: {
        first: () => saveUIPreference("classic"),
        second: () => saveUIPreference("next"),
        third: () => saveUIPreference("classic"),
      },
      check(outcomes) {
        assert.equal(maxInFlight, 1, "ui-preference writes must stay serialized");
        assert.equal(sent.length, 3);
        const rejected = Object.values(outcomes).filter((outcome) => outcome.status === "rejected");
        const fulfilled = Object.values(outcomes).filter((outcome) => outcome.status === "fulfilled");
        assert.equal(rejected.length, 1);
        assert.equal(fulfilled.length, 2);
      },
    };
  });
  assert.ok(uiSchedules > 1);
});
