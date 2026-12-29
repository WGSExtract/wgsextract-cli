import assert from "node:assert/strict";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  buildWgsextractd,
  compareVersionTuples,
  daemonGoModPath,
  missingGoErrorMessage,
  parseGoVersionOutput,
  parseGoVersionTuple,
  readRequiredGoVersion,
  resolveGoExecutable,
} from "../scripts/wgsextractd-bin.mjs";

function envWithPath(pathValue, extra = {}) {
  const env = {};
  for (const [key, value] of Object.entries(process.env)) {
    if (key.toLowerCase() !== "path" && key.toLowerCase() !== "goroot") {
      env[key] = value;
    }
  }
  env.PATH = pathValue;
  return { ...env, ...extra };
}

function writeExecutableStub(filePath, versionText) {
  mkdirSync(path.dirname(filePath), { recursive: true });
  writeFileSync(
    filePath,
    `#!/bin/sh
if [ "$1" = "version" ]; then
  echo "${versionText}"
  exit 0
fi
if [ "$1" = "build" ]; then
  out=""
  while [ "$#" -gt 0 ]; do
    if [ "$1" = "-o" ]; then
      shift
      out="$1"
    fi
    shift
  done
  printf '%s\\n%s\\n' "\${GOROOT:-<unset>}" "$PATH" > "$out"
  exit 0
fi
exit 1
`,
    "utf8",
  );
  chmodSync(filePath, 0o755);
}

function writeBrokenStub(filePath, scriptBody) {
  mkdirSync(path.dirname(filePath), { recursive: true });
  writeFileSync(filePath, `#!/bin/sh\n${scriptBody}\n`, "utf8");
  chmodSync(filePath, 0o755);
}

test("parseGoVersionTuple and parseGoVersionOutput preserve Go prerelease ordering", () => {
  assert.deepEqual(parseGoVersionTuple("1.27"), [1, 27, 0, 1, 0, 0]);
  assert.deepEqual(parseGoVersionTuple("1.27.0"), [1, 27, 0, 1, 0, 0]);
  assert.deepEqual(parseGoVersionTuple("go1.27.5"), [1, 27, 5, 1, 0, 0]);
  assert.deepEqual(parseGoVersionTuple("go1.27alpha1"), [1, 27, 0, 0, 1, 1]);
  assert.deepEqual(parseGoVersionTuple("1.27beta1"), [1, 27, 0, 0, 2, 1]);
  assert.deepEqual(parseGoVersionTuple("go1.27rc1"), [1, 27, 0, 0, 3, 1]);
  assert.deepEqual(parseGoVersionTuple("go1.27.0-rc1"), [1, 27, 0, 0, 3, 1]);
  assert.equal(parseGoVersionTuple("not-a-version"), null);
  assert.equal(parseGoVersionTuple("go1.27rc"), null);
  assert.equal(parseGoVersionTuple("go1.27broken"), null);

  assert.deepEqual(parseGoVersionOutput("go version go1.27rc1 linux/amd64"), {
    version: "1.27rc1",
    tuple: [1, 27, 0, 0, 3, 1],
  });
  assert.deepEqual(parseGoVersionOutput("go version go1.27beta1 darwin/arm64"), {
    version: "1.27beta1",
    tuple: [1, 27, 0, 0, 2, 1],
  });
  assert.deepEqual(parseGoVersionOutput("go version go1.27.0-rc1 windows/amd64"), {
    version: "1.27.0-rc1",
    tuple: [1, 27, 0, 0, 3, 1],
  });
  assert.equal(parseGoVersionOutput("go version go1.27broken linux/amd64"), null);
  assert.equal(parseGoVersionOutput("garbage output"), null);

  const ordered = [
    "1.26.9",
    "1.27alpha1",
    "1.27alpha2",
    "1.27beta1",
    "1.27rc1",
    "1.27rc2",
    "1.27rc10",
    "1.27.0",
    "1.27.1-rc1",
    "1.27.1",
    "1.27.5",
  ];
  for (let i = 0; i < ordered.length - 1; i += 1) {
    const left = parseGoVersionTuple(ordered[i]);
    const right = parseGoVersionTuple(ordered[i + 1]);
    assert.ok(left && right);
    assert.ok(
      compareVersionTuples(left, right) < 0,
      `Expected ${ordered[i]} < ${ordered[i + 1]}`,
    );
  }
  assert.equal(
    compareVersionTuples(parseGoVersionTuple("1.27"), parseGoVersionTuple("1.27.0")),
    0,
  );
  assert.equal(
    compareVersionTuples(parseGoVersionTuple("go1.27rc1"), parseGoVersionTuple("go1.27.0-rc1")),
    0,
  );
});

test("readRequiredGoVersion reads the version declared in daemon/go.mod", () => {
  const expected = /^go\s+(\S+)/m.exec(readFileSync(daemonGoModPath, "utf8"))?.[1];
  assert.ok(expected, "daemon/go.mod should declare a go version");
  assert.equal(readRequiredGoVersion(), expected);
});

test("readRequiredGoVersion parses custom go.mod files and falls back to null when absent", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "wgsextractd-gomod-"));
  try {
    const customGoMod = path.join(dir, "go.mod");
    writeFileSync(customGoMod, "module example.invalid/test\n\ngo 1.29.3\n", "utf8");
    assert.equal(readRequiredGoVersion(customGoMod), "1.29.3");

    const emptyGoMod = path.join(dir, "empty.mod");
    writeFileSync(emptyGoMod, "module example.invalid/empty\n", "utf8");
    assert.equal(readRequiredGoVersion(emptyGoMod), null);

    assert.equal(readRequiredGoVersion(path.join(dir, "missing.mod")), null);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("missingGoErrorMessage falls back cleanly when go.mod cannot be read", () => {
  const msg = missingGoErrorMessage(path.join(os.tmpdir(), "nonexistent-wgsextractd-go.mod"));
  assert.match(msg, /\(Go is required\)/);
  assert.match(msg, /pixi install -e dev/);
  assert.match(msg, /pixi run -e dev/);
  assert.match(msg, /https:\/\/go\.dev\/dl\//);
});

test("buildWgsextractd reports required Go version and setup commands when go is missing from PATH and Pixi dev", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "wgsextractd-missing-go-"));
  try {
    const expectedVersion = readRequiredGoVersion();
    assert.ok(expectedVersion, "daemon/go.mod should provide a Go version");

    assert.throws(
      () => buildWgsextractd(path.join(dir, "wgsextractd"), {
        env: envWithPath(dir),
        repoRoot: dir,
      }),
      (error) => {
        assert.ok(error instanceof Error);
        assert.match(error.message, /Could not find 'go' on PATH/);
        assert.ok(
          error.message.includes(`Go ${expectedVersion} or newer`),
          `Expected message to mention Go ${expectedVersion} or newer, got: ${error.message}`,
        );
        assert.match(error.message, /pixi install -e dev/);
        assert.match(error.message, /pixi run -e dev/);
        assert.match(error.message, /https:\/\/go\.dev\/dl\//);
        return true;
      },
    );

    const customGoMod = path.join(dir, "go.mod");
    writeFileSync(customGoMod, "module example.invalid/test\n\ngo 1.31.4\n", "utf8");
    assert.throws(
      () => buildWgsextractd(path.join(dir, "wgsextractd"), {
        env: envWithPath(dir),
        pixiGoPath: null,
        goModPath: customGoMod,
      }),
      (error) => {
        assert.ok(error instanceof Error);
        assert.ok(
          error.message.includes("Go 1.31.4 or newer"),
          `Expected dynamic version in message, got: ${error.message}`,
        );
        return true;
      },
    );
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("resolveGoExecutable finds Windows Pixi dev Go candidates and prepares PATH/GOROOT", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "wgsextractd-win-pixi-"));
  try {
    const missingGoMod = path.join(dir, "missing.mod");
    const binGo = path.join(dir, ".pixi", "envs", "dev", "bin", "go.exe");
    mkdirSync(path.dirname(binGo), { recursive: true });
    writeFileSync(binGo, "stub", "utf8");

    const env = { Path: "C:\\Tools", GOROOT: "C:\\OldGo" };
    const fromBin = resolveGoExecutable(env, {
      platform: "win32",
      repoRoot: dir,
      goModPath: missingGoMod,
    });
    assert.ok(fromBin);
    assert.equal(fromBin.command, binGo);
    assert.equal(fromBin.source, "pixi-dev");
    assert.equal(fromBin.tooOld, false);
    assert.equal("GOROOT" in fromBin.env, false);
    assert.equal(fromBin.env.Path, `${path.dirname(binGo)};C:\\Tools`);

    const goroot = path.join(dir, ".pixi", "envs", "dev", "go");
    mkdirSync(path.join(goroot, "src"), { recursive: true });
    const withGoroot = resolveGoExecutable(env, {
      platform: "win32",
      repoRoot: dir,
      goModPath: missingGoMod,
    });
    assert.equal(withGoroot.command, binGo);
    assert.equal(withGoroot.env.GOROOT, goroot);

    const libraryBinGo = path.join(dir, ".pixi", "envs", "dev", "Library", "bin", "go.exe");
    mkdirSync(path.dirname(libraryBinGo), { recursive: true });
    writeFileSync(libraryBinGo, "stub", "utf8");

    const fromLibraryBin = resolveGoExecutable(env, {
      platform: "win32",
      repoRoot: dir,
      goModPath: missingGoMod,
    });
    assert.ok(fromLibraryBin);
    assert.equal(fromLibraryBin.command, libraryBinGo);
    assert.equal(fromLibraryBin.source, "pixi-dev");
    assert.equal(fromLibraryBin.env.Path, `${path.dirname(libraryBinGo)};C:\\Tools`);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test(
  "resolveGoExecutable probes Pixi dev Go with Pixi's GOROOT",
  { skip: process.platform === "win32" },
  () => {
    const dir = mkdtempSync(path.join(os.tmpdir(), "wgsextractd-pixi-goroot-"));
    try {
      const pixiEnv = path.join(dir, ".pixi", "envs", "dev");
      const pixiGo = path.join(pixiEnv, "bin", "go");
      const goroot = path.join(pixiEnv, "go");
      mkdirSync(path.join(goroot, "src"), { recursive: true });
      // Like conda-forge's trimmed Go, fail every command without the right GOROOT.
      writeBrokenStub(
        pixiGo,
        `[ "$GOROOT" = "${goroot}" ] || { echo "go: cannot find GOROOT directory" >&2; exit 2; }
echo "go version go1.27.5 linux/amd64"`,
      );
      const goMod = path.join(dir, "go.mod");
      writeFileSync(goMod, "module example.com/daemon\n\ngo 1.27.0\n", "utf8");

      for (const extra of [{}, { GOROOT: "/stale/goroot" }]) {
        const resolved = resolveGoExecutable(
          envWithPath(path.join(dir, "empty-path"), extra),
          { repoRoot: dir, goModPath: goMod },
        );
        assert.ok(resolved, "Pixi's Go should pass the version probe");
        assert.equal(resolved.command, pixiGo);
        assert.equal(resolved.version, "1.27.5");
        assert.equal(resolved.tooOld, false);
        assert.equal(resolved.env.GOROOT, goroot);
      }
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "resolveGoExecutable and buildWgsextractd fall back to Pixi dev Go when PATH lacks Go or has an older Go",
  { skip: process.platform === "win32" },
  () => {
    const dir = mkdtempSync(path.join(os.tmpdir(), "wgsextractd-pixi-go-"));
    try {
      const emptyPathDir = path.join(dir, "empty-path");
      const oldPathDir = path.join(dir, "old-path");
      const goodPathDir = path.join(dir, "good-path");
      mkdirSync(emptyPathDir, { recursive: true });

      const pixiGo = path.join(dir, ".pixi", "envs", "dev", "bin", "go");
      writeExecutableStub(pixiGo, "go version go1.27.5 linux/amd64");

      const goMod = path.join(dir, "go.mod");
      writeFileSync(goMod, "module example.invalid/test\n\ngo 1.27.0\n", "utf8");

      // 1. Missing Go on PATH + present Pixi dev Go -> resolves and builds with Pixi dev Go.
      const outFromPixi = path.join(dir, "out-pixi", "wgsextractd");
      const resolvedPixi = resolveGoExecutable(
        envWithPath(emptyPathDir, { GOROOT: "/stale/goroot" }),
        { repoRoot: dir, goModPath: goMod },
      );
      assert.ok(resolvedPixi);
      assert.equal(resolvedPixi.command, pixiGo);
      assert.equal(resolvedPixi.source, "pixi-dev");
      assert.equal(resolvedPixi.tooOld, false);
      assert.equal("GOROOT" in resolvedPixi.env, false);
      assert.ok(resolvedPixi.env.PATH.startsWith(`${path.dirname(pixiGo)}:`));

      buildWgsextractd(outFromPixi, {
        env: envWithPath(emptyPathDir, { GOROOT: "/stale/goroot" }),
        repoRoot: dir,
        goModPath: goMod,
      });
      assert.equal(existsSync(outFromPixi), true);
      const [recordedGoroot, recordedPath] = readFileSync(outFromPixi, "utf8").trim().split("\n");
      assert.equal(recordedGoroot, "<unset>");
      assert.ok(recordedPath.startsWith(`${path.dirname(pixiGo)}:`));

      // 2. Old Go (1.26.4) on PATH + absent Pixi dev Go -> rejected with clear minimum-version message.
      const oldGo = path.join(oldPathDir, "go");
      writeExecutableStub(oldGo, "go version go1.26.4 linux/amd64");
      const resolvedTooOld = resolveGoExecutable(envWithPath(oldPathDir), {
        pixiGoPath: null,
        goModPath: goMod,
      });
      assert.ok(resolvedTooOld);
      assert.equal(resolvedTooOld.tooOld, true);
      assert.equal(resolvedTooOld.version, "1.26.4");

      assert.throws(
        () => buildWgsextractd(path.join(dir, "out-old", "wgsextractd"), {
          env: envWithPath(oldPathDir),
          pixiGoPath: null,
          goModPath: goMod,
        }),
        (error) => {
          assert.ok(error instanceof Error);
          assert.match(error.message, /Go 1\.26\.4/);
          assert.match(error.message, /Go 1\.27\.0 or newer/);
          assert.match(error.message, /pixi install -e dev/);
          assert.match(error.message, /https:\/\/go\.dev\/dl\//);
          return true;
        },
      );

      // 3. Old Go (1.26.4) on PATH + present Pixi dev Go (1.27.5) -> falls back to Pixi dev Go.
      const fallback = resolveGoExecutable(envWithPath(oldPathDir), {
        repoRoot: dir,
        goModPath: goMod,
      });
      assert.ok(fallback);
      assert.equal(fallback.command, pixiGo);
      assert.equal(fallback.source, "pixi-dev");
      assert.equal(fallback.tooOld, false);

      // 4. Good Go (1.27.5) on PATH + present Pixi dev Go -> prefers PATH Go.
      const goodGo = path.join(goodPathDir, "go");
      writeExecutableStub(goodGo, "go version go1.27.5 linux/amd64");
      const preferredPath = resolveGoExecutable(envWithPath(goodPathDir), {
        repoRoot: dir,
        goModPath: goMod,
      });
      assert.ok(preferredPath);
      assert.equal(preferredPath.command, goodGo);
      assert.equal(preferredPath.source, "path");
      assert.equal(preferredPath.tooOld, false);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "resolveGoExecutable and buildWgsextractd treat broken go shims as unusable and fall back to Pixi dev",
  { skip: process.platform === "win32" },
  () => {
    const dir = mkdtempSync(path.join(os.tmpdir(), "wgsextractd-broken-go-"));
    try {
      const goMod = path.join(dir, "go.mod");
      writeFileSync(goMod, "module example.invalid/test\n\ngo 1.27.0\n", "utf8");

      const pixiGo = path.join(dir, ".pixi", "envs", "dev", "bin", "go");
      writeExecutableStub(pixiGo, "go version go1.27.5 linux/amd64");

      const cases = [
        { name: "nonzero-exit", body: "echo 'broken go shim' >&2\nexit 127" },
        { name: "garbage-output", body: "echo 'not a go version string'\nexit 0" },
      ];

      for (const { name, body } of cases) {
        const brokenPathDir = path.join(dir, `broken-${name}`);
        writeBrokenStub(path.join(brokenPathDir, "go"), body);

        // With valid Pixi dev Go present -> broken PATH shim is skipped and Pixi dev Go is selected.
        const resolved = resolveGoExecutable(envWithPath(brokenPathDir), {
          repoRoot: dir,
          goModPath: goMod,
        });
        assert.ok(resolved, `${name}: should fall back to Pixi dev Go`);
        assert.equal(resolved.command, pixiGo);
        assert.equal(resolved.source, "pixi-dev");
        assert.equal(resolved.version, "1.27.5");
        assert.equal(resolved.tooOld, false);

        const outBin = path.join(dir, `out-${name}`, "wgsextractd");
        buildWgsextractd(outBin, {
          env: envWithPath(brokenPathDir),
          repoRoot: dir,
          goModPath: goMod,
        });
        assert.equal(existsSync(outBin), true);

        // Without Pixi dev Go -> returns null and buildWgsextractd raises an actionable error.
        const unresolved = resolveGoExecutable(envWithPath(brokenPathDir), {
          pixiGoPath: null,
          goModPath: goMod,
        });
        assert.equal(unresolved, null, `${name}: broken PATH Go must not resolve as usable`);

        assert.throws(
          () => buildWgsextractd(path.join(dir, `out-fail-${name}`, "wgsextractd"), {
            env: envWithPath(brokenPathDir),
            pixiGoPath: null,
            goModPath: goMod,
          }),
          (error) => {
            assert.ok(error instanceof Error);
            assert.match(error.message, /Go 1\.27\.0 or newer/);
            assert.match(error.message, /pixi install -e dev/);
            assert.match(error.message, /https:\/\/go\.dev\/dl\//);
            return true;
          },
        );
      }

      // Broken Pixi dev Go alone (empty PATH) must also be treated as unusable.
      const brokenPixiRoot = path.join(dir, "broken-pixi-root");
      const brokenPixiGo = path.join(brokenPixiRoot, ".pixi", "envs", "dev", "bin", "go");
      writeBrokenStub(brokenPixiGo, "echo 'garbage'\nexit 0");
      const emptyPathDir = path.join(dir, "empty-path");
      mkdirSync(emptyPathDir, { recursive: true });
      assert.equal(
        resolveGoExecutable(envWithPath(emptyPathDir), {
          repoRoot: brokenPixiRoot,
          goModPath: goMod,
        }),
        null,
      );
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "resolveGoExecutable and buildWgsextractd reject prerelease Go on PATH against final daemon/go.mod requirement",
  { skip: process.platform === "win32" },
  () => {
    const dir = mkdtempSync(path.join(os.tmpdir(), "wgsextractd-prerelease-go-"));
    try {
      const goMod = path.join(dir, "go.mod");
      writeFileSync(goMod, "module example.invalid/test\n\ngo 1.27.0\n", "utf8");

      const pixiGo = path.join(dir, ".pixi", "envs", "dev", "bin", "go");
      writeExecutableStub(pixiGo, "go version go1.27.5 linux/amd64");

      for (const prerelease of ["1.27rc1", "1.27beta1", "1.27.0-rc1"]) {
        const prePathDir = path.join(dir, `pre-${prerelease}`);
        writeExecutableStub(path.join(prePathDir, "go"), `go version go${prerelease} linux/amd64`);

        // With Pixi dev Go (1.27.5) present -> prerelease PATH Go is skipped in favor of Pixi dev Go.
        const fallback = resolveGoExecutable(envWithPath(prePathDir), {
          repoRoot: dir,
          goModPath: goMod,
        });
        assert.ok(fallback);
        assert.equal(fallback.command, pixiGo);
        assert.equal(fallback.source, "pixi-dev");
        assert.equal(fallback.version, "1.27.5");
        assert.equal(fallback.tooOld, false);

        // Without Pixi dev Go -> prerelease PATH Go is flagged tooOld and fails cleanly.
        const rejected = resolveGoExecutable(envWithPath(prePathDir), {
          pixiGoPath: null,
          goModPath: goMod,
        });
        assert.ok(rejected);
        assert.equal(rejected.tooOld, true);
        assert.equal(rejected.version, prerelease);

        if (prerelease === "1.27rc1") {
          assert.throws(
            () => buildWgsextractd(path.join(dir, `out-${prerelease}`, "wgsextractd"), {
              env: envWithPath(prePathDir),
              pixiGoPath: null,
              goModPath: goMod,
            }),
            (error) => {
              assert.ok(error instanceof Error);
              assert.ok(
                error.message.includes(`Go ${prerelease}`),
                `Expected error to mention Go ${prerelease}, got: ${error.message}`,
              );
              assert.match(error.message, /Go 1\.27\.0 or newer/);
              assert.match(error.message, /pixi install -e dev/);
              return true;
            },
          );
        }
      }
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);
