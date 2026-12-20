/** Keep real I/O waits from extending a poll's fake-time deadline. */
export async function withPausedPollClock(page, maxBudgetMs, run) {
  // A future target narrows the race to a stall longer than pauseAdvanceMs.
  // Retry only a stale target, charging elapsed time and the pause advance
  // against the original budget, including after a retry.
  const pauseAdvanceMs = Math.min(1_000, maxBudgetMs);
  const start = await page.evaluate(() => Date.now());
  let now = start;
  try {
    for (let retries = 0; ; retries += 1) {
      const target = Math.min(now + pauseAdvanceMs, start + maxBudgetMs);
      try {
        await page.clock.pauseAt(target);
      } catch (error) {
        if (!/(?:^|: )Cannot fast-forward to the past$/.test(String(error)) || retries === 3) throw error;
        now = await page.evaluate(() => Date.now());
        if (now >= start + maxBudgetMs) throw error;
        continue;
      }
      return await run(target - start);
    }
  } finally {
    await page.clock.resume();
  }
}
