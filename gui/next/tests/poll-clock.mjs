/** Keep real I/O waits from extending a poll's fake-time deadline. */
export async function withPausedPollClock(page, maxBudgetMs, run) {
  // pauseAt needs a future target. Charge that advance to the same budget,
  // rather than racing a pause at a Date.now() value already in the past.
  const pauseAdvanceMs = Math.min(1_000, maxBudgetMs);
  const target = await page.evaluate((advance) => Date.now() + advance, pauseAdvanceMs);
  try {
    await page.clock.pauseAt(target);
    return await run(pauseAdvanceMs);
  } finally {
    await page.clock.resume();
  }
}
