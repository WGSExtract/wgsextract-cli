import { systemOpenable } from "../../../app/shared/artifact-type.ts";
import { isRecord } from "../json.ts";

export type ArtifactAction = "view" | "download" | "open" | "reveal" | "viewer" | "save";

// Binary sequencing, alignment, index, reference, and compressed/archive extensions
// that have no meaningful desktop OS file-open handler even if listed in policy.
const NON_DESKTOP_OPEN_EXTENSIONS = new Set([
  ".bam",
  ".bai",
  ".bcf",
  ".bgz",
  ".bz2",
  ".crai",
  ".cram",
  ".csi",
  ".cfa",
  ".bfa",
  ".hfna",
  ".fa",
  ".fasta",
  ".fna",
  ".fq",
  ".fastq",
  ".gz",
  ".parquet",
  ".sam",
  ".somalier",
  ".tbi",
  ".xz",
  ".zip",
]);

function lowercaseExtension(name: string): string | undefined {
  return /\.[a-z0-9]+$/i.exec(name.trim())?.[0].toLowerCase();
}

/** Return true only for files that both pass the central system-openable policy
 *  and are sensible to open in a host OS desktop application. */
export function canNativeOpen(name: string): boolean {
  const ext = lowercaseExtension(name);
  if (!ext || NON_DESKTOP_OPEN_EXTENSIONS.has(ext)) return false;
  return systemOpenable(name);
}

export interface ResolveArtifactActionsInput {
  local: boolean;
  localDesktop: boolean;
  installed: boolean;
  nativeSave: boolean;
  nativeOpen: boolean;
  openFirst: boolean;
  reveal: boolean;
  viewable: boolean;
  hasRead: boolean;
  hasViewer: boolean;
}

/** Order available artifact actions, gating host-OS shell actions (open/reveal)
 *  on localDesktop so remote browsers over Tailscale/LAN get View/Download instead. */
export function resolveArtifactActions({
  local,
  localDesktop,
  installed,
  nativeSave,
  nativeOpen,
  openFirst,
  reveal,
  viewable,
  hasRead,
  hasViewer,
}: ResolveArtifactActionsInput): ArtifactAction[] {
  return [
    ...(localDesktop && nativeOpen && (openFirst || nativeSave) ? (["open"] as const) : []),
    ...(localDesktop && nativeSave && !nativeOpen && reveal ? (["reveal"] as const) : []),
    ...(hasRead || (viewable && !nativeSave) ? (["view"] as const) : []),
    "download",
    ...(installed && local && !nativeSave ? (["save"] as const) : []),
    ...(localDesktop && nativeOpen && !openFirst && !nativeSave ? (["open"] as const) : []),
    ...(localDesktop && reveal && (!nativeSave || nativeOpen) ? (["reveal"] as const) : []),
    ...(local && hasViewer ? (["viewer"] as const) : []),
  ];
}

const GENERIC_HTTP_ERRORS = new Set([
  "bad request",
  "unauthorized",
  "forbidden",
  "not found",
  "conflict",
  "unprocessable entity",
  "internal server error",
  "service unavailable",
]);

function meaningfulErrorText(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const trimmed = value.trim();
  if (!trimmed || GENERIC_HTTP_ERRORS.has(trimmed.toLowerCase())) return undefined;
  return trimmed;
}

export function extractFileActionError(body: unknown): string | undefined {
  if (!isRecord(body)) return undefined;
  const direct = meaningfulErrorText(body.error);
  if (direct) return direct;
  if (isRecord(body.error)) {
    const nested = meaningfulErrorText(body.error.message);
    if (nested) return nested;
  }
  return meaningfulErrorText(body.message);
}
