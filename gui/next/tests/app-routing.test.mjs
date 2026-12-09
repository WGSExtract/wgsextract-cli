import assert from "node:assert/strict";
import test from "node:test";
import { exploreSchedules } from "../../app/tests/support/schedule.mjs";
import { createStateSaver } from "../src/app-routing.ts";

test("#2187: createStateSaver binds queued theme choices to the generation at selection time", async (t) => {
  globalThis.window = { __GFC_API_TOKEN__: "test-api-token" };
  t.after(() => delete globalThis.window);
  let fetch;
  t.mock.method(globalThis, "fetch", (...args) => fetch(...args));

  await exploreSchedules(({ hold }) => {
    let generation = 1;
    const selectTheme = createStateSaver(false, () => generation, t.signal);
    const requested = new Map();
    const selected = new Map();
    const requestedBeforeLightReply = [];
    let lightReplyReleased = false;
    const choose = (theme) => {
      selected.set(theme, generation);
      selectTheme({ colorTheme: theme });
    };
    fetch = async (url, { body }) => {
      assert.equal(url, "/api/state/save");
      const {
        bundleGeneration,
        state: { colorTheme },
      } = JSON.parse(body);
      requested.set(colorTheme, bundleGeneration);
      if (!lightReplyReleased) requestedBeforeLightReply.push(colorTheme);
      if (colorTheme === "light") {
        await hold("light:reply");
        lightReplyReleased = true;
      }
      return bundleGeneration === generation
        ? globalThis.Response.json({})
        : globalThis.Response.json({}, { status: 412 });
    };
    choose("light");
    return {
      operations: {
        chooseDark: () => choose("dark"),
        refreshSettings: () => {
          generation = 2;
        },
      },
      check() {
        assert.deepEqual(requestedBeforeLightReply, ["light"], "dark must wait for the light reply");
        assert.deepEqual(requested, selected);
      },
    };
  });
});
