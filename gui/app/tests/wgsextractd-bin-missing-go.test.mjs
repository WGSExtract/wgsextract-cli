import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  buildWgsextractd,
  daemonGoModPath,
  missingGoErrorMessage,
  readRequiredGoVersion,
} from "../scripts/wgsextractd-bin.mjs";

function envWithEmptyPath(emptyDir) {
  const env = {};
  for (const [key, value] of Object.entries(process.env)) {
    if (key.toLowerCase() !== "path") {
      env[key] = value;
    }
  }
  env.PATH = emptyDir;
  return env;
}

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

test("buildWgsextractd reports required Go version and setup commands when go is missing from PATH", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "wgsextractd-missing-go-"));
  try {
    const expectedVersion = readRequiredGoVersion();
    assert.ok(expectedVersion, "daemon/go.mod should provide a Go version");

    assert.throws(
      () => buildWgsextractd(path.join(dir, "wgsextractd"), { env: envWithEmptyPath(dir) }),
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
        env: envWithEmptyPath(dir),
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
