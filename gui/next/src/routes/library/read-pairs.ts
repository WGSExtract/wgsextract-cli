import { fastqReadName } from "./read-names.ts";

type Entry = { name: string };
export type ReadGroup<T> = { name: string; files: [T] | [T, T] };

// A pair is a naming hint, not a validation of the reads. Only merge an
// unambiguous R1/R2 in the same folder (and, in the Library, with the same owner).
export function readGroups<T extends Entry>(files: T[], folder: (file: T) => string | undefined): ReadGroup<T>[] {
  const keys = new Map<T, string>();
  const mates = new Map<string, { read: NonNullable<ReturnType<typeof fastqReadName>>; file: T }[]>();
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
  }
  const used = new Set<T>();
  return files.flatMap<ReadGroup<T>>((file) => {
    if (used.has(file)) return [];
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
