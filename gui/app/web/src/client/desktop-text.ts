import { englishDesktopStrings } from "./desktop-fallback.js";
import { formatLabel } from "./model.js";
import { state } from "./state.js";

export function desktopText(key: `desktop.${string}` | `update.${string}`, values?: Record<string, unknown>) {
    const catalogKey = `app.${key}`;
    const text = state.labels.desktopStrings?.[catalogKey] || englishDesktopStrings[catalogKey];
    if (!text) throw new Error(`Missing desktop string: ${catalogKey}`);
    return formatLabel(text, values);
}
