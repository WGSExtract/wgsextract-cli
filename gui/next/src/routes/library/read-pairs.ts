type Entry = { name: string };
export type ReadGroup<T> = { name: string; files: [T] | [T, T] };

function readName(name: string) {
  // Match the CLI's whole mate tokens; keep all other sample, run and lane text exact.
  const suffix = /\.(?:f(?:ast)?q(?:\.(?:gz|bgz))?|gz|bgz)$/i.exec(name)?.[0] ?? "";
  const stem = name.slice(0, name.length - suffix.length);
  const explicit = [...stem.matchAll(/(?:^|[._-])(r|read)([12])(?=$|[._-])/gi)];
  if (explicit.length > 1) return;
  const marker = explicit[0] ?? /(?:^|[._-])([12])(?=(?:[._-]\d{3})?$)/.exec(stem);
  if (!marker?.index) return;
  const side = marker.at(-1);
  const token = explicit[0]?.[1] ?? "";
  const head = stem.slice(0, marker.index + 1);
  const tail = stem.slice(head.length + token.length + 1);
  const trimmed = token && /^_val_([12])$/.exec(tail);
  if (trimmed && trimmed[1] !== side) return;
  const after = trimmed ? tail.slice(0, -1) : tail;
  return {
    side,
    stem: [head, token.toLowerCase(), after, Boolean(trimmed), suffix.toLowerCase()],
    label: `${head}${token}1/${token}2${after}${trimmed ? "1/2" : ""}${suffix}`,
  };
}

// A pair is a naming hint, not a validation of the reads. Only merge an
// unambiguous R1/R2 in the same folder (and, in the Library, with the same owner).
export function readGroups<T extends Entry>(files: T[], folder: (file: T) => string | undefined): ReadGroup<T>[] {
  const keys = new Map<T, string>();
  const mates = new Map<string, { read: NonNullable<ReturnType<typeof readName>>; file: T }[]>();
  for (const file of files) {
    const location = folder(file);
    if (location === undefined) continue;
    const read = readName(file.name);
    if (!read) continue;
    const key = JSON.stringify([location, ...read.stem]);
    keys.set(file, key);
    const list = mates.get(key) ?? [];
    list.push({ read, file });
    mates.set(key, list);
  }
  const used = new Set<T>();
  return files.flatMap<ReadGroup<T>>((file) => {
    if (used.has(file)) return [];
    const pair = mates.get(keys.get(file) ?? "");
    const [a, b] = pair ?? [];
    if (pair?.length === 2 && a && b && a.read.side !== b.read.side) {
      const [first, second] = a.read.side === "1" ? [a, b] : [b, a];
      used.add(a.file);
      used.add(b.file);
      return [{ name: first.read.label, files: [first.file, second.file] }];
    }
    return [{ name: file.name, files: [file] }];
  });
}

export function parentPath(path: string) {
  const portable = /^[a-z]:[\\/]/i.test(path) ? path.replaceAll("\\", "/") : path;
  return portable.slice(0, portable.lastIndexOf("/") + 1);
}
