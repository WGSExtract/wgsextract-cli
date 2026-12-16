import type { GenomeFile } from "../../library.ts";
import { isDfasta } from "./model.ts";

export type StorageCategoryId = "alignment" | "fastq" | "variant" | "microarray" | "dfasta" | "other";

export const STORAGE_CATEGORY_ORDER: readonly StorageCategoryId[] = [
  "fastq",
  "alignment",
  "variant",
  "microarray",
  "dfasta",
  "other",
];

export type StorageFileInput = Pick<GenomeFile, "id" | "status"> & {
  tag?: string;
  kind?: string;
  size_gb?: number;
  size_bytes?: number;
  compressed_copy_id?: string;
};

export interface StorageCategory {
  id: StorageCategoryId;
  count: number;
  bytes: number;
  share: number;
}

export interface StorageBreakdown {
  categories: StorageCategory[];
  totalCount: number;
  totalBytes: number;
  onlineOnlyCount: number;
  onlineOnlyBytes: number;
}

const categoryRank = new Map<StorageCategoryId, number>(STORAGE_CATEGORY_ORDER.map((id, index) => [id, index]));

export function classifyStorageCategory(file: Pick<StorageFileInput, "tag" | "kind">): StorageCategoryId {
  const raw = file.tag?.trim() || file.kind?.trim() || "";
  const upper = raw.toUpperCase();
  if (upper === "BAM" || upper === "CRAM") return "alignment";
  if (upper === "FASTQ") return "fastq";
  if (upper === "VCF" || upper === "GVCF" || upper === "BCF") return "variant";
  if (upper === "RAW" || upper === "KIT") return "microarray";
  if (raw && isDfasta({ tag: raw })) return "dfasta";
  return "other";
}

function fileBytes(file: Pick<StorageFileInput, "size_bytes" | "size_gb">): number {
  if (typeof file.size_bytes === "number" && Number.isFinite(file.size_bytes) && file.size_bytes > 0) {
    return file.size_bytes;
  }
  if (typeof file.size_gb === "number" && Number.isFinite(file.size_gb) && file.size_gb > 0) {
    return Math.round(file.size_gb * 1e9);
  }
  return 0;
}

export function summarizeStorageBreakdown(files: readonly StorageFileInput[]): StorageBreakdown {
  const seen = new Set<string>();
  const totals = new Map<StorageCategoryId, { count: number; bytes: number }>();
  let totalCount = 0;
  let totalBytes = 0;
  let onlineOnlyCount = 0;
  let onlineOnlyBytes = 0;

  for (const file of files) {
    if (file.id) {
      if (seen.has(file.id)) continue;
      seen.add(file.id);
    }
    if (file.status === "being_made") continue;

    const size = fileBytes(file);
    if (file.status === "online_only") {
      onlineOnlyCount += 1;
      onlineOnlyBytes += size;
      continue;
    }
    if (size <= 0) continue;

    const category = classifyStorageCategory(file);
    const entry = totals.get(category) ?? { count: 0, bytes: 0 };
    entry.count += 1;
    entry.bytes += size;
    totals.set(category, entry);
    totalCount += 1;
    totalBytes += size;
  }

  const categories: StorageCategory[] = [...totals.entries()]
    .filter(([, entry]) => entry.bytes > 0)
    .map(([id, entry]) => ({
      id,
      count: entry.count,
      bytes: entry.bytes,
      share: totalBytes > 0 ? entry.bytes / totalBytes : 0,
    }))
    .sort(
      (left, right) =>
        right.bytes - left.bytes ||
        (categoryRank.get(left.id) ?? STORAGE_CATEGORY_ORDER.length) -
          (categoryRank.get(right.id) ?? STORAGE_CATEGORY_ORDER.length)
    );

  return {
    categories,
    totalCount,
    totalBytes,
    onlineOnlyCount,
    onlineOnlyBytes,
  };
}
