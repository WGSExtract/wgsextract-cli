import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test, { describe } from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

describe("run-node-tests", { concurrency: true }, () => {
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

    test("watchdog terminates a test file that leaks an active handle and flushes buffered output", async (t) => {
        const root = await mkdtemp(path.join(tmpdir(), "gui-test-watchdog-"));
        t.after(() => rm(root, { recursive: true, force: true }));
        const first = path.join(root, "01-passing.test.mjs");
        const stuck = path.join(root, "02-leaked-handle.test.mjs");
        await writeFile(first, `
            import test from "node:test";
            test("completed before hang", () => {});
        `);
        await writeFile(stuck, `
            import test from "node:test";
            test("leaks refd timer", () => { setInterval(() => {}, 60_000); });
        `);
        const runner = fileURLToPath(new URL("../scripts/run-node-tests.mjs", import.meta.url));
        const env = { ...process.env };
        delete env.NODE_TEST_CONTEXT;
        await assert.rejects(
            promisify(execFile)(process.execPath, [runner, "--watchdog-ms=1000", first, stuck], { env, timeout: 10_000 }),
            (error) => {
                assert.equal(error.code, 1);
                assert.ok(error.stdout.includes("completed before hang"), `expected buffered prior test output, got: ${error.stdout}`);
                assert.match(error.stderr, /watchdog timed out after 1000ms.*--test-timeout=90000/i);
                assert.match(error.stderr, /Unfinished file:.*02-leaked-handle\.test\.mjs/);
                assert.match(error.stderr, /0 tests in flight.*finished all 1 tests.*leaks refd timer.*open handle at process exit/i);
                return true;
            },
        );
    });

    test("watchdog diagnostic names the exact unfinished file and in-flight test when a test hangs", async (t) => {
        const root = await mkdtemp(path.join(tmpdir(), "gui-test-watchdog-inflight-"));
        t.after(() => rm(root, { recursive: true, force: true }));
        const first = path.join(root, "01-passing.test.mjs");
        const stuck = path.join(root, "02-hanging-test.test.mjs");
        await writeFile(first, `
            import test from "node:test";
            test("passes before stuck file", () => {});
        `);
        await writeFile(stuck, `
            import test from "node:test";
            test("passes in stuck file", () => {});
            test("hangs mid-test", () => new Promise(() => {}));
        `);
        const runner = fileURLToPath(new URL("../scripts/run-node-tests.mjs", import.meta.url));
        const env = { ...process.env };
        delete env.NODE_TEST_CONTEXT;
        await assert.rejects(
            promisify(execFile)(process.execPath, [runner, "--watchdog-ms=1000", first, stuck], { env, timeout: 10_000 }),
            (error) => {
                assert.equal(error.code, 1);
                assert.ok(error.stdout.includes("passes before stuck file"), `expected buffered prior test output, got: ${error.stdout}`);
                assert.match(error.stderr, /watchdog timed out after 1000ms.*--test-timeout=90000/i);
                assert.match(error.stderr, /Unfinished file:.*02-hanging-test\.test\.mjs.*1 tests completed, 1 in flight/);
                assert.match(error.stderr, /in-flight test: "hangs mid-test"/);
                return true;
            },
        );
    });
});
