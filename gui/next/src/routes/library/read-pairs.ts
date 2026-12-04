type Entry = { name: string };
export type ReadGroup<T> = { name: string; files: T[] };

// A pair is a naming hint, not a validation of the reads. Only merge an
// unambiguous R1/R2 in the same folder (and, in the Library, with the same owner).
export function readGroups<T extends Entry>(files: T[], folder: (file: T) => string | undefined): ReadGroup<T>[] {
  const keys = new Map<T, string>();
  const mates = new Map<string, { side: string; file: T; name: string }[]>();
  for (const file of files) {
    const location = folder(file);
    const match = /^(.*[._-])R([12])((?:[._-]\d+)?\.(?:fastq|fq)(?:\.(?:gz|bgz))?)$/i.exec(file.name);
    if (location === undefined || !match) continue;
    const [, prefix, side, suffix] = match;
    const key = JSON.stringify([location, prefix, suffix]);
    keys.set(file, key);
    const list = mates.get(key) ?? [];
    list.push({ side, file, name: `${prefix}R1/R2${suffix}` });
    mates.set(key, list);
  }
  const used = new Set<T>();
  return files.flatMap((file) => {
    if (used.has(file)) return [];
    const pair = mates.get(keys.get(file) ?? "");
    if (pair?.length === 2 && pair[0].side !== pair[1].side) {
      pair.forEach(({ file }) => used.add(file));
      return [{ name: pair[0].name, files: pair.map(({ file }) => file) }];
    }
    return [{ name: file.name, files: [file] }];
  });
}

export function parentPath(path: string) {
  const portable = /^[a-z]:[\\/]/i.test(path) ? path.replaceAll("\\", "/") : path;
  return portable.slice(0, portable.lastIndexOf("/") + 1);
}
