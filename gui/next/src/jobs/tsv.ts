export type TsvRow = Map<string, string>;

/** Rows of a saved table with a header, or undefined when a required column is missing. */
export function tsvRows(text: string | undefined, required: readonly string[]): TsvRow[] | undefined {
  const lines = text?.trimStart().split(/\r?\n/);
  const header = lines?.shift()?.replace(/^#/, "").split("\t");
  if (!lines || !header || !required.every((key) => header.includes(key))) return;
  return lines.flatMap((line) => {
    if (!line) return [];
    const cells = line.split("\t");
    return cells.length === header.length ? [new Map(header.map((key, i) => [key, cells[i] ?? ""]))] : [];
  });
}

export function tsvNumber(row: TsvRow, key: string) {
  const value = row.get(key);
  if (value?.trim() && Number.isFinite(Number(value))) return Number(value);
}
