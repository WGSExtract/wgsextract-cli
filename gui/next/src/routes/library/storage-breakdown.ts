import type { GenomeFile } from "../../library.ts";
import { isCfasta, isHfasta } from "./model.ts";

export type StorageCategoryId = "alignment" | "fastq" | "variant" | "microarray" | "cfasta" | "hfasta" | "other";

export const STORAGE_CATEGORY_ORDER: readonly StorageCategoryId[] = [
  "fastq",
  "alignment",
  "variant",
  "microarray",
  "cfasta",
  "hfasta",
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

interface StorageCandidate {
  category: StorageCategoryId;
  onlineOnly: boolean;
  size: number;
  tier: 1 | 2 | 3;
}

const categoryRank = new Map<StorageCategoryId, number>(STORAGE_CATEGORY_ORDER.map((id, index) => [id, index]));

export function classifyStorageCategory(file: Pick<StorageFileInput, "tag" | "kind">): StorageCategoryId {
  const raw = file.tag?.trim() || file.kind?.trim() || "";
  const upper = raw.toUpperCase();
  if (upper === "BAM" || upper === "CRAM") return "alignment";
  if (upper === "FASTQ") return "fastq";
  if (upper === "VCF" || upper === "GVCF" || upper === "BCF") return "variant";
  if (upper === "RAW" || upper === "KIT" || upper === "MICROARRAY") return "microarray";
  if (raw && isCfasta({ tag: raw })) return "cfasta";
  if (raw && isHfasta({ tag: raw })) return "hfasta";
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

function toCandidate(file: StorageFileInput): StorageCandidate | undefined {
  if (file.status === "being_made") return undefined;
  const size = fileBytes(file);
  const onlineOnly = file.status === "online_only";
  const tier: 1 | 2 | 3 = !onlineOnly && size > 0 ? 3 : onlineOnly ? 2 : 1;
  return {
    category: classifyStorageCategory(file),
    onlineOnly,
    size,
    tier,
  };
}

function isBetterCandidate(next: StorageCandidate, current: StorageCandidate): boolean {
  if (next.tier !== current.tier) return next.tier > current.tier;
  if (next.size !== current.size) return next.size > current.size;
  return (
    (categoryRank.get(next.category) ?? STORAGE_CATEGORY_ORDER.length) <
    (categoryRank.get(current.category) ?? STORAGE_CATEGORY_ORDER.length)
  );
}

export function summarizeStorageBreakdown(files: readonly StorageFileInput[]): StorageBreakdown {
  const byId = new Map<string, StorageCandidate>();
  const anonymous: StorageCandidate[] = [];

  for (const file of files) {
    const candidate = toCandidate(file);
    if (!candidate) continue;
    if (!file.id) {
      anonymous.push(candidate);
      continue;
    }
    const existing = byId.get(file.id);
    if (!existing || isBetterCandidate(candidate, existing)) {
      byId.set(file.id, candidate);
    }
  }

  const totals = new Map<StorageCategoryId, { count: number; bytes: number }>();
  let totalCount = 0;
  let totalBytes = 0;
  let onlineOnlyCount = 0;
  let onlineOnlyBytes = 0;

  for (const candidate of [...byId.values(), ...anonymous]) {
    if (candidate.onlineOnly) {
      onlineOnlyCount += 1;
      onlineOnlyBytes += candidate.size;
      continue;
    }
    if (candidate.size <= 0) continue;

    const entry = totals.get(candidate.category) ?? { count: 0, bytes: 0 };
    entry.count += 1;
    entry.bytes += candidate.size;
    totals.set(candidate.category, entry);
    totalCount += 1;
    totalBytes += candidate.size;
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
