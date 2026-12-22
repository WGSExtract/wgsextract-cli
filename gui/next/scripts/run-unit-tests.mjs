import { spawn } from "node:child_process";
import { testConcurrencyArgs } from "../../app/scripts/test-workers.mjs";

const child = spawn(
  process.execPath,
  [
    "--disable-warning=ExperimentalWarning",
    "--experimental-strip-types",
    "--import",
    "./tests/use-catalogues.mjs",
    "--test",
    "--test-timeout=120000",
    ...testConcurrencyArgs(process.argv.slice(2)),
    "tests/*.test.*",
  ],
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
