import { readFileSync, watch, writeFileSync } from "node:fs";

const source = new URL("../web/styles/", import.meta.url);
const target = new URL("../web/styles.css", import.meta.url);
// Concatenate in cascade order so the browser still loads one stylesheet.
const files = [
  "base", "viewer-shell", "theme-and-focus", "sidebar", "update", "detail-shell",
  "setup-banner", "pane-resizers", "page-and-cards", "setup-status", "sections-and-controls",
  "tables", "actions", "icons-and-feedback", "jobs-and-terminal", "results", "sidebar-toggle",
  "dialogs", "utilities", "responsive", "workspace-dialog", "gene-page", "library-list", "dev-build-bar",
].map((name) => `${name}.css`);

export function buildStyles() {
  const styles = files.map((file) => readFileSync(new URL(file, source), "utf8"));
  writeFileSync(target, styles.join("\n"));
}

export function watchStyles() {
  return watch(source, { persistent: false }, (_event, file) => {
    if (file !== null && !files.includes(file)) return;
    try {
      buildStyles();
    } catch (error) {
      console.error(`Could not rebuild styles: ${error.message}`);
    }
  });
}
