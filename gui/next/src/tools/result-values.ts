export function humanKey(key: string) {
  const words = key.replaceAll(/[_-]/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function formatValue(value: unknown): string {
  if (value == null || value === "") return "Unknown";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (Array.isArray(value)) return value.map(formatValue).join(", ");
  if (typeof value === "object")
    return (
      Object.entries(value)
        .map(([key, item]) => `${humanKey(key)}: ${formatValue(item)}`)
        .join(" · ") || "Not reported"
    );
  return typeof value === "string" || typeof value === "number" ? String(value) : "Not reported";
}
