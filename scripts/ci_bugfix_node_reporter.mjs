// Keep file-level runner failures separate from failures inside a named test,
// and attribute genuine descendant test-code failures to their enclosing case.
import { relative } from "node:path";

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
        nesting: data.nesting ?? 0,
        descendantFailMessage: null,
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
    const fileResult =
      data.line === 1 && data.column === 1 && data.name === file;
    const error = data.details?.error;
    let message = error?.message ?? "";
    let status;
    if (type === "test:pass") {
      if (fileResult || data.details?.type === "suite") continue;
      status = data.skip || data.todo ? "skip" : "pass";
    } else if (error?.failureType === "subtestsFailed") {
      if (
        !fileResult &&
        data.details?.type !== "suite" &&
        !data.todo &&
        frame?.descendantFailMessage !== null &&
        frame?.descendantFailMessage !== undefined
      ) {
        status = "fail";
        message = frame.descendantFailMessage;
      } else {
        continue; // Only genuine descendant test-code failures count as red.
      }
    } else if (error?.failureType === "testTimeoutFailure") {
      status = "timeout";
    } else if (
      fileResult ||
      error?.failureType !== "testCodeFailure" ||
      frame?.descendantHookFailed ||
      /^(?:(?:ERR_)?MODULE_NOT_FOUND|ERR_PACKAGE_(?:IMPORT_NOT_DEFINED|PATH_NOT_EXPORTED)|ERR_UNSUPPORTED_DIR_IMPORT)$/.test(
        error?.cause?.code ?? "",
      ) ||
      /does not provide an export named/.test(message) ||
      /^(?:browserType\.launch:|Preview (?:exited|did not start)|Failed to warm Vite)/.test(
        message,
      )
    ) {
      status = "error";
    } else {
      status = data.todo ? "skip" : "fail";
    }

    if (parentFrame) {
      if (error?.failureType === "hookFailed") {
        parentFrame.descendantHookFailed = true;
      }
      if (status === "fail" && parentFrame.descendantFailMessage === null) {
        parentFrame.descendantFailMessage = message
          ? `${data.name}: ${message}`
          : data.name;
      }
    }

    yield (
      JSON.stringify({
        file,
        name: data.name,
        line: data.line,
        column: data.column,
        status,
        message,
      }) + "\n"
    );
  }
}
