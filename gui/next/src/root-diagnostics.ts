import { DesktopApiError } from "./desktop-api.ts";
import type { RootDiagnostic } from "./library.ts";
import { message } from "./locale.ts";

const reasonKeys = {
  link: "next.libraryFolder.link",
  missing: "next.libraryFolder.missing",
  unreadable: "next.libraryFolder.unreadable",
} as const;

export function rootDiagnosticMessage(diagnostic: RootDiagnostic): string {
  const explanation =
    diagnostic.reason === "link" && diagnostic.suggested_folder
      ? message("next.libraryFolder.linkTarget", { folder: diagnostic.suggested_folder })
      : message(reasonKeys[diagnostic.reason]);
  return diagnostic.root ? `${diagnostic.root}: ${explanation}` : explanation;
}

export function folderDiagnosticError(error: unknown, root: string): string | undefined {
  if (!(error instanceof DesktopApiError)) return;
  const reason = error.code?.replace(/^folder_/, "");
  if (reason !== "link" && reason !== "missing" && reason !== "unreadable") return;
  return rootDiagnosticMessage({ root, reason, suggested_folder: error.path });
}
