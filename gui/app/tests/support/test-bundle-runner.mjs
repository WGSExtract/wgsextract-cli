import { execFile } from "node:child_process";
import { readFile } from "node:fs/promises";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

/**
 * Execute `wgsextractd test-bundle` and parse the resulting JSON report.
 * When `reportPath` is missing or unreadable (for example, if spawning or
 * starting the daemon failed before writing a report), throw a diagnostic error
 * including the exit code/signal, error message, stdout, stderr, and log file.
 */
export async function runTestBundle({
  daemonPath,
  args,
  reportPath,
  logPath,
  execFileImpl = execFileAsync,
}) {
  let status = 0;
  let execError = null;
  let stdout = "";
  let stderr = "";
  try {
    const result = await execFileImpl(daemonPath, args, { encoding: "utf8" });
    stdout = typeof result?.stdout === "string" ? result.stdout : "";
    stderr = typeof result?.stderr === "string" ? result.stderr : "";
  } catch (error) {
    execError = error;
    status = typeof error?.code === "number" ? error.code : 1;
    stdout = typeof error?.stdout === "string" ? error.stdout : "";
    stderr = typeof error?.stderr === "string" ? error.stderr : "";
  }

  let report;
  try {
    report = JSON.parse(await readFile(reportPath, "utf8"));
  } catch (reportError) {
    const details = [
      `wgsextractd test-bundle did not produce a valid report at ${reportPath} (${reportError.message})`,
      `daemon: ${daemonPath}`,
      `code: ${execError ? String(execError.code ?? status) : String(status)}`,
    ];
    if (execError?.signal) {
      details.push(`signal: ${execError.signal}`);
    }
    if (execError?.message) {
      details.push(`error: ${execError.message}`);
    }
    if (stderr.trim()) {
      details.push(`stderr:\n${stderr.trim()}`);
    }
    if (stdout.trim()) {
      details.push(`stdout:\n${stdout.trim()}`);
    }
    if (logPath) {
      const logText = await readFile(logPath, "utf8").catch(() => "");
      if (logText.trim()) {
        details.push(`log (${logPath}):\n${logText.trim()}`);
      }
    }
    throw new Error(details.join("\n"), { cause: execError ?? reportError });
  }

  return { status, report, stdout, stderr, execError };
}
