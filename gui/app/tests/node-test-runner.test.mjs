import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

test("#1775 preserves the failing test's details after verbose output when stdout is piped", async (t) => {
    const root = await mkdtemp(path.join(tmpdir(), "gui-test-output-"));
    t.after(() => rm(root, { recursive: true, force: true }));
    const fixture = path.join(root, "verbose.test.mjs");
    await writeFile(fixture, `
        import assert from "node:assert/strict";
        import test from "node:test";
        console.log("padding ".repeat(256 * 1024));
        test("fixture failure", () => assert.fail("important failure details"));
    `);
    const runner = fileURLToPath(new URL("../scripts/run-node-tests.mjs", import.meta.url));
    const env = { ...process.env };
    delete env.NODE_TEST_CONTEXT;
    await assert.rejects(promisify(execFile)(process.execPath, [runner, fixture], { env, maxBuffer: 4 * 1024 * 1024 }), (error) => {
        assert.equal(error.code, 1);
        assert.ok(error.stdout.includes("important failure details"), "the runner dropped the assertion message");
        return true;
    });
});
