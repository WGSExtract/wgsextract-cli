import { formatDate, formatNumber } from "../locale.ts";
import { jobLinkSlug, routeHref } from "../router.ts";

export const percent = (fraction: number) => formatNumber(fraction, { style: "percent", maximumFractionDigits: 0 });

export function time(value: string | number, includeDate = false) {
  const date = new Date(value);
  return Number.isNaN(date.valueOf())
    ? "—"
    : formatDate(
        date,
        includeDate ? { dateStyle: "medium", timeStyle: "short" } : { hour: "numeric", minute: "2-digit" }
      );
}

export function jobTimestamp(job: { finished?: string; started?: string; created?: string }): string | undefined {
  for (const candidate of [job.finished, job.started, job.created]) {
    if (candidate && Number.isFinite(Date.parse(candidate))) return candidate;
  }
  return undefined;
}

export function duration(seconds: number) {
  const unit = seconds >= 3600 ? "hour" : seconds >= 60 ? "minute" : "second";
  return unitValue(seconds / (unit === "hour" ? 3600 : unit === "minute" ? 60 : 1), unit);
}

export function elapsed(started: string | undefined, end: string | number) {
  const start = started ? Date.parse(started) : NaN;
  const stop = typeof end === "number" ? end : Date.parse(end);
  return Number.isFinite(start) && Number.isFinite(stop) && stop >= start
    ? duration(Math.floor((stop - start) / 1000))
    : undefined;
}

export function bytes(value: number) {
  const unit = value >= 1e9 ? "gigabyte" : value >= 1e6 ? "megabyte" : value >= 1e3 ? "kilobyte" : "byte";
  const count = value / (unit === "gigabyte" ? 1e9 : unit === "megabyte" ? 1e6 : unit === "kilobyte" ? 1e3 : 1);
  return unitValue(count, unit);
}

export function transferRate(bytesPerSecond: number): string {
  const unit =
    bytesPerSecond >= 1e12
      ? "terabyte-per-second"
      : bytesPerSecond >= 1e9
        ? "gigabyte-per-second"
        : bytesPerSecond >= 1e6
          ? "megabyte-per-second"
          : bytesPerSecond >= 1e3
            ? "kilobyte-per-second"
            : "byte-per-second";
  const divisor =
    unit === "terabyte-per-second"
      ? 1e12
      : unit === "gigabyte-per-second"
        ? 1e9
        : unit === "megabyte-per-second"
          ? 1e6
          : unit === "kilobyte-per-second"
            ? 1e3
            : 1;
  return formatNumber(bytesPerSecond / divisor, {
    style: "unit",
    unit,
    unitDisplay: "short",
    maximumFractionDigits: unit === "byte-per-second" ? 0 : 1,
  });
}

function unitValue(value: number, unit: string) {
  return formatNumber(value, {
    style: "unit",
    unit,
    unitDisplay: unit === "byte" ? "long" : "short",
    maximumFractionDigits: 1,
  });
}

export function jobHref(id: string) {
  return routeHref(`jobs/${encodeURIComponent(jobLinkSlug(id))}`);
}
