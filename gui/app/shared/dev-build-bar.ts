export interface DevBuildInfo {
  branch: string;
  sha: string;
  shortSha: string;
  commitTime: string;
  deployTime: string;
  builtAt: string;
}

export const DEV_BUILD_AGE_REFRESH_MS = 30_000;
export const DEFAULT_DEV_SERVER_UPSTREAM = "http://127.0.0.1:8787";
export const DEFAULT_ANNOTATE_PROXY_LISTEN = "127.0.0.1:8781";
export const FALLBACK_ANNOTATE_PROXY_LISTEN = "127.0.0.1:8782";

// Translations live in resources/BuiltinStrings under app.devBuild.*, a prefix neither shipped
// catalogue includes, so release builds carry none of this text; dev builds embed it through
// dev-only catalogues instead.
export const DEV_ANNOTATE_SETUP_KEYS = {
  buttonLabel: "app.devBuild.annotateSetup.button",
  buttonTitle: "app.devBuild.annotateSetup.buttonTitle",
  dialogTitle: "app.devBuild.annotateSetup.title",
  intro: "app.devBuild.annotateSetup.intro",
  promptHeading: "app.devBuild.annotateSetup.promptHeading",
  copyPrompt: "app.devBuild.annotateSetup.copyPrompt",
  copied: "app.devBuild.annotateSetup.copied",
  copyFailed: "app.devBuild.annotateSetup.copyFailed",
  commandHeading: "app.devBuild.annotateSetup.commandHeading",
  copyCommand: "app.devBuild.annotateSetup.copyCommand",
  close: "app.devBuild.annotateSetup.close",
} as const;

export type DevAnnotateSetupText = Record<keyof typeof DEV_ANNOTATE_SETUP_KEYS, string>;
export type DevAnnotateSetupCatalogues = Readonly<Record<string, Readonly<Record<string, string>> | undefined>>;

export function resolveDevAnnotateSetupLocale(
  catalogues: DevAnnotateSetupCatalogues,
  language?: string | null,
): string {
  const requested = language?.trim();
  if (!requested) return "en";
  if (catalogues[requested]) return requested;
  const lower = requested.toLowerCase();
  const primary = lower.split("-")[0];
  const locales = Object.keys(catalogues);
  return (
    locales.find((locale) => locale.toLowerCase() === lower) ??
    locales.find((locale) => locale.toLowerCase().split("-")[0] === primary) ??
    "en"
  );
}

export function devAnnotateSetupText(
  catalogues: DevAnnotateSetupCatalogues,
  language?: string | null,
): DevAnnotateSetupText {
  const table = catalogues[resolveDevAnnotateSetupLocale(catalogues, language)];
  const english = catalogues.en;
  const entries = Object.entries(DEV_ANNOTATE_SETUP_KEYS).map(([field, key]) => [
    field,
    table?.[key] ?? english?.[key] ?? key,
  ]);
  return Object.fromEntries(entries) as DevAnnotateSetupText;
}

export interface DevAnnotationWindowLike {
  __wgseAnnotateInstalled?: unknown;
  __WGSE_DEV_ANNOTATE_INIT__?: unknown;
  location?: { origin?: string };
}

export interface DevAnnotationDocumentLike {
  querySelector(selector: string): unknown;
  defaultView?: DevAnnotationWindowLike | null;
}

export function resolveDevAnnotationUpstream(origin?: string | null): string {
  const raw = origin?.trim();
  if (!raw || raw === "null") return DEFAULT_DEV_SERVER_UPSTREAM;
  try {
    const parsed = new URL(raw);
    if ((parsed.protocol === "http:" || parsed.protocol === "https:") && parsed.hostname) {
      return parsed.origin;
    }
  } catch {
    // Fall back to the default local Web UI dev server origin.
  }
  return DEFAULT_DEV_SERVER_UPSTREAM;
}

export function resolveDevAnnotationListen(upstream: string): string {
  try {
    const parsed = new URL(upstream);
    const defaultPort = parsed.protocol === "https:" ? "443" : "80";
    const port = parsed.port || defaultPort;
    if (port === "8781") return FALLBACK_ANNOTATE_PROXY_LISTEN;
  } catch {
    // Use default listen address when upstream is not a parseable URL.
  }
  return DEFAULT_ANNOTATE_PROXY_LISTEN;
}

export function formatDevAnnotationCommand(origin?: string | null): string {
  const upstream = resolveDevAnnotationUpstream(origin);
  const listen = resolveDevAnnotationListen(upstream);
  return `pixi run python scripts/dev_annotate_proxy.py serve --upstream ${upstream} --listen ${listen}`;
}

export function formatDevAnnotationPrompt(origin?: string | null): string {
  const upstream = resolveDevAnnotationUpstream(origin);
  const listen = resolveDevAnnotationListen(upstream);
  const proxyUrl = `http://${listen}`;
  const command = formatDevAnnotationCommand(origin);
  return [
    "Set up the WGS Extract browser UI annotation proxy for my running dev server.",
    "",
    '1. Read the "Live dev server & browser annotations" section of docs/developer_setup.md and inspect scripts/dev_annotate_proxy.py.',
    `2. Confirm my dev server is reachable at ${upstream} (or check the local port it is running on, such as ${DEFAULT_DEV_SERVER_UPSTREAM}).`,
    "3. Start the annotation proxy in front of it using the right delivery sink for our coding agent (default --sink auto, or the matching agent delivery option in docs/developer_setup.md):",
    `   ${command}`,
    `4. Reply with the proxied URL to open (${proxyUrl}) so the Annotate and Queue buttons appear in the yellow dev bar.`,
  ].join("\n");
}

export function isDevAnnotationEnabled(
  doc: DevAnnotationDocumentLike,
  win?: DevAnnotationWindowLike | null,
): boolean {
  const targetWin = win ?? doc.defaultView ?? null;
  if (targetWin?.__wgseAnnotateInstalled || targetWin?.__WGSE_DEV_ANNOTATE_INIT__) {
    return true;
  }
  return Boolean(doc.querySelector('[data-wgse-annotate-ui="1"]') || doc.querySelector(".wgse-ann-bar-btn"));
}

export function isDialogBackdropClick(
  dialog: Pick<HTMLDialogElement, "getBoundingClientRect">,
  event: { target: unknown; clientX: number; clientY: number },
): boolean {
  if (event.target !== dialog) return false;
  const rect = dialog.getBoundingClientRect();
  if (rect.width === 0 && rect.height === 0) return true;
  return (
    event.clientX < rect.left ||
    event.clientX > rect.right ||
    event.clientY < rect.top ||
    event.clientY > rect.bottom
  );
}

export async function copyTextWithFallback(
  text: string,
  doc: Document = document,
  container?: Element | null,
): Promise<boolean> {
  const clipboard = doc.defaultView?.navigator?.clipboard ?? globalThis.navigator?.clipboard;
  if (clipboard && typeof clipboard.writeText === "function") {
    try {
      await clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback when clipboard API is denied or unavailable.
    }
  }
  const host = container ?? doc.body;
  if (!host || typeof doc.createElement !== "function") return false;
  const textarea = doc.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "-9999px";
  textarea.style.left = "-9999px";
  textarea.style.opacity = "0";
  host.append(textarea);
  try {
    textarea.focus();
    textarea.select();
    return typeof doc.execCommand === "function" && doc.execCommand("copy");
  } catch {
    return false;
  } finally {
    textarea.remove();
  }
}

function pad2(value: number): string {
  return String(value).padStart(2, "0");
}

function formatLocalFallback(date: Date): string {
  const year = String(date.getFullYear()).padStart(4, "0");
  const month = pad2(date.getMonth() + 1);
  const day = pad2(date.getDate());
  const hours = pad2(date.getHours());
  const minutes = pad2(date.getMinutes());
  return `${year}-${month}-${day} ${hours}:${minutes}`;
}

export function formatBuildDatetime(iso: string, timeZone?: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "unknown";

  try {
    const formatter = new Intl.DateTimeFormat("en-CA", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
      timeZoneName: "short",
      ...(timeZone ? { timeZone } : {}),
    });
    const parts = formatter.formatToParts(date);
    const byType = new Map(parts.map((part) => [part.type, part.value]));
    const year = byType.get("year");
    const month = byType.get("month");
    const day = byType.get("day");
    const hour = byType.get("hour");
    const minute = byType.get("minute");
    const tz = byType.get("timeZoneName");
    if (year && month && day && hour && minute) {
      const normalizedHour = hour === "24" ? "00" : hour;
      return `${year}-${month}-${day} ${normalizedHour}:${minute}${tz ? ` ${tz}` : ""}`;
    }
  } catch {
    // Fall back to local Date components if Intl rejects a custom timeZone.
  }

  return formatLocalFallback(date);
}

export function formatBuildAge(builtAtIso: string, nowMs: number = Date.now()): string {
  const builtMs = Date.parse(builtAtIso);
  if (!Number.isFinite(builtMs) || !Number.isFinite(nowMs)) return "unknown";

  const elapsedMs = Math.max(0, nowMs - builtMs);
  const totalMinutes = Math.floor(elapsedMs / 60_000);
  if (totalMinutes < 1) return "just now";
  if (totalMinutes < 60) return `${totalMinutes}m ago`;

  const totalHours = Math.floor(totalMinutes / 60);
  const remMinutes = totalMinutes % 60;
  if (totalHours < 24) {
    return remMinutes > 0 ? `${totalHours}h ${remMinutes}m ago` : `${totalHours}h ago`;
  }

  const totalDays = Math.floor(totalHours / 24);
  const remHours = totalHours % 24;
  return remHours > 0 ? `${totalDays}d ${remHours}h ago` : `${totalDays}d ago`;
}

function resolveCommitTime(info: DevBuildInfo): string {
  return info.commitTime || info.builtAt;
}

function resolveDeployTime(info: DevBuildInfo): string {
  return info.deployTime || info.builtAt;
}

export function formatDevBuildLeft(info: DevBuildInfo, nowMs: number = Date.now()): string {
  return `${info.branch} - ${info.shortSha} · ${formatBuildAge(resolveCommitTime(info), nowMs)}`;
}

export function formatDevBuildLeftTooltip(info: DevBuildInfo, timeZone?: string): string {
  return `Commit ${info.shortSha} (${info.branch}) — ${formatBuildDatetime(resolveCommitTime(info), timeZone)}`;
}

export function formatDevBuildRight(info: DevBuildInfo, nowMs: number = Date.now()): string {
  return `Server deploy ${formatBuildAge(resolveDeployTime(info), nowMs)}`;
}

export function formatDevBuildRightTooltip(info: DevBuildInfo, timeZone?: string): string {
  return `Server deployed ${formatBuildDatetime(resolveDeployTime(info), timeZone)}`;
}

export function formatDevBuildLabel(info: DevBuildInfo, nowMs: number = Date.now()): string {
  return `${formatDevBuildLeft(info, nowMs)} - ${formatDevBuildRight(info, nowMs)}`;
}

export function formatDevBuildTooltip(info: DevBuildInfo, timeZone?: string): string {
  return `${formatDevBuildLeftTooltip(info, timeZone)} | ${formatDevBuildRightTooltip(info, timeZone)}`;
}
