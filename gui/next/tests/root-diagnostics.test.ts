import assert from "node:assert/strict";
import test from "node:test";
import { LibraryError } from "../src/library-edit.ts";
import { folderDiagnosticError, rootDiagnosticMessage } from "../src/root-diagnostics.ts";

test("folder scan link errors name the selected folder and suggested target", () => {
  assert.equal(
    folderDiagnosticError(new LibraryError(403, "folder_link", "/private/tmp/data"), "/tmp/data"),
    "/tmp/data: This folder is a link. Choose the real folder instead: /private/tmp/data"
  );
});
test("redacted links have an action without invented paths", () => {
  assert.equal(rootDiagnosticMessage({ reason: "link" }), "This folder is a link. Choose the real folder instead.");
  assert.equal(folderDiagnosticError(new LibraryError(403, "path_not_allowed"), "/data"), undefined);
});
