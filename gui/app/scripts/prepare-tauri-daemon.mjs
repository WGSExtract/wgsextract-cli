#!/usr/bin/env node
import { execFileSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { appRoot, buildWgsextractd } from "./wgsextractd-bin.mjs";

const PLATFORM_ARCH_TO_TRIPLE = {
  "darwin-arm64": "aarch64-apple-darwin",
  "darwin-x64": "x86_64-apple-darwin",
  "linux-x64": "x86_64-unknown-linux-gnu",
  "linux-arm64": "aarch64-unknown-linux-gnu",
  "win32-x64": "x86_64-pc-windows-msvc",
  "win32-arm64": "aarch64-pc-windows-msvc",
};

const TRIPLE_TO_PLATFORM_ARCH = Object.fromEntries(
  Object.entries(PLATFORM_ARCH_TO_TRIPLE).map(([key, triple]) => [triple, key.split("-")])
);

export function rustTargetTripleFor(platform, arch) {
  const triple = PLATFORM_ARCH_TO_TRIPLE[`${platform}-${arch}`];
  if (!triple) {
    throw new Error(`Unsupported Tauri daemon target: ${platform}-${arch}`);
  }
  return triple;
}

export function platformArchFromTriple(triple) {
  const direct = TRIPLE_TO_PLATFORM_ARCH[triple];
  if (direct) {
    return direct;
  }
  const arch = triple.startsWith("aarch64-") ? "arm64" : triple.startsWith("x86_64-") ? "x64" : null;
  const platform = triple.includes("-apple-darwin")
    ? "darwin"
    : triple.includes("-windows-")
      ? "win32"
      : triple.includes("-linux-")
        ? "linux"
        : null;
  if (!platform || !arch) {
    throw new Error(`Unsupported Rust target triple for Tauri daemon: ${triple}`);
  }
  return [platform, arch];
}

export function detectRustHostTriple() {
  try {
    const out = execFileSync("rustc", ["-vV"], { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] });
    const match = /^host:\s*(\S+)/m.exec(out);
    if (match?.[1]) {
      return match[1];
    }
  } catch {
    // Fall back to Node platform/arch mapping when rustc is not on PATH.
  }
  return null;
}

export function resolveTauriDaemonTarget(
  argv,
  {
    platform = os.platform(),
    arch = os.arch(),
    rustHostTriple = detectRustHostTriple,
  } = {},
) {
  const index = argv.indexOf("--target");
  if (index < 0) {
    const hostTriple = typeof rustHostTriple === "function" ? rustHostTriple() : rustHostTriple;
    if (hostTriple) {
      const [resolvedPlatform, resolvedArch] = platformArchFromTriple(hostTriple);
      return { platform: resolvedPlatform, arch: resolvedArch, targetTriple: hostTriple };
    }
    return { platform, arch, targetTriple: rustTargetTripleFor(platform, arch) };
  }
  const raw = argv[index + 1] ?? "";
  const shortMatch = /^(darwin|linux|win32)-(arm64|x64)$/.exec(raw);
  if (shortMatch) {
    const [, targetPlatform, targetArch] = shortMatch;
    return {
      platform: targetPlatform,
      arch: targetArch,
      targetTriple: rustTargetTripleFor(targetPlatform, targetArch),
    };
  }
  if (/^(x86_64|aarch64)-[a-z0-9_]+-[a-z0-9_]+(?:-[a-z0-9_]+)?$/.test(raw)) {
    const [targetPlatform, targetArch] = platformArchFromTriple(raw);
    return { platform: targetPlatform, arch: targetArch, targetTriple: raw };
  }
  throw new Error(
    `--target must be <darwin|linux|win32>-<arm64|x64> or a Rust target triple, got ${raw || "nothing"}`
  );
}

export function sidecarBinaryName(targetTriple, platform) {
  const ext = platform === "win32" || targetTriple.includes("-windows-") ? ".exe" : "";
  return `wgsextractd-${targetTriple}${ext}`;
}

function isMainModule() {
  return Boolean(process.argv[1]) && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
}

if (isMainModule()) {
  const { platform, arch, targetTriple } = resolveTauriDaemonTarget(process.argv.slice(2));
  const tauriRoot = path.join(appRoot, "web", "packagers", "tauri");
  const binariesDir = path.join(tauriRoot, "binaries");
  const legacyResourcesDaemonDir = path.join(tauriRoot, "resources", "daemon");
  const outputPath = path.join(binariesDir, sidecarBinaryName(targetTriple, platform));

  rmSync(binariesDir, { recursive: true, force: true });
  rmSync(legacyResourcesDaemonDir, { recursive: true, force: true });
  mkdirSync(binariesDir, { recursive: true });

  const override = process.env.WGSEXTRACTD_BIN?.trim();
  if (override && platform === os.platform() && arch === os.arch()) {
    const resolved = path.resolve(override);
    if (!existsSync(resolved)) {
      throw new Error(`WGSEXTRACTD_BIN does not exist: ${resolved}`);
    }
    cpSync(resolved, outputPath);
    console.log(`Staged prebuilt Tauri wgsextractd sidecar: ${outputPath}`);
  } else {
    console.log(`Building Tauri wgsextractd sidecar for ${platform}-${arch} (${targetTriple})...`);
    buildWgsextractd(outputPath, { platform, arch, release: true });
    console.log(`Prepared Tauri wgsextractd sidecar: ${outputPath}`);
  }
}
