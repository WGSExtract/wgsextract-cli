import { saveDesktopState, type Theme } from "./api.ts";

const THEME_KEY = "wgse-next-theme";

export function readSavedTheme(): Theme {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === "system" || saved === "light" || saved === "dark") return saved;
  } catch {
    /* The system setting works even with storage disabled. */
  }
  return "system";
}

export function writeLocalTheme(theme: Theme) {
  try {
    localStorage.setItem(THEME_KEY, theme);
  } catch {
    /* In-memory only. */
  }
}

export function queueDesktopThemeSave(
  previous: Promise<void>,
  theme: Theme,
  bundleGeneration: number | undefined,
  signal: AbortSignal
) {
  return previous.then(() => saveDesktopState({ colorTheme: theme }, bundleGeneration, signal)).catch(() => {});
}
