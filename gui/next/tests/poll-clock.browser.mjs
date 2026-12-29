import assert from "node:assert/strict";
import test from "node:test";
import { launchBrowser } from "./browser.mjs";
import { advancePoll } from "./poll-clock.mjs";

test("#2294: advancePoll stops fake time while a routed poll awaits server delivery", async (t) => {
  const browser = await launchBrowser(t);
  const page = await browser.newPage();
  const origin = "http://poll-clock.test";
  const endpoint = `${origin}/poll`;
  const gate = Promise.withResolvers();
  t.after(gate.resolve);
  let reads = 0;
  let sent = false;
  await page.route(`${origin}/`, (route) =>
    route.fulfill({ contentType: "text/html", body: "<main>Poll fixture</main>" })
  );
  await page.route(endpoint, async (route) => {
    await gate.promise;
    reads += 1;
    await route.fulfill({ json: { reads } });
  });
  await page.goto(`${origin}/`);
  await page.clock.install();
  page.on("request", (request) => {
    if (request.url() === endpoint) sent = true;
  });
  const fastForward = page.clock.fastForward.bind(page.clock);
  page.clock.fastForward = async (step) => {
    assert.ok(!sent || reads > 0, "Advanced fake time while server delivery was pending");
    await fastForward(step);
  };
  // Deliver only once the helper starts waiting for real I/O, not on a timer.
  const waitForResponse = page.waitForResponse.bind(page);
  page.waitForResponse = (...args) => {
    const response = waitForResponse(...args);
    gate.resolve();
    return response;
  };
  await page.evaluate(() => {
    globalThis.setTimeout(() => void globalThis.fetch("/poll"), 3_000);
  });
  await advancePoll(page, () => reads, endpoint, 3_000);
  assert.equal(reads, 1);
});
