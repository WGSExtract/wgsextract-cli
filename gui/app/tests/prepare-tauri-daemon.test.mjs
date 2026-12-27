import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  prepareTauriDaemon,
  resolveExplicitTauriTarget,
  resolveTauriDaemonTarget,
  rustTargetTripleFor,
  sidecarBinaryName,
  withTauriTargetArg,
} from "../scripts/prepare-tauri-daemon.mjs";
import { main as runTauriMain } from "../scripts/run-tauri.mjs";
import { main as tauriBuildDistMain } from "../scripts/tauri-build-dist.mjs";

const testsDir = path.dirname(fileURLToPath(import.meta.url));
const appRoot = path.resolve(testsDir, "..");
const packageJsonPath = path.join(appRoot, "package.json");
const tauriConfPath = path.resolve(testsDir, "../web/packagers/tauri/tauri.conf.json");

test("tauri.conf.json packages wgsextractd as a Tauri v2 externalBin sidecar, not an unsigned resource", () => {
  const conf = JSON.parse(readFileSync(tauriConfPath, "utf8"));
  assert.deepEqual(conf.bundle?.externalBin, ["binaries/wgsextractd"]);
  assert.equal(Object.hasOwn(conf.bundle?.resources ?? {}, "resources/daemon"), false);
});

test("package.json lets tauri-build-dist and run-tauri own target-aware daemon preparation", () => {
  const pkg = JSON.parse(readFileSync(packageJsonPath, "utf8"));
  for (const scriptName of ["tauri:build", "tauri:dist", "tauri:dev"]) {
    assert.equal(
      pkg.scripts[scriptName].includes("tauri:prepare-daemon"),
      false,
      `${scriptName} must not run unparameterized tauri:prepare-daemon before forwarding --target`
    );
  }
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
    const fromShort = resolveTauriDaemonTarget(["--target", shortTarget], { env: {} });
    assert.deepEqual(fromShort, { platform, arch, targetTriple: triple });
    assert.equal(sidecarBinaryName(fromShort.targetTriple, fromShort.platform), expectedFile);

    const fromTriple = resolveTauriDaemonTarget(["--target", triple], { env: {} });
    assert.deepEqual(fromTriple, { platform, arch, targetTriple: triple });
    assert.equal(sidecarBinaryName(fromTriple.targetTriple, fromTriple.platform), expectedFile);

    const fromEquals = resolveTauriDaemonTarget([`--target=${triple}`], { env: {} });
    assert.deepEqual(fromEquals, { platform, arch, targetTriple: triple });

    const fromEnv = resolveTauriDaemonTarget([], { env: { TAURI_TARGET: triple } });
    assert.deepEqual(fromEnv, { platform, arch, targetTriple: triple });
  }
});

test("prepare-tauri-daemon uses rustc host triple when --target and TAURI_TARGET are omitted and falls back to Node host", () => {
  const fromRustc = resolveTauriDaemonTarget([], {
    platform: "darwin",
    arch: "arm64",
    rustHostTriple: () => "x86_64-apple-darwin",
    env: {},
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
    env: {},
  });
  assert.deepEqual(fromFallback, {
    platform: "win32",
    arch: "x64",
    targetTriple: "x86_64-pc-windows-msvc",
  });
});

test("prepare-tauri-daemon rejects invalid --target and TAURI_TARGET values", () => {
  assert.throws(() => resolveTauriDaemonTarget(["--target"], { env: {} }), /--target must be/);
  assert.throws(() => resolveTauriDaemonTarget(["--target="], { env: {} }), /--target must be/);
  assert.throws(() => resolveTauriDaemonTarget(["--target", "--debug"], { env: {} }), /--target must be/);
  assert.throws(() => resolveTauriDaemonTarget(["--target", "freebsd-x64"], { env: {} }), /--target must be/);
  assert.throws(() => resolveTauriDaemonTarget([], { env: { TAURI_TARGET: "freebsd-x64" } }), /TAURI_TARGET must be/);
  assert.equal(resolveExplicitTauriTarget(["--", "--target", "freebsd-x64"], {}), null);
  assert.deepEqual(
    withTauriTargetArg(["build", "--target=darwin-x64", "--", "--ui", "next"], "x86_64-apple-darwin"),
    ["build", "--target", "x86_64-apple-darwin", "--", "--ui", "next"]
  );
});

test("#2977: Tauri builds fit Cargo jobs to the lease unless explicitly overridden", async (t) => {
  const configHome = mkdtempSync(path.join(os.tmpdir(), "wgse-cargo-jobs-"));
  t.after(() => rmSync(configHome, { recursive: true, force: true }));
  const emptyHome = path.join(configHome, "empty");
  mkdirSync(emptyHome);
  writeFileSync(path.join(configHome, "config.toml"), "[build]\njobs = 2\n");
  const lease = {
    CARGO_HOME: emptyHome,
    COMPUTE_LEASE_CORES: "18",
    COMPUTE_LEASE_MEM: "2048",
    TAURI_DAEMON_PREPARED_TARGET: "aarch64-unknown-linux-gnu",
  };
  for (const [overrides, expected] of [
    [{}, "1"],
    [{ CARGO_BUILD_JOBS: lease.COMPUTE_LEASE_CORES }, "1"],
    [{ CARGO_BUILD_JOBS: "2" }, "2"],
    [{ CARGO_HOME: configHome, CARGO_BUILD_JOBS: lease.COMPUTE_LEASE_CORES }, undefined],
    [{ MAKEFLAGS: "--jobserver-auth=fifo:jobs" }, undefined],
  ]) {
    let cargoJobs;
    await runTauriMain(["build", "--no-bundle"], "linux", {
      arch: "arm64",
      rustHostTriple: () => lease.TAURI_DAEMON_PREPARED_TARGET,
      env: { ...lease, ...overrides },
      prepareBranding: async () => {},
      cleanupBranding: async () => {},
      runCommand: async (_command, _args, { env }) => {
        cargoJobs = env.CARGO_BUILD_JOBS;
      },
    });
    assert.equal(cargoJobs, expected);
  }
});

test("#3112: Tauri builds on a busy machine use few Cargo jobs unless a count is set", async (t) => {
  const cargoHome = mkdtempSync(path.join(os.tmpdir(), "wgse-cargo-load-"));
  t.after(() => rmSync(cargoHome, { recursive: true, force: true }));
  const target = "aarch64-unknown-linux-gnu";
  for (const [overrides, accepts] of [
    [{}, (jobs) => Number(jobs ?? os.availableParallelism()) <= 2],
    [{ CARGO_BUILD_JOBS: "7" }, (jobs) => jobs === "7"],
  ]) {
    let cargoJobs;
    await runTauriMain(["build", "--no-bundle"], "linux", {
      arch: "arm64",
      rustHostTriple: () => target,
      env: { CARGO_HOME: cargoHome, TAURI_DAEMON_PREPARED_TARGET: target, ...overrides },
      load: { hostCpus: 10, busy: () => 10, load: () => 90 },
      prepareBranding: async () => {},
      cleanupBranding: async () => {},
      runCommand: async (_command, _args, { env }) => {
        cargoJobs = env.CARGO_BUILD_JOBS;
      },
    });
    assert.ok(accepts(cargoJobs), `unexpected Cargo jobs: ${cargoJobs}`);
  }
});

test("ARM macOS host stages x86_64 sidecar and forwards --target via CLI flag and TAURI_TARGET", async (t) => {
  const tempRoot = mkdtempSync(path.join(os.tmpdir(), "wgse-tauri-cross-"));
  t.after(() => rmSync(tempRoot, { recursive: true, force: true }));

  const hostPrebuilt = path.join(tempRoot, "arm64-wgsextractd");
  writeFileSync(hostPrebuilt, "arm64-host-binary");

  const cases = [
    {
      name: "CLI --target x86_64-apple-darwin",
      argv: ["--target", "x86_64-apple-darwin"],
      env: { WGSEXTRACTD_BIN: hostPrebuilt },
    },
    {
      name: "CLI --target=x86_64-apple-darwin overrides TAURI_TARGET",
      argv: ["--target=x86_64-apple-darwin"],
      env: { TAURI_TARGET: "aarch64-apple-darwin", WGSEXTRACTD_BIN: hostPrebuilt },
    },
    {
      name: "TAURI_TARGET=x86_64-apple-darwin",
      argv: [],
      env: { TAURI_TARGET: "x86_64-apple-darwin", WGSEXTRACTD_BIN: hostPrebuilt },
    },
  ];

  for (const tc of cases) {
    const fakeTauriRoot = path.join(tempRoot, `tauri-${cases.indexOf(tc)}`);
    const legacyDaemonDir = path.join(fakeTauriRoot, "resources", "daemon");
    mkdirSync(legacyDaemonDir, { recursive: true });
    writeFileSync(path.join(legacyDaemonDir, "stale"), "old");

    const buildCalls = [];
    const staged = prepareTauriDaemon({
      argv: tc.argv,
      env: tc.env,
      platform: "darwin",
      arch: "arm64",
      rustHostTriple: () => "aarch64-apple-darwin",
      tauriRoot: fakeTauriRoot,
      buildDaemon: (outputPath, options) => {
        buildCalls.push({ outputPath, options });
        writeFileSync(outputPath, `built-${options.platform}-${options.arch}`);
      },
    });

    const expectedPath = path.join(fakeTauriRoot, "binaries", "wgsextractd-x86_64-apple-darwin");
    assert.equal(staged.platform, "darwin", tc.name);
    assert.equal(staged.arch, "x64", tc.name);
    assert.equal(staged.targetTriple, "x86_64-apple-darwin", tc.name);
    assert.equal(staged.outputPath, expectedPath, tc.name);
    assert.equal(existsSync(expectedPath), true, tc.name);
    assert.equal(readFileSync(expectedPath, "utf8"), "built-darwin-x64", tc.name);
    assert.equal(existsSync(legacyDaemonDir), false, tc.name);
    assert.deepEqual(buildCalls, [
      { outputPath: expectedPath, options: { platform: "darwin", arch: "x64", release: true } },
    ], tc.name);

    // Verify tauri-build-dist prepares the daemon for x86_64-apple-darwin and forwards the exact same --target.
    const distCalls = [];
    await tauriBuildDistMain(tc.argv, tc.env, "darwin", {
      arch: "arm64",
      rustHostTriple: () => "aarch64-apple-darwin",
      runCommand: async (command, args, callEnv) => {
        distCalls.push({ command, args, env: callEnv });
      },
    });
    assert.equal(distCalls.length, 2, tc.name);
    assert.deepEqual(
      distCalls[0].args.slice(-2),
      ["--target", "x86_64-apple-darwin"],
      `${tc.name}: first command must prepare daemon for x86_64-apple-darwin`
    );
    assert.match(distCalls[0].args[0], /prepare-tauri-daemon\.mjs$/, tc.name);
    assert.match(distCalls[1].args[0], /run-tauri\.mjs$/, tc.name);
    assert.deepEqual(
      distCalls[1].args.slice(1),
      ["build", "--bundles", "app,dmg", "--target", "x86_64-apple-darwin"],
      `${tc.name}: second command must forward exact --target to run-tauri.mjs`
    );
    assert.equal(distCalls[1].env.TAURI_DAEMON_PREPARED_TARGET, "x86_64-apple-darwin", tc.name);

    // Verify run-tauri.mjs directly prepares the daemon and forwards --target to Tauri CLI
    // without touching the real checkout's packaging resources.
    const runnerCalls = [];
    const brandingPrepCalls = [];
    let brandingCleanupCalls = 0;
    await runTauriMain(["build", ...tc.argv], "darwin", {
      arch: "arm64",
      rustHostTriple: () => "aarch64-apple-darwin",
      env: { ...tc.env, TAURI_CLEAN_RELEASE_BUNDLE: "0" },
      prepareBranding: async (opts) => {
        brandingPrepCalls.push(opts);
      },
      cleanupBranding: async () => {
        brandingCleanupCalls += 1;
      },
      runCommand: async (command, args, options) => {
        runnerCalls.push({ command, args, options });
      },
    });
    assert.equal(brandingPrepCalls.length, 1, tc.name);
    assert.equal(brandingPrepCalls[0].targetTriple, "x86_64-apple-darwin", tc.name);
    assert.equal(brandingCleanupCalls, 1, tc.name);
    assert.equal(runnerCalls.length, 2, tc.name);
    assert.match(runnerCalls[0].args[0], /prepare-tauri-daemon\.mjs$/, tc.name);
    assert.deepEqual(runnerCalls[0].args.slice(1), ["--target", "x86_64-apple-darwin"], tc.name);
    assert.match(runnerCalls[1].args[0], /tauri\.js$/, tc.name);
    assert.equal(runnerCalls[1].args[1], "build", tc.name);
    const targetIdx = runnerCalls[1].args.indexOf("--target");
    assert.ok(targetIdx > 1, `${tc.name}: run-tauri must pass --target to tauri CLI`);
    assert.equal(runnerCalls[1].args[targetIdx + 1], "x86_64-apple-darwin", tc.name);
  }
});
