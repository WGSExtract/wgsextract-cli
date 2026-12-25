import { spawn } from "node:child_process";
import testRuntime from "../../app/scripts/node-test-runtime.json" with { type: "json" };
import { testConcurrencyArgs } from "../../app/scripts/test-workers.mjs";

const child = spawn(
  process.execPath,
  [...testRuntime.nextUnitArgs, ...testConcurrencyArgs(process.argv.slice(2)), "tests/*.test.*"],
  { stdio: "inherit" }
);
const forwards = new Map(["SIGINT", "SIGTERM"].map((signal) => [signal, () => child.kill(signal)]));
for (const [signal, forward] of forwards) process.on(signal, forward);
child.on("error", (error) => {
  console.error(error);
  process.exitCode = 1;
});
child.on("exit", (code, signal) => {
  for (const [name, forward] of forwards) process.off(name, forward);
  if (signal) process.kill(process.pid, signal);
  else process.exitCode = code ?? 1;
});
