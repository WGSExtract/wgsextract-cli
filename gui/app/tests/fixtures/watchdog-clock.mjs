import { readFileSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { mock } from "node:test";

const [first, stuck] = process.argv.slice(-2).map((file) => path.basename(file));
const { readyEvent, readyTest } = JSON.parse(process.env.WGSE_TEST_WATCHDOG_READY);
const root = tmpdir();

// Let the native child and its reporter reach the intended hang before
// advancing the runner's watchdog clock. Process startup is not under test.
mock.timers.enable({ apis: ["setTimeout"] });
const probe = setInterval(() => {
    const trackerDir = readdirSync(root).find((name) => name.startsWith("wgsextract-gui-tests-"));
    if (!trackerDir) return;
    let raw;
    try {
        raw = readFileSync(path.join(root, trackerDir, "test-events.ndjson"), "utf8");
    } catch (error) {
        if (error.code !== "ENOENT") throw error;
        return;
    }

    // Ignore an unfinished last record while the reporter is still writing.
    const events = raw.slice(0, raw.lastIndexOf("\n") + 1).split("\n")
        .filter(Boolean).map((line) => JSON.parse(line));
    const firstFinished = events.some(({ file, name, type }) =>
        type === "test:complete" && file && name && path.basename(file) === first && path.basename(name) === first
    );
    const stuckReady = events.some(({ file, name, type }) =>
        file && path.basename(file) === stuck && type === readyEvent && name === readyTest
    );
    if (firstFinished && stuckReady) {
        clearInterval(probe);
        mock.timers.tick(1000);
    }
}, 20);
probe.unref();
