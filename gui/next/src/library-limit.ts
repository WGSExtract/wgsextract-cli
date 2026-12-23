import type { GenomeFile, Library, Person } from "./library.ts";
import type { LibraryError } from "./library-edit.ts";
import { message, plural } from "./locale.ts";

export function ownershipProblem(error: LibraryError): string {
  const path = error.path;
  if (!path) return message("next.library.limit.assignment");
  if (error.code === "ownership_restore_failed") return message("next.library.limit.restore", { path });
  if (error.reason === "online_only") return message("next.library.limit.offline", { path });
  if (error.reason === "link") return message("next.library.limit.link", { path });
  if (error.reason === "limit") return message("next.library.limit.bound", { path });
  return message("next.library.limit.unreadable", { path });
}

export function libraryLimitMessage(
  truncated: boolean,
  people: readonly Person[],
  unassigned: readonly GenomeFile[]
): string | undefined {
  if (!truncated) return undefined;
  const count = people.reduce((total, person) => total + person.files.length, unassigned.length);
  return count === 0
    ? message("next.library.limit.none")
    : plural({ one: "next.library.limit.count.one", other: "next.library.limit.count.other" }, count);
}

export function hasOmittedLinkedFiles(library: Library | undefined, ids: readonly string[]): boolean {
  if (!library?.truncated) return false;
  const listed = new Set([...library.people.flatMap(({ files }) => files), ...library.unassigned].map(({ id }) => id));
  return ids.some((id) => !listed.has(id));
}
