export interface DevBuildInfo {
  branch: string;
  sha: string;
  shortSha: string;
  builtAt: string;
}

export const DEV_BUILD_AGE_REFRESH_MS = 30_000;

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

export function formatDevBuildLeft(info: DevBuildInfo): string {
  return `${info.branch} - ${info.shortSha}`;
}

export function formatDevBuildRight(info: DevBuildInfo, nowMs: number = Date.now(), timeZone?: string): string {
  return `${formatBuildAge(info.builtAt, nowMs)} - ${formatBuildDatetime(info.builtAt, timeZone)}`;
}

export function formatDevBuildLabel(info: DevBuildInfo, nowMs: number = Date.now(), timeZone?: string): string {
  return `${formatDevBuildLeft(info)} - ${formatDevBuildRight(info, nowMs, timeZone)}`;
}

export function formatDevBuildTooltip(info: DevBuildInfo): string {
  return `${info.branch} @ ${info.sha} (${info.builtAt})`;
}
