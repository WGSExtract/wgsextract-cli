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

export function extractCliTarget(argv) {
  const end = argv.indexOf("--");
  const limit = end === -1 ? argv.length : end;
  let found = null;
  for (let i = 0; i < limit; i += 1) {
    const arg = argv[i];
    if (arg === "--target") {
      const next = argv[i + 1];
      if (i + 1 >= limit || !next || next.startsWith("-")) {
        throw new Error(
          `--target must be <darwin|linux|win32>-<arm64|x64> or a Rust target triple, got ${next || "nothing"}`
        );
      }
      found = next;
      i += 1;
    } else if (arg.startsWith("--target=")) {
      const val = arg.slice("--target=".length);
      if (!val) {
        throw new Error(
          "--target must be <darwin|linux|win32>-<arm64|x64> or a Rust target triple, got nothing"
        );
      }
      found = val;
    }
  }
  return found;
}

function parseTargetSpec(raw, sourceLabel = "--target") {
  const trimmed = String(raw ?? "").trim();
  const shortMatch = /^(darwin|linux|win32)-(arm64|x64)$/.exec(trimmed);
  if (shortMatch) {
    const [, targetPlatform, targetArch] = shortMatch;
    return {
      platform: targetPlatform,
      arch: targetArch,
      targetTriple: rustTargetTripleFor(targetPlatform, targetArch),
    };
  }
  if (/^(x86_64|aarch64)-[a-z0-9_]+-[a-z0-9_]+(?:-[a-z0-9_]+)?$/.test(trimmed)) {
    const [targetPlatform, targetArch] = platformArchFromTriple(trimmed);
    return { platform: targetPlatform, arch: targetArch, targetTriple: trimmed };
  }
  throw new Error(
    `${sourceLabel} must be <darwin|linux|win32>-<arm64|x64> or a Rust target triple, got ${trimmed || "nothing"}`
  );
}

export function resolveExplicitTauriTarget(argv, env = process.env) {
  const cliRaw = extractCliTarget(argv);
  if (cliRaw !== null) {
    return parseTargetSpec(cliRaw, "--target");
  }
  const envRaw = env?.TAURI_TARGET?.trim();
  if (envRaw) {
    return parseTargetSpec(envRaw, "TAURI_TARGET");
  }
  return null;
}

export function withTauriTargetArg(argv, targetTriple) {
  if (!targetTriple) {
    return [...argv];
  }
  const end = argv.indexOf("--");
  const tauriArgs = end === -1 ? argv : argv.slice(0, end);
  const launchArgs = end === -1 ? [] : argv.slice(end);
  const filtered = [];
  for (let i = 0; i < tauriArgs.length; i += 1) {
    const arg = tauriArgs[i];
    if (arg === "--target") {
      i += 1;
      continue;
    }
    if (arg.startsWith("--target=")) {
      continue;
    }
    filtered.push(arg);
  }
  return [...filtered, "--target", targetTriple, ...launchArgs];
}

export function resolveTauriDaemonTarget(
  argv,
  {
    platform = os.platform(),
    arch = os.arch(),
    rustHostTriple = detectRustHostTriple,
    env = process.env,
  } = {},
) {
  const explicit = resolveExplicitTauriTarget(argv, env);
  if (explicit) {
    return explicit;
  }
  const hostTriple = typeof rustHostTriple === "function" ? rustHostTriple() : rustHostTriple;
  if (hostTriple) {
    const [resolvedPlatform, resolvedArch] = platformArchFromTriple(hostTriple);
    return { platform: resolvedPlatform, arch: resolvedArch, targetTriple: hostTriple };
  }
  return { platform, arch, targetTriple: rustTargetTripleFor(platform, arch) };
}

export function sidecarBinaryName(targetTriple, platform) {
  const ext = platform === "win32" || targetTriple.includes("-windows-") ? ".exe" : "";
  return `wgsextractd-${targetTriple}${ext}`;
}

export function prepareTauriDaemon({
  argv = process.argv.slice(2),
  env = process.env,
  platform = os.platform(),
  arch = os.arch(),
  rustHostTriple = detectRustHostTriple,
  tauriRoot = path.join(appRoot, "web", "packagers", "tauri"),
  buildDaemon = buildWgsextractd,
} = {}) {
  const target = resolveTauriDaemonTarget(argv, { platform, arch, rustHostTriple, env });
  const binariesDir = path.join(tauriRoot, "binaries");
  const legacyResourcesDaemonDir = path.join(tauriRoot, "resources", "daemon");
  const outputPath = path.join(binariesDir, sidecarBinaryName(target.targetTriple, target.platform));

  rmSync(binariesDir, { recursive: true, force: true });
  rmSync(legacyResourcesDaemonDir, { recursive: true, force: true });
  mkdirSync(binariesDir, { recursive: true });

  const override = env?.WGSEXTRACTD_BIN?.trim();
  if (override && target.platform === platform && target.arch === arch) {
    const resolved = path.resolve(override);
    if (!existsSync(resolved)) {
      throw new Error(`WGSEXTRACTD_BIN does not exist: ${resolved}`);
    }
    cpSync(resolved, outputPath);
    console.log(`Staged prebuilt Tauri wgsextractd sidecar: ${outputPath}`);
  } else {
    console.log(`Building Tauri wgsextractd sidecar for ${target.platform}-${target.arch} (${target.targetTriple})...`);
    buildDaemon(outputPath, { platform: target.platform, arch: target.arch, release: true });
    console.log(`Prepared Tauri wgsextractd sidecar: ${outputPath}`);
  }
  return { ...target, outputPath };
}

function isMainModule() {
  return Boolean(process.argv[1]) && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
}

if (isMainModule()) {
  prepareTauriDaemon();
}
