// Keep file-level runner failures separate from failures inside a named test.
import { relative } from "node:path";

export default async function* (events) {
  for await (const { type, data } of events) {
    if (type === "test:stderr") process.stderr.write(data.message);
    if (type !== "test:pass" && type !== "test:fail") continue;
    if (!data.file) continue;
    const file = relative(process.cwd(), data.file).replaceAll("\\", "/");
    const fileResult =
      data.line === 1 && data.column === 1 && data.name === file;
    const error = data.details?.error;
    const message = error?.message ?? "";
    let status;
    if (type === "test:pass") {
      if (fileResult || data.details?.type === "suite") continue;
      status = data.skip || data.todo ? "skip" : "pass";
    } else if (error?.failureType === "subtestsFailed") {
      continue; // The failed subtests themselves are reported separately.
    } else if (error?.failureType === "testTimeoutFailure") {
      status = "timeout";
    } else if (
      fileResult ||
      error?.failureType !== "testCodeFailure" ||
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
