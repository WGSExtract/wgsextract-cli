import assert from "node:assert/strict";
import test from "node:test";
import { LibraryError } from "../src/library-edit.ts";
import { folderDiagnosticError, rootDiagnosticMessage } from "../src/root-diagnostics.ts";

test("folder scan link errors name the selected folder and suggested target", () => {
  assert.equal(
    folderDiagnosticError(
      new LibraryError(403, "path_not_allowed", undefined, { reason: "link", suggested_folder: "/private/tmp/data" }),
      "/tmp/data"
    ),
    "/tmp/data: This folder is a link. Choose the real folder instead: /private/tmp/data"
  );
});
test("redacted links have an action without invented paths", () => {
  assert.equal(rootDiagnosticMessage({ reason: "link" }), "This folder is a link. Choose the real folder instead.");
  assert.equal(folderDiagnosticError(new LibraryError(403, "path_not_allowed"), "/data"), undefined);
});

test("scan error transport preserves its code and carries an optional explanation", async () => {
  const { desktopProblem } = await import("../src/desktop-api.ts");
  const problem = await desktopProblem(
    new Response(
      JSON.stringify({
        error: { code: "path_not_allowed", message: "existing refusal" },
        folder_diagnostic: { reason: "link", root: "/tmp/data", suggested_folder: "/private/tmp/data" },
      })
    )
  );
  assert.equal(problem.code, "path_not_allowed");
  assert.equal(problem.folderDiagnostic?.suggested_folder, "/private/tmp/data");
  const original = await desktopProblem(
    new Response(JSON.stringify({ error: { code: "path_not_allowed", message: "Outside allowed folders" } }))
  );
  assert.equal(original.folderDiagnostic, undefined);
});
