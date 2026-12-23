import type { ImportItem } from "./library-edit.ts";
import type { Library } from "./library.ts";
import { pathKey } from "./jobs/subjects.ts";

export function importedFilesNotListed(imported: readonly ImportItem[], library: Library | undefined): string[] {
  if (!library?.truncated) return [];
  const listed = new Set(
    [...library.people.flatMap(({ files }) => files), ...library.unassigned].flatMap((file) => {
      const path = file.location ?? file.path;
      return path ? [pathKey(path)] : [];
    })
  );
  return [...new Set(imported.flatMap(({ added }) => added))].filter((path) => !listed.has(pathKey(path)));
}
