import type { GenomeFile, Person } from "./library.ts";
import { message, plural } from "./locale.ts";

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
