import { message } from "../locale.ts";

export function humanKey(key: string) {
  const words = key.replaceAll(/[_-]/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function formatValue(value: unknown): string {
  if (value == null || value === "") return message("next.values.unknown");
  if (typeof value === "boolean") return message(value ? "next.values.yes" : "next.values.no");
  if (Array.isArray(value)) return value.map(formatValue).join(", ");
  if (typeof value === "object")
    return (
      Object.entries(value)
        .map(([key, item]) => `${humanKey(key)}: ${formatValue(item)}`)
        .join(" · ") || message("next.values.notReported")
    );
  return typeof value === "string" || typeof value === "number" ? String(value) : message("next.values.notReported");
}
