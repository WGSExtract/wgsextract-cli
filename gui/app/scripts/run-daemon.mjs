#!/usr/bin/env node
import { spawn } from "node:child_process";
import { defaultDesktopAssetArgs, ensureWgsextractd } from "./wgsextractd-bin.mjs";

const subcommands = new Set(["validate-bundle", "uninstall-bundle", "test-bundle", "probe-dataless", "sniff"]);
const argv = process.argv.slice(2);
const isSubcommand = argv.length > 0 && subcommands.has(argv[0]);
const binary = ensureWgsextractd();

const finalArgs = isSubcommand
  ? argv
  : [
      "--native-jobs",
      "--native-library",
      "--viewer-files",
      "--allow-destructive",
      ...defaultDesktopAssetArgs(),
      ...argv,
    ];

const child = spawn(binary, finalArgs, { stdio: "inherit" });
const forwardSignal = (signal) => child.kill(signal);
process.on("SIGINT", forwardSignal);
process.on("SIGTERM", forwardSignal);
child.on("error", (error) => {
  console.error(`Could not launch wgsextractd: ${error.message}`);
  process.exit(1);
});
child.on("exit", (code, signal) => {
  process.off("SIGINT", forwardSignal);
  process.off("SIGTERM", forwardSignal);
  if (signal) {
    process.kill(process.pid, signal);
    return;
  }
  process.exit(code ?? 1);
});
