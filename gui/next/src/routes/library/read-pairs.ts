import { fastqReadName, numericRepeat } from "./read-names.ts";

type Entry = { name: string };
export type ReadGroup<T> = { name: string; files: [T] | [T, T]; numericRepeat?: true };

// A pair is a naming hint, not a validation of the reads. Only merge an
// unambiguous R1/R2 in the same folder (and, in the Library, with the same owner).
export function readGroups<T extends Entry>(files: T[], folder: (file: T) => string | undefined): ReadGroup<T>[] {
  const keys = new Map<T, string>();
  type Member = { read: NonNullable<ReturnType<typeof fastqReadName>>; file: T };
  const mates = new Map<string, Member[]>();
  const repeats = new Map<string, (Member & { repeat: NonNullable<ReturnType<typeof numericRepeat>> })[]>();
  for (const file of files) {
    const location = folder(file);
    if (location === undefined) continue;
    const read = fastqReadName(file.name);
    if (!read) continue;
    const key = JSON.stringify([location, read.family, read.extension]);
    keys.set(file, key);
    const list = mates.get(key) ?? [];
    list.push({ read, file });
    mates.set(key, list);
    const repeat = numericRepeat(read);
    if (repeat) {
      // Count case variants as competitors, but never merge different sample spellings.
      const repeatKey = JSON.stringify([location, repeat.family.toLowerCase()]);
      const group = repeats.get(repeatKey) ?? [];
      group.push({ read, file, repeat });
      repeats.set(repeatKey, group);
    }
  }
  const numericPairs = new Map<T, ReadGroup<T>>();
  for (const group of repeats.values()) {
    const [a, b] = group;
    if (group.length !== 2 || !a?.repeat.matches || !b?.repeat.matches) continue;
    if (a.repeat.family !== b.repeat.family || a.read.extension !== b.read.extension || a.read.side === b.read.side)
      continue;
    const [first, second] = a.read.side === 1 ? [a, b] : [b, a];
    const pair: ReadGroup<T> = { name: first.repeat.label, files: [first.file, second.file], numericRepeat: true };
    numericPairs.set(a.file, pair);
    numericPairs.set(b.file, pair);
  }
  const used = new Set<T>();
  return files.flatMap<ReadGroup<T>>((file) => {
    if (used.has(file)) return [];
    const numeric = numericPairs.get(file);
    if (numeric) {
      for (const member of numeric.files) used.add(member);
      return [numeric];
    }
    const pair = mates.get(keys.get(file) ?? "");
    const [a, b] = pair ?? [];
    if (pair?.length === 2 && a && b && a.read.side !== b.read.side) {
      const [first, second] = a.read.side === 1 ? [a, b] : [b, a];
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
