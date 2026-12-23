import { createHash } from "node:crypto";
import { mkdirSync, readFileSync, readdirSync, statSync } from "node:fs";
import { spawnSync } from "node:child_process";
import path from "node:path";
import { pathToFileURL } from "node:url";

const generatedDirectories = new Set([
  ".git",
  ".venv",
  "__pycache__",
  ".pytest_cache",
  ".mypy_cache",
  "dist",
  "out",
  "tmp",
  "target",
]);
const dependencyCaches = new Set([".bin", ".cache", ".vite"]);
const sourceExtension = /\.(?:[cm]?[jt]sx?|svelte|json|ya?ml)$/;

// A per-file ESLint cache alone is unsafe for typed rules: changing a shared
// declaration can change an unchanged consumer's diagnostics. Key the entire
// cache on this GUI's sources/config and the actual installed toolchain bytes.
export function lintCacheKey(guiRoot) {
  const hash = createHash("sha256").update(JSON.stringify([guiRoot, process.version, process.platform, process.arch]));
  let linkedInput = false;
  function visit(directory, dependencies = false) {
    const entries = readdirSync(directory, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name, "en"));
    for (const entry of entries) {
      if (
        dependencies
          ? dependencyCaches.has(entry.name) || entry.name.startsWith(".vite-")
          : generatedDirectories.has(entry.name)
      )
        continue;
      const file = path.join(directory, entry.name);
      if (entry.isSymbolicLink()) {
        try {
          if (dependencies || sourceExtension.test(entry.name) || statSync(file).isDirectory()) linkedInput = true;
        } catch {
          linkedInput = true;
        }
      } else if (entry.isDirectory()) {
        visit(file, dependencies || entry.name === "node_modules");
      } else if (entry.isFile() && (dependencies || sourceExtension.test(entry.name))) {
        const bytes = readFileSync(file);
        hash.update(JSON.stringify([path.relative(guiRoot, file), bytes.length])).update(bytes);
      }
    }
  }
  visit(guiRoot);
  return linkedInput ? null : hash.digest("hex");
}

function main() {
  const nextRoot = path.resolve(import.meta.dirname, "..");
  const guiRoot = path.dirname(nextRoot);
  const key = lintCacheKey(guiRoot);
  const args = [path.join(nextRoot, "node_modules/eslint/bin/eslint.js"), "."];
  // Two workers shorten cold Windows checks; the uncached CI command is unchanged.
  if (process.platform === "win32") args.push("--concurrency", "2");
  if (key) {
    const cacheRoot = path.resolve(guiRoot, "../out/gui-lint");
    mkdirSync(cacheRoot, { recursive: true });
    args.push("--cache", "--cache-strategy", "content", "--cache-location", path.join(cacheRoot, `${key}.cache`));
  } else {
    console.error("Linked lint inputs: running the complete check without a cache.");
  }
  const result = spawnSync(process.execPath, args, { cwd: nextRoot, stdio: "inherit" });
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) main();
