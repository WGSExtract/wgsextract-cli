import type { GenomeFile, Person } from "./library.ts";
import { formatNumber, message } from "./locale.ts";

export function libraryLimitMessage(
  truncated: boolean,
  people: readonly Person[],
  unassigned: readonly GenomeFile[]
): string | undefined {
  if (!truncated) return undefined;
  const count = people.reduce((total, person) => total + person.files.length, unassigned.length);
  return message("next.library.limit.notice", { count: formatNumber(count) });
}
