// Keep file-level runner failures separate from failures inside a named test,
// preserve outer + descendant subtest identity, and classify harness setup
// errors and timeouts separately from assertion failures.
import { relative } from "node:path";

const MODULE_ERROR_CODES =
  /^(?:(?:ERR_)?MODULE_NOT_FOUND|ERR_PACKAGE_(?:IMPORT_NOT_DEFINED|PATH_NOT_EXPORTED)|ERR_UNSUPPORTED_DIR_IMPORT)$/;
const HARNESS_ERROR_PREFIXES =
  /^(?:browserType\.launch:|Preview (?:exited|did not start|aborted|failed to bind)|Failed to warm Vite)/;
const TIMEOUT_MESSAGE = /\bTimeout \d+(?:\.\d+)?\s*m?s exceeded\b/;

function isTimeoutError(error, message) {
  const cause = error?.cause;
  return (
    error?.failureType === "testTimeoutFailure" ||
    cause?.name === "TimeoutError" ||
    cause?.code === "ERR_TEST_TIMEOUT" ||
    TIMEOUT_MESSAGE.test(message)
  );
}

function isSetupOrLoadError(error, message) {
  const cause = error?.cause;
  return (
    cause?.name === "PreviewSetupError" ||
    cause?.code === "ERR_PREVIEW_SETUP" ||
    MODULE_ERROR_CODES.test(cause?.code ?? "") ||
    /does not provide an export named/.test(message) ||
    HARNESS_ERROR_PREFIXES.test(message)
  );
}

export default async function* (events) {
  const stacks = new Map();
  for await (const { type, data } of events) {
    if (type === "test:stderr") process.stderr.write(data.message);
    if (!data?.file) continue;
    const file = relative(process.cwd(), data.file).replaceAll("\\", "/");
    if (type === "test:start") {
      let stack = stacks.get(file);
      if (!stack) {
        stack = [];
        stacks.set(file, stack);
      }
      stack.push({
        name: data.name,
        line: data.line,
        column: data.column,
        nesting: data.nesting ?? 0,
        descendantHookFailed: false,
      });
      continue;
    }
    if (type !== "test:pass" && type !== "test:fail") continue;

    const stack = stacks.get(file) ?? [];
    const nesting = data.nesting ?? 0;
    let frame = null;
    while (stack.length > 0 && stack[stack.length - 1].nesting >= nesting) {
      const popped = stack.pop();
      if (popped.nesting === nesting) {
        frame = popped;
        break;
      }
    }
    const parentFrame = stack.length > 0 ? stack[stack.length - 1] : null;
    const rootFrame = stack.length > 0 ? stack[0] : null;
    const fileResult =
      data.line === 1 && data.column === 1 && data.name === file;
    const error = data.details?.error;
    const message = error?.message ?? "";
    let status;
    if (type === "test:pass") {
      if (fileResult || data.details?.type === "suite") continue;
      status = data.skip || data.todo ? "skip" : "pass";
    } else if (error?.failureType === "subtestsFailed") {
      // Descendant failures carry their own outer :: child identity so HEAD
      // must pass the exact failing descendant rather than skipping or
      // omitting it.
      if (parentFrame && frame?.descendantHookFailed) {
        parentFrame.descendantHookFailed = true;
      }
      continue;
    } else if (isTimeoutError(error, message)) {
      status = "timeout";
    } else if (
      fileResult ||
      error?.failureType !== "testCodeFailure" ||
      frame?.descendantHookFailed ||
      isSetupOrLoadError(error, message)
    ) {
      status = "error";
    } else {
      status = data.todo ? "skip" : "fail";
    }

    if (
      parentFrame &&
      (error?.failureType === "hookFailed" || frame?.descendantHookFailed)
    ) {
      parentFrame.descendantHookFailed = true;
    }

    const fullName =
      stack.length > 0
        ? [...stack.map((ancestor) => ancestor.name), data.name].join(" :: ")
        : data.name;
    const outer = rootFrame ?? {
      name: data.name,
      line: data.line,
      column: data.column,
    };

    yield (
      JSON.stringify({
        file,
        name: fullName,
        line: data.line,
        column: data.column,
        outer_name: outer.name,
        outer_line: outer.line,
        outer_column: outer.column,
        file_level: fileResult,
        status,
        message,
      }) + "\n"
    );
  }
}
