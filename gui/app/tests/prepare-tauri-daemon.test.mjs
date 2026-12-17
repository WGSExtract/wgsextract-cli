import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  resolveTauriDaemonTarget,
  rustTargetTripleFor,
  sidecarBinaryName,
} from "../scripts/prepare-tauri-daemon.mjs";

const testsDir = path.dirname(fileURLToPath(import.meta.url));
const tauriConfPath = path.resolve(testsDir, "../web/packagers/tauri/tauri.conf.json");

test("tauri.conf.json packages wgsextractd as a Tauri v2 externalBin sidecar, not an unsigned resource", () => {
  const conf = JSON.parse(readFileSync(tauriConfPath, "utf8"));
  assert.deepEqual(conf.bundle?.externalBin, ["binaries/wgsextractd"]);
  assert.equal(Object.hasOwn(conf.bundle?.resources ?? {}, "resources/daemon"), false);
});

test("prepare-tauri-daemon resolves platform/arch shorthands and Rust target triples to sidecar filenames", () => {
  const cases = [
    ["darwin-x64", "darwin", "x64", "x86_64-apple-darwin", "wgsextractd-x86_64-apple-darwin"],
    ["darwin-arm64", "darwin", "arm64", "aarch64-apple-darwin", "wgsextractd-aarch64-apple-darwin"],
    ["linux-x64", "linux", "x64", "x86_64-unknown-linux-gnu", "wgsextractd-x86_64-unknown-linux-gnu"],
    ["linux-arm64", "linux", "arm64", "aarch64-unknown-linux-gnu", "wgsextractd-aarch64-unknown-linux-gnu"],
    ["win32-x64", "win32", "x64", "x86_64-pc-windows-msvc", "wgsextractd-x86_64-pc-windows-msvc.exe"],
    ["win32-arm64", "win32", "arm64", "aarch64-pc-windows-msvc", "wgsextractd-aarch64-pc-windows-msvc.exe"],
  ];

  for (const [shortTarget, platform, arch, triple, expectedFile] of cases) {
    assert.equal(rustTargetTripleFor(platform, arch), triple);
    const fromShort = resolveTauriDaemonTarget(["--target", shortTarget]);
    assert.deepEqual(fromShort, { platform, arch, targetTriple: triple });
    assert.equal(sidecarBinaryName(fromShort.targetTriple, fromShort.platform), expectedFile);

    const fromTriple = resolveTauriDaemonTarget(["--target", triple]);
    assert.deepEqual(fromTriple, { platform, arch, targetTriple: triple });
    assert.equal(sidecarBinaryName(fromTriple.targetTriple, fromTriple.platform), expectedFile);
  }
});

test("prepare-tauri-daemon uses rustc host triple when --target is omitted and falls back to Node host", () => {
  const fromRustc = resolveTauriDaemonTarget([], {
    platform: "darwin",
    arch: "arm64",
    rustHostTriple: () => "x86_64-apple-darwin",
  });
  assert.deepEqual(fromRustc, {
    platform: "darwin",
    arch: "x64",
    targetTriple: "x86_64-apple-darwin",
  });

  const fromFallback = resolveTauriDaemonTarget([], {
    platform: "win32",
    arch: "x64",
    rustHostTriple: () => null,
  });
  assert.deepEqual(fromFallback, {
    platform: "win32",
    arch: "x64",
    targetTriple: "x86_64-pc-windows-msvc",
  });
});

test("prepare-tauri-daemon rejects invalid --target arguments", () => {
  assert.throws(() => resolveTauriDaemonTarget(["--target"]), /--target must be/);
  assert.throws(() => resolveTauriDaemonTarget(["--target", "freebsd-x64"]), /--target must be/);
});
