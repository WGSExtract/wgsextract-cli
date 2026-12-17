#!/usr/bin/env node
import { cpSync, existsSync, mkdirSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { appRoot, buildWgsextractd, daemonBinaryName } from "./wgsextractd-bin.mjs";

function targetPlatformArch(argv) {
  const index = argv.indexOf("--target");
  if (index < 0) {
    return [os.platform(), os.arch()];
  }
  const match = /^(darwin|linux|win32)-(arm64|x64)$/.exec(argv[index + 1] ?? "");
  if (!match) {
    throw new Error(`--target must be <darwin|linux|win32>-<arm64|x64>, got ${argv[index + 1] ?? "nothing"}`);
  }
  return [match[1], match[2]];
}

const [platform, arch] = targetPlatformArch(process.argv.slice(2));
const resourcesDir = path.join(appRoot, "web", "packagers", "tauri", "resources", "daemon");
const outputPath = path.join(resourcesDir, daemonBinaryName(platform));

rmSync(resourcesDir, { recursive: true, force: true });
mkdirSync(resourcesDir, { recursive: true });

const override = process.env.WGSEXTRACTD_BIN?.trim();
if (override && platform === os.platform() && arch === os.arch()) {
  const resolved = path.resolve(override);
  if (!existsSync(resolved)) {
    throw new Error(`WGSEXTRACTD_BIN does not exist: ${resolved}`);
  }
  cpSync(resolved, outputPath);
  console.log(`Staged prebuilt Tauri wgsextractd binary: ${outputPath}`);
} else {
  console.log(`Building Tauri wgsextractd binary for ${platform}-${arch}...`);
  buildWgsextractd(outputPath, { platform, arch, release: true });
  console.log(`Prepared Tauri wgsextractd binary: ${outputPath}`);
}
