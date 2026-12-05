const percentFormat = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 0 });
const timeFormat = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" });
const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

export const percent = (fraction: number) => percentFormat.format(fraction);

export function time(value: string | number, includeDate = false) {
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? "—" : (includeDate ? dateFormat : timeFormat).format(date);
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

function unitValue(value: number, unit: string) {
  return new Intl.NumberFormat(undefined, {
    style: "unit",
    unit,
    unitDisplay: unit === "byte" ? "long" : "short",
    maximumFractionDigits: 1,
  }).format(value);
}

export function jobHref(id: string) {
  return `#jobs/${encodeURIComponent(id)}`;
}
