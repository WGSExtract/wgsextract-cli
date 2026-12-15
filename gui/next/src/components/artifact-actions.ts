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
  ".dfna",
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

export function extractFileActionError(body: unknown): string | undefined {
  if (!isRecord(body)) return undefined;
  if (typeof body.error === "string" && body.error.trim()) return body.error.trim();
  if (isRecord(body.error) && typeof body.error.message === "string" && body.error.message.trim()) {
    return body.error.message.trim();
  }
  if (typeof body.message === "string" && body.message.trim()) return body.message.trim();
  return undefined;
}
