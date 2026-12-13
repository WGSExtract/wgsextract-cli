import assert from "node:assert/strict";
import childProcess from "node:child_process";
import { syncBuiltinESMExports } from "node:module";
import path from "node:path";
import test from "node:test";

test("macOS online-only checks read only stat metadata and cache it for one request", async (t) => {
    const platform = Object.getOwnPropertyDescriptor(process, "platform");
    Object.defineProperty(process, "platform", { ...platform, value: "darwin" });
    t.after(() => Object.defineProperty(process, "platform", platform));

    const sample = path.resolve("-sample.vcf");
    let metadata = "40000020 Regular File\n";
    const execFile = childProcess.execFile;
    const stat = t.mock.fn((executable, args, options, callback) => {
        assert.equal(executable, "/usr/bin/stat");
        assert.deepEqual(args, ["-L", "-f", "%Xf %HT", sample]);
        assert.ok(options.timeout > 0);
        if (metadata instanceof Error) callback(metadata);
        else callback(null, { stdout: metadata });
    });
    childProcess.execFile = stat;
    syncBuiltinESMExports();
    t.after(() => {
        childProcess.execFile = execFile;
        syncBuiltinESMExports();
    });
    const { requestOnlineOnlyChecker } = await import("../dist/web/src/server/cloud-offline.js");
    const check = requestOnlineOnlyChecker();
    assert.deepEqual(await Promise.all([check(sample), check(sample)]), [true, true]);
    assert.equal(stat.mock.callCount(), 1);
    metadata = "20 Regular File\n";
    assert.equal(await requestOnlineOnlyChecker()(sample), false, "another request gets fresh flags");
    metadata = "40000000 Directory\n";
    assert.equal(await requestOnlineOnlyChecker()(sample), false);
    metadata = "invalid";
    assert.equal(await requestOnlineOnlyChecker()(sample), true);
    metadata = new Error("stat timed out");
    assert.equal(await requestOnlineOnlyChecker()(sample), true);
});

test("Windows online-only checks pass -InputFormat None to PowerShell and parse file attributes", async (t) => {
    const platform = Object.getOwnPropertyDescriptor(process, "platform");
    Object.defineProperty(process, "platform", { ...platform, value: "win32" });
    t.after(() => Object.defineProperty(process, "platform", platform));

    const sample = path.resolve("sample.vcf");
    let response = "4194304";
    const execFile = childProcess.execFile;
    const ps = t.mock.fn((executable, args, options, callback) => {
        assert.match(executable, /powershell\.exe$/i);
        assert.deepEqual(args.slice(0, 6), ["-NoLogo", "-NoProfile", "-NonInteractive", "-InputFormat", "None", "-Command"]);
        assert.equal(options.windowsHide, true);
        assert.ok(options.timeout > 0);
        if (response instanceof Error) callback(response);
        else callback(null, { stdout: response });
    });
    childProcess.execFile = ps;
    syncBuiltinESMExports();
    t.after(() => {
        childProcess.execFile = execFile;
        syncBuiltinESMExports();
    });
    const { isOnlineOnlyPath } = await import("../dist/web/src/server/cloud-offline.js?win32");
    assert.equal(await isOnlineOnlyPath(sample), true);
    assert.equal(ps.mock.callCount(), 1);
    response = "32";
    assert.equal(await isOnlineOnlyPath(sample), false);
    response = "-1";
    assert.equal(await isOnlineOnlyPath(sample), false);
    response = new Error("powershell failed");
    assert.equal(await isOnlineOnlyPath(sample), true);
    assert.equal(ps.mock.callCount(), 4);
});
