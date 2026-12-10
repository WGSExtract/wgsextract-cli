export type DownloadConsent = {
  mode: "blocked" | "low" | "full";
  approval?: string;
  origins: string[];
  files: string[];
  folders: string[];
  downloadBytes?: number | null;
  licences?: string[];
};

function list(value: unknown): value is string[] {
  return Array.isArray(value) && value.length > 0 && value.every((part) => typeof part === "string");
}

export function readDownloadConsent(value: unknown): DownloadConsent | undefined {
  if (
    !value ||
    typeof value !== "object" ||
    !("mode" in value) ||
    !("origins" in value) ||
    !list(value.origins) ||
    !("files" in value) ||
    !list(value.files) ||
    !("folders" in value) ||
    !list(value.folders)
  )
    return;
  const { mode, origins, files, folders } = value;
  const downloadBytes =
    "downloadBytes" in value &&
    typeof value.downloadBytes === "number" &&
    Number.isFinite(value.downloadBytes) &&
    value.downloadBytes > 0
      ? value.downloadBytes
      : null;
  const licences = "licences" in value && list(value.licences) ? value.licences : undefined;
  const base = { origins, files, folders, downloadBytes, ...(licences ? { licences } : {}) };
  if (mode === "blocked") return { mode, ...base };
  if ((mode === "low" || mode === "full") && "approval" in value && typeof value.approval === "string") {
    return { mode, ...base, approval: value.approval };
  }
}
