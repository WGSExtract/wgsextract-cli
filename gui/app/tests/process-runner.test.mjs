import assert from "node:assert/strict";
import childProcess from "node:child_process";
import { readFile } from "node:fs/promises";
import { syncBuiltinESMExports } from "node:module";
import path from "node:path";
import test from "node:test";

const { createProcessManager } = await import("../dist/web/src/server/process-runner.js");
const { revealCommand } = await import("../dist/web/src/server/result-paths.js");
const { launchBrowserProcess, launchExternalProcess } = await import("../dist/web/src/server/system-browser.js");
const { TailBuffer } = await import("../dist/web/src/server/tail-buffer.js");
const { windowsAdminCommand, windowsAdminLauncherScript, windowsAdminWrapperScript } = await import("../dist/web/src/server/windows-admin.js");

const posixOnly = { skip: process.platform === "win32" ? "POSIX process groups" : false };

function processExists(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === "EPERM";
  }
}

async function waitFor(predicate, timeoutMs = 3000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) {
      return true;
    }
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  return predicate();
}

function firstLineCollector() {
  let text = "";
  let resolveLine;
  const line = new Promise((resolve) => {
    resolveLine = resolve;
  });
  return {
    line,
    onStdout(chunk) {
      text += chunk;
      const newline = text.indexOf("\n");
      if (newline >= 0) {
        resolveLine(text.slice(0, newline).trim());
      }
    },
  };
}

test("process manager captures successful output", async () => {
  const manager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });

  const result = await manager.runProcess(process.execPath, [
    "-e",
    "process.stdout.write('out'); process.stderr.write('err');",
  ], { env: process.env });

  assert.equal(result.exitCode, 0);
  assert.equal(result.stdout, "out");
  assert.equal(result.stderr, "err");
});

test("#1113: opening an external browser does not wait for it to close", async () => {
  await launchBrowserProcess(process.execPath, ["-e", "setTimeout(() => process.exit(2), 1500)"]);
});

test("Windows children start hidden unless the caller lets a program show its own window", async (t) => {
  const spawn = childProcess.spawn;
  const hidden = [];
  const recordSpawn = t.mock.method(childProcess, "spawn", (program, args, options) => {
    hidden.push(options.windowsHide);
    return spawn(program, args, options);
  });
  syncBuiltinESMExports();
  t.after(() => {
    recordSpawn.mock.restore();
    syncBuiltinESMExports();
  });
  const manager = createProcessManager({ maxOutputBytes: 1024, maxErrorBytes: 1024 });

  await manager.runProcess(process.execPath, ["-e", ""], { env: process.env });
  await manager.runProcess(process.execPath, ["-e", ""], { env: process.env, showWindow: true });

  // Explorer obeys SW_HIDE: a hidden start opens the folder in an invisible window.
  assert.deepEqual(hidden, [true, false]);
});

test("process manager keeps the tail of buffered stdout and stderr independently", async () => {
  const manager = createProcessManager({ maxOutputBytes: 3, maxErrorBytes: 2 });
  const stdoutChunks = [];
  const stderrChunks = [];

  const result = await manager.runProcess(process.execPath, [
    "-e",
    "process.stdout.write('abcdef'); process.stderr.write('wxyz');",
  ], {
    env: process.env,
    onStdout: (text) => stdoutChunks.push(text),
    onStderr: (text) => stderrChunks.push(text),
  });

  assert.equal(result.stdout, "def");
  assert.equal(result.stderr, "yz");
  assert.equal(result.stdoutTruncated, true);
  assert.equal(result.stderrTruncated, true);
  assert.equal(stdoutChunks.join(""), "abcdef");
  assert.equal(stderrChunks.join(""), "wxyz");
});

test("process manager rejects and terminates on timeout", async () => {
  const manager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });

  await assert.rejects(
    manager.runProcess(process.execPath, ["-e", "setInterval(() => {}, 1000);"], {
      env: process.env,
      timeoutMs: 100,
    }),
    /Process timed out after 1 seconds\./,
  );
});

test("process manager rejects aborted runs", async () => {
  const manager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });
  const abortController = new AbortController();
  const promise = manager.runProcess(process.execPath, ["-e", "setInterval(() => {}, 1000);"], {
    env: process.env,
    signal: abortController.signal,
  });

  abortController.abort();

  await assert.rejects(promise, /Process cancelled\./);
});

test("process manager keeps the last bytes of large output", async () => {
  const manager = createProcessManager({ maxOutputBytes: 1_000_000, maxErrorBytes: 65_536 });

  const result = await manager.runProcess(process.execPath, [
    "-e",
    "for (let i = 0; i < 300; i += 1) process.stdout.write(String(i).padStart(9, '0') + 'x'.repeat(9_990) + '\\n'); process.stdout.write('ERROR: last line');",
  ], { env: process.env });

  assert.equal(Buffer.byteLength(result.stdout), 1_000_000);
  assert.equal(result.stdoutTruncated, true);
  assert.ok(result.stdout.endsWith("ERROR: last line"));
});

test("tail buffer counts bytes and never starts inside a multi-byte character", () => {
  const buffer = new TailBuffer(5);
  buffer.push(Buffer.from("ééé", "utf8"));
  buffer.push(Buffer.from("é", "utf8"));

  assert.equal(buffer.truncated, true);
  assert.equal(buffer.text(), "éé");
  const exact = new TailBuffer(4);
  exact.push(Buffer.from("ab", "utf8"));
  exact.push(Buffer.from("cd", "utf8"));
  assert.equal(exact.truncated, false);
  assert.equal(exact.text(), "abcd");
});

test("process manager escalates cancelled SIGTERM-ignoring trees to SIGKILL", posixOnly, async () => {
  const manager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536, terminationGraceMs: 300 });
  const abortController = new AbortController();
  const collector = firstLineCollector();
  const run = manager.runProcess("/bin/sh", ["-c", "trap '' TERM; sleep 47 & echo $!; wait"], {
    env: process.env,
    signal: abortController.signal,
    onStdout: collector.onStdout,
  });
  const sleepPID = Number(await collector.line);
  assert.ok(processExists(sleepPID));

  const startedAt = Date.now();
  abortController.abort();

  await assert.rejects(run, /Process cancelled\./);
  assert.ok(Date.now() - startedAt < 2500, "cancel settles after the grace period");
  assert.ok(await waitFor(() => !processExists(sleepPID)), "the SIGTERM-ignoring child is gone");
});

test("#2197: aborted run keeps exited pending when tree termination fails while child stays alive", async (t) => {
  const manager = createProcessManager({
    maxOutputBytes: 1_048_576,
    maxErrorBytes: 65_536,
    terminateTree: async () => {
      throw new Error("simulated tree kill failure");
    },
  });
  const abortController = new AbortController();
  const collector = firstLineCollector();
  let terminatedCalled = false;
  let childPid;
  t.after(() => {
    if (childPid != null && processExists(childPid)) {
      try {
        process.kill(childPid, process.platform === "win32" ? undefined : "SIGKILL");
      } catch {
        // Already exited.
      }
    }
  });

  const run = manager.runProcess(
    process.execPath,
    ["-e", "console.log(process.pid); setInterval(() => {}, 1000);"],
    {
      env: process.env,
      signal: abortController.signal,
      onStdout: collector.onStdout,
      onTerminated: () => {
        terminatedCalled = true;
      },
    },
  );
  childPid = Number(await collector.line);
  assert.ok(processExists(childPid));

  let exitedSettled = false;
  assert.ok(run.exited, "runProcess exposes an exited promise");
  void run.exited.then(() => {
    exitedSettled = true;
  });

  abortController.abort();
  await assert.rejects(run, /Process cancelled\./);

  await new Promise((resolve) => setTimeout(resolve, 60));
  assert.equal(processExists(childPid), true, "child is still alive after failed tree termination");
  assert.equal(terminatedCalled, false, "onTerminated must not fire when tree termination fails");
  assert.equal(exitedSettled, false, "exited must stay pending while the child is still alive");

  process.kill(childPid, process.platform === "win32" ? undefined : "SIGKILL");
  await run.exited;
  assert.equal(exitedSettled, true);
  assert.ok(await waitFor(() => !processExists(childPid)), "exited resolves once the child actually exits");
});

for (const wrapperClosesBeforeFailure of [false, true]) {
  const ordering = wrapperClosesBeforeFailure
    ? "when wrapper exits and closes stdio before terminateTree fails"
    : "when wrapper exits and closes stdio after terminateTree fails";
  test(`#2254: failed tree stop keeps exited pending ${ordering} while descendant stays alive, then recovers`, posixOnly, async (t) => {
    const releaseFailure = Promise.withResolvers();
    const terminationStarted = Promise.withResolvers();
    const manager = createProcessManager({
      maxOutputBytes: 1_048_576,
      maxErrorBytes: 65_536,
      treeExitPollMs: 25,
      terminateTree: async () => {
        terminationStarted.resolve();
        if (wrapperClosesBeforeFailure) await releaseFailure.promise;
        throw new Error("simulated tree kill failure");
      },
    });
    const abortController = new AbortController();
    const collector = firstLineCollector();
    let wrapperPid;
    let descendantPid;
    t.after(() => {
      try {
        // The wrapper leads the process group, which also holds the descendant and the loop's sleep.
        if (wrapperPid != null) process.kill(-wrapperPid, "SIGKILL");
      } catch {
        // Already exited.
      }
    });

    // Only the wrapper holds the stdout/stderr pipes, so killing it closes them at once while
    // the descendant stays alive in the process group.
    const run = manager.runProcess(
      "/bin/sh",
      ["-c", "sleep 47 </dev/null >/dev/null 2>&1 & echo \"$! $$\"; while :; do sleep 1 </dev/null >/dev/null 2>&1; done"],
      {
        env: process.env,
        signal: abortController.signal,
        onStdout: collector.onStdout,
      },
    );
    const [descStr, wrapStr] = (await collector.line).split(" ");
    descendantPid = Number(descStr);
    wrapperPid = Number(wrapStr);
    assert.ok(processExists(wrapperPid));
    assert.ok(processExists(descendantPid));

    let exitedSettled = false;
    void run.exited.then(() => {
      exitedSettled = true;
    });

    abortController.abort();
    await terminationStarted.promise;

    if (wrapperClosesBeforeFailure) {
      // Wrapper exits and closes stdio BEFORE terminateTree rejects.
      process.kill(wrapperPid, "SIGKILL");
      assert.ok(await waitFor(() => !processExists(wrapperPid)), "wrapper exited");
      await new Promise((resolve) => setTimeout(resolve, 40));
      releaseFailure.resolve();
      await assert.rejects(run, /Process cancelled\./);
    } else {
      // terminateTree rejects FIRST, then wrapper exits and closes stdio.
      await assert.rejects(run, /Process cancelled\./);
      process.kill(wrapperPid, "SIGKILL");
      assert.ok(await waitFor(() => !processExists(wrapperPid)), "wrapper exited");
    }

    await new Promise((resolve) => setTimeout(resolve, 80));
    assert.equal(processExists(descendantPid), true, "descendant is still alive in the process group");
    assert.equal(exitedSettled, false, "exited must stay pending while the descendant stays alive");

    // Once the whole tree is gone, the recovery poll resolves exited.
    process.kill(-wrapperPid, "SIGKILL");
    await run.exited;
    assert.equal(processExists(descendantPid), false, "exited resolves only after the descendant is gone");
  });
}

test("terminateAllProcesses kills SIGTERM-ignoring trees", posixOnly, async () => {
  const manager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536, terminationGraceMs: 300 });
  const collector = firstLineCollector();
  const run = manager.runProcess("/bin/sh", ["-c", "trap '' TERM; sleep 47 & echo $!; wait"], {
    env: process.env,
    onStdout: collector.onStdout,
  });
  const sleepPID = Number(await collector.line);

  await manager.terminateAllProcesses();

  const result = await run;
  assert.notEqual(result.exitCode, 0);
  assert.ok(await waitFor(() => !processExists(sleepPID)));
});

for (const childExits of [false, true]) {
  const outcome = childExits ? "stays failed after the child exits" : "can be retried while the child is alive";
  test(`#1459: a stalled Windows tree kill ${outcome}`, {
    skip: process.platform !== "win32" ? "Windows taskkill" : false,
    timeout: 15000,
  }, async (t) => {
    const spawn = childProcess.spawn;
    let child;
    let helper;
    const { promise: helperStarted, resolve: recordHelperStarted } = Promise.withResolvers();
    const replaceTaskkill = t.mock.method(childProcess, "spawn", (program, args, options) => {
      if (program !== "taskkill.exe") {
        child = spawn(program, args, options);
        return child;
      }
      if (helper) return spawn(program, args, options);
      helper = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000);"], options);
      recordHelperStarted(options.signal);
      return helper;
    });
    syncBuiltinESMExports();
    const hasExited = (handle) => handle.exitCode !== null || handle.signalCode !== null;
    t.after(() => {
      replaceTaskkill.mock.restore();
      syncBuiltinESMExports();
      // Do not probe an exited child's PID or re-enter the manager's failed stop.
      for (const handle of [child, helper]) {
        if (handle && !hasExited(handle)) handle.kill();
      }
    });

    const manager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });
    const collector = firstLineCollector();
    const run = manager.runProcess(process.execPath, ["-e", "console.log(process.pid); setInterval(() => {}, 1000);"], {
      env: process.env,
      onStdout: collector.onStdout,
    });
    await collector.line;

    t.mock.timers.enable({ apis: ["setTimeout"] });
    const timedOut = /waiting for process .* to terminate/;
    const stopped = assert.rejects(manager.terminateAllProcesses(), timedOut);
    const helperSignal = await helperStarted;
    const helperExit = new Promise((resolve) => helper.once("exit", resolve));
    if (childExits) {
      child.kill();
      await run;
    }
    // The backend must report failure within the desktop's five-second shutdown budget.
    t.mock.timers.tick(5000);
    assert.ok(helperSignal.aborted, "the stalled helper was aborted within the desktop shutdown budget");
    await stopped;
    assert.equal(await helperExit, null, "the stalled helper was killed, not allowed to exit normally");
    t.mock.timers.reset();

    if (childExits) {
      await assert.rejects(manager.terminateAllProcesses(), timedOut);
    } else {
      assert.ok(!hasExited(child), "the timed-out stop did not kill the original process");
      await manager.terminateAllProcesses();
      assert.notEqual((await run).exitCode, 0);
      assert.ok(hasExited(child), "retry stopped the original process");
    }
  });
}

test("process manager resolves when the direct child exits even if a descendant holds the pipes", posixOnly, async () => {
  const manager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536, terminationGraceMs: 300 });
  const startedAt = Date.now();

  const result = await manager.runProcess("/bin/sh", ["-c", "sleep 6 & echo $!; echo done"], { env: process.env });

  assert.ok(Date.now() - startedAt < 2000, `resolved after ${Date.now() - startedAt}ms`);
  assert.equal(result.exitCode, 0);
  const [backgroundPID, done] = result.stdout.trim().split("\n");
  assert.equal(done, "done");
  assert.ok(processExists(Number(backgroundPID)), "background descendant is still running");
  await manager.terminateAllProcesses();
  assert.ok(await waitFor(() => !processExists(Number(backgroundPID))), "lingering descendants are still tracked for shutdown");
});

test("Windows admin launcher script quotes arguments and keeps stderr encoding consistent", () => {
  const script = windowsAdminLauncherScript(
    { executable: "C:\\Tools\\run'it.exe", args: ["--name", "O'Brien", "C:\\Path With Spaces\\input.txt"] },
    { TOOL_HOME: "C:\\Tool's Home", REMOVE_ME: undefined },
    "C:\\Temp\\stdout.txt",
    "C:\\Temp\\stderr.txt",
    "C:\\Temp\\exit-code.txt",
  );

  assert.match(script, /Set-Item -LiteralPath 'Env:\\TOOL_HOME' -Value 'C:\\Tool''s Home'/);
  assert.match(script, /Remove-Item -LiteralPath 'Env:\\REMOVE_ME' -ErrorAction SilentlyContinue/);
  assert.match(script, /Start-Process -FilePath 'C:\\Tools\\run''it.exe' `/);
  assert.match(script, /-ArgumentList '--name O''Brien "C:\\Path With Spaces\\input.txt"' `/);
  assert.match(script, /-RedirectStandardOutput 'C:\\Temp\\stdout.txt' `/);
  assert.match(script, /-RedirectStandardError 'C:\\Temp\\stderr.txt' `/);
  assert.match(script, /\$process\.WaitForExit\(\)/);
  assert.doesNotMatch(script, /-Wait `/);
  // A failed command must not read as success: the handle keeps ExitCode readable, and a missing one fails.
  assert.match(script, /\$null = \$process\.Handle\n  \$process\.WaitForExit\(\)/);
  assert.match(script, /\$exitCode = if \(\$process\.ExitCode -is \[int\]\) { \$process\.ExitCode } else { .*; 1 }/);
  assert.doesNotMatch(script, /else { 0 }/);
  assert.match(script, /\$_ \| Out-File -FilePath 'C:\\Temp\\stderr.txt' -Append -Encoding utf8/);
  assert.match(script, /Set-Content -LiteralPath 'C:\\Temp\\exit-code.txt' -Value \$exitCode -Encoding ascii/);
});

test("Windows admin scripts preserve all five PowerShell apostrophe forms (#1902)", async () => {
  const name = "O'Connor\u2018s\u2019 notes\u201a\u201b";
  const escaped = "O''Connor\u2018\u2018s\u2019\u2019 notes\u201a\u201a\u201b\u201b";
  const stdoutPath = "C:\\Temp\\stdout.txt";
  const stderrPath = "C:\\Temp\\stderr.txt";
  const exitCodePath = "C:\\Temp\\exit-code.txt";
  const command = { executable: `C:\\Tools\\${name}.exe`, args: [name] };
  const script = windowsAdminLauncherScript(command, { USER_LABEL: name }, stdoutPath, stderrPath, exitCodePath);
  const wrapper = windowsAdminWrapperScript("C:\\Temp\\launch.ps1", stdoutPath, stderrPath, exitCodePath, `C:\\${name}`);

  assert.ok(script.includes(`-FilePath 'C:\\Tools\\${escaped}.exe'`));
  assert.ok(script.includes(`-ArgumentList '"${escaped}"'`));
  assert.ok(script.includes(`-Value '${escaped}'`));
  assert.ok(wrapper.includes(`-WorkingDirectory 'C:\\${escaped}'`));
});

test("Windows admin launcher declares UTF-8 to Windows PowerShell (#1902)", async () => {
  const elevated = await windowsAdminCommand({ executable: "example.exe", args: ["O\u2019Connor"] }, {});
  try {
    const wrapper = elevated.command.args.at(-1);
    // The launcher shares its directory with the wrapper's stdout capture.
    const stdoutPath = /Write-NewFileContent -Path '((?:[^']|'')*stdout\.txt)'/.exec(wrapper)?.[1];
    assert.ok(stdoutPath);
    const launcher = await readFile(path.join(path.dirname(stdoutPath.replace(/(['\u2018-\u201b])\1/g, "$1")), "launch.ps1"), "utf8");
    assert.ok(launcher.startsWith("\uFEFF"));
    assert.ok(launcher.includes("O\u2019\u2019Connor"));
  }
  finally {
    await elevated.cleanup();
  }
});

test("Windows admin wrapper script quotes launcher path and streams output files", () => {
  const script = windowsAdminWrapperScript(
    "C:\\Temp\\launch 'quoted'.ps1",
    "C:\\Temp\\stdout.txt",
    "C:\\Temp\\stderr.txt",
    "C:\\Temp\\exit-code.txt",
    "C:\\Working Dir",
  );

  assert.match(script, /-ArgumentList '-NoProfile -ExecutionPolicy Bypass -File "C:\\Temp\\launch ''quoted''.ps1"'/);
  assert.match(script, /-WorkingDirectory 'C:\\Working Dir'/);
  assert.match(script, /function Write-NewFileContent/);
  assert.match(script, /\$fileEncoding = \[System\.Text\.UTF8Encoding\]::new\(\$false\)/);
  assert.match(script, /\$offset = if \(\$Position\.Value -eq 0 -and \$read -ge 3 -and \$buffer\[0\] -eq 0xef -and \$buffer\[1\] -eq 0xbb -and \$buffer\[2\] -eq 0xbf\) { 3 } else { 0 }/);
  assert.match(script, /Write-NewFileContent -Path 'C:\\Temp\\stdout.txt' -Position \(\[ref\]\$stdoutPosition\) -IsError \$false/);
  assert.match(script, /Write-NewFileContent -Path 'C:\\Temp\\stderr.txt' -Position \(\[ref\]\$stderrPosition\) -IsError \$true/);
  assert.match(script, /\$_ \| Out-File -FilePath 'C:\\Temp\\stderr.txt' -Append -Encoding utf8/);
  assert.match(script, /\$exitCode = if \(Test-Path -LiteralPath 'C:\\Temp\\exit-code.txt'\)/);
  assert.match(script, /elseif \(\$null -ne \$process -and \$process\.ExitCode -is \[int\]\) { \$process\.ExitCode } else { \[Console\]::Error\.WriteLine\('Admin command did not write an exit code\.'\); 1 }/);
});

test("Windows admin wrapper script supports scheduled task automation mode", () => {
  const script = windowsAdminWrapperScript(
    "C:\\Temp With Spaces\\launch.ps1",
    "C:\\Temp\\stdout.txt",
    "C:\\Temp\\stderr.txt",
    "C:\\Temp\\exit-code.txt",
    "C:\\Working Dir",
    {
      mode: "scheduled-task",
      taskName: "WGS Extract GUI Admin Broker",
      queueDirectory: "C:\\Temp Queue",
    },
  );

  assert.match(script, /\$requestDirectory = 'C:\\Temp Queue'/);
  assert.match(script, /launcherPath = 'C:\\Temp With Spaces\\launch\.ps1'/);
  assert.match(script, /workingDirectory = 'C:\\Working Dir'/);
  assert.match(script, /& schtasks\.exe \/Run \/TN 'WGS Extract GUI Admin Broker'/);
  assert.match(script, /\$adminCommandCompleted = Test-Path -LiteralPath 'C:\\Temp\\exit-code\.txt'/);
  assert.doesNotMatch(script, /-Verb RunAs/);
});

test("Windows admin wrapper script adds a deadline when a timeout is provided", () => {
  const script = windowsAdminWrapperScript(
    "C:\\Temp\\launch.ps1",
    "C:\\Temp\\stdout.txt",
    "C:\\Temp\\stderr.txt",
    "C:\\Temp\\exit-code.txt",
    undefined,
    {
      mode: "scheduled-task",
      taskName: "WGS Extract GUI Admin Broker",
      queueDirectory: "C:\\Temp Queue",
    },
    5_000,
  );

  assert.match(script, /\$deadline = \(Get-Date\)\.AddSeconds\(5\)/);
  assert.match(script, /Admin command did not complete before the process timeout\./);
});

test("#2647: launchExternalProcess spawns detached outside processManager and reports immediate errors", async (t) => {
  const realSpawn = childProcess.spawn;
  const spawned = [];
  const spawnOptions = [];
  const mockSpawn = t.mock.method(childProcess, "spawn", (program, args, options) => {
    spawnOptions.push({ program, args, options });
    const child = realSpawn(program, args, options);
    spawned.push(child);
    return child;
  });
  syncBuiltinESMExports();
  t.after(() => {
    mockSpawn.mock.restore();
    syncBuiltinESMExports();
    for (const child of spawned) {
      if (child.pid != null && processExists(child.pid)) {
        try {
          process.kill(child.pid, process.platform === "win32" ? undefined : "SIGKILL");
        } catch {
          // Already exited.
        }
      }
    }
  });

  const manager = createProcessManager({ maxOutputBytes: 1_048_576, maxErrorBytes: 65_536 });
  const startedAt = Date.now();
  await launchExternalProcess(process.execPath, ["-e", "setInterval(() => {}, 1000)"], {
    showWindow: true,
    explorer: false,
  });
  const elapsed = Date.now() - startedAt;
  assert.ok(elapsed < 2000, `launchExternalProcess should resolve without waiting for the external app (${elapsed}ms)`);
  assert.equal(spawnOptions.length, 1);
  assert.equal(spawnOptions[0].options.detached, true);
  assert.equal(spawnOptions[0].options.stdio, "ignore");
  assert.equal(spawnOptions[0].options.shell, false);
  assert.equal(spawnOptions[0].options.windowsHide, false);

  const externalPid = spawned[0].pid;
  assert.ok(externalPid != null && processExists(externalPid), "external app stays alive after launcher settles");
  await manager.terminateAllProcesses();
  assert.equal(processExists(externalPid), true, "processManager.terminateAllProcesses must not kill detached external apps");

  // Immediate spawn failures (ENOENT) and immediate non-zero exits are reported.
  await assert.rejects(
    launchExternalProcess(path.join(path.sep, "nonexistent-wgse-opener-2647"), ["file.txt"]),
    /ENOENT|spawn/i,
  );
  await assert.rejects(
    launchExternalProcess(process.execPath, ["-e", "process.exit(4)"], {
      failureMessage: (code) => `opener failed (exit ${code})`,
    }),
    /opener failed \(exit 4\)/,
  );
});

test("#2647: revealCommand formats Windows Explorer /select verbatim and validates unsafe characters", () => {
  const spaced = "C:\\Path With Spaces\\wgs-extract\\report.html";
  assert.deepEqual(revealCommand(spaced, "win32"), {
    opener: "explorer.exe",
    args: [`/select,"${spaced}"`],
    windowsVerbatimArguments: true,
  });
  assert.throws(() => revealCommand('C:\\Path With "Quotes"\\report.html', "win32"), /cannot be revealed/i);
  assert.throws(() => revealCommand("C:\\Path With\nNewline\\report.html", "win32"), /cannot be revealed/i);
  assert.deepEqual(revealCommand("/tmp/my folder/report.html", "darwin"), {
    opener: "/usr/bin/open",
    args: ["-R", "/tmp/my folder/report.html"],
  });
  assert.deepEqual(revealCommand("/tmp/my folder/report.html", "linux"), {
    opener: "xdg-open",
    args: ["/tmp/my folder"],
  });
});
