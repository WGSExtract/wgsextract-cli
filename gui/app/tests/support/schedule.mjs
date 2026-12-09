/**
 * Deterministic interleaving harness for async races (#2294).
 *
 * A scenario builds fresh state for one run and returns the operations to race. The code under test
 * reaches its async seams (a fake fetch reply, a fake process exit, a critical section) through
 * `hold(label)`, which parks that step until the explorer releases it; each operation also starts
 * parked at `<name>:start`. The explorer waits until the event loop is idle, releases one parked step,
 * and repeats. It reruns the scenario once per distinct release sequence, so every ordering of the
 * parked steps is covered, with no sleeps and no wall-clock time.
 *
 * With `sameTick`, a choice can also release an ordered pair of steps in one synchronous turn, so
 * their continuations interleave at microtask level (two replies handled in the same callback).
 *
 * Seams must stay in memory: real I/O and real timers are invisible to the idle check. Mock timers
 * (`t.mock.timers`) and drive them from an operation when a timeout is part of the race.
 */

const quietTurnsForIdle = 2;
const pairSeparator = " + ";

/** Waits until a full event-loop turn passes with no new hold, release or settled operation. */
async function waitForIdle(progress) {
  let seen = progress();
  for (let quiet = 0; quiet < quietTurnsForIdle;) {
    await new Promise((resolve) => setImmediate(resolve));
    const now = progress();
    if (now === seen) {
      quiet += 1;
    } else {
      seen = now;
      quiet = 0;
    }
  }
}

function choicesFor(parked, sameTick) {
  const singles = [...parked].sort();
  if (!sameTick) return singles;
  const pairs = singles.flatMap((first) => singles.filter((second) => second !== first)
    .map((second) => `${first}${pairSeparator}${second}`));
  return [...singles, ...pairs];
}

async function runOnce(scenario, forced, sameTick) {
  const parked = new Map();
  const arrivals = new Map();
  let progress = 0;
  const hold = (label) => {
    const count = (arrivals.get(label) ?? 0) + 1;
    arrivals.set(label, count);
    const key = count === 1 ? label : `${label}#${count}`;
    progress += 1;
    return new Promise((resolve) => parked.set(key, resolve));
  };
  const { operations, check } = await scenario({ hold });
  const outcomes = {};
  const running = Object.entries(operations).map(([name, operation]) => hold(`${name}:start`)
    .then(operation)
    .then(
      (value) => { outcomes[name] = { status: "fulfilled", value }; },
      (reason) => { outcomes[name] = { status: "rejected", reason }; },
    )
    .finally(() => { progress += 1; }));

  const trace = [];
  const branches = [];
  for (;;) {
    await waitForIdle(() => progress);
    if (parked.size === 0) break;
    const choices = choicesFor(parked.keys(), sameTick);
    let choice;
    if (trace.length < forced.length) {
      choice = forced[trace.length];
      if (!choices.includes(choice)) {
        throw new Error(`Scenario is not deterministic: replaying [${forced.join(", ")}] found no ${choice} at step ${trace.length} (parked: ${[...parked.keys()].join(", ")}).`);
      }
    } else {
      [choice] = choices;
      branches.push({ step: trace.length, alternatives: choices.slice(1) });
    }
    trace.push(choice);
    for (const key of choice.split(pairSeparator)) {
      const release = parked.get(key);
      parked.delete(key);
      release();
    }
    progress += 1;
  }

  const stuck = Object.keys(operations).filter((name) => !(name in outcomes));
  if (stuck.length) {
    throw new Error(`Schedule [${trace.join(", ")}] failed: Operations never settled with nothing left to release: ${stuck.join(", ")}.`);
  }
  if (check) {
    try {
      await check(outcomes, trace);
    } catch (error) {
      throw new Error(`Schedule [${trace.join(", ")}] failed: ${error?.message ?? error}`, { cause: error });
    }
  } else {
    const rejected = Object.entries(outcomes).filter(([, outcome]) => outcome.status === "rejected");
    if (rejected.length) {
      const summary = rejected
        .map(([name, { reason }]) => `${name} rejected: ${reason?.message || String(reason)}`)
        .join("; ");
      const cause = rejected.length === 1
        ? rejected[0][1].reason
        : new AggregateError(rejected.map(([, { reason }]) => reason), summary);
      throw new Error(`Schedule [${trace.join(", ")}] failed: ${summary}`, { cause });
    }
  }
  // Settled operations' promises are already done; this only keeps rejections observed.
  await Promise.all(running);
  return { trace, branches };
}

/**
 * Runs `scenario` once per distinct ordering of its parked steps (depth-first) and calls its `check`
 * after each run. When `check` is omitted, any rejected operation fails the schedule; scenarios that
 * expect rejections must supply a `check` to inspect `outcomes`. Returns the number of schedules
 * explored; throws on the first failing schedule, naming its release sequence, or when the scenario
 * would need more than `maxSchedules` runs.
 */
export async function exploreSchedules(scenario, { sameTick = false, maxSchedules = 2_000 } = {}) {
  const pending = [[]];
  let explored = 0;
  while (pending.length > 0) {
    const forced = pending.pop();
    explored += 1;
    if (explored > maxSchedules) {
      throw new Error(`More than ${maxSchedules} schedules; hold fewer steps or race fewer operations.`);
    }
    const { trace, branches } = await runOnce(scenario, forced, sameTick);
    for (const { step, alternatives } of branches) {
      for (const alternative of alternatives) {
        pending.push([...trace.slice(0, step), alternative]);
      }
    }
  }
  return explored;
}
