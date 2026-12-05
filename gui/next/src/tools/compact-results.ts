import { isRecord } from "../json.ts";

function decimal(value: unknown) {
  if (typeof value === "string" && /^\d+(?:\.\d+)?$/.test(value)) value = Number(value);
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}

function count(value: unknown) {
  const result = decimal(value);
  return result !== undefined && Number.isSafeInteger(result) ? result : undefined;
}

function nonempty(value: unknown) {
  return typeof value === "string" && value.trim() ? value : undefined;
}

export function chromosomeRows(details: unknown) {
  const rows: unknown[] = isRecord(details) && Array.isArray(details.chromosomes) ? details.chromosomes : [];
  return rows.flatMap((row) => {
    if (!isRecord(row)) return [];
    const name = nonempty(row["Seq Name"]);
    if (!name) return [];
    const mapped = count(row["# Segs Map"]);
    const depth = decimal(row["Map ARD"]);
    const raw = row["Breadth Coverage"];
    const breadth = typeof raw === "string" && raw.endsWith("%") ? decimal(raw.slice(0, -1)) : undefined;
    return [{ name, mapped, depth, breadth: breadth !== undefined && breadth <= 100 ? breadth : undefined }];
  });
}

export function ystrRows(details: unknown) {
  const rows: unknown[] = isRecord(details) && Array.isArray(details.calls) ? details.calls : [];
  return rows.flatMap((row) => {
    if (!isRecord(row)) return [];
    const marker = nonempty(row.marker);
    const status = nonempty(row.status);
    if (!marker || !status) return [];
    const value = typeof row.value === "string" && row.value.trim() ? row.value : decimal(row.value);
    return [{ marker, status, value, support: count(row.support), verified: row.value_verified === true }];
  });
}
