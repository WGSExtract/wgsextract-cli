// Keep file-level runner failures separate from failures inside a named test,
// preserve structured outer + descendant subtest ancestry across declaration
// files, emit identity-only container records so repeated container invocations
// are marked ambiguous, and classify harness setup errors and timeouts
// separately from assertion failures.
import { relative } from "node:path";

const MODULE_ERROR_CODES =
  /^(?:(?:ERR_)?MODULE_NOT_FOUND|ERR_PACKAGE_(?:IMPORT_NOT_DEFINED|PATH_NOT_EXPORTED)|ERR_UNSUPPORTED_DIR_IMPORT)$/;
const HARNESS_ERROR_PREFIXES =
  /^(?:browserType\.launch:|Preview (?:exited|did not start|aborted|failed to bind)|Failed to warm Vite)/;
const TIMEOUT_MESSAGE = /\bTimeout \d+(?:\.\d+)?\s*m?s exceeded\b/;

function errorChain(root) {
  const seen = new Set();
  const chain = [];
  let current = root;
  while (current && typeof current === "object" && !seen.has(current)) {
    seen.add(current);
    chain.push(current);
    current = current.cause;
  }
  return chain;
}

function unwrappedCauses(error) {
  if (
    error?.code === "ERR_TEST_FAILURE" &&
    error.cause &&
    typeof error.cause === "object"
  ) {
    return errorChain(error.cause);
  }
  return errorChain(error);
}

function isAssertionError(error) {
  return error?.code === "ERR_ASSERTION" || error?.name === "AssertionError";
}

function isTimeoutError(error) {
  if (error?.failureType === "testTimeoutFailure") return true;
  for (const entry of unwrappedCauses(error)) {
    if (entry.name === "TimeoutError" || entry.code === "ERR_TEST_TIMEOUT") {
      return true;
    }
    if (!isAssertionError(entry) && TIMEOUT_MESSAGE.test(entry.message ?? "")) {
      return true;
    }
  }
  return false;
}

function isSetupOrLoadError(error) {
  for (const entry of unwrappedCauses(error)) {
    if (
      entry.name === "PreviewSetupError" ||
      entry.code === "ERR_PREVIEW_SETUP" ||
      MODULE_ERROR_CODES.test(entry.code ?? "")
    ) {
      return true;
    }
    if (isAssertionError(entry)) continue;
    const msg = entry.message ?? "";
    if (
      /does not provide an export named/.test(msg) ||
      HARNESS_ERROR_PREFIXES.test(msg)
    ) {
      return true;
    }
  }
  return false;
}

function normalizePath(filePath) {
  return relative(process.cwd(), filePath).replaceAll("\\", "/");
}

export default async function* (events) {
  const stacks = new Map();
  for await (const { type, data } of events) {
    if (type === "test:stderr") process.stderr.write(data.message);
    if (!data?.file) continue;
    const file = normalizePath(data.file);
    // Track parentage by worker entry file (or one stream stack when entryFile
    // is unavailable) rather than declaration file so helper-declared t.test()
    // subtests inherit their enclosing outer test's ancestry.
    const stackKey = data.entryFile ? normalizePath(data.entryFile) : "";
    const nesting = data.nesting ?? 0;
    if (type === "test:start") {
      let stack = stacks.get(stackKey);
      if (!stack) {
        stack = [];
        stacks.set(stackKey, stack);
      }
      while (stack.length > 0 && stack[stack.length - 1].nesting >= nesting) {
        stack.pop();
      }
      stack.push({
        file,
        name: data.name,
        line: data.line,
        column: data.column,
        nesting,
        descendantHookFailed: false,
      });
      continue;
    }
    if (type !== "test:pass" && type !== "test:fail") continue;

    const stack = stacks.get(stackKey) ?? [];
    let frame = null;
    while (stack.length > 0 && stack[stack.length - 1].nesting >= nesting) {
      const popped = stack.pop();
      if (popped.nesting === nesting) {
        frame = popped;
        break;
      }
    }
    const parentFrame = stack.length > 0 ? stack[stack.length - 1] : null;
    const fileResult =
      stack.length === 0 &&
      data.line === 1 &&
      data.column === 1 &&
      data.name === file;
    const error = data.details?.error;
    const message = error?.message ?? "";
    let status;
    if (type === "test:pass") {
      if (fileResult) continue;
      if (data.skip || data.todo) {
        status = "skip";
      } else if (data.details?.type === "suite") {
        status = "container";
      } else {
        status = "pass";
      }
    } else if (error?.failureType === "subtestsFailed") {
      // Descendant failures carry their own structured ancestry so HEAD must
      // pass the exact failing descendant. Still emit skip/todo on the outer
      // test so skipped/todo ancestors invalidate descendant evidence, and emit
      // an identity-only container record so repeated container invocations are
      // marked ambiguous without supplying assertion failure evidence.
      if (parentFrame && frame?.descendantHookFailed) {
        parentFrame.descendantHookFailed = true;
      }
      if (fileResult) continue;
      status = data.skip || data.todo ? "skip" : "container";
    } else if (isTimeoutError(error)) {
      status = "timeout";
    } else if (
      fileResult ||
      error?.failureType !== "testCodeFailure" ||
      frame?.descendantHookFailed ||
      isSetupOrLoadError(error)
    ) {
      status = "error";
    } else {
      status = data.skip || data.todo ? "skip" : "fail";
    }

    if (
      parentFrame &&
      (error?.failureType === "hookFailed" || frame?.descendantHookFailed)
    ) {
      parentFrame.descendantHookFailed = true;
    }

    const ancestry = [
      ...stack.map((ancestor) => ({
        file: ancestor.file,
        name: ancestor.name,
        line: ancestor.line,
        column: ancestor.column,
      })),
      { file, name: data.name, line: data.line, column: data.column },
    ];
    const fullName = ancestry.map((entry) => entry.name).join(" :: ");
    const outer = ancestry[0];

    yield (
      JSON.stringify({
        file: outer.file,
        name: fullName,
        line: data.line,
        column: data.column,
        outer_name: outer.name,
        outer_line: outer.line,
        outer_column: outer.column,
        ancestry,
        file_level: fileResult,
        status,
        message,
      }) + "\n"
    );
  }
}
