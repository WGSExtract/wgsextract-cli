import type { GenomeFile, LibraryReadResult } from "../../library.ts";
import type { BrowseEntry } from "../../library-edit.ts";
import { fastqReadName, numericRepeat } from "./read-names.ts";
import { parentPath } from "./read-pairs.ts";

function exactSelection(file: GenomeFile, entry: BrowseEntry) {
  const selected = file.selection;
  return (
    selected &&
    selected.root === entry.root &&
    selected.path === entry.path &&
    selected.file_version === entry.file_version
  );
}

// A literal mate outside the form must still count against a numeric match.
export function hasNumericCompetitor(files: GenomeFile[], first: BrowseEntry, second: BrowseEntry) {
  const read = fastqReadName(first.name);
  const family = read && numericRepeat(read)?.family.toLowerCase();
  if (!family) return false;
  const folder = parentPath(first.path);
  return files.some((file) => {
    const selected = file.selection;
    if (file.tag !== "FASTQ" || selected?.root !== first.root || parentPath(selected.path) !== folder) return false;
    if (exactSelection(file, first) || exactSelection(file, second)) return false;
    const other = fastqReadName(file.name);
    return other && numericRepeat(other)?.family.toLowerCase() === family;
  });
}

// A matching path or version alone can identify a conflict, not a successful write.
export function confirmedNumericMate(library: LibraryReadResult, personId: string, entry: BrowseEntry) {
  if (
    !personId ||
    !entry.file_version ||
    !library.version ||
    library.stale ||
    library.truncated ||
    library.root_diagnostics?.length
  )
    return;
  const owners = library.people.filter((person) => person.id === personId);
  const [owner] = owners;
  if (!owner || owners.length !== 1 || owner.catalog_unreadable) return;
  const mate = owner.files.find((file) => exactSelection(file, entry));
  if (!mate || mate.tag !== "FASTQ" || mate.ownership_conflict) return;
  const matches = [...library.people.flatMap(({ files }) => files), ...library.unassigned, ...library.unlisted].filter(
    ({ id, selection }) =>
      id === mate.id ||
      selection?.file_version === entry.file_version ||
      (selection?.root === entry.root && selection.path === entry.path)
  );
  return matches.length === 1 ? mate.id : undefined;
}
